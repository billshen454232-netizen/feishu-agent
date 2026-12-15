import json
from pathlib import Path

import pytest

from src.muliu_catalog_index import CatalogRecallHintStore
from src.muliu_plan import MuliuPlan, MuliuPlanError, MuliuPlanKind
from src.muliu_planner import MuliuPlanGenerationError, MuliuPlanner
from src.muliu_script_catalog import parse_call_contracts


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
@pytest.mark.parametrize('kind', ['operation', 'clarify', 'knowledge', 'team_kb'])
async def test_folded_pass_uses_full_contracts_without_fallback(kind):
    # The patch contract is deliberately outside the recalled shutdown section.
    raw = VALID_PATCH_PLAN if kind == 'operation' else decision(kind)
    responses = [raw] if kind == 'clarify' else [raw, raw]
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
        MuliuPlanner._build_semantic_review_prompt(request, "", candidate),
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
