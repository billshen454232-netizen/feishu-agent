"""Overseas center 4 must never be confused with the domestic Weekly center."""
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.conversation import ConversationStore
from src.gvg_connection import (GVG_QUERY_PATH, GvgChangeStore, GvgQueryError, WeeklyGvgChange,
                                WeeklyGvgScope, change_request, parse_preview)
from src.gvg_topology import GVG_TOPOLOGY_PATH
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor, _plan_to_json
from src.muliu_firewall import MuliuFirewall, MuliuFirewallError
from src.muliu_plan import MuliuPlan, MuliuStep, parse_plan
from src.muliu_planner import MuliuPlanner, convert_time_arguments
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog, MuliuCallContractError
from src.muliu_worker import ClaimedWorkerJob, MuliuWorker
from src.ops_config_drafts import OpsConfigDraftStore, OpsConfigError, validate_environment_fields
from src.server_environments import ServerEnvironments, ServerEnvironmentsError
from tests.test_gvg_connection import FakeGvgManager
from tests.test_muliu_worker import RecordingExecutor, RecordingGatewayClient, make_config
from tools.generate_runner_manifest import generate

CONFIG = Path(__file__).parents[1] / 'config'
ENV = CONFIG / 'server_environments.json'
CATALOG = MuliuScriptCatalog(CONFIG / 'muliu_script_catalog.md')
CONTRACTS = CATALOG.read_call_contracts()
SCOPE = 'overseas_devgvg'
START = '/home/serverGeneralScript/starttime'


def plan(path, args, region='overseas'):
    return MuliuPlan('测试', [MuliuStep(path, args, '步骤')], route_scope=region)


@pytest.mark.parametrize('invalid', [
    {'regions': []}, {'regions': 'hmt'}, {'regions': ['hmt', 'hmt']}, {'regions': ['hmt', 'cn']},
    {'regions': ['cn']}, {'regions': ['hmt', 'missing']}, {'regions': [None]}, {'region': 'hmt'},
    {'game_environment': 'lqa'}, {'game_environment': 'weekly'}, {'primary_node': '4'}, {'nodes': ['4']}, {'nodes': None}, {'number': 5},
])
def test_shared_schema_rejects_invalid_references(invalid):
    data = json.loads(ENV.read_text(encoding='utf-8'))
    data['gvg_clusters'][SCOPE].update(invalid)
    with pytest.raises(ServerEnvironmentsError):
        ServerEnvironments.from_data(data)
    with pytest.raises(OpsConfigError):
        validate_environment_fields(data)


def test_hot_publish_and_pinned_membership(tmp_path):
    store = OpsConfigDraftStore(tmp_path / 'ops.db', ENV, CATALOG.read())
    store.initialize()
    previous = store.current()
    resolver = MuliuPlanRouteResolver('unused', CONTRACTS, store)
    assert len(resolver.weekly_scope(SCOPE).game_servers) == 8
    assert previous.assets.gvg_clusters['weeklygvg'].regions == ('cn',)
    assert previous.assets.gvg_clusters[SCOPE].regions == ('hmt', 'global', 'kr', 'vn')
    data = previous.data()
    data['gvg_clusters'][SCOPE]['primary_node'] = ''
    data['regions']['vn']['environments']['dev'].append('75123')
    store.publish({'server_environments': data, 'expected_published_revision': 0}, editor='test')
    assert SCOPE in store.read_catalog() and '75123' in resolver.weekly_scope(SCOPE).game_servers
    with store.pin(previous):
        assert '75123' not in resolver.weekly_scope(SCOPE).game_servers
    with pytest.raises(OpsConfigError):
        store.publish(dict(expected_published_revision=1, region='vn', env='dev', action='add', server_ids=['4']),
                      editor='test', mode='servers')


@pytest.mark.parametrize('args', [['4'], ['4', 'ctime', '--backup', 'yes'], ['4', '1790820000', '--backup', 'yes']])
def test_debug_only_explicit_overseas(args):
    firewall = MuliuFirewall(make_config().muliu, CONTRACTS)
    resolver = MuliuPlanRouteResolver(str(ENV), CONTRACTS)
    allowed = plan(START, args)
    firewall.validate(allowed)
    with pytest.raises(MuliuFirewallError):
        MuliuFirewall(make_config().muliu).validate(allowed)
    assert resolver.resolve(allowed).region == 'overseas' and not CONTRACTS.is_read_only(allowed)
    for region in (None, 'cn'):
        with pytest.raises(MuliuFirewallError):
            firewall.validate(plan(START, args, region))
    with pytest.raises(MuliuFirewallError):
        firewall.validate(replace(allowed, steps=allowed.steps * 2))
    assert resolver.resolve(plan(START, ['2022', *args[1:]], None)).region == 'cn'


def test_old_local_executor_cannot_route_same_number_centers():
    from src.message_worker import MessageJobProcessor
    from src.config import RuntimeConfig

    local = SimpleNamespace(_config=SimpleNamespace(runtime=RuntimeConfig(role='local')))
    with pytest.raises(MuliuRoutingError):
        MessageJobProcessor._check_execution_mode(local, plan(START, ['4']))
    MessageJobProcessor._check_execution_mode(local, plan(START, ['2022'], None))


def test_time_conversion_and_scoped_write_restriction():
    converted = convert_time_arguments(plan(START, ['4', '2026-11-07T10:00', '--backup', 'yes']), CONTRACTS)
    CONTRACTS.validate(converted)
    assert converted.steps[0].args[1].isdigit() and converted.route_scope == 'overseas'
    for other in ('5', '{server_id}'):
        bad = CATALOG.read().replace('"args": ["4"], "variables": {}', f'"args": ["{other}"], "variables": {{}}')
        with pytest.raises(MuliuCallContractError):
            MuliuScriptCatalog.from_text(bad).read_call_contracts()
    prompt = MuliuPlanner._build_prompt('查海外 DEV GVG 时间', '')
    assert 'basic-overseas-cluster-4-ctime' in prompt and 'route_scope:"overseas"' in prompt
    assert SCOPE in prompt and 'reset-overseas-gvg-start-time' in prompt


@pytest.mark.parametrize('region', ['cn', 'overseas'])
def test_region_manifest(tmp_path, region):
    path = tmp_path / 'manifest.json'
    assert generate(output_path=path, region=region)
    assert generate(output_path=path, region=region, check=True)
    contracts = json.loads(path.read_text(encoding='utf-8'))['contracts']
    center = [c for c in contracts if c['path'] == START and c['args'][0] == '4']
    assert len(center) == (3 if region == 'overseas' else 0)
    routes = [c['variables']['scope'] for c in contracts if c['path'] == GVG_TOPOLOGY_PATH]
    assert len(routes) == 3 and all((s == SCOPE) == (region == 'overseas') for s in routes)
    assert all(c['path'] != GVG_QUERY_PATH for c in contracts)


@pytest.mark.parametrize('scope,region,foreign', [(SCOPE, 'overseas', '2016'), ('weeklygvg', 'cn', '5000'),
                                                   (SCOPE, 'overseas', '7010')])
def test_connection_and_topology_scope_isolation(scope, region, foreign):
    resolver = MuliuPlanRouteResolver(str(ENV), CONTRACTS)
    other = 'cn' if region == 'overseas' else 'overseas'
    for path in (GVG_QUERY_PATH, GVG_TOPOLOGY_PATH):
        assert resolver.resolve(plan(path, ['list', scope], region)).region == region
        with pytest.raises(MuliuRoutingError):
            resolver.resolve(plan(path, ['list', scope], other))
    assert resolver.resolve(plan(GVG_TOPOLOGY_PATH, ['stop', scope, 'a'*64], None)).region == region
    for mode in ('preview-keep', 'preview-connect', 'preview-disconnect'):
        with pytest.raises(MuliuRoutingError):
            resolver.resolve(plan(GVG_QUERY_PATH, [mode, scope, foreign], region))
    with pytest.raises(MuliuRoutingError):
        resolver.resolve(plan(GVG_QUERY_PATH, ['apply', scope, 'a'*16, foreign], None))


@pytest.mark.asyncio
@pytest.mark.parametrize('text,scope,region,expected_modes', [
    ('重启海外DEV GVG', SCOPE, 'overseas', ['preview-stop', 'preview-start-after-stop']),
    ('重启国服Weekly GVG', 'weeklygvg', 'cn', ['preview-stop', 'preview-start-after-stop']),
    ('国服Weekly GVG重启', 'weeklygvg', 'cn', ['preview-stop', 'preview-start-after-stop']),
    ('关闭海外DEV GVG', SCOPE, 'overseas', ['preview-stop']),
    ('启动国服DEV GVG', 'devgvg', 'cn', ['preview-start']),
])
async def test_feishu_topology_short_command_queues_read_preview(tmp_path, text, scope, region, expected_modes):
    config = make_config()
    config = replace(config, runtime=replace(config.runtime, role='gateway'))
    store = MessageJobStore(tmp_path / 'jobs.db')
    store.initialize()
    store.create_if_new('om_topology', 'event', 'oc_group', 'ou_requester', text, chat_type='group')
    planner = SimpleNamespace(create_plan_with_trace=AsyncMock(side_effect=AssertionError('shortcut reached planner')))
    feishu = SimpleNamespace(reply_text=AsyncMock(), reply_card=AsyncMock())
    processor = MessageJobProcessor(
        config, store, ConversationStore(4), None, feishu, operation_planner=planner,
        muliu_firewall=MuliuFirewall(config.muliu, CONTRACTS),
        route_resolver=MuliuPlanRouteResolver(str(ENV), CONTRACTS),
    )

    await processor.process_one('om_topology')

    planner.create_plan_with_trace.assert_not_awaited()
    feishu.reply_text.assert_not_awaited()
    feishu.reply_card.assert_not_awaited()
    job = store.claim_next_worker_job('test-worker')
    assert job is not None and job.route_region == region
    preview = parse_plan(job.plan_json)
    assert preview.route_scope == region and CONTRACTS.is_read_only(preview)
    assert [(step.path, step.args) for step in preview.steps] == [
        (GVG_TOPOLOGY_PATH, [mode, scope]) for mode in expected_modes
    ]


def test_connection_switch_and_scope_bound_recovery(tmp_path):
    store = GvgChangeStore(tmp_path / 'changes.db')
    manager = FakeGvgManager()
    scope = WeeklyGvgScope.load(ENV, SCOPE)
    manager.values = dict.fromkeys(scope.game_servers, '4')
    change = WeeklyGvgChange(scope, store, manager, 'om_1')
    assert change_request('海外 DEV GVG 断开 5000') == ('preview-disconnect', SCOPE, '5000')
    raw = change.preview('preview-disconnect', '5000')
    with pytest.raises(GvgQueryError):
        parse_preview(raw, 'om_1')
    identifier, _, targets = parse_preview(raw, 'om_1', SCOPE)
    assert targets == ['5000'] and not manager.writes
    change.apply(identifier, targets)
    assert manager.values['5000'] == 'nil'
    with pytest.raises(GvgQueryError, match='不属于'):
        WeeklyGvgChange(WeeklyGvgScope.load(ENV), store, manager, 'om_2').preview('preview-restore', identifier)
    connect = WeeklyGvgChange(scope, store, manager, 'om_3')
    update = json.loads(connect.preview('preview-connect', '5000'))
    connect.apply(update['id'], update['targets'])
    assert manager.values['5000'] == '4'
    keep = WeeklyGvgChange(scope, store, manager, 'om_4')
    preview = json.loads(keep.preview('preview-keep', '5000'))
    assert len(preview['targets']) == 7
    keep.apply(preview['id'], preview['targets'])
    restore = WeeklyGvgChange(scope, store, manager, 'om_5')
    recovery = json.loads(restore.preview('preview-restore', preview['id']))
    restore.apply(recovery['id'], recovery['targets'])
    assert set(manager.values.values()) == {'4'}


@pytest.mark.asyncio
@pytest.mark.parametrize('scope,region', [(SCOPE, 'overseas'), ('weeklygvg', 'cn')])
async def test_worker_sm_selection(monkeypatch, scope, region):
    config = make_config()
    settings = replace(config.server_manager, enabled=True, regions={region: 'https://example.invalid'})
    gateway = RecordingGatewayClient()
    resolver = MuliuPlanRouteResolver(str(ENV), CONTRACTS)
    worker = MuliuWorker(replace(config, server_manager=settings), MuliuFirewall(config.muliu, CONTRACTS),
                          gateway, resolver, call_contracts=CONTRACTS)
    calls = []
    monkeypatch.setattr(worker, '_sm_client', lambda route: SimpleNamespace(
        read_gvg_config=lambda server: calls.append((route, server)) or 'NSLG_GVGZONENUM = 4'))
    query = plan(GVG_QUERY_PATH, ['list', scope], region)
    await worker._execute_claimed_job(ClaimedWorkerJob('om_list', _plan_to_json(query), region))
    assert gateway.results[0][1].succeeded
    assert sorted(calls) == [(region, server) for server in resolver.weekly_scope(scope).game_servers]


@pytest.mark.asyncio
async def test_worker_rejects_wrong_lane_before_dispatch(monkeypatch):
    class Executor(RecordingExecutor):
        instances = []

    monkeypatch.setattr('src.muliu_worker.MuliuExecutor', Executor)
    config = make_config()
    gateway = RecordingGatewayClient()
    worker = MuliuWorker(config, MuliuFirewall(config.muliu, CONTRACTS), gateway,
                          MuliuPlanRouteResolver(str(ENV), CONTRACTS), call_contracts=CONTRACTS)
    for request in (plan(START, ['4', 'ctime', '--backup', 'yes']), plan(GVG_TOPOLOGY_PATH, ['list', SCOPE])):
        before = len(Executor.instances)
        await worker._execute_claimed_job(ClaimedWorkerJob('wrong', _plan_to_json(request), 'cn'))
        assert not gateway.results[-1][1].succeeded and len(Executor.instances) == before
        await worker._execute_claimed_job(ClaimedWorkerJob('right', _plan_to_json(request), 'overseas'))
        assert gateway.results[-1][1].succeeded
        assert Executor.instances[-1].config.base_url == 'https://overseas.example.com'
