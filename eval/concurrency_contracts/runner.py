"""Run isolated offline checks. Only timing is excluded from the semantic baseline."""
import argparse
import asyncio
from contextlib import contextmanager, ExitStack
import json
import logging
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from . import concurrency_suite as concurrency
from . import monolith_contracts as mono
from .support import Checks

SUITES = {
    'concurrency': concurrency.SCENARIOS,
    'admin_app': (mono.admin_app_redlines,),
    'team_kb_audit': (mono.team_kb_audit_redlines,),
    'message_worker': (mono.message_worker_redlines, mono.delivery, mono.blocked),
}
PROBES = {'admin_app': (mono.editor_policy, mono.model_cache),
          'team_kb_audit': (mono.markdown_answer, mono.duplicate_archive)}
ANCHORS = {'concurrency': concurrency.CLAIM, 'admin_app': mono.GUARD,
           'team_kb_audit': mono.REVIEW, 'message_worker': mono.ROUTE}


@contextmanager
def sandbox(suite):
    with TemporaryDirectory(prefix='d4-') as directory, ExitStack() as stack:
        root = Path(directory)
        # Some stores use transaction contexts which do not close the connection.
        # Retain those handles for explicit close after ASGI and all threads exit.
        if suite != 'concurrency':
            connect = sqlite3.connect

            def tracked(database, *args, **kw):
                if not Path(database).resolve().is_relative_to(root.resolve()):
                    raise RuntimeError('database outside fixture')
                kw['check_same_thread'] = False  # allow close from the runner thread
                db = connect(database, *args, **kw)
                stack.callback(db.close)
                return db

            stack.enter_context(patch.object(sqlite3, 'connect', tracked))
        attempts = []

        def local_only(method):
            def guard(sock, address):
                # Windows asyncio creates a socket pair on loopback for its wakeup pipe.
                if isinstance(address, tuple) and address[0] in ('127.0.0.1', '::1'):
                    return method(sock, address)
                attempts.append(True)
                raise RuntimeError('external network disabled')
            return guard

        for method in ('connect', 'connect_ex'):
            stack.enter_context(patch.object(socket.socket, method, local_only(getattr(socket.socket, method))))
        yield root
        if attempts:
            raise RuntimeError('unexpected network attempt')


def run_case(suite, scenario):
    checks = Checks(suite)
    try:
        with sandbox(suite) as root:
            asyncio.run(scenario(root, checks))
        if not checks.results:
            raise RuntimeError('empty scenario')
    except Exception as exc:
        # Never serialize exception text, request data or temporary paths.
        checks.check('error-' + scenario.__name__, 'scenario completes within its deadlines', 'completed',
                     type(exc).__name__, ANCHORS[suite], 'Inspect fixture, deadlines and public calls in ' + scenario.__name__)
    return checks.results


def counts(rows):
    passed = sum(r['passed'] for r in rows)
    return {'total': len(rows), 'passed': passed, 'failed': len(rows) - passed}


def run(suite='all', rounds=3, probes=False):
    start = time.perf_counter()
    rows, by_suite = [], {}
    registry = PROBES if probes else SUITES
    for name, scenarios in registry.items():
        if suite not in ('all', name):
            continue
        subset = []
        for scenario in scenarios:
            repeats = rounds if name == 'concurrency' or scenario is mono.duplicate_archive else 1
            merged = {}
            for iteration in range(1, repeats + 1):
                for observation in run_case(name, scenario):
                    key = observation['case_id']
                    if key not in merged:
                        merged[key] = {**observation, 'runs': 0, 'failed_rounds': []}
                    row = merged[key]
                    row['runs'] += 1
                    if not observation['passed']:
                        row['passed'] = False
                        row['actual'] = observation['actual']
                        row['failed_rounds'].append(iteration)
            subset.extend(merged.values())
        by_suite[name] = counts(subset)
        rows.extend(subset)
    summary = counts(rows)
    summary['runs'] = sum(row['runs'] for row in rows)
    summary['failed_runs'] = sum(len(row['failed_rounds']) for row in rows)
    report = {'summary': summary, 'by_suite': by_suite, 'invariants_checked': [r['case_id'] for r in rows],
              'results': rows, 'timing': {'elapsed_ms': round((time.perf_counter() - start) * 1000, 2)}}
    if probes:
        report['count'] = summary['failed']
    return report


def compare(baseline, current):
    def index(report):
        records = {row['case_id']: row for row in report['results']}
        if len(records) != len(report['results']):
            raise ValueError('duplicate case_id')
        return records

    old, new = index(baseline), index(current)
    diff = {'regressions': [], 'improvements': [], 'changed_outcomes': [], 'new_failures': [],
            'changed_metadata': []}
    for key in sorted(old.keys() | new.keys()):
        before, after = old.get(key), new.get(key)
        if before == after:
            continue
        diff['changed_outcomes'].append({'case_id': key, 'before': before, 'after': after})
        if after and not after['passed']:
            if before is None:
                diff['new_failures'].append(after)
            elif before['passed']:
                diff['regressions'].append(after)
        elif before and not before['passed'] and after and after['passed']:
            diff['improvements'].append(after)
    for key in sorted((baseline.keys() | current.keys()) - {'results', 'timing', 'diff'}):
        if baseline.get(key) != current.get(key):
            diff['changed_metadata'].append(key)
    return diff


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=['all', *SUITES], default='all')
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--probes', action='store_true')
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error('--rounds must be positive')
    if args.baseline and args.output and args.baseline.resolve() == args.output.resolve():
        parser.error('output must not overwrite baseline')
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = run(args.suite, args.rounds, args.probes)
    finally:
        logging.disable(previous)
    if args.baseline:
        try:
            baseline = json.loads(args.baseline.read_text(encoding='utf-8-sig'))
            report['diff'] = compare(baseline, report)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            print(json.dumps({'error': 'invalid or unreadable baseline'}))
            return 2
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + '\n', encoding='utf-8')
    print(json.dumps(report, sort_keys=True))
    return int(bool(report['summary']['failed'] or any(report.get('diff', {}).values())))
