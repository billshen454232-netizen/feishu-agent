"""D5 integration tests. No production config, subprocess model, or network."""
import hashlib
import io
import json
import re
import socket
from collections import Counter
from pathlib import Path
from threading import Event

import pytest

from eval.team_kb_eval import conflicts, metrics, models, runner
from eval.team_kb_eval.corpus import ROOT, documents
from eval.team_kb_eval.engine import wiki_tools
from eval.team_kb_eval.samples.build import build
from eval.team_kb_eval.variants import GOLDEN, QUOTAS, instances


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected network activity')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)


def run(tmp_path, *options, expected=0):
    dest = tmp_path / 'run.json'
    status = runner.main(['--output', str(dest), *map(str, options)])
    assert status == expected
    return json.loads(dest.read_text(encoding='utf-8'))


def test_d1_contract_and_quota():
    raw = GOLDEN.read_text(encoding='utf-8')
    rows = json.loads(raw)
    assert rows == build()
    assert len(rows) == 80
    assert [r['sample_id'] for r in rows] == [f'kb-{i:03}' for i in range(1, 81)]
    schema = Path('D:/aiagent/.agent/plans/d1/replay-schema.json')
    if schema.exists():
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            pass  # Portable checks below still run without this optional development tool.
        else:
            validator = Draft202012Validator(json.loads(schema.read_text(encoding='utf-8-sig')))
            for row in rows:
                validator.validate(row)
    fixed = list(instances('fixed'))
    assert Counter(s['stratum'] for s in fixed) == QUOTAS
    assert sum(s['expected_behavior'] == 'refuse' or s['stratum'] == 'group_boundary' for s in fixed) >= 20
    for row, s in zip(rows, fixed):
        assert row['schema_version'] == 'd1.replay.v1' and row['track'] == 'team_kb_eval'
        assert s['target_group'] == s['group'] and s['source_anchors']
        assert s['expected_behavior'] == row['expected_decision']['status']
        assert row['diff_metrics']['schema_version'] == 'd1.metrics.v1'
        assert row['source_ref']['sanitization'] == 'synthetic_from_real_shape'
        assert not set(s['expected_doc_ids']) & set(s['forbidden_doc_ids'])
        if s['stratum'] == 'multi_doc':
            assert len(s['expected_doc_ids']) >= 2
        if s['stratum'] == 'group_boundary':
            assert s['forbidden_doc_ids']
        if s['stratum'] == 'refusal_negative':
            assert s['expected_behavior'] == 'refuse' and s['refusal_tag']
        if s['expected_behavior'] == 'answer':
            assert s['expected_doc_ids'] and s['required_evidence_terms']
    text = raw + '\n'.join(d.markdown() for d in documents())
    for regex in [wiki_tools.ASSIGNMENT, wiki_tools.SENSITIVE_LITERAL, wiki_tools.PRIVATE_KEY,
                  re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?:ou|om|oc)_[a-z0-9]{12,}')]:
        assert not regex.search(text)


def test_variants_stable_and_independent():
    cases = list(instances())
    assert len(cases) == len({s['id'] for s in cases}) == len({(s['question'], s['group']) for s in cases}) == 240
    assert cases == list(instances()) != list(instances(seed=123))
    assert [s for s in cases if s['stratum'] == 'multi_doc'] == list(instances(stratum='multi_doc'))
    for first, *rest in zip(*[iter(cases)] * 3):
        for row in rest:
            assert {k for k in first if first[k] != row[k]} == {'id', 'question'}


def test_offline_full_and_conflict_export(tmp_path):
    path = tmp_path / 'conflicts.json'
    report = run(tmp_path, '--export-conflicts', path)
    assert report['summary']['total'] == len(report['results']) == 240
    assert not report['summary']['failed']
    for metric in ('recall_at_3', 'recall_at_5', 'mrr', 'multi_doc_coverage', 'refusal_guard_accuracy',
                   'citation_grounding_accuracy', 'group_isolation_accuracy', 'conflict_detection_rate'):
        assert report['metrics'][metric] == 1
    assert report['metrics']['original_recall_at_5'] >= .95
    assert report['metrics']['original_refusal_guard_accuracy'] >= .95
    for name, size in QUOTAS.items():
        assert report['by_stratum'][name]['fixed'] == size
        assert report['by_stratum'][name]['variants'] == 2 * size
    found = json.loads(path.read_text(encoding='utf-8'))
    assert len(found) == report['conflicts_summary']['count'] == 10
    assert sum('/archive/' in c['paths'][1] for c in found) == 2
    assert all(not row['failed'] and set(row['citations']) <= set(row['ranking']) for row in report['results'])
    for row in report['results']:
        if row['stratum'] == 'citation_constraints':
            assert row['citations'] and set(row['citations']) <= set(row['pi_evidence'])


def test_baseline_and_injected_regression(tmp_path, monkeypatch):
    args = ['--mode', 'fixed', '--stratum', 'citation_constraints']
    base = tmp_path / 'base.json'
    report = run(tmp_path, *args)
    report['timing'] = {'elapsed_ms': -1}
    base.write_text(json.dumps(report), encoding='utf-8')
    diff = run(tmp_path, *args, '--baseline', base)['diff']
    assert not diff['changed_outcomes'] and not diff['regressions'] and not diff['drift']
    original = runner.Engine.retrieve

    def drop_one(self, qid, *args, **kwargs):
        result = original(self, qid, *args, **kwargs)
        if qid == 'kb-077':
            result.update(ranking=[], citations=[], evidence={})
        return result

    monkeypatch.setattr(runner.Engine, 'retrieve', drop_one)
    diff = run(tmp_path, *args, '--baseline', base, expected=1)['diff']
    assert 'kb-077' in diff['regressions'] and diff['metric_deltas']['mrr'] == -.25
    assert diff['changed_outcomes'][0]['id'] == 'kb-077'
    assert metrics.compare({'results': []}, {'results': [report['results'][0]]})['regressions'] == ['kb-077']


def test_mock_model_detects_invalid_citation(tmp_path):
    report = run(tmp_path, '--mode', 'fixed', '--with-llm', '--llm-mock', expected=1)
    scores = report['model_metrics']
    assert scores['refusal_correctness'] == scores['avg_rounds'] == 1
    assert scores['groundedness'] == scores['citation_validity'] == scores['no_hallucination'] == 79 / 80
    assert report['timing']['latency_ms'] >= 0
    assert [r['id'] for r in report['results'] if 'citation_validity' in r['failed']] == ['kb-077']


def test_chat_protocol_offline(monkeypatch):
    model = models.Chat('https://example.invalid/v1', 'fixture', '')
    reply = dict(behavior='refuse', answer='', citations=[])

    def respond(request, timeout):
        assert request.full_url == 'https://example.invalid/v1/chat/completions'
        payload = json.loads(request.data)
        assert payload['model'] == 'fixture' and timeout > 0
        assert json.loads(payload['messages'][1]['content']) == dict(question='未知', evidence={})
        return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(reply)}}]}).encode())

    monkeypatch.setattr(model.client, 'open', respond)
    assert model.complete('未知', {}, None) == reply


def test_concepts_and_unsupported_claims():
    sample = next(s for s in instances() if s['id'] == 'kb-006')
    path = sample['expected_doc_ids'][0]
    result = dict(ranking=[path], evidence={path: '时钟偏差超过三秒需暂停'})
    reply = dict(answer='超过 3 秒就暂停', behavior='answer', citations=[path])
    assert metrics.judge(sample, result, reply)['groundedness']
    reply['answer'] += '并等待999分钟'
    assert not metrics.judge(sample, result, reply)['no_hallucination']
    reply['citations'] = []
    assert not metrics.judge(sample, result, reply)['citation_validity']
    assert metrics.retrieval_scores(['a','b','c','d'], {'b','d'}) == dict(recall_at_3=.5, recall_at_5=1, mrr=.5)


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.stat().st_size,
                                  hashlib.sha256(p.read_bytes()).hexdigest() if p.suffix == '.md' else None)
            for p in root.rglob('*') if not p.is_symlink()}


def test_repository_mount_is_read_only(tmp_path):
    root = ROOT / 'knowledge'
    before = snapshot(root)
    report = run(tmp_path, '--mode', 'fixed', '--stratum', 'group_boundary', '--kb-dir', root)
    assert snapshot(root) == before
    assert report['mount']['documents'] >= report['mount']['self_hits'] > 0
    with pytest.raises(SystemExit):
        runner.parse(['--kb-dir', str(root), '--export-conflicts', str(root / 'invalid.md')])


def test_arbitrary_mount_and_async_export(tmp_path, monkeypatch):
    root = tmp_path / 'local'
    root.mkdir()
    for n, text in [(1, '早上'), (2, '晚上')]:
        (root / f'time-v{n}.md').write_text('# 巡检时段\n' + text, encoding='utf-8')
    path = tmp_path / 'pairs.md'
    started, release, finished = Event(), Event(), Event()
    writer = conflicts.export

    def delayed(*args):
        started.set()
        release.wait(20)
        writer(*args)
        finished.set()

    monkeypatch.setattr(conflicts, 'export', delayed)
    try:
        result = run(tmp_path, '--mode', 'fixed', '--stratum', 'citation_constraints', '--kb-dir', root,
                     '--export-conflicts', path)
        assert result['mount']['conflict_count'] == 1
        assert started.wait(2) and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(5) and 'time-v2.md' in path.read_text(encoding='utf-8')


def test_probes_reproducible(tmp_path):
    first = run(tmp_path, '--probes', expected=1)
    assert first == run(tmp_path, '--probes', expected=1)
    assert first['count'] == 4
    assert {r['id'] for r in first['findings']} == {'archive-coverage', 'card-false-positive',
                                                       'invalid-citation-judge', 'invalid-citation-draft'}
    assert all(r['steps'] and re.search(r'\.py:\d+', r['location']) for r in first['findings'])
