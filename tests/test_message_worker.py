import asyncio
import logging
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.blocked_decision import BlockCode, BlockedDecision
from src.config import (
    AIConfig,
    AppConfig,
    BotConfig,
    ConversationConfig,
    ExecutionInterpretationConfig,
    FeishuConfig,
    JobQueueConfig,
    KnowledgeBaseConfig,
    ServerConfig,
)
from src.conversation import ConversationStore
from src.knowledge_base import KnowledgeSearchResult, KnowledgeSource
from src.message_jobs import MessageJobStore
from src.execution_report import ExecutionReportStore
from src.message_worker import MessageJobProcessor, MessageJobQueue
from src.muliu_executor import MuliuExecutionResult, MuliuStepResult
from src.muliu_firewall import MuliuFirewallError
from src.muliu_plan import MuliuPlan, MuliuPlanError, MuliuPlanKind
from src.muliu_planner import MuliuPlanGeneration, MuliuPlanGenerationError
from src.muliu_routing import MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog
from src.operation_message import format_execution_result, format_rejection


class FakeAIClient:
    def __init__(self):
        self.calls = []
        self.error = None

    async def generate(self, history, user_message):
        self.calls.append((history, user_message))
        if self.error:
            raise self.error
        return f"AI:{user_message}"


class FakeFeishuClient:
    def __init__(self):
        self.replies = []

    async def reply_text(self, message_id, text):
        self.replies.append((message_id, text))


class FakeKnowledgeBase:
    def __init__(self, result):
        self.result = result
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return self.result


class InterpretationAIClient:
    def __init__(self, reply="【存在】已找到目标 Patch。"):
        self.calls = []
        self.reply = reply
        self.error = None
        self.block = None

    async def generate(self, history, user_message):
        self.calls.append((history, user_message))
        if self.block is not None:
            await self.block.wait()
        if self.error is not None:
            raise self.error
        return self.reply


def make_config(fallback_when_miss="answer_with_notice", **overrides):
    defaults = {
        "server": ServerConfig(),
        "feishu": FeishuConfig(app_id="app", app_secret="secret", verification_token="verify"),
        "ai": AIConfig(provider="openai_compatible", base_url="https://api.example.com/v1", api_key="key", model="m"),
        "conversation": ConversationConfig(max_history_messages=4),
        "knowledge_base": KnowledgeBaseConfig(enabled=True, fallback_when_miss=fallback_when_miss),
        "bot": BotConfig(name="AI助手"),
        "job_queue": JobQueueConfig(),
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


@pytest.fixture
def blocked_worker(tmp_path):
    def build(result, *, chat_type="group", firewall=None, text="请清档后起服", **kwargs):
        store = MessageJobStore(tmp_path / "jobs.sqlite3")
        store.initialize()
        store.create_if_new(
            "om_blocked", "evt_blocked", "oc_blocked", "ou_blocked",
            text + "。Bearer user-secret",
            chat_type=chat_type,
        )
        planner = SimpleNamespace(create_plan_with_trace=AsyncMock())
        if isinstance(result, Exception):
            planner.create_plan_with_trace.side_effect = result
        else:
            planner.create_plan_with_trace.return_value = result
        ai, feishu, queue = FakeAIClient(), FakeFeishuClient(), MessageJobQueue()
        audit = []
        processor = MessageJobProcessor(
            make_config(), store, ConversationStore(4), ai, feishu, queue=queue,
            operation_planner=planner, muliu_firewall=firewall,
            script_catalog=MuliuScriptCatalog.from_text(
                "模式 F starttime：weeklygvg（中心号 4）→ 2022\n"
                "<!-- MULIU_CALL_CONTRACTS\n{\"machine_only\":true}\nMULIU_CALL_CONTRACTS -->"
            ),
            conversation_log=SimpleNamespace(append=audit.append), **kwargs,
        )
        return processor, store, feishu, ai, queue, audit

    return build


def _assert_blocked_done(store, feishu, queue, audit, expected, *, kind="operation_rejected"):
    job = store.get("om_blocked")
    assert job.status == "done"
    assert store.claim_next_worker_job("worker") is None
    assert queue._queue.empty()
    assert feishu.replies == [("om_blocked", expected)]
    assert len(audit) == 1
    assert audit[0].kind == kind
    assert audit[0].reply_text == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('ids,code,expected', [
    (['9999', '8888'], 'BLOCK_UNKNOWN_SERVER', '9999、8888'),
    (['2019', '5000'], 'BLOCK_CROSS_REGION', '分开发送'),
])
async def test_route_facts_and_lookup_logged_without_exposing_internals(blocked_worker, ids, code, expected):
    import json
    from src.muliu_planner import MuliuPlanner
    from src.muliu_routing import MuliuPlanRouteResolver
    from src.muliu_firewall import MuliuFirewall
    from src.config import MuliuConfig

    config = Path(__file__).resolve().parents[1] / 'config'
    catalog = MuliuScriptCatalog(config / 'muliu_script_catalog.md')
    contracts = catalog.read_call_contracts()
    routes = MuliuPlanRouteResolver(str(config / 'server_environments.json'), contracts)
    lookup = json.dumps(dict(kind='lookup', summary='核实', requests=[dict(tool='load_modes', mode_ids=['D'])]))
    operation = json.dumps(dict(kind='operation', summary='清档', steps=[
        dict(contract='clear-server', params={'server_id': sid}, description='清档') for sid in ids]))
    model = SimpleNamespace(generate=AsyncMock(side_effect=[lookup, operation, operation]))
    planner = MuliuPlanner(model, catalog, 10, environment_source=routes.assets, enable_catalog_folding=True)
    guidance = SimpleNamespace(generate=AsyncMock())
    processor, store, feishu, _, queue, audit = blocked_worker(
        await planner.create_plan_with_trace('清档'), route_resolver=routes, text='清档',
        firewall=MuliuFirewall(MuliuConfig(), contracts), blocked_guidance_ai_client=guidance)
    await processor.process_one('om_blocked')
    reply = feishu.replies[0][1]
    _assert_blocked_done(store, feishu, queue, audit, reply)
    assert expected in reply and audit[0].block_code == code
    assert audit[0].plan_response_stages == ('lookup', 'initial', 'semantic_review')
    assert len(audit[0].plan_ai_calls) == 3 and 'load_modes' in audit[0].plan_lookup_summary
    assert all(word not in reply for word in ('MULIU_CALL_CONTRACTS', '/home/serverGeneralScript', 'Worker', 'lookup'))
    guidance.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,code,reason', [
    ('clarify', 'CLARIFY', '请确认是修改本服赛季和剧本，还是切换 GMT 页签？'),
    ('reject', 'UNSUPPORTED_ACTION', '本服配置与页签修改不能同单。'),
    ('plan', 'PLAN_ERROR', '目标服号与剧本的组合不得重复。'),
    ('generation', 'PLAN_ERROR', '双目标合服的来源服与两个目标服必须互不相同。'),
])
async def test_safe_block_reason_and_audit(blocked_worker, caplog, kind, code, reason):
    private = ' contract route_scope schema JSON /etc/private Bearer client-secret\nTraceback: C:\\private\\bad.py'
    if kind == 'generation':
        result = MuliuPlanGenerationError('模型返回格式错误', raw_responses=('internal', 'internal'),
            validation_errors=('先前错误不应外显', reason + private), repair_attempts=1)
    elif kind == 'plan':
        result = MuliuPlanError(reason + private)
    else:
        result = MuliuPlanGeneration(MuliuPlan(reason + private, [], MuliuPlanKind(kind)), ())
    processor, store, feishu, ai, queue, audit = blocked_worker(result, text='海外6020清档，改成 5赛季10剧本，起服')
    await processor.process_one('om_blocked')
    _assert_blocked_done(store, feishu, queue, audit, format_rejection(reason))
    assert audit[0].block_code == 'BLOCK_' + code and audit[0].template_source == 'sanitized_reason'
    assert not ai.calls and not store.get('om_blocked').confirmation_token
    assert 'client-secret' not in caplog.text and 'user-secret' not in caplog.text


@pytest.mark.asyncio
async def test_scope_conflict_explains_mismatch_not_mixed_request(blocked_worker):
    error = MuliuRoutingError('指定区域与目标服登记区域不一致，请核对服号和区域。', cross_region=True)
    processor, store, feishu, _, queue, audit = blocked_worker(error, text='海外6020起服')
    await processor.process_one('om_blocked')
    _assert_blocked_done(store, feishu, queue, audit, format_rejection(str(error)))
    assert audit[0].block_code == 'BLOCK_CROSS_REGION'


@pytest.mark.asyncio
async def test_blocked_guidance_defaults_to_no_extra_ai_call(blocked_worker, caplog):
    reason = "请提供服号"
    decision = MuliuPlanGeneration(MuliuPlan(reason, [], MuliuPlanKind.CLARIFY), ())
    ai_probe = FakeAIClient()
    processor, store, feishu, ai, queue, audit = blocked_worker(decision, interpretation_ai_client=ai_probe)
    await processor.process_one("om_blocked")
    expected = BlockedDecision(BlockCode.BLOCK_MISSING_PARAM, missing_fields=('server_id',)).render()
    _assert_blocked_done(store, feishu, queue, audit, expected)
    assert '服号' in expected and '分步' not in expected
    assert ai.calls == ai_probe.calls == []
    assert not any(
        record.levelno >= logging.WARNING and record.getMessage().startswith("blocked guidance ")
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "generation_error", "clarify", "reject", MuliuPlanError, MuliuFirewallError, MuliuRoutingError,
])
async def test_blocked_guidance_preserves_reply_and_audit_contract(blocked_worker, scenario):
    reason = "语义复核不合规：GVG 组合只允许先停服，再启动同一组 GVG。Bearer reason-secret"
    trace = dict(raw_responses=("raw candidate", "raw review"), validation_errors=(None, reason),
                 response_stages=("initial", "semantic_review"), repair_attempts=1)
    firewall = None
    if scenario == "generation_error":
        result = MuliuPlanGenerationError(reason, **trace)
    elif isinstance(scenario, str):
        result = MuliuPlanGeneration(MuliuPlan(reason, [], MuliuPlanKind(scenario)), **trace)
    else:
        result = MuliuPlanGeneration(MuliuPlan("GVG 组合", []), **trace)

        def reject(plan):
            raise scenario(reason)

        firewall = SimpleNamespace(validate=reject)
    body = "这些操作要逐条发送。\n1. 关闭国服 weekly gvg\n2. 2022 服开服时间设置为当前时间"
    guidance = SimpleNamespace(generate=AsyncMock(return_value=f"❌ 未执行\n❌ 未执行：\n{body}\nBearer response-secret"))
    processor, store, feishu, ai, queue, audit = blocked_worker(
        result, firewall=firewall, blocked_guidance_ai_client=guidance,
        text="关闭国服 Weekly GVG 并将中心服 4 开服时间设为当前时间，重启 2016 服",
    )

    await processor.process_one("om_blocked")

    expected = BlockedDecision(BlockCode.BLOCK_DISALLOWED_COMBO).render()
    _assert_blocked_done(store, feishu, queue, audit, expected)
    assert audit[0].block_code == 'BLOCK_DISALLOWED_COMBO'
    assert audit[0].template_source == 'deterministic_template'
    assert '分步发送' in expected and '例如' in expected and 'GVG' in expected
    guidance.generate.assert_not_awaited()
    assert all(secret not in expected for secret in ("machine_only", "MULIU_CALL_CONTRACTS", "user-secret", "reason-secret",
                                                     "response-secret", "语义复核不合规", "合同校验失败"))
    assert ai.calls == []
    assert audit[0].plan_raw_responses == trace["raw_responses"]
    assert audit[0].plan_validation_errors == trace["validation_errors"]
    assert audit[0].plan_response_stages == trace["response_stages"]
    assert audit[0].plan_repair_attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('text,kind,detail,code,fragment', [
    ('国服9999清档', 'clarify', '是否年份', 'UNKNOWN_SERVER', '9999 未登记对应测试服'),
    ('9999服起服', 'reject', '', 'UNKNOWN_SERVER', '/ops-config'),
    ('国服2019和海外5000起服', 'reject', '', 'CROSS_REGION', '分开发送'),
    ('清档后起服', MuliuRoutingError, '同一计划不能同时包含国服和海外服目标', 'CROSS_REGION', '国服和海外服'),
    ('清档后起服', MuliuRoutingError, '目标服号未在受控环境资产中登记：9999', 'UNKNOWN_SERVER', '9999'),
    ('关闭国服Weekly GVG再启动2019服', 'reject', '', 'DISALLOWED_COMBO', '分步发送'),
    ('关闭国服Weekly GVG再修改开服时间', 'reject', '', 'DISALLOWED_COMBO', '分步发送'),
    ('国服2019清档后起服', 'clarify', '请提供服号', 'CLARIFY', '同一条消息'),
    ('国服2019清档再设置赛季', 'clarify', '缺少赛季、剧本、时间。', 'MISSING_PARAM', '赛季、剧本、具体日期和时间'),
    ('修改配置', MuliuPlanError, 'params 键不匹配（缺少：scenario, season；多余：无）', 'MISSING_PARAM', '剧本、赛季'),
    ('2019清档再起服', 'reject', 'GVG 组合只允许先停服', 'UNSUPPORTED_ACTION', '安全规则'),
    ('2019清档再起服', MuliuFirewallError, '', 'UNSUPPORTED_ACTION', '安全规则'),
    ('2019清档再起服', MuliuPlanError, '', 'PLAN_ERROR', '重试'),
    ('2019清档再起服', 'generation', '', 'PLAN_ERROR', '重试'),
])
async def test_blocked_templates_never_call_guidance(blocked_worker, caplog, text, kind, detail, code, fragment):
    reason = detail + ' 语义复核不合规 /home/bin/foo.py steps route_scope 每步单独一条消息 年份 Bearer client-secret'
    if kind == 'generation':
        decision = MuliuPlanGenerationError(reason, raw_responses=(), validation_errors=(), repair_attempts=0)
    elif isinstance(kind, str):
        decision = MuliuPlanGeneration(MuliuPlan(reason, [], MuliuPlanKind(kind)), ())
    else:
        decision = kind(reason)
    guidance = SimpleNamespace(generate_with_provenance=AsyncMock(side_effect=asyncio.CancelledError))
    processor, store, feishu, ai, queue, audit = blocked_worker(
        decision, text=text, blocked_guidance_ai_client=guidance, blocked_guidance_timeout_seconds=0.01,
    )
    caplog.set_level(logging.INFO, logger='src.message_worker')
    await processor.process_one('om_blocked')
    reply = feishu.replies[0][1]
    _assert_blocked_done(store, feishu, queue, audit, reply)
    guidance.generate_with_provenance.assert_not_awaited()
    assert ai.calls == [] and len(reply) < 400 and reply.count('❌ 未执行') == 1
    assert audit[0].block_code == 'BLOCK_' + code and fragment in reply
    assert audit[0].template_source == 'deterministic_template' and audit[0].block_code in caplog.text
    assert all(word not in reply + caplog.text for word in ('语义复核', '合同校验', '已自动纠正', 'foo.py', '/home/',
               'steps', 'route_scope', '每步单独', '年份', 'client-secret', 'user-secret', 'machine_only'))
    if code not in ('DISALLOWED_COMBO', 'CROSS_REGION'):
        assert not re.search('分步|分开|逐条|拆条|两条', reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["knowledge", "p2p", "no_firewall"])
async def test_blocked_guidance_skips_non_planning_exits(blocked_worker, scenario):
    qa = SimpleNamespace(store=None, answer=AsyncMock(return_value=SimpleNamespace(
        text="已登记能力", doc_paths=(), archive_ids=(), reused_archive_id=None, elapsed_ms=0,
    )))
    guidance = SimpleNamespace(generate=AsyncMock())
    kind = MuliuPlanKind.KNOWLEDGE if scenario == "knowledge" else MuliuPlanKind.OPERATION
    processor, store, feishu, _, queue, audit = blocked_worker(
        MuliuPlanGeneration(MuliuPlan("说明", [], kind), ()),
        chat_type="p2p" if scenario == "p2p" else "group", qa_service=qa,
        blocked_guidance_ai_client=guidance,
    )
    await processor.process_one("om_blocked")
    guidance.generate.assert_not_awaited()
    if scenario == "knowledge":
        qa.answer.assert_awaited_once()
        _assert_blocked_done(store, feishu, queue, audit,
                             "📚 以下回答基于当前执行注册表生成。\n\n已登记能力", kind="script_knowledge")
    else:
        reason = ("测试服操作只能在群内发起并确认；请到指定运维群 @机器人重新发送该请求。"
                  if scenario == "p2p" else BlockedDecision(BlockCode.BLOCK_PLAN_ERROR).reason())
        _assert_blocked_done(store, feishu, queue, audit, format_rejection(reason))


@pytest.mark.asyncio
async def test_process_one_replies_and_marks_done(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "你好", now=1000)
    ai = FakeAIClient()
    feishu = FakeFeishuClient()
    conversations = ConversationStore(4)
    processor = MessageJobProcessor(make_config(), store, conversations, ai, feishu)

    await processor.process_one("om_1")

    assert store.get("om_1").status == "done"
    assert ai.calls == [([], "你好")]
    assert feishu.replies == [("om_1", "AI:你好")]
    assert conversations.get("oc_1") == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "AI:你好"},
    ]


@pytest.mark.asyncio
async def test_process_one_uses_knowledge_base_context(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "本地问题", now=1000)
    ai = FakeAIClient()
    feishu = FakeFeishuClient()
    kb = FakeKnowledgeBase(KnowledgeSearchResult(
        hit=True,
        context="[来源: articles/a.md]\n本地知识内容",
        sources=[KnowledgeSource(kind="article", path="articles/a.md", title="A", score=5)],
    ))
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), ai, feishu, knowledge_base=kb)

    await processor.process_one("om_1")

    assert kb.queries == ["本地问题"]
    assert "请优先依据以下本地知识库资料回答" in ai.calls[0][1]
    assert "本地知识内容" in ai.calls[0][1]
    assert "用户问题：本地问题" in ai.calls[0][1]
    reply = feishu.replies[0][1]
    assert reply.startswith("📚 以下回答基于本地知识库资料生成。")
    assert "来源：\n- articles/a.md" in reply


@pytest.mark.asyncio
async def test_process_one_local_only_miss_replies_without_calling_ai(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "未知问题", now=1000)
    ai = FakeAIClient()
    feishu = FakeFeishuClient()
    kb = FakeKnowledgeBase(KnowledgeSearchResult(hit=False, context="", sources=[]))
    processor = MessageJobProcessor(make_config(fallback_when_miss="local_only"), store, ConversationStore(4), ai, feishu, knowledge_base=kb)

    await processor.process_one("om_1")

    assert store.get("om_1").status == "done"
    assert kb.queries == ["未知问题"]
    assert ai.calls == []
    assert feishu.replies == [("om_1", "📚 本地知识库没有找到与该问题相关的内容。当前已关闭外部/通用知识回答。")]


@pytest.mark.asyncio
async def test_process_one_logs_stage_timings(tmp_path, caplog):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "本地问题", now=1000)
    ai = FakeAIClient()
    feishu = FakeFeishuClient()
    kb = FakeKnowledgeBase(KnowledgeSearchResult(
        hit=True,
        context="[来源: articles/a.md]\n本地知识内容",
        sources=[KnowledgeSource(kind="article", path="articles/a.md", title="A", score=5)],
    ))
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), ai, feishu, knowledge_base=kb)

    await processor.process_one("om_1")

    assert "job timings message_id=om_1" in caplog.text
    assert "knowledge_ms=" in caplog.text
    assert "ai_ms=" in caplog.text
    assert "feishu_reply_ms=" in caplog.text
    assert "total_ms=" in caplog.text
    assert "local_knowledge_hit=True" in caplog.text
    assert "fallback=answer_with_notice" in caplog.text


@pytest.mark.asyncio
async def test_process_one_marks_failed_when_ai_raises(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "你好", now=1000)
    ai = FakeAIClient()
    ai.error = RuntimeError("model unavailable")
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), ai, feishu)

    await processor.process_one("om_1")

    job = store.get("om_1")
    assert job.status == "failed"
    assert job.attempts == 1
    assert "model unavailable" in job.last_error
    assert feishu.replies == []


def _successful_patch_result(log):
    return MuliuExecutionResult(
        summary="查询 5010 服当前 Patch 列表",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="查询 5010 服当前 Patch 列表并检查缺失文件",
                path="/home/serverGeneralScript/cc_patch.py",
                args=["-s", "5010", "-ck"],
                succeeded=True,
                log=log,
            )
        ],
    )


class FakeCardFeishuClient(FakeFeishuClient):
    def __init__(self):
        super().__init__()
        self.card_updates = []

    async def update_card(self, message_id, card):
        self.card_updates.append((message_id, card))


class _FakeContract:
    def __init__(self, path, risk):
        self.path = path
        self.risk = risk

    def matches(self, step):
        return step.path == self.path


class _FakeContracts:
    def __init__(self, contracts):
        self.contracts = contracts


class FakeCatalog:
    def __init__(self, *contracts):
        self._contracts = _FakeContracts(list(contracts))

    def read_call_contracts(self):
        return self._contracts


READ_CATALOG = FakeCatalog(
    _FakeContract("/home/serverGeneralScript/cc_patch.py", "read"),
    _FakeContract("/home/serverGeneralScript/basic_info.sh", "read"),
    _FakeContract("/home/serverGeneralScript/exc_server_merge.sh", "write"),
)


def _report_processor(tmp_path, ai, feishu, *, timeout=1.0, environment_path=None):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    report_store = ExecutionReportStore(tmp_path / "jobs.sqlite3")
    report_store.initialize()
    processor = MessageJobProcessor(
        make_config(
            execution_interpretation=ExecutionInterpretationConfig(
                background_timeout_seconds=timeout,
                server_environments_path=str(environment_path or tmp_path / "missing.json"),
            )
        ),
        store,
        ConversationStore(4),
        ai,
        feishu,
        script_catalog=READ_CATALOG,
        report_store=report_store,
    )
    return store, report_store, processor


def _card_job(store, message_id, text, *, route_region="cn"):
    store.create_if_new(message_id, "evt_" + message_id, "oc_group", "ou_user", text)
    store.mark_awaiting_confirmation(
        message_id,
        plan_json="",
        confirmation_message_id="card_" + message_id,
        confirmation_token="token_" + message_id,
        confirmation_method="card",
        route_region=route_region,
    )
    return store.get(message_id)


def _card_detail(card):
    return card["elements"][2]["text"]["content"]


def _merge_failure(server_id):
    return MuliuExecutionResult(
        "合服 {} → 2018".format(server_id),
        [
            MuliuStepResult(
                1,
                "合服 {} 到 2018".format(server_id),
                "/home/serverGeneralScript/exc_server_merge.sh",
                [server_id, "2018", "17"],
                False,
                "start merge {}\n2026-11-02 11:40:01 ssh: connect to host 10.1.2.3 port 22: Connection refused\n"
                "exit code 255".format(server_id),
            )
        ],
        failed_step_number=1,
        failure_reason="脚本退出码非 0（exit code 255）",
    )


@pytest.mark.asyncio
async def test_read_success_delivers_first_then_ai_reads_in_background(tmp_path):
    environment_path = tmp_path / "server_environments.json"
    environment_path.write_text(
        '{"regions":{"hmt":{"name":"港澳台繁体","environments":{"weekly":["5010"]}}},"groups":{}}',
        encoding="utf-8",
    )
    ai = InterpretationAIClient("【存在】已在 5010 服 Patch 列表中找到 avatar_patch_79941.lua。")
    feishu = FakeFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu, environment_path=environment_path)
    job, _ = store.create_if_new("om_patch", "evt_patch", "oc_group", "ou_user", "5010 服务器是否存在 avatar_patch_79941 patch？")
    result = _successful_patch_result(
        """MULIU_RUN_VERSION: opaque
WORKSPACE_PATH: /data/app/muliu_ws/workspace
AI_OP_START task_id=89
password=super-secret
Authorization: Bearer bearer-secret
Cookie: session=secret-cookie
mysql://root:db-secret@10.202.28.45:3306/game
/data/app/muliu_ws/workspace/taskDir/task_89
{\"file\": \"avatar_patch_79941.lua\", \"patch_type\": \"avatar\", \"order\": 1}
AI_OP_END status=success
END"""
    )

    await processor.present_execution_result(job, result, "om_patch")
    assert len(feishu.replies) == 1
    assert feishu.replies[0][1].startswith("✅ 执行完成")
    await processor.wait_for_interpretations()

    assert len(ai.calls) == 1
    prompt = ai.calls[0][1]
    assert "avatar_patch_79941.lua" in prompt
    assert "港澳台繁体（hmt）：weekly：5010" in prompt
    for secret in ("super-secret", "bearer-secret", "secret-cookie", "db-secret", "10.202.28.45", "/data/app"):
        assert secret not in prompt
    assert "AI_OP_START" not in prompt
    assert feishu.replies[1] == ("om_patch", "【存在】已在 5010 服 Patch 列表中找到 avatar_patch_79941.lua。")
    task = report_store.get_interpretation("om_patch")
    assert task.status == "done"
    assert "super-secret" not in task.payload_json


@pytest.mark.asyncio
async def test_read_success_template_mode_never_calls_ai(tmp_path):
    ai = InterpretationAIClient()
    feishu = FakeFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    report_store.set_read_success_mode("template")
    job, _ = store.create_if_new("om_patch", "evt_patch", "oc_group", "ou_user", "查询 Patch")

    await processor.present_execution_result(job, _successful_patch_result('{"file": "a.lua"}'), "om_patch")
    await processor.wait_for_interpretations()

    assert ai.calls == []
    assert len(feishu.replies) == 1


@pytest.mark.asyncio
async def test_write_success_and_unknown_never_call_ai(tmp_path):
    ai = InterpretationAIClient()
    feishu = FakeCardFeishuClient()
    store, _report_store, processor = _report_processor(tmp_path, ai, feishu)
    write_job = _card_job(store, "om_merge", "合服")
    unknown_job = _card_job(store, "om_unknown", "合服")
    write_ok = MuliuExecutionResult(
        "合服 2213 → 2018",
        [MuliuStepResult(1, "合服", "/home/serverGeneralScript/exc_server_merge.sh", ["2213", "2018", "17"], True, "ok")],
    )
    unknown = MuliuExecutionResult("合服 2213 → 2018", [], result_unknown_reason="Worker 租约过期")

    await processor.present_execution_result(write_job, write_ok, "om_merge")
    await processor.present_execution_result(unknown_job, unknown, "om_unknown")
    await processor.wait_for_interpretations()

    assert ai.calls == []
    assert _card_detail(feishu.card_updates[0][1]).startswith("【执行完成】")
    assert feishu.card_updates[1][1]["header"]["template"] == "yellow"
    assert "请勿重复确认或重试" in _card_detail(feishu.card_updates[1][1])


@pytest.mark.asyncio
async def test_failure_miss_collects_candidate_and_same_error_on_other_server_reuses_it(tmp_path):
    ai = InterpretationAIClient("SSH 连接被拒绝：目标服 SSH 不可达，请核对目标服状态与网络。")
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    first = _card_job(store, "om_first", "合服 2213 到 2018")
    second = _card_job(store, "om_second", "合服 3001 到 2018", route_region="overseas")

    await processor.present_execution_result(first, _merge_failure("2213"), "om_first")
    first_card = feishu.card_updates[0][1]
    assert first_card["header"]["template"] == "red"
    assert "AI 正在后台分析" in _card_detail(first_card)
    await processor.wait_for_interpretations()

    assert len(ai.calls) == 1
    assert "可信终态】failed" in ai.calls[0][1]
    assert "exit code 255" in ai.calls[0][1]
    updated = feishu.card_updates[1][1]
    assert updated["header"]["template"] == "red"
    assert "AI 新分析（待人工确认）" in _card_detail(updated)
    candidates = report_store.list_patterns("candidate")
    assert len(candidates) == 1

    await processor.present_execution_result(second, _merge_failure("3001"), "om_second")
    await processor.wait_for_interpretations()

    assert len(ai.calls) == 1
    reused = _card_detail(feishu.card_updates[2][1])
    assert "AI 分析 · 未人工确认（已复用 1 次）" in reused
    assert "SSH 连接被拒绝" in reused

    report_store.set_pattern_status([candidates[0].pattern_id], "verified")
    third = _card_job(store, "om_third", "合服 4001 到 2018")
    await processor.present_execution_result(third, _merge_failure("4001"), "om_third")
    assert "已审核典型故障（命中 2 次）" in _card_detail(feishu.card_updates[3][1])
    assert "Connection refused" in feishu.card_updates[3][1]["elements"][-1]["text"]["content"]
    assert len(ai.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("include_logs", [False, True])
async def test_long_merge_failure_keeps_current_tail_on_ai_and_candidate_cards_and_in_artifacts(tmp_path, include_logs):
    ai = InterpretationAIClient("检查目标库的重复记录。")
    feishu = FakeCardFeishuClient()
    store, reports, processor = _report_processor(tmp_path, ai, feishu)
    root = "/home/serverGeneralScript/"
    for message_id in ("om_first", "om_reused"):
        job = replace(_card_job(store, message_id, "清服后合服"), include_execution_logs=include_logs)
        tail = f"本次追踪 {message_id}\nERROR: duplicate key on merge"
        result = MuliuExecutionResult(
            "清服后合服",
            [
                MuliuStepResult(1, "清服", root + "clear", [], True, "清理" * 3000),
                MuliuStepResult(2, "准备", root + "prepare", [], True, "准备完成"),
                MuliuStepResult(3, "检查", root + "check", [], True, "检查完成"),
                MuliuStepResult(4, "合服", root + "exc_server_merge.sh", [], False,
                                "进度\n" * 2000 + "token=hidden-value\n" + tail + "\nAI_OP_END status=failed"),
            ],
            failed_step_number=4, failure_reason="exit_code=1",
        )
        before = len(feishu.card_updates)
        await processor.present_execution_result(job, result, message_id)
        await processor.wait_for_interpretations()
        updates = feishu.card_updates[before:]
        assert len(updates) == (2 if message_id == "om_first" else 1)
        for _, card in updates:
            assert "失败日志片段（末尾）" in str(card)
            assert tail in card["elements"][-1]["text"]["content"]
            assert "hidden-value" not in str(card) and "清理" not in str(card)
        artifact = reports.list_artifacts([message_id])[0]
        assert artifact["report_source"] == ("ai_new" if message_id == "om_first" else "candidate_template")
        text = artifact["summary_text"]
        for title in ("1/4 ✅ 清服\n脚本：clear", "2/4 ✅ 准备\n脚本：prepare", "3/4 ✅ 检查\n脚本：check",
                      "4/4 ❌ 合服\n脚本：exc_server_merge.sh"):
            assert title in text
        assert "成功日志已省略" in text and "省略前文" in text and "hidden-value" not in text
        assert text.endswith(tail) and text.count("进度") > 1000 and text.count("清理") < 300
        assert "准备完成" in text and "检查完成" in text
    assert len(ai.calls) == 1 and "ERROR: duplicate key on merge" in ai.calls[0][1]
    assert len(feishu.replies) == (2 if include_logs else 0)
    assert all("ERROR: duplicate key on merge" in reply for _, reply in feishu.replies)


@pytest.mark.asyncio
async def test_merge_success_and_start_verification_failure_have_separate_outcomes(tmp_path):
    ai = InterpretationAIClient("核验未确认就绪，请查看本次启动的日志。")
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    job = _card_job(store, "om_verify", "合服完成后启动目标服")
    root = "/home/serverGeneralScript/"
    result = MuliuExecutionResult(
        "合服并启动目标服",
        [
            MuliuStepResult(1, "合并来源服至目标服", root + "exc_server_merge.sh", [], True, "COMBINE_STATE=succeeded"),
            MuliuStepResult(2, "启动目标服", root + "start", [], True, "successful start command output"),
            MuliuStepResult(2, "核验目标服是否起服成功", root + "basic_info.sh", [], False, "未检测到开服成功信息"),
        ],
        failed_step_number=2,
        failure_reason="脚本执行失败，exit_code=1",
    )

    await processor.present_execution_result(job, result, "om_verify")
    await processor.wait_for_interpretations()

    prompt = ai.calls[0][1]
    assert "失败环节 第 2 步 · 核验目标服是否起服成功" in prompt
    assert "已成功执行的步骤 · 合并来源服至目标服、启动目标服" in prompt
    assert "脚本：basic_info.sh" in prompt and "未检测到开服成功信息" in prompt
    assert "COMBINE_STATE=succeeded" not in prompt and "successful start command output" not in prompt
    assert report_store.list_patterns("candidate")[0].script_path == root + "basic_info.sh"
    for _, card in feishu.card_updates:
        assert "核验目标服是否起服成功" in _card_detail(card)
        assert "已成功执行的步骤 · 合并来源服至目标服、启动目标服" in _card_detail(card)


@pytest.mark.asyncio
async def test_failure_with_different_error_does_not_reuse_template(tmp_path):
    ai = InterpretationAIClient("诊断")
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    await processor.present_execution_result(_card_job(store, "om_a", "合服"), _merge_failure("2213"), "om_a")
    await processor.wait_for_interpretations()
    other = MuliuExecutionResult(
        "合服 2213 → 2018",
        [MuliuStepResult(1, "合服", "/home/serverGeneralScript/exc_server_merge.sh", ["2213", "2018", "17"], False, "配置生成失败：缺少 combine_demo_new.lua")],
        failed_step_number=1,
        failure_reason="未检测到合服完成文本",
    )

    await processor.present_execution_result(_card_job(store, "om_b", "合服"), other, "om_b")
    await processor.wait_for_interpretations()

    assert len(ai.calls) == 2
    assert len(report_store.list_patterns("candidate")) == 2


@pytest.mark.asyncio
async def test_failure_ai_timeout_keeps_trusted_card_and_marks_task(tmp_path):
    ai = InterpretationAIClient()
    ai.block = asyncio.Event()
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu, timeout=0.01)

    await processor.present_execution_result(_card_job(store, "om_t", "合服"), _merge_failure("2213"), "om_t")
    await processor.wait_for_interpretations()

    assert report_store.get_interpretation("om_t").status == "timed_out"
    assert report_store.list_patterns("candidate") == []
    final = feishu.card_updates[-1][1]
    assert final["header"]["template"] == "red"
    assert "AI 分析未完成" in _card_detail(final)
    assert "失败日志片段（末尾）" in str(final) and "Connection refused" in str(final)
    assert "10.1.2.3" not in str(final)
    assert store.get("om_t").status == "awaiting_confirmation"


@pytest.mark.asyncio
async def test_interrupted_interpretation_is_recovered_on_start(tmp_path):
    ai = InterpretationAIClient("诊断")
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    _card_job(store, "om_r", "合服")
    from src.worker_protocol import serialize_execution_result

    report_store.enqueue_interpretation("om_r", "failure", serialize_execution_result(_merge_failure("2213")))
    report_store.claim_interpretation("om_r")  # simulate a crash while running

    processor.recover_interpretations()
    await processor.wait_for_interpretations()

    assert report_store.get_interpretation("om_r").status == "done"
    assert len(ai.calls) == 1
    assert len(report_store.list_patterns("candidate")) == 1


def _lane_processor(tmp_path, limit=2):
    store = MessageJobStore(tmp_path / "lanes.sqlite3")
    store.initialize()
    queue = MessageJobQueue()
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), FakeAIClient(),
                                    FakeFeishuClient(), queue=queue, max_concurrent=limit)
    return processor, store, queue


@pytest.mark.asyncio
@pytest.mark.parametrize("chat,user", [("other", "a"), ("group", "b")])
async def test_slow_lane_uses_only_one_slot_and_preserves_user_history(tmp_path, chat, user):
    processor, store, queue = _lane_processor(tmp_path)
    started, release, answered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(history, text):
        calls.append((text, history))
        if text == "a0":
            started.set()
            await release.wait()
        return text

    async def reply(message_id, text):
        if message_id == "fast":
            answered.set()

    processor._ai_client.generate = generate
    processor._feishu_client.reply_text = reply
    for i in range(5):
        mid = f"a{i}"
        store.create_if_new(mid, mid, "group", "a", mid, chat_type="group",
                            thread_id=f"t{i}" if i else "", root_id="a0" if i else "")
        await queue.enqueue(mid)
    store.create_if_new("fast", "evt", chat, user, "fast", chat_type="group")
    processor.start()
    try:
        await asyncio.wait_for(started.wait(), 5)
        await queue.enqueue("fast")
        await asyncio.wait_for(answered.wait(), 5)
        assert store.get("fast").status == "done"
        assert calls == [("a0", []), ("fast", [])]
        release.set()
        await asyncio.wait_for(queue._queue.join(), 5)
        assert [text for text, _ in calls] == ["a0", "fast", "a1", "a2", "a3", "a4"]
        assert calls[2][1] == [{"role": "user", "content": "a0"}, {"role": "assistant", "content": "a0"}]
        assert not processor._pending_by_lane and not processor._in_flight_message_ids
    finally:
        await processor.stop()


@pytest.mark.asyncio
async def test_ready_lanes_rotate_after_failure_and_skip_duplicates(tmp_path, caplog):
    processor, store, queue = _lane_processor(tmp_path, limit=1)
    calls = []

    async def process(mid):
        calls.append(mid)
        if mid == "a1":
            raise RuntimeError("unexpected item error")

    processor.process_one = process
    for mid in ("a1", "a1", "a2", "a3", "b1", "b2", "c1"):
        store.create_if_new(mid, mid, "chat", mid[0], mid)
        await queue.enqueue(mid)
    processor.start()
    try:
        await asyncio.wait_for(queue._queue.join(), 5)
        assert calls == ["a1", "b1", "c1", "a2", "b2", "a3"]
        assert "unexpected item error" in caplog.text
        assert not processor._task.done()
    finally:
        await processor.stop()


@pytest.mark.asyncio
async def test_recovery_keeps_insert_order_without_reopening_worker_or_completed_jobs(tmp_path):
    processor, store, queue = _lane_processor(tmp_path)
    for mid in ("z", "a", "worker"):
        store.create_if_new(mid, mid, "chat", "", mid, now=100)
    store.mark_processing("z", now=100)
    store.mark_processing("worker", now=100)
    assert store.queue_read_query_for_worker("worker", "{}", "cn")
    for job in store.list_recoverable_unfinished(100, 60):
        await queue.enqueue(job.message_id)
        await queue.enqueue(job.message_id)
    processor.start()
    try:
        await asyncio.wait_for(queue._queue.join(), 5)
        await queue.enqueue("worker")
        await queue.enqueue("z")
        await asyncio.wait_for(queue._queue.join(), 5)
        assert processor._feishu_client.replies == [("z", "AI:z"), ("a", "AI:a")]
        assert store.get("worker").status == "queued_for_worker"
    finally:
        await processor.stop()


@pytest.mark.asyncio
async def test_text_confirmation_waits_for_owner_and_cannot_switch_to_older_token(tmp_path):
    processor, store, queue = _lane_processor(tmp_path)
    for mid, owner in (("older", "b"), ("current", "a")):
        store.create_if_new(mid, mid, "group", owner, mid)
        store.mark_awaiting_confirmation(mid, "{}", "prompt", "ABC123")
    store.create_if_new("slow", "evt", "group", "a", "slow")
    started, release = asyncio.Event(), asyncio.Event()

    async def process(mid):
        started.set()
        await release.wait()

    processor.process_one = process
    processor._start_claimed_confirmation = AsyncMock()
    await queue.enqueue("slow")
    for mid in ("confirm1", "confirm2"):
        await queue.enqueue_confirmation(mid, "group", "ABC123")
    processor.start()
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert store.get("current").status == "awaiting_confirmation"
        release.set()
        await asyncio.wait_for(queue._queue.join(), 5)
        processor._start_claimed_confirmation.assert_awaited_once()
        assert store.get("current").status == "confirmed"
        assert store.get("older").status == "awaiting_confirmation"
    finally:
        await processor.stop()


@pytest.mark.asyncio
async def test_stop_cancels_active_lanes_and_closes_background_admission(tmp_path):
    processor, store, queue = _lane_processor(tmp_path)
    entered = asyncio.Event()
    running, cancelled = set(), set()
    late = AsyncMock()

    async def process(mid):
        running.add(mid)
        if len(running) == 2:
            entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.add(mid)
            processor._schedule_background(late())
            processor._schedule_interpretation(mid)

    processor.process_one = process
    for mid in ("a1", "a2", "b1", "c1"):
        store.create_if_new(mid, mid, "chat", mid[0], mid)
        await queue.enqueue(mid)
    processor.start()
    for tasks in (processor._operation_tasks, processor._interpretation_tasks, processor._background_tasks):
        processor._schedule_background(asyncio.Event().wait(), tasks)
    await asyncio.wait_for(entered.wait(), 5)
    owned = [processor._task, *processor._active_lanes.values(), *processor._operation_tasks,
             *processor._interpretation_tasks, *processor._background_tasks]
    await asyncio.wait_for(processor.stop(), 5)
    await asyncio.wait_for(queue._queue.join(), 5)
    assert cancelled == running == {"a1", "b1"}
    assert all(task.cancelled() for task in owned)
    late.assert_not_awaited()
    assert not processor._active_lanes and not processor._ready_lanes and not processor._pending_by_lane
    assert not processor._operation_tasks and not processor._interpretation_tasks and not processor._background_tasks
    assert not processor._in_flight_message_ids


@pytest.mark.asyncio
async def test_stop_before_dispatched_task_starts_balances_queue(tmp_path):
    processor, store, queue = _lane_processor(tmp_path)
    store.create_if_new("m", "evt", "chat", "u", "hello")
    await queue.enqueue("m")
    processor.start()
    await asyncio.sleep(0)  # pump dispatched, but the child hasn't run yet
    assert processor._active_lanes
    await processor.stop()
    await asyncio.wait_for(queue._queue.join(), 5)
    assert not processor._active_lanes and store.get("m").status == "queued"


@pytest.mark.asyncio
async def test_member_lookup_waits_for_same_chat_refresh(tmp_path):
    processor, _, _ = _lane_processor(tmp_path)

    async def members(chat_id):
        await asyncio.sleep(0)
        return {"a": "甲", "b": "乙"}

    lister = processor._feishu_client.list_chat_member_names = AsyncMock(side_effect=members)
    assert await asyncio.gather(processor._member_name("group", "a"),
                                processor._member_name("group", "b")) == ["甲", "乙"]
    lister.assert_awaited_once_with("group")
    assert not processor._member_locks


@pytest.mark.asyncio
async def test_queue_puts_and_gets_request_items():
    queue = MessageJobQueue()

    await queue.enqueue("om_1")
    item = await queue.get()

    assert item.kind == "request"
    assert item.message_id == "om_1"
    assert item.chat_id == ""
    assert item.confirmation_token == ""


@pytest.mark.asyncio
async def test_queue_puts_and_gets_confirmation_items():
    queue = MessageJobQueue()

    await queue.enqueue_confirmation("om_confirm", "oc_group", "ABC123")
    item = await queue.get()

    assert item.kind == "confirmation"
    assert item.message_id == "om_confirm"
    assert item.chat_id == "oc_group"
    assert item.confirmation_token == "ABC123"


@pytest.mark.asyncio
async def test_background_reading_uses_interpretation_client_not_chat_client(tmp_path):
    chat_ai = InterpretationAIClient("chat")
    strong_ai = InterpretationAIClient("强模型诊断")
    feishu = FakeCardFeishuClient()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    report_store = ExecutionReportStore(tmp_path / "jobs.sqlite3")
    report_store.initialize()
    processor = MessageJobProcessor(
        make_config(
            execution_interpretation=ExecutionInterpretationConfig(server_environments_path=str(tmp_path / "missing.json"))
        ),
        store,
        ConversationStore(4),
        chat_ai,
        feishu,
        script_catalog=READ_CATALOG,
        report_store=report_store,
        interpretation_ai_client=strong_ai,
    )

    await processor.present_execution_result(_card_job(store, "om_s", "合服"), _merge_failure("2213"), "om_s")
    await processor.wait_for_interpretations()

    assert chat_ai.calls == []
    assert len(strong_ai.calls) == 1
    assert report_store.list_patterns("candidate")[0].diagnosis == "强模型诊断"


def _basic_info_failure(server_id):
    return MuliuExecutionResult(
        "查询 {} 服基础信息".format(server_id),
        [
            MuliuStepResult(
                1,
                "查询 {} 服基础信息".format(server_id),
                "/home/serverGeneralScript/basic_info.sh",
                [server_id],
                False,
                "NSLG_HOSTNUM = {}\n开服时间文件 [运行目录] 不存在或为空。\n未检测到开服成功信息".format(server_id),
            )
        ],
        failed_step_number=1,
        failure_reason="脚本执行失败，exit_code=1",
    )


@pytest.mark.asyncio
async def test_verified_warning_template_shows_query_done_with_warning_but_keeps_state(tmp_path):
    ai = InterpretationAIClient("开服时间文件缺失，服务可能未完成启动。")
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    await processor.present_execution_result(_card_job(store, "om_1", "查看7020"), _basic_info_failure("7020"), "om_1")
    await processor.wait_for_interpretations()
    pattern = report_store.list_patterns("candidate")[0]

    report_store.set_pattern_outcome(pattern.pattern_id, "warning")
    await processor.present_execution_result(_card_job(store, "om_2", "查看7021"), _basic_info_failure("7021"), "om_2")
    candidate_card = feishu.card_updates[-1][1]
    assert candidate_card["header"]["template"] == "red"  # not verified yet → still failure

    report_store.set_pattern_status([pattern.pattern_id], "verified")
    await processor.present_execution_result(_card_job(store, "om_3", "查看7022"), _basic_info_failure("7022"), "om_3")
    card = feishu.card_updates[-1][1]

    assert card["header"]["template"] == "orange"
    assert "失败日志片段（末尾）" in str(card)
    assert card["header"]["title"]["content"] == "测试服查询完成 · 服务器状态存疑"
    assert "【执行完成 · 服务器状态存疑】" in _card_detail(card)
    assert "机器判定：脚本执行失败，exit_code=1" in _card_detail(card)
    assert len(ai.calls) == 1
    rows = {row["message_id"]: row for row in report_store.list_recent_executions()}
    assert rows["om_3"]["terminal_status"] == "failed"
    assert rows["om_3"]["report_source"] == "verified_warning"


@pytest.mark.asyncio
async def test_warning_verdict_never_applies_to_write_scripts(tmp_path):
    ai = InterpretationAIClient("诊断")
    feishu = FakeCardFeishuClient()
    store, report_store, processor = _report_processor(tmp_path, ai, feishu)
    await processor.present_execution_result(_card_job(store, "om_1", "合服"), _merge_failure("2213"), "om_1")
    await processor.wait_for_interpretations()
    pattern = report_store.list_patterns("candidate")[0]
    report_store.set_pattern_outcome(pattern.pattern_id, "warning")
    report_store.set_pattern_status([pattern.pattern_id], "verified")

    await processor.present_execution_result(_card_job(store, "om_2", "合服"), _merge_failure("3001"), "om_2")

    card = feishu.card_updates[-1][1]
    assert card["header"]["template"] == "red"
    assert "已审核典型故障" in _card_detail(card)


@pytest.mark.asyncio
async def test_requester_name_is_looked_up_once_per_chat_and_stored(tmp_path):
    class MemberFeishu(FakeFeishuClient):
        def __init__(self):
            super().__init__()
            self.lookups = []

        async def list_chat_member_names(self, chat_id):
            self.lookups.append(chat_id)
            return {"ou_user": "沈涛"}

    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    feishu = MemberFeishu()
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), FakeAIClient(), feishu)
    for message_id in ("om_1", "om_2"):
        store.create_if_new(message_id, "evt_" + message_id, "oc_group", "ou_user", "你好", chat_type="group")
        job = store.get(message_id)
        await processor._remember_requester_name(job)

    unknown = store.create_if_new("om_3", "evt_3", "oc_group", "ou_other", "你好", chat_type="group")[0]
    await processor._remember_requester_name(unknown)  # within 5 min of last lookup → no refetch

    assert feishu.lookups == ["oc_group"]
    import sqlite3
    rows = dict(sqlite3.connect(tmp_path / "jobs.sqlite3").execute("select message_id, user_name from message_jobs").fetchall())
    assert rows == {"om_1": "沈涛", "om_2": "沈涛", "om_3": ""}


@pytest.mark.asyncio
async def test_requester_name_lookup_failure_never_breaks_processing(tmp_path):
    class BrokenFeishu(FakeFeishuClient):
        async def list_chat_member_names(self, chat_id):
            raise RuntimeError("99991672 no permission")

    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_group", "ou_user", "你好", chat_type="group")
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), FakeAIClient(), BrokenFeishu())

    await processor.process_one("om_1")
    await processor.wait_for_background()

    assert store.get("om_1").status == "done"


@pytest.mark.asyncio
async def test_clear_plan_pushes_prepared_then_executing_to_wecom(tmp_path):
    import json as _json

    import httpx

    from src.clear_notifier import ClearNotifier
    from src.config import ClearNotificationConfig, RuntimeConfig
    from src.muliu_plan import MuliuPlan, MuliuPlanKind, MuliuStep
    from src.muliu_planner import MuliuPlanGeneration
    from src.muliu_routing import MuliuRouteSnapshot
    from src.muliu_script_catalog import MuliuScriptCatalog

    clear_plan = MuliuPlan(
        summary="国服2213清档并启服",
        kind=MuliuPlanKind.OPERATION,
        steps=[
            MuliuStep("/home/serverGeneralScript/clear", ["2213"], "清档 2213"),
            MuliuStep("/home/serverGeneralScript/start", ["2213"], "启服 2213"),
        ],
    )

    class Planner:
        async def create_plan_with_trace(self, text):
            return MuliuPlanGeneration(plan=clear_plan, raw_responses=())

    class Firewall:
        def validate(self, plan):
            return None

    class Resolver:
        def resolve(self, plan):
            return MuliuRouteSnapshot.from_region("cn")

    class CardFeishu(FakeCardFeishuClient):
        async def reply_card(self, message_id, card):
            return "card_" + message_id

        async def list_chat_member_names(self, chat_id):
            return {"ou_user": "沈涛"}

    pushed = []
    notifier = ClearNotifier(
        ClearNotificationConfig(enabled=True, webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: pushed.append(_json.loads(request.content)) or httpx.Response(200, json={"errcode": 0})
        )),
    )
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_c", "evt_c", "oc_group", "ou_user", "国服2213清档 然后启服", chat_type="group")
    processor = MessageJobProcessor(
        make_config(runtime=RuntimeConfig(role="gateway", worker_token="t")),
        store,
        ConversationStore(4),
        FakeAIClient(),
        CardFeishu(),
        operation_planner=Planner(),
        muliu_firewall=Firewall(),
        route_resolver=Resolver(),
        script_catalog=MuliuScriptCatalog("config/muliu_script_catalog.md"),
        clear_notifier=notifier,
    )

    await processor.process_one("om_c")
    await processor.wait_for_background()
    job = store.get("om_c")
    assert job.status == "awaiting_confirmation"
    assert len(pushed) == 1
    assert pushed[0]["text"]["content"].startswith("内网：沈涛 准备清档 国服 2213 服")
    assert pushed[0]["text"]["mentioned_mobile_list"] == ["@all"]

    card = await processor.process_card_action(
        action="confirm_operation",
        request_message_id="om_c",
        confirmation_message_id=job.confirmation_message_id,
        chat_id="oc_group",
        user_id="ou_user",
        confirmation_token=job.confirmation_token,
    )
    await processor.wait_for_background()

    assert card["header"]["title"]["content"] == "测试服操作已提交"
    assert store.get("om_c").status == "queued_for_worker"
    assert len(pushed) == 2
    assert pushed[1]["text"]["content"].startswith("内网：沈涛 正在操作清档 国服 2213 服")


@pytest.mark.asyncio
async def test_non_clear_plan_and_push_failure_do_not_affect_flow(tmp_path):
    import httpx

    from src.clear_notifier import ClearNotifier
    from src.config import ClearNotificationConfig
    from src.muliu_plan import MuliuPlan, MuliuStep

    calls = []
    notifier = ClearNotifier(
        ClearNotificationConfig(enabled=True, webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(503))),
    )
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    job = store.create_if_new("om_s", "evt_s", "oc_group", "ou_user", "启服", chat_type="group")[0]
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), FakeAIClient(), FakeFeishuClient(), clear_notifier=notifier)

    processor._notify_clear("clear_prepared", job, MuliuPlan(summary="s", steps=[MuliuStep("/home/serverGeneralScript/start", ["1"], "d")]), "cn", operator_id="ou_user")
    await processor.wait_for_background()
    assert calls == []

    processor._notify_clear("clear_prepared", job, MuliuPlan(summary="s", steps=[MuliuStep("/home/serverGeneralScript/clear", ["2213"], "d")]), "cn", operator_id="ou_user")
    await processor.wait_for_background()
    assert len(calls) == 1  # 503 → logged, nothing raised


def _resume_setup(tmp_path, *, region="overseas"):
    from src.config import RuntimeConfig
    from src.muliu_plan import MuliuPlan, MuliuPlanKind, MuliuStep
    from src.muliu_routing import MuliuRouteSnapshot

    plan = MuliuPlan(
        summary="5001 清档改配置启服",
        kind=MuliuPlanKind.OPERATION,
        steps=[
            MuliuStep("/home/serverGeneralScript/clear", ["5001"], "清档 5001"),
            MuliuStep("/home/serverGeneralScript/modify_game_config.sh", ["5001", "7", "14"], "设置赛季 7 剧本 14"),
            MuliuStep("/home/serverGeneralScript/start", ["5001"], "启服 5001"),
        ],
    )

    class Firewall:
        def __init__(self):
            self.plans = []

        def validate(self, plan):
            self.plans.append(plan)

    class Resolver:
        def resolve(self, plan):
            return MuliuRouteSnapshot.from_region(region)

    from src.message_worker import _plan_to_json

    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_r", "evt_r", "oc_group", "ou_user", "海外服5001清档 切到赛季7剧本14 然后启服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_r", plan_json=_plan_to_json(plan), confirmation_message_id="card_r",
        confirmation_token="tok", confirmation_method="card", route_region="overseas",
    )
    store.mark_failed("om_r", "第 2/3 步未执行")
    firewall = Firewall()
    feishu = FakeCardFeishuClient()
    processor = MessageJobProcessor(
        make_config(runtime=RuntimeConfig(role="gateway", worker_token="t")),
        store, ConversationStore(4), FakeAIClient(), feishu,
        muliu_firewall=firewall, route_resolver=Resolver(),
    )
    result = MuliuExecutionResult(
        summary=plan.summary,
        step_results=[MuliuStepResult(1, "清档 5001", "/home/serverGeneralScript/clear", ["5001"], True, "AI_OP_END status=success\nEND")],
        failed_step_number=2,
        failure_reason="第 2/3 步「设置赛季 7 剧本 14」未执行：Muliu 请求超时",
        resumable_from_step=2,
    )
    return store, processor, feishu, firewall, result


def _resume_button(card):
    for element in card["elements"]:
        if element.get("tag") == "action":
            return element["actions"][0]
    return None


@pytest.mark.asyncio
async def test_unsubmitted_step_offers_continue_button_and_requester_resumes_once(tmp_path):
    store, processor, feishu, firewall, result = _resume_setup(tmp_path)

    await processor.present_execution_result(store.get("om_r"), result, "card_r")
    card = feishu.card_updates[-1][1]
    button = _resume_button(card)
    assert button["text"]["content"] == "继续执行剩余 2 步"
    value = button["value"]
    assert value["action"] == "resume_operation"

    async def click(user_id="ou_user", token=value["confirmation_token"]):
        return await processor.process_card_action(
            action="resume_operation", request_message_id="om_r", confirmation_message_id="card_r",
            chat_id="oc_group", user_id=user_id, confirmation_token=token,
        )

    assert await click(user_id="ou_other") is None
    assert await click(token="forged") is None
    submitted = await click()
    assert submitted["header"]["title"]["content"] == "测试服操作已提交（继续执行剩余步骤）"

    resumed = store.get("om_r-r2")
    assert resumed.status == "queued_for_worker"
    assert resumed.confirmation_message_id == "card_r" and resumed.route_region == "overseas"
    import json as _json
    steps = _json.loads(resumed.plan_json)["steps"]
    assert [s["description"] for s in steps] == ["设置赛季 7 剧本 14", "启服 5001"]
    assert len(firewall.plans) == 1
    assert await click() is None  # one-time
    assert store.get("om_r").status == "failed"


@pytest.mark.asyncio
async def test_resume_rejected_when_route_differs_and_offer_expires(tmp_path):
    store, processor, feishu, _firewall, result = _resume_setup(tmp_path, region="cn")
    await processor.present_execution_result(store.get("om_r"), result, "card_r")
    token = _resume_button(feishu.card_updates[-1][1])["value"]["confirmation_token"]

    card = await processor.process_card_action(
        action="resume_operation", request_message_id="om_r", confirmation_message_id="card_r",
        chat_id="oc_group", user_id="ou_user", confirmation_token=token,
    )
    assert card["header"]["title"]["content"] == "测试服操作未继续"
    assert store.get("om_r-r2") is None

    store.offer_resume("om_r", 2, "tok2", now=0)
    assert store.claim_resume("om_r", confirmation_message_id="card_r", chat_id="oc_group", user_id="ou_user", token="tok2", max_age_seconds=1800) is None


@pytest.mark.asyncio
async def test_failure_without_resumable_step_has_no_button(tmp_path):
    store, processor, feishu, _firewall, result = _resume_setup(tmp_path)
    from dataclasses import replace as _replace

    await processor.present_execution_result(store.get("om_r"), _replace(result, resumable_from_step=None), "card_r")

    assert _resume_button(feishu.card_updates[-1][1]) is None


@pytest.mark.asyncio
async def test_clear_notice_is_split_by_region_and_falls_back_to_default_group(tmp_path):
    import json as _json

    import httpx

    from src.clear_notifier import ClearNotifier
    from src.config import ClearNotificationConfig
    from src.muliu_plan import MuliuPlan, MuliuStep

    environment_path = tmp_path / "server_environments.json"
    environment_path.write_text(_json.dumps({
        "regions": {
            "cn": {"name": "国服", "environments": {"weekly": ["2213"]}},
            "hmt": {"name": "港澳台繁体", "environments": {"qa": ["5001", "5002"]}},
            "kr": {"name": "韩服", "environments": {"dev": ["6000"]}},
        },
        "groups": {},
    }), encoding="utf-8")
    pushed = []
    notifier = ClearNotifier(
        ClearNotificationConfig(
            enabled=True,
            webhook_url="https://hook.example/default",
            region_webhooks={"cn": "https://hook.example/cn", "hmt": "https://hook.example/hmt"},
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: pushed.append((str(request.url), _json.loads(request.content)["text"]["content"]))
            or httpx.Response(200, json={"errcode": 0})
        )),
    )
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    job = store.create_if_new("om_m", "evt_m", "oc_group", "ou_user", "多服清档", chat_type="group")[0]
    processor = MessageJobProcessor(
        make_config(execution_interpretation=ExecutionInterpretationConfig(server_environments_path=str(environment_path))),
        store, ConversationStore(4), FakeAIClient(), FakeFeishuClient(),
        script_catalog=_production_catalog(),
        clear_notifier=notifier,
    )
    plan = MuliuPlan(summary="多服清档", steps=[
        MuliuStep("/home/serverGeneralScript/clear", ["5001"], "清档 5001"),
        MuliuStep("/home/serverGeneralScript/clear", ["2213"], "清档 2213"),
        MuliuStep("/home/serverGeneralScript/clear", ["5002"], "清档 5002"),
        MuliuStep("/home/serverGeneralScript/clear", ["6000"], "清档 6000"),
    ])

    processor._notify_clear("clear_executing", job, plan, "cn", operator_id="ou_user")
    await processor.wait_for_background()

    by_url = {url: text.splitlines()[0] for url, text in pushed}
    assert by_url == {
        "https://hook.example/hmt": "内网：ou_user 正在操作清档 港澳台繁体 5001、5002 服（已确认，开始执行）",
        "https://hook.example/cn": "内网：ou_user 正在操作清档 国服 2213 服（已确认，开始执行）",
        "https://hook.example/default": "内网：ou_user 正在操作清档 韩服 6000 服（已确认，开始执行）",
    }


def _production_catalog():
    from src.muliu_script_catalog import MuliuScriptCatalog

    return MuliuScriptCatalog("config/muliu_script_catalog.md")


@pytest.mark.asyncio
async def test_region_without_webhook_and_no_default_is_skipped(tmp_path):
    import httpx

    from src.clear_notifier import ClearNotifier
    from src.config import ClearNotificationConfig

    pushed = []
    notifier = ClearNotifier(
        ClearNotificationConfig(enabled=True, region_webhooks={"cn": "https://hook.example/cn"}),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: pushed.append(r) or httpx.Response(200, json={"errcode": 0}))),
    )

    assert notifier.webhook_for_region("cn") == "https://hook.example/cn"
    assert notifier.webhook_for_region("hmt") == ""
    assert await notifier.send("t", "") is False
    assert pushed == []


@pytest.mark.asyncio
async def test_cc_group_gets_one_combined_notice_for_all_regions(tmp_path):
    import json as _json

    import httpx

    from src.clear_notifier import ClearNotifier
    from src.config import ClearNotificationConfig
    from src.muliu_plan import MuliuPlan, MuliuStep

    environment_path = tmp_path / "server_environments.json"
    environment_path.write_text(_json.dumps({
        "regions": {
            "cn": {"name": "国服", "environments": {"weekly": ["2213"]}},
            "hmt": {"name": "港澳台繁体", "environments": {"qa": ["5001", "5002"]}},
        },
        "groups": {},
    }), encoding="utf-8")
    pushed = []
    notifier = ClearNotifier(
        ClearNotificationConfig(
            enabled=True,
            webhook_url="https://hook.example/overseas",
            region_webhooks={"cn": "https://hook.example/cn"},
            cc_webhooks=("https://hook.example/qa",),
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: pushed.append((str(request.url), _json.loads(request.content)["text"]["content"]))
            or httpx.Response(200, json={"errcode": 0})
        )),
    )
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    job = store.create_if_new("om_cc", "evt_cc", "oc_group", "ou_user", "多服清档", chat_type="group")[0]
    processor = MessageJobProcessor(
        make_config(execution_interpretation=ExecutionInterpretationConfig(server_environments_path=str(environment_path))),
        store, ConversationStore(4), FakeAIClient(), FakeFeishuClient(),
        script_catalog=_production_catalog(), clear_notifier=notifier,
    )
    plan = MuliuPlan(summary="多服清档", steps=[
        MuliuStep("/home/serverGeneralScript/clear", ["2213"], "清档 2213"),
        MuliuStep("/home/serverGeneralScript/clear", ["5001"], "清档 5001"),
        MuliuStep("/home/serverGeneralScript/clear", ["5002"], "清档 5002"),
    ])

    processor._notify_clear("clear_prepared", job, plan, "cn", operator_id="ou_user")
    await processor.wait_for_background()

    first_lines = [(url, text.splitlines()[0]) for url, text in pushed]
    assert first_lines == [
        ("https://hook.example/cn", "内网：ou_user 准备清档 国服 2213 服（已生成计划，等待确认）"),
        ("https://hook.example/overseas", "内网：ou_user 准备清档 港澳台繁体 5001、5002 服（已生成计划，等待确认）"),
        ("https://hook.example/qa", "内网：ou_user 准备清档 国服 2213，港澳台繁体 5001、5002 服（已生成计划，等待确认）"),
    ]


def test_cc_webhooks_are_deduplicated_and_blank_entries_dropped(tmp_path):
    from src.config import _load_clear_notification

    config = _load_clear_notification({
        "enabled": True,
        "cc_webhooks": ["https://hook.example/qa", "https://hook.example/qa", " "],
    })

    assert config.cc_webhooks == ("https://hook.example/qa",)
