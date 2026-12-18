"""Feishu questions for the team knowledge base, waiting on the Gateway for the intranet team-kb service.

Design: docs/superpowers/specs/2026-11-10-team-knowledge-base.md §5. The Gateway stores only the question and the
final answer; the team-kb service long-polls ``claim``, retrieves and answers on the Worker, and posts the answer back.
Unclaimed questions and claims that time out receive distinct replies.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

QUESTION_PENDING = "pending"
QUESTION_CLAIMED = "claimed"
QUESTION_ANSWERED = "answered"
QUESTION_FAILED = "failed"

CLAIM_TIMEOUT_SECONDS = 60
ANSWER_TIMEOUT_SECONDS = 120
TEAM_KB_TIMEOUT_SECONDS = 150
MAX_QUESTION_CHARS = 500
MAX_ANSWER_CHARS = 3000
MAX_SOURCES = 5
MAX_REFERENCES = 3

# 「问题 浮桥谁测的」「问题：…」; a separator is required so 「问题是 5000 服起不来」 still goes to the planner.
PREFIX = re.compile(r"^\s*问题(?:\s*[:：,，]\s*|\s+|$)")
TABLE_QUESTION_SOURCE = "wecom_table"
# Feishu can leave a mention placeholder in the text. The event handler still verifies the bot's Open ID.
TABLE_PREFIX = re.compile(r"^\s*(?:@_user_[0-9]+\s*)*查表(?:\s*[:：,，]\s*|\s+|$)")
TABLE_UNAVAILABLE = "企微查表暂时不可用，请稍后再试。"
REPLY_HEADER = "📒 组内知识库"
UNAVAILABLE_REPLY = "📒 组内知识库暂时不可用（内网知识库服务没有响应），请稍后再问，或到内网知识库站点搜索。"
CLAIMED_TIMEOUT_REPLY = "📒 这道问题整理超时了，请换个更具体的问法再试，或到内网知识库站点直接搜索。"
FAILED_REPLY = "📒 组内知识库这次没能生成回答，请稍后再问一次，或到内网知识库站点搜索。"


class QuestionError(ValueError):
    """Invalid answer payload."""


def strip_prefix(text: str) -> Optional[str]:
    """The question when the message starts with 「问题」 + space / colon / comma (forces the knowledge base, design §5.7-1)."""
    match = PREFIX.match(text or "")
    if not match:
        return None
    return text[match.end():].strip()


def parse_answer(raw: Any) -> dict[str, Any]:
    """Validate the team-kb service's answer (bounded strings only)."""
    if not isinstance(raw, dict):
        raise QuestionError("answer must be an object")
    ok = bool(raw.get("ok"))
    text = str(raw.get("text") or "").strip()[:MAX_ANSWER_CHARS]
    if ok and not text:
        raise QuestionError("text required when ok")
    sources = []
    for item in (raw.get("sources") or [])[:MAX_SOURCES]:
        if isinstance(item, dict):
            sources.append({key: str(item.get(key) or "")[:200] for key in ("title", "group", "owner", "path")})
    try:
        elapsed_ms = max(0, int(raw.get("elapsed_ms") or 0))
    except (TypeError, ValueError):
        elapsed_ms = 0
    answer = {"ok": ok, "text": text, "sources": sources, "model": str(raw.get("model") or "")[:100],
              "error": str(raw.get("error") or raw.get("reason") or "")[:300], "elapsed_ms": elapsed_ms}
    round_timings = []
    for item in (raw.get("round_timings") or [])[:30]:
        if not isinstance(item, dict):
            continue
        try:
            rnd = max(1, int(item.get("round") or (len(round_timings) + 1)))
            ms = max(0, int(item.get("ms") or 0))
        except (TypeError, ValueError):
            continue
        entry: dict[str, Any] = {"round": rnd, "ms": ms}
        stop = str(item.get("stop") or "")[:32]
        if stop:
            entry["stop"] = stop
        stage = str(item.get("stage") or "")[:20]
        if stage:
            entry["stage"] = stage
        tools = [str(t)[:40] for t in (item.get("tools") or [])[:8] if isinstance(t, str) and t]
        if tools:
            entry["tools"] = tools
        round_timings.append(entry)
    if round_timings:
        answer["round_timings"] = round_timings
    if not ok and raw.get("partial") is True and text and sources:
        answer["partial"] = True
    return answer


def format_reply(answer: dict[str, Any]) -> str:
    if answer["ok"]:
        header = REPLY_HEADER
    elif answer.get("partial"):
        header = f"{REPLY_HEADER}（本次未完成，以下为阶段结果）"
    elif answer.get("model") == "qa-failure-cache" and answer.get("text"):
        return "{}\n\n{}".format(REPLY_HEADER, answer["text"])
    else:
        return FAILED_REPLY
    reply = "{}\n\n{}".format(header, answer["text"])
    named = ["{}（{} · {}）".format(s["title"], s["group"], s["owner"] or "—") for s in answer["sources"] if s["title"]]
    if named:
        reply += "\n\n来源：" + "、".join(named)
    return reply


class TeamKbQuestionStore:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS team_kb_questions (
                    question_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    asked_at INTEGER NOT NULL,
                    claimed_at INTEGER NOT NULL DEFAULT 0,
                    answered_at INTEGER NOT NULL DEFAULT 0,
                    answer TEXT NOT NULL DEFAULT '',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    model TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_team_kb_questions_status ON team_kb_questions (status, asked_at);
                """
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS team_kb_features (path TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', "
                "updated_at INTEGER NOT NULL DEFAULT 0)"
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(team_kb_questions)")}
            if "references_json" not in columns:  # reviewed answers sent along with the question (§5.8)
                conn.execute("ALTER TABLE team_kb_questions ADD COLUMN references_json TEXT NOT NULL DEFAULT '[]'")
            if "source" not in columns:
                conn.execute("ALTER TABLE team_kb_questions ADD COLUMN source TEXT NOT NULL DEFAULT 'team_kb'")
            for column in ("chat_type", "user_id", "thread_id", "root_id", "scope", "group_hint", "user_name"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE team_kb_questions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_questions_source_status ON team_kb_questions (source, status, asked_at)")
            conn.commit()

    def ask(self, question_id: str, chat_id: str, text: str, now: Optional[int] = None, *,
            references: Optional[list[dict[str, Any]]] = None, source: str = "team_kb",
            chat_type: str = "", user_id: str = "", thread_id: str = "", root_id: str = "",
            scope: str | None = None, group_hint: str = "", user_name: str = "") -> bool:
        """Queue a question (keyed by the Feishu message id, so a re-processed message is not asked twice).

        ``references`` are reviewed answers (``{id, question, answer}``) the team-kb answer must prefer.
        ``scope`` is an opaque conversation key. ``group_hint`` is an optional KB group name hint.
        """
        timestamp = int(time.time()) if now is None else now
        refs = [{"id": int(r["id"]), "question": str(r["question"])[:300], "answer": str(r["answer"])[:2000],
                 "stale": bool(r.get("stale"))}
                for r in (references or [])[:MAX_REFERENCES]]
        hint = str(group_hint or "").strip()[:40]
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO team_kb_questions (question_id, chat_id, text, status, asked_at, "
                "references_json, source, chat_type, user_id, thread_id, root_id, scope, group_hint, user_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (question_id, chat_id, text[:MAX_QUESTION_CHARS], QUESTION_PENDING, timestamp,
                 json.dumps(refs, ensure_ascii=False), source, chat_type, user_id, thread_id, root_id, scope or "", hint,
                 str(user_name or "").strip()),
            )
            conn.commit()
            return cursor.rowcount > 0

    def fill_user_name(self, question_id: str, user_name: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE team_kb_questions SET user_name = ? WHERE question_id = ? AND user_name = ''",
                         (user_name, question_id))

    def claim(self, limit: int = 5, now: Optional[int] = None, *, source: str = "team_kb",
              max_age: Optional[int] = None) -> list[dict[str, Any]]:
        timestamp = int(time.time()) if now is None else now
        cutoff = timestamp - max_age if max_age is not None else None
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT question_id, text, asked_at, references_json, scope, group_hint FROM team_kb_questions WHERE source = ? "
                "AND status = ? AND (? IS NULL OR asked_at > ?) ORDER BY asked_at LIMIT ?",
                (source, QUESTION_PENDING, cutoff, cutoff, limit),
            ).fetchall()
            claimed = []
            for row in rows:
                cursor = conn.execute(
                    "UPDATE team_kb_questions SET status = ?, claimed_at = ? WHERE question_id = ? AND status = ?",
                    (QUESTION_CLAIMED, timestamp, row["question_id"], QUESTION_PENDING),
                )
                if cursor.rowcount:
                    item = {"id": row["question_id"], "text": row["text"], "asked_at": row["asked_at"],
                            "references": json.loads(row["references_json"] or "[]")}
                    if row["scope"]:
                        item["scope"] = row["scope"]
                    if row["group_hint"]:
                        item["group_hint"] = row["group_hint"]
                    claimed.append(item)
            conn.commit()
        return claimed

    def finish(self, question_id: str, answer: dict[str, Any], now: Optional[int] = None, *,
               source: str = "team_kb", max_age: Optional[int] = None) -> Optional[dict[str, Any]]:
        """Complete a live claim in the specified queue."""
        timestamp = int(time.time()) if now is None else now
        cutoff = timestamp - max_age if max_age is not None else None
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE team_kb_questions SET status = ?, answered_at = ?, answer = ?, sources_json = ?, model = ?, error = ? "
                "WHERE question_id = ? AND source = ? AND status = ? AND (? IS NULL OR claimed_at > ?)",
                (QUESTION_ANSWERED if answer["ok"] else QUESTION_FAILED, timestamp, answer["text"],
                 json.dumps(answer["sources"], ensure_ascii=False), answer["model"], answer["error"],
                 question_id, source, QUESTION_CLAIMED, cutoff, cutoff),
            )
            conn.commit()
            if cursor.rowcount == 0:
                return None
        return self.get(question_id)

    def expire(self, now: Optional[int] = None, *, claim_timeout: Optional[int] = None,
               answer_timeout: Optional[int] = None, source: str = "team_kb") -> list[dict[str, Any]]:
        """Fail questions nobody claimed or answered in time; returns them so the asker can be told."""
        if claim_timeout is None:
            claim_timeout = TEAM_KB_TIMEOUT_SECONDS if source == "team_kb" else CLAIM_TIMEOUT_SECONDS
        if answer_timeout is None:
            answer_timeout = TEAM_KB_TIMEOUT_SECONDS if source == "team_kb" else ANSWER_TIMEOUT_SECONDS
        timestamp = int(time.time()) if now is None else now
        expired = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT question_id, status FROM team_kb_questions WHERE source = ? AND ((status = ? AND asked_at <= ?) "
                "OR (status = ? AND claimed_at <= ?))",
                (source, QUESTION_PENDING, timestamp - claim_timeout, QUESTION_CLAIMED, timestamp - answer_timeout),
            ).fetchall()
            for row in rows:
                reason = "nobody claimed it" if row["status"] == QUESTION_PENDING else "no answer in time"
                cursor = conn.execute(
                    "UPDATE team_kb_questions SET status = ?, answered_at = ?, error = ? WHERE question_id = ? AND status = ?",
                    (QUESTION_FAILED, timestamp, "timeout: " + reason, row["question_id"], row["status"]),
                )
                if cursor.rowcount:
                    expired.append(row["question_id"])
            conn.commit()
        return [item for item in (self.get(question_id) for question_id in expired) if item]

    def replace_features(self, items: list[dict[str, Any]]) -> int:
        """The team-kb service's current feature list (path, title, last upload time), used to flag stale archives."""
        rows = []
        for item in items:
            path = str(item.get("path") or "")[:300]
            if path:
                try:
                    updated = max(0, int(item.get("updated_at") or 0))
                except (TypeError, ValueError):
                    updated = 0
                rows.append((path, str(item.get("title") or "")[:200], updated))
        with self._connect() as conn:
            conn.execute("DELETE FROM team_kb_features")
            conn.executemany("INSERT OR REPLACE INTO team_kb_features (path, title, updated_at) VALUES (?, ?, ?)", rows)
            conn.commit()
        return len(rows)

    def get(self, question_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM team_kb_questions WHERE question_id = ?", (question_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["sources"] = json.loads(item.pop("sources_json") or "[]")
        item["references"] = json.loads(item.pop("references_json", None) or "[]")
        return item

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path)
        conn.row_factory = sqlite3.Row
        return conn
