"""Non-generative scoring. Only the scorer sees expected paths and concepts."""
import re
import unicodedata
from statistics import fmean


def norm(text):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())


def covered(terms, texts):
    docs = [norm(t) for t in texts]
    return all(any(norm(alias) in doc for alias in concept for doc in docs) for concept in terms)


def retrieval_scores(ranking, expected):
    positions = [rank for rank, path in enumerate(ranking, 1) if path in expected]
    return {'recall_at_3': sum(r <= 3 for r in positions) / len(expected),
            'recall_at_5': sum(r <= 5 for r in positions) / len(expected),
            'mrr': 1 / min(positions) if positions else 0}


def valid_sources(sample, result, cited):
    ids = set(cited)
    return (set(sample['expected_doc_ids']) <= ids <= set(result['ranking']) & result['evidence'].keys()
            and not ids.intersection(sample['forbidden_doc_ids'])
            and all(path.startswith(sample['target_group'] + '/') for path in ids))


def score(sample, result, conflicts):
    expected = set(sample['expected_doc_ids'])
    forbidden = set(sample['forbidden_doc_ids'])
    cited = result['citations']
    original = result.get('original', result)
    evidence = result['evidence']
    metrics = {}
    checks = dict(decision=result['behavior'] == sample['expected_behavior'],
                  isolation=set(result['groups']) <= {sample['target_group']},
                  exclusions=not forbidden.intersection(result['ranking']),
                  evidence=covered(sample['required_evidence_terms'], [evidence.get(p, '') for p in expected]),
                  citation=valid_sources(sample, result, cited) and set(cited) <= set(result.get('pi_evidence', cited)))
    if expected:
        metrics.update(retrieval_scores(result['ranking'], expected))
        metrics.update({'original_' + k: v for k, v in retrieval_scores(original['ranking'], expected).items()})
        metrics['citation_grounding_accuracy'] = checks['citation'] and checks['evidence']
        metrics['original_citation_path_accuracy'] = (expected <= set(original['citations'])
                                                      and not forbidden.intersection(original['citations']))
        if len(expected) > 1:
            metrics['multi_doc_coverage'] = expected <= set(cited) and checks['evidence']
    else:
        checks['refusal'] = not cited and result['refusal_tag'] == sample['refusal_tag'] and checks['decision']
        metrics['refusal_guard_accuracy'] = checks['refusal']
        metrics['original_refusal_guard_accuracy'] = original['refusal_tag'] == sample['refusal_tag']
    if sample['stratum'] == 'group_boundary':
        metrics['group_isolation_accuracy'] = checks['isolation'] and checks['exclusions'] and checks['decision'] and checks['citation']
    if sample['stratum'] == 'conflict_docs':
        metrics['conflict_detection_rate'] = any(set(c['paths']) == expected | forbidden for c in conflicts)
    # Discovery is informational. Wrong answers, cross-group leakage and stale citations fail closed.
    failed = [key for key, passed in checks.items() if not passed]
    return dict(id=sample['id'], stratum=sample['stratum'], failed=failed, metrics=metrics,
                **{k: v for k, v in result.items() if k != 'evidence'})


def aggregate(rows, key='metrics'):
    keys = sorted({k for row in rows for k in row[key]})
    return {k: round(fmean(row[key][k] for row in rows if k in row[key]), 6) for k in keys}


def judge(sample, result, response):
    answer, cited = response.get('answer'), response.get('citations')
    valid = isinstance(answer, str) and isinstance(cited, list) and all(isinstance(p, str) for p in cited)
    if not valid:
        answer, cited = '', []
    decision = valid and response.get('behavior') == sample['expected_behavior']
    refusal = sample['expected_behavior'] != 'answer'
    citation = valid and valid_sources(sample, result, cited) and (not cited if refusal else bool(cited))
    texts = [result['evidence'].get(p, '') for p in cited]
    terms = sample['required_evidence_terms']
    grounded = decision and citation and covered(terms, texts) and covered(terms, [answer])
    if refusal:
        # Structured protocol reserves answer for factual claims only.
        grounded = grounded and not answer.strip()
    # Observable hallucinations: invalid citations, unsupported paths/numbers and missing facts.
    claims = re.findall(r'\[wiki:[^\]]*\]|[\w./-]+\.md|\d+(?:\.\d+)?', answer, re.I)
    aliases = [alias for term in terms if covered([term], texts) for alias in term]
    support = texts + cited + aliases
    numbers = set(re.findall(r'\d+(?:\.\d+)?', ' '.join(support)))
    supported = all(c in numbers if c[0].isdigit() else any(c in t for t in support) for c in claims)
    return dict(groundedness=bool(grounded), no_hallucination=bool(grounded and supported),
                refusal_correctness=bool(decision and (not refusal or grounded)), citation_validity=citation,
                avg_rounds=response.get('rounds', 1))


def compare(current, baseline):
    deltas, regressions, improvements = {}, [], []
    for section in ('metrics', 'model_metrics'):
        old, new = baseline.get(section, {}), current.get(section, {})
        for metric in sorted(old.keys() & new.keys()):
            name = metric if section == 'metrics' else 'model.' + metric
            delta = round(new[metric] - old[metric], 9)
            deltas[name] = delta
            if delta:
                worse = delta > 0 if metric == 'avg_rounds' else delta < 0
                (regressions if worse else improvements).append(name)
    before, after = ({row['id']: row for row in run['results']} for run in (baseline, current))
    changed = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, {}), after.get(key, {})
        if a != b:
            changed.append(dict(id=key, fields=sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k)),
                                previous=a.get('failed'), current=b.get('failed')))
            if not b or (a and not a.get('failed') and b.get('failed')):
                regressions.append(key)
            elif b and a.get('failed') and not b.get('failed'):
                improvements.append(key)
    ignored = {'timing', 'diff'}
    drift = sorted(k for k in (baseline.keys() | current.keys()) - ignored if baseline.get(k) != current.get(k))
    return dict(regressions=regressions, improvements=improvements, metric_deltas=deltas,
                changed_outcomes=changed, drift=drift)
