"""Offline by default. Only an explicit Chat adapter can make network requests."""
import argparse
import hashlib
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import fmean
from time import perf_counter

from . import conflicts, metrics, models
from .corpus import ROOT
from .engine import Engine, inspect_mount
from .probes import probe
from .variants import QUOTAS, SEED, instances


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['fixed', 'full'], default='full')
    parser.add_argument('--stratum', choices=['all', *QUOTAS], default='all')
    for arg in ('kb-dir', 'baseline', 'output', 'export-conflicts'):
        parser.add_argument('--' + arg, type=Path)
    for arg in ('with-llm', 'llm-mock', 'probes'):
        parser.add_argument('--' + arg, action='store_true')
    for arg in ('url', 'model', 'api-key'):
        parser.add_argument('--llm-' + arg)
    args = parser.parse_args(argv)
    if args.with_llm and not args.llm_mock and not (args.llm_url and args.llm_model):
        parser.error('supply --llm-mock or --llm-url and --llm-model')
    if args.llm_mock and not args.with_llm:
        parser.error('--llm-mock needs --with-llm')
    if args.kb_dir and not args.kb_dir.is_dir():
        parser.error('expected KB directory')
    protected = [ROOT / part for part in ['knowledge', 'src', 'tools', 'config', 'eval/failure_replayer',
                                          'eval/security_fuzz', 'eval/concurrency_contracts']]
    if args.kb_dir:
        protected.append(args.kb_dir)
    files = [p.resolve() for p in (args.output, args.export_conflicts, args.baseline) if p]
    if len(files) != len(set(files)):
        parser.error('distinct input/output paths required')
    for path in (args.output, args.export_conflicts):
        if path and (any(path.resolve().is_relative_to(p.resolve()) for p in protected)
                     or (path.exists() and path.stat().st_nlink > 1)):
            parser.error('read-only destination')
    if args.export_conflicts and args.export_conflicts.suffix.lower() not in ('.json', '.md'):
        parser.error('expected .json or .md')
    return args


def evaluate(engine, args, model):
    results, latencies = [], []
    cases = list(instances(args.mode, args.stratum))
    for case in cases:
        result = engine.retrieve(case['id'], case['question'], case['group'],
                                 pi_citations=case['stratum'] == 'citation_constraints')
        row = metrics.score(case, result, engine.conflicts)
        if model:
            start = perf_counter()
            try:
                response = model.complete(case['question'], result['evidence'], result['refusal_tag'])
            except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                response = {}
                row['failed'].append(type(exc).__name__)
            latencies.append((perf_counter() - start) * 1000)
            scores = metrics.judge(case, result, response)
            row['model'] = scores
            row['failed'].extend(k for k, v in scores.items() if v is False)
        results.append(row)
    strata = {}
    for name in QUOTAS:
        rows = [r for r in results if r['stratum'] == name]
        if rows:
            fixed = sum('.' not in r['id'] for r in rows)
            strata[name] = dict(fixed=fixed, variants=len(rows)-fixed, failed=sum(bool(r['failed']) for r in rows),
                                metrics=metrics.aggregate(rows))
            if model:
                strata[name]['model_metrics'] = metrics.aggregate(rows, 'model')
    fingerprint = hashlib.sha256(json.dumps([cases, [d.markdown() for d in engine.docs]], sort_keys=True).encode())
    summary = dict(mode=args.mode, stratum=args.stratum, seed=SEED, total=len(results),
                   failed=sum(bool(row['failed']) for row in results), input_digest=fingerprint.hexdigest())
    report = dict(summary=summary, metrics=metrics.aggregate(results), by_stratum=strata, results=results, timing={})
    if model:
        summary['model'] = model.name
        report['model_metrics'] = metrics.aggregate(results, 'model')
        report['timing']['latency_ms'] = round(fmean(latencies), 3)
    return report


def warn_export(task):
    error = task.exception()
    if error:
        print('Conflict export failed: ' + type(error).__name__, file=sys.stderr)


def run(args):
    started = perf_counter()
    model = None
    if args.with_llm:
        model = models.Mock() if args.llm_mock else models.Chat(
            args.llm_url, args.llm_model, args.llm_api_key or os.getenv('TEAM_KB_EVAL_API_KEY'))
    with tempfile.TemporaryDirectory(prefix='d5-') as tmp:
        root = Path(tmp)
        engine = Engine(root / 'golden')
        if args.probes:
            report = probe(engine)
            return report, int(bool(report['count']))
        mount, extra = inspect_mount(args.kb_dir, root / 'mount') if args.kb_dir else (None, [])
        found = engine.conflicts + extra
        if args.export_conflicts:
            # Start the independent writer before evaluation. Never wait on it for scoring.
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='d5-conflicts')
            task = pool.submit(conflicts.export, args.export_conflicts, found)
            task.add_done_callback(warn_export)
            pool.shutdown(wait=False)
        report = evaluate(engine, args, model)
        report['conflicts_summary'] = dict(count=len(found), golden=len(engine.conflicts), mounted=len(extra))
        if mount:
            report['mount'] = mount

    report['timing']['elapsed_ms'] = round((perf_counter() - started) * 1000, 2)
    failed = bool(report['summary']['failed']) or bool(mount and not mount['self_hits'])
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding='utf-8-sig'))
        report['diff'] = metrics.compare(report, baseline)
        failed |= bool(report['diff']['drift'])
    return report, int(failed)


def main(argv=None):
    args = parse(argv)
    report, status = run(args)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    visible = {k: v for k, v in report.items() if k not in ('results', 'by_stratum')}
    if 'results' in report:
        visible['failures'] = {r['id']: r['failed'] for r in report['results'] if r['failed']}
    print(json.dumps(visible, ensure_ascii=True, sort_keys=True))
    return status
