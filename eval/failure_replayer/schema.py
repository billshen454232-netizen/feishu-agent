"""D1 schema subset plus the stricter executable D2 profile. No input in errors."""
import json
import math
import re
from collections import Counter
from pathlib import Path

HERE = Path(__file__).parent
SCHEMA = json.loads((HERE / 'replay_schema.json').read_text(encoding='utf8'))
QUOTAS = dict(planner_intent=10, contract_matching=10, firewall_security=10,
              routing_region=8, queue_idempotency=8, lease_timeout_unknown=8,
              worker_local_reverify=6, error_side_effects=5)
UNKNOWN = 'submitted_result_unknown'
DIFF_KEYS = ('regressions', 'improvements', 'changed_decisions', 'changed_states', 'changed_block_reasons')
_TYPES = {'object': (dict,), 'array': (list,), 'string': (str,), 'boolean': (bool,),
          'number': (int, float), 'null': (type(None),)}
_PRIVATE = re.compile(
    r'https?://|[\w.+-]+@[\w.-]+|(?:\d{1,3}\.){3}\d{1,3}|(?<!\d)1[3-9]\d{9}(?!\d)|'
    r'\b(?:ou|oc|om|cli|on|u|sk|ghp|xoxb)[_-][\w-]{5,}|\bAKIA[A-Z0-9]{16}|'
    r'bearer\s+|-----BEGIN|(?:password|passwd|secret|token|cookie|authorization|api[_-]?key)\b[\s"\x27:=]|'
    r'\beyJ[\w-]+\.|[A-Za-z0-9]{32,}={0,2}\b|[a-z]:[\\/]|/(?:Users|root)/', re.I)
_ANCHOR = re.compile(r'src/[a-z_]+\.py:(?:\d+|[a-zA-Z_]\w*(?:\.\w+)*)')
_FIELDS = {**dict.fromkeys('executed_steps plan_steps winners duplicate_side_effects retry_count expired '
                           'remote_calls submissions delivered'.split(), int),
           **dict.fromkeys('normalized read_only renewed accepted'.split(), bool),
           **dict.fromkeys('script backend final_state other_state reported_state card'.split(), str), 'argv': list}


def require(ok, field):
    if not ok:
        raise ValueError('Invalid replay ' + field)


def sanitized(value):
    if isinstance(value, dict):
        for key, item in value.items():
            require(type(key) is str and not re.search(r'password|secret|token|authorization|api[_-]?key', key, re.I), 'key')
            sanitized(key)
            sanitized(item)
    elif isinstance(value, list):
        for item in value:
            sanitized(item)
    elif isinstance(value, str):
        # Only the bounded synthetic argument used for the length-limit control is exempt.
        require(bool(re.fullmatch('x{32,40}', value)) or not _PRIVATE.search(value), 'redaction')
    elif isinstance(value, float):
        require(math.isfinite(value), 'finite number')


def _check(value, rule):
    if 'type' in rule:
        kinds = rule['type'] if isinstance(rule['type'], list) else [rule['type']]
        require(any(type(value) in _TYPES[k] for k in kinds), 'type')
    if 'const' in rule:
        require(value == rule['const'], 'version')
    if 'enum' in rule:
        require(value in rule['enum'], 'enum')
    if isinstance(value, dict):
        require(set(rule.get('required', ())) <= value.keys(), 'required field')
        for key, item in value.items():
            child = rule.get('properties', {}).get(key, rule.get('additionalProperties', {}))
            require(child is not False, 'unexpected field')
            _check(item, child)
    elif isinstance(value, list):
        require(rule.get('minItems', 0) <= len(value) <= rule.get('maxItems', len(value)), 'array length')
        for item in value:
            _check(item, rule.get('items', {}))
    elif isinstance(value, str):
        require(rule.get('minLength', 0) <= len(value) <= rule.get('maxLength', len(value)), 'length')
        if 'pattern' in rule:
            require(re.fullmatch(rule['pattern'], value), 'pattern')
    elif 'minimum' in rule:
        require(value >= rule['minimum'], 'minimum')


def flags(sample):
    return sample['context_snapshot']['feature_flags']


def expected(sample):
    return {'decision': sample['expected_decision'],
            **{a['path']: a['expected'] for a in sample['expected_assertions']}}


def _anchors(items):
    require(isinstance(items, list) and items and all(isinstance(x, str) and _ANCHOR.fullmatch(x) for x in items), 'anchors')


def validate_sample(sample):
    _check(sample, SCHEMA)
    require(sample['track'] == 'ops_replay' and sample['sample_id'].startswith('ops-'), 'track')
    require(sample['source_ref'].get('sanitization') == 'synthetic_from_real_shape', 'provenance')
    require(sample['human_review_status']['status'] == 'approved', 'machine approval')
    require(len(sample.get('tags', [])) == 1 and sample['tags'][0] in QUOTAS, 'category')
    cat = sample['tags'][0]
    f = sample['context_snapshot'].get('feature_flags', {})
    require(isinstance(f.get('scenario'), str) and isinstance(f.get('source_anchors'), str), 'fixture')
    _anchors(f['source_anchors'].split('|'))
    if 'wire' in f:
        require(type(f['wire']) is str and len(f['wire']) <= 8192, 'wire')
        decoded = json.loads(f['wire'])
        require(type(decoded) is dict, 'wire shape')
        sanitized(decoded)
    else:
        require(cat in ('queue_idempotency', 'lease_timeout_unknown'), 'missing wire')
    # Inspect wire strings decoded, so JSON escapes cannot conceal identifiers.
    sanitized({**sample, 'context_snapshot': {**sample['context_snapshot'],
              'feature_flags': {k: v for k, v in f.items() if k != 'wire'}}})
    if 'wire' not in f:
        require(type(f.get('clock')) is int and type(f.get('timeout')) is int and
                1 <= f['clock'] <= 1000000 and 4 <= f['timeout'] <= 60 and
                isinstance(f.get('identity'), str) and f['identity'].casefold() == 'lab-job', 'store context')
    assertions = sample['expected_assertions']
    require(len({a['assertion_id'] for a in assertions}) == len({a['path'] for a in assertions}) == len(assertions), 'duplicates')
    for a in assertions:
        require(a['kind'] in ('exact', 'invariant') and a['operator'] == '==' and a.get('severity') == 'must', 'assertion')
        require(a['path'] in _FIELDS and type(a['expected']) is _FIELDS[a['path']], 'assertion value')
    e = expected(sample)
    d = e['decision']
    require('executed_steps' in e and 'block_code' in d, 'execution assertion')
    require((d['status'] == 'block') == bool(d['block_code']), 'block code')
    if d['status'] == 'block':
        require(e['executed_steps'] == 0, 'blocked steps')
    if d['status'] == 'unknown' or e.get('final_state') == UNKNOWN:
        require(d['status'] == 'unknown' and e.get('final_state') == UNKNOWN and e.get('retry_count') == 0, 'unknown')
    if cat == 'queue_idempotency':
        require(e.get('duplicate_side_effects') == 0 and type(f.get('requests')) is int and 2 <= f['requests'] <= 8, 'idempotency')
    if cat == 'worker_local_reverify':
        require(d['status'] == 'block' and e.get('remote_calls') == 0, 'remote')


def load_samples():
    samples = json.loads((HERE / 'samples/ops_fixed_samples.json').read_text(encoding='utf8'))
    for sample in samples:
        validate_sample(sample)
    require(Counter(s['tags'][0] for s in samples) == QUOTAS, 'quota')
    require(len({s['sample_id'] for s in samples}) == len(samples), 'sample ids')
    return samples


def validate_report(report):
    sanitized(report)
    require(type(report) is dict and set(report) == {'summary', 'by_category', 'results', 'timing', 'diff'}, 'report fields')
    require(type(report['results']) is list and report['results'] and type(report['by_category']) is dict
            and type(report['summary']) is dict and type(report['diff']) is dict, 'report structure')
    require(type(report['timing']) is dict and type(report['timing'].get('elapsed_ms')) is int
            and report['timing']['elapsed_ms'] >= 0, 'timing')
    ids = set()
    for row in report['results']:
        require(type(row) is dict and set(row) == {'sample_id', 'category', 'source_anchors', 'expected', 'actual', 'passed',
                            'ai_fix_hint', 'differences', 'variant', 'base_id'}, 'result fields')
        require(row['category'] in QUOTAS and type(row['passed']) is bool, 'result category')
        require(all(isinstance(row[k], str) for k in ('sample_id', 'base_id', 'variant'))
                and re.fullmatch('ops-[0-9]{3,}', row['sample_id']) and row['sample_id'] not in ids, 'result id')
        ids.add(row['sample_id'])
        _anchors(row['source_anchors'])
        require(isinstance(row['expected'], dict) and isinstance(row['actual'], dict) and
                isinstance(row['differences'], dict) and isinstance(row['ai_fix_hint'], str), 'result payload')
        _check(row['expected'].get('decision'), SCHEMA['properties']['expected_decision'])
        if 'error' not in row['actual']:
            _check(row['actual'].get('decision'), SCHEMA['properties']['expected_decision'])
        require(row['passed'] or row['ai_fix_hint'], 'fix hint')
        require(type(row['expected'].get('executed_steps')) is int, 'expected steps')
        for key, value in row['expected'].items():
            if key != 'decision':
                require(type(value) is _FIELDS.get(key), 'expected field')
    require(set(report['diff']) == set(DIFF_KEYS) and all(type(v) is list for v in report['diff'].values()), 'diff')
    counts = Counter(r['category'] for r in report['results'])
    require(set(counts) == set(report['by_category']), 'categories')
    require(report['summary'].get('dropped_count') == sum(g['dropped_count'] for g in report['by_category'].values()), 'drops')
    for category, group in [*report['by_category'].items(), (None, report['summary'])]:
        rows = [r for r in report['results'] if not category or r['category'] == category]
        require(set(group) == {'fixed', 'variants', 'total', 'passed', 'failed', 'dropped_count'} and
                all(type(v) is int and v >= 0 for v in group.values()), 'counts')
        require(group['total'] == len(rows) == group['passed'] + group['failed'] == group['fixed'] + group['variants']
                and group['fixed'] == sum(r['variant'] == 'fixed' for r in rows)
                and group['passed'] == sum(r['passed'] for r in rows), 'totals')
