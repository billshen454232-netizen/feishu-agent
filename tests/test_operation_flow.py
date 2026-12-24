import asyncio
import json
from pathlib import Path

import pytest

from src.config import (
    AIConfig,
    AppConfig,
    BotConfig,
    ConversationConfig,
    FeishuConfig,
    JobQueueConfig,
    KnowledgeBaseConfig,
    MuliuConfig,
    RuntimeConfig,
    ServerConfig,
)
from src.conversation_log import ConversationLog
from src.conversation import ConversationStore
from src.execution_report import ExecutionReportStore, MESSAGE_ROUTING_PLANNER, MESSAGE_ROUTING_WIKI_GROUP
from src.knowledge_base import KnowledgeSearchResult, KnowledgeSource
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor
from src.muliu_executor import (
    MuliuExecutionError,
    MuliuExecutionResult,
    MuliuStepResult,
    MuliuSubmissionUnknownError,
    MuliuSubmittedError,
)
from src.hotfix_thresholds import ThresholdStore
from src.muliu_firewall import MuliuFirewall
from src.muliu_intent import MuliuIntentRouter
from src.muliu_plan import MuliuPlan, MuliuPlanKind, MuliuStep, parse_plan
from src.muliu_planner import MuliuPlanGeneration, MuliuPlanGenerationError, MuliuPlanner
from src.muliu_routing import MuliuPlanRouteResolver
from src.muliu_script_catalog import MuliuScriptCatalog, parse_call_contracts
from src.team_kb_questions import TeamKbQuestionStore


class FakePlanner:
    def __init__(self, plan):
        self.plan = plan
        self.requests = []

    async def create_plan(self, text):
        self.requests.append(text)
        return self.plan


class FakeTracePlanner(FakePlanner):
    async def create_plan_with_trace(self, text):
        self.requests.append(text)
        return MuliuPlanGeneration(
            plan=self.plan,
            raw_responses=(
                json.dumps(
                    {"kind": self.plan.kind.value, "summary": "测试", "steps": []},
                    ensure_ascii=False,
                ),
            ),
            validation_errors=(None,),
            response_stages=("initial",),
        )


class FakeCatalog:
    def read_capability_context(self):
        return "当前机器人可执行能力注册表（唯一权威）：测试合同"


class TraceFailingPlanner:
    async def create_plan_with_trace(self, _text):
        raise MuliuPlanGenerationError(
            "AI 返回的请求决策格式不合规，已自动纠正 1 次仍失败：steps 必须是数组",
            raw_responses=(
                '{"kind":"operation","summary":"检查","steps":"bad"}',
                '{"kind":"operation","summary":"检查","steps":"still-bad"}',
            ),
            validation_errors=("steps 必须是数组", "steps 必须是数组"),
            response_stages=("initial", "initial_repair"),
            repair_attempts=1,
        )


class TransportFailingPlanner:
    """Raise a raw transport error, as the AI client does on a Cloudflare 5xx."""

    async def create_plan(self, _text):
        raise RuntimeError("Server error '520 <none>' for url 'https://cli.example.com/v1/chat/completions'")


class FakeFeishuClient:
    def __init__(self):
        self.replies = []
        self.cards = []
        self.card_updates = []

    async def reply_text(self, message_id, text):
        self.replies.append((message_id, text))
        return "om_reply_{}".format(len(self.replies))

    async def reply_card(self, message_id, card):
        self.cards.append((message_id, card))
        return "om_card_{}".format(len(self.cards))

    async def update_card(self, message_id, card):
        self.card_updates.append((message_id, card))


class FailingExecutionResultDeliveryClient(FakeFeishuClient):
    async def reply_text(self, message_id, text):
        raise OSError("Feishu unavailable")


class BrokenNotifyClient(FakeFeishuClient):
    """Replying the failure card itself fails, as when Feishu is unavailable."""

    async def reply_card(self, message_id, card):
        raise OSError("Feishu unavailable")


class FakeExecutor:
    def __init__(self):
        self.plans = []

    async def execute_plan(self, plan):
        self.plans.append(plan)
        step = plan.steps[0]
        return MuliuExecutionResult(
            summary=plan.summary,
            step_results=[
                MuliuStepResult(
                    step_number=1,
                    description=step.description,
                    path=step.path,
                    args=step.args,
                    succeeded=True,
                    log="server info",
                )
            ],
        )


class FakeAIClient:
    def __init__(self):
        self.calls = []

    async def generate(self, history, prompt):
        self.calls.append((history, prompt))
        return "Patch 列表可使用资料中说明的检查模式。"


class FailingConversationLog:
    def append(self, _entry):
        raise OSError("disk unavailable")


class FakeScriptKnowledgeBase:
    def __init__(self):
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return KnowledgeSearchResult(
            hit=True,
            context="[来源: knowledge/docs/cc_patch.md]\n# cc_patch.py\nPatch 列表检查资料。",
            sources=[
                KnowledgeSource(
                    kind="script_knowledge",
                    path="knowledge/docs/cc_patch.md",
                    title="cc_patch.py",
                    score=8,
                )
            ],
        )


def make_config(*, runtime=RuntimeConfig()):
    return AppConfig(
        server=ServerConfig(),
        feishu=FeishuConfig(app_id="app", app_secret="secret"),
        ai=AIConfig(provider="openai_compatible", base_url="https://api.example.com", api_key="key", model="m"),
        conversation=ConversationConfig(),
        knowledge_base=KnowledgeBaseConfig(enabled=False),
        bot=BotConfig(),
        job_queue=JobQueueConfig(),
        runtime=runtime,
        muliu=MuliuConfig(
            script_root="/home/serverGeneralScript",
            confirmation_prefix="确认执行",
            confirmation_timeout_seconds=600,
        ),
    )


def make_plan():
    return MuliuPlan(
        summary="查询 6001 服信息",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/basic_info.sh",
                args=["6001"],
                description="查询 6001 服基础信息",
            )
        ],
        kind=MuliuPlanKind.OPERATION,
    )


def make_hotfix_plan(key, threshold_name):
    return MuliuPlan(
        summary="热更 5010 服{}为 1".format(threshold_name),
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/auto_hotfix_tool.py",
                args=["-s", "5010", "-k", key, "-v", "1"],
                description="热更 5010 服{}为 1".format(threshold_name),
            )
        ],
        kind=MuliuPlanKind.OPERATION,
    )


def make_shutdown_plan():
    return MuliuPlan(
        summary="正常关闭 5000 服",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/shutdown",
                args=["5000"],
                description="正常关闭 5000 服 game 与 Zone 服务",
            )
        ],
        kind=MuliuPlanKind.OPERATION,
    )


def make_clear_then_config_plan():
    return MuliuPlan(
        summary="清档 5000 服并改为赛季 10、剧本 5",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/clear",
                args=["5000"],
                description="清档 5000 服",
            ),
            MuliuStep(
                path="/home/serverGeneralScript/modify_game_config.sh",
                args=["5000", "10", "5"],
                description="将 5000 服改为赛季 10、剧本 5",
            ),
        ],
        kind=MuliuPlanKind.OPERATION,
    )


def make_scenario_plan():
    return MuliuPlan(
        summary="查询 6000 服当前剧本",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/basic_info.sh",
                args=["6000"],
                description="查询 6000 服当前剧本配置",
            )
        ],
        kind=MuliuPlanKind.OPERATION,
    )


def make_knowledge_plan():
    return MuliuPlan(
        summary="这是已登记的 Patch 查询能力说明，不会执行。",
        steps=[],
        kind=MuliuPlanKind.KNOWLEDGE,
    )


def make_rejected_plan():
    return MuliuPlan(
        summary="当前未登记列出所有剧本名称的查询能力。",
        steps=[],
        kind=MuliuPlanKind.REJECT,
    )


def make_clarify_plan():
    return MuliuPlan(
        summary="需要补充合法服务器编号。",
        steps=[],
        kind=MuliuPlanKind.CLARIFY,
    )


def production_firewall(config):
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    return MuliuFirewall(
        config.muliu,
        call_contracts=parse_call_contracts(catalog_path.read_text(encoding="utf-8")),
    )


def production_route_resolver():
    repository_root = Path(__file__).parents[1]
    catalog = MuliuScriptCatalog(repository_root / "config" / "muliu_script_catalog.md")
    return MuliuPlanRouteResolver(
        str(repository_root / "config" / "server_environments.json"),
        catalog.read_call_contracts(),
    )


@pytest.mark.asyncio
async def test_clear_2019_then_start_is_one_confirmed_ordered_plan(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / 'jobs.sqlite3')
    store.initialize()
    text = '国服2019清档 完成后起服'
    store.create_if_new('om_plan', 'evt', 'oc_group', 'ou_user', text, chat_type='group')
    routes = production_route_resolver()
    catalog = MuliuScriptCatalog(Path(__file__).parents[1] / 'config' / 'muliu_script_catalog.md')
    contracts = catalog.read_call_contracts()
    names = ['clear-server', 'start-server']
    prompts = []

    class AI:
        async def generate(self, history, prompt):
            prompts.append(prompt)
            return json.dumps(dict(kind='operation', summary=text, steps=[
                dict(contract=name, params={'server_id': '2019'}, description=name) for name in names]))

    planner = MuliuPlanner(AI(), catalog, 10, enable_catalog_folding=True, environment_source=routes.assets)
    feishu, executor = FakeFeishuClient(), FakeExecutor()
    processor = MessageJobProcessor(config, store, ConversationStore(4), None, feishu,
                                    operation_planner=planner, muliu_firewall=production_firewall(config),
                                    route_resolver=routes, muliu_executor=executor)
    await processor.process_one('om_plan')
    job = store.get('om_plan')
    assert len(prompts) == 2 and all('2019：已登记测试服（cn/weekly，route_region=cn）' in p for p in prompts)
    assert job.status == 'awaiting_confirmation' and job.route_region == 'cn'
    assert len(feishu.cards) == 1 and not executor.plans
    click = dict(action='confirm_operation', request_message_id='om_plan', confirmation_message_id=job.confirmation_message_id,
                 chat_id='oc_group', user_id='ou_user', confirmation_token=job.confirmation_token)
    card = await processor.process_card_action(**click)
    assert card['header']['title']['content'] == '测试服操作已提交'
    await asyncio.sleep(0)
    plan, = executor.plans
    assert [contracts.match_contract_name(s) for s in plan.steps] == names
    assert [s.args for s in plan.steps] == [['2019'], ['2019']] and plan.route_scope is None
    await processor.process_card_action(**click)
    await asyncio.sleep(0)
    assert len(executor.plans) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('fallback, explicit', [(False, False), (False, True), (True, True)])
async def test_overseas_6020_clear_config_start_one_group_card(tmp_path, fallback, explicit):
    text = '海外6020清档，改成 5赛季10剧本，起服'
    store = MessageJobStore(tmp_path / 'jobs.sqlite3')
    store.initialize()
    store.create_if_new('om_plan', 'evt', 'oc_group', 'ou_user', text, chat_type='group')
    routes = production_route_resolver()
    catalog = MuliuScriptCatalog(Path(__file__).parents[1] / 'config' / 'muliu_script_catalog.md')
    names = ['clear-server', 'modify-game-config', 'start-server']
    steps = [dict(contract=name, params=dict(server_id='6020'), description=name) for name in names]
    steps[1]['params'].update(season='5', scenario='10')
    operation = dict(kind='operation', summary=text, steps=steps)
    if explicit:
        operation['route_scope'] = 'overseas'
    prompts = []

    class AI:
        async def generate(self, history, prompt):
            prompts.append(prompt)
            if fallback and len(prompts) == 1:
                return json.dumps(dict(kind='clarify', summary='请确认修改的是本服配置还是页签', steps=[]))
            return json.dumps(operation)

    planner = MuliuPlanner(AI(), catalog, 10, enable_catalog_folding=True, catalog_fold_top_k=1,
                           environment_source=routes.assets)
    config = make_config(runtime=RuntimeConfig(role='gateway'))
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(config, store, ConversationStore(4), None, feishu,
                                    operation_planner=planner, muliu_firewall=production_firewall(config),
                                    route_resolver=routes)
    await processor.process_one('om_plan')
    job = store.get('om_plan')
    assert len(prompts) == 2 + int(fallback) and '全部已登记模式总览' in prompts[0]
    assert all('D→E→C' in p and 'modify-game-config' in p for p in prompts)
    if fallback:
        assert catalog.read() in prompts[1]
    assert job.status == 'awaiting_confirmation' and job.route_region == 'overseas'
    assert len(feishu.cards) == 1 and job.confirmation_token and 'route-overseas' in str(feishu.cards)
    assert store.claim_next_worker_job('worker') is None
    plan = parse_plan(job.plan_json)
    contracts = catalog.read_call_contracts()
    assert [contracts.match_contract_name(step) for step in plan.steps] == names
    assert plan.route_scope is None and [s.args for s in plan.steps] == [['6020'], ['6020', '5', '10'], ['6020']]


@pytest.mark.asyncio
async def test_request_creates_plan_and_waits_for_group_confirmation(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    planner = FakePlanner(make_plan())
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=planner,
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        muliu_executor=executor,
    )

    await processor.process_one("om_request")

    job = store.get("om_request")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert executor.plans == []
    assert feishu.cards[0][0] == "om_request"
    assert feishu.cards[0][1]["header"]["title"]["content"] == "待确认的测试服操作"
    actions = feishu.cards[0][1]["elements"][-1]["actions"]
    assert actions[0]["value"] == {
        "action": "confirm_operation",
        "result_display": "summary",
        "request_message_id": "om_request",
        "confirmation_token": job.confirmation_token,
    }
    assert actions[1]["value"] == {
        "action": "confirm_operation",
        "result_display": "summary_with_logs",
        "request_message_id": "om_request",
        "confirmation_token": job.confirmation_token,
    }
    assert json.loads(job.plan_json)["kind"] == "operation"
    assert json.loads(job.plan_json)["steps"][0]["args"] == ["6001"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_text", "key"),
    [
        ("给 5010 服热更剧本预选州战队人数显示阈值为 1", "faction_team_show_member_limit"),
        ("给 5010 服热更战队交换人数为 1", "faction_swap_team_member_min"),
    ],
)
async def test_registered_chinese_hotfix_routes_wait_for_card_confirmation(tmp_path, request_text, key):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_hotfix", "evt_hotfix", "oc_group", "ou_user", request_text, chat_type="group")
    thresholds = ThresholdStore(tmp_path / "jobs.sqlite3")
    thresholds.initialize()
    registered = thresholds.get(key)
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        # The real planner expands key-form hotfix steps through the Gateway registry before returning.
        operation_planner=FakePlanner(thresholds.expand_plan(
            make_hotfix_plan(key, request_text.split("热更", 1)[1].rsplit("为", 1)[0])
        )),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        muliu_executor=executor,
    )

    await processor.process_one("om_hotfix")

    job = store.get("om_hotfix")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert executor.plans == []
    assert [step["args"] for step in json.loads(job.plan_json)["steps"]] == [
        ["-s", "5010", "-k", registered["field_name"], "--table", registered["table_name"], "-v", "1", "--patch-type", side]
        for side in ("common", "client_avatar")
    ]
    assert feishu.cards[0][1]["elements"][0]["text"]["content"] == json.loads(job.plan_json)["summary"]


@pytest.mark.asyncio
async def test_shutdown_request_waits_for_confirmation_without_executing(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    request = "正常关闭 5000 服"
    store.create_if_new("om_shutdown", "evt_shutdown", "oc_group", "ou_user", request, chat_type="group")
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakePlanner(make_shutdown_plan()),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        muliu_executor=executor,
    )

    await processor.process_one("om_shutdown")

    job = store.get("om_shutdown")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert executor.plans == []
    assert json.loads(job.plan_json) == {
        "kind": "operation",
        "summary": "正常关闭 5000 服",
        "steps": [
            {
                "path": "/home/serverGeneralScript/shutdown",
                "args": ["5000"],
                "description": "正常关闭 5000 服 game 与 Zone 服务",
            }
        ],
    }
    assert feishu.cards[0][0] == "om_shutdown"
    assert feishu.cards[0][1]["header"]["title"]["content"] == "待确认的测试服操作"


@pytest.mark.asyncio
async def test_ordered_registered_operations_wait_for_one_confirmation(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    request = "5000 服清档，然后改为赛季 10、剧本 5"
    store.create_if_new("om_combo", "evt_combo", "oc_group", "ou_user", request, chat_type="group")
    plan = make_clear_then_config_plan()
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakePlanner(plan),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        muliu_executor=executor,
    )

    await processor.process_one("om_combo")

    job = store.get("om_combo")
    assert job.status == "awaiting_confirmation"
    assert executor.plans == []
    card_text = str(feishu.cards[0][1])
    assert "1/2 清档 5000 服" in card_text
    assert "2/2 将 5000 服改为赛季 10、剧本 5" in card_text
    assert json.loads(job.plan_json)["steps"] == [
        {"path": "/home/serverGeneralScript/clear", "args": ["5000"], "description": "清档 5000 服"},
        {
            "path": "/home/serverGeneralScript/modify_game_config.sh",
            "args": ["5000", "10", "5"],
            "description": "将 5000 服改为赛季 10、剧本 5",
        },
    ]


@pytest.mark.asyncio
async def test_operation_plan_is_written_to_human_readable_log(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    planner = FakePlanner(make_plan())
    feishu = FakeFeishuClient()
    log_directory = tmp_path / "conversation-logs"
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=planner,
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        conversation_log=ConversationLog(log_directory),
    )

    await processor.process_one("om_request")

    log_files = list(log_directory.glob("*.md"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "执行计划生成" in content
    assert "查询 6001 服" in content
    assert "最终状态：计划已通过本地校验与防火墙检查，正在等待原请求人在交互卡片中确认。" in content


@pytest.mark.asyncio
async def test_log_write_failure_does_not_fail_operation_reply(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakePlanner(make_plan()),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        conversation_log=FailingConversationLog(),
    )

    await processor.process_one("om_request")

    assert store.get("om_request").status == "awaiting_confirmation"
    assert feishu.cards[0][0] == "om_request"


@pytest.mark.asyncio
async def test_rejected_plan_writes_raw_ai_outputs_and_validation_errors(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    feishu = FakeFeishuClient()
    log_directory = tmp_path / "conversation-logs"
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=TraceFailingPlanner(),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        conversation_log=ConversationLog(log_directory),
    )

    await processor.process_one("om_request")

    assert store.get("om_request").status == "done"
    assert "未执行" in feishu.replies[0][1]
    log_files = list(log_directory.glob("*.md"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "执行计划拒绝" in content
    assert "#### AI 第 1 次输出（初始决策）" in content
    assert "#### AI 第 2 次输出（初始决策格式修复）" in content
    assert content.count("- 本地校验：未通过：steps 必须是数组") == 2
    assert "最终状态：计划已拒绝，未进入 Muliu 执行。" in content


@pytest.mark.asyncio
async def test_registry_knowledge_decision_answers_without_confirmation(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    question = "我要怎么查询某个服务器现在的 Patch 列表？"
    store.create_if_new("om_question", "evt_question", "oc_group", "ou_user", question, chat_type="group")
    planner = FakeTracePlanner(make_knowledge_plan())
    feishu = FakeFeishuClient()
    ai = FakeAIClient()
    script_knowledge = FakeScriptKnowledgeBase()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=ai,
        feishu_client=feishu,
        operation_planner=planner,
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        script_knowledge_base=script_knowledge,
        script_catalog=FakeCatalog(),
        intent_router=MuliuIntentRouter(),
    )

    await processor.process_one("om_question")

    job = store.get("om_question")
    assert job is not None
    assert job.status == "done"
    assert planner.requests == [question]
    assert script_knowledge.queries == [question]
    assert len(ai.calls) == 1
    assert "不得生成执行计划" in ai.calls[0][1]
    assert "knowledge/docs/cc_patch.md" in ai.calls[0][1]
    card = feishu.cards[0][1]
    body = card["elements"][0]["text"]["content"]
    assert feishu.replies == [] and card["header"]["title"]["content"] == "📚 脚本资料问答"
    assert "确认执行" not in body and body.startswith("📚 以下回答基于当前执行注册表和本地脚本资料生成。")
    buttons = card["elements"][2]["actions"]
    assert [b["value"] for b in buttons] == [{"action": "qa_feedback", "request_message_id": feishu.cards[0][0], "vote": v}
                                             for v in ("up", "down")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("chat_id", "text", "expected_question"), [
    ("oc_wiki", "列出所有剧本的名字", "列出所有剧本的名字"),
    ("oc_wiki", "Weekly GVG 停服", "Weekly GVG 停服"),
    ("oc_ops", "问题 列出所有剧本的名字", "列出所有剧本的名字"),
    ("oc_ops", "查询 6001 服信息", None),
])
async def test_wiki_group_bypasses_planner_and_operation_entrypoints(tmp_path, chat_id, text, expected_question):
    config = make_config(runtime=RuntimeConfig(role="gateway"))
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    questions = TeamKbQuestionStore(tmp_path / "jobs.sqlite3")
    questions.initialize()
    reports = ExecutionReportStore(tmp_path / "jobs.sqlite3")
    reports.initialize()
    reports.set_message_routing_groups({"oc_wiki": "wiki", "oc_ops": "operations"})
    reports.set_message_routing_mode(MESSAGE_ROUTING_WIKI_GROUP)
    store.create_if_new("om_route", "evt_route", chat_id, "ou_user", text, chat_type="group")
    feishu = FakeFeishuClient()
    planner = FakeTracePlanner(make_rejected_plan())
    processor = MessageJobProcessor(
        config, store, ConversationStore(4), FakeAIClient(), feishu,
        operation_planner=planner, team_kb_questions=questions, report_store=reports,
    )

    await processor.process_one("om_route")

    if expected_question is None:
        assert planner.requests == [text]
        assert questions.claim() == []
    else:
        assert planner.requests == []
        assert [question["text"] for question in questions.claim()] == [expected_question]
        assert not feishu.cards and not feishu.replies
        assert store.get("om_route").status == "done"

    if chat_id == "oc_wiki" and text.startswith("列出"):
        reports.set_message_routing_groups({"oc_new_wiki": "wiki", "oc_wiki": "operations"})
        assert not processor.is_wiki_only_chat("oc_wiki")
        assert processor.is_wiki_only_chat("oc_new_wiki")
        reports.set_message_routing_mode(MESSAGE_ROUTING_PLANNER)
        assert not processor.is_wiki_only_chat("oc_new_wiki")
        store.create_if_new("om_rollback", "evt_rollback", "oc_new_wiki", "ou_user", text, chat_type="group")
        await processor.process_one("om_rollback")
        assert planner.requests == [text]
        assert questions.claim() == []
        assert feishu.replies and feishu.replies[0][0] == "om_rollback"


@pytest.mark.asyncio
async def test_external_operation_reject_still_shows_contract_rejection(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    request = "执行未登记的脚本列出所有剧本"
    store.create_if_new("om_reject", "evt_reject", "oc_group", "ou_user", request, chat_type="group")
    feishu = FakeFeishuClient()
    script_knowledge = FakeScriptKnowledgeBase()
    processor = MessageJobProcessor(
        config, store, ConversationStore(4), FakeAIClient(), feishu,
        operation_planner=FakeTracePlanner(make_rejected_plan()),
        muliu_firewall=production_firewall(config), route_resolver=production_route_resolver(),
        script_knowledge_base=script_knowledge, script_catalog=FakeCatalog(), intent_router=MuliuIntentRouter(),
    )

    await processor.process_one("om_reject")

    assert store.get("om_reject").status == "done"
    assert script_knowledge.queries == []
    assert feishu.replies == [("om_reject", "❌ 未执行\n原因：当前未登记列出所有剧本名称的查询能力。")]


@pytest.mark.asyncio
async def test_registry_knowledge_decision_writes_sources_and_stages_to_log(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    question = "我要怎么查询某个服务器现在的 Patch 列表？"
    store.create_if_new("om_question", "evt_question", "oc_group", "ou_user", question, chat_type="group")
    feishu = FakeFeishuClient()
    log_directory = tmp_path / "conversation-logs"
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=FakeAIClient(),
        feishu_client=feishu,
        operation_planner=FakeTracePlanner(make_knowledge_plan()),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        script_knowledge_base=FakeScriptKnowledgeBase(),
        script_catalog=FakeCatalog(),
        intent_router=MuliuIntentRouter(),
        conversation_log=ConversationLog(log_directory),
    )

    await processor.process_one("om_question")

    log_files = list(log_directory.glob("*.md"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "脚本资料问答" in content
    assert question in content
    assert "knowledge/docs/cc_patch.md" in content
    assert "#### AI 第 1 次输出（初始决策）" in content


@pytest.mark.asyncio
async def test_targeted_request_bypasses_script_knowledge_and_creates_plan(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    request = "查询 2003 服当前 Patch 列表"
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", request, chat_type="group")
    planner = FakePlanner(make_plan())
    feishu = FakeFeishuClient()
    ai = FakeAIClient()
    script_knowledge = FakeScriptKnowledgeBase()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=ai,
        feishu_client=feishu,
        operation_planner=planner,
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        script_knowledge_base=script_knowledge,
        intent_router=MuliuIntentRouter(),
    )

    await processor.process_one("om_request")

    job = store.get("om_request")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert script_knowledge.queries == []
    assert planner.requests == [request]
    assert ai.calls == []
    assert feishu.cards[0][0] == "om_request"


@pytest.mark.asyncio
async def test_targeted_live_scenario_question_bypasses_knowledge_and_waits_for_confirmation(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    request = "6000服现在是什么剧本？"
    store.create_if_new("om_scenario", "evt_scenario", "oc_group", "ou_user", request, chat_type="group")
    planner = FakePlanner(make_scenario_plan())
    feishu = FakeFeishuClient()
    ai = FakeAIClient()
    script_knowledge = FakeScriptKnowledgeBase()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=ai,
        feishu_client=feishu,
        operation_planner=planner,
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        script_knowledge_base=script_knowledge,
        intent_router=MuliuIntentRouter(),
    )

    await processor.process_one("om_scenario")

    job = store.get("om_scenario")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert script_knowledge.queries == []
    assert planner.requests == [request]
    assert ai.calls == []
    assert json.loads(job.plan_json) == {
        "kind": "operation",
        "summary": "查询 6000 服当前剧本",
        "steps": [
            {
                "path": "/home/serverGeneralScript/basic_info.sh",
                "args": ["6000"],
                "description": "查询 6000 服当前剧本配置",
            }
        ],
    }
    assert feishu.cards[0][0] == "om_scenario"
    assert "当前剧本" in str(feishu.cards[0][1])


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [make_clarify_plan(), MuliuPlan(
    summary="当前能力未登记。",
    steps=[],
    kind=MuliuPlanKind.REJECT,
)])
async def test_non_operation_decisions_do_not_create_confirmation_tokens(tmp_path, decision):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "执行未知操作", chat_type="group")
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakeTracePlanner(decision),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
    )

    await processor.process_one("om_request")

    job = store.get("om_request")
    assert job is not None
    assert job.status == "done"
    assert job.confirmation_token == ""
    assert "确认执行" not in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_private_operation_is_rejected_without_confirmation_token(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_private", "evt_private", "oc_p2p", "ou_user", "查询 6001 服", chat_type="p2p")
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakeTracePlanner(make_plan()),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
    )

    await processor.process_one("om_private")

    job = store.get("om_private")
    assert job is not None
    assert job.status == "done"
    assert job.confirmation_token == ""
    assert "只能在群内发起并确认" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_unknown_legacy_chat_type_is_rejected_without_confirmation_token(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_legacy", "evt_legacy", "oc_legacy", "ou_user", "查询 6001 服")
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakeTracePlanner(make_plan()),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
    )

    await processor.process_one("om_legacy")

    job = store.get("om_legacy")
    assert job is not None
    assert job.status == "done"
    assert job.confirmation_token == ""
    assert "无法确认该请求来自可执行的群聊" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_matching_confirmation_executes_stored_plan(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_plan",
        confirmation_token="ABC123",
    )
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=executor,
    )

    handled = await processor.process_confirmation("oc_group", "ABC123", "om_confirm")
    await asyncio.sleep(0)
    repeated = await processor.process_confirmation("oc_group", "ABC123", "om_confirm_again")

    assert handled is True
    assert repeated is False
    assert len(executor.plans) == 1
    assert store.get("om_request").status == "done"
    assert feishu.replies[0][0] == "om_confirm"
    assert "执行完成" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_card_confirmation_claims_stored_plan_and_updates_original_card(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        confirmation_method="card",
    )
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=executor,
    )

    card = await processor.process_card_action(
        action="confirm_operation",
        request_message_id="om_request",
        confirmation_message_id="om_card",
        chat_id="oc_group",
        user_id="ou_requester",
        confirmation_token="ABC123",
    )
    await asyncio.sleep(0)

    assert card["header"]["title"]["content"] == "测试服操作已提交"
    assert len(executor.plans) == 1
    assert store.get("om_request").status == "done"
    assert feishu.card_updates[0][0] == "om_card"
    assert feishu.card_updates[0][1]["header"]["title"]["content"] == "测试服操作已完成"
    assert "【执行完成】" in feishu.card_updates[0][1]["elements"][2]["text"]["content"]
    assert "执行明细：" not in feishu.card_updates[0][1]["elements"][2]["text"]["content"]
    assert feishu.replies == []


@pytest.mark.asyncio
async def test_card_confirmation_with_logs_replies_with_execution_detail(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        confirmation_method="card",
    )
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=FakeExecutor(),
    )

    await processor.process_card_action(
        action="confirm_operation",
        request_message_id="om_request",
        confirmation_message_id="om_card",
        chat_id="oc_group",
        user_id="ou_requester",
        confirmation_token="ABC123",
        include_execution_logs=True,
    )
    await asyncio.sleep(0)

    assert store.get("om_request").include_execution_logs is True
    assert feishu.replies[0][0] == "om_card"
    assert "执行完成" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_text_confirmation_in_gateway_mode_acknowledges_queued_worker_plan(tmp_path):
    config = make_config(runtime=RuntimeConfig(role="gateway", worker_token="worker-token"))
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        confirmation_method="text",
        route_region="overseas",
    )
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=None,
    )

    assert await processor.process_confirmation("oc_group", "ABC123", "om_confirm") is True

    assert store.get("om_request").status == "queued_for_worker"
    assert store.get("om_request").route_region == "overseas"
    assert len(feishu.replies) == 1
    assert feishu.replies[0][0] == "om_confirm"
    assert "已排入内网 Muliu Worker 队列" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_gateway_card_confirmation_with_missing_route_is_not_reported_as_submitted(tmp_path):
    config = make_config(runtime=RuntimeConfig(role="gateway", worker_token="worker-token"))
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        confirmation_method="card",
    )
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=None,
    )

    card = await processor.process_card_action(
        action="confirm_operation",
        request_message_id="om_request",
        confirmation_message_id="om_card",
        chat_id="oc_group",
        user_id="ou_requester",
        confirmation_token="ABC123",
    )

    assert store.get("om_request").status == "failed"
    assert card["header"]["title"]["content"] == "测试服操作未提交"
    assert card["header"]["template"] == "red"
    assert "未进入内网 Worker 队列" in str(card)


@pytest.mark.asyncio
async def test_card_confirmation_from_another_member_is_rejected_without_execution(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({"kind": "operation", "summary": "查询", "steps": []}),
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
    )
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=FakeFeishuClient(),
        muliu_executor=executor,
    )

    card = await processor.process_card_action(
        action="confirm_operation",
        request_message_id="om_request",
        confirmation_message_id="om_card",
        chat_id="oc_group",
        user_id="ou_other",
        confirmation_token="ABC123",
    )

    assert card is None
    assert executor.plans == []
    assert store.get("om_request").status == "awaiting_confirmation"


@pytest.mark.asyncio
async def test_card_cancellation_prevents_execution_and_returns_status_card(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "关闭 5000 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({"kind": "operation", "summary": "关闭 5000 服", "steps": []}),
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
    )
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=FakeFeishuClient(),
        muliu_executor=executor,
    )

    card = await processor.process_card_action(
        action="cancel_operation",
        request_message_id="om_request",
        confirmation_message_id="om_card",
        chat_id="oc_group",
        user_id="ou_requester",
        confirmation_token="ABC123",
    )

    assert card["header"]["title"]["content"] == "测试服操作已取消"
    assert store.get("om_request").status == "cancelled"
    assert executor.plans == []


@pytest.mark.asyncio
async def test_confirmed_long_operation_does_not_block_other_message_processing(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_plan",
        confirmation_token="ABC123",
    )
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingExecutor:
        async def execute_plan(self, _plan):
            started.set()
            await release.wait()
            return MuliuExecutionResult(summary="查询 6001 服信息", step_results=[])

    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=FakeFeishuClient(),
        muliu_executor=BlockingExecutor(),
    )

    assert await processor.process_confirmation("oc_group", "ABC123", "om_confirm") is True
    await started.wait()
    assert store.get("om_request").status == "submission_in_progress"

    await processor.process_one("missing-message")

    release.set()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_submission_error_before_muliu_acceptance_is_reported_as_not_executed(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_plan",
        confirmation_token="ABC123",
    )

    class FailingExecutor:
        async def execute_plan(self, _plan):
            raise MuliuExecutionError("保存执行参数失败")

    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=FailingExecutor(),
    )

    assert await processor.process_confirmation("oc_group", "ABC123", "om_confirm") is True
    await asyncio.sleep(0)

    assert store.get("om_request").status == "failed"
    assert "未执行" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_submission_response_loss_is_reported_as_result_unknown(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_plan",
        confirmation_token="ABC123",
    )

    class ResponseLostExecutor:
        async def execute_plan(self, _plan):
            raise MuliuSubmittedError(
                MuliuSubmissionUnknownError("提交响应丢失；远端可能已开始执行"),
                submitted=True,
            )

    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=ResponseLostExecutor(),
    )

    assert await processor.process_confirmation("oc_group", "ABC123", "om_confirm") is True
    await asyncio.sleep(0)

    job = store.get("om_request")
    assert job.status == "submitted_result_unknown"
    assert "已提交，结果尚未核验" in feishu.replies[0][1]
    assert "请勿重复确认或重试" in feishu.replies[0][1]


@pytest.mark.asyncio
async def test_execution_result_delivery_failure_preserves_confirmed_outcome(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_plan",
        confirmation_token="ABC123",
    )
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=FailingExecutionResultDeliveryClient(),
        muliu_executor=FakeExecutor(),
    )

    assert await processor.process_confirmation("oc_group", "ABC123", "om_confirm") is True
    await asyncio.sleep(0)

    assert store.get("om_request").status == "done"


@pytest.mark.asyncio
async def test_execution_result_is_written_to_human_readable_log(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    plan = make_plan()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json=json.dumps({
            "kind": plan.kind.value,
            "summary": plan.summary,
            "steps": [{"path": plan.steps[0].path, "args": plan.steps[0].args, "description": plan.steps[0].description}],
        }),
        confirmation_message_id="om_plan",
        confirmation_token="ABC123",
    )
    log_directory = tmp_path / "conversation-logs"
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=FakeFeishuClient(),
        muliu_executor=FakeExecutor(),
        conversation_log=ConversationLog(log_directory),
    )

    handled = await processor.process_confirmation("oc_group", "ABC123", "om_confirm")
    await asyncio.sleep(0)

    assert handled is True
    log_files = list(log_directory.glob("*.md"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "执行结果" in content
    assert "最终状态：执行结果已回传飞书" in content


@pytest.mark.asyncio
async def test_wrong_confirmation_token_does_not_execute(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        muliu_executor=executor,
    )

    handled = await processor.process_confirmation("oc_group", "WRONG", "om_confirm")

    assert handled is False
    assert executor.plans == []
    assert feishu.replies == []


@pytest.mark.asyncio
async def test_batch_environment_version_query_passes_firewall_and_waits_for_confirmation(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_batch", "evt_batch", "oc_group", "ou_user", "查看海外所有DEV环境服务器代码版本", chat_type="group")
    batch_plan = MuliuPlan(
        summary="批量查询海外所有DEV环境服务器代码版本",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/batch_server_query.py",
                args=["--servers", "5000,5001,5500,6000,6001,7001,7002", "--label", "海外所有DEV环境"],
                description="并发查询 5000,5001,5500,6000,6001,7001,7002 服务器代码版本",
            )
        ],
        kind=MuliuPlanKind.OPERATION,
    )
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakePlanner(batch_plan),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        muliu_executor=executor,
    )

    await processor.process_one("om_batch")

    job = store.get("om_batch")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert executor.plans == []
    assert len(feishu.cards) == 1
    assert "batch_server_query.py" in str(feishu.cards[0][1])
    assert "--servers 5000,5001,5500,6000,6001,7001,7002" in str(feishu.cards[0][1])
    assert "海外所有DEV环境" in str(feishu.cards[0][1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_scope", "route_label", "route_identifier"),
    [
        ("cn", "国服", "route-cn"),
        ("overseas", "海外服", "route-overseas"),
    ],
)
async def test_scenario_lookup_plan_passes_firewall_and_waits_for_confirmation(
    tmp_path,
    route_scope,
    route_label,
    route_identifier,
):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new(
        "om_ssinfo",
        "evt_ssinfo",
        "oc_group",
        "ou_user",
        "查询 {}所有剧本为 2001 的服务器".format(route_label),
        chat_type="group",
    )
    ssinfo_plan = MuliuPlan(
        summary="查询 {} 2001 剧本的所有服务器".format(route_label),
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/basic_info.sh",
                args=["ssinfo", "2001"],
                description="查询 {}范围内归属 2001 剧本的所有服务器信息".format(route_label),
            )
        ],
        kind=MuliuPlanKind.OPERATION,
        route_scope=route_scope,
    )
    feishu = FakeFeishuClient()
    executor = FakeExecutor()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=FakePlanner(ssinfo_plan),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
        muliu_executor=executor,
    )

    await processor.process_one("om_ssinfo")

    job = store.get("om_ssinfo")
    assert job is not None
    assert job.status == "awaiting_confirmation"
    assert job.route_region == route_scope
    assert json.loads(job.plan_json)["route_scope"] == route_scope
    assert executor.plans == []
    assert len(feishu.cards) == 1
    card_text = str(feishu.cards[0][1])
    assert "basic_info.sh" in card_text
    assert "ssinfo" in card_text
    assert "2001" in card_text
    assert route_label in card_text
    assert route_identifier in card_text


@pytest.mark.asyncio
async def test_unexpected_planner_failure_replies_with_failure_card(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=TransportFailingPlanner(),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
    )

    await processor.process_one("om_request")

    job = store.get("om_request")
    assert job.status == "failed"
    assert feishu.replies == []
    assert len(feishu.cards) == 1
    message_id, card = feishu.cards[0]
    assert message_id == "om_request"
    assert card["header"]["template"] == "red"
    assert card["header"]["title"]["content"] == "任务未能执行"
    body = str(card["elements"])
    assert "AI 服务暂时不可用" in body
    assert "520" not in body
    assert "cli.example.com" not in body


@pytest.mark.asyncio
async def test_failure_notification_failure_keeps_job_failed_and_does_not_raise(tmp_path):
    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt_request", "oc_group", "ou_user", "查询 6001 服", chat_type="group")
    feishu = BrokenNotifyClient()
    processor = MessageJobProcessor(
        config,
        store,
        ConversationStore(4),
        ai_client=None,
        feishu_client=feishu,
        operation_planner=TransportFailingPlanner(),
        muliu_firewall=production_firewall(config),
        route_resolver=production_route_resolver(),
    )

    await processor.process_one("om_request")

    job = store.get("om_request")
    assert job.status == "failed"
    assert "520" in (job.last_error or "")




@pytest.mark.asyncio
async def test_knowledge_answer_is_recorded_for_review_and_archive_is_reused(tmp_path):
    from src.qa_library import QaService, QaStore

    config = make_config()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    qa_store = QaStore(tmp_path / "jobs.sqlite3")
    qa_store.initialize()
    feishu = FakeFeishuClient()
    ai = FakeAIClient()
    processor = MessageJobProcessor(
        config, store, ConversationStore(4), ai_client=ai, feishu_client=feishu,
        operation_planner=FakeTracePlanner(make_knowledge_plan()),
        muliu_firewall=production_firewall(config), route_resolver=production_route_resolver(),
        script_knowledge_base=FakeScriptKnowledgeBase(), script_catalog=FakeCatalog(), intent_router=MuliuIntentRouter(),
        qa_service=QaService(answer_client=ai, knowledge_base=FakeScriptKnowledgeBase(),
                             capability_context=FakeCatalog().read_capability_context, store=qa_store),
    )
    question = "我要怎么查询某个服务器现在的 Patch 列表？"
    store.create_if_new("om_q1", "evt_q1", "oc_group", "ou_user", question, chat_type="group")

    await processor.process_one("om_q1")

    record = qa_store.get_record("om_q1")
    assert record["status"] == "pending" and record["question"] == question
    assert record["sources"]["docs"] == ["knowledge/docs/cc_patch.md"]

    qa_store.add_archive(source_message_id="om_q1", canonical_question=question, answer="用 cc_patch.py -s <服号> -ck 查询。",
                         category="查询", keywords="patch, 补丁", scripts="cc_patch.py", catalog_digest="", operator="me")
    calls_before = len(ai.calls)
    store.create_if_new("om_q2", "evt_q2", "oc_group", "ou_user", question, chat_type="group")

    await processor.process_one("om_q2")

    assert len(ai.calls) == calls_before  # planner is faked; the identical question skipped the answer AI call
    assert feishu.cards[-1][1]["elements"][0]["text"]["content"].startswith("📚 以下为已审核答案（问答 #1）")
    assert qa_store.get_record("om_q2")["status"] == "reused"
