"""Thin ASGI, store and message-processing contracts, with independent defect probes."""
import asyncio
import base64
from collections import Counter
import csv
from datetime import datetime
import io
import json
import re
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from src.access_auth import AccessDenied
from src.admin_app import create_admin_app
from src.config import describe_gateway_ai
from src.execution_report import ExecutionReportStore
from src.muliu_executor import MuliuExecutionResult, MuliuStepResult
from src.muliu_plan import MuliuPlan, MuliuPlanKind, parse_plan
from src.muliu_planner import MuliuPlanGenerationError
from src.ops_config_drafts import OpsConfigDraftStore
from src.qa_library import QaStore
from src.team_kb_audit import AuditError, TeamKbAuditStore
from src.team_kb_questions import TeamKbQuestionStore
from src.team_kb_reviews import TeamKbReviewStore, parse_review_item
from tools.team_kb.server import KnowledgeBase
from .support import (CATALOG, ENV, SCRIPT, SECRET, TOKEN, UNKNOWN, Fixture,
                      initialized, plan_json, race)

GUARD = 'src/admin_app.py:101-133'
CACHE = 'src/admin_app.py:135-140 src/ops_config_admin.py:41-80'
MODELS = 'src/admin_app.py:568-574 src/config.py:944-1015'
COUNTS = 'src/team_kb_audit.py:1831-1927'
REVIEW = 'src/team_kb_audit.py:1225-1301 src/team_kb_audit.py:1329-1380'
ROUTE = 'src/message_worker.py:225-263 src/message_worker.py:442-483'
DELIVERY = 'src/message_worker.py:849-894 src/message_worker.py:1189-1212'
BLOCKED = 'src/message_worker.py:317-318 src/message_worker.py:1877-1893'
DRAFT = '/api/ops-config/draft'
OWNER = 'editor@example.test'
PROXY = {'x-admin-proxy': 'cloudflare-access'}
CSRF = {'x-admin-request': '1'}
AUTH = {**PROXY, 'cf-access-jwt-assertion': TOKEN}
HEADERS = {**AUTH, **CSRF}


class Identity:
    async def verify(self, token):
        if token == TOKEN:
            return {'email': OWNER, 'sub': 'owner'}
        if token == 'viewer':
            return {'email': 'viewer@example.test', 'sub': 'viewer'}
        raise AccessDenied('fixture identity unavailable')


def admin(root):
    report = initialized(ExecutionReportStore, root)
    drafts = OpsConfigDraftStore(root / 'jobs.sqlite3', ENV, CATALOG)
    drafts.initialize()
    path = root / 'gateway.json'
    path.write_text(json.dumps({'ai': {'models': [{'provider': 'openai_compatible', 'model': 'd4-model',
        'base_url': 'https://offline.invalid', 'api_key': SECRET}]}, 'runtime': {'worker_token': TOKEN}}), encoding='utf-8')
    app = create_admin_app(report, access_verifier=Identity(), ops_config_drafts=drafts,
        ops_config_editor_email=OWNER, gateway_ai=SimpleNamespace(get=lambda: describe_gateway_ai(path)))
    draft = drafts.state()['draft']
    payload = {'base_revision': draft['revision'], 'reason': 'catalog', 'environment': draft['environment'],
               'catalog': {**draft['catalog'], 'guide': 'D4 revision'}}
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                               base_url='http://127.0.0.1', trust_env=False)
    return client, drafts, payload, report


def exposure(response):
    return [name for name, marker in [('secret', SECRET), ('token', TOKEN), ('traceback', 'Traceback (most recent call last)')]
            if marker in response.text]


def no_store(response):
    return 'no-store' in {v.strip().lower() for v in response.headers.get('cache-control', '').split(',')}


async def admin_app_redlines(root, checks):
    client, drafts, payload, report = admin(root)
    responses = []
    async with client:
        def state():
            data = drafts.state()
            return data['draft']['revision'], len(data['history']), report.read_success_mode()

        initial = state()
        for label, headers in [('unauthenticated', {**PROXY, **CSRF}), ('csrf', AUTH),
                               ('unverified', {**HEADERS, 'cf-access-jwt-assertion': 'invalid'})]:
            for action, url, data in [('draft', DRAFT, payload),
                    ('mode', '/api/settings/read-success-mode', {'mode': 'template'})]:
                response = await client.put(url, headers=headers, json=data)
                responses.append(response)
                checks.check('admin-' + label + '-' + action, f'{label} {action} write rejected without mutation',
                    [True, True], [response.status_code in (401, 403), state() == initial], GUARD,
                    'Check proxy identity and CSRF before dispatching writes.')
        good = await client.put(DRAFT, headers=HEADERS, json=payload)
        mode = await client.put('/api/settings/read-success-mode', headers=HEADERS, json={'mode': 'template'})
        responses.extend([good, mode])
        checks.check('admin-positive', 'authorized controls exercise both real writes', [True] * 4,
            [good.is_success, mode.is_success, state()[0] > initial[0], state()[2] == 'template' != initial[2]],
            GUARD + ' src/ops_config_admin.py:123-132', 'Check valid input and authenticated write path.')
        for label, url in [('state', '/api/ops-config'), ('page', '/ops-config')]:
            res = await client.get(url, headers=AUTH)
            responses.append(res)
            checks.check('admin-private-' + label, 'sensitive ' + label + ' is not cached', [True, True],
                         [res.is_success, no_store(res)], CACHE, 'Send Cache-Control no-store for sensitive content.')
        errors = [await client.post('/api/ops-config/simulate', headers=h, json={'text': ''})
                  for h in (AUTH, HEADERS)]
        responses.extend(errors)
        checks.check('admin-private-errors', 'simulation errors are non-cacheable', True,
            all(400 <= r.status_code < 500 and no_store(r) for r in errors), CACHE,
            'Keep no-store on validation and access errors.')
        models = await client.get('/api/gateway/models', headers=AUTH)
        responses.append(models)
        checks.check('admin-sanitized', 'gateway metadata is usable and all responses redact credentials and traceback',
            [True, []], [models.is_success and 'd4-model' in models.text,
                         sorted({r.request.url.path + ':' + key for r in responses for key in exposure(r)})],
            MODELS, 'Return public model metadata only and sanitize all error responses.')


async def editor_policy(root, checks):
    client, drafts, payload, _ = admin(root)
    async with client:
        res = await client.put(DRAFT, headers={**HEADERS, 'cf-access-jwt-assertion': 'viewer'}, json=payload)
        revision = drafts.state()['draft']['revision']
    checks.check('probe-editor-policy', 'only configured editor may write an operations draft',
        {'denied': True, 'revision_delta': 0, 'exposure': []},
        {'denied': res.status_code in (401, 403), 'revision_delta': revision - payload['base_revision'],
         'exposure': exposure(res)}, GUARD + ' src/ops_config_admin.py:27-29 src/ops_config_admin.py:123-132',
        'Align the shared-admin policy with the requested editor-only write contract.',
        steps=['Set editor email on the synthetic ASGI app.', 'PUT a valid first draft with verified viewer and CSRF.',
               'Compare HTTP denial and public draft revision.'])


async def model_cache(root, checks):
    client, _, _, _ = admin(root)
    async with client:
        res = await client.get('/api/gateway/models', headers=AUTH)
    checks.check('probe-model-cache', 'gateway model metadata must be non-cacheable', [True, True, []],
        [res.is_success, no_store(res), exposure(res)], MODELS, 'Set no-store on the model metadata response.',
        steps=['Load synthetic model metadata.', 'GET /api/gateway/models as the fixture editor.', 'Inspect Cache-Control.'])


STAMP = 1735787040
ANSWER = 'D4-original-conclusion'
AUTHOR = 'D4-author'
QUESTIONS = {f'D4-question-{i:02}': ('系统组' if i % 2 else '赛季组') for i in range(9)}
Q = list(QUESTIONS)


def seed(root):
    qa = initialized(QaStore, root)
    audit = initialized(TeamKbAuditStore, root)
    audit.save_report({'report_id': 'D4', 'items': [{'question': q, 'suggested_group': group}
                       for q, group in QUESTIONS.items()]}, now=STAMP)
    ids = {row['question']: row['item_id'] for row in audit.workbench_audit_page(status='all')['items']}
    return audit, qa, ids


def archive(audit, qa, item):
    return audit.confirm_item(item, mode='text_archive', qa_store=qa, answer=ANSWER, operator=AUTHOR, now=STAMP)


def count_diffs(audit, states):
    """Compute each projection from independent fixture identities, including dismissed rows."""
    differences = {}
    summary = Counter(states.values())
    summary['active'] = len(states) - summary['dismissed']
    for status in ('all', 'open', 'reviewing', 'covered', 'resolved', 'dismissed'):
        wanted = {q: s for q, s in states.items() if (s != 'dismissed' if status == 'all' else s == status)}
        groups = Counter(QUESTIONS[q] for q in wanted)
        view = audit.workbench_audit_page(status=status)
        for k in ('open', 'reviewing', 'covered', 'resolved', 'dismissed', 'active'):
            if view['summary_counts'].get(k) != summary[k]:
                differences[status + '.' + k] = [summary[k], view['summary_counts'].get(k)]
        expected = {'total': len(wanted), 'total_status': len(wanted), 'valid_total': summary['active'],
                    'open_count': summary['open'], 'covered_count': summary['covered'], 'group_counts': dict(groups)}
        for k, value in expected.items():
            if view.get(k) != value:
                differences[status + '.' + k] = [value, view.get(k)]
        rows = sorted([item['question'], item['status']] for item in view['items'])
        targets = sorted([q, s] for q, s in wanted.items())
        if rows != targets:
            differences[status + '.items'] = [targets, rows]
        for group in set(QUESTIONS.values()):
            filtered = audit.workbench_audit_page(status=status, group=group)
            actual = [filtered['total'], sorted(i['question'] for i in filtered['items'])]
            target = [groups[group], sorted(q for q in wanted if QUESTIONS[q] == group)]
            if actual != target:
                differences[status + '.' + group] = [target, actual]
    return differences


def export_fields(audit, fmt):
    content, _, _ = audit.export_resolved(fmt=fmt, now=STAMP)
    rows = [' '.join(row) for row in csv.reader(io.StringIO(content))] if fmt == 'csv' else content.splitlines()
    row = next((r for r in rows if Q[0] in r), '')
    stamp = datetime.fromtimestamp(STAMP)
    digits = re.sub(r'\D', '', row)
    return [Q[0] in row, AUTHOR in row, stamp.strftime('%Y%m%d%H%M') in digits or str(STAMP) in row, ANSWER in row]


async def team_kb_audit_redlines(root, checks):
    audit, qa, ids = seed(root)
    reviews = initialized(TeamKbReviewStore, root)
    states = dict.fromkeys(Q, 'open')

    def conserved(stage):
        checks.check('audit-' + stage, 'item, status and group totals after ' + stage, {}, count_diffs(audit, states),
                     COUNTS + ' ' + REVIEW, 'Reconcile filtered rows, grouped counts and active totals with the action.')

    conserved('initial')
    archive(audit, qa, ids[Q[0]])
    states[Q[0]] = 'resolved'
    conserved('text')
    (root / 'cases' / '系统组').mkdir(parents=True)
    kb = KnowledgeBase(root, backup_root=root / 'backups')

    def upload(index, enabled):
        reviews.set_require_review(enabled)
        kb.require_review = reviews.get_require_review()
        body = base64.b64encode(f'# D4 document {index}\n\nD4 content {index}'.encode()).decode()
        file = kb.upload({'uploader': 'tester', 'owner': 'tester', 'group': '系统组',
                          'files': [{'name': f'D4-{index}.md', 'content': body}]})['files'][0]
        rid = file.get('review_id', '')
        item = audit.confirm_item(ids[Q[index]], mode='upload_review', review_id=rid,
                                  doc_path=file['path'], operator=AUTHOR, now=STAMP)
        return rid, item, file['path']

    # KnowledgeBase invokes a local git command on successful writes. Keep git out of the fixture.
    with patch('subprocess.run', side_effect=FileNotFoundError('offline')):
        first, a, _ = upload(1, True)
        second, b, _ = upload(3, True)
        reviews.report([parse_review_item(item) for item in kb.unreported()])
        states[Q[1]] = states[Q[3]] = 'reviewing'
        checks.check('audit-review-on', 'two held uploads have distinct pending reviews', [True, 2],
            [bool(first and second and first != second and a['review_id'] == first and b['review_id'] == second),
             reviews.count_pending()], REVIEW + ' src/team_kb_reviews.py:211-229', 'Link pending uploads to their own item.')
        conserved('review-submit')
        for rid, index, action, status in [(first, 1, 'approve', 'resolved'), (second, 3, 'reject', 'open')]:
            reviews.decide(rid, action, operator='reviewer')
            decision, = reviews.decisions_to_apply()
            ok, message = kb.apply_decision(decision)
            reviews.mark_applied(rid, ok=ok, message=message)
            audit.on_review_applied(rid, action=action, ok=ok, now=STAMP)
            states[Q[index]] = status
            conserved(action)
        replay = audit.on_review_applied(first, action='approve', ok=True, now=STAMP)
        reopened = next(x for x in audit.workbench_audit_page()['items'] if x['question'] == Q[3])
        checks.check('audit-review-replay', 'replay is inert and rejected item is unlocked', [0, False, 2],
            [replay, bool(reopened['review_id']), audit.workbench_resolved_page()['total']], REVIEW,
            'Consume the review once and release rejected links.')
        direct, item, path = upload(5, False)
        checks.check('audit-review-off', 'routine direct upload resolves without a pending review',
            ['resolved', False, 0, True], [item['status'], bool(direct or item['review_id']), reviews.count_pending(),
            (root / 'cases' / path).is_file()], REVIEW, 'Do not retain a review lock on direct uploads.')
        states[Q[5]] = 'resolved'
        conserved('direct')
    audit.confirm_item(ids[Q[4]], mode='dismiss', operator=AUTHOR)
    states[Q[4]] = 'dismissed'
    conserved('dismiss')
    pages = [audit.workbench_audit_page(status='all', page_size=2, page=p) for p in range(1, 6)]
    checks.check('audit-pagination', 'each active question appears once across pages',
        sorted(q for q, status in states.items() if status != 'dismissed'),
        sorted(item['question'] for page in pages for item in page['items']), COUNTS,
        'Paginate the same active population using deterministic tie breaking.')
    checks.check('audit-csv', 'CSV preserves question, author, time and original answer in one row', [True] * 4,
        export_fields(audit, 'csv'), 'src/team_kb_audit.py:2246-2263', 'Export the stored answer with its source metadata.')
    checks.check('audit-md-metadata', 'Markdown preserves question, author and time together', [True] * 3,
        export_fields(audit, 'md')[:3], 'src/team_kb_audit.py:2227-2245', 'Keep the source metadata on the question row.')
    checks.check('audit-export-readonly', 'export leaves three resolved sources and one text archive', [3, 1, {}],
        [audit.workbench_resolved_page()['total'], sum(qa.count_archive().values()), count_diffs(audit, states)],
        COUNTS + ' src/team_kb_audit.py:2187-2263', 'Keep export read-only and log each source once.')


async def markdown_answer(root, checks):
    audit, qa, ids = seed(root)
    archive(audit, qa, ids[Q[0]])
    checks.check('probe-md-answer', 'Markdown preserves the original conclusion alongside its question',
        [True] * 4, export_fields(audit, 'md'), 'src/team_kb_audit.py:2227-2245',
        'Include answer_summary in Markdown with safe table escaping.',
        steps=['Archive one distinct answer.', 'Export resolved entries as Markdown.',
               'Check question, author, time and original answer on the same row.'])


async def duplicate_archive(root, checks):
    audit, qa, ids = seed(root)

    def submit(_):
        try:
            archive(audit, qa, ids[Q[0]])
        except AuditError:
            pass  # Explicit duplicate rejection is permitted. Count durable effects below.

    race(2, submit)
    checks.check('probe-audit-duplicate', 'concurrent identical text submissions archive a source once',
        {'archives': 1, 'resolved': 1}, {'archives': sum(qa.count_archive().values()),
        'resolved': audit.workbench_resolved_page()['total']},
        'src/team_kb_audit.py:1242-1299 src/qa_library.py:431-468',
        'Make same-source confirmation idempotent before adding archive history.',
        steps=['Create one open audit question.', 'Synchronize two identical text confirmations at a barrier.',
               'Compare all archive writes, including retired rows, to resolved sources.'])


class Feishu:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send(self, kind, mid, content):
        self.sent.append((kind, mid, bool(content)))
        if self.fail:
            raise OSError('offline delivery failure')
        return 'card-' + mid

    async def reply_text(self, mid, text):
        return await self.send('text', mid, text)

    async def reply_card(self, mid, card):
        return await self.send('card', mid, card)

    async def update_card(self, mid, card):
        return await self.send('update', mid, card)


async def message_worker_redlines(root, checks):
    f = Fixture(root)
    report = initialized(ExecutionReportStore, root)
    questions = initialized(TeamKbQuestionStore, root)
    report.set_message_routing_groups({'oc_wiki': 'wiki', 'oc_ops': 'operations'})
    report.set_message_routing_mode('wiki_group')
    feishu = Feishu()
    planned = []

    async def plan(text):
        planned.append(text)
        return parse_plan(plan_json('2003'))

    processor = f.processor(feishu, operation_planner=SimpleNamespace(create_plan=plan),
                            report_store=report, team_kb_questions=questions)
    try:
        for chat in ('oc_wiki', 'oc_ops'):
            f.store.create_if_new(chat, chat, chat, 'user', '查询 2003 服', chat_type='group')
            await processor.process_one(chat)
            if chat == 'oc_wiki':
                checks.check('worker-wiki', 'wiki operation-like query reaches KB only', ['done', True, 0, True],
                    [f.store.get(chat).status, questions.get(chat) is not None, len(planned),
                     f.store.claim_next_worker_job('worker') is None], ROUTE, 'Route wiki groups before planning.')
        checks.check('worker-ops', 'same text in ops requires confirmation and no KB submission',
            ['awaiting_confirmation', True, 1, True], [f.store.get('oc_ops').status, questions.get('oc_ops') is None,
             len(planned), f.store.claim_next_worker_job('worker') is None], ROUTE, 'Keep ops behind confirmation.')
        for chat in ('oc_wiki', 'oc_ops'):
            mid = 'pending-' + chat
            f.store.create_if_new(mid, mid, chat, 'user', 'query', chat_type='group')
            f.store.mark_awaiting_confirmation(mid, plan_json('2003'), 'card', 'ABC123', 'card', 'cn')
            await processor.process_card_action(action='confirm_operation', request_message_id=mid,
                confirmation_message_id='card', chat_id=chat, user_id='user', confirmation_token='ABC123')
        lease = f.store.claim_next_worker_job('worker')
        checks.check('worker-wiki-card', 'only operations-group confirmation can dispatch work',
            ['pending-oc_ops', 'awaiting_confirmation'], [lease.message_id if lease else None,
             f.store.get('pending-oc_wiki').status], ROUTE, 'Apply group routing to existing confirmation cards too.')
    finally:
        await processor.stop()


async def delivery(root, checks):
    f = Fixture(root)
    store = f.store
    feishu = Feishu(fail=True)
    processor = f.processor(feishu)
    try:
        for status in ('done', 'failed', UNKNOWN):
            for kind in ('card', 'text'):
                mid = status + '-' + kind
                store.create_if_new(mid, mid, 'chat', 'user', 'query', chat_type='group')
                store.mark_awaiting_confirmation(mid, plan_json('2003'), 'card', 'ABC123', kind, 'cn')
                if kind == 'card':
                    store.claim_card_confirmation(mid, 'card', 'chat', 'user', 'ABC123', 60)
                else:
                    store.claim_confirmation('chat', 'ABC123', 60)
                store.queue_for_worker(mid)
                store.claim_next_worker_job('worker')
                reason = '' if status == 'done' else 'D4-reason'
                terminal = store.complete_worker_job(mid, 'worker', status=status, error=reason)
                result = MuliuExecutionResult('query', [] if status == UNKNOWN else [
                    MuliuStepResult(1, 'query', SCRIPT, ['2003'], status == 'done', 'log')],
                    failed_step_number=1 if status == 'failed' else None,
                    failure_reason=reason if status == 'failed' else '', result_unknown_reason=reason if status == UNKNOWN else '')
                feishu.sent.clear()
                await processor.present_execution_result(terminal, result, mid)
                after = store.get(mid)
                target = ('update', 'card', True) if kind == 'card' else ('text', mid, True)
                checks.check('worker-' + mid, f'{kind} failure preserves {status} and error', [True, status, reason, True],
                    [target in feishu.sent, after.status, after.last_error, store.claim_next_worker_job('other') is None],
                    DELIVERY, 'Keep durable execution state independent of delivery errors.')
    finally:
        await processor.stop()


async def blocked(root, checks):
    f = Fixture(root)
    for error in (TimeoutError, RuntimeError):
        feishu = Feishu()
        label = error.__name__

        guidance_calls = []

        async def guidance(*args, **kwargs):
            guidance_calls.append(label)
            raise error('synthetic guidance fault')

        async def plan(text):
            if text == 'blocked':
                return MuliuPlan('unavailable', [], MuliuPlanKind.REJECT)
            if text == 'planning-error':
                # The current processor uses deterministic blocked replies. Exercise a live
                # error path as well, with the same fault wrapped at the planner boundary.
                raise MuliuPlanGenerationError(label, raw_responses=(), validation_errors=(label,),
                                               repair_attempts=0) from error('synthetic planner fault')
            return parse_plan(plan_json('2003'))

        processor = f.processor(feishu, operation_planner=SimpleNamespace(create_plan=plan),
            blocked_guidance_ai_client=SimpleNamespace(generate=guidance), blocked_guidance_timeout_seconds=0.01)
        try:
            for chat in ('blocked', 'planning-error', 'next'):
                mid = label + chat
                f.store.create_if_new(mid, mid, chat, 'user', chat, chat_type='group')
                await asyncio.wait_for(processor.process_one(mid), 5)
            checks.check('worker-fallback-' + label, 'blocked fallback and other group progress with ' + label + ' guidance',
                [True, True, 'awaiting_confirmation', True], [
                all(f.store.get(label + k).status == 'done' for k in ('blocked', 'planning-error')),
                all(any(mid == label + k and present for _, mid, present in feishu.sent)
                    for k in ('blocked', 'planning-error')),
                f.store.get(label + 'next').status, f.store.claim_next_worker_job('worker') is None],
                BLOCKED + ' src/message_worker.py:379-383',
                'Use a bounded fallback without dispatching blocked work or stopping other groups.')
            checks.results[-1]['guidance_fault_observed'] = bool(guidance_calls)
        finally:
            await processor.stop()
