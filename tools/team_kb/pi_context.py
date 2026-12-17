"""Scoped SQLite history and model-selected memories for the Wiki Agent."""
from __future__ import annotations

from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import time

import normalize

DEFAULTS = {"context_window": 32000, "reserve_tokens": 2048, "compact_ratio": 0.9,
            "keep_recent_turns": 4, "max_tool_calls": None, "import_reserve_tokens": 4096,
            "max_wiki_retrieval_rounds": 12, "trace_retrieval_decisions": False, "output_judge": "on_error",
            "tool_history_chars": 14000, "keep_recent_tool_rounds": 2}


def settings_from_config(config):
    if not isinstance(config, dict):
        raise ValueError("ai.json 的 pi 必须是对象")
    settings = {key: config.get(key, value) for key, value in DEFAULTS.items()}
    for key, minimum, maximum in (("context_window", 4096, 1000000), ("reserve_tokens", 512, 8192),
                                  ("keep_recent_turns", 1, 12), ("import_reserve_tokens", 512, 8192),
                                  ("tool_history_chars", 0, 1000000), ("keep_recent_tool_rounds", 0, 12)):
        if type(settings[key]) is not int or not minimum <= settings[key] <= maximum:
            raise ValueError(f"ai.json 的 pi.{key} 须为 {minimum}–{maximum} 的整数")
    if type(settings["trace_retrieval_decisions"]) is not bool:
        raise ValueError("ai.json 的 pi.trace_retrieval_decisions 须为布尔值")
    judge_val = settings["output_judge"]
    if type(judge_val) is not bool and judge_val not in ("off", "on_error", "always"):
        raise ValueError("ai.json 的 pi.output_judge 须为布尔值或 off / on_error / always")
    limit = settings["max_tool_calls"]
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("ai.json 的 pi.max_tool_calls 须为正整数或 null")
    rounds = settings["max_wiki_retrieval_rounds"]
    if type(rounds) is not int or rounds < 1:
        raise ValueError("ai.json 的 pi.max_wiki_retrieval_rounds 须为正整数")
    ratio = settings["compact_ratio"]
    if type(ratio) not in (int, float) or not 0.5 <= ratio <= 0.95:
        raise ValueError("ai.json 的 pi.compact_ratio 须在 0.5–0.95 之间")
    if settings["reserve_tokens"] > settings["context_window"] // 2:
        raise ValueError("pi.reserve_tokens 不能超过上下文的一半")
    return settings


def safe(text, limit):
    return normalize.mask_text(text.strip())[:limit]


def import_background_from_config(entries):
    """Read operator-reviewed background scoped to this knowledge base and version."""
    if not isinstance(entries, list) or len(entries) > 64:
        raise ValueError("pi.import_background 须为至多 64 条已审核资料的数组")
    bounds = {"group": 100, "scope": 150, "source": 200, "text": 1000}
    background = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != bounds.keys() or any(
            not isinstance(entry[key], str) or not 1 <= len(entry[key].strip()) <= limit
            for key, limit in bounds.items()
        ):
            raise ValueError("pi.import_background 每条须提供 group、scope、source 和 text")
        background.append({key: safe(entry[key], limit) for key, limit in bounds.items()})
    return tuple(background)


def similarity(left, right):
    if len(left) != len(right):
        return 0
    return sum(a * b for a, b in zip(left, right)) / (math.hypot(*left) * math.hypot(*right) or 1)


class SessionStore:
    def __init__(self, path: Path, scope: str, embedding=None):
        self.path, self.scope, self.embedding = path, scope, embedding
        self.initialize(path)

    @staticmethod
    def initialize(path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with closing(sqlite3.connect(path, timeout=4)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS wiki_turns (
                    seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, question_id TEXT NOT NULL,
                    question TEXT NOT NULL, answer TEXT NOT NULL, UNIQUE(scope, question_id)
                );
                CREATE INDEX IF NOT EXISTS wiki_turns_scope ON wiki_turns(scope, seq);
                CREATE TABLE IF NOT EXISTS wiki_summaries (
                    scope TEXT PRIMARY KEY, through_seq INTEGER NOT NULL, summary TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wiki_turn_extracts (
                    scope TEXT NOT NULL, seq INTEGER NOT NULL, extract TEXT NOT NULL, PRIMARY KEY(scope, seq)
                );
                CREATE TABLE IF NOT EXISTS wiki_memories (
                    scope TEXT NOT NULL, text TEXT NOT NULL, source TEXT NOT NULL,
                    created INTEGER NOT NULL, embedding_id TEXT, vector TEXT,
                    PRIMARY KEY(scope, text)
                );
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=4)

    def history(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT through_seq, summary FROM wiki_summaries WHERE scope=?", (self.scope,)).fetchone()
            through, summary = row or (0, "")
            recent = db.execute("SELECT seq, question, answer FROM wiki_turns WHERE scope=? AND seq>? "
                                "ORDER BY seq DESC LIMIT 49", (self.scope, through)).fetchall()
        return {"summary": summary, "turns": [{"question": q, "answer": a} for _, q, a in reversed(recent[:48])],
                "more": len(recent) > 48}

    def append(self, question_id, question, answer):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO wiki_turns(scope,question_id,question,answer) VALUES(?,?,?,?)",
                       (self.scope, question_id, safe(question, 500), safe(answer, 3000)))

    def compact(self, keep):
        """Store a compact extract of older turns before removing them from request context."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT through_seq, summary FROM wiki_summaries WHERE scope=?", (self.scope,)).fetchone()
            through, summary = row or (0, "")
            cutoff = db.execute("SELECT seq FROM wiki_turns WHERE scope=? ORDER BY seq DESC LIMIT 1 OFFSET ?",
                                (self.scope, keep)).fetchone()
            if cutoff and cutoff[0] > through:
                # Keep each persisted extract, then put only the newest extracts in the prompt.
                db.execute("INSERT OR IGNORE INTO wiki_turn_extracts SELECT scope,seq,"
                           "'问 '||substr(question,1,150)||char(10)||'答 '||substr(answer,1,240) "
                           "FROM wiki_turns WHERE scope=? AND seq>? AND seq<=?", (self.scope, through, cutoff[0]))
                extracts = db.execute("SELECT extract FROM wiki_turn_extracts WHERE scope=? ORDER BY seq DESC LIMIT 6",
                                      (self.scope,)).fetchall()
                summary = "\n".join(row[0] for row in reversed(extracts))
                db.execute("INSERT INTO wiki_summaries VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET "
                           "through_seq=excluded.through_seq, summary=excluded.summary", (self.scope, cutoff[0], summary))
        return self.history()

    def remember(self, text, question_id):
        text = safe(text, 700)
        if not text:
            return {"saved": False}
        identity, vector = None, None
        if self.embedding is not None:
            identity = self.embedding.identity
            vector = json.dumps(self.embedding.embed([text])[0])
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO wiki_memories VALUES(?,?,?,?,?,?)",
                       (self.scope, text, question_id, int(time.time()), identity, vector))
        return {"saved": True, "vectorized": vector is not None}

    def recall(self, query):
        query = safe(query, 500)
        if not query:
            return {"items": []}
        with closing(self.connect()) as db:
            rows = db.execute("SELECT text,source,embedding_id,vector FROM wiki_memories WHERE scope=? "
                              "ORDER BY created DESC LIMIT 200", (self.scope,)).fetchall()
            old_turns = db.execute("SELECT question_id, question, answer FROM wiki_turns WHERE scope=? AND "
                                   "(instr(lower(question), lower(?))>0 OR instr(lower(answer), lower(?))>0) "
                                   "ORDER BY seq DESC LIMIT 4", (self.scope, query, query)).fetchall()
        exact = [row for row in rows if query.casefold() in row[0].casefold()]
        selected = exact[:4]
        if len(selected) < 4 and self.embedding is not None and any(row[2] == self.embedding.identity and row[3] for row in rows):
            target = self.embedding.embed([query])[0]
            scored = [(similarity(target, json.loads(row[3])), row) for row in rows
                      if row[2] == self.embedding.identity and row[3]]
            selected.extend(row for score, row in sorted(scored, key=lambda item: item[0], reverse=True)
                            if score >= 0.4 and row not in exact)
        items = [{"text": row[0], "source_question": row[1]} for row in selected[:4]]
        items.extend({"text": f"问 {question[:150]}\n答 {answer[:240]}", "source_question": question_id}
                     for question_id, question, answer in old_turns[:4 - len(items)])
        return {"items": items}


class EvidenceStore:
    """Host-side SQLite store for raw retrieved document facts outside model context."""

    RETENTION_SECONDS = 7 * 86400
    COLUMNS = ('evidence_id', 'doc_id', 'title', 'path', 'group_name', 'owner', 'tool_name',
               'lines', 'sections', 'match_reason', 'preview', 'content')

    def __init__(self, path: Path):
        self.path = Path(path)
        self.initialize(self.path)

    @staticmethod
    def initialize(path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        SessionStore.initialize(path)
        with closing(sqlite3.connect(path, timeout=4)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS wiki_evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    doc_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    path TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL DEFAULT '',
                    line_range TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS wiki_evidence_qid ON wiki_evidence(question_id, seq);
            """)
            with db:
                db.execute('BEGIN IMMEDIATE')
                columns = {row[1] for row in db.execute('PRAGMA table_info(wiki_evidence)')}
                for name, default in (('evidence_id', ''), ('lines', ''), ('sections', '[]'),
                                      ('match_reason', ''), ('preview', '')):
                    if name not in columns:
                        db.execute(f"ALTER TABLE wiki_evidence ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
                if 'lines' not in columns:
                    db.execute('UPDATE wiki_evidence SET lines=line_range')
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS wiki_evidence_handle "
                           "ON wiki_evidence(question_id, evidence_id) WHERE evidence_id <> ''")

    def record(self, question_id: str, entries: list[dict], tool_name: str, *, now: int | None = None) -> int:
        if not question_id or not entries:
            return 0
        ts = int(time.time()) if now is None else int(now)
        inserted = 0
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            cur_seq = db.execute("SELECT COALESCE(MAX(seq), 0) FROM wiki_evidence WHERE question_id=?",
                                 (question_id,)).fetchone()[0]
            for item in entries:
                doc_id = str(item.get('doc_id') or '')
                lines = safe(str(item.get('lines') or item.get('line_range') or ''), 40)
                content = normalize.mask_text(str(item.get('content') or ''))
                if not doc_id or not content.strip():
                    continue
                cur_seq += 1
                evidence_id = item.get('evidence_id') or f'EV-{cur_seq:03d}'
                sections = [safe(str(section), 120) for section in (item.get('sections') or [])[:12]]
                db.execute(
                    'INSERT INTO wiki_evidence(question_id, seq, doc_id, title, path, group_name, owner, '
                    'tool_name, line_range, content, created_at, evidence_id, lines, sections, match_reason, preview) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (question_id, cur_seq, doc_id, safe(str(item.get('title') or ''), 200),
                     safe(str(item.get('path') or ''), 1024), safe(str(item.get('group') or ''), 160),
                     safe(str(item.get('owner') or ''), 160), tool_name[:40], lines, content, ts,
                     evidence_id, lines, json.dumps(sections, ensure_ascii=False),
                     safe(str(item.get('match_reason') or ''), 300),
                     safe(str(item.get('preview') or ' '.join(content.split())), 220)),
                )
                inserted += 1
            db.execute('DELETE FROM wiki_evidence WHERE created_at < ? AND question_id <> ?',
                       (ts - self.RETENTION_SECONDS, question_id))
        return inserted

    @classmethod
    def _entry(cls, row):
        entry = dict(zip(cls.COLUMNS, row))
        entry['group'] = entry.pop('group_name')
        entry['line_range'] = entry['lines']  # Judge and other older consumers.
        entry['sections'] = json.loads(entry['sections'])
        return entry

    def get(self, question_id: str, evidence_id: str) -> dict | None:
        if not question_id or not evidence_id:
            return None
        with closing(sqlite3.connect(self.path, timeout=4)) as db:
            row = db.execute(
                f"SELECT {', '.join(self.COLUMNS)} FROM wiki_evidence "
                "WHERE question_id=? AND evidence_id=? AND evidence_id <> ''", (question_id, evidence_id),
            ).fetchone()
        return self._entry(row) if row is not None else None

    def ids_for(self, question_id: str) -> list[str]:
        with closing(sqlite3.connect(self.path, timeout=4)) as db:
            return [row[0] for row in db.execute(
                "SELECT evidence_id FROM wiki_evidence WHERE question_id=? AND evidence_id <> '' ORDER BY seq",
                (question_id,))]

    def list_for(self, question_id: str) -> list[dict]:
        if not question_id:
            return []
        with closing(sqlite3.connect(self.path, timeout=4)) as db:
            return [self._entry(row) for row in db.execute(
                f"SELECT {', '.join(self.COLUMNS)} FROM wiki_evidence WHERE question_id=? ORDER BY seq", (question_id,))]
