import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.asset_grounding import AssetGrounding
from src.blocked_decision import BlockCode, classify_block
from src.muliu_plan import MuliuPlanError, MuliuPlanKind, parse_plan
from src.muliu_planner import MuliuPlanGenerationError, MuliuPlanner, MuliuPlanningProgress
from src.muliu_script_catalog import parse_call_contracts
from src.server_environments import ServerEnvironments
from test_muliu_planner import FakeAIClient, SingleReadCatalog, assert_trace, decision


@pytest.fixture
def assets():
    return ServerEnvironments.load(Path(__file__).parents[1] / 'config/server_environments.json')


def lookup(*requests):
    return json.dumps({'kind': 'lookup', 'summary': '核对', 'requests': list(requests)})


MODES = {'tool': 'load_modes', 'mode_ids': ['E', 'F']}
SERVERS = {'tool': 'lookup_servers', 'server_ids': ['2019', '9999']}


def test_grounding_separates_temporal_and_business_parameters(assets):
    text = '国服2019清档，2019清档，海外5000、9999服，2026-11-01 10:30:00，1794016800，2026年1月2日'
    facts = AssetGrounding.build(assets, text)
    assert facts.candidates == facts.targets == ('2019', '5000', '9999')
    assert '2019：已登记测试服（cn/weekly，route_region=cn）' in facts.prompt()
    assert '5000：已登记测试服（hmt/dev，route_region=overseas）' in facts.prompt()
    assert '9999：未在受控测试服资产中登记' in facts.prompt()
    assert 'weeklygvg' in facts.prompt() and 'overseas_devgvg' in facts.prompt()
    text = '将国服2019服改为4001剧本，赛季999，2026.11.01 10:00:00.876，Bearer 8888'
    facts = AssetGrounding.build(assets, text)
    assert facts.targets == ('2019',) and facts.candidates == ('2019', '4001', '999')
    assert classify_block('clarify', '缺少时间', text, facts).code == BlockCode.BLOCK_MISSING_PARAM
    assert not AssetGrounding.build(assets, '国服 DEV GVG 中心号 260005 查时').targets


def test_season_grounding_defers_unregistered_zone_to_worker(assets):
    text = '把海外 501201 战区的锁名额预告时间改为 2026-12-26 10:00，开放剧本按 1003 配置'
    facts = AssetGrounding.build(assets, text)
    assert facts.targets == facts.gmt_zone_candidates == ('501201',)
    assert facts.candidates == ('501201', '1003')
    prompt = facts.prompt()
    assert '501201：不在普通测试服资产表中（若为海外模式 T 战区号，交由海外 Worker 预检向 GMT 实时核验；普通服操作仍按未登记处理）' in prompt
    assert '501201：未在受控测试服资产中登记' not in prompt
    assert '匹配目标服 next_server_id 仍必须已登记为海外普通服' in prompt


@pytest.mark.parametrize('text', ['国服9999清档', '海外9999清档', '给海外战区 600001 匹配下赛季服务器 9999 对应剧本 16'])
def test_grounding_still_blocks_unregistered_ordinary_server(assets, text):
    facts = AssetGrounding.build(assets, text)
    assert '9999：未在受控测试服资产中登记' in facts.prompt()
    decision = classify_block('clarify', '缺少时间', text, facts)
    assert decision.code == BlockCode.BLOCK_UNKNOWN_SERVER and decision.unknown_ids == ('9999',)


@pytest.mark.parametrize(('reason', 'code'), [
    ('缺少时间', BlockCode.BLOCK_MISSING_PARAM), ('请说明', BlockCode.BLOCK_CLARIFY),
])
def test_season_clarify_is_not_reclassified_as_unknown_server(assets, reason, code):
    text = '把海外 501201 战区改一下锁名额时间'
    facts = AssetGrounding.build(assets, text)
    assert classify_block('clarify', reason, text, facts).code == code
    assert classify_block('MuliuRoutingError', '', text, facts, unknown_ids=('501201',)).code == BlockCode.BLOCK_UNKNOWN_SERVER


def test_match_grounding_and_clarify_do_not_treat_next_season_as_parameter(assets):
    text = '给海外战区 501201 匹配下赛季服务器 5013'
    facts = AssetGrounding.build(assets, text)
    assert facts.targets == ('501201', '5013') and facts.gmt_zone_candidates == ('501201',)
    assert facts.fact('5013').route_region == 'overseas'
    decision = classify_block('clarify', '请补充下赛季服务器 5013 对应的剧本号', text, facts)
    assert decision.code == BlockCode.BLOCK_MISSING_PARAM
    assert decision.missing_fields == ('scenario',)
    assert '请补充剧本' in decision.render() and '赛季' not in decision.render()


def test_season_grounding_does_not_exempt_cn_targets(assets):
    text = '查询海外 2019 战区赛季阶段'
    facts = AssetGrounding.build(assets, text)
    assert not facts.gmt_zone_candidates
    assert '2019：已登记测试服（cn/weekly' in facts.prompt()
    decision = classify_block('MuliuRoutingError', '目标服登记为国服', text, facts, cross_region=True)
    assert decision.code == BlockCode.BLOCK_CROSS_REGION


@pytest.mark.asyncio
async def test_one_snapshot_for_lookup_compilation_review_and_audit(assets):
    source, catalog = Mock(return_value=assets), SingleReadCatalog()
    request = lookup(MODES, SERVERS, {'tool': 'lookup_servers', 'region': 'hmt'})
    operation = json.dumps(dict(kind='operation', summary='清档', steps=[
        dict(contract='clear-server', params={'server_id': '2019'}, description='清档')]))
    ai = FakeAIClient([request, operation, operation])
    planner = MuliuPlanner(ai, catalog, 10, enable_catalog_folding=True, environment_source=source)
    progress = MuliuPlanningProgress()
    with progress.collect():
        result = await planner.create_plan_with_trace('国服2019清档')
    assert result.plan.kind == MuliuPlanKind.OPERATION and result.plan.steps[0].args == ['2019']
    assert_trace(result, [request, operation, operation], ['lookup', 'initial', 'semantic_review'], 0)
    trace = result.trace
    assert trace.lookup_requests == (MODES, SERVERS, {'tool': 'lookup_servers', 'region': 'hmt'})
    assert trace.loaded_modes == ('E', 'F')
    assert trace.response_stages == tuple(progress.response_stages) == result.response_stages
    assert trace.ai_calls == tuple(progress.ai_calls) == result.ai_calls
    assert trace.lookup_results[1]['servers'][1] == {'server_id': '9999', 'registered': False}
    assert trace.lookup_results[2]['servers'][0]['server_id'] == '5000'
    assert all(f['region'] == 'hmt' for f in trace.lookup_results[2]['servers'])
    assert '### 模式 E：' not in ai.prompts[0][1]
    for _, prompt in ai.prompts[1:]:
        assert '禁止再次返回 lookup' in prompt and '"registered":false' in prompt
        assert '### 模式 E：' in prompt and '### 模式 F：' in prompt and '### 模式 H：' not in prompt
        names = {c.name for c in parse_call_contracts(prompt).contracts}
        assert {'set-formal-open-time', 'clear-server'} <= names and 'single-server-patch-list-check' not in names
    source.assert_called_once_with()
    assert catalog.reads == 1
    with pytest.raises(MuliuPlanError):
        parse_plan(request)


@pytest.mark.asyncio
async def test_grounding_in_both_repair_prompts_and_refresh_between_requests(assets):
    source = Mock(side_effect=[assets, ServerEnvironments.from_data({'regions': {}})])
    valid = decision('knowledge')
    ai = FakeAIClient(['bad', valid, 'bad', valid, decision('clarify')])
    catalog = Mock(read=Mock(return_value=SingleReadCatalog().text))
    planner = MuliuPlanner(ai, catalog, 10, environment_source=source)
    result = await planner.create_plan_with_trace('国服2019清档 完成后起服')
    assert result.repair_attempts == 2
    for _, prompt in ai.prompts:
        assert '2019：已登记测试服（cn/weekly，route_region=cn）' in prompt
        assert '整单一次确认' in prompt and '禁止猜成年份' in prompt
        assert '初判、语义复核和修复均不得仅因未在受控资产表登记而 reject 或 clarify' in prompt
    await planner.create_plan('国服2019清档')
    assert '2019：未在受控测试服资产中登记' in ai.prompts[-1][1]
    assert source.call_count == catalog.read.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('request_json', [
    lookup(), lookup(None), lookup({'tool': 'write'}), lookup({'tool': 'load_modes', 'mode_ids': []}),
    lookup({'tool': 'load_modes', 'mode_ids': ['Z']}), lookup({'tool': 'load_modes', 'mode_ids': list('ABCDE')}),
    lookup(MODES, MODES, MODES), lookup({**SERVERS, 'region': 'cn'}), lookup({'tool': 'lookup_servers', 'region': []}),
    lookup({'tool': 'lookup_servers', 'server_ids': ['../']}), lookup({**MODES, 'path': 'forbidden'}),
    lookup({'tool': 'lookup_servers', 'server_ids': [True]}),
])
async def test_invalid_lookup_fails_closed_without_fallback_loop(request_json, assets):
    ai = FakeAIClient([request_json])
    planner = MuliuPlanner(ai, SingleReadCatalog(), 10, enable_catalog_folding=True, environment_source=assets)
    with pytest.raises(MuliuPlanGenerationError) as caught:
        await planner.create_plan('2019清档')
    assert_trace(caught.value, [request_json], ['lookup'], 0)
    assert caught.value.validation_errors[0] and not caught.value.trace.loaded_modes
    assert len(ai.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('responses,stages', [
    ([lookup(MODES), lookup(SERVERS)], ['lookup', 'lookup']),
    ([lookup(MODES), 'bad'], ['lookup', 'initial']),
    ([lookup(MODES), decision('reject'), decision('reject'), lookup(SERVERS)],
     ['lookup', 'initial', 'semantic_review', 'full_fallback_lookup']),
])
async def test_lookup_limit_and_failure_audit_survive_full_fallback(responses, stages, assets):
    ai = FakeAIClient(responses)
    planner = MuliuPlanner(ai, SingleReadCatalog(), 10, plan_repair_attempts=0,
                          enable_catalog_folding=True, environment_source=assets)
    with pytest.raises(MuliuPlanGenerationError) as caught:
        await planner.create_plan('2019清档')
    assert_trace(caught.value, responses, stages, 0)
    assert caught.value.trace.loaded_modes == ('E', 'F') and len(ai.prompts) == len(responses)
    assert caught.value.trace.ai_calls == caught.value.ai_calls
