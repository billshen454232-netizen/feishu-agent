import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from src.admin_app import create_admin_app
from src.ai_client import AIGeneration
from src.config import MuliuConfig
from src.execution_report import ExecutionReportStore
from src.feishu_client import FeishuClient
from src.message_jobs import MessageJobStore
from src.muliu_executor import MuliuExecutor, MuliuHttpClient
from src.muliu_firewall import MuliuFirewall
from src.muliu_planner import MuliuPlanner
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuCallContractError, MuliuCallContracts, MuliuScriptCatalog
from src.ops_config_drafts import OpsConfigDraftStore
from src.ops_config_simulator import OpsConfigSimulator
from test_ops_config_drafts import CONFIG, CSRF, EDITOR, TestAccessVerifier, _headers, configuration

URL = '/api/ops-config/simulate'
ROOT = '/home/serverGeneralScript'


@pytest.fixture
def sandbox(tmp_path, monkeypatch, request):
    catalog = MuliuScriptCatalog(CONFIG / 'muliu_script_catalog.md')
    contracts = catalog.read_call_contracts()
    planner = MuliuPlanner(None, catalog, 10, plan_repair_attempts=0, environment_source=lambda: drafts.current().assets)
    answer = AsyncMock()
    monkeypatch.setattr(planner, '_generate', answer)
    firewall = MuliuFirewall(MuliuConfig(script_root=ROOT), contracts)
    env = CONFIG / 'server_environments.json'
    db = tmp_path / 'sandbox.sqlite3'
    report = ExecutionReportStore(db)
    report.initialize()
    drafts = OpsConfigDraftStore(db, env, catalog.read())
    drafts.initialize()
    if getattr(request, 'param', None) == 'without_overseas':
        data = drafts.current().data()
        del data['gvg_clusters']['overseas_devgvg']
        drafts.publish({'server_environments': data, 'expected_published_revision': 0}, editor=EDITOR)
    routes = MuliuPlanRouteResolver(str(env), contracts, drafts)
    before = drafts.state()
    db_before = db.read_bytes()
    forbidden = Mock(side_effect=AssertionError('sandbox reached a side-effect boundary'))
    for cls, methods in [(MuliuExecutor, ['execute_plan']), (MuliuHttpClient, ['execute_step', 'save_arguments', 'execute_task']),
                         (MessageJobStore, ['create_if_new', 'queue_for_worker', 'queue_read_query_for_worker']),
                         (FeishuClient, ['reply_card', 'reply_text', 'update_card']), (OpsConfigDraftStore, ['save'])]:
        for method in methods:
            monkeypatch.setattr(cls, method, forbidden)
    app = create_admin_app(report, access_verifier=TestAccessVerifier(), ops_config_drafts=drafts,
                           ops_config_editor_email=EDITOR, ops_config_simulator=OpsConfigSimulator(planner, contracts, firewall, routes))
    with TestClient(app, base_url='http://127.0.0.1') as client:
        yield client, answer, routes
    forbidden.assert_not_called()
    assert drafts.state() == before
    assert db.read_bytes() == db_before


def step(script, *args):
    return dict(path=f'{ROOT}/{script}', args=args, description='模拟步骤')


def run(sandbox, kind, steps):
    client, answer, _ = sandbox
    answer.return_value = json.dumps(dict(kind=kind, steps=steps, summary='测试'), ensure_ascii=False)
    response = client.post(URL, json={'text': '测试'}, headers=_headers('viewer'))
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    return response.json()


def test_default_timeout_is_three_minutes():
    assert OpsConfigSimulator(None, None, None, None)._timeout == 180.0


@pytest.mark.asyncio
@pytest.mark.parametrize('completed_initial', [False, True])
async def test_sandbox_deadline_preserves_completed_stages(completed_initial, caplog):
    calls = 0
    catalog = MuliuScriptCatalog(CONFIG / 'muliu_script_catalog.md')

    class AI:
        async def generate_with_provenance(self, history, prompt):
            nonlocal calls
            calls += 1
            if completed_initial and calls == 1:
                raw = json.dumps(dict(kind='operation', summary='private summary', steps=[step('basic_info.sh', '2010')]))
                return AIGeneration(raw, 'test-model', False)
            await asyncio.Event().wait()

    planner = MuliuPlanner(AI(), catalog, 10)
    result = await OpsConfigSimulator(planner, None, None, None, timeout_seconds=0.05).simulate('private request')
    trace = result['trace']
    assert calls == (2 if completed_initial else 1)
    assert result['kind'] == 'error' and '规划生成超时' in result['summary']
    assert result['checks'][0]['status'] == 'fail'
    assert trace['timed_out'] is True and trace['timeout_source'] == 'sandbox'
    assert isinstance(trace['elapsed_ms'], int) and trace['elapsed_ms'] >= 0
    assert trace['repair_attempts'] == 0
    assert trace['stages'] == (['initial'] if completed_initial else [])
    assert trace['validation_errors'] == ([None] if completed_initial else [])
    assert len(trace['ai_calls']) == int(completed_initial)
    if completed_initial:
        assert trace['ai_calls'][0]['model'] == 'test-model'
        assert trace['ai_calls'][0]['elapsed_ms'] >= 0
        assert '已完成阶段：initial' in result['checks'][0]['detail']
    assert f'ai_calls={int(completed_initial)}' in caplog.text
    assert 'private' not in caplog.text and 'private' not in str(trace)


@pytest.mark.asyncio
@pytest.mark.parametrize('error_cls', [TimeoutError, httpx.ReadTimeout])
async def test_downstream_timeout_during_review_repair_is_sanitized(error_cls, caplog):
    catalog = MuliuScriptCatalog(CONFIG / 'muliu_script_catalog.md')
    secret = 'https://user:password@example.test/private'
    raw = json.dumps(dict(kind='operation', summary='test', steps=[step('basic_info.sh', '2010')]))
    generate = AsyncMock(side_effect=[AIGeneration(raw, 'test-model', False),
                                      AIGeneration(secret, 'test-model', False), error_cls(secret)])

    class AI:
        generate_with_provenance = generate

    planner = MuliuPlanner(AI(), catalog, 10)
    result = await OpsConfigSimulator(planner, None, None, None).simulate('test')
    trace = result['trace']
    assert trace['timed_out'] is True and trace['timeout_source'] == 'downstream'
    assert trace['stages'] == ['initial', 'semantic_review']
    assert trace['validation_errors'] == [None, '模型返回的决策格式或参数未通过校验']
    assert trace['repair_attempts'] == 0
    assert len(trace['ai_calls']) == 2
    assert 'source=downstream' in caplog.text and 'ai_calls=2' in caplog.text
    assert secret not in caplog.text and secret not in str(result)


def test_lookup_uses_published_sandbox_assets(sandbox):
    client, answer, _ = sandbox
    answer.side_effect = [json.dumps(dict(kind='lookup', summary='核对', requests=[
        dict(tool='lookup_servers', server_ids=['2019', '9999']), dict(tool='load_modes', mode_ids=['D']),
    ])), json.dumps(dict(kind='clarify', summary='补充', steps=[]))]
    result = client.post(URL, json={'text': '国服2019清档'}, headers=_headers('viewer')).json()
    assert result['trace']['stages'] == ['lookup', 'initial'] and result['trace']['loaded_modes'] == ['D']
    assert all('2019：已登记测试服（cn/weekly，route_region=cn）' in call.args[0] for call in answer.await_args_list)
    assert '"server_id":"9999","registered":false' in answer.await_args_list[1].args[0]
    assert 'requests' not in str(result) and 'MULIU_CALL_CONTRACTS' not in str(result)


def test_read_operation(sandbox):
    result = run(sandbox, 'operation', [step('basic_info.sh', '2010')])
    assert result['kind'] == 'operation' and result['read_only'] is True
    assert result['route']['region'] == 'cn'
    assert result['execution_mode_label'] == '只读查询需群内确认'
    assert [c['status'] for c in result['checks']] == ['pass'] * 5


@pytest.mark.parametrize('host,region', [('5201', 'overseas'), ('2003', 'cn')])
@pytest.mark.parametrize('combined', [False, True])
def test_gmt_query_requires_standard_confirmation(sandbox, host, region, combined):
    steps = [step('basic_info.sh', host)] if combined else []
    steps.append(step('_bot/gmt_server_tab', 'query', host))
    result = run(sandbox, 'operation', steps)
    assert result['kind'] == 'operation' and result['read_only'] is True
    assert result['execution_mode_label'] == '只读查询需群内确认'
    assert result['route']['region'] == region
    assert result['steps'][-1]['contract_name'] == 'query-gmt-server-tab'
    assert [c['status'] for c in result['checks']] == ['pass'] * 5


@pytest.mark.parametrize(('args', 'label'), [
    (('query-status', '501201'), '只读查询需群内确认'),
    (('preview-prep', '5012', '明天10点', 'none'), '自动预检，修改需群内确认'),
    (('preview-match', '600001', '6001', '16', '5012', '17'), '自动预检，修改需群内确认'),
    (('apply-durations', '601001', '3', '0', 'a' * 64), None),
    (('apply-prep', '5012', 'none', '16', 'a' * 64), None),
    (('apply-match', '600001', '6001', '16', 'a' * 64), None),
])
def test_season_mode_confirmation_policies(sandbox, args, label):
    client, answer, _ = sandbox
    answer.return_value = json.dumps(dict(kind='operation', summary='测试', route_scope='overseas',
                                          steps=[step('_bot/gmt_season', *args)]))
    result = client.post(URL, json={'text': '海外战区赛季配置'}, headers=_headers('viewer')).json()
    assert 'a' * 64 not in str(result)
    if label:
        assert result['kind'] == 'operation' and result['execution_mode_label'] == label
        assert result['route']['region'] == 'overseas'
    else:
        assert result['kind'] == 'error'


@pytest.mark.parametrize('text, target, stages, durations, args, notes', [
    ('把海外 6010 的匹配期时长改为 10 分钟，公示期改为 5 分钟', 6010, [6, 7], ['10 分钟', '5 分钟'],
     ['6', '600', '7', '300'], ['匹配期', '600 秒 = 10分', '公示期', '300 秒 = 5分']),
    ('海外 601001 战区结算预告期改为 2 天', 601001, [3], ['2 天'], ['3', '172800'], ['结算预告期', '172800 秒 = 2天']),
    ('海外 601001 战区关服时长改为 1天10小时', 601001, [8], ['1天10小时'], ['8', '122400'], ['关服期', '122400 秒 = 1天10小时']),
])
def test_duration_preview_passes_all_five_checks(sandbox, text, target, stages, durations, args, notes):
    client, answer, _ = sandbox
    params = dict(target_id=target, stage_id=stages, duration=durations)
    step = dict(contract='preview-overseas-season-durations', params=params, description='预检')
    answer.return_value = json.dumps(dict(kind='operation', summary='预检', route_scope='overseas', steps=[step]))
    result = client.post(URL, json={'text': text}, headers=_headers('viewer')).json()
    assert [c['status'] for c in result['checks']] == ['pass'] * 5
    assert result['route']['region'] == 'overseas' and result['read_only']
    assert result['execution_mode_label'] == '自动预检，修改需群内确认'
    assert result['steps'][0]['args'] == ['preview-durations', str(target), *args]
    assert [p['note'] for p in result['steps'][0]['parameters'][2:]] == notes


def test_mode_t_unregistered_zone_named_preview_passes_all_checks(sandbox):
    text = '把海外 501201 战区的锁名额预告时间改为 2026-12-26 10:00，开放剧本按 1003 配置'
    client, answer, _ = sandbox
    answer.return_value = json.dumps(dict(kind='operation', summary='预检海外赛季配置', route_scope='overseas', steps=[dict(
        contract='preview-overseas-season-prep',
        params={'target_id': '501201', 'season_start_time': '2026-12-26 10:00', 'scenario_ids': '1003'},
        description='预检锁名额时间和开放剧本',
    )]))
    response = client.post(URL, json={'text': text}, headers=_headers('viewer'))
    assert response.status_code == 200
    result = response.json()
    assert result['kind'] == 'operation' and result['route']['region'] == 'overseas'
    assert result['trace']['stages'] == ['initial', 'semantic_review']
    assert [c['status'] for c in result['checks']] == ['pass'] * 5
    assert result['steps'][0]['contract_name'] == 'preview-overseas-season-prep'
    assert result['execution_mode_label'] == '自动预检，修改需群内确认'
    for call in answer.await_args_list:
        prompt = call.args[0]
        assert '不得仅因未在受控资产表登记而 reject 或 clarify' in prompt
        assert '匹配的 `next_server_id` 必须已登记为海外普通服' in prompt
        assert '501201：不在普通测试服资产表中' in prompt
        assert '501201：未在受控测试服资产中登记' not in prompt


@pytest.mark.parametrize('stale_clarify', [False, True])
def test_match_without_scenario_passes_all_five_checks(sandbox, stale_clarify):
    client, answer, _ = sandbox
    text = '给海外战区 501201 匹配下赛季服务器 5013'
    name = 'preview-overseas-season-match'
    step = dict(contract=name, params=dict(target_id=501201, next_server_id=[5013]), description='预检')
    answer.return_value = json.dumps(dict(kind='operation', summary='预检', route_scope='overseas', steps=[step]))
    if stale_clarify:
        answer.return_value = json.dumps(dict(kind='clarify', summary='请补充下赛季服务器对应的剧本号', steps=[]))
    result = client.post(URL, json={'text': text}, headers=_headers('viewer')).json()
    assert result['kind'] == 'operation' and result['route']['region'] == 'overseas'
    assert result['trace']['stages'] == ['initial', 'semantic_review']
    assert [c['status'] for c in result['checks']] == ['pass'] * 5
    assert result['steps'][0]['contract_name'] == name
    assert result['steps'][0]['args'] == ['preview-match', '501201', '5013', 'auto']
    assert '唯一的开放剧本' in result['steps'][0]['parameters'][-1]['note']
    assert result['read_only'] and result['execution_mode_label'] == '自动预检，修改需群内确认'


def test_gmt_preview_and_direct_apply_have_distinct_policies(sandbox):
    preview = run(sandbox, 'operation', [step('_bot/gmt_server_tab', 'preview', '5201', '10', '16')])
    assert preview['execution_mode_label'] == '自动预检，修改需群内确认'
    apply = run(sandbox, 'operation', [step('_bot/gmt_server_tab', 'apply', '5201', '10', '16', 'a' * 64)])
    assert apply['kind'] == 'error' and 'a' * 64 not in str(apply)


@pytest.mark.parametrize('text,scope,region', [
    ('重启海外DEV GVG', 'overseas_devgvg', 'overseas'),
    ('重启国服Weekly GVG', 'weeklygvg', 'cn'),
])
def test_topology_restart_skips_planner(sandbox, monkeypatch, text, scope, region):
    client, answer, _ = sandbox
    planner = AsyncMock(side_effect=AssertionError('shortcut reached planner'))
    monkeypatch.setattr(MuliuPlanner, 'create_plan_with_trace', planner)

    response = client.post(URL, json={'text': text}, headers=_headers('viewer'))

    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    planner.assert_not_awaited()
    answer.assert_not_awaited()
    result = response.json()
    assert result['kind'] == 'operation' and result['read_only'] is True
    assert result['route_scope'] == result['route']['region'] == region
    assert [c['status'] for c in result['checks']] == ['pass'] * 5
    assert [s['args'] for s in result['steps']] == [['preview-stop', scope], ['preview-start-after-stop', scope]]
    assert [s['contract_name'] for s in result['steps']] == [f'preview-{region}-gvg-topology'] * 2
    assert result['trace']['stages'] == ['topology_fast_path'] and result['trace']['ai_calls'] == []


@pytest.mark.parametrize('sandbox', ['without_overseas'], indirect=True)
def test_topology_restart_without_active_overseas_registration(sandbox):
    client, answer, _ = sandbox
    response = client.post(URL, json={'text': '重启海外DEV GVG'}, headers=_headers('viewer'))

    assert response.status_code == 200
    result = response.json()
    assert result['kind'] == 'error' and result['route'] is None
    assert [c['status'] for c in result['checks']] == ['pass', 'pass', 'pass', 'fail', 'skip']
    assert result['summary'] == '无法选择唯一目标区域，请核对服号与区域。'
    assert result['trace']['stages'] == ['topology_fast_path'] and result['trace']['ai_calls'] == []
    answer.assert_not_awaited()


@pytest.mark.parametrize('gate', ['contract', 'firewall'])
def test_topology_restart_cannot_bypass_validation(sandbox, monkeypatch, gate):
    client, answer, _ = sandbox
    if gate == 'contract':
        monkeypatch.setattr(MuliuCallContracts, 'validate', Mock(side_effect=MuliuCallContractError('拒绝合同')))
    else:
        monkeypatch.setattr(MuliuFirewall, '_validate_path', reject_path)

    response = client.post(URL, json={'text': '重启国服Weekly GVG'}, headers=_headers('viewer'))

    assert response.status_code == 200
    result = response.json()
    index = 1 if gate == 'contract' else 2
    assert result['kind'] == 'error' and result['route'] is None
    assert [c['status'] for c in result['checks']] == ['pass'] * index + ['fail'] + ['skip'] * (4 - index)
    assert result['trace']['stages'] == ['topology_fast_path'] and result['trace']['ai_calls'] == []
    answer.assert_not_awaited()


def test_write_operation(sandbox):
    result = run(sandbox, 'operation', [step('starttime', '2010', '2026-11-07T10:00', '--backup', 'yes'),
                                        step('exc_server_merge.sh', '2010', '2018', '2016', '1', '3001')])
    assert result['kind'] == 'operation' and result['read_only'] is False
    clock, merge = result['steps']
    assert clock['args'][1] == '1794016800'
    assert '10:00' in clock['parameters'][1]['note']
    assert [p['label'] for p in merge['parameters']] == ['来源服', '第一目标服', '第二目标服', '赛季', '剧本']


@pytest.mark.parametrize('kind', ['clarify', 'reject'])
def test_no_operation(sandbox, kind):
    result = run(sandbox, kind, [])
    assert result['kind'] == kind and result['steps'] == []
    assert [c['status'] for c in result['checks']] == ['pass'] + ['skip'] * 4


@pytest.mark.parametrize('sid, scope', [('6020', 'cn'), ('2019', 'overseas')])
def test_planner_scope_conflict_is_a_safe_simulation_error(sandbox, sid, scope):
    client, answer, _ = sandbox
    answer.return_value = json.dumps(dict(kind='operation', summary='起服', route_scope=scope, steps=[
        dict(contract='start-server', params={'server_id': sid}, description='起服'),
    ]))
    response = client.post(URL, json={'text': f'{sid}起服'}, headers=_headers('viewer'))
    assert response.status_code == 200
    result = response.json()
    assert result['kind'] == 'error' and result['route'] is None and not result['steps']
    assert result['summary'] == '指定区域与目标服登记区域不一致，请核对服号和区域。'
    assert [c['status'] for c in result['checks']] == ['fail'] + ['skip'] * 4
    assert result['checks'][0]['detail'] == result['summary']
    answer.assert_awaited_once()


@pytest.mark.parametrize('gate', ['planner', 'firewall', 'route'])
def test_rejected_gate(sandbox, monkeypatch, gate):
    _, answer, routes = sandbox
    if gate == 'planner':
        answer.side_effect = lambda *_: 'invalid JSON'
    elif gate == 'route':
        monkeypatch.setattr(routes, 'resolve', Mock(side_effect=MuliuRoutingError('未知路由区域')))
    else:
        monkeypatch.setattr(MuliuFirewall, '_validate_path', reject_path)
    result = run(sandbox, 'operation', [step('basic_info.sh', '2010')])
    index = {'planner': 0, 'firewall': 2, 'route': 3}[gate]
    assert result['kind'] == 'error'
    assert [c['status'] for c in result['checks']] == ['pass'] * index + ['fail'] + ['skip'] * (4 - index)


def reject_path(*_):
    from src.muliu_firewall import MuliuFirewallError
    raise MuliuFirewallError('路径被拒绝')


@pytest.mark.parametrize(('status', 'headers', 'body'), [
    (403, {}, {'json': {'text': '查询'}}), (403, _headers('invalid'), {'json': {'text': '查询'}}),
    (415, CSRF, {'content': 'text'}), (400, CSRF, {'json': {'text': ' '}}),
    (400, CSRF, {'json': {'text': 'a' * 1001}}), (400, CSRF, {'json': {'text': 'a' * 17000}}),
    (400, {**CSRF, 'content-type': 'application/json'}, {'content': '{'}),
    (503, _headers('viewer'), {'json': {'text': '查询'}}),
])
def test_http_errors(configuration, status, headers, body):
    client, _ = configuration
    response = client.post(URL, headers=headers, **body)
    assert response.status_code == status
    assert response.headers['cache-control'] == 'no-store'


def test_catalog_and_page(configuration):
    client, store = configuration
    response = client.get('/api/ops-config', headers=_headers('owner'))
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    state = response.json()
    for key, value in store.state().items():
        assert state[key] == value
    assert state['can_edit'] is True and state['simulator_enabled'] is False
    contracts = MuliuScriptCatalog(CONFIG / 'muliu_script_catalog.md').read_call_contracts().contracts
    cards = state['capabilities']
    assert [c['contract_name'] for c in cards] == [c.name for c in contracts]
    durations = next(c for c in cards if c['contract_name'] == 'preview-overseas-season-durations')
    assert len(durations['examples']) == 2 and '阶段 2–8' in durations['summary']
    match = next(c for c in cards if c['contract_name'] == 'preview-overseas-season-match')
    assert '给海外战区 501201 匹配下赛季服务器 5013' in match['examples']
    assert '剧本号可省略' in match['summary'] and '海外 Worker' in match['summary']
    for card, contract in zip(cards, contracts):
        assert (card['path'], card['risk']) == (contract.path, contract.risk)
        assert len(card['command_tokens']) == 1 + len(contract.args)
        assert all(card[key] for key in ('title', 'category', 'summary', 'scope_label', 'risk_label'))
    page = client.get('/ops-config')
    assert page.status_code == 200 and page.headers['cache-control'] == 'no-store'
    assert '在线试跑沙箱' in page.text and '人话能力目录' in page.text
    assert '<details class="panel advanced" id="advanced-config">' in page.text
