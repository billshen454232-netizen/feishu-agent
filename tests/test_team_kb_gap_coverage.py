import base64
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from src.qa_library import DOMAIN_TEAM_KB, QaStore
from src.team_kb_audit import AuditError, COVERAGE_FIELDS, TeamKbAuditStore
from src.team_kb_questions import TeamKbQuestionStore
from tests.test_team_kb_nightly_audit import server

gc = server.gap_coverage
DOC = 'SDK组/网页充值.md'
QUESTION = '网页充值如何赠送黄金'
ANSWER = '网页充值赠送黄金 2%。'


@pytest.fixture
def stores(tmp_path):
    db = tmp_path / 'kb.sqlite3'
    store, qa, questions = TeamKbAuditStore(db), QaStore(db), TeamKbQuestionStore(db)
    for obj in (store, qa, questions):
        obj.initialize()
    qa.record('down', QUESTION, '原回答', sources={'team_kb': [{'group': 'SDK组'}]}, model='original',
              elapsed_ms=1, domain=DOMAIN_TEAM_KB, now=100)
    qa.set_feedback('down', 'down', user_id='user', now=101)
    questions.ask('fail', 'oc_kb', QUESTION, now=101, group_hint='SDK组')
    questions.claim(now=102)
    questions.finish('fail', {'ok': False, 'text': '', 'sources': [], 'model': 'test', 'error': 'timeout'}, now=103)
    report = store.save_report({'items': [dict(question=QUESTION, category='retrieved', card_updated=True),
                                          dict(question='无关', category='irrelevant')]}, now=104)
    assert report['boosted_gaps'][0]['item_id'] == 1
    return store, qa


def test_existing_database_migration(stores):
    store, _ = stores
    with sqlite3.connect(store.database_path) as conn:
        for field in COVERAGE_FIELDS:
            conn.execute(f'ALTER TABLE team_kb_audit_items DROP COLUMN {field}')
        conn.execute('DROP TABLE team_kb_feedback_coverage')
        conn.execute('DROP TABLE team_kb_feedback_review_links')
    store.initialize()
    store.initialize()
    row = store.workbench_audit_page()['items'][0]
    assert row['question'] == QUESTION and row['covered_at'] == row['reopened_at'] == 0
    assert all(not row[k] for k in COVERAGE_FIELDS)
    assert len(store.list_open_gaps()) == 3


def test_coverage_state_counts_export_reopen_and_stale_results(stores):
    store, qa = stores
    entries = [dict(gap, reason='weight_optimization', coverage_answer=ANSWER, coverage_doc=DOC,
                    coverage_elapsed_ms=4200) for gap in store.list_open_gaps()]
    assert len(entries) == 3 and entries[1]['error'] == 'timeout' and entries[2]['original_answer'] == '原回答'
    assert len(store.list_open_gaps(limit=1)) == 1
    with pytest.raises(ValueError):
        store.mark_items_covered([entries[0], dict(entries[1], coverage_elapsed_ms='bad')])
    assert len(store.list_open_gaps()) == 3
    assert store.mark_items_covered(entries * 2, now=110) == 3
    assert store.workbench_badge_counts() == {'feedback_open': 0, 'audit_open': 0, 'resolved_total': 0}
    assert not store.list_open_gaps()
    assert not store.collect_nightly_queue(since_ts=0)['items']
    assert store.export_report(status='covered', include_counts=True)['covered_count'] == 1
    assert store.workbench_audit_page(status='all')['valid_total'] == 1
    for page, count in ((store.workbench_audit_page, 1), (store.workbench_feedback_page, 2)):
        assert page()['open_count'] == page()['total'] == 0
        data = page(status='covered')
        assert data['covered_count'] == data['total'] == page(status='all')['total'] == count
        for row in data['items']:
            assert row['status'] == 'covered' and row['coverage_doc'] == DOC and row['covered_at'] == 110
            assert row['coverage_elapsed_ms'] == 4200 and row['coverage_answer'] == ANSWER
    for fmt in ('csv', 'md'):
        for text in (store.export_report(fmt=fmt, status='covered')[0],
                     store.export_workbench_feedback(fmt=fmt, status='covered')['content']):
            assert 'covered' in text and '覆盖原因' in text and '权重优化' in text and '无关' not in text
    for entry in entries:
        item = store.reopen_covered_item(entry['item_type'], entry['item_id'], operator='alice', now=120)
        assert item['status'] == 'open' and item['reopened_by'] == 'alice' and not item['coverage_reason']
        assert not item['covered_at'] and not item['coverage_doc'] and not item['coverage_answer']
        with pytest.raises(AuditError):
            store.reopen_covered_item(entry['item_type'], entry['item_id'])
    assert all(g['reopened_at'] == 120 for g in store.list_open_gaps())
    assert store.workbench_badge_counts()['feedback_open'] == 2 and store.count_open() == 1
    assert store.mark_items_covered(entries) == 0
    assert store.mark_items_covered([dict(e, reason='doc_update', doc_updated_at=120) for e in entries]) == 0
    newer = [dict(e, reason='doc_update', doc_updated_at=121) for e in entries]
    assert store.mark_items_covered(newer) == 3
    qa.set_record_status('down', 'archived')
    qa.record('fail', QUESTION, '', sources={}, model='', elapsed_ms=0, status='dismissed', domain=DOMAIN_TEAM_KB)
    store.decide_item(1, 'resolve')
    assert store.mark_items_covered(newer) == 0
    assert store.workbench_feedback_page(status='archived')['total'] == 1
    assert store.workbench_feedback_page(status='all')['covered_count'] == 0
    with pytest.raises(AuditError):
        store.reopen_covered_item('feedback', 'down')


@pytest.mark.parametrize('mid', ['down', 'fail'])
def test_feedback_review_callback(stores, mid):
    store, qa = stores
    gap = next(g for g in store.list_open_gaps() if g['item_id'] == mid)
    for action in ('reject', 'approve'):
        review_id = f'rev-{action}'
        store.resolve_feedback_item(mid, mode='upload_review', qa_store=qa, review_id=review_id,
                                    doc_path=DOC, operator='member', now=120)
        assert store.mark_items_covered([dict(gap, reason='doc_update')]) == 0
        assert store.on_review_applied(review_id, action=action, ok=False) == 0
        assert qa.get_record(mid) is None or qa.get_record(mid)['status'] == 'correcting'
        assert store.on_review_applied(review_id, action=action, ok=True, now=125) == 1
        assert store.on_review_applied(review_id, action=action, ok=True) == 0
        if action == 'reject':
            assert store.workbench_badge_counts()['resolved_total'] == 0
            assert gap in store.list_open_gaps()
    assert qa.get_record(mid)['status'] == 'archived'
    assert mid not in [r['id'] for r in store.collect_nightly_queue(since_ts=0)['items']]
    assert store.workbench_feedback_page(status='archived')['items'][0]['id'] == mid
    assert store.workbench_badge_counts()['feedback_open'] == 1
    with sqlite3.connect(store.database_path) as conn:
        assert conn.execute('SELECT source_key,submit_mode,doc_path,submitter,resolved_at FROM team_kb_resolved_log').fetchall() == [
            (f'feedback:{mid}', 'upload_doc', DOC, 'member', 125)]
        assert not conn.execute('SELECT * FROM team_kb_feedback_review_links').fetchall()


@pytest.fixture
def verification(tmp_path, monkeypatch):
    path = tmp_path / 'cases' / DOC
    path.parent.mkdir(parents=True)
    path.write_text('# 网页充值\n' + ANSWER, encoding='utf-8')
    os.utime(path, (200, 200))
    result = {'ok': True, 'text': ANSWER, 'sources': [{'path': DOC}]}
    verdict = {'covered': True, 'reason': '有明确比例'}
    def judge(system, user, max_tokens):
        assert ANSWER in json.loads(user)['原文'][DOC]
        return json.dumps(verdict), 'judge'
    def agent(question, ai, references, tools, **kw):
        assert tools == 'fresh' and not references and not kw.get('session') and not kw.get('evidence_store')
        return result
    monkeypatch.setattr(gc.qa, 'answer_with_agent', agent)
    kb = SimpleNamespace(root=tmp_path, wiki_tools=lambda embedding: 'fresh', ai=SimpleNamespace(complete=judge))
    gap = dict(item_type='audit', item_id=1, question=QUESTION, created_at=100)
    return kb, gap, result, verdict


def test_reasons_and_judge(verification):
    kb, gap, result, verdict = verification
    def check(**kw):
        return gc.verify_gap_coverage(gap, kb=kb, ai=kb.ai, **kw)
    mark = check()
    assert mark['reason'] == 'doc_update' and mark['doc_updated_at'] == 200 and mark['coverage_doc'] == DOC
    gap['created_at'] = 220
    assert check()['reason'] == 'weight_optimization'
    assert not check(updated_doc_paths=['其他.md'])
    assert check(updated_doc_paths=[DOC])['reason'] == 'doc_update'
    gap['reopened_at'] = 230
    assert not check() and not check(updated_doc_paths=[DOC])
    os.utime(kb.root / 'cases' / DOC, (240, 240))
    assert check()['reason'] == 'doc_update'
    for value in (False, 'true', 1, None):
        verdict['covered'] = value
        assert check() is False
    kb.ai.complete = lambda *args, **kw: ('bad json', '')
    assert check() is False
    kb.ai.complete = None
    assert check() is False


@pytest.mark.parametrize('bad', [{'ok': False}, {'text': '未记载'}, {'text': '无法确定'}, {'text': '没有相关记录'},
                                 {'text': '知识库里没有找到'}, {'sources': []}, {'sources': [{'path': '../out.md'}]},
                                 {'partial': True}, {'elapsed_ms': 46000}])
def test_false_positive_guards(verification, bad):
    kb, gap, result, verdict = verification
    result.update(bad)
    assert gc.verify_gap_coverage(gap, kb=kb, ai=kb.ai) is False


@pytest.mark.parametrize('stage', ['agent', 'judge'])
def test_shared_deadline(verification, monkeypatch, stage):
    kb, gap, _, _ = verification
    release = threading.Event()
    def stuck(*args, **kwargs):
        release.wait(3)
        raise RuntimeError('late failure')
    if stage == 'agent':
        monkeypatch.setattr(gc.qa, 'answer_with_agent', stuck)
    else:
        kb.ai.complete = stuck
    start = time.monotonic()
    try:
        assert gc.verify_gap_coverage(gap, kb=kb, ai=kb.ai, timeout_seconds=0.03) is False
        assert time.monotonic() - start < 1
    finally:
        release.set()


def test_relevance_and_queue_mark(verification, monkeypatch):
    kb, gap, _, _ = verification
    other = dict(gap, question='如何设置邮箱密码', item_id=2)
    assert gc.select_candidates_for_docs([other, gap], [DOC], kb) == [gap]
    assert len(gc.select_candidates_for_docs([gap] * 20, [DOC], kb)) == 8
    marked = []
    def gateway(method, path, payload=None):
        if method == 'GET':
            return {'items': [other, gap]}
        assert path.endswith('/coverage/mark')
        marked.extend(payload['entries'])
    queue = gc.CoverageQueue(kb, gateway)
    try:
        queue.scan([DOC])
        assert len(marked) == 1 and marked[0]['reason'] == 'doc_update'
        monkeypatch.setattr(gc, '_semantic_scores', lambda *args: [0.94])
        assert gc.select_candidates_for_docs([other], [DOC], kb) == [other]
    finally:
        queue.close()


@pytest.mark.skipif(not shutil.which('node'), reason='Node is needed for the inline workbench script')
def test_historical_audit_ownership_backfills_only_unambiguous_pending_items(tmp_path):
    from src.execution_report import ExecutionReportStore
    from src.message_jobs import MessageJobStore

    db = tmp_path / 'legacy-audit.sqlite3'
    audit, questions, qa, jobs, reports = (TeamKbAuditStore(db), TeamKbQuestionStore(db), QaStore(db),
                                          MessageJobStore(db), ExecutionReportStore(db))
    for store in (audit, questions, qa, jobs, reports):
        store.initialize()
    reports.set_wiki_group_hints({'oc_a': 'A组', 'oc_b': 'B组'})
    jobs.create_if_new('job', 'evt', 'oc_a', 'ou_job', '问题：仅消息记录？', chat_type='group', now=110)
    jobs.set_user_name('job', '王五')
    for mid, question, at, group, name in (
        ('a', '相同来源？', 110, 'A组', '张三'), ('outside', '相同来源', 220, 'B组', '窗外'),
        ('conflict_a', '来源冲突', 105, 'A组', '张三'), ('conflict_b', '来源冲突', 110, 'B组', '李四'),
        ('closed', '已解决', 110, 'A组', '张三'), ('no_window', '没有报告窗口', 500, 'A组', '张三'),
        ('covered', '已覆盖', 110, 'A组', '张三'),
    ):
        questions.ask(mid, '', question, now=at, group_hint=group, user_name=name)
    qa.record('qa_a', '相同 来源', '原回答', sources={}, model='', elapsed_ms=0, domain=DOMAIN_TEAM_KB,
              now=112, asker_name='李四', chat_id='oc_a')
    qa.set_feedback('qa_a', 'down', now=115)

    def item(question, **extra):
        return dict(question=question, norm_question=question, suggested_group='旧猜测组', suggested_owner='旧猜测人', **extra)

    audit.save_report({'report_id': 'no-window', 'items': [item('没有报告窗口')]}, now=90)
    audit.save_report({'report_id': 'legacy', 'window_start': 100, 'window_end': 120, 'items': [
        item('相同来源'), item('来源冲突'), item('找不到来源'), item('已解决'), item('已覆盖'),
        item('仅消息记录'), item('相同来源', source_ids=['verified']),
    ]}, now=120)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE team_kb_audit_items SET status='resolved' WHERE question='已解决'")
        conn.execute("UPDATE team_kb_audit_items SET status='covered' WHERE question='已覆盖'")
        conn.execute("UPDATE team_kb_audit_items SET status='reviewing' WHERE question='仅消息记录'")

    # Startup migrates the legacy items and keeps already attributed rows pinned to their events.
    audit.initialize()
    data = audit.workbench_audit_page(status='all')
    items = {it['question']: it for it in data['items'] if it['source_ids'] != ['verified']}
    assert data['group_counts'] == {'A组': 4, '旧猜测组': 4}
    assert [items['相同来源'][key] for key in ('suggested_group', 'suggested_owner', 'source_ids')] == [
        'A组', '李四、张三', ['qa_a', 'a']]
    assert items['仅消息记录']['suggested_owner'] == '王五'
    assert items['已覆盖']['source_ids'] == ['covered']
    assert items['没有报告窗口']['source_ids'] == ['no_window']
    for question in ('来源冲突', '找不到来源', '已解决'):
        assert items[question]['source_ids'] == []
        assert items[question]['suggested_group'] == '旧猜测组'
        assert items[question]['suggested_owner'] == '旧猜测人'
    pinned = next(it for it in data['items'] if it['source_ids'] == ['verified'])
    assert pinned['suggested_group'] == '旧猜测组'
    assert audit.backfill_audit_ownership() == 0
    assert audit.workbench_audit_page(status='all') == data
    gap = next(gap for gap in audit.list_open_gaps() if gap.get('source_ids') == ['qa_a', 'a'])
    assert gap['suggested_owner'] == '李四、张三' and gap['group'] == 'A组'
    for fmt in ('csv', 'md'):
        text, _, _ = audit.export_report(fmt=fmt, group='A组')
        assert all(value in text for value in ('归属组', '提问人', '李四、张三', '相同来源'))
        assert '旧猜测组' not in text


def test_workbench_ownership_badges_render_and_dedupe_voter():
    html = Path(server.__file__).with_name('workbench.html').read_text(encoding='utf-8')
    script = html.split('<script>', 1)[1].split('</script>', 1)[0]
    harness = r'''
    const assert = require('node:assert/strict');
    const node = () => ({children: [], querySelector: () => ({}), appendChild(el) { this.children.push(el); }});
    const nodes = {};
    global.document = {createElement: node, createDocumentFragment: node,
        getElementById: id => nodes[id] ??= node()};
    const prefix = SCRIPT.split("Array.prototype.forEach.call(document.querySelectorAll('.main-tab')").slice(0,-1).join("Array.prototype.forEach.call(document.querySelectorAll('.main-tab')");
    eval(prefix + `renderGroupPills = renderPager = syncFeedbackExportLinks = attachLazyActions = () => {};
        global.renderFeedback = renderFeedbackPage; global.renderAudit = renderAuditPage; })();`);
    renderFeedback({items: [
        {asker: '张三', group: 'A组', feedback_user: '李四'},
        {asker: '王五', feedback_user: '王五'},
    ]});
    const [down, same] = nodes['fb-list'].children[0].children.map(el => el.innerHTML);
    assert.match(down, /归属组：A组/);
    assert.match(down, /提问人：张三/);
    assert.match(down, /点踩人：李四/);
    assert.match(same, /归属组：未分组/);
    assert.match(same, /提问人：王五/);
    assert.doesNotMatch(same, /点踩人：/);
    renderAudit({items: [{suggested_owner: '张三、李四'}]});
    const audit = nodes['audit-list'].children[0].children[0].innerHTML;
    assert.match(audit, /归属组：未分组/);
    assert.match(audit, /提问人：张三、李四/);
    assert.doesNotMatch(audit, /建议对接/);
    '''
    subprocess.run(['node', '-'], input='const SCRIPT = ' + json.dumps(script) + ';\n' + harness,
                   encoding='utf-8', timeout=10, check=True)


def test_workbench_coverage_click():
    html = Path(server.__file__).with_name('workbench.html').read_text(encoding='utf-8')
    script = html.split('<script>', 1)[1].split('</script>', 1)[0]
    # Exercise the real click handlers without a network or browser dependency.
    harness = r'''
    const assert = require('node:assert/strict');
    let click, requests = [], refreshed = 0;
    global.document = {createElement: () => ({querySelector: () => ({
        addEventListener(event, fn) { assert.equal(event, 'click'); click = fn; }
    })})};
    global.fetch = async (url, options) => {
        assert.equal(url, 'api/workbench/coverage/reopen');
        assert.equal(options.method, 'POST');
        requests.push(JSON.parse(options.body));
        return {ok: true, json: async () => ({ok: true})};
    };
    global.history = {replaceState() {}};
    new Function(SCRIPT);
    const prefix = SCRIPT.split("Array.prototype.forEach.call(document.querySelectorAll('.main-tab')").slice(0,-1).join("Array.prototype.forEach.call(document.querySelectorAll('.main-tab')");
    eval(prefix + `refreshCurrentView = () => { refreshed++; }; global.attach = attachCoverage; })();`);
    (async () => {
        for (const type of ['audit', 'feedback']) {
            let box;
            attach({appendChild(el) { box = el; }}, {id: 'down', item_id: 1, coverage_doc: '<doc>',
                coverage_answer: '<script>', coverage_reason: 'doc_update', coverage_elapsed_ms: 4200}, type);
            assert.match(box.innerHTML, /原因：文档更新/);
            assert.match(box.innerHTML, /4\.2s/);
            assert.match(box.innerHTML, /&lt;script&gt;/);
            click();
            await new Promise(resolve => setImmediate(resolve));
            assert.deepEqual(requests.at(-1), {item_type: type, item_id: type === 'audit' ? 1 : 'down'});
        }
        assert.equal(refreshed, 2);
    })().catch(err => {console.error(err); process.exitCode = 1;});
    '''
    subprocess.run(['node', '-'], input='const SCRIPT = ' + json.dumps(script) + ';\n' + harness,
                   encoding='utf-8', timeout=10, check=True)


def test_async_upload_overwrite_and_review_publish(tmp_path, monkeypatch):
    (tmp_path / 'groups.json').write_text('["SDK组"]', encoding='utf-8')
    kb = server.KnowledgeBase(tmp_path, require_review=False)
    monkeypatch.setattr(kb, '_git_commit', lambda *args, **kwargs: None)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    batches = []
    def scan(paths):
        batches.append(paths)
        started.set()
        if len(batches) == 1:
            release.wait(5)
        else:
            finished.set()
    def upload(name, text):
        content = base64.b64encode(('# 充值\n' + text).encode()).decode()
        return kb.upload({'uploader': 'user', 'group': 'SDK组', 'owner': 'user',
                          'files': [{'name': name, 'content': content}]})['files'][0]
    queue = kb.coverage_queue = gc.CoverageQueue(kb, None)
    monkeypatch.setattr(queue, 'scan', scan)
    try:
        assert upload('网页充值.md', ANSWER)['status'] == 'added'
        assert started.wait(1) and queue.worker.daemon
        assert upload('网页充值.md', '黄金改为赠送 3%')['status'] == 'updated'
        assert upload('网页充值.md', '黄金改为赠送 4%')['status'] == 'updated'
        kb.require_review = True
        held = upload('审核.md', '其他补充说明')
        assert held['status'] == 'held' and queue.pending == {DOC}
        assert kb.apply_decision({'id': held['review_id'], 'action': 'approve'})[0]
        assert batches == [{DOC}]
        release.set()
        assert finished.wait(2) and batches[1] == {DOC, 'SDK组/审核.md'}
    finally:
        release.set()
        queue.close()
        queue.worker.join(timeout=2)
