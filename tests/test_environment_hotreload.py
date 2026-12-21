"""Exercise the release boundary and both ends of the authenticated pull protocol."""
import asyncio
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from src.ai_client import AIGeneration
from src.app import create_app
from src.environment_snapshot import EnvironmentSnapshot
from src.message_jobs import MessageJobStore
from src.muliu_catalog_index import CatalogModeIndex
from src.muliu_plan import parse_plan
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog
from src.muliu_worker import GatewayWorkerClient, WorkerEnvironmentStore
from src.ops_config_drafts import DraftConflict, OpsConfigDraftStore
from test_app import write_config
from test_ops_config_drafts import CONFIG, CSRF, _body, _headers, configuration

ENV = CONFIG / 'server_environments.json'
TEMPLATE = (CONFIG / 'muliu_script_catalog.md').read_text(encoding='utf-8')
ROOT = '/api/ops-config'
QUICK = ROOT + '/servers/publish'
PULL = '/internal/worker/server-environments'
CLAIM = '/internal/worker/jobs/claim'
HEADERS = {'Authorization': 'Bearer fixture-worker', 'X-Feishu-Worker-ID': 'fixture-a'}
PLAN = json.dumps(dict(kind='operation', summary='查询', steps=[dict(
    path='/home/serverGeneralScript/basic_info.sh', args=['75201'], description='查询',
)]))


def change(revision=0, **kwargs):
    return {**dict(expected_published_revision=revision, action='add', region='global', env='lqa',
                   server_ids=['75201', '75202']), **kwargs}


def test_quick_publish_remove_rollback_and_restart(configuration, tmp_path):
    admin, store = configuration
    page = admin.get('/ops-config').text
    assert page.index('服务器快速管理') < page.index('在线试跑沙箱') < page.index('人话能力目录')
    initial = store.current()
    assert initial.revision == 0 and '75202' not in initial.catalog
    index = CatalogModeIndex()
    modes = index.valid_modes(initial.catalog)
    old_digest = index._digest
    contracts = MuliuScriptCatalog.from_text(initial.catalog).read_call_contracts()
    routes = MuliuPlanRouteResolver('unused', contracts, store)
    plan = parse_plan(PLAN, max_steps=10)
    with store.pin():
        result = admin.post(QUICK, json=change(reason='测试'), headers=_headers('service'))
        assert result.json()['published_revision'] == 1
        assert store.current() is initial
        with pytest.raises(MuliuRoutingError):
            routes.resolve(plan)
    assert routes.resolve(plan).region == 'overseas'
    assert '75201,75202' in store.read_catalog()
    assert index.valid_modes(store.read_catalog()) == modes and index._digest != old_digest
    state = admin.get(ROOT).json()
    assert state['published_by'].startswith('editor-') and state['published_at']
    assert state['published_history'][0]['reason'] == '测试'
    assert state['baseline']['environment'] == state['current_environments']
    assert '75202' in state['baseline']['catalog']['guide']
    assert admin.post(QUICK, json=change(), headers=CSRF).status_code == 409
    removed = admin.post(QUICK, json=change(1, action='remove'), headers=CSRF).json()
    assert removed['published_sha256'] == initial.sha256 and removed['published_by'] == 'admin'
    assert admin.post(ROOT + '/rollback', json={'expected_published_revision': 2}, headers=CSRF).json()['published_revision'] == 3
    restored = OpsConfigDraftStore(tmp_path / 'jobs.sqlite3', tmp_path / 'missing.json', TEMPLATE)
    restored.initialize()
    assert restored.current().sha256 == state['published_sha256']
    assert restored.current().revision == 3 and '75202' in restored.read_catalog()
    result = admin.post(ROOT + '/rollback', json={'expected_published_revision': 3, 'target_revision': 0}, headers=CSRF)
    assert result.json()['published_revision'] == 4 and store.current().sha256 == initial.sha256
    assert [p['revision'] for p in store.state()['published_history']] == [4, 3, 2, 1, 0]


@pytest.mark.parametrize('invalid', [dict(server_ids=['5000']), dict(server_ids=['5201', '5201']),
    dict(server_ids=['bad']), dict(action='remove'), dict(region='wrong'), dict(env='unknown'),
    dict(action='replace'), dict(expected_published_revision=True), dict(catalog={}), dict(reason='\ud800')])
def test_invalid_quick_edit_never_switches(configuration, invalid):
    client, store = configuration
    before = store.current()
    assert client.post(QUICK, headers={**CSRF, 'content-type': 'application/json'},
                       content=json.dumps(change(**invalid))).status_code == 400
    assert store.current() is before and not store.state()['published_history']


def test_full_publish_draft_migration_and_contract_boundary(configuration, tmp_path):
    admin, store = configuration
    draft = _body(store)
    draft['environment']['regions']['global']['environments']['dev'].append('75202')
    store.save(draft, editor='fixture')
    with sqlite3.connect(tmp_path / 'jobs.sqlite3') as db:
        for table in ('ops_published', 'ops_publications', 'ops_worker_sync'):
            db.execute(f'DROP TABLE {table}')
    store.initialize()
    assert store.revision(1)['environment'] == draft['environment']
    payload = {'draft_revision': 1, 'expected_published_revision': 0}
    assert admin.post(ROOT + '/publish', headers=CSRF, json=payload).status_code == 200
    assert store.read_catalog().count('75202') >= 4  # regional + group + batch args and description
    draft['catalog']['max_plan_steps'] += 1
    store.save({**draft, 'base_revision': 1}, editor='fixture')
    payload = {'draft_revision': 2, 'expected_published_revision': 1}
    assert admin.post(ROOT + '/publish', headers=CSRF, json=payload).status_code == 400
    data = store.current().data()
    payload = {'server_environments': data, 'expected_published_revision': 1}
    data['regions']['global']['environments']['lqa'].append('75201')
    assert admin.post(ROOT + '/publish', headers=CSRF, json=payload).status_code == 200
    assert '75201' in store.read_catalog()
    payload['expected_published_revision'] = 2
    for invalid in ({'groups': {}}, {'schema_version': 2}, {'profiles': {}}, {'gvg_clusters': {}},
                    {'environment_labels': {'dev': '<!-- HOTFIX_THRESHOLD_REGISTRY:END -->'}}):
        assert admin.post(ROOT + '/publish', headers=CSRF, json={**payload, 'server_environments': {**data, **invalid}}).status_code == 400
    del data['schema_version']
    assert admin.post(ROOT + '/publish', headers=CSRF, json=payload).status_code == 400
    assert store.current().revision == 2


def test_concurrent_publish_uses_database_cas(tmp_path):
    stores = [OpsConfigDraftStore(tmp_path / 'db', ENV, TEMPLATE) for _ in range(2)]
    for store in stores:
        store.initialize()

    def publish(store):
        try:
            return store.publish(change(), mode='servers', editor='fixture')['published_revision']
        except DraftConflict:
            return 'conflict'

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert set(executor.map(publish, stores)) == {1, 'conflict'}
    assert stores[0].state()['published_history'] == stores[1].state()['published_history']


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    config = write_config(tmp_path)
    settings = json.loads(config.read_text(encoding='utf-8'))
    settings.update(runtime=dict(role='gateway', worker_token='fixture-worker'), admin={'enabled': True})
    config.write_text(json.dumps(settings), encoding='utf-8')
    captured = {}
    from src.admin_app import create_admin_app

    def capture(*args, **kwargs):
        captured.update(kwargs)
        captured['admin'] = create_admin_app(*args, **kwargs)
        return captured['admin']

    monkeypatch.setattr('src.app.create_admin_app', capture)
    monkeypatch.setattr('src.app.AdminServer', lambda *args, **kwargs: Mock())
    with TestClient(create_app(config)) as gw, TestClient(captured['admin'], base_url='http://127.0.0.1') as admin:
        yield gw, admin, MessageJobStore(tmp_path / 'jobs.sqlite3'), captured


def test_pull_conditional_worker_status_and_legacy_lease(gateway):
    gw, admin, jobs, _ = gateway
    assert gw.get(PULL).status_code == 401
    response = gw.get(PULL, headers=HEADERS)
    current = response.json()
    assert current.keys() == {'environments', 'updated_at', 'revision', 'sha256'}
    assert current['revision'] == 0
    canonical = json.dumps(current['environments'], sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    assert current['sha256'] == hashlib.sha256(canonical.encode()).hexdigest()
    conditional = {**HEADERS, 'If-None-Match': response.headers['etag']}
    assert gw.get(PULL, headers=conditional).status_code == 304
    assert admin.post(QUICK, headers=CSRF, json=change()).status_code == 200
    latest = gw.get(PULL, headers=conditional).json()
    assert latest['revision'] == 1 and latest['updated_at']
    assert gw.get(PULL + '?current_revision=1', headers=HEADERS).status_code == 304
    for region in ('cn', 'overseas'):
        jobs.create_if_new(region, 'evt' + region, 'chat', 'user', 'query')
        jobs.mark_processing(region)
        jobs.queue_read_query_for_worker(region, PLAN, region, env_revision=1)
    for path, rev in ((CLAIM, 0), ('/api/worker/jobs/claim', 1)):
        stale = gw.post(path, headers=HEADERS, json={'env_revision': rev, 'env_sha256': current['sha256']}).json()
        assert stale['config_stale'] and stale['env_revision'] == 1
    assert jobs.get('cn').status == jobs.get('overseas').status == 'queued_for_worker'
    assert admin.get(ROOT).json()['workers'][0]['in_sync'] is False
    assert gw.post(CLAIM, headers=HEADERS, json={'env_revision': False}).status_code == 400
    assert gw.post(CLAIM, headers=HEADERS, json={'env_revision': 1, 'route_region': 'cn'}).json()['message_id'] == 'cn'
    report = admin.get(ROOT).json()['workers'][0]
    assert report['in_sync'] and report['reported_at'] and report['worker_id'] == 'fixture-a'
    assert gw.post(CLAIM, headers=HEADERS).json()['message_id'] == 'overseas'


def test_live_sandbox_after_publish(gateway, monkeypatch):
    _, admin, _, services = gateway
    planner = services['ops_config_simulator']._planner
    answer = AsyncMock(return_value=AIGeneration(PLAN, 'fake', False))
    monkeypatch.setattr(planner._ai_client, 'generate_with_provenance', answer)
    assert admin.post(QUICK, headers=CSRF, json=change()).status_code == 200
    before = admin.get(ROOT).json()
    result = admin.post(ROOT + '/simulate', headers=CSRF, json={'text': '查询75201服基础信息'}).json()
    assert result['kind'] == 'operation' and result['route']['region'] == 'overseas'
    assert answer.await_count == 2
    assert all('75201：已登记测试服（global/lqa，route_region=overseas）' in call.args[1]
               for call in answer.await_args_list)
    assert '75202' in planner._script_catalog.read()
    assert '75202' in services['qa_service']._capability_context()
    assert admin.get(ROOT).json() == before


def worker_config():
    return SimpleNamespace(runtime=SimpleNamespace(worker_token='fixture-worker', worker_id='fixture-a',
                                                   gateway_base_url='http://gateway'))


@pytest.mark.asyncio
async def test_two_lanes_refresh_once_and_claim_after_stale(gateway, tmp_path):
    gw, admin, jobs, _ = gateway
    cache = tmp_path / 'cache.json'
    source = WorkerEnvironmentStore(ENV, cache)
    downloads = []

    async def dispatch(req):
        if req.method == 'GET':
            downloads.append(req.headers.get('if-none-match'))
        response = await asyncio.to_thread(gw.request, req.method, req.url.path, headers=req.headers, content=req.content)
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as http:
        client = GatewayWorkerClient(worker_config(), http, environments=source)
        assert await client.claim('cn') is None  # 304
        assert downloads == [source.current().etag]
        assert admin.post(QUICK, headers=CSRF, json=change()).status_code == 200
        jobs.create_if_new('m1', 'evt', 'chat', 'user', 'query')
        jobs.mark_processing('m1')
        jobs.queue_read_query_for_worker('m1', PLAN, 'overseas', env_revision=1)
        cn, overseas = await asyncio.gather(client.claim('cn'), client.claim('overseas'))
        assert cn is None and overseas.message_id == 'm1'
        assert len(downloads) == 2 and overseas.environment is source.current()
        assert source.current().revision == 1 and admin.get(ROOT).json()['workers'][0]['in_sync']
        contracts = MuliuScriptCatalog.from_text(TEMPLATE).read_call_contracts()
        routes = MuliuPlanRouteResolver('unused', contracts, source)
        assert routes.resolve(parse_plan(overseas.plan_json, max_steps=10)).region == 'overseas'
    assert WorkerEnvironmentStore(tmp_path / 'missing.json', cache).current() == source.current()


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['network', 'digest', 'schema', 'duplicate', 'malformed', 'rollback', 'disk'])
async def test_bad_worker_download_keeps_good_cache(tmp_path, bad, caplog, monkeypatch):
    cache = tmp_path / 'cache.json'
    cache.write_bytes(b'broken')
    source = WorkerEnvironmentStore(ENV, cache)
    assert source.current().revision == 0
    good = EnvironmentSnapshot.build(source.current().data(), 1, 'now').public()
    client = Mock()
    client._request = AsyncMock(return_value=httpx.Response(200, json=good))
    assert await source.sync(client)
    old, content = source.current(), cache.read_bytes()
    data = old.data()
    if bad == 'schema':
        data['schema_version'] = 2
    value = EnvironmentSnapshot.build(data, 0 if bad == 'rollback' else 2, 'now').public()
    if bad == 'duplicate':
        value['environments']['regions']['global']['environments']['lqa'].append('5000')
    if bad == 'digest':
        value['sha256'] = '0' * 64
    if bad == 'disk':
        monkeypatch.setattr('src.muliu_worker.os.replace', Mock(side_effect=OSError()))
    client._request.return_value = httpx.Response(503 if bad == 'network' else 200, json=None if bad == 'malformed' else value)
    assert not await source.sync(client, stale=old)
    assert source.current() is old and cache.read_bytes() == content and 'retaining v1' in caplog.text
