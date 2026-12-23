"""Exercise the real fast path and isolate protocol failures without editing any baseline."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from eval.verify_all import runner


def cli(*args):
    p = subprocess.run([sys.executable, '-B', '-m', 'eval.verify_all', *args, '--format', 'json'],
                       cwd=runner.ROOT, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1'),
                       capture_output=True, timeout=120)
    result = json.loads(p.stdout)
    assert p.returncode == int(not result['overall_passed'])
    return p.returncode, result


def test_fast_and_output(tmp_path):
    path = tmp_path / 'report.json'
    code, r = cli('--fast', '--output', path)
    assert code == 0 and r['mode'] == 'fast' and not r['failed_items']
    assert list(r['suites']) == ['d3', 'd6']
    assert r['totals']['passed'] == r['totals']['total'] > 0 and not r['totals']['drift']
    assert not r['probes']['enabled'] and r['wiki_check'] is None
    raw = path.read_text(encoding='utf-8')
    assert json.loads(raw) == r
    assert all(key not in raw.lower() for key in ('api_key', 'app_secret', 'password', 'bearer ', 'worker_token'))


def test_independent_probes_warn_by_default():
    code, r = cli('--suites', 'd3,d6', '--with-probes')
    assert code == 0 and r['mode'] == 'custom' and not r['failed_items']
    assert r['probes']['active_probes'] == [*(f'contract-{n:03d}' for n in range(66, 71)),
                                            'repo_hygiene.pytest.tmp_test']
    assert not r['probes']['resolved_probes']
    assert all(s['exit_code'] == 1 for s in r['probes']['suites'].values())


def test_strict_probes():
    code, r = cli('--suites', 'd6', '--with-probes', '--fail-on-probes')
    assert code == 1 and r['suites']['d6']['ok']
    assert r['failed_items'][0]['id'] == 'repo_hygiene.pytest.tmp_test'
    assert r['failed_items'][0]['anchors'] == ['pytest.ini:1']


def test_wiki_local():
    plans = Path(os.environ.get('FEISHU_EVAL_PLANS_DIR', runner.DEFAULT_PLANS)).resolve()
    if not (plans.parent.parent / '.agent/wiki_check.py').is_file():
        pytest.skip('Wiki checker unavailable')
    code, r = cli('--suites', 'd3', '--wiki-check')
    w = r['wiki_check']
    assert code == 0 and w['ok'] and w['passed'] == w['total'] > 0
    assert set(w['pages'].values()) == {'OK'}


def test_wiki_unavailable(tmp_path):
    code, r = cli('--suites', 'd3', '--wiki-check', '--aiagent-dir', tmp_path)
    assert code == 1 and not r['wiki_check']['ok'] and r['failed_items'][0]['suite'] == 'wiki'


def valid_d3():
    return {'summary': {'total': 1, 'passed': 1, 'failed': 0},
            'diff': {k: [] for k in ('regressions', 'improvements', 'new_bypasses', 'new_crashes', 'changed_outcomes')}}


def stub(monkeypatch, tmp_path, *replies):
    plans = tmp_path / 'plans'
    baseline = plans / 'd3/d3-fuzz-baseline.json'
    baseline.parent.mkdir(parents=True)
    baseline.write_text('{}', encoding='utf-8')
    monkeypatch.setenv('FEISHU_EVAL_PLANS_DIR', str(plans))
    responses = iter(replies)

    def invoke(args):
        if '--baseline' in args:
            assert args[-1] == baseline
        code, payload = next(responses)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return subprocess.CompletedProcess(args, code, raw, b'synthetic-private-stderr')

    monkeypatch.setattr(runner, 'invoke', invoke)


@pytest.mark.parametrize('code, payload', [(1, valid_d3()), (0, b'{bad'), (0, b'\xff'), (0, {}),
                                          (0, {'summary': {'total': 0, 'passed': 0, 'failed': 0}})])
def test_fail_closed(monkeypatch, tmp_path, capsys, code, payload):
    stub(monkeypatch, tmp_path, (code, payload))
    assert runner.main(['--suites', 'd3', '--format', 'json']) == 1
    output = capsys.readouterr().out
    issue = json.loads(output)['failed_items'][0]
    assert issue['suite'] == 'd3' and issue['exit_code'] == code
    assert issue['location'] == 'eval/security_fuzz/runner.py' and 'synthetic-private' not in output


def test_drift_even_with_zero_exit_and_redaction(monkeypatch, tmp_path, capsys):
    item = dict(case_id='case-01', source_anchors=['src/file.py:42::method'], payload='synthetic-private-input')
    data = valid_d3()
    data['diff'].update(regressions=[item], changed_outcomes=[item])
    stub(monkeypatch, tmp_path, (0, data))
    path = tmp_path / 'redacted.json'
    assert runner.main(['--suites', 'd3', '--output', str(path)]) == 1
    raw = path.read_text(encoding='utf-8')
    assert 'synthetic-private' not in raw
    assert json.loads(raw)['totals']['drift'] == 1
    assert 'case-01 src/file.py:42' in capsys.readouterr().out


def test_resolved_probes(monkeypatch, tmp_path, capsys):
    stub(monkeypatch, tmp_path, (0, valid_d3()), (0, {'count': 0, 'real_findings': []}))
    assert runner.main(['--suites', 'd3', '--fail-on-probes', '--format', 'json']) == 0
    p = json.loads(capsys.readouterr().out)['probes']
    assert not p['active_probes'] and len(p['resolved_probes']) == 5


def test_probe_crash_does_not_resolve_findings(monkeypatch, tmp_path, capsys):
    stub(monkeypatch, tmp_path, (0, valid_d3()), (1, b'broken'))
    assert runner.main(['--suites', 'd3', '--with-probes', '--format', 'json']) == 1
    r = json.loads(capsys.readouterr().out)
    assert not r['probes']['resolved_probes'] and r['failed_items'][0]['kind'] == 'probe'


def test_non_ok_page_blocks_even_with_zero_exit(monkeypatch, tmp_path, capsys):
    stub(monkeypatch, tmp_path, (0, valid_d3()), (0, {'status': 'OK', 'results': [
        {'page_id': 'good', 'status': 'OK'}, {'page_id': 'old', 'status': 'STALE'}]}))
    assert runner.main(['--suites', 'd3', '--wiki-check', '--format', 'json']) == 1
    r = json.loads(capsys.readouterr().out)
    assert r['failed_items'][0]['id'] == 'old' and r['wiki_check']['passed'] == 1


def test_d6_reference_is_narrow_and_read_only(tmp_path):
    plans = Path(os.environ.get('FEISHU_EVAL_PLANS_DIR', runner.DEFAULT_PLANS))
    path = plans / 'd6/d6-drift-baseline.json'
    raw = path.read_bytes()
    reference = runner.d6_reference(path, tmp_path)
    before, after = json.loads(raw), json.loads(reference.read_bytes())
    assert path.read_bytes() == raw
    if reference != path:
        for actual, original in zip(after['checks'][:-2], before['checks'], strict=True):
            if actual['id'] in {f'folding_index_contract.{mode}.ownership' for mode in ('static', 'active', 'empty')}:
                for key in ('expected', 'actual'):
                    assert actual[key]['contracts'] == original[key]['contracts'] + 5
                    actual[key]['contracts'] -= 5
            assert actual == original
        assert [row['id'] for row in after['checks'][-2:]] == ['repo_hygiene.verify_all.entry',
                                                               'repo_hygiene.verify_all.credentials']
        assert after['summary']['passed'] == before['summary']['passed'] + 2
    changed = tmp_path / 'different.json'
    before['checks'][0]['passed'] = False
    changed.write_text(json.dumps(before), encoding='utf-8')
    assert runner.d6_reference(changed, tmp_path / 'scratch') == changed
