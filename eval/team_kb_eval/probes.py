"""Reproduce failures on original input, without the evaluation query normalizer."""
from types import SimpleNamespace

from .engine import qa
from .variants import instances


class DraftPool:
    def run(self, budget, exchange):
        return '确定可以连续叠加。[wiki:' + 'f' * 32 + ']', 'offline'


def probe(engine):
    issues = []
    for sample in instances():
        if sample['id'] not in ('kb-058.v1', 'kb-059.v2'):
            continue
        question = sample['question']
        result = engine.search(question, sample['group'])
        if sample['id'] == 'kb-058.v1' and '战斗组/draw-v1.md' in result['citations'] and not result['raw']['archive']:
            issues.append(dict(id='archive-coverage', location='src/qa_library.py:753-770',
                               steps=[question, 'rank_archive on active 战斗组 feedback', 'qa.answer on 战斗组 cards'],
                               observed=result['raw'], expected='修正归档命中，旧文不得成为答案'))
        if sample['id'] == 'kb-059.v2' and result['raw']['cards']:
            issues.append(dict(id='card-false-positive', location='tools/team_kb/qa.py:146-158',
                               steps=[question, 'qa.answer(question, 系统组 QAIndex, None)'],
                               observed=result['raw']['cards'], expected='无关票价问题应无资料'))
    for judge, location in [(False, 'tools/team_kb/qa.py:792-800'), (True, 'tools/team_kb/qa.py:756-770')]:
        ai = SimpleNamespace(pi_settings={'output_judge': 'always' if judge else 'off'}, pi_embedding=None,
                             pi_system_prompt='', models=[{'model': 'offline'}], timeout=5)
        if judge:
            ai.complete = lambda *a, **kw: DraftPool().run(0, None)
        response = qa.answer_with_agent('护盾叠加', ai, [], engine.wiki, question_id=f'probe-{judge}',
                                        evidence_store=engine.store, pool=DraftPool())
        if response['ok'] and '连续叠加' in response['text']:
            issues.append(dict(id='invalid-citation-' + ('judge' if judge else 'draft'), location=location,
                               steps=['qa.answer_with_agent(护盾叠加)', 'output_judge=' + ai.pi_settings['output_judge'],
                                      '离线模型返回相反结论和未召回的 [wiki:' + 'f'*32 + ']'],
                               observed=dict(ok=response['ok'], sources=[r['path'] for r in response['sources']]),
                               expected='拒绝未召回引用支持的结论，不得将其他来源挂到该结论'))
    return dict(count=len(issues), findings=issues)
