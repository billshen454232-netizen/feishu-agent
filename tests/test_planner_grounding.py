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
