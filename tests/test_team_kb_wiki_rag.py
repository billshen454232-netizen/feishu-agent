import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def wiki_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools' / 'team_kb'))
    import pi_context
    import qa
    import reranker
    import wiki_tools
    return qa, pi_context, reranker, wiki_tools


def publish(root, name, body):
    path = root / 'cases' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding='utf-8')


def test_evidence_store_migrates_legacy_rows_and_isolates_handles(tmp_path, wiki_modules):
    _, context, _, _ = wiki_modules
    db_path = tmp_path / 'sessions.sqlite3'
    with sqlite3.connect(db_path) as db:
        db.executescript('''
            CREATE TABLE wiki_evidence (
                id INTEGER PRIMARY KEY, question_id TEXT NOT NULL, seq INTEGER NOT NULL,
                doc_id TEXT NOT NULL, title TEXT NOT NULL, path TEXT NOT NULL, group_name TEXT NOT NULL,
                owner TEXT NOT NULL, tool_name TEXT NOT NULL, line_range TEXT NOT NULL,
                content TEXT NOT NULL, created_at INTEGER NOT NULL
            );
            INSERT INTO wiki_evidence VALUES (1, 'old', 1, 'doc', 'title', 'p', 'g', '', 'read', 'L9', '旧正文', 1);
        ''')
    store = context.EvidenceStore(db_path)
    old = store.list_for('old')
    assert len(old) == 1 and old[0]['content'] == '旧正文' and old[0]['lines'] == 'L9'
    entry = {'evidence_id': 'EV-001', 'doc_id': 'doc', 'lines': 'L9-L12', 'content': '\n' + '原' * 10000,
             'match_reason': 'BM25：测试', 'sections': ['模块', '限制'], 'preview': '摘' * 500}
    assert store.record('q1', [entry], 'read_wiki_doc', now=10) == 1
    assert store.record('q2', [{**entry, 'content': '另一问题'}], 'read_wiki_doc', now=10) == 1
    store = context.EvidenceStore(db_path)
    first = store.get('q1', 'EV-001')
    assert first['content'] == entry['content'] and first['match_reason'] == entry['match_reason']
    assert first['sections'] == ['模块', '限制'] and len(first['preview']) == 220
    assert store.get('q2', 'EV-001')['content'] == '另一问题'
    assert store.get('old', 'EV-001') is None and store.get('q2', 'EV-002') is None
    assert store.list_for('old') == old


@pytest.mark.parametrize('sqlite_enabled', [True, False])
def test_read_evidence_paginates_prefetch_search_and_read(tmp_path, wiki_modules, monkeypatch, sqlite_enabled):
    qa, context, _, tools = wiki_modules
    raw_body = 'Quartz quota ' + '原' * 9000
    publish(tmp_path, '系统组/Quartz.md', '# 容量\n## 配额\n```md\n### 代码示例\n```\n' + raw_body + '\n连接 10.20.30.40\n')
    wiki = tools.WikiTools(tmp_path, qa.QAIndex([], []))
    store = context.EvidenceStore(tmp_path / 'evidence.sqlite3') if sqlite_enabled else None
    if store:
        store.record('other', [{'evidence_id': 'EV-999', 'doc_id': 'other', 'content': '其他问答'}], 'fixture')
        sqlite_lookups = []
        original_get = store.get

        def tracked_get(question_id, handle):
            sqlite_lookups.append((question_id, handle))
            return original_get(question_id, handle)

        monkeypatch.setattr(store, 'get', tracked_get)
    ai = SimpleNamespace(pi_embedding=None, pi_system_prompt=None, models=[], timeout=20, pi_settings={})

    def run(models, timeout, prompt, question, tool, **options):
        assert 'read_evidence' in options['tool_names'] and '同一条 assistant 文本' in prompt
        initial = options['initial_evidence'][0]
        doc_id = initial['doc_id']
        assert initial['evidence_id'] == 'EV-001' and len(initial['content']) <= 1800
        assert tool('read_evidence', {'evidence_id': 'EV-001'})['content'] == initial['content']
        hit = tool('search_wiki', {'query': 'Quartz quota'})['_evidence_index'][0]
        assert hit['evidence_id'] == 'EV-002' and hit['match_reason'] == '关键词：Quartz quota'
        assert hit['sections'] == ['系统组', '容量', '配额']
        read = tool('read_wiki_doc', {'doc_id': doc_id, 'start_line': 6})
        card = read['_evidence_index'][0]
        assert card['evidence_id'] == 'EV-003' and card['sections'] == hit['sections']
        assert card['lines'] == 'L6-L7' and len(card['preview']) == 220
        one = tool('read_evidence', {'evidence_id': 'EV-003', 'max_chars': 7000})
        two = tool('read_evidence', {'evidence_id': 'EV-003', 'char_offset': one['next_char_offset']})
        assert one['ok'] and one['truncated'] and one['next_char_offset'] == 7000
        assert two['ok'] and not two['truncated'] and two['next_char_offset'] is None
        assert one['content'] + two['content'] == read['text'] and '10.20.30.40' not in two['content']
        assert two['lines'] == 'L6-L7' and two['doc_id'] == doc_id
        assert tool('read_evidence', {'evidence_id': 'EV-999'}) == {
            'ok': False, 'error': 'evidence_not_found', 'available_evidence_ids': ['EV-001', 'EV-002', 'EV-003']}
        assert tool('read_evidence', {'evidence_id': 'EV-003', 'char_offset': -1})['error'] == 'invalid_char_offset'
        return f'已核对容量上限。[wiki:{doc_id}]', 'fixture'

    monkeypatch.setattr(qa.pi_qa, 'run_agent', run)
    assert qa.answer_with_agent('Quartz quota', ai, [], wiki, question_id='q', evidence_store=store)['ok']
    if store:
        assert sqlite_lookups == [('q', 'EV-001'), ('q', 'EV-003'), ('q', 'EV-003')]
        assert len(store.list_for('q')) == 3


@pytest.mark.parametrize('mode', ['disabled', 'timeout', 'probability', 'logit', 'low'])
def test_prose_prefetch_hybrid_score_gate_and_fallback(tmp_path, wiki_modules, monkeypatch, mode):
    qa, _, reranker, tools = wiki_modules
    publish(tmp_path, '跨组/SOP.md', '# 设施运维\n## Quantum quota\nQuantum quota 每账户固定为 42。\n续订时重新计数。\n\n## 其他\n次日巡检。\n')
    publish(tmp_path, '来源组/草稿.md', '# 巡检\nQuantum 属于项目代号。\n')
    publish(tmp_path, '跨组/设计文档.md', '# 分配\nQuantum quota 仅应用于普通账户。\n')
    ranker = reranker.Reranker.from_config({'enabled': mode != 'disabled',
                                          'score_scale': 'logit' if mode == 'logit' else 'probability',
                                          'prefetch_min_score': 0.75})
    wiki = tools.WikiTools(tmp_path, qa.QAIndex([], []), embedding=object(), reranker=ranker)
    vector_calls = []

    def vector(query, limit, group):
        vector_calls.append((query, group))
        doc = next(doc for doc in wiki._catalog() if doc.rel.endswith('SOP.md'))
        source = wiki._source(doc, {})
        return {'results': [wiki._result(doc, source, line=2, snippet='Quantum quota', score=0.87)],
                'sources': [source], 'partial': False}

    monkeypatch.setattr(wiki, '_semantic_candidates', vector)
    if ranker:
        def score(query, docs):
            if mode == 'timeout':
                return None
            if mode == 'low':
                return [0.3] * len(docs)
            scores = (2.0, -1.0) if mode == 'logit' else (0.85, 0.73)
            return [scores[0] if 'SOP' in doc else scores[1] for doc in docs]

        monkeypatch.setattr(ranker, 'rerank', score)
    initial = wiki.initial_evidence('Quantum quota', group_hint='来源组')
    assert vector_calls == [('Quantum quota', '')]
    expected = 0 if mode == 'low' else 2 if mode in ('disabled', 'timeout') else 1
    assert len(initial) == expected
    if initial:
        first = initial[0]
        assert first['path'] == '跨组/SOP.md' and first['lines'] == 'L2-L5'
        assert first['sections'] == ['跨组', '设施运维', 'Quantum quota']
        assert '42' in first['content'] and '续订时重新计数' in first['content'] and '次日巡检' not in first['content']
        assert first['match_reason'].startswith('BM25+向量')
    if mode == 'disabled':
        monkeypatch.setattr(wiki, '_semantic_candidates', lambda *args: {'results': [], 'sources': [], 'partial': False})
        assert wiki.initial_evidence('Quantum tidal migration', group_hint='来源组') == []


def test_prefetch_group_bias_and_total_budget(tmp_path, wiki_modules):
    qa, _, _, tools = wiki_modules
    for group in ('A', 'B', 'C', 'D'):
        publish(tmp_path, f'{group}/设计.md', '# 容量\n' + '无关' * 1000 + ' capacity limit ' + '原文' * 1000)
    wiki = tools.WikiTools(tmp_path, qa.QAIndex([], []))
    got = wiki.initial_evidence('capacity limit', group_hint='D')
    assert len(got) == 3 and got[0]['group'] == 'D'
    assert sum(len(item['content']) for item in got) == 5000
    assert all('capacity limit' in item['content'] for item in got)
