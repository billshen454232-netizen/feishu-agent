from __future__ import annotations

import base64
import io
import json
import sqlite3
import subprocess
import threading
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlparse

import httpx
import openpyxl
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src import qa_excel
from src.app import _add_workbench_qa_routes, create_app
from src.qa_library import DOMAIN_SCRIPT, DOMAIN_TEAM_KB, QA_IMPORTED, QaAnswer, QaStore
from tools.team_kb import server

INTERNAL = '/internal/team-kb/workbench'
HEADERS = {'Authorization': 'Bearer qa-test', 'X-Feishu-Worker-Id': 'team-kb'}


def add_record(store, mid, *, domain=DOMAIN_TEAM_KB, created_at=20, **fields):
    store.record(mid, fields.pop('question', f'问题 {mid}'), fields.pop('answer', '回答'),
                 sources=fields.pop('sources', {}), model='fake', elapsed_ms=200, now=created_at,
                 domain=domain, **fields)


def add_archive(store, mid, question, *, domain=DOMAIN_TEAM_KB):
    return store.add_archive(source_message_id=mid, canonical_question=question, answer='标准答案', category='知识库',
                             keywords='Search Keyword', scripts='仙术', catalog_digest='', operator='归档人',
                             domain=domain, now=50)


def xlsx_rows(data):
    workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    try:
        return list(workbook.active.values)
    finally:
        workbook.close()


def import_body(*ids):
    workbook = openpyxl.Workbook()
    workbook.active.append(('编号', '正确回答', '填写人'))
    for mid in ids:
        workbook.active.append((mid, f'Excel answer {mid}', '填写人甲'))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return {'name': 'review.xlsx', 'content': base64.b64encode(buffer.getvalue()).decode(), 'operator': '评审人'}


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    database = tmp_path / 'qa.sqlite3'
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({
        'runtime': {'role': 'gateway', 'worker_token': 'qa-test', 'lease_timeout_seconds': 60},
        'feishu': {'app_id': 'app', 'app_secret': 'secret', 'verification_token': 'verify'},
        'ai': {'provider': 'openai_compatible', 'base_url': 'https://api.example.com/v1', 'api_key': 'test', 'model': 'm'},
        'job_queue': {'database_path': str(database), 'recovery_window_seconds': 600},
    }), encoding='utf-8')
    monkeypatch.setattr('src.app.create_ai_client', lambda cfg: object())
    with TestClient(create_app(config), headers=HEADERS) as client:
        yield client, QaStore(database)


def test_workbench_qa_scope_paging_ownership_and_archives(gateway):
    client, store = gateway
    refs = {'team_kb': [{'title': '功能', 'group': '引用组', 'path': 'feature.xlsx'}]}
    add_record(store, 'team-a', sources=refs, asker_name='王小明', chat_id='oc_test', group_hint='旧组')
    add_record(store, 'team-b', group_hint='真实组', question='QUEST')
    add_record(store, 'team-c', created_at=10, answer='Quest Answer', asker_id='ou_unknown')
    add_record(store, 'script-pending', domain=DOMAIN_SCRIPT, group_hint='脚本组', asker_id='ou_unknown')
    store.set_feedback('script-pending', 'down', user_id='ou_unknown', user_name='脚本身份')
    script_archive = add_archive(store, 'script-pending', 'script only', domain=DOMAIN_SCRIPT)
    add_record(store, 'team-d', sources={'archives': [script_archive]}, status='reused', created_at=9)
    archive_a = add_archive(store, 'team-a', '活动甲')
    archive_b = add_archive(store, 'team-b', '活动乙')
    archive_c = add_archive(store, 'script-pending', '来源越域')
    store.update_archive(archive_c, {'status': 'retired'}, now=51)
    with closing(sqlite3.connect(store.database_path)) as conn, conn:
        conn.execute("INSERT INTO execution_report_settings(key, value) VALUES ('wiki_group_hints', ?)",
                     (json.dumps({'oc_test': '真实组'}),))
        conn.execute('CREATE TABLE IF NOT EXISTS team_kb_features (path TEXT PRIMARY KEY, title TEXT, updated_at INTEGER)')
        conn.execute('INSERT INTO team_kb_features(path, title, updated_at) VALUES (?, ?, ?)', ('feature.xlsx', '功能', 70))

    def page(**params):
        response = client.get(INTERNAL + '/qa', params=params)
        assert response.status_code == 200, response.text
        return response.json()

    data = page(group='真实组', page_size=1)
    assert data['mode'] == 'records' and data['total'] == 2
    assert data['items'][0]['message_id'] == 'team-b'
    assert data['status_counts']['all'] == data['status_counts']['pending'] == 2
    assert data['status_counts']['archive'] == 2
    assert data['status_counts']['unsatisfied'] == 0
    assert data['group_counts'] == {'all': 4, '真实组': 2, '未分组': 2}
    second = page(group='真实组', page_size=1, page=2)['items'][0]
    assert (second['message_id'], second['group'], second['asker']) == ('team-a', '真实组', '王小明')
    assert [item['message_id'] for item in page(q='quest')['items']] == ['team-b', 'team-c']
    assert [item['message_id'] for item in page(q='王小')['items']] == ['team-a']
    assert not page(q='脚本身份')['items'] and not page(group='引用组')['items']
    assert page(status='reused')['items'][0]['sources']['archives'] == []
    assert page(group='未分组', page=0, page_size=99)['page_size'] == 50
    archives = page(status='archive', q='kEyWoRd', group='真实组')['items']
    assert [(x['archive_id'], x['stale']) for x in archives] == [(archive_b, False), (archive_a, True)]
    assert page(status='archive', q='仙术')['total'] == 2
    retired = page(status='retired')['items'][0]
    assert retired['archive_id'] == archive_c and retired['group'] == '未分组' and retired['asker'] == ''
    assert retired['source_message_id'] == ''
    counts = client.get(INTERNAL + '/summary').json()['counts']
    assert (counts['qa_pending_count'], counts['qa_total_count']) == (3, 4)
    assert client.get(INTERNAL + '/qa?status=wrong').status_code == 400


def test_workbench_qa_writes_mask_wrong_domain_and_allow_imported_correction(gateway, monkeypatch):
    client, store = gateway
    add_record(store, 'script', domain=DOMAIN_SCRIPT, status=QA_IMPORTED)
    store.import_answer('script', '脚本内容', filler='', operator='original')
    script_archive = add_archive(store, 'script', '脚本归档', domain=DOMAIN_SCRIPT)
    snapshots = store.get_record('script'), store.list_revisions('script'), store.get_archive(script_archive)
    actions = {'correct': {'correction': 'fix'}, 'draft': {},
               'archive': {'canonical_question': '标准问法', 'answer': '标准答案'},
               'feedback': {'vote': 'down'}, 'dismiss': {'correct': True}, 'restore': {}}
    for action, body in actions.items():
        wrong = client.post(f'{INTERNAL}/qa/script/{action}', json=body)
        missing = client.post(f'{INTERNAL}/qa/missing/{action}', json=body)
        assert wrong.status_code == missing.status_code == 404
        assert wrong.json() == missing.json()
    assert client.delete(f'{INTERNAL}/qa/script').status_code == 404
    for body in ({'status': 'retired'}, {'status': 'active'}, {'answer': 'changed'}):
        assert client.put(f'{INTERNAL}/qa-archive/{script_archive}', json=body).status_code == 404
    assert client.delete(f'{INTERNAL}/qa-archive/{script_archive}').status_code == 404
    assert (store.get_record('script'), store.list_revisions('script'), store.get_archive(script_archive)) == snapshots

    async def reanswer(self, record, corrections):
        assert record['domain'] == DOMAIN_TEAM_KB
        assert corrections[-1] == 'fix'
        return QaAnswer(text='已纠正', model='ai', elapsed_ms=100)

    async def draft(self, record, final_answer, corrected):
        assert record['domain'] == DOMAIN_TEAM_KB and corrected and final_answer == '已纠正'
        return {'answer': final_answer}

    monkeypatch.setattr('src.qa_library.QaService.reanswer', reanswer)
    monkeypatch.setattr('src.qa_library.QaService.draft_archive', draft)
    add_record(store, 'team')
    store.import_answer('team', '导入答案', filler='', operator='original')
    post = lambda action, body: client.post(f'{INTERNAL}/qa/team/{action}', json=body)
    corrected = post('correct', {'correction': 'fix', 'operator': '评审人'})
    assert corrected.status_code == 200 and corrected.json()['round'] == 2
    assert store.get_record('team')['status'] == 'correcting'
    assert store.list_revisions('team')[-1]['operator'] == '评审人'
    assert post('draft', {}).json() == {'answer': '已纠正'}
    assert post('dismiss', {'correct': True, 'operator': '评审人'}).status_code == 200
    assert store.get_record('team')['feedback'] == 'up'
    assert post('correct', {'correction': 'fix'}).status_code == 409
    assert post('restore', {}).json()['status'] == 'pending'
    assert post('feedback', {'vote': 'down', 'operator': '评审人'}).json()['feedback'] == 'down'
    assert store.get_record('team')['feedback_name'] == '评审人'
    assert post('feedback', {'vote': ''}).json()['feedback'] == ''
    archived = post('archive', {'canonical_question': '脚本归档', 'answer': '标准答案', 'operator': '评审人'})
    assert archived.status_code == 200
    archive_id = archived.json()['archive_id']
    assert store.get_record('team')['status'] == 'archived'
    assert store.get_archive(archive_id)['domain'] == DOMAIN_TEAM_KB
    archive_url = f'{INTERNAL}/qa-archive/{archive_id}'
    for body in ({'status': 'retired', 'answer': '新答案'}, {'status': 'active'}):
        assert client.put(archive_url, json=body).status_code == 200
    assert store.get_archive(archive_id)['answer'] == '新答案'
    cross_domain = add_archive(store, 'team', 'cross-domain', domain=DOMAIN_SCRIPT)
    assert client.delete(f'{INTERNAL}/qa/team').status_code == 200
    assert store.get_archive(archive_id)['source_message_id'] == ''
    assert store.get_archive(cross_domain)['source_message_id'] == 'team'
    assert client.delete(archive_url).status_code == 200
    assert store.get_archive(archive_id) is None
    assert (store.get_record('script'), store.list_revisions('script'), store.get_archive(script_archive)) == snapshots


def test_workbench_qa_excel_keeps_domain_filter_and_group(gateway, monkeypatch):
    client, store = gateway
    add_record(store, 'team-one', group_hint='甲组', question='=1+2', asker_name='评审甲')
    add_record(store, 'team-two', group_hint='乙组')
    add_record(store, 'script-two', group_hint='甲组', domain=DOMAIN_SCRIPT)
    add_record(store, 'script-imported', domain=DOMAIN_SCRIPT, status=QA_IMPORTED)
    assert client.post(INTERNAL + '/qa/import', json={'content': 'not base64'}).status_code == 400
    export = client.get(INTERNAL + '/qa/export', params={'group': '甲组', 'q': '评审甲'})
    rows = xlsx_rows(export.content)
    assert export.status_code == 200 and export.headers['cache-control'] == 'no-store'
    assert [row[0] for row in rows] == ['编号', 'team-one']
    assert rows[1][4] == '=1+2'
    response = client.post(INTERNAL + '/qa/import', json=import_body('team-one', 'script-two', 'missing'))
    assert response.json() == {'imported': 1, 'problems': ['第 3 行编号不存在', '第 4 行编号不存在']}
    assert store.get_record('team-one')['status'] == QA_IMPORTED
    assert store.get_record('script-two')['status'] == 'pending'
    assert store.list_revisions('script-two') == []
    assert client.post(INTERNAL + '/qa/archive-imported', json={'operator': '评审人'}).json() == {'archived': 1}
    assert store.get_record('script-imported')['status'] == QA_IMPORTED
    assert store.active_archive(DOMAIN_SCRIPT) == []
    add_archive(store, 'script-two', 'script workbook value', domain=DOMAIN_SCRIPT)
    archive_export = client.get(INTERNAL + '/qa/export', params={'status': 'archive'})
    archive_rows = xlsx_rows(archive_export.content)
    assert len(archive_rows) == 2 and archive_rows[1][2] == 'Excel answer team-one'

    def uninstalled():
        raise qa_excel.QaExcelUnavailable('not installed')

    monkeypatch.setattr(qa_excel, '_openpyxl', uninstalled)
    assert client.get(INTERNAL + '/qa/export').status_code == 503
    assert client.post(INTERNAL + '/qa/import', json=import_body('team-one')).status_code == 503


def test_workbench_qa_requires_worker_and_service(gateway):
    client, _ = gateway
    for path in ('qa', 'qa/export'):
        assert client.get(f'{INTERNAL}/{path}', headers={'Authorization': 'Bearer wrong'}).status_code == 401
        assert client.get(f'{INTERNAL}/{path}', headers={'X-Feishu-Worker-Id': '!'}).status_code == 400
    for method, path in (('POST', 'qa/id/draft'), ('PUT', 'qa-archive/1'), ('DELETE', 'qa/id')):
        assert client.request(method, f'{INTERNAL}/{path}', json={}, headers={'Authorization': ''}).status_code == 401
    app = FastAPI()
    _add_workbench_qa_routes(app, lambda token, worker: None, None, None, None)
    with TestClient(app) as unavailable:
        assert unavailable.get(INTERNAL + '/qa').status_code == 503


def test_jks_qa_proxy_auth_operator_and_binary_headers():
    requests = []
    wake = []

    def upstream(method, path, payload):
        requests.append((method, path, payload))
        if path.startswith(INTERNAL + '/qa/export'):
            return b'PK\x03\x04spreadsheet'
        return {'items': []}

    class Handler(server.Handler):
        auth = SimpleNamespace(session_from_headers=lambda cookie: (
            {'username': 'staff', 'name': '真实姓名'} if cookie == 'sid=valid' else None
        ))
        kb = SimpleNamespace(groups=lambda: ('甲组', '乙组'))
        gateway_call = staticmethod(upstream)
        sync = SimpleNamespace(wake=lambda: wake.append(True))

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=f'http://127.0.0.1:{httpd.server_port}', trust_env=False) as http:
                for method, path in (('GET', 'qa'), ('GET', 'qa/export'), ('POST', 'qa/import'),
                                     ('POST', 'qa/id/draft'), ('PUT', 'qa-archive/1'), ('DELETE', 'qa/id')):
                    assert http.request(method, '/api/workbench/' + path).status_code == 401
                assert requests == []
                read = http.get('/api/workbench/qa', headers={'Cookie': 'sid=valid'}, params={'status': 'all', 'domain': 'script'})
                assert read.json()['groups'] == ['甲组', '乙组']
                assert requests[-1][1] == INTERNAL + '/qa?status=all'
                headers = {'Cookie': 'sid=valid'}
                export = http.get('/api/workbench/qa/export', headers=headers)
                assert export.content == b'PK\x03\x04spreadsheet'
                assert export.headers['content-type'] == server.QA_XLSX_TYPE
                assert export.headers['content-disposition'] == 'attachment; filename="team-kb-qa.xlsx"'
                assert export.headers['cache-control'] == 'no-store'
                for path, method in (('qa/id/archive', 'POST'), ('qa-archive/1', 'PUT'), ('qa/import', 'POST')):
                    res = http.request(method, '/api/workbench/' + path, json={'operator': 'forged'}, headers=headers)
                    assert res.status_code == 200 and requests[-1][-1]['operator'] == '真实姓名'
                assert http.delete('/api/workbench/qa-archive/1?operator=forged', headers=headers).status_code == 200
                assert requests[-1][1].endswith('?operator=%E7%9C%9F%E5%AE%9E%E5%A7%93%E5%90%8D')
                assert len(wake) == 3
                Handler.auth = None
                assert http.get('/api/workbench/qa').status_code == 200
                assert http.get('/api/workbench/qa/export').status_code == 200
                assert http.post('/api/workbench/qa/id/draft', json={}).status_code == 401
                assert http.put('/api/workbench/qa-archive/1', json={}).status_code == 401
                assert http.delete('/api/workbench/qa/id').status_code == 401
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize('status,detail,expected', [
    (400, '输入有误', '输入有误'), (404, '问答不存在', '问答不存在'), (409, '状态错误', '状态错误'),
    (503, '网关未启用', '网关未启用'), (502, 'Traceback\ninternal path', server.WORKBENCH_QA_ERRORS[502]),
])
def test_jks_qa_gateway_errors_forward_cleanly(monkeypatch, status, detail, expected):
    def upstream(*args, **kwargs):
        raise HTTPError('http://localhost', status, 'failed', {}, io.BytesIO(json.dumps({'detail': detail}).encode()))

    monkeypatch.setattr(server, 'urlopen', upstream)
    handler = object.__new__(server.Handler)
    handler.auth = None
    handler.headers = {}
    handler.gateway_call = lambda method, path, payload: server.gateway_request('http://localhost', 'test', method, path, payload)
    handler._json = lambda status, payload: (status, payload)
    assert handler._proxy_workbench_qa('GET', urlparse('/api/workbench/qa')) == (status, {'ok': False, 'error': expected})


def test_workbench_qa_frontend_escapes_cards_and_shows_imported_correction():
    html = Path(server.__file__).with_name('workbench.html').read_text(encoding='utf-8')
    script = html.split('<script>', 1)[1].split('</script>', 1)[0]
    prefix, _, _ = script.partition("      $('qa-list').addEventListener('click', handleQaCardClick);")
    harness = r'''
    const assert = require('node:assert/strict');
    global.location = {hash: '#tab=qa'};
    const nodes = {};
    global.document = {getElementById: id => nodes[id] ??= {}, querySelectorAll: () => []};
    global.history = {replaceState() {}};
    const end = `readHash(); switchTab(state.tab, true);
      global.recordHtml = renderQaRecord; global.archiveHtml = renderQaArchive; })();`;
    eval(PREFIX + end);
    assert.equal(nodes['pane-qa'].hidden, false);
    const record = recordHtml({message_id: 'x"><b>', asker: '<user>', group: '<group>', status: 'imported',
        question: '<bad>', answer: '<script>', round_timings: [{round: 1, tools: ['<tool>']}],
        sources: {team_kb: [{title: '<doc>'}]}, revisions: [{model: 'excel-import', answer: '<rev>'}]});
    for (const label of ['继续纠正', '确认归档', 'Excel 导入', '&lt;script&gt;', '&lt;group&gt;', '&lt;tool&gt;', '&lt;doc&gt;']) {
        assert.ok(record.includes(label), label);
    }
    assert.doesNotMatch(record, /<script>|<bad>|<user>|<rev>|<b>/);
    const archive = archiveHtml({archive_id: 1, status: 'retired', stale: true, canonical_question: '<svg>'});
    assert.match(archive, /恢复上线/);
    assert.match(archive, /引用资料已更新/);
    assert.doesNotMatch(archive, /<svg>/);
    '''
    subprocess.run(['node', '-'], input='const PREFIX = ' + json.dumps(prefix) + ';\n' + harness,
                   encoding='utf-8', check=True, timeout=10)
