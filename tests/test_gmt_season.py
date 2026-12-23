import json
import re
from dataclasses import replace
from datetime import datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from src.config import RuntimeConfig
from src.conversation import ConversationStore
from src.gmt_season import (
    GMT_SEASON_PATH, SEASON_PAGE, GmtSeasonClient, SeasonRequest, parse_preview, start_time_seconds, verified_preview,
)
from src.gmt_server_tab import PAGE, GmtClient, GmtError, GmtResultUnknown
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor
from src.muliu_executor import MuliuExecutionError, MuliuExecutor
from src.muliu_firewall import MuliuFirewall, MuliuFirewallError
from src.muliu_plan import MuliuPlan, MuliuStep, parse_plan
from src.muliu_planner import MuliuPlanner
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuCallContractError, MuliuScriptCatalog
from src.muliu_worker import ClaimedWorkerJob, MuliuWorker
from src.operation_message import format_execution_result
from src.server_environments import ServerEnvironments
from src.utils.time_text import BEIJING
from src.worker_protocol import validate_execution_result_matches_plan
from tests.test_message_worker import FakeAIClient, FakeFeishuClient
from tests.test_muliu_worker import RecordingGatewayClient, make_config

CONFIG = Path(__file__).resolve().parents[1] / 'config'
CATALOG = MuliuScriptCatalog(CONFIG / 'muliu_script_catalog.md')
CONTRACTS = CATALOG.read_call_contracts()
ASSET_PATH = CONFIG / 'server_environments.json'
ORIGIN = 'https://overseas.gmt.example.test'
OLD = '2026-12-25-10-00-00'
NEW = '2026-12-26-10-00-01'
ZONE_LIST = '/api/season/settle/zone'
DETAIL = '/api/crossZone/list'
PROCESS = '/get_season_process'
TIME = '/api/season/time'
SCENARIO = '/api/season/scenario'
WRITE_SCENARIO = SCENARIO + '/set'
WRITE_TIME = '/set_season_settle_start'
READ_MATCH = '/gm_get_cross_zone_match_next_server_info'
WRITE_MATCH = '/gm_set_cross_zone_next_server'
WRITE_DURATIONS = TIME + '/set'
WRITES = {WRITE_SCENARIO, WRITE_TIME, WRITE_MATCH, WRITE_DURATIONS}


def multipart(request):
    assert request.method == 'POST'
    content_type = request.headers['content-type']
    assert content_type.startswith('multipart/form-data;')
    message = BytesParser(policy=policy.default).parsebytes(
        f'Content-Type: {content_type}\r\n\r\n'.encode() + request.content,
    )
    return {part.get_param('name', header='content-disposition'): part.get_content()
            for part in message.iter_parts()}


def zone_record(key):
    number = key.removesuffix('_GM')
    return {
        'key': key, 'showStr': f'{key}_Zone42_addr[192.0.2.17:9001]', 'brief': f'{number}[Zone42]',
        'region': [], 'GAME_AREA': '',
    }


class FakeSeason:
    def __init__(self):
        self.phase = 1
        self.next = start_time_seconds(OLD)
        self.scenarios = [16]
        self.durations = {1: 259200, 8: 0, 7: 30, 6: 60, 5: 65, 4: 3600, 3: 600, 2: 60}
        self.zones = {'501201_GM': ['5012', 5013], '600001_GM': [6001]}
        self.offline_zones = set()
        self.calls = []
        self.batches = []
        self.forms = []
        self.matches = {}
        self.overrides = {}

    @staticmethod
    def reply(data):
        return httpx.Response(200, text=json.dumps(data), headers={'Content-Type': 'text/html'})

    def __call__(self, request):
        path = request.url.path
        self.calls.append(path)
        assert request.url.host == 'overseas.gmt.example.test'
        if path == '/login':
            return httpx.Response(200)
        if path == '/api/login':
            assert json.loads(request.content)['username'] == 'overseas'
            return httpx.Response(200, json={'code': 0}, headers={'Set-Cookie': 'session=private-cookie; Path=/'})
        assert request.headers['cookie'] == 'session=private-cookie'
        if path in {SEASON_PAGE, PAGE}:
            if path in self.overrides:
                return self.overrides[path](request)
            return httpx.Response(200, text='<meta name="csrf-token" content="private-csrf">')
        assert request.headers['x-csrftoken'] == 'private-csrf'
        if path in self.overrides:
            return self.overrides[path](request)
        params = request.url.params
        if path == ZONE_LIST:
            return self.reply({'code': 0, 'message': '', 'data': [zone_record(key) for key in self.zones]})
        if path == DETAIL:
            batch = json.loads(request.content)['serverList']
            assert request.method == 'POST' and 1 <= len(batch) <= 20
            self.batches.append(batch)
            return self.reply({'code': 0, 'data': [
                {'server_str': key, 'hostNum': int(key.removesuffix('_GM')),
                 'sub_server_list': self.zones[key], 'data': {'season': 9}}
                for key in batch if key not in self.offline_zones
            ]})
        if path == TIME:
            assert request.method == 'GET' and dict(params) == {'select_server': '601001_GM'}
            return self.reply(self.time_body())
        if path == WRITE_DURATIONS:
            assert request.method == 'POST' and request.headers['content-type'] == 'application/json'
            payload = json.loads(request.content)
            self.forms.append(payload)
            assert payload['select_server'] == '601001_GM'
            self.durations.update({row['seasonProcessId']: row['duration'] for row in payload['list']})
            return self.reply({'result': 'SUCCESS', 'ret': {'code': 0}})
        if path in {PROCESS, SCENARIO + '/list', WRITE_TIME}:
            assert request.method == 'GET' and params['select_server'] in self.zones
        if path == PROCESS:
            return self.reply({'code': 0, 'message': '', 'ret': [{
                'hostNum': int(params['select_server'].removesuffix('_GM')),
                'nowSeasonProcessId': self.phase,
                'nowProcessTime': datetime.fromtimestamp(self.next - 3600, BEIJING).strftime('%Y-%m-%d/%H:%M:%S'),
                'nextProcessTime': datetime.fromtimestamp(self.next, BEIJING).strftime('%Y-%m-%d/%H:%M:%S'),
            }]})
        if path == SCENARIO + '/list':
            return self.reply({'code': 0, 'data': [{'scenarioId': '16'}, {'id': 17}, 18]})
        if path == SCENARIO:
            assert request.method == 'POST'
            zone, = json.loads(request.content)['serverList']
            return self.reply({'code': 0, 'data': [{'server_str': zone, 'season': 9, 'scenarioIdList': self.scenarios}]})
        if path == WRITE_SCENARIO:
            fields = multipart(request)
            self.forms.append(fields)
            self.scenarios = list(map(int, fields['nextServerScenarioIdList'].split(',')))
            return self.reply({'result': 'SUCCESS', 'ret': {'code': 0}})
        if path == WRITE_TIME:
            self.next = start_time_seconds(params['startTime'])
            return self.reply({'code': 0, 'message': '', 'ret': json.dumps({
                'result': 'SUCCESS', 'ret': {'msg': 'OK', 'code': 0},
            })})
        if path == READ_MATCH:
            assert params['server_str'] in self.zones
            return self.reply({'result': 'SUCCESS', 'ret': self.matches.get(int(params['scenarioId']))})
        assert path == WRITE_MATCH
        fields = multipart(request)
        self.forms.append(fields)
        assert fields['server_str'] in self.zones
        targets = json.loads(fields['set_next_server_info'])
        for scenario in {target['scenarioId'] for target in targets}:
            self.matches[scenario] = {'nextServerInfoList': [
                dict(row, serverName='private-name', csrf='private-hidden')
                for row in targets if row['scenarioId'] == scenario
            ]}
        return self.reply({'result': 'SUCCESS', 'ret': {'msg': 'SUCCESS'}})

    def time_body(self):
        return {'result': 'SUCCESS', 'ret': {
            'hostNum': 601001, 'nowSeasonProcessId': self.phase, 'nextProcessTime': self.next,
            'seasonProcessDuration': [{'seasonProcessId': stage, 'duration': value}
                                      for stage, value in self.durations.items()],
        }}


@pytest.fixture
def season():
    remote = FakeSeason()
    with httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(remote)) as http:
        client = GmtSeasonClient(GmtClient(http), ServerEnvironments.load(ASSET_PATH))
        client.ensure_session('overseas', 'secret')
        yield client, remote


def preview(client, *args):
    request = SeasonRequest.from_args(list(args))
    detail, resolved, changed = verified_preview(client.execute(request), request)
    assert re.fullmatch(r'[a-f0-9]{64}', resolved.signature)
    assert resolved.signature not in detail and 'private-' not in detail
    return replace(resolved, mode=args[0].replace('preview-', 'apply-')), detail, changed


@pytest.mark.parametrize(('target', 'expected', 'source'), [(600001, 600001, None), (501201, 501201, None), (5012, 501201, 5012)])
def test_resolve_zone(season, target, expected, source):
    client, remote = season
    if source:
        remote.zones.update({f'{700000 + n}_GM': [7001] for n in range(20)})
    zone = client.resolve_zone(target)
    assert (zone.zone_id, zone.source, zone.server_str) == (expected, source, f'{expected}_GM')
    assert [len(group) for group in remote.batches] == ([20, 2] if source else [])
    assert remote.calls.count(ZONE_LIST) == int(bool(source))


@pytest.mark.parametrize('field', ['server_str', 'zone_id', 'zoneId', 'hostNum', 'HostNum', 'serverId'])
def test_zone_list_accepts_legacy_fields(season, field):
    client, remote = season
    row = {field: '501201_GM' if field == 'server_str' else 501201}
    remote.overrides[ZONE_LIST] = lambda req: remote.reply({'code': 0, 'data': [row]})
    assert client.resolve_zone(5012).members == (5012, 5013)


def test_zone_list_never_infers_id_from_display_fields(season):
    client, remote = season
    row = zone_record('501201_GM')
    del row['key']
    remote.overrides[ZONE_LIST] = lambda req: remote.reply({'code': 0, 'data': [row]})
    with pytest.raises(GmtError, match='未取得有效战区列表.*已忽略 1 条'):
        client.resolve_zone(5012)
    assert not remote.batches


def test_reverse_time_only_ignores_dirty_rows_and_unknown_sibling(season):
    client, remote = season
    remote.zones['601001_GM'] = [6010, 9999]
    invalid = [None, '', {}, {'key': 'None_GM'}, {'key': '_GM'}, {'key': '601001_GM_addr[192.0.2.17]'}]
    zones = [*invalid, {'key': '601001_GM', 'hostNum': 600001}, {'key': '600001_GM'}]
    remote.overrides[ZONE_LIST] = lambda req: remote.reply({'code': 0, 'data': zones})
    rows = [None, '', {}, {'sub_server_list': [6010]}, {'hostNum': 600001},
            {'hostNum': 601001, 'sub_server_list': ['6010', 9999]}]
    rows.extend({'hostNum': 600001, 'sub_server_list': value}
                for value in (None, '', {}, 0, [6010, 'private-value'], [True]))

    def detail(req):
        assert json.loads(req.content)['serverList'] == ['601001_GM', '600001_GM']
        return remote.reply({'code': 0, 'data': rows})

    remote.overrides[DETAIL] = detail
    remote.calls.clear()
    apply, text, changed = preview(client, 'preview-prep', '6010', NEW, 'none')
    assert changed and '601001（来源服 6010）' in text and apply.target == 601001
    assert remote.calls == [ZONE_LIST, DETAIL, PROCESS]
    with pytest.raises(GmtError, match='未在海外 GMT 战区中找到目标服 5012.*已忽略 17 条.*6 位战区号') as exc:
        client.resolve_zone(5012)
    assert 'private-' not in str(exc.value)
    rows.append({'hostNum': 601001, 'sub_server_list': ['02010']})
    with pytest.raises(GmtError, match='含已登记国服'):
        client.resolve_zone(6010)


def test_zone_list_skips_placeholders_and_preserves_first_seen_order(season):
    client, remote = season
    rows = [zone_record(key) for key in ('None_GM', '600001_GM', '_GM', '501201_GM', '600001_GM')]
    remote.overrides[ZONE_LIST] = lambda req: remote.reply({'code': 0, 'data': rows})
    assert client.resolve_zone(5012).zone_id == 501201
    assert remote.batches == [['600001_GM', '501201_GM']]
    rows[:] = [zone_record('None_GM'), zone_record('_GM')]
    with pytest.raises(GmtError, match='未取得有效战区列表.*已忽略 2 条'):
        client.resolve_zone(5012)


@pytest.mark.parametrize('failure', ['zero', 'multiple', 'cn', 'empty', 'missing', 'batch'])
def test_reverse_lookup_refuses_unsafe_zone(season, failure):
    client, remote = season
    if failure == 'zero':
        remote.zones['501201_GM'] = [5011]
    elif failure == 'multiple':
        remote.zones.update({f'{700000 + n}_GM': [7001] for n in range(20)})
        remote.zones['700019_GM'].append('5012')
    elif failure == 'cn':
        remote.zones['501201_GM'].append('02010')
    elif failure == 'empty':
        remote.zones['501201_GM'] = []
    elif failure == 'missing':
        remote.overrides[DETAIL] = lambda req: remote.reply({'code': 0, 'data': [{'hostNum': 501201}]})
    elif failure == 'batch':
        remote.overrides[DETAIL] = lambda req: remote.reply({'code': -1})
    with pytest.raises(GmtError, match='多个战区.*直接指定战区号' if failure == 'multiple' else None):
        client.execute(SeasonRequest.from_args(['preview-prep', '5012', 'none', '17']))
    assert not WRITES.intersection(remote.calls)


def test_reverse_lookup_skips_offline_and_empty_zones(season):
    client, remote = season
    remote.offline_zones.add('600001_GM')
    remote.zones['700001_GM'] = []
    assert client.resolve_zone(5012).members == (5012, 5013)
    with pytest.raises(GmtError, match='未在海外 GMT 战区中找到目标服 5010'):
        client.resolve_zone(5010)


@pytest.mark.parametrize('target', ['501201', '600001'])
def test_direct_time_only_uses_process_once_then_one_write_and_readback(season, target):
    client, remote = season
    remote.calls.clear()
    apply, _, changed = preview(client, 'preview-prep', target, NEW, 'none')
    assert changed and remote.calls == [PROCESS]
    assert '回读确认' in client.execute(apply)
    assert remote.calls == [PROCESS, PROCESS, WRITE_TIME, PROCESS]


@pytest.mark.parametrize('body', [{'code': -1}, {'code': 0, 'ret': []}, {'code': 0, 'ret': None}])
def test_unknown_target_is_tried_as_zone_without_scanning(season, body):
    client, remote = season
    remote.calls.clear()
    remote.overrides[PROCESS] = lambda req: remote.reply(body)
    with pytest.raises(GmtError, match='未找到海外战区 9999 或战区未在线'):
        preview(client, 'preview-prep', '9999', NEW, 'none')
    assert remote.calls == [PROCESS]


@pytest.mark.parametrize('args', [['query-status', '2010'], ['preview-prep', '2010', NEW, 'none'],
                                  ['apply-prep', '2010', NEW, 'none', 'a' * 64]])
def test_cn_target_rejected_before_reads(season, args):
    client, remote = season
    remote.calls.clear()
    with pytest.raises(GmtError, match='登记为国服'):
        client.execute(SeasonRequest.from_args(args))
    assert not remote.calls


def test_zone_batch_rejects_conflicting_merged_identifiers(season):
    client, remote = season
    remote.overrides[DETAIL] = lambda req: remote.reply({'code': 0, 'data': [
        {'server_str': '501201_GM', 'hostNum': 600001, 'sub_server_list': [5012]},
    ]})
    with pytest.raises(GmtError, match='已忽略 1 条'):
        client.resolve_zone(5012)


def test_zone_lookup_accepts_member_list_in_legacy_nested_data(season):
    client, remote = season
    remote.overrides[DETAIL] = lambda req: remote.reply({'code': 0, 'data': [
        {'hostNum': 600001, 'data': {'sub_server_list': ['6001']}},
    ]})
    assert client.resolve_zone(6001).members == (6001,)


@pytest.mark.parametrize('value', ['2027-12-17/16:36:12', '2027-12-17 16:36:12', '2027-12-17-16-36-12',
                                  1829032572, '1829032572', '', 0, '0'])
@pytest.mark.parametrize('as_list', [False, True])
def test_read_process_accepts_beijing_and_epoch_times(season, value, as_list):
    client, remote = season
    zone = client.resolve_zone(600001)
    row = {'nowSeasonProcessId': 1, 'nowProcessTime': value, 'nextProcessTime': value}
    if as_list:
        row['hostNum'] = '600001'
    remote.overrides[PROCESS] = lambda req: remote.reply({'code': 0, 'ret': [row] if as_list else row})
    expected = 0 if value in ('', 0, '0') else 1829032572  # 2027-12-17 08:36:12 UTC
    process = client.read_process(zone)
    assert process.current == process.next == expected


@pytest.mark.parametrize(('rows', 'reason'), [(0, '唯一战区'), (2, '唯一战区'), (1, '战区与请求不一致')])
def test_read_process_rejects_nonunique_or_wrong_zone(season, rows, reason):
    client, remote = season
    zone = client.resolve_zone(600001)
    row = {'hostNum': 501201, 'nowSeasonProcessId': 1, 'nowProcessTime': 0, 'nextProcessTime': 0}
    remote.overrides[PROCESS] = lambda req: remote.reply({'code': 0, 'ret': [row] * rows})
    with pytest.raises(GmtError, match=reason):
        client.read_process(zone)


def test_direct_zone_rejects_different_server_str(season):
    client, remote = season
    row = {'server_str': '600001_GM', 'nowSeasonProcessId': 1, 'nowProcessTime': 0, 'nextProcessTime': 0}
    remote.overrides[PROCESS] = lambda req: remote.reply({'code': 0, 'ret': row})
    with pytest.raises(GmtError, match='战区与请求不一致'):
        preview(client, 'preview-prep', '501201', NEW, 'none')


@pytest.mark.parametrize(('row', 'reason'), [
    ({'result': 'FAIL'}, '游戏服未返回赛季查询成功'),
    ({'code': -2}, 'GMT 拒绝了赛季查询'),
    ({'result': 'SUCCESS', 'ret': {'code': -1}}, 'GMT 拒绝了赛季查询'),
    ({'ret': '{broken'}, '内层响应无法解析'),
    ({'result': 'SUCCESS', 'ret': {'scenarioIdList': []}}, '缺少正确战区号'),
])
def test_scenario_checks_gm_response_before_zone(season, row, reason):
    client, remote = season
    remote.overrides[SCENARIO] = lambda req: remote.reply({'code': 0, 'data': [row]})
    with pytest.raises(GmtError, match=reason):
        client.read_scenarios(client.resolve_zone(501201))


@pytest.mark.parametrize('wrapped', [True, False])
def test_preview_accepts_scenario_list_envelopes_and_merged_zone_rows(season, wrapped):
    client, remote = season
    gm = {'result': 'SUCCESS', 'ret': {
        'code': 0, 'message': 'success', 'scenarioList': [{'id': 1003, 'name': 'Example'}],
    }}
    remote.overrides[SCENARIO + '/list'] = lambda req: remote.reply({'code': 0, 'data': gm} if wrapped else gm)
    _, detail, changed = preview(client, 'preview-prep', '5012', 'none', '1003')
    assert changed and '501201（来源服 5012）' in detail and '1003' in detail
    assert remote.batches == [['501201_GM', '600001_GM']]
    assert not WRITES.intersection(remote.calls)


@pytest.mark.parametrize('ids', [[], None])
def test_read_scenarios_accepts_unconfigured_list(season, ids):
    client, remote = season
    row = {'server_str': '600001_GM', 'season': 0, 'result': 'SUCCESS', 'ret': {'code': 0, 'scenarioIdList': ids}}
    remote.overrides[SCENARIO] = lambda req: remote.reply({'code': 0, 'data': [row]})
    assert client.read_scenarios(client.resolve_zone(600001)) == (0, ())


@pytest.mark.parametrize('payload', [{}, {'scenarioIdList': ''}, {'scenarioIdList': False}])
def test_read_scenarios_rejects_missing_or_malformed_list(season, payload):
    client, remote = season
    row = {'server_str': '600001_GM', 'season': 0, **payload}
    remote.overrides[SCENARIO] = lambda req: remote.reply({'code': 0, 'data': [row]})
    with pytest.raises(GmtError, match='缺少') as exc:
        client.read_scenarios(client.resolve_zone(600001))
    if 'scenarioIdList' in payload:
        actual = type(payload['scenarioIdList']).__name__
        assert f'POST {SCENARIO} 战区 600001 字段 scenarioIdList，实际类型：{actual}' in str(exc.value)


@pytest.mark.parametrize(('path', 'body', 'context'), [
    (ZONE_LIST, None, f'GET {ZONE_LIST} 字段 data'),
    (DETAIL, None, f'POST {DETAIL} 战区 501201 字段 data'),
    (PROCESS, [None], f'GET {PROCESS} 战区 501201 字段 ret[]'),
    (SCENARIO, None, f'POST {SCENARIO} 战区 501201 字段 data'),
    (SCENARIO + '/list', {'scenarioList': None}, f'GET {SCENARIO}/list 战区 501201 字段 scenarioList'),
])
def test_preview_reports_invalid_response_context(season, path, body, context):
    client, remote = season
    remote.zones.pop('600001_GM')
    field = 'ret' if path == PROCESS else 'data'
    remote.overrides[path] = lambda req: remote.reply({'code': 0, field: body, 'extra': 'private-value'})
    with pytest.raises(GmtError, match='GMT 赛季接口(缺少有效列表|返回结构无效)') as exc:
        client.execute(SeasonRequest.from_args(['preview-prep', '5012', 'none', '17']))
    assert f'{context}，实际类型：NoneType' in str(exc.value)
    assert 'private-' not in str(exc.value)


@pytest.mark.parametrize('field', ['nowSeasonProcessId', 'nowProcessTime', 'nextProcessTime', 'hostNum'])
def test_process_field_errors_are_sanitized(season, field):
    client, remote = season
    row = {'nowSeasonProcessId': 1, 'nowProcessTime': 0, 'nextProcessTime': 0, field: 'private-value'}
    remote.overrides[PROCESS] = lambda req: remote.reply({'code': 0, 'ret': [row]})
    with pytest.raises(GmtError) as exc:
        preview(client, 'preview-prep', '501201', NEW, 'none')
    assert f'GET {PROCESS} 战区 501201 字段 {field}，实际类型：str' in str(exc.value)
    assert 'private-' not in str(exc.value)


@pytest.mark.parametrize('kind', ['scenario', 'time', 'match'])
def test_readback_exception_is_unknown_without_retry(season, kind):
    client, remote = season
    if kind == 'match':
        remote.phase = 6
        apply, _, _ = preview(client, 'preview-match', '501201', '5013', '16')
        write, read = WRITE_MATCH, READ_MATCH
    elif kind == 'time':
        apply, _, _ = preview(client, 'preview-prep', '501201', NEW, 'none')
        write, read = WRITE_TIME, PROCESS
    else:
        apply, _, _ = preview(client, 'preview-prep', '501201', NEW, '17')
        write, read = WRITE_SCENARIO, SCENARIO
    remote.calls.clear()

    def fail_readback(req):
        if write in remote.calls:
            return timeout(req)
        return remote.reply({'nowSeasonProcessId': 1, 'nowProcessTime': 0, 'nextProcessTime': remote.next})

    remote.overrides[read] = fail_readback
    with pytest.raises(GmtResultUnknown, match='回读失败.*勿重试'):
        client.execute(apply)
    assert remote.calls == [PROCESS, write, read]


@pytest.mark.parametrize(('when', 'ids', 'paths'), [
    (NEW, 'none', [WRITE_TIME]), ('none', '17,16', [WRITE_SCENARIO]),
    (NEW, '17,16', [WRITE_SCENARIO, WRITE_TIME]), (OLD, '16', []),
])
def test_prep_single_combined_and_noop(season, when, ids, paths):
    client, remote = season
    apply, detail, changed = preview(client, 'preview-prep', '5012', when, ids)
    assert changed == bool(paths) and '战区：501201（来源服 5012）' in detail
    assert not WRITES.intersection(remote.calls)
    if not changed:
        return  # Gateway does not create an apply plan for a no-op.
    remote.calls.clear()
    result = client.execute(apply)
    reads = {WRITE_TIME: PROCESS, WRITE_SCENARIO: SCENARIO}
    assert remote.calls == [PROCESS, *(call for path in paths for call in (path, reads[path]))]
    if WRITE_SCENARIO in paths:
        assert remote.forms[0] == {'select_server': '501201_GM', 'nextServerScenarioIdList': '17,16'}
        assert '开放剧本已生效（回读确认）：17、16' in result
    if WRITE_TIME in paths:
        assert remote.next == start_time_seconds(NEW)
        assert '2026-12-26 10:00:01 北京时间' in result


def timeout(request):
    raise httpx.ReadTimeout('private-timeout', request=request)


@pytest.mark.parametrize(('outcome', 'error', 'message'), [
    ('inner-failure', GmtError, '失败'), ('timeout', GmtResultUnknown, '结果未知'),
    ('readback', GmtResultUnknown, '回读与目标不一致'),
])
def test_prep_partial_success_reports_second_write_outcome(season, outcome, error, message):
    client, remote = season
    apply, _, _ = preview(client, 'preview-prep', '5012', NEW, '17')
    if outcome == 'inner-failure':
        remote.overrides[WRITE_TIME] = lambda req: remote.reply({'code': 0, 'ret': json.dumps({
            'result': 'SUCCESS', 'ret': {'msg': 'OK', 'code': -1},
        })})
    elif outcome == 'timeout':
        remote.overrides[WRITE_TIME] = timeout
    else:
        remote.overrides[WRITE_TIME] = lambda req: remote.reply({'code': 0, 'ret': '{"result":"SUCCESS","code":0}'})
    with pytest.raises(error, match=f'开放剧本已生效（回读确认）：17。.*锁名额预告时间.*{message}'):
        client.execute(apply)
    assert remote.scenarios == [17] and remote.next == start_time_seconds(OLD)
    assert remote.calls.count(WRITE_SCENARIO) == remote.calls.count(WRITE_TIME) == 1


@pytest.mark.parametrize(('path', 'inner', 'error'), [
    (WRITE_TIME, {'result': 'SUCCESS', 'ret': {'msg': 'OK'}}, GmtResultUnknown),
    (WRITE_TIME, {'result': 'SUCCESS'}, GmtResultUnknown),
    (WRITE_TIME, {'result': 'FAIL', 'code': -1}, GmtError),
    (WRITE_SCENARIO, {'code': -1}, GmtError),
    (WRITE_SCENARIO, {'code': 0, 'result': 'FAIL'}, GmtError),
    (WRITE_SCENARIO, {'code': '0'}, GmtResultUnknown),
    (WRITE_SCENARIO, None, GmtResultUnknown), (WRITE_SCENARIO, {}, GmtResultUnknown),
])
def test_prep_inner_receipt_failure_does_not_read_back_or_retry(season, path, inner, error):
    client, remote = season
    args = [NEW, 'none'] if path == WRITE_TIME else ['none', '17']
    apply, _, _ = preview(client, 'preview-prep', '5012', *args)
    body = ({'code': 0, 'ret': json.dumps(inner)} if path == WRITE_TIME else {'result': 'SUCCESS', 'ret': inner})
    remote.overrides[path] = lambda req: remote.reply(body)
    with pytest.raises(error) as caught:
        client.execute(apply)
    assert type(caught.value) is error
    assert remote.calls.count(path) == 1 and remote.calls[-1] == path


def test_scenario_readback_must_match_order_before_second_write(season):
    client, remote = season
    apply, _, _ = preview(client, 'preview-prep', '501201', NEW, '17,16')
    remote.calls.clear()
    remote.overrides[SCENARIO] = lambda req: remote.reply({'code': 0, 'data': [
        {'server_str': '501201_GM', 'season': 9, 'scenarioIdList': [16, 17]},
    ]})
    with pytest.raises(GmtResultUnknown, match='回读与目标不一致.*勿重试'):
        client.execute(apply)
    assert remote.calls == [PROCESS, WRITE_SCENARIO, SCENARIO]


def test_prep_time_accepts_legacy_inner_top_level_code(season):
    client, remote = season
    apply, _, _ = preview(client, 'preview-prep', '5012', NEW, 'none')

    def set_time(request):
        remote.next = start_time_seconds(request.url.params['startTime'])
        return remote.reply({'code': 0, 'ret': json.dumps({'result': 'SUCCESS', 'code': 0})})

    remote.overrides[WRITE_TIME] = set_time
    assert '回读确认' in client.execute(apply)


def test_prep_guardrails(season):
    client, remote = season
    with pytest.raises(GmtError, match='白名单'):
        preview(client, 'preview-prep', '5012', 'none', '99')
    apply, _, _ = preview(client, 'preview-prep', '5012', NEW, '17')
    for modified in (replace(apply, target=600001), replace(apply, scenarios=(18,)), replace(apply, start_time=OLD)):
        with pytest.raises(GmtError, match='签名不一致'):
            client.execute(modified)
    remote.phase = 2
    with pytest.raises(GmtError, match='仅允许在赛季进行期'):
        preview(client, 'preview-prep', '501201', NEW, 'none')
    with pytest.raises(GmtError, match='仅允许在赛季进行期'):
        client.execute(apply)
    assert not WRITES.intersection(remote.calls)


def test_apply_never_reverse_resolves_a_substituted_ordinary_server(season):
    client, remote = season
    remote.zones['601001_GM'] = [6010]
    apply, _, _ = preview(client, 'preview-prep', '6010', NEW, 'none')
    remote.zones['6010_GM'] = []
    remote.calls.clear()
    with pytest.raises(GmtError, match='签名不一致'):
        client.execute(replace(apply, target=6010))
    assert remote.calls == [PROCESS]


def test_preview_signature_binds_zone_phase_and_arguments_not_display_state(season):
    client, remote = season
    request = SeasonRequest.from_args(['preview-prep', '5012', NEW, '17'])
    receipt = json.loads(client.execute(request))
    for change in ({'zone_id': 600001}, {'source': 5013}, {'phase': 6}, {'signature': 'a' * 64}):
        with pytest.raises(GmtError, match='不一致'):
            verified_preview(json.dumps(receipt | change), request)
    remote.scenarios = [18]
    remote.next += 10
    remote.zones['501201_GM'].append(9999)
    other = json.loads(client.execute(request))
    assert other['signature'] == receipt['signature']
    assert 'snapshot' not in receipt and 'members' not in receipt
    _, resolved, _ = verified_preview(json.dumps(receipt), request)
    assert resolved.target == 501201
    assert '回读确认' in client.execute(replace(resolved, mode='apply-prep'))


@pytest.mark.parametrize('hosts', [['5013'], ['5013', '5012']])
def test_auto_preview_signs_the_concrete_match_and_rechecks_before_write(season, hosts):
    client, remote = season
    remote.phase, remote.scenarios = 6, [17]
    step = CONTRACTS.compile_step('preview-overseas-season-match', dict(target_id=501201, next_server_id=hosts), '预检')
    request = SeasonRequest.from_args(step['args'])
    receipt = client.execute(request)
    detail, signature, changed = parse_preview(receipt, request)
    assert changed and '自动沿用战区已配置的开放剧本：17' in detail
    assert re.fullmatch('[a-f0-9]{64}', signature) and signature not in detail
    assert remote.calls.count(SCENARIO) == 1 and not WRITES.intersection(remote.calls)
    concrete = [value for host in hosts for value in (host, '17')]
    explicit, _, _ = preview(client, 'preview-match', '501201', *concrete)
    assert signature == explicit.signature
    with pytest.raises(GmtError, match='不一致'):
        parse_preview(json.dumps(dict(json.loads(receipt), auto_scenario=16)), request)
    with pytest.raises(GmtError, match='签名不一致'):
        client.execute(SeasonRequest.from_args(['apply-match', '501201', *concrete[:-1], '16', signature]))
    remote.phase = 7
    with pytest.raises(GmtError, match='仅允许在匹配期'):
        client.execute(explicit)
    assert not WRITES.intersection(remote.calls)
    remote.phase = 6
    assert '回读确认' in client.execute(explicit)
    assert remote.calls.count(SCENARIO) == 1 and remote.calls.count(WRITE_MATCH) == 1
    rows = json.loads(remote.forms[0]['set_next_server_info'])
    assert [(row['hostNum'], row['scenarioId']) for row in rows] == [(int(host), 17) for host in hosts]


@pytest.mark.parametrize('opened, error', [
    ([], '尚未配置开放剧本.*请先配置开放剧本或明确指定剧本号'), (None, '无法自动推导剧本号'),
    ([17, 16, 18], '多个开放剧本.*17、16、18.*明确指定每个目标服对应的剧本号'), ([99], '白名单'),
])
def test_auto_match_requires_one_allowed_open_scenario(season, opened, error):
    client, remote = season
    remote.phase, remote.scenarios = 6, opened
    with pytest.raises(GmtError, match=error):
        client.execute(SeasonRequest.from_args(['preview-match', '501201', '5013', 'auto']))
    assert READ_MATCH not in remote.calls and not WRITES.intersection(remote.calls)


@pytest.mark.parametrize('scenarios, expected', [([16, 17], [16, 17]), ([17], [17, 17]), ([16, 17, 18], None)])
def test_explicit_match_pairs_or_broadcast_without_auto_lookup(season, scenarios, expected):
    client, remote = season
    remote.phase, remote.scenarios = 6, []
    params = dict(target_id=501201, next_server_id=[5013, 5012], scenario_id=scenarios)
    if expected is None:
        with pytest.raises(MuliuCallContractError, match='等长'):
            CONTRACTS.compile_step('preview-overseas-season-match', params, '预检')
        return
    step = CONTRACTS.compile_step('preview-overseas-season-match', params, '预检')
    apply, detail, _ = preview(client, *step['args'])
    assert SCENARIO not in remote.calls
    remote.calls.clear()
    assert '自动沿用' not in detail and '回读确认' in client.execute(apply)
    assert remote.calls == [PROCESS, WRITE_MATCH] + [READ_MATCH] * len(set(expected))
    rows = json.loads(remote.forms[0]['set_next_server_info'])
    assert [row['scenarioId'] for row in rows] == expected


@pytest.mark.parametrize('host', ['2010', '9999'])
def test_worker_rejects_non_overseas_target_before_any_match_lookup(season, host):
    client, remote = season
    remote.phase = 6
    for args in (['preview-match', '501201', '5013', 'auto', host, 'auto'],
                 ['apply-match', '501201', '5013', '16', host, '16', 'a' * 64]):
        with pytest.raises(GmtError, match='登记为海外'):
            client.execute(SeasonRequest.from_args(args))
    assert ZONE_LIST not in remote.calls and not WRITES.intersection(remote.calls)


def test_apply_never_accepts_auto_even_with_signature():
    args = ['apply-match', '501201', '5013', 'auto', 'a' * 64]
    with pytest.raises(GmtError, match='仅匹配预检'):
        SeasonRequest.from_args(args)
    with pytest.raises(MuliuFirewallError):
        MuliuFirewall(make_config().muliu, CONTRACTS).validate(plan(*args))


@pytest.mark.parametrize('scenario', ['16', 'auto'])
@pytest.mark.parametrize('phase', [1, 5, 7])
def test_match_outside_phase_six(season, phase, scenario):
    client, remote = season
    remote.phase = phase
    with pytest.raises(GmtError, match='仅允许在匹配期'):
        preview(client, 'preview-match', '600001', '6001', scenario)
    assert SCENARIO not in remote.calls and READ_MATCH not in remote.calls and WRITE_MATCH not in remote.calls


@pytest.mark.parametrize(('target', 'error'), [('9999', '登记为海外'), ('2010', '登记为海外'), ('6001', '白名单')])
def test_match_target_server_and_scenario_validation(season, target, error):
    client, remote = season
    remote.phase = 6
    with pytest.raises(GmtError, match=error):
        preview(client, 'preview-match', '600001', target, '99')
    assert WRITE_MATCH not in remote.calls


@pytest.mark.parametrize('initial', [None, [], {}, {'msg': 'SUCCESS'}, {'hostNum': '5011'},
                                     {'5011': {'scenarioId': '16'}}, [{'hostNum': '5011', 'scenarioId': 16}]])
def test_match_single_target_readback_shapes(season, initial):
    client, remote = season
    remote.phase = 6
    remote.matches[16] = initial
    apply, _, _ = preview(client, 'preview-match', '600001', '6001', '16')
    remote.matches[16] = [{'hostNum': '5012', 'playerNumLimit': 200}]
    remote.calls.clear()
    assert '6001 服 / 剧本 16' in client.execute(apply)
    assert remote.calls == [PROCESS, WRITE_MATCH, READ_MATCH]
    assert json.loads(remote.forms[0]['set_next_server_info']) == [{'hostNum': 6001, 'scenarioId': 16, 'serverName': '6001'}]
    assert remote.calls.count(WRITE_MATCH) == 1


@pytest.mark.parametrize('mode', ['timeout', 'bad-receipt', 'readback', 'lease'])
def test_match_fails_closed_without_retry(season, mode):
    client, remote = season
    remote.phase = 6
    remote.matches[16] = [{'hostNum': '5011', 'playerNumLimit': 100}]
    apply, _, _ = preview(client, 'preview-match', '600001', '6001', '16')
    error = GmtResultUnknown
    if mode == 'timeout':
        remote.overrides[WRITE_MATCH] = timeout
    elif mode == 'bad-receipt':
        remote.overrides[WRITE_MATCH] = lambda req: remote.reply({'result': 'SUCCESS', 'ret': {'msg': 'unexpected'}})
    elif mode == 'readback':
        remote.overrides[WRITE_MATCH] = lambda req: remote.reply({'result': 'SUCCESS', 'ret': {'msg': 'SUCCESS'}})
    else:
        client.can_write = lambda: False
        error = GmtError
    with pytest.raises(error) as caught:
        client.execute(apply)
    assert (isinstance(caught.value, GmtResultUnknown)) == (error is GmtResultUnknown)
    assert remote.calls.count(WRITE_MATCH) == int(error is GmtResultUnknown)
    assert 'private-' not in str(caught.value)


@pytest.mark.parametrize('response', [
    httpx.Response(302, headers={'Location': 'https://outside.example.test/login'}), httpx.Response(403),
    httpx.Response(200, text='该账号没有权限访问页面'),
    FakeSeason.reply({'code': -1, 'message': '权限不足 private-secret'}),
])
def test_season_permission_messages_and_redirects(season, response):
    client, remote = season
    remote.overrides[ZONE_LIST] = lambda req: response
    with pytest.raises(GmtError, match='GMT 账号缺少 season 权限') as caught:
        client.resolve_zone(5012)
    assert 'private-' not in str(caught.value) and remote.calls[-1] == ZONE_LIST


def test_session_refresh_falls_back_to_tab_page_on_same_session():
    remote = FakeSeason()
    remote.overrides[SEASON_PAGE] = lambda req: httpx.Response(200, text='<html>战区</html>')
    with httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(remote)) as http:
        client = GmtSeasonClient(GmtClient(http), ServerEnvironments.load(ASSET_PATH))
        client.ensure_session('overseas', 'secret')
        client.ensure_session('overseas', 'secret')
        assert client.resolve_zone(6001).members == (6001,)
    assert remote.calls == ['/login', '/api/login', SEASON_PAGE, PAGE, SEASON_PAGE, PAGE, ZONE_LIST, DETAIL]


@pytest.mark.parametrize('text', ['没有权限', '登录失败', '<form action="/login">'])
def test_session_does_not_fall_back_on_login_or_permission_page(text):
    remote = FakeSeason()
    remote.overrides[SEASON_PAGE] = lambda req: httpx.Response(200, text=text)
    with httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(remote)) as http:
        client = GmtSeasonClient(GmtClient(http), ServerEnvironments.load(ASSET_PATH))
        with pytest.raises(GmtError, match='GMT 账号缺少 season 权限'):
            client.ensure_session('overseas', 'secret')
    assert remote.calls == ['/login', '/api/login', SEASON_PAGE]


def test_direct_zone_scenario_preview_skips_member_lookup(season):
    client, remote = season
    remote.overrides[SCENARIO + '/list'] = lambda request: remote.reply({'code': 0, 'data': [1003]})
    request = SeasonRequest.from_args(['preview-prep', '501201', '2026-12-26-10-00-00', '1003'])
    detail, _, changed = parse_preview(client.execute(request), request)
    assert changed and '战区：501201' in detail and '1003' in detail
    assert not {ZONE_LIST, DETAIL, TIME}.intersection(remote.calls)
    assert remote.calls[-3:] == [PROCESS, SCENARIO, SCENARIO + '/list']
    assert not WRITES.intersection(remote.calls)


def test_query_reports_normalized_status_only(season):
    client, remote = season
    remote.phase = 7
    status = client.execute(SeasonRequest.from_args(['query-status', '5012']))
    for value in ('501201（来源服 5012）', '5012、5013', '7 · 公示期', '阶段开始', '下阶段切换', '开放剧本：16'):
        assert value in status
    assert remote.calls[-4:] == [ZONE_LIST, DETAIL, PROCESS, SCENARIO]
    assert not WRITES.intersection(remote.calls)


@pytest.mark.parametrize('target, reads', [('601001', [TIME]), ('6010', [ZONE_LIST, DETAIL, TIME])])
def test_duration_preview_resolves_zone_and_apply_merges_latest(season, target, reads):
    client, remote = season
    remote.zones['601001_GM'] = [6010]
    remote.calls.clear()
    request = SeasonRequest.from_args(['preview-durations', target, '7', '0', '6', '122705'])
    log = client.execute(request)
    receipt = json.loads(log)
    assert remote.calls == reads
    assert receipt['zone_id'] == 601001 and receipt['phase'] == 1 and receipt['next_time'] == remote.next
    assert receipt['source'] == (6010 if target == '6010' else None)
    assert receipt['current_durations']['1'] == 259200
    assert receipt['target_durations'] == {'2': 60, '3': 600, '4': 3600, '5': 65, '6': 122705, '7': 0, '8': 0}
    detail, resolved, changed = verified_preview(log, request)
    assert changed and resolved.target == 601001
    assert '公示期：30秒 → 0秒' in detail and '匹配期：1分 → 1天10小时5分5秒' in detail
    assert 'UTC+8' in detail and '锁名额预告期：2026-12-25 10:01:00' in detail
    assert '关服期：2026-12-26 21:17:10' in detail
    receipt['target_durations']['6'] = 1
    with pytest.raises(GmtError):
        verified_preview(json.dumps(receipt), request)
    remote.durations[2] = 3661
    remote.next += 123
    remote.calls.clear()
    assert '回读确认' in client.execute(replace(resolved, mode='apply-durations'))
    assert remote.calls == [TIME, WRITE_DURATIONS, TIME]
    labels = ['锁名额预告期时长', '结算预告期时长', '本服组队期时长', '跨服组队期时长', '匹配期时长', '公示期时长', '关服时长']
    rows = []
    end = remote.next
    for stage, (label, seconds) in enumerate(zip(labels, [3661, 600, 3600, 65, 122705, 0, 0]), 2):
        end += seconds
        rows.append(dict(seasonProcessId=stage, label=label, duration=seconds, time=end,
                         day=seconds // 86400, hour=seconds // 3600 % 24, minute=seconds // 60 % 60, second=seconds % 60))
    assert remote.forms == [{'select_server': '601001_GM', 'list': rows}]


@pytest.mark.parametrize('pairs', [[], ['1', '0'], ['9', '0'], ['02', '1'], ['2'], ['6', '1', '6', '0'],
                                   ['6', '0'] * 8, ['6', '-1'], ['6', '10分'], ['6', '100000000']])
def test_duration_request_rejects_bad_pairs(pairs):
    with pytest.raises(GmtError):
        SeasonRequest.from_args(['preview-durations', '601001', *pairs])


def test_duration_noop_and_optional_stage_one(season):
    client, remote = season
    del remote.durations[1]
    write, _, changed = preview(client, 'preview-durations', '601001', '6', '60', '8', '0')
    assert not changed and '无需修改' in client.execute(write)
    assert not remote.forms
    write, _, changed = preview(client, 'preview-durations', '601001', '3', '172800')
    assert changed and '回读确认' in client.execute(write)
    assert remote.durations[3] == 172800


@pytest.mark.parametrize('phase, seconds, error', [(6, '1', '当前阶段 6'), (1, '259201', '超过阶段 1')])
def test_duration_preview_guardrails(season, phase, seconds, error):
    client, remote = season
    remote.phase = phase
    with pytest.raises(GmtError, match=error):
        preview(client, 'preview-durations', '601001', '6', seconds)
    assert remote.calls.count(TIME) == 1 and not remote.forms


@pytest.mark.parametrize('failure', ['phase', 'limit', 'signature', 'stage', 'duration'])
def test_duration_apply_rechecks_before_submit(season, failure):
    client, remote = season
    write, _, _ = preview(client, 'preview-durations', '601001', '6', '600')
    if failure == 'phase':
        remote.phase = 2
    elif failure == 'limit':
        remote.durations[1] = 599
    elif failure == 'signature':
        write = replace(write, signature='0' * 64)
    else:
        write = replace(write, durations=((7, 600),) if failure == 'stage' else ((6, 601),))
    remote.calls.clear()
    with pytest.raises(GmtError, match='当前阶段|超过阶段 1|签名'):
        client.execute(write)
    assert remote.calls == [TIME]


@pytest.mark.parametrize('field, value', [
    ('hostNum', 601002), ('nextProcessTime', 'tomorrow'), ('nowSeasonProcessId', True),
    ('seasonProcessDuration', []), ('seasonProcessDuration', [{'seasonProcessId': 6, 'duration': -1}]),
    ('seasonProcessDuration', [{'seasonProcessId': 6, 'duration': 0}] * 2), ('ret', []), ('result', None),
])
def test_duration_bad_time_response_fails_closed(season, field, value):
    client, remote = season
    body = remote.time_body()
    (body if field in body else body['ret'])[field] = value
    remote.overrides[TIME] = lambda _: remote.reply(body)
    with pytest.raises(GmtError):
        preview(client, 'preview-durations', '601001', '6', '600')
    assert not remote.forms


@pytest.mark.parametrize('failure', ['timeout', 'missing-code', 'readback', 'mismatch', 'rejected'])
def test_duration_write_never_retries(season, failure):
    client, remote = season
    write, _, _ = preview(client, 'preview-durations', '601001', '6', '600', '7', '300')

    def submit(request):
        if failure == 'timeout':
            return timeout(request)
        if failure == 'readback':
            remote.overrides[TIME] = timeout
        remote.durations[6] = 600  # Only one of two requested stages took effect.
        ret = {} if failure == 'missing-code' else {'code': -1 if failure == 'rejected' else 0}
        return remote.reply({'result': 'SUCCESS', 'ret': ret})

    remote.overrides[WRITE_DURATIONS] = submit
    remote.calls.clear()
    if failure == 'rejected':
        with pytest.raises(GmtError, match='明确拒绝'):
            client.execute(write)
    else:
        with pytest.raises(GmtResultUnknown, match='勿重试'):
            client.execute(write)
    assert remote.calls == [TIME, WRITE_DURATIONS] + ([TIME] if failure in {'readback', 'mismatch'} else [])


def plan(*args, scope='overseas'):
    return MuliuPlan('测试海外战区赛季', [MuliuStep(GMT_SEASON_PATH, list(args), '操作战区赛季')], route_scope=scope)


@pytest.mark.parametrize('args', [
    ['preview-prep', '5012', 'none', 'none'], ['preview-prep', '5012', 'none', '16,16'],
    ['preview-prep', '5012', '2026-02-30-10-00-00', 'none'],
    ['preview-match', '5012', '6001', '16', '6001', '16'],
])
def test_contract_rejects_invalid_targets(args):
    with pytest.raises(MuliuCallContractError):
        CONTRACTS.validate(plan(*args))


def test_season_contract_firewall_and_routing_are_independently_closed():
    config = make_config().muliu
    routes = MuliuPlanRouteResolver(str(ASSET_PATH), CONTRACTS)
    query = plan('query-status', '501201')
    with pytest.raises(MuliuFirewallError, match='缺少受控调用合同'):
        MuliuFirewall(config).validate(query)
    for scope in (None, 'cn'):
        with pytest.raises(MuliuFirewallError):
            MuliuFirewall(config, CONTRACTS).validate(replace(query, route_scope=scope))
    with pytest.raises(MuliuFirewallError, match='单步'):
        MuliuFirewall(config, CONTRACTS).validate(replace(query, steps=query.steps * 2))
    with pytest.raises(MuliuRoutingError, match='登记为国服'):
        routes.resolve(plan('query-status', '2010'))
    for host in ('2010', '9999'):
        with pytest.raises(MuliuRoutingError, match='登记为海外'):
            routes.resolve(plan('preview-match', '501201', host, '16'))
    assert routes.resolve(query).region == 'overseas'
    assert not any(c.path == GMT_SEASON_PATH for c in CONTRACTS.runner_manifest().contracts)
    assert not any(c.allows_scoped_write() for c in CONTRACTS.contracts if c.path == GMT_SEASON_PATH)


@pytest.mark.parametrize(('name', 'params'), [
    ('apply-overseas-season-prep', {'season_start_time': 'none', 'scenario_ids': '17'}),
    ('apply-overseas-season-durations', {'stage_id': [6], 'duration': [600]}),
    ('apply-overseas-season-match', {'next_server_id': ['6001'], 'scenario_id': ['17']}),
])
def test_planner_cannot_emit_named_apply(name, params):
    payload = dict(kind='operation', summary='测试', route_scope='overseas', steps=[dict(
        contract=name, params=dict(params, target_id='501201', signature='a' * 64), description='测试',
    )])
    with pytest.raises(MuliuCallContractError, match='仅系统确认'):
        MuliuPlanner(None, CATALOG, 10)._parse_and_validate_contract(json.dumps(payload), CONTRACTS)


@pytest.mark.parametrize(('value', 'expected'), [('2026-12-26 10:00', '2026-12-26-10-00-00'),
                                                  ('明天10点', '2027-01-01-10-00-00')])
def test_named_planner_time_conversion(monkeypatch, value, expected):
    from src.utils.time_text import parse_time_text

    monkeypatch.setattr('src.muliu_planner.parse_time_text',
                        lambda text: parse_time_text(text, now=datetime(2026, 12, 31, 23, 59, tzinfo=BEIJING)))
    payload = dict(kind='operation', summary='测试', route_scope='overseas', steps=[dict(
        contract='preview-overseas-season-prep', params={'target_id': '5012', 'season_start_time': value, 'scenario_ids': 'none'},
        description='测试',
    )])
    result, _ = MuliuPlanner(None, CATALOG, 10)._parse_and_validate_contract(json.dumps(payload), CONTRACTS)
    assert result.steps[0].args == ['preview-prep', '5012', expected, 'none']


class SeasonFeishu(FakeFeishuClient):
    async def reply_card(self, message_id, card):
        self.replies.append((message_id, card))
        return 'om_card'


def pipeline(tmp_path, requested, remote, role='gateway'):
    config = replace(make_config(), gmt_origins={'overseas': ORIGIN})
    firewall = MuliuFirewall(config.muliu, CONTRACTS)
    routes = MuliuPlanRouteResolver(str(ASSET_PATH), CONTRACTS)
    store = MessageJobStore(tmp_path / 'jobs.sqlite3')
    store.initialize()
    store.create_if_new('om_req', 'event', 'oc_group', 'ou_requester', '操作海外战区赛季', chat_type='group')
    feishu = SeasonFeishu()

    class Planner:
        async def create_plan(self, text):
            return requested

    processor = MessageJobProcessor(
        replace(config, runtime=RuntimeConfig(role=role)), store, ConversationStore(4), FakeAIClient(), feishu,
        operation_planner=Planner(), muliu_firewall=firewall, route_resolver=routes, script_catalog=CATALOG,
    )
    worker = MuliuWorker(config, firewall, RecordingGatewayClient(), routes, CONTRACTS, gmt_transport=httpx.MockTransport(remote))
    return processor, worker, store, feishu


async def claim_execute(store, worker):
    job = store.claim_next_worker_job('test-worker')
    assert job.route_region == 'overseas'
    await worker._execute_claimed_job(ClaimedWorkerJob(job.message_id, job.plan_json, job.route_region))
    result = worker._gateway_client.results[-1][1]
    validate_execution_result_matches_plan(result, parse_plan(job.plan_json))
    return job, result


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['single-match', 'multi-match', 'auto-match', 'timeout-match', 'partial-prep',
                                       'noop-prep', 'query', 'durations', 'noop-durations'])
async def test_gateway_worker_requester_confirmation_and_http_round_trip(tmp_path, monkeypatch, operation):
    remote = FakeSeason()
    remote.zones['601001_GM'] = ['6010', 9999]
    if operation.endswith('match'):
        remote.phase = 6
        args = ['preview-match', '600001', '6001', '16']
        if operation == 'auto-match':
            args = ['preview-match', '6010', '5013', 'auto', '5012', 'auto']
        if operation == 'multi-match':
            args += ['5012', '17', '5013', '16']
        if operation == 'timeout-match':
            remote.overrides[WRITE_MATCH] = timeout
    elif operation == 'query':
        args = ['query-status', '5012']
    elif operation.endswith('durations'):
        args = ['preview-durations', '6010', '6', '600', '7', '300'] if operation == 'durations' else [
            'preview-durations', '601001', '6', '60']
    elif operation == 'partial-prep':
        args = ['preview-prep', '6010', NEW, '17']
        remote.overrides[WRITE_TIME] = timeout
    else:
        args = ['preview-prep', '5012', OLD, '16']
    requested = plan(*args)
    processor, worker, store, feishu = pipeline(tmp_path, requested, remote)
    ordinary_login = Mock(side_effect=AssertionError('no ordinary Muliu login'))
    monkeypatch.setattr('src.muliu_executor.MuliuHttpClient', ordinary_login)
    try:
        await processor.process_one('om_req')
        if operation == 'query':
            assert feishu.replies and store.claim_next_worker_job('test-worker') is None
        else:
            assert not feishu.replies
            job, result = await claim_execute(store, worker)
            assert result.succeeded and not WRITES.intersection(remote.calls)
            done = store.complete_worker_job('om_req', 'test-worker', status='done')
            receipt = result.step_results[0].log
            await processor.present_gmt_season_preview(done, parse_plan(job.plan_json), receipt)
            if operation.startswith('noop-'):
                assert '无需修改' in feishu.replies[-1][1]
                assert store.claim_next_worker_job('test-worker') is None
                return
            signature = json.loads(receipt)['signature']
            card = json.dumps(feishu.replies[-1][1], ensure_ascii=False)
            assert '战区：' in card and '当前阶段' in card
            assert '受控路由：route-overseas' in card and '未确定' not in card
            if args[1] == '6010':
                assert '601001（来源服 6010）' in card
            assert signature not in card and 'private-' not in card
        pending = store.get('om_req')
        assert pending.status == 'awaiting_confirmation'
        if operation == 'durations':
            write = parse_plan(pending.plan_json)
            assert '修改战区结算阶段时长' in card and '阶段时间配置预览' in card
            assert write.steps[0].args == ['apply-durations', '601001', '6', '600', '7', '300', signature]
        if operation == 'auto-match':
            assert '自动沿用战区已配置的开放剧本：16' in card
            write = parse_plan(pending.plan_json)
            assert '自动沿用开放剧本 16' in write.summary
            assert re.fullmatch('[a-f0-9]{64}', signature)
            assert write.steps[0].args == ['apply-match', '601001', '5013', '16', '5012', '16', signature]
        if operation == 'partial-prep':
            write = parse_plan(pending.plan_json)
            assert write.steps[0].args == ['apply-prep', '601001', NEW, '17', signature]
        assert store.claim_next_worker_job('test-worker') is None
        kwargs = dict(action='confirm_operation', request_message_id='om_req', confirmation_message_id='om_card',
                      chat_id='oc_group', confirmation_token=pending.confirmation_token)
        await processor.process_card_action(user_id='ou_other', **kwargs)
        assert store.claim_next_worker_job('test-worker') is None
        await processor.process_card_action(user_id='ou_requester', **kwargs)
        start = len(remote.calls)
        _, result = await claim_execute(store, worker)
        if operation == 'durations':
            assert remote.calls[start:] == [SEASON_PAGE, TIME, WRITE_DURATIONS, TIME]
        elif operation != 'query':
            assert not {ZONE_LIST, DETAIL, TIME, SCENARIO + '/list'}.intersection(remote.calls[start:])
        if operation == 'auto-match':
            assert remote.calls[start:] == [SEASON_PAGE, PROCESS, WRITE_MATCH, READ_MATCH]
            assert remote.forms[0]['server_str'] == '601001_GM'
        if operation == 'partial-prep':
            assert remote.calls[start:] == [SEASON_PAGE, PROCESS, WRITE_SCENARIO, SCENARIO, WRITE_TIME]
            assert remote.forms[0]['select_server'] == '601001_GM'
        assert remote.calls.count('/api/login') == 1
        assert result.result_unknown == (operation in {'timeout-match', 'partial-prep'})
        assert result.succeeded == (not result.result_unknown)
        assert remote.calls.count(WRITE_MATCH) == int(operation.endswith('match'))
        assert remote.calls.count(WRITE_TIME) == int(operation == 'partial-prep')
        if operation == 'partial-prep':
            assert '开放剧本已生效（回读确认）' in result.result_unknown_reason
        if operation == 'multi-match':
            rows = json.loads(remote.forms[0]['set_next_server_info'])
            assert [(row['hostNum'], row['scenarioId'], row['serverName']) for row in rows] == [
                (6001, 16, '6001'), (5012, 17, '5012'), (5013, 16, '5013'),
            ]
            assert remote.calls[-2:] == [READ_MATCH, READ_MATCH]
        status = 'submitted_result_unknown' if result.result_unknown else 'done'
        done = store.complete_worker_job('om_req', 'test-worker', status=status)
        await processor.present_execution_result(done, result, 'om_req')
        output = json.dumps(feishu.replies, ensure_ascii=False) + format_execution_result(result, for_artifact=True)
        assert 'private-' not in output
        if operation != 'query':
            assert signature not in output
        ordinary_login.assert_not_called()
    finally:
        await worker._close_clients()


@pytest.mark.asyncio
@pytest.mark.parametrize(('role', 'args'), [
    ('gateway', ['apply-durations', '601001', '6', '600', 'a' * 64]),
    ('gateway', ['apply-prep', '5012', 'none', '16', 'a' * 64]),
    ('gateway', ['apply-match', '5012', '6001', '16', 'a' * 64]),
    ('local', ['query-status', '5012']), ('local', ['preview-prep', '5012', 'none', '16']),
])
async def test_gateway_blocks_direct_apply_and_local_blocks_season(tmp_path, role, args):
    remote = FakeSeason()
    requested = plan(*args)
    processor, _, store, feishu = pipeline(tmp_path, requested, remote, role)
    await processor.process_one('om_req')
    assert isinstance(feishu.replies[-1][1], str)
    assert store.claim_next_worker_job('test-worker') is None and not remote.calls
    if role == 'local':
        with pytest.raises(MuliuExecutionError, match='需要海外分区 Worker'):
            await MuliuExecutor(make_config().muliu).execute_plan(requested)
