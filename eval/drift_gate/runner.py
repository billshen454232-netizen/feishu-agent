"""Run offline drift checks and compare stable outcomes by ID."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from time import perf_counter

from .checks import DIMENSIONS, guarded, probes


def counts(rows):
    total = len(rows)
    passed = sum(row['passed'] for row in rows)
    return {'total': total, 'passed': passed, 'failed': total - passed,
            'pass_rate': round(passed / total, 6) if total else 0}


def run(dimension='all', *, probe_only=False):
    start = perf_counter()
    checks, by_dimension, times = [], {}, {}
    for name, (build, anchors) in DIMENSIONS.items():
        if dimension not in ('all', name) or (probe_only and name != 'repo_hygiene'):
            continue
        if probe_only:
            build, anchors = probes, ['pytest.ini::[pytest]']
        tick = perf_counter()
        rows = list(guarded(name, anchors, build))
        for row in rows:
            row['dimension'] = name + '_drift'
            row['id'] = name + '.' + row['id']
        checks.extend(rows)
        by_dimension[name] = counts(rows)
        times[name] = round(perf_counter() - tick, 6)
    return {'mode': 'probes' if probe_only else 'gate', 'summary': counts(checks),
            'by_dimension': by_dimension, 'checks': checks,
            'timing': {'seconds': round(perf_counter() - start, 6), 'by_dimension_seconds': times}}


def outcomes(report):
    result = {}
    for row in report['checks']:
        key = row['id']
        if key in result or type(row['passed']) is not bool:
            raise ValueError('invalid check')
        result[key] = (row['passed'], row['dimension'], row['expected'], row['actual'])
    return result


def compare(baseline, report):
    before, after = outcomes(baseline), outcomes(report)
    common = before.keys() & after.keys()
    regressions = sorted(k for k in common if before[k][0] and not after[k][0])
    improvements = sorted(k for k in common if not before[k][0] and after[k][0])
    changed = sorted(k for k in common if before[k] != after[k])
    added, removed = sorted(after.keys() - before.keys()), sorted(before.keys() - after.keys())
    metadata = [k for k in ('mode', 'summary', 'by_dimension') if baseline[k] != report[k]]
    return {'regressions': regressions, 'improvements': improvements, 'changed_outcomes': changed,
            'added': added, 'removed': removed, 'changed_metadata': metadata,
            'drift': bool(changed or added or removed or metadata)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dimension', choices=['all', *DIMENSIONS], default='all')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--probes', action='store_true', help='Run only known collection-policy probes')
    args = parser.parse_args(argv)
    if args.probes and args.dimension not in ('all', 'repo_hygiene'):
        parser.error('only repo_hygiene has a known probe')
    report = run(args.dimension, probe_only=args.probes)
    try:
        if args.baseline:
            baseline = json.loads(args.baseline.read_text(encoding='utf-8-sig'))
            report['diff'] = compare(baseline, report)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + '\n',
                                   encoding='utf-8', newline='\n')
    except (OSError, TypeError, ValueError, KeyError) as exc:
        parser.error(f'invalid baseline or report path ({type(exc).__name__})')
    # ASCII escapes keep piped JSON portable on Windows consoles using legacy code pages.
    print(json.dumps({**report, 'checks': [c for c in report['checks'] if not c['passed']]}, sort_keys=True))
    return int(not report['checks'] or report['summary']['failed'] > 0 or report.get('diff', {}).get('drift', False))
