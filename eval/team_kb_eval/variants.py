"""D1 envelopes stay immutable. Variant IDs are separate from D1 sample IDs."""
import json
import random
import re
from pathlib import Path

SEED = 20261222
QUOTAS = dict(single_doc=16, multi_doc=12, historical_feedback=12, group_boundary=8,
              conflict_docs=10, refusal_negative=12, adversarial_paraphrase=6, citation_constraints=4)
GOLDEN = Path(__file__).with_name('samples') / 'golden_80.json'


def variants(text, rng):
    stem = text.rstrip('？?。')
    spoken = stem
    for term, alt in [('如何', '怎么'), ('什么', '啥'), ('哪些', '哪几项'), ('需要', '得要'),
                      ('多少', '几多'), ('现在', '当前'), ('是否', '是不是'), ('真实', '实际')]:
        if term in stem:
            spoken = stem.replace(term, alt, 1)
            break
    yield rng.choice(['请问，', '帮我看下，', '想确认下，']) + spoken + '？'
    spaced = re.sub(r'([A-Za-z0-9_]+)', r' \1 ', stem).strip().replace('，', '， ')
    yield rng.choice(['麻烦确认 ', '请问 ', '请帮忙看一下 ']) + spaced + ' ?'


def instances(mode='full', stratum='all', seed=SEED):
    for row in json.loads(GOLDEN.read_text(encoding='utf-8')):
        truth = {a['path']: a['expected'] for a in row['expected_assertions']}
        if stratum not in ('all', truth['stratum']):
            continue
        name = row['sample_id']
        text = row['sanitized_input']['user_text']
        case = dict(sample_id=name, question=text, group=row['context_snapshot']['feature_flags']['group'], **truth)
        yield dict(case, id=name)
        if mode == 'full':
            for n, query in enumerate(variants(text, random.Random(f'{seed}/{name}')), 1):
                yield dict(case, id=f'{name}.v{n}', question=query)
