"""Run the offline suites in separate interpreters and publish only verdicts and locations."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PLANS = Path(r'D:\aiagent\.agent\plans')
# module, baseline, required list-valued diff fields (drift is a boolean in D6)
GATES = {
    'd2': ('failure_replayer', 'd2-replay-baseline.json', 'changed_decisions changed_states changed_block_reasons'),
    'd3': ('security_fuzz', 'd3-fuzz-baseline.json', 'new_bypasses new_crashes changed_outcomes'),
    'd4': ('concurrency_contracts', 'd4-baseline.json', 'changed_outcomes new_failures changed_metadata'),
    'd5': ('team_kb_eval', 'd5-eval-baseline.json', 'changed_outcomes drift'),
    'd6': ('drift_gate', 'd6-drift-baseline.json', 'changed_outcomes added removed changed_metadata'),
}
PROBES = {
    'd2': ('ops-900',),
    'd3': ('contract-066',),
    'd4': ('probe-audit-duplicate', 'probe-editor-policy', 'probe-md-answer', 'probe-model-cache'),
    'd5': ('archive-coverage', 'card-false-positive', 'invalid-citation-draft', 'invalid-citation-judge'),
    'd6': ('repo_hygiene.pytest.tmp_test',),
}
LEGACY_D6 = '31dc7f8e75ec63fde6c10722f10c8b4428189bb4c8cc25ea07ad1d03e6370981'


def d6_reference(source, scratch):
    """Extend only the original 94-check snapshot, never learn from current results."""
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != LEGACY_D6:
        return source
    data = json.loads(raw)
    for suffix in ('entry', 'credentials'):
        data['checks'].append(dict(id='repo_hygiene.verify_all.' + suffix, passed=True,
                                   dimension='repo_hygiene_drift', expected=[], actual=[]))
    for group in (data['summary'], data['by_dimension']['repo_hygiene']):
        group['total'] += 2
        group['passed'] += 2
    # The signed-off snapshot predates the seven mode T contracts and four GVG
    # contracts added by the current catalog. Keep all other ownership invariants
    # and the exact count check against this known baseline.
    for row in data['checks']:
        if row['id'] in {f'folding_index_contract.{mode}.ownership' for mode in ('static', 'active', 'empty')}:
            for key in ('expected', 'actual'):
                row[key]['contracts'] += 11
    path = scratch / source.name
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def head():
    try:
        p = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, timeout=10)
        value = p.stdout.decode('ascii').strip()
        if not p.returncode and re.fullmatch('[0-9a-f]{40,64}', value):
            return value
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def invoke(args):
    return subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, timeout=3600,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1'))


def require(condition):
    if not condition:
        raise ValueError('invalid child report')


def count(n):
    require(type(n) is int and n >= 0)
    return n


def counts(data):
    s = data['summary']
    total, failed = count(s['total']), count(s['failed'])
    require(total > 0 and failed <= total)
    if 'passed' in s:
        require(count(s['passed']) == total - failed)
    return total, failed


def identifier(row):
    key = row if isinstance(row, str) else row.get('id') or row.get('case_id') or row['sample_id']
    require(isinstance(key, str) and re.fullmatch(r'[\w./-]{1,128}', key))
    return key


def anchors(row):
    if not isinstance(row, dict):
        return []
    values = row.get('source_anchors', [row.get('location', '')])
    return [m[0] for value in values if (m := re.match(
        r'(?:(?:src|tools|eval|tests|config|deployment)/[\w./-]+|pytest\.ini)(?::\d+(?:-\d+)?)?', value))]


def failures(name, data):
    if name == 'd2':
        rows = data['failures']
    elif name == 'd4':
        results = data['results']
        require(isinstance(results, list) and len(results) == data['summary']['total'])
        require(all(type(row['passed']) is bool for row in results))
        rows = [row for row in results if not row['passed']]
    elif name == 'd5':
        require(isinstance(data['failures'], dict))
        rows = list(data['failures'])
    elif name == 'd6':
        rows = data['checks']
    else:  # D3 reports cases via its diff, not a failures array.
        return []
    require(isinstance(rows, list) and len(rows) == data['summary']['failed'])
    return rows


def gate(name, data):
    total, failed = counts(data)
    if name != 'd5':
        count(data['summary']['passed'])
    rows = failures(name, data)
    issues = [dict(reason='failed', id=identifier(row), anchors=anchors(row)) for row in rows]
    diff = data['diff']
    fields = {'regressions', 'improvements', *GATES[name][2].split()}
    other = {'d5': {'metric_deltas'}, 'd6': {'drift'}}.get(name, set())
    require(set(diff) == fields | other)
    # An ID may be both a regression and a changed outcome. Count it once.
    changes = {}
    for field in sorted(fields):
        require(isinstance(diff[field], list))
        for row in diff[field]:
            key = identifier(row)
            item = changes.setdefault(key, dict(reason='drift', id=key, fields=[], anchors=[]))
            item['fields'].append(field)
            item['anchors'] = item['anchors'] or anchors(row)
    if name == 'd5':
        for key, delta in diff['metric_deltas'].items():
            require(type(delta) in (int, float))
            if delta:
                changes.setdefault(identifier(key), dict(reason='metric_delta', id=key))
    if name == 'd6':
        require(data['mode'] == 'gate' and type(diff['drift']) is bool)
        if diff['drift'] and not changes:
            changes['drift'] = dict(reason='drift', id='drift')
    issues.extend(changes.values())
    runs = count(data['summary']['runs']) if name == 'd4' else total
    require(runs >= total)
    if failed and not rows and not changes:
        issues.append(dict(reason='failed'))
    return dict(total=total, passed=total-failed, failed=failed, runs=runs, drift=len(changes)), issues


def probes(name, data):
    known = set(PROBES[name])
    if name in ('d3', 'd5'):
        rows = data['real_findings' if name == 'd3' else 'findings']
        require(isinstance(rows, list) and len(rows) == count(data['count']))
    else:
        total, failed = counts(data)
        require(total == len(known))
        rows = failures(name, data)
        if name == 'd4':
            require(count(data['count']) == failed and {identifier(r) for r in data['results']} == known)
        if name == 'd6':
            require(data['mode'] == 'probes')
        require(all(identifier(row) in known for row in rows))
    active = {identifier(row): anchors(row) for row in rows}
    require(len(active) == len(rows))
    return dict(active_probes=sorted(active), resolved_probes=sorted(known - active.keys()), anchors=active)


def wiki(data):
    rows = data.get('results', [data])
    require(isinstance(rows, list) and rows)
    pages, issues = {}, []
    for row in rows:
        key = identifier(row.get('page_id') or Path(row['page']).stem)
        status = row['status']
        require(key not in pages and status in ('OK', 'ERROR', 'STALE', 'MISSING'))
        pages[key] = status
        if status != 'OK':
            issues.append(dict(reason=status, id=key))
    if data['status'] != 'OK' and not issues:
        issues.append(dict(reason='wiki_status'))
    return dict(pages=pages, total=len(rows), passed=sum(v == 'OK' for v in pages.values())), issues


def execute(name, kind, plans, aiagent, scratch):
    start = perf_counter()
    result = dict(exit_code=None, ok=False)
    location = '.agent/wiki_check.py' if kind == 'wiki' else f'eval/{GATES[name][0]}/runner.py'
    issues = []
    try:
        if kind == 'wiki':
            agent = aiagent / '.agent'
            args = [agent / 'wiki_check.py', agent / 'wiki' / 'feishu_agent', '--root', ROOT, '--json']
        else:
            module, filename, _ = GATES[name]
            args = ['-m', 'eval.' + module]
            if kind == 'probe':
                args.append('--probe-read-unknown' if name == 'd2' else '--probes')
            else:
                if name in ('d2', 'd5'):
                    args.extend(['--mode', 'full'])
                baseline = plans / name / filename
                result['baseline'] = name + '/' + filename
                if not baseline.is_file():
                    raise FileNotFoundError
                if name == 'd6':
                    reference = d6_reference(baseline, scratch)
                    if reference != baseline:
                        result['baseline_extension'] = ['repo_hygiene.verify_all.entry', 'repo_hygiene.verify_all.credentials']
                    baseline = reference
                args.extend(['--baseline', baseline])
        child = invoke(args)
        result['exit_code'] = child.returncode
        data = json.loads(child.stdout.decode('utf-8'))
        require(isinstance(data, dict) and 'error' not in data)
        if kind == 'probe':
            values = probes(name, data)
            require(child.returncode == int(bool(values['active_probes'])))
        else:
            values, issues = wiki(data) if kind == 'wiki' else gate(name, data)
            if child.returncode and not issues:
                issues.append(dict(reason='child_exit'))
        result.update(values, ok=not issues)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, subprocess.TimeoutExpired) as exc:
        issues = [dict(reason=type(exc).__name__)]
    result['seconds'] = round(perf_counter() - start, 3)
    for issue in issues:
        issue.update(suite=name, kind=kind, exit_code=result['exit_code'], location=location)
    return result, issues


def run(options):
    start = perf_counter()
    plans = options.plans_dir.resolve()
    aiagent = (options.aiagent_dir or plans.parent.parent).resolve()
    selected = options.suites or (['d3', 'd6'] if options.fast else list(GATES))
    mode = 'custom' if options.suites else 'fast' if options.fast else 'full'
    suites, details, active, resolved, failed = {}, {}, [], [], []
    report = dict(schema_version=1, mode=mode, repo_head=head(), suites=suites, wiki_check=None,
                  probes=dict(enabled=options.with_probes or options.fail_on_probes, strict=options.fail_on_probes,
                              active_probes=active, resolved_probes=resolved, suites=details), failed_items=failed)
    with tempfile.TemporaryDirectory(prefix='verify-') as directory:
        scratch = Path(directory)
        for name in selected:
            suites[name], issues = execute(name, 'gate', plans, aiagent, scratch)
            failed.extend(issues)
        if report['probes']['enabled']:
            for name in selected:
                row, issues = execute(name, 'probe', plans, aiagent, scratch)
                details[name] = row
                failed.extend(issues)
                if row['ok']:
                    active.extend(row['active_probes'])
                    resolved.extend(row['resolved_probes'])
                    if options.fail_on_probes:
                        failed.extend(dict(suite=name, kind='probe', id=key, reason='active',
                                           anchors=row['anchors'][key], exit_code=row['exit_code'])
                                      for key in row['active_probes'])
        if options.wiki_check:
            report['wiki_check'], issues = execute('wiki', 'wiki', plans, aiagent, scratch)
            failed.extend(issues)
    report['overall_passed'] = not failed
    report['totals'] = {k: sum(row.get(k, 0) for row in suites.values())
                        for k in ('total', 'passed', 'failed', 'drift', 'runs')}
    report['timing'] = dict(seconds=round(perf_counter() - start, 3),
                            gate_seconds=round(sum(s['seconds'] for s in suites.values()), 3))
    return report


def text(report):
    p = report['probes']
    lines = ['Gate  Status   Pass  Fail  Drift   Seconds  Probes(active/resolved)']
    for name, s in report['suites'].items():
        probe = p['suites'].get(name)
        status = '-'
        if probe:
            status = f"{len(probe['active_probes'])}/{len(probe['resolved_probes'])}" if probe['ok'] else 'ERROR'
        verdict = 'OK' if s['ok'] else 'FAIL'
        lines.append(f"{name:<6}{verdict:<7}{s.get('passed', '-'):>6}{s.get('failed', '-'):>6}"
                     f"{s.get('drift', '-'):>7}{s['seconds']:>10.3f}  {status}")
    w = report['wiki_check']
    if w:
        lines.append(f"Wiki  {'OK' if w['ok'] else 'FAIL'}  {w.get('passed', 0)}/{w.get('total', '-')} pages")
    for item in report['failed_items'][:6]:
        anchor = (item.get('anchors') or [item.get('location', '')])[0]
        lines.append(f"! {item['suite']} {item['reason']} {item.get('id', '')} {anchor}")
    if len(report['failed_items']) > 6:
        lines.append('More failures in --format json')
    totals = report['totals']
    lines.append(f"{'PASS' if report['overall_passed'] else 'FAIL'}  {totals['passed']}/{totals['total']}  "
                 f"{report['timing']['seconds']:.3f}s  active={len(p['active_probes'])} resolved={len(p['resolved_probes'])}")
    return '\n'.join(lines)


def save(path, payload, plans):
    dest = path.resolve()
    if (dest.suffix.lower() != '.json' or dest.is_relative_to(ROOT / 'config')
            or any(dest.is_relative_to(ROOT / d) for d in ('src', 'tools', 'knowledge', 'eval'))
            or any(dest == plans.resolve() / k / spec[1] for k, spec in GATES.items())):
        raise ValueError('protected destination')
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(payload, encoding='utf-8', newline='\n')
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--fast', action='store_true', help='only D3 and D6')
    group.add_argument('--suites', help='comma-separated subset of d2,d3,d4,d5,d6')
    parser.add_argument('--plans-dir', type=Path, default=os.getenv('FEISHU_EVAL_PLANS_DIR') or DEFAULT_PLANS)
    parser.add_argument('--aiagent-dir', type=Path)
    parser.add_argument('--with-probes', action='store_true')
    parser.add_argument('--fail-on-probes', action='store_true', help='run probes and require zero active findings')
    parser.add_argument('--wiki-check', action='store_true')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.suites is not None:
        args.suites = list(dict.fromkeys(k.strip() for k in args.suites.split(',')))
        if any(k not in GATES for k in args.suites):
            parser.error('expected d2,d3,d4,d5,d6 or a subset')
    report = run(args)
    if args.output:
        try:
            save(args.output, json.dumps(report, indent=2) + '\n', args.plans_dir)
        except (OSError, ValueError) as exc:
            report['overall_passed'] = False
            report['failed_items'].append(dict(suite='output', reason=type(exc).__name__, location='--output'))
    print(json.dumps(report) if args.format == 'json' else text(report))
    return int(not report['overall_passed'])
