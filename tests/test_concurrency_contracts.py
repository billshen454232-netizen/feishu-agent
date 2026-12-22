"""D4 integration tests. No production configuration or network fixtures."""
import ast
import copy
import json
from pathlib import Path

import httpx
import pytest

from eval.concurrency_contracts import monolith_contracts as mono, runner
from eval.concurrency_contracts.support import SECRET, TOKEN


@pytest.fixture(scope='module')
def report():
    return runner.run(rounds=3)


def test_three_rounds_and_public_redlines(report):
    assert [r for r in report['results'] if not r['passed']] == []
    assert set(report['by_suite']) == {'concurrency', 'admin_app', 'team_kb_audit', 'message_worker'}
    ids = report['invariants_checked']
    assert len(ids) == len(set(ids)) == report['summary']['total']
    assert {'dual_region_lease_race', 'idempotency_and_confirm_race',
            'lease_loss_expiry_and_late_report', 'lane_fairness_isolation_and_drain'} <= set(ids)
    for row in report['results']:
        assert row['runs'] == (3 if row['suite'] == 'concurrency' else 1)
        assert row['source_anchors'] and row['ai_fix_hint'] and row['invariant']
    for name, minimum in [('admin_app', 10), ('team_kb_audit', 10), ('message_worker', 8)]:
        assert report['by_suite'][name]['passed'] >= minimum
    assert SECRET not in json.dumps(report) and TOKEN not in json.dumps(report)


def test_public_boundaries_only():
    for path in Path(runner.__file__).parent.glob('*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert not node.attr.startswith('_') or node.attr == '__name__', (path, node.lineno)
                assert node.attr not in {'execute', 'executemany', 'executescript'}, (path, node.lineno)
            if isinstance(node, ast.ImportFrom):
                assert not any(a.name.startswith('_') for a in node.names), (path, node.lineno)
            if isinstance(node, ast.Call) and len(node.args) >= 2:
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', '')
                field = node.args[1]
                if name in {'getattr', 'setattr', 'object'} and isinstance(field, ast.Constant):
                    assert not str(field.value).startswith('_'), (path, node.lineno)


@pytest.mark.parametrize('marker', [SECRET, TOKEN, 'Traceback (most recent call last):'])
def test_response_guard_detects_injected_leak(marker):
    assert mono.exposure(httpx.Response(400, text=marker))
    assert not mono.exposure(httpx.Response(200, json={'status': 'redacted'}))


def test_real_asgi_guard_reports_failed_case_without_echoing_sentinel(monkeypatch):
    monkeypatch.setattr(mono, 'describe_gateway_ai', lambda path: {'model': 'd4-model', 'leak': SECRET})
    report = runner.run('admin_app')
    assert [r['case_id'] for r in report['results'] if not r['passed']] == ['admin-sanitized']
    assert SECRET not in json.dumps(report)


def test_cli_diff_and_nonzero_exit(report, tmp_path, capsys, monkeypatch):
    baseline = tmp_path / 'base.json'
    output = tmp_path / 'result.json'
    baseline.write_text(json.dumps(report), encoding='utf-8')
    current = copy.deepcopy(report)
    monkeypatch.setattr(runner, 'run', lambda *args: current)
    args = ['--baseline', str(baseline), '--output', str(output)]
    current['timing']['elapsed_ms'] += 1
    assert runner.main(args) == 0
    assert not any(json.loads(capsys.readouterr().out)['diff'].values())
    bad = next(r for r in current['results'] if r['case_id'] == 'late-report')
    bad.update(passed=False, actual='unexpected acceptance', failed_rounds=[2])
    assert runner.main(args) == 1
    change = json.loads(output.read_text(encoding='utf-8'))['diff']
    assert change['regressions'] == [bad]
    assert [c['case_id'] for c in change['changed_outcomes']] == ['late-report']
    assert not change['improvements'] and not change['new_failures']
    assert runner.compare(current, report)['improvements'][0]['case_id'] == 'late-report'
    assert runner.compare({'results': []}, current)['new_failures'] == [bad]
    current = copy.deepcopy(report)
    current['results'][0]['invariant'] += ' changed'
    assert runner.main(args) == 1
    current = copy.deepcopy(report)
    current['results'].pop()
    assert runner.main(args) == 1


def test_probes_reproduce_and_fail_closed(capsys):
    outcomes = []
    for _ in range(2):
        code = runner.main(['--probes', '--rounds', '3'])
        result = json.loads(capsys.readouterr().out)
        assert result['count'] == sum(not r['passed'] for r in result['results'])
        assert code == int(result['count'] > 0)
        assert {r['case_id'] for r in result['results']} == {
            'probe-editor-policy', 'probe-model-cache', 'probe-md-answer', 'probe-audit-duplicate'}
        for row in result['results']:
            assert row['reproduce'] and row['source_anchors']
            assert row['passed'] == (row['actual'] == row['expected'])
            assert len(row['failed_rounds']) == (0 if row['passed'] else row['runs'])
        outcomes.append(result['results'])
    assert outcomes[0] == outcomes[1]
    assert runner.main(['--probes', '--suite', 'concurrency']) == 0
    assert json.loads(capsys.readouterr().out)['count'] == 0
