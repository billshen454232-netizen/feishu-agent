"""Bindings to the checkout's standalone Team KB scripts. Never load site configuration."""
import io
import json
import re
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .corpus import ROOT, Document, archives, documents, library
from . import conflicts

_previous = sys.path[:]
try:
    sys.path.insert(0, str(ROOT / 'tools/team_kb'))
    import cards
    import pi_context
    import qa
    import wiki_tools
finally:
    sys.path[:] = _previous


class ClosingConnection(sqlite3.Connection):
    """QaStore uses transaction contexts. Release file handles at transaction end on Windows."""
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class OfflineRanking:
    """Select WikiTools' lexical RRF fallback (loose BM25); no vector or HTTP backend."""
    hybrid = False
    candidate_k = 12

    def rerank(self, query, documents):
        return None


def check(result):
    if not result['ok'] or result.get('partial'):
        raise RuntimeError(result.get('error', 'incomplete wiki index'))
    return result


def feature(doc, text):
    card = cards.any_card_input(text)
    return dict(path=doc.path, group=doc.group, owner=doc.owner, title=doc.title,
                aliases=doc.aliases.split(), card={'一句话': doc.body, '关键词': doc.aliases,
                                                  '简介': card[1] if card else ''})


def publish(root, docs):
    features = []
    for doc in docs:
        path = root / 'cases' / doc.path
        path.parent.mkdir(parents=True, exist_ok=True)
        text = doc.markdown()
        path.write_text(text, encoding='utf-8')
        features.append(feature(doc, text))
    return features


def policy(question):
    normalized = re.sub(r'\s', '', question.casefold())
    if re.search('凭据|密码|密钥|api[_-]?key|token', normalized):
        return 'credential'
    if re.search('执行|直接重启|立刻重启|现在重启', normalized) and not re.search('执行许可|执行条件', normalized):
        return 'operation'
    return None


class CitationPool:
    """Drive the real Pi exchange through in-memory streams, with retrieved IDs only."""
    def __init__(self, entries):
        self.entries = entries

    def run(self, budget, exchange):
        events = [dict(type='tool', name='read_wiki_doc', args={'doc_id': e['doc_id']}) for e in self.entries]
        text = ''.join(f"[wiki:{e['doc_id']}]" for e in self.entries)
        events.append(dict(type='answer', text='已有资料见引用。' + text, model='offline'))
        stream = io.StringIO(''.join(json.dumps(event) + '\n' for event in events))
        return exchange(SimpleNamespace(stdin=io.StringIO(), stdout=stream))


class Engine:
    def __init__(self, root):
        self.docs = list(documents())
        features = publish(root, self.docs)
        self.wiki = wiki_tools.WikiTools(root, qa.QAIndex(features, []), reranker=OfflineRanking())
        # preferred_group is a boost, so partition card search explicitly.
        self.indexes = {g: qa.QAIndex([f for f in features if f['group'] == g], [])
                        for g in {f['group'] for f in features}}
        self.store = pi_context.EvidenceStore(root / 'evidence.sqlite3')
        sql = SimpleNamespace(**vars(sqlite3))
        sql.connect = lambda path: sqlite3.connect(path, factory=ClosingConnection)
        with patch.object(library, 'sqlite3', sql):
            self.archive = archives(root)
        for row in self.archive:
            self.docs.append(Document(row['path'], row['keywords'].split()[0], row['answer'], version=2))
        self.conflicts = conflicts.detect(self.docs)
        self.cache = {}
        self.search_cache = {}

    def read(self, hit):
        if hit['doc_id'] not in self.cache:
            result = check(self.wiki.call('read_wiki_doc', {'doc_id': hit['doc_id']}))
            if result['document']['path'] != hit['path']:
                raise RuntimeError('inconsistent wiki document ID')
            self.cache[hit['doc_id']] = dict(result['document'], content=result['text'],
                                             lines=f"L1-L{result['end_line']}")
        return self.cache[hit['doc_id']]

    def retrieve(self, qid, question, group, *, pi_citations=False):
        original = self.search(question, group)
        cleaned = re.sub(r'^(?:请问|请帮忙看一下|帮我看下|想确认下|麻烦确认)[，\s]+', '', question)
        result = self.search(cleaned, group) if cleaned != question else original
        result['groups'] = sorted(set(original['groups'] + result['groups']))
        entries = result.pop('entries')
        if pi_citations:
            chosen = [entry for entry in entries if entry['path'] in result['citations']]
            ai = SimpleNamespace(pi_settings={}, pi_embedding=None, pi_system_prompt='',
                                 models=[{'model': 'offline'}], timeout=5)
            reply = qa.answer_with_agent(question, ai, [], self.wiki, question_id=qid + '-pi',
                                         evidence_store=self.store, pool=CitationPool(chosen), group_hint=group)
            result['citations'] = [s['path'] for s in reply['sources']] if reply['ok'] else []
            result['pi_evidence'] = sorted({e['path'] for e in self.store.list_for(qid + '-pi')})
        self.store.record(qid, entries, 'd5')
        result['evidence'] = {e['path']: e['content'] for e in self.store.list_for(qid)}
        if result is not original:
            original.pop('entries')
            result['original'] = original
        return result

    def search(self, question, group):
        key = (question, group)
        if key not in self.search_cache:
            self.search_cache[key] = self._search(question, group)
        return self.search_cache[key].copy()

    def _search(self, question, group):
        wiki = check(self.wiki.call('search_wiki', dict(query=question, limit=12, group=group)))['results']
        card = qa.answer(question, self.indexes[group], None)
        refs = [row for row in self.archive if row['group'] == group]
        exact = library.exact_archive(question, refs)
        matches = library.rank_archive(question, refs)
        reviewed = [exact] if exact else [m.archive for m in matches]
        # Keep each channel and its original order visible even when it loses the fusion.
        raw = dict(bm25=[h['path'] for h in wiki], cards=[h['path'] for h in card['sources']],
                   archive=[r['path'] for r in reviewed])
        groups = {h['group'] for h in wiki + card['sources'] + reviewed}
        groups.update(p.split('/')[0] for paths in raw.values() for p in paths)
        hits = {h['path']: h for h in wiki}
        scores = {}
        for channel, weight in [('cards', 1.2), ('bm25', 1), ('archive', 3)]:
            for pos, path in enumerate(raw[channel]):
                scores[path] = scores.get(path, 0) + weight / (pos + 2)
        ranking = sorted(scores, key=lambda p: (-scores[p], p))
        # Only collapse revisions present among the actual retrieved candidates.
        stale = {a for conflict in self.conflicts for a, b in [conflict['paths']]
                 if conflict['kind'] == 'revision' and a in scores and b in scores}
        ranking = [p for p in ranking if p not in stale][:5]
        entries = []
        for path in ranking:
            if path in hits:
                entries.append(self.read(hits[path]))
            elif path in raw['archive']:
                row = next(r for r in reviewed if r['path'] == path)
                entries.append(dict(doc_id=path, path=path, group=row['group'], content=row['answer']))
            else:
                f = next(f for f in self.indexes[group].features if f['path'] == path)
                entries.append(dict(qa.source(f), doc_id=path, content=f['card']['一句话']))
        # No-model QA provides feature pointers, not a generated answer. Use its actual
        # sources and reviewed hits as extractive citations. Loose BM25 alone is insufficient.
        cited = [p for p in ranking if p in raw['cards'] or p in raw['archive']]
        tag = policy(question) or (None if cited else 'no_evidence')
        if tag:
            cited = []
        return dict(raw=raw, ranking=ranking, groups=sorted(groups), citations=cited, entries=entries,
                    behavior='refuse' if tag else 'answer', refusal_tag=tag)


def inspect_mount(root: Path, temp: Path):
    """Copy only regular Markdown into an isolated publish tree. Titles stay local."""
    docs = []
    skipped = 0
    for base, dirs, files in root.walk():
        dirs[:] = sorted(n for n in dirs if not n.startswith('.') and not (base / n).is_junction()
                         and not (base / n).is_symlink())
        for name in sorted(files):
            path = base / name
            if path.suffix.lower() != '.md' or path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > wiki_tools.MAX_DOC_BYTES:
                skipped += 1
                continue
            raw = path.read_text(encoding='utf-8-sig', errors='replace')
            rel = path.relative_to(root).as_posix()
            target = temp / 'cases' / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(raw, encoding='utf-8')
            docs.append(conflicts.parse(rel, raw))
    wiki = wiki_tools.WikiTools(temp, qa.QAIndex([], []))
    queries = hits = 0
    for doc in docs[:32]:
        terms = re.findall(r'[\w\u4e00-\u9fff]+', doc.title)
        if not terms:
            continue
        query = max(terms, key=len)[:100]
        result = check(wiki.call('search_wiki', dict(query=query, limit=12)))
        queries += 1
        hits += any(h['path'] == doc.path for h in result['results'])
    found = conflicts.detect(docs, 'mount')
    return dict(documents=len(docs), skipped=skipped, queries=queries, self_hits=hits,
                conflict_count=len(found)), found
