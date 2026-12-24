import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.muliu_catalog_index import CatalogRecallHintStore
from src.muliu_plan import MuliuPlan, MuliuPlanError, MuliuPlanKind, MuliuStep
from src.muliu_planner import MuliuPlanGenerationError, MuliuPlanner, convert_time_arguments
from src.muliu_routing import MuliuRoutingError
from src.server_environments import ServerEnvironments
from src.muliu_script_catalog import (
    MuliuCallContract, MuliuCallContractError, MuliuCallContracts, MuliuScriptCatalog, parse_call_contracts,
)
from src.utils import time_text


CONTRACT_CATALOG = """
# Muliu 测试服执行调用合同

<!-- MULIU_CALL_CONTRACTS
{
  "max_plan_steps": 10,
  "contracts": [
    {
      "name": "basic-server-info",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": ["{server_id}"],
      "variables": {"server_id": "[0-9]{3,8}"},
      "runner": "bash",
      "risk": "read"
    },
    {
      "name": "single-server-patch-list-check",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": ["-s", "{server_id}", "-ck"],
      "variables": {"server_id": "[0-9]{3,8}"},
      "runner": "python3.7",
      "risk": "read"
    }
  ]
}
MULIU_CALL_CONTRACTS -->
"""


class FakeCatalog:
    def read(self):
        return CONTRACT_CATALOG

    def read_call_contracts(self):
        return parse_call_contracts(CONTRACT_CATALOG)


class FakeAIClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []

    async def generate(self, history, prompt):
        self.prompts.append((history, prompt))
        if self.responses:
            return self.responses.pop(0)
        marker = "候选决策：\n---\n"
        candidate_start = prompt.index(marker) + len(marker)
        candidate_end = prompt.index("\n---", candidate_start)
        return prompt[candidate_start:candidate_end]


VALID_PATCH_PLAN = """
{
  "kind": "operation",
  "summary": "检查 6001 服补丁状态",
  "steps": [
    {
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": ["-s", "6001", "-ck"],
      "description": "检查 6001 服补丁状态"
    }
  ]
}
"""


class SingleReadCatalog:
    def __init__(self):
        self.text = (Path(__file__).parents[1] / 'config' / 'muliu_script_catalog.md').read_text(encoding='utf-8')
        self.reads = 0

    def read(self):
        self.reads += 1
        assert self.reads == 1
        return self.text


def decision(kind):
    return json.dumps({'kind': kind, 'summary': 'example', 'steps': []})


def assert_trace(trace, responses, stages, attempts):
    assert trace.raw_responses == tuple(responses)
    assert trace.response_stages == tuple(stages)
    assert len(trace.validation_errors) == len(trace.ai_calls) == len(responses) == len(stages)
    assert trace.repair_attempts == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['operation', 'knowledge', 'team_kb'])
async def test_folded_pass_uses_full_contracts_without_fallback(kind):
    # The patch contract is deliberately outside the recalled shutdown section.
    raw = VALID_PATCH_PLAN if kind == 'operation' else decision(kind)
    responses = [raw, raw]
    ai = FakeAIClient(responses)
    catalog = SingleReadCatalog()
    planner = MuliuPlanner(ai, catalog, 10, enable_catalog_folding=True, catalog_fold_top_k=1)
    result = await planner.create_plan_with_trace('关服')
    assert result.plan.kind.value == kind
    assert_trace(result, responses, ['initial', 'semantic_review'][:len(responses)], 0)
    for _, prompt in ai.prompts:
        assert '全部已登记模式总览' in prompt and '### 模式 H：' not in prompt
        assert all(not c.path.endswith('cc_patch.py') for c in parse_call_contracts(prompt).contracts)


@pytest.mark.asyncio
@pytest.mark.parametrize('rejected', [True, False])
async def test_folded_fallback_shares_snapshot_and_expands_once(rejected):
    first = [decision('reject')] * 2 if rejected else ['invalid', 'bad repair']
    operation = json.loads(VALID_PATCH_PLAN)
    operation['steps'] = operation['steps'][0]
    responses = first + ['bad full', VALID_PATCH_PLAN, json.dumps(operation)]
    catalog = SingleReadCatalog()
    ai = FakeAIClient(responses)
    expanded = []

    def expand(plan):
        expanded.append(plan)
        return plan

    planner = MuliuPlanner(ai, catalog, 10, plan_expander=expand, enable_catalog_folding=True)
    result = await planner.create_plan_with_trace('关服')
    assert expanded == [result.plan] and result.normalized_single_step
    assert result.plan.kind is MuliuPlanKind.OPERATION
    assert_trace(result, responses, [
        'initial', 'semantic_review' if rejected else 'initial_repair',
        'full_fallback_initial', 'full_fallback_initial_repair', 'full_fallback_semantic_review',
    ], 1 if rejected else 2)
    assert all('全部已登记模式总览' in prompt for _, prompt in ai.prompts[:2])
    assert all(catalog.text in prompt for _, prompt in ai.prompts[2:])
    assert [bool(x) for x in result.validation_errors] == [not rejected, not rejected, True, False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize('repair', [False, True])
@pytest.mark.parametrize('success', [False, True])
async def test_folded_clarify_retries_once_without_reviewing_clarifications(repair, success):
    first = (['invalid'] if repair else []) + [decision('clarify')]
    final = [VALID_PATCH_PLAN] * 2 if success else [decision('clarify').replace('example', '请确认目标')]
    ai = FakeAIClient(first + final)
    catalog = SingleReadCatalog()
    store = CatalogRecallHintStore(':memory:')
    planner = MuliuPlanner(ai, catalog, 10, enable_catalog_folding=True, catalog_fold_top_k=1,
                           recall_hint_store=store)
    result = await planner.create_plan_with_trace('关服')
    stages = ['initial'] + (['initial_repair'] if repair else []) + ['full_fallback_initial']
    if success:
        stages.append('full_fallback_semantic_review')
        assert result.plan.kind is MuliuPlanKind.OPERATION and store.list_hints()[0]['target_modes'] == ['H']
    else:
        assert result.plan.kind is MuliuPlanKind.CLARIFY and result.plan.summary == '请确认目标'
        assert not store.list_hints()
    assert_trace(result, first + final, stages, int(repair))
    assert '全部已登记模式总览' in ai.prompts[0][1] and catalog.text in ai.prompts[len(first)][1]


@pytest.mark.asyncio
async def test_lookup_clarify_does_not_retry_even_when_folded():
    lookup = json.dumps(dict(kind='lookup', summary='核对', requests=[dict(tool='load_modes', mode_ids=['D'])]))
    responses = [lookup, decision('clarify')]
    planner = MuliuPlanner(FakeAIClient(responses), SingleReadCatalog(), 10, enable_catalog_folding=True)
    result = await planner.create_plan_with_trace('清档')
    assert_trace(result, responses, ['lookup', 'initial'], 0)


@pytest.mark.asyncio
async def test_full_fallback_teaches_next_folded_pass(caplog):
    caplog.set_level('INFO', logger='src.muliu_planner')
    store = CatalogRecallHintStore(':memory:')
    next_plan = VALID_PATCH_PLAN.replace('6001', '7890')
    ai = FakeAIClient([decision('reject')] * 2 + [VALID_PATCH_PLAN] * 2 + [next_plan] * 2)
    class Catalog:
        def read(self):
            return SingleReadCatalog().read()
    planner = MuliuPlanner(ai, Catalog(), 10, enable_catalog_folding=True, catalog_fold_top_k=1,
                           recall_hint_store=store)
    first = await planner.create_plan_with_trace('6001服状态摸鱼鳞 token=private')
    assert first.plan.kind is MuliuPlanKind.OPERATION
    assert first.response_stages[-1] == 'full_fallback_semantic_review'
    assert '### 模式 H：' not in ai.prompts[0][1] and '### 模式 H：' in ai.prompts[2][1]
    card, = store.list_hints()
    assert card['target_modes'] == ['H'] and card['normalized_query'] == '<NUM>服状态摸鱼鳞'
    second = await planner.create_plan_with_trace('7890服状态摸鱼鳞')
    assert second.plan.steps[0].args == ['-s', '7890', '-ck']
    assert second.response_stages == ('initial', 'semantic_review')
    assert len(ai.prompts) == 6 and store.list_hints() == [card]
    for _, prompt in ai.prompts[4:]:
        assert '全部已登记模式总览' in prompt and '### 模式 H：' in prompt
        assert '### 模式 A：' not in prompt
        assert any(c.path.endswith('cc_patch.py') for c in parse_call_contracts(prompt).contracts)
    assert "hint_boosted_modes=('H',)" in caplog.text
    assert 'private' not in caplog.text and '6001' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['clarify', 'reject', 'knowledge', 'team_kb'])
async def test_non_operation_fallback_never_learns(kind):
    store = CatalogRecallHintStore(':memory:')
    ai = FakeAIClient([decision('reject')] * 2 + [decision(kind)] * 2)
    planner = MuliuPlanner(ai, SingleReadCatalog(), 10, enable_catalog_folding=True, recall_hint_store=store)
    result = await planner.create_plan_with_trace('关服')
    assert result.plan.kind.value == kind and 'full_fallback_initial' in result.response_stages
    assert store.list_hints() == []


@pytest.mark.asyncio
async def test_recall_hint_errors_do_not_block_fallback(caplog):
    class BrokenStore:
        def boost_modes(self, *args):
            raise RuntimeError('private')

        def record_hint(self, *args):
            raise RuntimeError('private')

    ai = FakeAIClient([decision('reject')] * 2 + [VALID_PATCH_PLAN] * 2)
    planner = MuliuPlanner(ai, SingleReadCatalog(), 10, enable_catalog_folding=True, recall_hint_store=BrokenStore())
    assert (await planner.create_plan('关服')).kind is MuliuPlanKind.OPERATION
    assert 'lookup failed' in caplog.text and 'write failed' in caplog.text and 'private' not in caplog.text


@pytest.mark.asyncio
async def test_nested_review_failure_keeps_candidate_once():
    responses = ['invalid', VALID_PATCH_PLAN, 'bad review', 'bad review repair']
    planner = MuliuPlanner(FakeAIClient(responses), FakeCatalog(), 10)
    with pytest.raises(MuliuPlanGenerationError, match='语义复核') as caught:
        await planner.create_plan_with_trace('Patch')
    assert_trace(caught.value, responses, ['initial', 'initial_repair', 'semantic_review', 'semantic_review_repair'], 2)
    assert [bool(x) for x in caught.value.validation_errors] == [True, False, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize('rejected', [True, False])
async def test_failed_fallback_includes_both_traces_and_last_error(rejected):
    first = [decision('reject')] * 2 if rejected else ['invalid', 'bad repair']
    responses = first + ['invalid', VALID_PATCH_PLAN, 'bad review', 'bad review repair']
    store = CatalogRecallHintStore(':memory:')
    planner = MuliuPlanner(FakeAIClient(responses), SingleReadCatalog(), 10, enable_catalog_folding=True,
                           recall_hint_store=store)
    with pytest.raises(MuliuPlanGenerationError, match='语义复核') as caught:
        await planner.create_plan_with_trace('热更')
    assert store.list_hints() == []
    assert_trace(caught.value, responses, [
        'initial', 'semantic_review' if rejected else 'initial_repair', 'full_fallback_initial',
        'full_fallback_initial_repair', 'full_fallback_semantic_review', 'full_fallback_semantic_review_repair',
    ], 2 if rejected else 3)


@pytest.mark.asyncio
@pytest.mark.parametrize('rejected', [True, False])
async def test_unfolded_failure_never_retries(rejected):
    responses = [decision('reject')] * 2 if rejected else ['invalid', 'bad repair']
    ai = FakeAIClient(responses)
    planner = MuliuPlanner(ai, SingleReadCatalog(), 10, enable_catalog_folding=True)
    if rejected:
        assert (await planner.create_plan('火星橙子')).kind is MuliuPlanKind.REJECT
    else:
        with pytest.raises(MuliuPlanGenerationError):
            await planner.create_plan('火星橙子')
    assert len(ai.prompts) == 2


def test_gvg_open_time_and_split_rules_are_in_both_planner_prompts():
    request = "关闭国服 Weekly GVG 并修改中心服 4 的开服时间"
    candidate = MuliuPlan("需拆步", [], MuliuPlanKind.REJECT)
    prompts = (
        MuliuPlanner._build_prompt(request, ""),
        MuliuPlanner._build_semantic_review_prompt(request, "", candidate, FakeCatalog().read_call_contracts()),
    )
    for prompt in prompts:
        assert "`weeklygvg`（中心服 4）→ `2022`" in prompt
        assert "`devgvg`（中心服 260005）→ `2026`" in prompt
        assert "`qagvg`（中心服 260006）→ `2028`" in prompt
        assert "模式 F `starttime`" in prompt
        assert "不得把中心服 4 当成缺少普通服号" in prompt
        assert "GVG 启停和修改开服时间或普通服启停混在一起，必须整单 `reject`" in prompt
        assert "`summary` 说明需按顺序分步发送" in prompt


@pytest.mark.asyncio
async def test_normalizes_single_step_object_without_another_model_call():
    ai = FakeAIClient([
        """
        {
          "kind": "operation",
  "summary": "检查 6001 服补丁状态",
          "steps": {
            "path": "/home/serverGeneralScript/cc_patch.py",
            "args": ["-s", "6001", "-ck"],
            "description": "检查 6001 服补丁状态"
          }
        }
        """
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    plan = await planner.create_plan("查询 6001 服 Patch 列表")

    assert len(ai.prompts) == 2
    assert "独立语义复核器" in ai.prompts[1][1]
    assert plan.steps[0].path == "/home/serverGeneralScript/cc_patch.py"
    assert plan.steps[0].args == ["-s", "6001", "-ck"]
    assert plan.summary == "检查 6001 服补丁状态"
    assert plan.kind.value == "operation"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_text",
    [
        "查询6001服务器的patch列表",
        "查看6001服补丁列表",
        "检查6001服Patch状态",
    ],
)
async def test_catalog_prompt_covers_every_registered_patch_query_phrase(user_text):
    ai = FakeAIClient([VALID_PATCH_PLAN])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    plan = await planner.create_plan(user_text)

    assert plan.steps[0].path == "/home/serverGeneralScript/cc_patch.py"
    assert plan.steps[0].args == ["-s", "6001", "-ck"]
    prompt = ai.prompts[0][1]
    assert "闭合白名单" in prompt
    assert "不能误判为“资料没有查询能力”" in prompt
    assert user_text in prompt
    assert len(ai.prompts) == 2
    assert "独立语义复核器" in ai.prompts[1][1]


@pytest.mark.asyncio
async def test_catalog_supports_registered_basic_info_shape():
    ai = FakeAIClient([
        """
        {
          "kind": "operation",
          "summary": "查询 6001 服基础信息",
          "steps": [
            {
              "path": "/home/serverGeneralScript/basic_info.sh",
              "args": ["6001"],
              "description": "查询 6001 服基础信息"
            }
          ]
        }
        """
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    plan = await planner.create_plan("查询 6001 服基础信息")

    assert plan.steps[0].path == "/home/serverGeneralScript/basic_info.sh"
    assert plan.steps[0].args == ["6001"]
    assert len(ai.prompts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_text", "path", "model_args", "expected_args"), [
    ("改 5000 服正式开服时间为 2030年12月1日10点", "/home/serverGeneralScript/modify_game_config.sh",
     ["5000", "--formal-open-time", "2030-12-01T10:00"], ["5000", "--formal-open-time", "1922320800"]),
    ("改 5000 服开服时间为 2026年12月7日10点", "/home/serverGeneralScript/starttime",
     ["5000", "2026-12-07T10:00", "--backup", "yes"], ["5000", "1796608800", "--backup", "yes"]),
    ("查询 5000 服正式开服时间", "/home/serverGeneralScript/basic_info.sh", ["5000"], ["5000"]),
])
async def test_open_time_wording_selects_distinct_registered_operation(user_text, path, model_args, expected_args):
    from pathlib import Path

    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"

    class ProductionCatalog:
        def read(self):
            return catalog_path.read_text(encoding="utf-8")

        def read_call_contracts(self):
            return parse_call_contracts(self.read())

    response = json.dumps({"kind": "operation", "summary": user_text,
                           "steps": [{"path": path, "args": model_args, "description": user_text}]},
                          ensure_ascii=False)
    ai = FakeAIClient([response, response])
    plan = await MuliuPlanner(ai, ProductionCatalog(), max_steps=1).create_plan(user_text)

    assert len(plan.steps) == 1
    assert plan.steps[0].path == path
    assert plan.steps[0].args == expected_args
    prompt = ai.prompts[0][1]
    assert "不可混用" in prompt and "NSLG_OPEN_SERVER_TIME" in prompt and "开服时候的时间" in prompt


@pytest.mark.asyncio
async def test_scoped_scenario_lookup_keeps_the_scope_through_semantic_review():
    from pathlib import Path

    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"

    class ProductionCatalog:
        def read(self):
            return catalog_path.read_text(encoding="utf-8")

        def read_call_contracts(self):
            return parse_call_contracts(self.read())

    response = json.dumps({
        "kind": "operation",
        "route_scope": "cn",
        "summary": "查询国服所有剧本为 1000 的服务器",
        "steps": [{
            "path": "/home/serverGeneralScript/basic_info.sh",
            "args": ["ssinfo", "1000"],
            "description": "查询国服范围内的 1000 剧本服务器",
        }],
    }, ensure_ascii=False)
    ai = FakeAIClient([response])
    planner = MuliuPlanner(ai, ProductionCatalog(), max_steps=1)

    plan = await planner.create_plan("查询国服所有剧本为 1000 的服务器")

    assert plan.route_scope == "cn"
    assert plan.steps[0].args == ["ssinfo", "1000"]
    assert '"route_scope":"cn"' in ai.prompts[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_text", "path", "args"),
    [
        ("正常关闭 5000 服", "/home/serverGeneralScript/shutdown", ["5000"]),
        ("强制关闭 5000 服", "/home/serverGeneralScript/shutdown", ["5000", "kill"]),
        ("启动 5000 服", "/home/serverGeneralScript/start", ["5000"]),
        ("只启动 5000 服游戏服务", "/home/serverGeneralScript/start", ["5000", "noz"]),
        ("将 5000 服合到 5001 服，赛季 4、剧本 9", "/home/serverGeneralScript/exc_server_merge.sh", ["5000", "5001", "4", "9"]),
        ("关闭 2018 的合服进程", "/home/serverGeneralScript/stop_combine_tool.sh", ["2018"]),
        ("开启 5000 服 GM 面板", "/home/serverGeneralScript/control_is_pub.sh", ["5000", "k"]),
        ("关闭 5000 服 GM 面板", "/home/serverGeneralScript/control_is_pub.sh", ["5000", "re"]),
        ("用外部开服脚本启动 5000 服", "/home/serverGeneralScript/control_is_pub.sh", ["5000", "op"]),
        ("清档 5000 服", "/home/serverGeneralScript/clear", ["5000"]),
        ("把 5000 服改为赛季 3、剧本 2003", "/home/serverGeneralScript/modify_game_config.sh", ["5000", "3", "2003"]),
        ("设置 5000 服开服时间戳 1790820000", "/home/serverGeneralScript/starttime", ["5000", "1790820000", "--backup", "yes"]),
        ("检查 5000 服起服失败原因", "/home/serverGeneralScript/server_log_query.py", ["--server-id", "5000", "--profile", "startup_errors", "--max-lines", "50"]),
        ("热更 5000 服 Patch", "/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-u"]),
    ],
)
async def test_production_catalog_accepts_registered_operation_plans(user_text, path, args):
    from pathlib import Path

    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"

    class ProductionCatalog:
        def read(self):
            return catalog_path.read_text(encoding="utf-8")

        def read_call_contracts(self):
            return parse_call_contracts(self.read())

    response = json.dumps({
        "kind": "operation",
        "summary": user_text,
        "steps": [{"path": path, "args": args, "description": user_text}],
    }, ensure_ascii=False)
    ai = FakeAIClient([response])
    planner = MuliuPlanner(ai, ProductionCatalog(), max_steps=1)

    plan = await planner.create_plan(user_text)

    assert plan.steps[0].path == path
    assert plan.steps[0].args == args
    assert user_text in ai.prompts[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_text",
    [
        "6000服现在是什么剧本？",
        "6000服当前剧本是什么？",
        "查看 6000 服当前剧本",
        "查询 6000 服剧本配置",
    ],
)
async def test_targeted_live_scenario_query_uses_basic_info_contract(user_text):
    ai = FakeAIClient([
        """
        {
          "kind": "operation",
          "summary": "查询 6000 服当前剧本",
          "steps": [
            {
              "path": "/home/serverGeneralScript/basic_info.sh",
              "args": ["6000"],
              "description": "查询 6000 服当前剧本配置"
            }
          ]
        }
        """
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    plan = await planner.create_plan(user_text)

    assert plan.steps[0].path == "/home/serverGeneralScript/basic_info.sh"
    assert plan.steps[0].args == ["6000"]
    assert user_text in ai.prompts[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_text", "key"),
    [
        ("给 5010 服热更剧本预选州战队人数显示阈值为 1", "faction_team_show_member_limit"),
        ("给 5010 服热更战队交换人数为 1", "faction_swap_team_member_min"),
    ],
)
async def test_production_catalog_exposes_generated_chinese_hotfix_routes(tmp_path, user_text, key):
    from pathlib import Path

    from src.hotfix_thresholds import HotfixPlannerCatalog, ThresholdStore

    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    thresholds = ThresholdStore(tmp_path / "db.sqlite3")
    thresholds.initialize()
    ProductionCatalog = lambda: HotfixPlannerCatalog(catalog_path, thresholds)  # noqa: E731 - Gateway planner view

    response = json.dumps({
        "kind": "operation",
        "summary": user_text,
        "steps": [{
            "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
            "args": ["-s", "5010", "-k", key, "-v", "1"],
            "description": user_text,
        }],
    }, ensure_ascii=False)
    ai = FakeAIClient([response])
    planner = MuliuPlanner(ai, ProductionCatalog(), max_steps=1)

    plan = await planner.create_plan(user_text)

    assert plan.steps[0].args == ["-s", "5010", "-k", key, "-v", "1"]
    assert "HOTFIX_THRESHOLD_REGISTRY:BEGIN" in ai.prompts[0][1]
    assert user_text.split("为")[0].split("热更")[-1] in ai.prompts[0][1]


@pytest.mark.asyncio
async def test_production_catalog_accepts_ordered_clear_then_config_plan():
    from pathlib import Path

    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"

    class ProductionCatalog:
        def read(self):
            return catalog_path.read_text(encoding="utf-8")

        def read_call_contracts(self):
            return parse_call_contracts(self.read())

    plan_json = json.dumps({
        "kind": "operation",
        "summary": "清档 5000 服并改为赛季 10、剧本 5",
        "steps": [
            {
                "path": "/home/serverGeneralScript/clear",
                "args": ["5000"],
                "description": "清档 5000 服",
            },
            {
                "path": "/home/serverGeneralScript/modify_game_config.sh",
                "args": ["5000", "10", "5"],
                "description": "将 5000 服改为赛季 10、剧本 5",
            },
        ],
    }, ensure_ascii=False)
    ai = FakeAIClient([plan_json])
    planner = MuliuPlanner(ai, ProductionCatalog(), max_steps=10)

    plan = await planner.create_plan("5000 服清档，然后改为赛季 10、剧本 5")

    assert [(step.path, step.args) for step in plan.steps] == [
        ("/home/serverGeneralScript/clear", ["5000"]),
        ("/home/serverGeneralScript/modify_game_config.sh", ["5000", "10", "5"]),
    ]
    assert "可拆成多个顺序步骤" in ai.prompts[0][1]
    assert "可以把用户明确要求的多个已登记动作拆成按顺序执行的多个步骤" in ai.prompts[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_plan",
    [
        """{
          "kind":"operation",
          "summary":"查询时间",
          "steps":[{
            "path":"/home/serverGeneralScript/basic_info.sh",
            "args":["6001","ctime"],
            "description":"查询当前时间"
          }]
        }""",
        """{
          "kind":"operation",
          "summary":"对比补丁",
          "steps":[{
            "path":"/home/serverGeneralScript/cc_patch.py",
            "args":["-s","6001","6002","-ck"],
            "description":"对比 Patch"
          }]
        }""",
        """{
          "kind":"operation",
          "summary":"修改补丁",
          "steps":[{
            "path":"/home/serverGeneralScript/cc_patch.py",
            "args":["-s","6001","-ck","-m"],
            "description":"删除缺失条目"
          }]
        }""",
    ],
)
async def test_unregistered_branches_remain_rejected_after_one_repair_attempt(invalid_plan):
    ai = FakeAIClient([invalid_plan, invalid_plan])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    with pytest.raises(MuliuPlanGenerationError, match="不符合任何已登记调用合同") as captured:
        await planner.create_plan_with_trace("未登记请求")

    assert captured.value.repair_attempts == 1
    assert len(ai.prompts) == 2
    assert "受限修复" in ai.prompts[1][1]


@pytest.mark.asyncio
async def test_semantic_repair_separates_environment_label_from_server_id():
    invalid_plan = json.dumps({
        "kind": "operation",
        "summary": "关闭 HMT5000 服",
        "steps": [{
            "path": "/home/serverGeneralScript/shutdown",
            "args": ["HMT5000"],
            "description": "关闭 HMT5000 服",
        }],
    }, ensure_ascii=False)
    repaired_plan = json.dumps({
        "kind": "operation",
        "summary": "关闭 HMT 环境 5000 服",
        "steps": [{
            "path": "/home/serverGeneralScript/shutdown",
            "args": ["5000"],
            "description": "关闭 HMT 环境 5000 服 game 与 Zone 服务",
        }],
    }, ensure_ascii=False)

    class EnvironmentCatalog:
        def read(self):
            return """<!-- MULIU_CALL_CONTRACTS
            {
              "max_plan_steps": 1,
              "contracts": [{
                "name": "shutdown-normal",
                "path": "/home/serverGeneralScript/shutdown",
                "args": ["{server_id}"],
                "variables": {"server_id": "[0-9]{3,8}"},
                "runner": "bash",
                "risk": "write"
              }]
            }
            MULIU_CALL_CONTRACTS -->"""

        def read_call_contracts(self):
            return parse_call_contracts(self.read())

    ai = FakeAIClient([invalid_plan, repaired_plan])
    planner = MuliuPlanner(ai, EnvironmentCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace("HMT5000服务器改成赛季9剧本")

    assert generation.plan.steps[0].args == ["5000"]
    assert generation.repair_attempts == 1
    repair_prompt = ai.prompts[1][1]
    assert "HMT5000" in repair_prompt
    assert "HMT` 视为环境描述，将尾部数字 `5000` 作为服务器编号" in repair_prompt
    assert len(ai.prompts) == 3
    assert "独立语义复核器" in ai.prompts[2][1]


@pytest.mark.asyncio
async def test_semantic_review_replaces_legal_but_inadequate_basic_info_plan():
    candidate_plan = json.dumps({
        "kind": "operation",
        "summary": "检查 5000 服起服失败原因",
        "steps": [{
            "path": "/home/serverGeneralScript/basic_info.sh",
            "args": ["5000"],
            "description": "查询 5000 服基础信息",
        }],
    }, ensure_ascii=False)
    reviewed_plan = json.dumps({
        "kind": "operation",
        "summary": "检查 5000 服起服失败原因",
        "steps": [{
            "path": "/home/serverGeneralScript/server_log_query.py",
            "args": ["--server-id", "5000", "--profile", "startup_errors", "--max-lines", "50"],
            "description": "读取 5000 服固定启动日志中的近期异常信号",
        }],
    }, ensure_ascii=False)

    class DiagnosticCatalog:
        def read(self):
            return """<!-- MULIU_CALL_CONTRACTS
            {
              "max_plan_steps": 1,
              "contracts": [
                {
                  "name": "basic-server-info",
                  "path": "/home/serverGeneralScript/basic_info.sh",
                  "args": ["{server_id}"],
                  "variables": {"server_id": "[0-9]{3,8}"},
                  "runner": "bash",
                  "risk": "read"
                },
                {
                  "name": "startup-failure-diagnosis",
                  "path": "/home/serverGeneralScript/server_log_query.py",
                  "args": ["--server-id", "{server_id}", "--profile", "startup_errors", "--max-lines", "50"],
                  "variables": {"server_id": "[0-9]{3,8}"},
                  "runner": "python3.7",
                  "risk": "read"
                }
              ]
            }
            MULIU_CALL_CONTRACTS -->"""

        def read_call_contracts(self):
            return parse_call_contracts(self.read())

    ai = FakeAIClient([candidate_plan, reviewed_plan])
    planner = MuliuPlanner(ai, DiagnosticCatalog(), max_steps=1)

    plan = await planner.create_plan("检查 5000 服起服失败原因")

    assert plan.steps[0].path == "/home/serverGeneralScript/server_log_query.py"
    assert plan.steps[0].args == [
        "--server-id", "5000", "--profile", "startup_errors", "--max-lines", "50",
    ]
    assert len(ai.prompts) == 2
    assert "候选决策已经通过 JSON、路径与参数合同校验；这不代表它在业务语义上正确" in ai.prompts[1][1]
    assert "/home/serverGeneralScript/basic_info.sh" in ai.prompts[1][1]


@pytest.mark.asyncio
async def test_planner_accepts_two_target_merge_and_keeps_both_targets_through_review():
    catalog = """<!-- MULIU_CALL_CONTRACTS
    {
      "max_plan_steps": 4,
      "contracts": [
        {"name":"shutdown","path":"/home/serverGeneralScript/shutdown","args":["{server_id}"],"variables":{"server_id":"[0-9]{3,8}"},"runner":"bash","risk":"write"},
        {"name":"merge-single-source-two-targets","path":"/home/serverGeneralScript/exc_server_merge.sh","args":["{source_server_id}","{first_target_server_id}","{second_target_server_id}","{season}","{scenario}"],"variables":{"source_server_id":"[0-9]{3,8}","first_target_server_id":"[0-9]{3,8}","second_target_server_id":"[0-9]{3,8}","season":"[0-9]{1,8}","scenario":"[0-9]{1,8}"},"runner":"bash","risk":"write"},
        {"name":"stop-combine-tool","path":"/home/serverGeneralScript/stop_combine_tool.sh","args":["{source_server_id}"],"variables":{"source_server_id":"[0-9]{3,8}"},"runner":"bash","risk":"write"},
        {"name":"start","path":"/home/serverGeneralScript/start","args":["{server_id}"],"variables":{"server_id":"[0-9]{3,8}"},"runner":"bash","risk":"write"}
      ]
    }
    MULIU_CALL_CONTRACTS -->"""

    class MergeCatalog:
        def read(self):
            return catalog

        def read_call_contracts(self):
            return parse_call_contracts(catalog)

    plan = {
        "kind": "operation", "summary": "国服 2010 合到 2018、2016 后启动 2018",
        "steps": [
            {"path": "/home/serverGeneralScript/shutdown", "args": ["2010"], "description": "关闭 2010"},
            {"path": "/home/serverGeneralScript/exc_server_merge.sh", "args": ["2010", "2018", "2016", "1", "3001"], "description": "2010 合到 2018、2016"},
            {"path": "/home/serverGeneralScript/stop_combine_tool.sh", "args": ["2010"], "description": "关闭 2010 合服工具"},
            {"path": "/home/serverGeneralScript/start", "args": ["2018"], "description": "启动 2018"},
        ],
    }
    ai = FakeAIClient([json.dumps(plan, ensure_ascii=False), json.dumps(plan, ensure_ascii=False)])

    result = await MuliuPlanner(ai, MergeCatalog(), max_steps=4).create_plan(
        "国服 2010 关服，合服：起始服 2010 剧本3001 赛季1，目标服 2018 2016；合服后关闭2010合服进程，2018启服"
    )

    assert result.steps[1].args == ["2010", "2018", "2016", "1", "3001"]
    assert len(result.steps) == 4
    assert "双目标服" in ai.prompts[0][1] and "不得将第二个目标服" in ai.prompts[1][1]


@pytest.mark.asyncio
async def test_semantic_review_cannot_downgrade_explicit_basic_info_query_to_clarify():
    candidate_plan = json.dumps({
        "kind": "operation",
        "summary": "查询 2003 服基础信息",
        "steps": [{
            "path": "/home/serverGeneralScript/basic_info.sh",
            "args": ["2003"],
            "description": "查询 2003 服基础信息、版本、开服时间和进程状态",
        }],
    }, ensure_ascii=False)
    improper_review = json.dumps({
        "kind": "clarify",
        "summary": "请确认要查询 2003 服的基础信息吗？",
        "steps": [],
    }, ensure_ascii=False)
    ai = FakeAIClient([candidate_plan, improper_review])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace("2003服信息")

    assert generation.plan.kind.value == "operation"
    assert generation.plan.steps[0].path == "/home/serverGeneralScript/basic_info.sh"
    assert generation.plan.steps[0].args == ["2003"]
    assert generation.response_stages == ("initial", "semantic_review_overridden")
    assert "不得改成 clarify" in ai.prompts[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize('host', ['5201', '2003'])
@pytest.mark.parametrize('review_steps', ['basic', 'query', 'reverse', 'complete'])
async def test_gmt_combo_reviewer_cannot_drop_or_reverse_steps(host, review_steps):
    catalog = MuliuScriptCatalog(Path(__file__).resolve().parents[1] / 'config' / 'muliu_script_catalog.md')
    basic = dict(contract='basic-server-info', params={'server_id': host}, description='查基础信息')
    query = dict(contract='query-gmt-server-tab', params={'server_id': host}, description='查 GMT 页签')

    def operation(steps):
        return json.dumps(dict(kind='operation', summary='查询', steps=steps), ensure_ascii=False)

    initial = operation([basic, query])
    review = operation({'basic': [basic], 'query': [query], 'reverse': [query, basic], 'complete': [basic, query]}[review_steps])
    ai = FakeAIClient([initial, review, initial])
    planner = MuliuPlanner(ai, catalog, max_steps=10, enable_catalog_folding=True, catalog_fold_top_k=1)
    region = '海外' if host == '5201' else '国服'
    result = await planner.create_plan_with_trace(f'查询{region}{host}服务器信息，并且告诉我他在哪个页签')
    assert [step.args for step in result.plan.steps] == [[host], ['query', host]]
    assert result.repair_attempts == (review_steps != 'complete')
    assert all('GMT 是游戏服管理后台' in prompt for _, prompt in ai.prompts[:2])


def test_direct_basic_info_protection_excludes_additional_gmt_request():
    basic = MuliuPlan('查基础信息', [MuliuStep('/home/serverGeneralScript/basic_info.sh', ['5201'], '读信息')])
    for kind in (MuliuPlanKind.CLARIFY, MuliuPlanKind.REJECT):
        reviewed = MuliuPlan('复核请求', [], kind=kind)
        assert MuliuPlanner._must_keep_direct_basic_info('查询海外5201服务器信息', basic, reviewed)
        assert not MuliuPlanner._must_keep_direct_basic_info('查询海外5201服务器信息，他在哪个页签', basic, reviewed)


@pytest.mark.asyncio
async def test_semantic_review_repair_cannot_downgrade_explicit_basic_info_query(caplog):
    candidate = json.dumps({
        "kind": "operation",
        "summary": "查询 2003 服基础信息",
        "steps": {
            "path": "/home/serverGeneralScript/basic_info.sh",
            "args": ["2003"],
            "description": "查询 2003 服基础信息",
        },
    }, ensure_ascii=False)
    invalid_review = '{"kind":"clarify","summary":"请确认服号","steps":"bad"}'
    repaired_review = '{"kind":"clarify","summary":"请确认服号","steps":[]}'
    ai = FakeAIClient([candidate, invalid_review, repaired_review])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace("2003服信息")

    assert generation.plan.kind.value == "operation"
    assert generation.plan.steps[0].path == "/home/serverGeneralScript/basic_info.sh"
    assert generation.plan.steps[0].args == ["2003"]
    assert generation.raw_responses == (candidate, invalid_review, repaired_review)
    assert generation.validation_errors == (None, "steps 必须是数组", None)
    assert generation.response_stages == ("initial", "semantic_review", "semantic_review_overridden")
    assert generation.normalized_single_step is True
    assert generation.repair_attempts == 1
    assert len(ai.prompts) == 3
    assert "keeping candidate plan" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_text", "kind", "summary", "expected_stages"),
    [
        ("Patch 查询支持什么参数？", "knowledge", "当前已登记 Patch 查询参数。", ("initial", "semantic_review")),
        ("启动测试服", "clarify", "需要补充合法服务器编号。", ("initial",)),
        ("重启 5000 服", "reject", "当前未登记重启组合操作。", ("initial", "semantic_review")),
    ],
)
async def test_accepts_non_operation_registry_decisions(user_text, kind, summary, expected_stages):
    response = json.dumps({"kind": kind, "summary": summary, "steps": []}, ensure_ascii=False)
    ai = FakeAIClient([response])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace(user_text)

    assert generation.plan.kind.value == kind
    assert generation.plan.summary == summary
    assert generation.plan.steps == []
    assert generation.response_stages == expected_stages
    assert generation.validation_errors == (None,) * len(expected_stages)
    assert len(ai.prompts) == len(generation.ai_calls) == len(expected_stages)


@pytest.mark.asyncio
async def test_initial_format_repair_accepts_clarify_without_semantic_review():
    invalid_response = '{"kind":"operation","summary":"启动测试服","steps":[]}'
    clarify = '{"kind":"clarify","summary":"需要补充服号","steps":[]}'
    ai = FakeAIClient([invalid_response, clarify])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace("启动测试服")

    assert generation.plan.kind.value == "clarify"
    assert generation.plan.steps == []
    assert generation.raw_responses == (invalid_response, clarify)
    assert generation.validation_errors[0] is not None
    assert generation.validation_errors[1] is None
    assert generation.response_stages == ("initial", "initial_repair")
    assert generation.repair_attempts == 1
    assert len(ai.prompts) == len(generation.ai_calls) == 2
    repair_prompt = ai.prompts[1][1]
    assert "缺少必要执行参数（如服号、赛季、剧本）时，输出 `clarify`" in repair_prompt
    assert "`steps` 必须为空数组，不得因此输出 `reject`" in repair_prompt
    assert "未指定范围时必须 `clarify`" in repair_prompt
    assert "任一必要动作无法匹配时，拒绝整个组合" in repair_prompt
    assert '其他 kind 必须为 `"steps":[]`' in repair_prompt


@pytest.mark.asyncio
async def test_new_model_response_without_kind_is_repaired_before_semantic_review():
    legacy_response = json.dumps({
        "summary": "查询 6001 服基础信息",
        "steps": [{
            "path": "/home/serverGeneralScript/basic_info.sh",
            "args": ["6001"],
            "description": "查询 6001 服基础信息",
        }],
    }, ensure_ascii=False)
    repaired_response = json.dumps({
        "kind": "operation",
        "summary": "查询 6001 服基础信息",
        "steps": [{
            "path": "/home/serverGeneralScript/basic_info.sh",
            "args": ["6001"],
            "description": "查询 6001 服基础信息",
        }],
    }, ensure_ascii=False)
    ai = FakeAIClient([legacy_response, repaired_response, repaired_response])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace("查询 6001 服基础信息")

    assert generation.plan.kind.value == "operation"
    assert generation.response_stages == ("initial", "initial_repair", "semantic_review")
    assert generation.validation_errors == ("kind 必须是字符串", None, None)
    assert len(ai.prompts) == 3


@pytest.mark.asyncio
async def test_retries_once_with_schema_error_then_accepts_repaired_plan():
    ai = FakeAIClient([
        '{"kind":"operation","summary":"检查 6001 服补丁状态","steps":"cc_patch.py -s 6001 -ck"}',
        VALID_PATCH_PLAN,
        VALID_PATCH_PLAN,
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    generation = await planner.create_plan_with_trace("查询 6001 服 Patch 列表")

    assert generation.plan.summary == "检查 6001 服补丁状态"
    assert generation.validation_errors == ("steps 必须是数组", None, None)
    assert generation.response_stages == ("initial", "initial_repair", "semantic_review")
    assert generation.repair_attempts == 1
    assert len(ai.prompts) == 3
    assert "这次校验错误：\nsteps 必须是数组" in ai.prompts[1][1]
    assert "不合规响应" in ai.prompts[1][1]


@pytest.mark.asyncio
async def test_repair_failure_remains_rejected_without_a_plan():
    ai = FakeAIClient([
        '{"kind":"operation","summary":"检查 6001 服补丁状态","steps":"not-an-array"}',
        '{"kind":"operation","summary":"仍然错误","steps":"still-not-an-array"}',
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    with pytest.raises(MuliuPlanGenerationError, match="已自动纠正 1 次仍失败") as captured:
        await planner.create_plan_with_trace("查询 6001 服 Patch 列表")

    assert captured.value.raw_responses == (
        '{"kind":"operation","summary":"检查 6001 服补丁状态","steps":"not-an-array"}',
        '{"kind":"operation","summary":"仍然错误","steps":"still-not-an-array"}',
    )
    assert captured.value.validation_errors == ("steps 必须是数组", "steps 必须是数组")
    assert captured.value.repair_attempts == 1
    assert len(ai.prompts) == 2


@pytest.mark.asyncio
async def test_semantic_review_repair_records_distinct_stage():
    invalid_review = '{"kind":"operation","summary":"检查","steps":"bad"}'
    ai = FakeAIClient([
        VALID_PATCH_PLAN,
        invalid_review,
        VALID_PATCH_PLAN,
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=1)

    generation = await planner.create_plan_with_trace("查询 6001 服 Patch 列表")

    assert generation.response_stages == (
        "initial",
        "semantic_review",
        "semantic_review_repair",
    )
    assert generation.validation_errors == (None, "steps 必须是数组", None)
    assert generation.repair_attempts == 1
    assert len(ai.prompts) == 3


@pytest.mark.asyncio
async def test_repair_does_not_accept_unknown_step_fields():
    invalid_with_unknown_field = """
    {
      "kind": "operation",
      "summary": "检查",
      "steps": [
        {
          "path": "/home/serverGeneralScript/cc_patch.py",
          "args": ["-s", "6001", "-ck"],
          "description": "检查",
          "command": "ignored"
        }
      ]
    }
    """
    ai = FakeAIClient([
        '{"kind":"operation","summary":"检查","steps":"bad"}',
        invalid_with_unknown_field,
        invalid_with_unknown_field,
    ])
    planner = MuliuPlanner(ai, FakeCatalog(), max_steps=10)

    with pytest.raises(MuliuPlanError, match="不允许的字段"):
        await planner.create_plan("查询 6001 服 Patch 列表")


@pytest.mark.asyncio
async def test_plan_generation_records_model_and_time_of_every_ai_call():
    from src.ai_client import AIGeneration

    class ModelAwareAI(FakeAIClient):
        async def generate_with_provenance(self, history, prompt):
            return AIGeneration(await self.generate(history, prompt), "gpt-6-luna", False)

    ai = ModelAwareAI([
        '{"kind":"operation","summary":"s","steps":[{"path":"/home/serverGeneralScript/cc_patch.py","args":["-s","6001","-ck"],"description":"d"}]}'
    ])
    generation = await MuliuPlanner(ai, FakeCatalog(), max_steps=10).create_plan_with_trace("查询 6001 服 Patch 列表")

    assert [model for model, _ms in generation.ai_calls] == ["gpt-6-luna", "gpt-6-luna"]
    assert generation.ai_models == "gpt-6-luna"
    assert generation.ai_ms == sum(ms for _model, ms in generation.ai_calls)


@pytest.mark.asyncio
async def test_plan_generation_without_provenance_still_records_calls():
    ai = FakeAIClient([
        '{"kind":"operation","summary":"s","steps":[{"path":"/home/serverGeneralScript/cc_patch.py","args":["-s","6001","-ck"],"description":"d"}]}'
    ])
    generation = await MuliuPlanner(ai, FakeCatalog(), max_steps=10).create_plan_with_trace("查询 6001 服 Patch 列表")

    assert len(generation.ai_calls) == 2
    assert generation.ai_models == "未知模型"


@pytest.fixture(scope="module")
def production_catalog_path():
    return Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"


@pytest.fixture(scope="module")
def production_catalog(production_catalog_path):
    return MuliuScriptCatalog(production_catalog_path)


def named_step(contract, params, description="执行"):
    return {"contract": contract, "params": params, "description": description}


def operation_steps(steps, **kwargs):
    return json.dumps({"kind": "operation", "summary": "执行", "steps": steps, **kwargs}, ensure_ascii=False)


def review_candidate(prompt):
    return json.loads(prompt.split("候选决策：\n---\n", 1)[1].split("\n---", 1)[0])


def assert_named_prompt(prompt):
    assert "只允许 `contract`、`params`、`description`" in prompt
    assert "不得输出 `path` 或 `args`" in prompt
    assert "无变量合同填 `{}`" in prompt
    assert "`repeat` 段内的变量填非空数组" in prompt
    assert '「4001剧本1赛季」必须填 `season` 为 `"1"`、`scenario` 为 `"4001"`' in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize('text, target, stages, durations, expected', [
    ('把海外 6010 的匹配期时长改为 10 分钟，公示期改为 5 分钟', 6010, [6, 7], ['10 分钟', '5 分钟'], ['600', '300']),
    ('海外 601001 战区结算预告期改为 2 天', 601001, [3], ['2 天'], ['172800']),
    ('海外 601001 匹配期改成一天', 601001, [6], ['一天'], ['86400']),
    ('海外 601001 关服时长改为 0 秒，跨服组队期改为 1d10h30m', 601001, [8, 5], [0, '1d10h30m'], ['0', '124200']),
])
async def test_named_duration_preview_with_folded_catalog(production_catalog, text, target, stages, durations, expected):
    params = dict(target_id=target, stage_id=stages, duration=durations)
    step = named_step('preview-overseas-season-durations', params)
    ai = FakeAIClient([operation_steps([step], route_scope='overseas')])
    result = await MuliuPlanner(ai, production_catalog, 10, enable_catalog_folding=True).create_plan_with_trace(text)
    pairs = [str(value) for pair in zip(stages, expected) for value in pair]
    assert result.plan.steps[0].args == ['preview-durations', str(target), *pairs]
    assert result.plan.steps[0].description == step['description']
    assert convert_time_arguments(result.plan, production_catalog.read_call_contracts()) is result.plan
    assert result.plan.route_scope == 'overseas'
    assert review_candidate(ai.prompts[1][1])['steps'][0]['params']['duration'] == expected
    assert all('禁止心算秒数' in prompt and '3=结算预告期' in prompt for _, prompt in ai.prompts)


@pytest.mark.parametrize('templates, repeat, args, expected', [
    (('wait', '{duration}', '{label}'), (), ['wait', '2分钟', '1h'], ['wait', '120', '1h']),
    (('check', '{label}', '{duration}', 'for', '{stage_id}', 'end'), ('{duration}', 'for', '{stage_id}'),
     ['check', '1h', '2分钟', 'for', '6', '3h', 'for', '7', 'end'],
     ['check', '1h', '120', 'for', '6', '10800', 'for', '7', 'end']),
])
def test_duration_uses_only_contract_slots(templates, repeat, args, expected):
    contract = MuliuCallContract(
        name='custom', path='/custom', args=templates, repeat=repeat, runner='bash', risk='read',
        variable_patterns={'duration': re.compile('[0-9]{1,8}'), 'label': re.compile('[0-9]+h'),
                           'stage_id': re.compile('[2-8]')},
    )
    contracts = MuliuCallContracts(1, (contract,))
    plan = MuliuPlan('预检', [MuliuStep(contract.path, args, '预检')])
    converted = convert_time_arguments(plan, contracts)
    assert converted.steps == [MuliuStep(contract.path, expected, '预检')]
    contracts.validate(converted)


def test_invalid_duration_reports_step_number(production_catalog):
    contracts = production_catalog.read_call_contracts()
    path = contracts.contract_by_name('preview-overseas-season-durations').path
    steps = [MuliuStep(path, ['preview-durations', '6010', '6', value], '预检') for value in ('1h', '一会儿')]
    with pytest.raises(MuliuPlanError, match='^步骤 2 的时长无法确定性换算：'):
        convert_time_arguments(MuliuPlan('预检', steps), contracts)


@pytest.mark.parametrize('path, args', [
    ('/other', ['preview-durations', '6010', '6', '1h']),
    (None, ['wrong-command', '6010', '6', '1h']),
    (None, ['preview-durations', 'bad-target', '6', '1h']),
    (None, ['preview-durations', '6010', '6', '1h', '7']),
    (None, ['preview-durations', '6010', '6', '一会儿', '9', '2h']),
])
def test_duration_leaves_unmatched_steps_for_validation(production_catalog, path, args):
    contracts = production_catalog.read_call_contracts()
    preview = contracts.contract_by_name('preview-overseas-season-durations')
    step = MuliuStep(path or preview.path, args, '预检')
    plan = MuliuPlan('预检', [step], route_scope='overseas')
    assert convert_time_arguments(plan, contracts) is plan
    with pytest.raises(MuliuCallContractError, match='不符合任何已登记调用合同'):
        contracts.validate(plan)


@pytest.mark.parametrize('duration, valid', [('1h', False), ('3600', True)])
def test_apply_duration_requires_integer_seconds(production_catalog, duration, valid):
    contracts = production_catalog.read_call_contracts()
    apply = contracts.contract_by_name('apply-overseas-season-durations')
    assert apply.risk == 'write'
    params = dict(target_id='601001', stage_id=['6'], duration=[duration], signature='a' * 64)
    step = MuliuStep(apply.path, apply.compile_args(params), '提交')
    plan = MuliuPlan('提交', [step], route_scope='overseas')
    assert convert_time_arguments(plan, contracts) is plan
    assert apply.matches(step) is valid


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True])
async def test_named_match_preview_with_folded_catalog(production_catalog, explicit):
    text = '给海外战区 501201 匹配下赛季服务器 5013'
    params = dict(target_id=501201, next_server_id=[5013])
    if explicit:
        text += ' 对应剧本 17'
        params['scenario_id'] = [17]
    name = 'preview-overseas-season-match'
    ai = FakeAIClient([operation_steps([named_step(name, params)], route_scope='overseas')])
    result = await MuliuPlanner(ai, production_catalog, 10, enable_catalog_folding=True).create_plan_with_trace(text)
    expected = '17' if explicit else 'auto'
    assert result.plan.route_scope == 'overseas'
    assert result.plan.steps[0].args == ['preview-match', '501201', '5013', expected]
    assert review_candidate(ai.prompts[1][1])['steps'][0]['params']['scenario_id'] == [expected]
    for _, prompt in ai.prompts:
        assert '剧本号可省略' in prompt and '海外 Worker 预检自动读取' in prompt
        assert '显式给出剧本号时原样传' in prompt and '缺剧本或目标服时澄清' not in prompt


@pytest.mark.asyncio
async def test_review_cannot_downgrade_direct_auto_match_for_missing_season(production_catalog):
    step = named_step('preview-overseas-season-match', dict(target_id=501201, next_server_id=[5013]))
    ai = FakeAIClient([operation_steps([step], route_scope='overseas'),
                       json.dumps(dict(kind='clarify', summary='请补充赛季号', steps=[]))])
    plan = await MuliuPlanner(ai, production_catalog, 10).create_plan('给海外战区 501201 匹配下赛季服务器 5013')
    assert plan.steps[0].args == ['preview-match', '501201', '5013', 'auto']


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['给海外战区 501201 匹配下赛季服务器', '给海外战区 501201 匹配下赛季服务器 5013 和 5012',
                                  '给海外战区 501201 匹配下赛季服务器 5013 对应剧本 17', '给海外战区 501201 匹配下赛季服务器 5013 吗？'])
async def test_match_does_not_promote_other_clarifications(production_catalog, text):
    ai = FakeAIClient([json.dumps(dict(kind='clarify', summary='请补充剧本', steps=[]))])
    plan = await MuliuPlanner(ai, production_catalog, 10).create_plan(text)
    assert plan.kind is MuliuPlanKind.CLARIFY and not plan.steps


@pytest.mark.asyncio
async def test_named_merge_review_shows_bindings_and_can_correct_swapped_labels(production_catalog):
    request = "7010服合到7011服，4001剧本1赛季"
    contract = "merge-single-source-single-target"
    wrong = named_step(contract, {"scenario": "1", "target_server_id": 7011, "season": "4001", "source_server_id": 7010})
    correct = named_step(contract, {"scenario": "4001", "target_server_id": "7011", "season": "1", "source_server_id": "7010"})
    responses = [operation_steps([wrong]), operation_steps([correct])]
    ai = FakeAIClient(responses)
    result = await MuliuPlanner(ai, production_catalog, 10).create_plan_with_trace(request)

    assert_trace(result, responses, ["initial", "semantic_review"], 0)
    assert result.plan.steps[0].args == ["7010", "7011", "1", "4001"]
    candidate = review_candidate(ai.prompts[1][1])["steps"][0]
    assert candidate == named_step(contract, {key: str(value) for key, value in wrong["params"].items()})
    for _, prompt in ai.prompts:
        assert request in prompt
        assert_named_prompt(prompt)


@pytest.mark.asyncio
@pytest.mark.parametrize('sid, scope', [('2019', 'cn'), ('6020', 'overseas')])
async def test_server_scope_checked_on_initial_and_review_repairs(production_catalog, sid, scope):
    assets = ServerEnvironments.load(Path(__file__).parents[1] / 'config/server_environments.json')
    raw = operation_steps([named_step('start-server', {'server_id': sid})], route_scope=scope)
    ai = FakeAIClient(['invalid', raw, 'invalid', raw])
    result = await MuliuPlanner(ai, production_catalog, 10, environment_source=assets).create_plan_with_trace(sid + '起服')
    assert result.plan.route_scope is None and result.plan.steps[0].args == [sid]
    assert result.repair_attempts == 2 and 'route_scope' not in review_candidate(ai.prompts[2][1])
    with pytest.raises(MuliuPlanGenerationError):
        await MuliuPlanner(FakeAIClient([raw]), production_catalog, 10, plan_repair_attempts=0).create_plan(sid + '起服')


@pytest.mark.asyncio
@pytest.mark.parametrize('sid, scope', [('2019', 'overseas'), ('6020', 'cn'), ('9999', 'overseas')])
async def test_conflicting_server_scope_cannot_be_repaired_away(production_catalog, sid, scope):
    assets = ServerEnvironments.load(Path(__file__).parents[1] / 'config/server_environments.json')
    ai = FakeAIClient([operation_steps([named_step('start-server', {'server_id': sid})], route_scope=scope)])
    planner = MuliuPlanner(ai, production_catalog, 10, environment_source=assets, enable_catalog_folding=True)
    with pytest.raises(MuliuRoutingError) as caught:
        await planner.create_plan(sid + '起服')
    assert caught.value.cross_region == (sid != '9999')
    assert caught.value.unknown_ids == (('9999',) if sid == '9999' else ())
    assert len(ai.prompts) == 1


@pytest.mark.asyncio
async def test_named_single_step_object_normalizes_and_preserves_route_scope(production_catalog):
    step = named_step("basic-overseas-cluster-4-ctime", {})
    response = operation_steps(step, route_scope="overseas")
    ai = FakeAIClient([response])
    result = await MuliuPlanner(ai, production_catalog, 10).create_plan_with_trace("查看海外4服当前时间")

    assert result.normalized_single_step
    assert result.raw_responses[0] == response
    assert result.plan.route_scope == "overseas"
    assert result.plan.steps[0].args == ["4", "ctime"]
    assert review_candidate(ai.prompts[1][1])["steps"] == [step]


@pytest.mark.parametrize("step, error", [
    (named_step("does-not-exist", {}), "未知调用合同"),
    (named_step("basic-server-info", {}), "缺少：server_id"),
    (named_step("basic-server-info", {"server_id": 7010, "typo": 1}), "多余：typo"),
    ({**named_step("basic-server-info", {"server_id": 7010}), "args": ["7010"]}, "必须且只能包含"),
    ({"path": "/home/serverGeneralScript/basic_info.sh", "args": ["7010"], "params": {}, "description": "查询"},
     "必须且只能包含"),
    ({"contract": "basic-server-info", "description": "查询"}, "必须且只能包含"),
    (named_step("basic-server-info", {"server_id": True}), "必须是字符串或数字"),
    (named_step("basic-server-info", {"server_id": None}), "必须是字符串或数字"),
    (named_step("basic-server-ctime", {"server_id": "4"}),
     "basic-server-ctime 与最终匹配的合同 basic-overseas-cluster-4-ctime 不一致"),
])
def test_named_planner_rejects_invalid_shapes_and_contract_substitution(production_catalog, step, error):
    contracts = production_catalog.read_call_contracts()
    planner = MuliuPlanner(None, production_catalog, 10)
    with pytest.raises(MuliuCallContractError, match=error):
        planner._parse_and_validate_contract(operation_steps([step], route_scope="overseas"), contracts)


@pytest.mark.parametrize("step, error", [
    (named_step("basic-overseas-cluster-4-ctime", {}), "必须声明 cn 或 overseas"),
    (named_step("merge-single-source-two-targets", dict(source_server_id=7010, first_target_server_id=7011,
                                                       second_target_server_id=7011, season=1, scenario=4001)),
     "必须互不相同"),
])
def test_named_steps_still_require_plan_level_contract_validation(production_catalog, step, error):
    planner = MuliuPlanner(None, production_catalog, 10)
    with pytest.raises(MuliuCallContractError, match=error):
        planner._parse_and_validate_contract(operation_steps([step]), production_catalog.read_call_contracts())


@pytest.mark.parametrize("invalid", ["kind", "root_extra", "step_extra"])
def test_named_object_normalization_does_not_bypass_strict_parsing(invalid):
    step = named_step("basic-server-info", {"server_id": "7010"})
    payload = {"kind": "operation", "summary": "查询", "steps": step}
    if invalid == "kind":
        del payload["kind"]
    elif invalid == "root_extra":
        payload["extra"] = 1
    else:
        step["extra"] = 1
    catalog = FakeCatalog()
    with pytest.raises(MuliuPlanError):
        MuliuPlanner(None, catalog, 10)._parse_and_validate_contract(json.dumps(payload), catalog.read_call_contracts())


@pytest.mark.asyncio
async def test_planner_accepts_distinct_legacy_and_named_steps_in_same_plan():
    steps = [json.loads(VALID_PATCH_PLAN)["steps"][0], named_step("basic-server-info", {"server_id": 7010})]
    ai = FakeAIClient([operation_steps(steps)])
    plan = await MuliuPlanner(ai, FakeCatalog(), 10).create_plan("查询补丁和服信息")
    assert [step.args for step in plan.steps] == [["-s", "6001", "-ck"], ["7010"]]
    assert [step["contract"] for step in review_candidate(ai.prompts[1][1])["steps"]] == [
        "single-server-patch-list-check", "basic-server-info",
    ]


@pytest.mark.asyncio
async def test_legacy_only_parameter_can_still_be_reviewed(production_catalog):
    step = {"path": "/home/serverGeneralScript/batch_server_query.py", "args": ["--servers", "7010", "--label", " "],
            "description": "批量查询"}
    ai = FakeAIClient([operation_steps([step])])
    plan = await MuliuPlanner(ai, production_catalog, 10).create_plan("批量查询")
    assert review_candidate(ai.prompts[1][1])["steps"] == [step]
    assert plan.steps[0].args == step["args"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_stage", ["initial", "semantic_review"])
async def test_named_format_repair_in_both_stages(invalid_stage):
    step = named_step("basic-server-info", {"server_id": 7010})
    valid = operation_steps([step])
    invalid = operation_steps([{**step, "args": ["7010"]}])
    if invalid_stage == "initial":
        responses = [invalid, valid, valid]
        stages = ["initial", "initial_repair", "semantic_review"]
    else:
        responses = [valid, invalid, valid]
        stages = ["initial", "semantic_review", "semantic_review_repair"]
    ai = FakeAIClient(responses)
    result = await MuliuPlanner(ai, FakeCatalog(), 10).create_plan_with_trace("7010服信息")

    assert_trace(result, responses, stages, 1)
    invalid_index = stages.index(invalid_stage)
    assert "必须且只能包含" in result.validation_errors[invalid_index]
    assert result.plan.steps[0].args == ["7010"]
    assert_named_prompt(ai.prompts[invalid_index + 1][1])


@pytest.mark.parametrize("timestamp, annotated", [("今天 18:00", True), (1793700000, False), ("1793700000", False)])
def test_named_timestamp_conversion_is_deterministic_and_idempotent(production_catalog, monkeypatch, timestamp, annotated):
    # The UTC date is still Nov 2, but in Beijing it is already Nov 3.
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 2, 18, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(time_text, "datetime", FixedClock)
    planner = MuliuPlanner(None, production_catalog, 10)
    contracts = production_catalog.read_call_contracts()
    raw = operation_steps([named_step("set-formal-open-time", {"timestamp": timestamp, "server_id": 7010})])
    plan, normalized = planner._parse_and_validate_contract(raw, contracts)
    assert not normalized
    assert plan.steps[0].args == ["7010", "--formal-open-time", "1793700000"]
    assert ("2026-11-03 18:00 北京时间" in plan.steps[0].description) is annotated
    assert convert_time_arguments(plan, contracts) is plan


@pytest.mark.parametrize("timestamp", ["今天", "11月7日", "尽快"])
def test_named_timestamp_rejects_ambiguous_time(production_catalog, timestamp):
    planner = MuliuPlanner(None, production_catalog, 10)
    raw = operation_steps([named_step("set-start-time-timestamp", {"server_id": 7010, "timestamp": timestamp})])
    with pytest.raises(MuliuPlanError, match="时间无法确定性换算"):
        planner._parse_and_validate_contract(raw, production_catalog.read_call_contracts())


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_named_planner_resolves_full_snapshot_with_folded_prompts(fallback):
    named = operation_steps([named_step("single-server-patch-list-check", {"server_id": 6001})])
    responses = [decision("reject")] * 2 + [named, named] if fallback else [named, named]
    ai = FakeAIClient(responses)
    catalog = SingleReadCatalog()
    result = await MuliuPlanner(ai, catalog, 10, enable_catalog_folding=True).create_plan_with_trace("关服")

    stages = ["initial", "semantic_review"]
    assert_trace(result, responses, stages + [f"full_fallback_{stage}" for stage in stages] if fallback else stages, 0)
    assert catalog.reads == 1
    assert result.plan.steps[0].args == ["-s", "6001", "-ck"]
    for _, prompt in ai.prompts[:2]:
        assert all(contract.name != "single-server-patch-list-check" for contract in parse_call_contracts(prompt).contracts)
    if fallback:
        assert all(catalog.text in prompt for _, prompt in ai.prompts[2:])
    assert review_candidate(ai.prompts[-1][1])["steps"][0]["contract"] == "single-server-patch-list-check"


@pytest.mark.asyncio
async def test_named_hotfix_planner_catalog_uses_active_keys_then_expands(production_catalog, production_catalog_path, tmp_path):
    from src.hotfix_thresholds import HotfixPlannerCatalog, ThresholdStore

    store = ThresholdStore(tmp_path / "db.sqlite3")
    store.initialize()
    catalog = HotfixPlannerCatalog(production_catalog_path, store)
    name = "hotfix-server-threshold"
    request = "给 5010 服热更战队交换人数为 1"
    params = {"server_id": "5010", "key": "faction_swap_team_member_min", "value": "1"}
    step = named_step(name, params, request)
    response = operation_steps([step])
    ai = FakeAIClient([response])
    planner = MuliuPlanner(ai, catalog, 10, plan_expander=store.expand_plan)
    result = await planner.create_plan_with_trace(request)

    assert result.response_stages == ("initial", "semantic_review")
    assert review_candidate(ai.prompts[1][1])["steps"] == [step]
    assert [step.args[-1] for step in result.plan.steps] == ["common", "client_avatar"]
    assert all(step.args[3:6] == ["faction_swap_team_member_num_min", "--table", "season_process_season_config"]
               for step in result.plan.steps)
    production_catalog.read_call_contracts().validate(result.plan)

    contracts = catalog.read_call_contracts()
    with pytest.raises(MuliuCallContractError, match="不符合任何已登记调用合同"):
        planner._parse_and_validate_contract(operation_steps([named_step(name, {**params, "key": "not_active"})]), contracts)
    with pytest.raises(MuliuCallContractError, match="未知调用合同"):
        planner._parse_and_validate_contract(operation_steps([named_step("hotfix-threshold-apply-multi-table", {})]), contracts)
