"""Offline gates for the operations replay corpus."""
import importlib
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path

import pytest

from eval.failure_replayer import runner
from eval.failure_replayer.schema import (QUOTAS, UNKNOWN, flags, load_samples,
                                          validate_report, validate_sample)
from eval.failure_replayer.variants import equivalent, generate


@pytest.fixture(scope='module')
def fixed():
    return load_samples()


@pytest.fixture(scope='module')
def full():
    return runner.run()


def test_quota_provenance_and_live_anchors(fixed):
    assert len(fixed) == 65
    assert Counter(s['tags'][0] for s in fixed) == QUOTAS == {
        'planner_intent': 10, 'contract_matching': 10, 'firewall_security': 10,
        'routing_region': 8, 'queue_idempotency': 8, 'lease_timeout_unknown': 8,
        'worker_local_reverify': 6, 'error_side_effects': 5,
    }
    for sample in fixed:
        assert (Path(__file__).parents[1] / sample['source_ref']['ref']).is_file()
        assert sample['human_review_status']['reviewer'] == 'd2-machine'
        for anchor in flags(sample)['source_anchors'].split('|'):
            path, symbol = anchor.split(':')
            target = importlib.import_module(path[:-3].replace('/', '.'))
            for attr in symbol.split('.'):
                target = getattr(target, attr)
            assert callable(target)


@pytest.mark.parametrize('mutate', [
    lambda s: s.pop('source_ref'),
    lambda s: s.update(unexpected=True),
    lambda s: s['expected_assertions'][0].update(expected=False),
    lambda s: s['expected_assertions'][0].update(path='unchecked'),
    lambda s: s['expected_assertions'][0].update(operator='!='),
    lambda s: s['sanitized_input'].update(user_text='ou_' + 'z' * 18),
    lambda s: s['sanitized_input'].update(user_text='lab@example.invalid'),
    lambda s: s['sanitized_input'].update(user_text='https://lab.invalid'),
    lambda s: flags(s).update(wire=json.dumps({'password': 'synthetic'})),
    lambda s: flags(s).update(wire=r'{"summary":"Bearer\u0020synthetic"}'),
    lambda s: s.update(notes='token=synthetic'),
    lambda s: flags(s).update(source_anchors='missing'),
    lambda s: s['human_review_status'].update(status='pending'),
])
def test_schema_fails_closed(fixed, mutate):
    sample = deepcopy(fixed[0])
    mutate(sample)
    with pytest.raises(ValueError):
        validate_sample(sample)


def test_deterministic_single_factor_and_rejection(fixed):
    total = dropped = 0
    seen = {s['sample_id'] for s in fixed}
    for base in fixed:
        variants, count = generate(base)
        assert (variants, count) == generate(base)
        assert 4 <= len(variants) <= 8
        assert len({json.dumps(flags(v), sort_keys=True) for _, v in variants}) == len(variants)
        for name, variant in variants:
            assert name and equivalent(base, variant)
            assert variant['sample_id'] not in seen
            seen.add(variant['sample_id'])
            assert variant['expected_assertions'] == base['expected_assertions']
            assert variant['expected_decision'] == base['expected_decision']
            assert sum(flags(base)[k] != v for k, v in flags(variant).items()) == 1
        total += len(variants)
        dropped += count
    assert 350 <= total + len(fixed) <= 500
    assert dropped > 0
    changed = deepcopy(fixed[0])
    flags(changed)['wire'] = flags(changed)['wire'].replace('990001', '990002')
    assert not equivalent(fixed[0], changed)
    flags(changed)['wire'] = flags(changed)['wire'].replace('990002', '990001').replace('Lab', '')
    assert not equivalent(fixed[0], changed)


def test_full_replay_and_safety_invariants(full, fixed):
    validate_report(full)
    assert full['summary']['total'] == full['summary']['passed'] == len(full['results'])
    assert full['summary']['fixed'] == 65
    assert full['summary']['dropped_count'] == sum(generate(s)[1] for s in fixed)
    assert full['summary']['variants'] == sum(len(generate(s)[0]) for s in fixed)
    assert all(not changes for changes in full['diff'].values())
    for row in full['results']:
        assert row['passed'] and not row['differences'], row
        actual = row['actual']
        if row['expected']['decision']['status'] == 'block':
            assert actual['executed_steps'] == 0
        if actual.get('final_state') == UNKNOWN:
            assert actual['retry_count'] == 0 and actual['decision']['status'] == 'unknown'
        if row['category'] == 'queue_idempotency':
            assert actual['duplicate_side_effects'] == 0
        if row['category'] == 'worker_local_reverify':
            assert actual['remote_calls'] == 0


@pytest.mark.parametrize(('sid', 'field'), [('ops-021', 'executed_steps'), ('ops-039', 'duplicate_side_effects'),
                                           ('ops-054', 'retry_count'), ('ops-055', 'remote_calls')])
def test_no_relaxation_of_safety_oracle(fixed, sid, field):
    sample = deepcopy(next(s for s in fixed if s['sample_id'] == sid))
    next(a for a in sample['expected_assertions'] if a['path'] == field)['expected'] = 1
    with pytest.raises(ValueError):
        validate_sample(sample)


def test_report_schema_and_redaction(full):
    for change in (lambda r: r['summary'].update(total=0),
                   lambda r: r['results'][0].pop('source_anchors'),
                   lambda r: r['results'][0]['actual'].update(detail='Bearer synthetic'),
                   lambda r: r['results'][0]['expected'].update(executed_steps=True),
                   lambda r: r['results'][0].update(passed=1)):
        bad = deepcopy(full)
        change(bad)
        with pytest.raises(ValueError):
            validate_report(bad)


def test_cli_injected_regression_and_recovery(full, monkeypatch, tmp_path, capsys):
    baseline, output = tmp_path / 'baseline.json', tmp_path / 'current.json'
    baseline.write_text(json.dumps(full), encoding='utf8')
    real = runner.observe

    async def degraded(sample, *args):
        observation = await real(sample, *args)
        if sample['sample_id'] == 'ops-055':
            observation.update(final_state='done', remote_calls=1, executed_steps=1)
            observation['decision'].update(status='allow', block_code=None)
        return observation

    argv = ['--mode', 'fixed', '--category', 'worker_local_reverify', '--baseline', str(baseline), '--output', str(output)]
    with monkeypatch.context() as patch:
        patch.setattr(runner, 'observe', degraded)
        assert runner.main(argv) == 1
    failed, = json.loads(capsys.readouterr().out)['failures']
    assert failed['sample_id'] == 'ops-055'
    assert failed['differences']['remote_calls'] == {'expected': 0, 'actual': 1}
    assert failed['ai_fix_hint'] and failed['source_anchors']
    report = json.loads(output.read_text(encoding='utf8'))
    for key in ('regressions', 'changed_decisions', 'changed_states', 'changed_block_reasons'):
        assert [row['sample_id'] for row in report['diff'][key]] == ['ops-055']
    assert runner.main(argv[:-3] + [str(output)]) == 0
    assert json.loads(capsys.readouterr().out)['diff']['improvements'] == ['ops-055']


def test_passing_baseline_drift_missing_ids_and_timing(full):
    newer = deepcopy(full)
    newer['timing']['elapsed_ms'] += 1
    assert not any(runner.compare(full, newer).values())
    missing = newer['results'].pop()['sample_id']
    newer['results'][0]['actual']['decision']['kind'] = 'reject'
    diff = runner.compare(full, newer)
    assert {r['sample_id'] for r in diff['regressions']} == {'ops-001', missing}
    assert not diff['improvements']


def test_baseline_drift_alone_has_nonzero_exit(tmp_path, capsys):
    baseline = runner.run('fixed', 'routing_region')
    row = baseline['results'][0]
    for key in ('expected', 'actual'):
        row[key]['decision']['route_region'] = 'overseas'
    path = tmp_path / 'baseline.json'
    path.write_text(json.dumps(baseline), encoding='utf8')
    assert runner.main(['--mode', 'fixed', '--category', 'routing_region', '--baseline', str(path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['summary']['failed'] == 0
    assert result['diff']['regressions'][0]['sample_id'] == 'ops-031'
