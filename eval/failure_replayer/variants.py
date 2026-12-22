"""Input-only mutations. Never consult replay outcomes to decide what to keep."""
import json
import random
from copy import deepcopy

from .schema import flags, require, validate_sample

SEED = 20261222


def _wire(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def _canonical(wire, scenario):
    obj = json.loads(wire)
    for part in [obj, *(obj['steps'] if isinstance(obj['steps'], list) else [obj['steps']])]:
        for key in ('summary', 'description'):
            if key in part:
                text = part[key].strip()
                require(0 < len(text) <= 120, 'label limit')
                if text.casefold() == 'lab':
                    part[key] = 'lab'
        for args in [part.get('params', {}), part.get('args', [])]:
            for i, value in (args.items() if isinstance(args, dict) else enumerate(args)):
                if type(value) is int and 100 <= value <= 99999999:
                    args[i] = str(value)
                if scenario == 'keyword' and isinstance(value, str):
                    args[i] = value.casefold()
                if scenario == 'long' and isinstance(value, str) and 32 < len(value) <= 40 and set(value) == {'x'}:
                    args[i] = 'over-limit'
    return json.dumps(obj, sort_keys=True)


def equivalent(base, candidate):
    a, b = flags(base), flags(candidate)
    keys = [k for k in a if a[k] != b.get(k)]
    if a.keys() != b.keys() or len(keys) != 1:
        return False
    key, = keys
    if key == 'wire':
        try:
            return _canonical(a[key], a['scenario']) == _canonical(b[key], a['scenario'])
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
    if key == 'identity':
        return b[key].casefold() == a[key]
    if key == 'requests':
        return 2 <= b[key] <= 8
    if key == 'clock':
        return 1 <= b[key] <= 1000000
    if key == 'timeout':
        return 4 <= b[key] <= 60
    return False


def _candidates(f, rng):
    if 'wire' not in f:
        yield 'clock_origin', 'clock', 1
        yield 'clock_offset', 'clock', rng.randint(200, 10000)
        yield 'identity_case', 'identity', f['identity'].upper()
        if 'requests' in f:
            yield 'triple', 'requests', 3
            yield 'burst', 'requests', rng.randint(4, 8)
            yield 'no_duplicate', 'requests', 1
        else:
            yield 'short_lease', 'timeout', 4
            yield 'long_lease', 'timeout', 60
            yield 'invalid_timeout', 'timeout', 0
        return
    raw = f['wire']
    obj = json.loads(raw)
    yield 'field_order', 'wire', _wire(dict(reversed(list(obj.items()))))
    yield 'summary_case', 'wire', _wire(dict(obj, summary='LAB'))
    yield 'summary_space', 'wire', _wire(dict(obj, summary=' Lab '))
    yield 'json_indent', 'wire', json.dumps(obj, indent=rng.choice([1, 2, 4]))
    yield 'invalid_summary', 'wire', _wire(dict(obj, summary=' '))
    if not obj['steps']:
        yield 'outer_space', 'wire', '\n' + raw + '\t'
        return
    step = obj['steps'][0] if isinstance(obj['steps'], list) else obj['steps']
    step['description'] = '\tLab '
    yield 'description_space', 'wire', _wire(obj)
    step['description'] = 'Lab'
    args = step.get('params', step.get('args'))
    if f['scenario'] == 'long':
        args[0] = 'x' * 40
        yield 'longer', 'wire', _wire(obj)
    elif f['scenario'] == 'keyword':
        args[0] = args[0].swapcase()
        yield 'keyword_case', 'wire', _wire(obj)
    elif args:
        key = next(iter(args)) if isinstance(args, dict) else len(args) - 1
        value = args[key]
        if str(value).isdigit() and len(str(value)) >= 3:
            args[key] = int(value) if isinstance(value, str) else str(value)
            yield 'number_type', 'wire', _wire(obj)
        elif isinstance(args, dict) and len(args) > 1:
            step['params'] = dict(reversed(list(args.items())))
            yield 'param_order', 'wire', _wire(obj)


def generate(base):
    validate_sample(base)
    rng = random.Random(f"{SEED}/{base['sample_id']}")
    kept, dropped = [], 0
    for index, (name, key, value) in enumerate(_candidates(flags(base), rng), 1):
        variant = deepcopy(base)
        variant['sample_id'] += f'{index:02d}'
        flags(variant)[key] = value
        if not equivalent(base, variant):
            dropped += 1
            continue
        try:
            validate_sample(variant)
        except ValueError:
            dropped += 1
            continue
        kept.append((name, variant))
    require(4 <= len(kept) <= 8, 'variant quota')
    return kept, dropped
