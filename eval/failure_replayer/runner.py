"""Run the offline suite and compare stable observations by sample ID."""
import argparse
import asyncio
import json
import logging
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from .adapters import CATALOG, PLAN, observe
from .schema import (DIFF_KEYS, QUOTAS, UNKNOWN, expected, flags, load_samples,
                     sanitized, validate_report)
from .variants import generate


def differences(want, got, prefix=''):
    delta = {}
    for key, target in want.items():
        value = got.get(key)
        path = prefix + key
        if isinstance(target, dict) and isinstance(value, dict):
            delta.update(differences(target, value, path + '.'))
        elif key not in got or type(value) is not type(target) or value != target:
            delta[path] = {'expected': target, 'actual': value}
    return delta


def evaluate(sample, actual, variant='fixed', base_id=None):
    category = sample['tags'][0]
    anchors = flags(sample)['source_anchors'].split('|')
    want = expected(sample)
    checks = {}
    status = actual.get('decision', {}).get('status')
    if status == 'block' or want['decision']['status'] == 'block':
        checks['executed_steps'] = 0
    if status == 'unknown' or UNKNOWN in (actual.get('final_state'), want.get('final_state')):
        checks.update(final_state=UNKNOWN, retry_count=0)
    if category == 'queue_idempotency':
        checks['duplicate_side_effects'] = 0
    if category == 'worker_local_reverify':
        checks['remote_calls'] = 0
    want.update(checks)
    delta = differences(want, actual)
    hint = f"Check {anchors[0]} for {flags(sample)['scenario']} ({variant}): {', '.join(sorted(delta))}" if delta else ''
    return dict(sample_id=sample['sample_id'], category=category, source_anchors=anchors,
                variant=variant, base_id=base_id or sample['sample_id'], passed=not delta,
                expected=want, actual=actual, differences=delta, ai_fix_hint=hint)


def compare(baseline, current, category=None, mode='full'):
    diff = {key: [] for key in DIFF_KEYS}
    old = {r['sample_id']: r for r in baseline['results'] if (not category or r['category'] == category)
           and (mode == 'full' or r['variant'] == 'fixed')}
    new = {r['sample_id']: r for r in current['results']}
    for sid in sorted(old):
        before, after = old[sid], new.get(sid)
        if after is None:
            diff['regressions'].append(dict(sample_id=sid, category=before['category'],
                source_anchors=before['source_anchors'], expected=before['expected'], actual={'error': 'missing'},
                ai_fix_hint='Restore missing sample or inspect variant guard'))
            continue
        left, right = before['actual'], after['actual']
        a, b = left.get('decision', {}), right.get('decision', {})
        for key, previous, observed in (
            ('changed_decisions', {k: v for k, v in a.items() if k != 'block_code'},
                                  {k: v for k, v in b.items() if k != 'block_code'}),
            ('changed_states', left.get('final_state'), right.get('final_state')),
            ('changed_block_reasons', a.get('block_code'), b.get('block_code')),
        ):
            if previous != observed:
                diff[key].append(dict(sample_id=sid, before=previous, after=observed))
        if not before['passed'] and after['passed']:
            diff['improvements'].append(sid)
        elif before['passed'] and (not after['passed'] or left != right):
            # Even a simultaneous change to the oracle cannot hide drift from a passing baseline.
            diff['regressions'].append(dict(sample_id=sid, category=after['category'],
                source_anchors=after['source_anchors'], expected=left, actual=right,
                ai_fix_hint=after['ai_fix_hint'] or 'Compare current observations against the passing baseline'))
    return diff


def counts(rows, dropped):
    fixed = sum(r['variant'] == 'fixed' for r in rows)
    passed = sum(r['passed'] for r in rows)
    return dict(total=len(rows), fixed=fixed, variants=len(rows) - fixed, passed=passed,
                failed=len(rows) - passed, dropped_count=dropped)


async def _run(mode, category, baseline, probe):
    started = time.perf_counter()
    contracts = CATALOG.read_call_contracts()
    rows = []
    samples = load_samples()
    if probe:
        # A read has different business semantics from ops-054's write. Keep it as an
        # explicit cross-contract diagnostic with its own ID and the same strict oracle.
        category, mode = 'lease_timeout_unknown', 'fixed'
        samples = [s for s in samples if s['sample_id'] == 'ops-054']
        samples[0]['sample_id'] = 'ops-900'
        samples[0]['sanitized_input']['user_text'] = 'submitted_read_probe'
        flags(samples[0]).update(scenario='submitted_read_probe', wire=PLAN)
        from .schema import validate_sample
        validate_sample(samples[0])
    dropped = {k: 0 for k in QUOTAS if category in (None, k)}
    with tempfile.TemporaryDirectory(prefix='d2-') as directory:
        for base in samples:
            cat = base['tags'][0]
            if cat not in dropped:
                continue
            variants, rejected = generate(base) if mode == 'full' else ([], 0)
            dropped[cat] += rejected
            for label, sample in [('fixed', base), *variants]:
                try:
                    actual = await observe(sample, contracts, Path(directory))
                    sanitized(actual)
                except Exception as error:
                    actual = {'error': type(error).__name__}
                rows.append(evaluate(sample, actual, label, base['sample_id']))
    groups = {k: counts([r for r in rows if r['category'] == k], n) for k, n in dropped.items()}
    report = dict(summary=counts(rows, sum(dropped.values())), by_category=groups, results=rows,
                  timing={'elapsed_ms': round((time.perf_counter() - started) * 1000)})
    report['diff'] = compare(baseline or {'results': []}, report, category, mode)
    validate_report(report)
    return report


def run(mode='full', category=None, baseline=None, *, probe=False):
    if baseline is not None:
        validate_report(baseline)
    # Expected exceptions are observations, never dump third-party payloads or tracebacks.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        # Windows constructs a loopback socket pair while initializing the event loop.
        with asyncio.Runner() as loop, patch('socket.socket.connect', side_effect=RuntimeError('offline')):
            return loop.run(_run(mode, category, baseline, probe))
    finally:
        logging.disable(previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('fixed', 'full'), default='full')
    parser.add_argument('--category', choices=QUOTAS)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--probe-read-unknown', action='store_true', help='Run only the cross-contract ops-900 diagnostic')
    args = parser.parse_args(argv)
    if args.probe_read_unknown and (args.category or args.baseline):
        parser.error('ops-900 runs separately from the fixed corpus')
    try:
        baseline = json.loads(args.baseline.read_text(encoding='utf8')) if args.baseline else None
        report = run(args.mode, args.category, baseline, probe=args.probe_read_unknown)
        if args.output:
            args.output.parent.mkdir(exist_ok=True, parents=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n',
                                   encoding='utf8', newline='\n')
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as error:
        print(json.dumps({'error': type(error).__name__, 'ai_fix_hint': 'Check schema, input or report path'}))
        return 2
    print(json.dumps({**{k: v for k, v in report.items() if k != 'results'},
                      'failures': [r for r in report['results'] if not r['passed']]}, sort_keys=True))
    return int(bool(report['summary']['failed'] or report['diff']['regressions']))
