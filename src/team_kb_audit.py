"""Gateway storage for nightly Team KB gap-audit queues and triage reports."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, nullcontext
import csv
from html import escape
import io
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Optional

from tools.team_kb.audit_ownership import summarize_askers
from tools.team_kb.normalize import mask_text

from .operation_message import _lark_md_safe, mask_sensitive_operation_data
from .qa_library import (
    ARCHIVE_ACTIVE, ARCHIVE_RETIRED, DOMAIN_TEAM_KB, QA_LIST_FILTERS, QA_UNSATISFIED,
    TEAM_KB_CATEGORY, QaStore, _UNRESOLVED,
)
from .team_kb_questions import strip_prefix

AUDIT_CATEGORIES = frozenset({"gap", "retrieved", "ambiguous", "irrelevant"})
AUDIT_ITEM_STATUSES = frozenset({"open", "reviewing", "covered", "resolved", "dismissed"})
COVERAGE_LABELS = {"doc_update": "文档更新", "weight_optimization": "权重优化"}
COVERAGE_FIELDS = ("coverage_reason", "coverage_doc", "coverage_answer", "coverage_elapsed_ms",
                   "covered_at", "reopened_at", "reopened_by")
_CONFIRM_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:-]+(?:/[^\s<>\"']*)?$")
CHAT_ID_RE = re.compile(r"^oc_[A-Za-z0-9_-]+$")
CHAT_SPLIT_RE = re.compile(r"[\s,，;；]+")
_NON_WORD = re.compile(r"[^\w\u4e00-\u9fff]+")
UNGROUPED = "未分组"


def _audit_norm(question: str) -> str:
    return _NON_WORD.sub('', mask_text(question.strip())[:500].lower())


def _export_md_cell(cell: str) -> str:
    text = re.sub(r"([\\`*\[\]|~])", r"\\\1", escape(cell, quote=False))
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _export_csv_cell(cell: Any) -> Any:
    # Spreadsheet apps can interpret display names and other user-provided text as formulas.
    if isinstance(cell, str) and (cell.startswith(("\t", "\r", "\n")) or cell.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + cell
    return cell


def parse_chat_ids(raw: Any) -> list[str]:
    """Validate and deduplicate Feishu ``oc_...`` chat IDs from a string or iterable."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        tokens = [t.strip() for t in CHAT_SPLIT_RE.split(raw) if t.strip()]
    elif isinstance(raw, (list, tuple)):
        tokens = [str(t or "").strip() for t in raw if str(t or "").strip()]
    else:
        raise AuditError("notify chat_ids must be a list or comma-separated string")
    deduped: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if not CHAT_ID_RE.fullmatch(token):
            raise AuditError(f"无效飞书群 ID：{token}（必须以 oc_ 开头）")
        if token not in seen:
            seen.add(token)
            deduped.append(token)
    return deduped


def build_nightly_report_card(
    saved: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    group_name: str = "",
    confirm_url: str = "",
) -> dict[str, object]:
    """Build a concise Feishu interactive card summarizing a nightly Team KB gap audit."""
    summary = saved.get("summary") or {}
    report_id = str(saved.get("report_id") or "")

    scoped = [
        it for it in items
        if it.get("category") in ("gap", "retrieved")
        and (not group_name or str(it.get("suggested_group") or "") == group_name)
    ]
    scoped.sort(key=lambda it: (-int(it.get("hit_count") or 1), 0 if it.get("category") == "gap" else 1))
    gap_count = sum(1 for it in scoped if it.get("category") == "gap") if group_name else int(summary.get("gap") or 0)
    retrieved_count = sum(1 for it in scoped if it.get("category") == "retrieved") if group_name else int(summary.get("retrieved") or 0)
    ambiguous_count = 0 if group_name else int(summary.get("ambiguous") or 0)
    total_hits = sum(int(it.get("hit_count") or 1) for it in scoped) if group_name else int(summary.get("total_hits") or 0)
    template = "orange" if gap_count > 0 else "turquoise"

    lines: list[str] = []
    for it in scoped[:6]:
        cat = it.get("category")
        label = "缺失资料" if cat == "gap" else ("已补卡提权" if it.get("card_updated") else "已找到")
        hits = int(it.get("hit_count") or 1)
        question = str(it.get("question") or "").replace("\n", " ")[:70]
        extra = ""
        if cat == "gap":
            owner = f" · 提问人：{it['suggested_owner']}" if it.get("suggested_owner") else ""
            extra = f"（归属组：{it.get('suggested_group') or UNGROUPED}{owner}）"
        elif it.get("matched_paths"):
            extra = f"（命中：{it['matched_paths'][0]}）"
        lines.append(f"- **[{label}]** {question}（触发 {hits} 次）{extra}")
    if len(scoped) > 6:
        lines.append(f"- ……其余 {len(scoped) - 6} 项请点击下方按钮前往确认页查看")

    detail = "\n".join(lines) if lines else "暂无待处理项。"
    if group_name:
        summary_line = f"{group_name} 巡检报告 {report_id}：待确认缺失 {gap_count} 项（累计触发 {total_hits} 次）"
        title = f"🌙 知识库夜间巡检 · {group_name}"
        note_text = "请仅在公司内网点击按钮直达对应条目，可上传事实文档或直接填写标准答案。"
    else:
        summary_line = (
            f"巡检报告 {report_id}：缺失 {gap_count} 项 · 已找到/补卡 {retrieved_count} 项"
            f" · 残缺问法 {ambiguous_count} 项（累计触发 {total_hits} 次）"
        )
        title = "🌙 知识库夜间巡检日报"
        note_text = "可在 Gateway 后台「夜间巡检」审核，或点击内网按钮由各组直接补充文档/文本答案。"

    elements: list[dict[str, object]] = [
        {"tag": "div", "text": {"tag": "plain_text", "content": mask_sensitive_operation_data(summary_line)}},
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": _lark_md_safe(mask_sensitive_operation_data(detail))}},
    ]
    clean_url = str(confirm_url or "").strip()
    if clean_url and _CONFIRM_URL_RE.fullmatch(clean_url):
        elements.append({
            "tag": "action",
            "actions": [{
                "tag": "button",
                "text": {"tag": "plain_text", "content": f"打开内网确认页（{group_name or '全部'}）"},
                "type": "primary",
                "url": clean_url,
            }],
        })
    elements.extend([
        {"tag": "hr"},
        {"tag": "note", "elements": [{"tag": "plain_text", "content": note_text}]},
    ])
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


class AuditError(ValueError):
    """Invalid nightly audit payload or item action."""


class _SourceOwnership:
    """Resolve the originating chat and asker using message IDs, never the cited documents."""

    def __init__(self, conn: sqlite3.Connection, *, team_kb_only: bool = False) -> None:
        self.conn = conn
        self.team_kb_only = team_kb_only
        self.tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.group_hints: dict[str, str] = {}
        self.names: dict[str, str] = {}
        if "execution_report_settings" in self.tables:
            row = conn.execute("SELECT value FROM execution_report_settings WHERE key='wiki_group_hints'").fetchone()
            try:
                hints = json.loads(row[0]) if row else {}
            except (ValueError, TypeError):
                hints = {}
            if isinstance(hints, dict):
                self.group_hints = {chat: group.strip() for chat, group in hints.items() if isinstance(group, str)}

    def related(self, primary: str, id_expr: str) -> tuple[str, str]:
        """SQL joins and ownership columns for a QA record (r), question (q) or job (j)."""
        joins = []
        columns = []
        for alias, table, key, fields in (
            ("r", "qa_records", "message_id", ("group_hint", "chat_id", "asker_id", "asker_name", "feedback_user", "feedback_name")),
            ("q", "team_kb_questions", "question_id", ("group_hint", "chat_id", "chat_type", "user_id", "user_name", "error")),
            ("j", "message_jobs", "message_id", ("chat_id", "chat_type", "user_id", "user_name")),
        ):
            available = table in self.tables
            if available and alias != primary:
                joins.append(f"LEFT JOIN {table} {alias} ON {alias}.{key}={id_expr}")
            columns.extend(f"{alias + '.' + field if available else 'NULL'} AS {alias}_{field}" for field in fields)
        return " ".join(joins), ", ".join(columns)

    @staticmethod
    def _first(row: sqlite3.Row, *keys: str) -> str:
        return next((str(row[key]).strip() for key in keys if row[key] and str(row[key]).strip()), "")

    def group(self, row: sqlite3.Row) -> str:
        chat_type = self._first(row, "q_chat_type", "j_chat_type")
        if not chat_type or chat_type == "group":
            # Prefer the current mapping over the snapshot taken when the question arrived.
            mapped_group = self.group_hints.get(self.chat_id(row))
            if mapped_group:
                return mapped_group
        return self._first(row, "r_group_hint", "q_group_hint")

    def chat_id(self, row: sqlite3.Row) -> str:
        return self._first(row, "r_chat_id", "q_chat_id", "j_chat_id")

    def _historical_name(self, user_id: str) -> str:
        if not user_id:
            return ""
        if user_id not in self.names:
            name = ""
            for table, uid, field, timestamp in (
                ("message_jobs", "user_id", "user_name", "updated_at"),
                ("qa_records", "feedback_user", "feedback_name", "feedback_at"),
            ):
                if table not in self.tables:
                    continue
                scoped = self.team_kb_only and table == 'qa_records'
                domain_filter = 'AND domain=? ' if scoped else ''
                row = self.conn.execute(
                    f"SELECT TRIM({field}) FROM {table} WHERE {uid}=? AND TRIM({field})!='' "
                    f"{domain_filter}ORDER BY {timestamp} DESC LIMIT 1", (user_id, DOMAIN_TEAM_KB) if scoped else (user_id,),
                ).fetchone()
                if row:
                    name = row[0]
                    break
            self.names[user_id] = name
        return self.names[user_id]

    def asker(self, row: sqlite3.Row) -> tuple[str, str]:
        user_id = self._first(row, "r_asker_id", "q_user_id", "j_user_id")
        name = self._first(row, "r_asker_name", "q_user_name", "j_user_name")
        name = name or self._historical_name(user_id)
        voter = self._first(row, "r_feedback_user")
        if not name and (not user_id or not voter or voter == user_id):
            name = self._first(row, "r_feedback_name")
        return name or user_id, user_id

    def event_fields(self, row: sqlite3.Row) -> dict[str, str]:
        name, user_id = self.asker(row)
        return {"group": self.group(row), "asker": name, "asker_id": user_id, "chat_id": self.chat_id(row)}

    def by_source_id(self, source_ids: set[str]) -> dict[str, sqlite3.Row]:
        rows: dict[str, sqlite3.Row] = {}
        if self.team_kb_only and 'qa_records' in self.tables:
            # A cross-domain source reference must not resolve even via a question or job join.
            ids = sorted(source_ids)
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ','.join('?' * len(batch))
                source_ids = source_ids.difference(row[0] for row in self.conn.execute(
                    f'SELECT message_id FROM qa_records WHERE domain <> ? AND message_id IN ({placeholders})',
                    (DOMAIN_TEAM_KB, *batch),
                ))
        for alias, table, key, event_at in (
            ('r', 'qa_records', 'message_id', 'COALESCE(NULLIF(r.feedback_at,0), r.created_at)'),
            ('q', 'team_kb_questions', 'question_id', 'COALESCE(NULLIF(q.answered_at,0), q.asked_at)'),
            ('j', 'message_jobs', 'message_id', 'j.created_at'),
        ):
            missing = sorted(source_ids - rows.keys())
            if not missing:
                break
            if table not in self.tables:
                continue
            source_id = f'{alias}.{key}'
            joins, columns = self.related(alias, source_id)
            for start in range(0, len(missing), 500):
                batch = missing[start : start + 500]
                placeholders = ','.join('?' * len(batch))
                found = self.conn.execute(
                    f'SELECT {source_id} AS source_id, {event_at} AS event_at, {columns} '
                    f'FROM {table} {alias} {joins} WHERE {source_id} IN ({placeholders})', batch,
                )
                rows.update((row['source_id'], row) for row in found)
        return rows


class TeamKbAuditStore:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS team_kb_audit_reports (
                    report_id TEXT PRIMARY KEY,
                    run_at INTEGER NOT NULL,
                    window_start INTEGER NOT NULL,
                    window_end INTEGER NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    raw_count INTEGER NOT NULL DEFAULT 0,
                    cluster_count INTEGER NOT NULL DEFAULT 0,
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS team_kb_audit_items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id TEXT NOT NULL,
                    norm_question TEXT NOT NULL DEFAULT '',
                    question TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    failure_types TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL,
                    diagnosis TEXT NOT NULL DEFAULT '',
                    matched_paths_json TEXT NOT NULL DEFAULT '[]',
                    suggested_group TEXT NOT NULL DEFAULT '',
                    suggested_owner TEXT NOT NULL DEFAULT '',
                    sample_answer TEXT NOT NULL DEFAULT '',
                    draft_answer TEXT NOT NULL DEFAULT '',
                    card_updated INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'open',
                    archive_id INTEGER NOT NULL DEFAULT 0,
                    review_id TEXT NOT NULL DEFAULT '',
                    submitted_by TEXT NOT NULL DEFAULT '',
                    submitted_mode TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_items_report_status
                    ON team_kb_audit_items (report_id, status, hit_count DESC);
                CREATE TABLE IF NOT EXISTS team_kb_feedback_coverage (
                    item_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'covered',
                    coverage_reason TEXT NOT NULL DEFAULT '',
                    coverage_doc TEXT NOT NULL DEFAULT '',
                    coverage_answer TEXT NOT NULL DEFAULT '',
                    coverage_elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    covered_at INTEGER NOT NULL DEFAULT 0,
                    reopened_at INTEGER NOT NULL DEFAULT 0,
                    reopened_by TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS team_kb_feedback_review_links (
                    item_id TEXT PRIMARY KEY, review_id TEXT NOT NULL,
                    question TEXT NOT NULL, group_name TEXT NOT NULL, submitter TEXT NOT NULL,
                    doc_path TEXT NOT NULL, previous_status TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_feedback_review_id ON team_kb_feedback_review_links(review_id);
                CREATE TABLE IF NOT EXISTS team_kb_audit_control (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS team_kb_resolved_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_key TEXT NOT NULL UNIQUE,
                    source_type TEXT NOT NULL DEFAULT 'audit',
                    question TEXT NOT NULL,
                    group_name TEXT NOT NULL DEFAULT '',
                    submitter TEXT NOT NULL DEFAULT '',
                    submit_mode TEXT NOT NULL DEFAULT '',
                    doc_path TEXT NOT NULL DEFAULT '',
                    answer_summary TEXT NOT NULL DEFAULT '',
                    resolved_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_resolved_log_time
                    ON team_kb_resolved_log (resolved_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_resolved_log_group
                    ON team_kb_resolved_log (group_name, resolved_at DESC);
                """
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(team_kb_audit_items)")}
            for col, col_def in (
                ("sample_answer", "TEXT NOT NULL DEFAULT ''"),
                ("source_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("review_id", "TEXT NOT NULL DEFAULT ''"),
                ("submitted_by", "TEXT NOT NULL DEFAULT ''"),
                ("submitted_mode", "TEXT NOT NULL DEFAULT ''"),
                ("submitted_doc", "TEXT NOT NULL DEFAULT ''"),
                ("coverage_reason", "TEXT NOT NULL DEFAULT ''"),
                ("coverage_doc", "TEXT NOT NULL DEFAULT ''"),
                ("coverage_answer", "TEXT NOT NULL DEFAULT ''"),
                ("coverage_elapsed_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("covered_at", "INTEGER NOT NULL DEFAULT 0"),
                ("reopened_at", "INTEGER NOT NULL DEFAULT 0"),
                ("reopened_by", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in cols:
                    conn.execute(f"ALTER TABLE team_kb_audit_items ADD COLUMN {col} {col_def}")
            conn.commit()
        self.backfill_audit_ownership()
        self.recompute_ungrouped_audit_items()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _has_table(conn: sqlite3.Connection, name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    def backfill_audit_ownership(self) -> int:
        """Fill pending legacy items only when every matching source agrees on the group."""
        with closing(self._connect()) as conn, conn:
            pending = conn.execute(
                "SELECT i.item_id, i.norm_question, i.question, r.window_start, r.window_end "
                "FROM team_kb_audit_items i LEFT JOIN team_kb_audit_reports r USING (report_id) "
                "WHERE i.source_ids_json='[]' AND i.status IN ('open','reviewing','covered')"
            ).fetchall()
            if not pending:
                return 0
            ownership = _SourceOwnership(conn)
            updates = []
            for items, rows in self._historical_matches(ownership, pending):
                groups = {ownership.group(row) for row in rows}
                if len(groups) != 1:
                    continue
                group = groups.pop()
                if group == UNGROUPED:
                    group = ''
                owner = self._source_owner(ownership, rows)
                source_ids = json.dumps([row['source_id'] for row in rows])
                updates.extend((group, owner, source_ids, item['item_id']) for item in items)
            return conn.executemany(
                "UPDATE team_kb_audit_items SET suggested_group=COALESCE(NULLIF(?, ''), suggested_group), "
                "suggested_owner=COALESCE(NULLIF(?, ''), suggested_owner), source_ids_json=? "
                "WHERE item_id=? AND source_ids_json='[]' AND status IN ('open','reviewing','covered')", updates,
            ).rowcount

    def recompute_ungrouped_audit_items(self) -> int:
        """Assign pending ungrouped items when their surviving sources agree on a group."""
        with closing(self._connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            pending = conn.execute(
                "SELECT i.item_id, i.norm_question, i.question, i.source_ids_json, r.window_start, r.window_end "
                "FROM team_kb_audit_items i LEFT JOIN team_kb_audit_reports r USING (report_id) "
                "WHERE i.status IN ('open','reviewing','covered') "
                "AND (i.suggested_group IS NULL OR TRIM(i.suggested_group) IN ('', ?))", (UNGROUPED,),
            ).fetchall()
            if not pending:
                return 0
            ownership = _SourceOwnership(conn)
            legacy: list[sqlite3.Row] = []
            linked: dict[int, list[str]] = {}
            all_ids: set[str] = set()
            for item in pending:
                try:
                    ids = json.loads((item['source_ids_json'] or '').strip() or '[]')
                except ValueError:
                    continue
                if ids == []:
                    legacy.append(item)
                elif isinstance(ids, list):
                    valid_ids = list(dict.fromkeys(mid for mid in ids if isinstance(mid, str) and mid.strip()))
                    linked[item['item_id']] = valid_ids
                    all_ids.update(valid_ids)

            updates = []

            def add_matches(item_ids: list[int], rows: list[sqlite3.Row], source_ids: str | None = None) -> None:
                groups = {ownership.group(row) for row in rows}
                if len(groups) != 1 or groups & {'', UNGROUPED}:
                    return
                group = groups.pop()
                owner = self._source_owner(ownership, rows)
                updates.extend((group, owner, source_ids, item_id) for item_id in item_ids)

            sources = ownership.by_source_id(all_ids)
            for item_id, ids in linked.items():
                add_matches([item_id], [sources[mid] for mid in ids if mid in sources])
            for items, rows in self._historical_matches(ownership, legacy):
                add_matches([item['item_id'] for item in items], rows, json.dumps([row['source_id'] for row in rows]))
            return conn.executemany(
                "UPDATE team_kb_audit_items SET suggested_group=?, "
                "suggested_owner=CASE WHEN COALESCE(TRIM(suggested_owner), '')='' "
                "AND ? != '' THEN ? ELSE suggested_owner END, source_ids_json=COALESCE(?, source_ids_json) "
                "WHERE item_id=?", ((group, owner, owner, ids, item_id) for group, owner, ids, item_id in updates),
            ).rowcount

    @staticmethod
    def _source_owner(ownership: _SourceOwnership, rows: list[sqlite3.Row]) -> str:
        events = []
        for row in rows:
            name, user_id = ownership.asker(row)
            events.append({'asker': name, 'asker_id': user_id, 'timestamp': row['event_at']})
        return summarize_askers(events)

    def _historical_matches(
        self, ownership: _SourceOwnership, pending: list[sqlite3.Row],
    ) -> Iterator[tuple[list[sqlite3.Row], list[sqlite3.Row]]]:
        by_window: dict[tuple[int, int], dict[str, list[sqlite3.Row]]] = {}
        for item in pending:
            start, end = int(item['window_start'] or 0), int(item['window_end'] or 0)
            window = (start, end) if start and end >= start else (0, 0)
            full_norm = _audit_norm(item['question'])
            norm = item['norm_question']
            # Older reports capped the stored norm at 300 characters. Match the full text when available.
            if not norm or norm == full_norm[:300]:
                norm = full_norm
            if norm:
                by_window.setdefault(window, {}).setdefault(norm, []).append(item)
        for (start, end), items in by_window.items():
            for norm, rows in self._historical_sources(ownership, start, end, set(items)).items():
                yield items[norm], rows

    @staticmethod
    def _historical_sources(ownership: _SourceOwnership, start: int, end: int,
                            norms: set[str]) -> dict[str, list[sqlite3.Row]]:
        by_norm: dict[str, dict[str, sqlite3.Row]] = {}
        for alias, table, key, text, event_at, where, params in (
            ('r', 'qa_records', 'message_id', 'question',
             'COALESCE(NULLIF(r.feedback_at,0), NULLIF(r.reviewed_at,0), r.created_at)', 'r.domain=?', (DOMAIN_TEAM_KB,)),
            ('q', 'team_kb_questions', 'question_id', 'text',
             'COALESCE(NULLIF(q.answered_at,0), q.asked_at)', "q.source='team_kb'", ()),
            ('j', 'message_jobs', 'message_id', 'text', 'j.created_at', '1=1', ()),
        ):
            if table not in ownership.tables:
                continue
            source_id = f'{alias}.{key}'
            joins, columns = ownership.related(alias, source_id)
            if alias == 'j':  # A job's text can differ from the question that actually reached the KB.
                if 'qa_records' in ownership.tables:
                    where += ' AND r.message_id IS NULL'
                if 'team_kb_questions' in ownership.tables:
                    where += ' AND q.question_id IS NULL'
            if end:
                where += f' AND {event_at} BETWEEN ? AND ?'
                params += (start, end)
            rows = ownership.conn.execute(
                f'SELECT {source_id} AS source_id, {alias}.{text} AS text, {event_at} AS event_at, {columns} '
                f'FROM {table} {alias} {joins} WHERE {where}', params,
            )
            for row in rows:
                question = row['text'].strip()
                if alias == 'j':
                    question = strip_prefix(question) or question
                norm = _audit_norm(question)
                if norm in norms:
                    by_norm.setdefault(norm, {}).setdefault(row['source_id'], row)
        return {norm: list(rows.values()) for norm, rows in by_norm.items()}

    def request_run(self, *, now: Optional[int] = None) -> int:
        ts = int(time.time()) if now is None else int(now)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('run_requested_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(ts),),
            )
        return ts

    def get_notify_chats(self) -> list[str]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM team_kb_audit_control WHERE key = 'notify_chat_ids'"
            ).fetchone()
        if not row or not row["value"]:
            return []
        try:
            parsed = json.loads(row["value"])
        except (ValueError, TypeError):
            parsed = row["value"]
        try:
            return parse_chat_ids(parsed)
        except AuditError:
            return []

    def set_notify_chats(self, chat_ids: Any) -> list[str]:
        cleaned = parse_chat_ids(chat_ids)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('notify_chat_ids', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(cleaned, ensure_ascii=False),),
            )
        return cleaned

    def report_items(self, report_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM team_kb_audit_items WHERE report_id = ? "
                "ORDER BY hit_count DESC, item_id ASC LIMIT ?",
                (report_id, limit),
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    @staticmethod
    def _clean_model_items(raw_items: Any, *, require_one_enabled: bool = False) -> list[dict[str, Any]]:
        if not isinstance(raw_items, list):
            raise AuditError("models must be a list")
        cleaned: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for entry in raw_items[:60]:
            if not isinstance(entry, dict):
                raise AuditError("each model entry must be an object")
            name = str(entry.get("model") or "").strip()[:120]
            cid = str(entry.get("channel_id") or "").strip()[:32]
            src = str(entry.get("source") or "").strip()[:120]
            dedup = (name, cid)
            if not name or dedup in seen:
                continue
            seen.add(dedup)
            try:
                priority = int(entry.get("priority", 0))
            except (TypeError, ValueError) as exc:
                raise AuditError(f"模型 {name} 优先级必须是整数") from exc
            if not -1000 <= priority <= 10000:
                raise AuditError(f"模型 {name} 优先级须在 -1000 到 10000 之间")
            enabled = bool(entry.get("enabled", True))
            provider = str(entry.get("provider") or "").strip()
            if provider and provider not in ("openai_compatible", "openai_responses", "claude_messages"):
                raise AuditError(f"不支持的模型协议 {provider!r}")
            item: dict[str, Any] = {"model": name, "priority": priority, "enabled": enabled}
            if cid:
                item["channel_id"] = cid
            if src:
                item["source"] = src
            if provider:
                item["provider"] = provider
            cleaned.append(item)
        if require_one_enabled and cleaned and not any(m["enabled"] for m in cleaned):
            raise AuditError("至少保留一个启用的模型")
        cleaned.sort(key=lambda m: (-int(m["priority"]), m["model"]))
        return cleaned

    @staticmethod
    def _clean_channels(raw_channels: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_channels, list):
            return []
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for ch in raw_channels[:30]:
            if not isinstance(ch, dict):
                continue
            cid = str(ch.get("channel_id") or "").strip()[:32]
            endpoint = str(ch.get("endpoint") or "").strip()[:240]
            if not cid or cid in seen or (endpoint and not endpoint.startswith(("http://", "https://"))):
                continue
            seen.add(cid)
            item_out = {
                "channel_id": cid,
                "label": str(ch.get("label") or "")[:120],
                "endpoint": endpoint,
                "key_hint": str(ch.get("key_hint") or "***")[:32],
                "provider": str(ch.get("provider") or "openai_compatible")[:40],
            }
            conc = ch.get("concurrency")
            if type(conc) is int and 1 <= conc <= 128:
                item_out["concurrency"] = conc
            cleaned.append(item_out)
        return cleaned

    @staticmethod
    def _clean_channel_concurrency(raw_map: Any) -> dict[str, int]:
        if raw_map is None:
            return {}
        if not isinstance(raw_map, dict):
            raise AuditError("channel_concurrency must be an object")
        cleaned: dict[str, int] = {}
        for raw_cid, raw_val in list(raw_map.items())[:40]:
            cid = str(raw_cid or "").strip()[:64]
            if not cid or raw_val is None or raw_val == "":
                continue
            try:
                val = int(raw_val) if not isinstance(raw_val, bool) else -1
            except (TypeError, ValueError):
                raise AuditError("渠道并发上限须为 1–128 的整数") from None
            if not 1 <= val <= 128:
                raise AuditError("渠道并发上限须为 1–128 的整数")
            cleaned[cid] = val
        return cleaned

    @classmethod
    def _clean_model_pools(
        cls,
        raw_pools: Any,
        *,
        fallback_items: Any = None,
        require_one_enabled: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        pool_names = ("main", "subagents", "nightly_audit")
        if raw_pools is None:
            return {
                "main": cls._clean_model_items(fallback_items or [], require_one_enabled=require_one_enabled),
                "subagents": [],
                "nightly_audit": [],
            }
        if not isinstance(raw_pools, dict):
            raise AuditError("pools must be an object")
        cleaned: dict[str, list[dict[str, Any]]] = {}
        for name in pool_names:
            if name in raw_pools:
                cleaned[name] = cls._clean_model_items(raw_pools[name], require_one_enabled=require_one_enabled)
            else:
                cleaned[name] = []
        return cleaned

    def save_reported_models(
        self,
        items: Any = None,
        *,
        applied_version: int = 0,
        pools: Any = None,
        channels: Any = None,
        embedding_model: str = "",
        worker_concurrency: Any = None,
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        cleaned_pools = self._clean_model_pools(pools, fallback_items=items, require_one_enabled=False)
        cleaned_main = cleaned_pools["main"]
        cleaned_channels = self._clean_channels(channels)
        clean_embed = str(embedding_model or "").strip()[:120]
        clean_workers = str(max(1, int(worker_concurrency))) if type(worker_concurrency) is int and 1 <= worker_concurrency <= 128 else ""
        with closing(self._connect()) as conn, conn:
            ctrl = {
                row["key"]: row["value"]
                for row in conn.execute(
                    "SELECT key, value FROM team_kb_audit_control WHERE key IN "
                    "('model_overrides', 'model_overrides_version', 'model_applied_version')"
                )
            }
            pairs = [
                ("reported_models", json.dumps(cleaned_main, ensure_ascii=False)),
                ("reported_model_pools", json.dumps(cleaned_pools, ensure_ascii=False)),
                ("reported_model_channels", json.dumps(cleaned_channels, ensure_ascii=False)),
                ("reported_embedding_model", clean_embed),
                ("reported_models_at", str(ts)),
            ]
            if clean_workers:
                pairs.append(("reported_worker_concurrency", clean_workers))
            for key, value in pairs:
                conn.execute(
                    "INSERT INTO team_kb_audit_control(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
            cur_applied = max(int(ctrl.get("model_applied_version") or 0), max(0, int(applied_version)))
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('model_applied_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(cur_applied),),
            )
        desired_version = int(ctrl.get("model_overrides_version") or 0)
        try:
            overrides = json.loads(ctrl.get("model_overrides") or "[]")
        except (ValueError, TypeError):
            overrides = []
        if not isinstance(overrides, (list, dict)):
            overrides = []
        return {
            "desired_version": desired_version,
            "overrides": overrides,
        }

    @staticmethod
    def _merge_override_list(reported: list[dict[str, Any]], override_list: Any) -> list[dict[str, Any]]:
        merged = [dict(m) for m in reported if isinstance(m, dict)]
        if not isinstance(override_list, list):
            return merged
        by_name = {str(o.get("model") or ""): o for o in override_list if isinstance(o, dict)}
        for m in merged:
            ov = by_name.get(str(m.get("model") or ""))
            if ov:
                m["priority"] = int(ov.get("priority", m.get("priority", 0)))
                m["enabled"] = bool(ov.get("enabled", True))
        merged.sort(key=lambda m: (-int(m.get("priority", 0)), str(m.get("model") or "")))
        return merged

    def get_model_config(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            ctrl = {
                row["key"]: row["value"]
                for row in conn.execute(
                    "SELECT key, value FROM team_kb_audit_control WHERE key IN "
                    "('reported_models', 'reported_model_pools', 'reported_model_channels', 'reported_embedding_model', "
                    "'reported_worker_concurrency', 'reported_models_at', 'model_overrides', 'model_overrides_version', 'model_applied_version')"
                )
            }
        try:
            reported_pools_raw = json.loads(ctrl.get("reported_model_pools") or "null")
        except (ValueError, TypeError):
            reported_pools_raw = None
        try:
            reported_channels_raw = json.loads(ctrl.get("reported_model_channels") or "[]")
        except (ValueError, TypeError):
            reported_channels_raw = []
        try:
            reported_main_raw = json.loads(ctrl.get("reported_models") or "[]")
        except (ValueError, TypeError):
            reported_main_raw = []
        try:
            overrides = json.loads(ctrl.get("model_overrides") or "[]")
        except (ValueError, TypeError):
            overrides = []
        desired_version = int(ctrl.get("model_overrides_version") or 0)
        applied_version = int(ctrl.get("model_applied_version") or 0)
        reported_at = int(ctrl.get("reported_models_at") or 0)
        embedding_model = str(ctrl.get("reported_embedding_model") or "")
        try:
            worker_concurrency = max(1, int(ctrl.get("reported_worker_concurrency") or 12))
        except (TypeError, ValueError):
            worker_concurrency = 12
        channels = [dict(ch) for ch in reported_channels_raw if isinstance(ch, dict)] if isinstance(reported_channels_raw, list) else []
        if isinstance(reported_pools_raw, dict):
            pools = {
                name: [dict(m) for m in (reported_pools_raw.get(name) or []) if isinstance(m, dict)]
                for name in ("main", "subagents", "nightly_audit")
            }
        else:
            pools = {
                "main": [dict(m) for m in reported_main_raw if isinstance(m, dict)],
                "subagents": [],
                "nightly_audit": [],
            }
        if desired_version > applied_version:
            if isinstance(overrides, list):
                pools["main"] = self._merge_override_list(pools["main"], overrides)
            elif isinstance(overrides, dict):
                for name in ("main", "subagents", "nightly_audit"):
                    if name in overrides and isinstance(overrides[name], list):
                        pools[name] = sorted(
                            [dict(m) for m in overrides[name] if isinstance(m, dict)],
                            key=lambda m: (-int(m.get("priority", 0)), str(m.get("model") or "")),
                        )
                ov_conc = overrides.get("channel_concurrency")
                if isinstance(ov_conc, dict):
                    for ch in channels:
                        cid = ch.get("channel_id")
                        if cid in ov_conc:
                            ch["concurrency"] = ov_conc[cid]
                        else:
                            ch.pop("concurrency", None)
        return {
            "pools": pools,
            "models": pools["main"],
            "channels": channels,
            "embedding_model": embedding_model,
            "worker_concurrency": worker_concurrency,
            "desired_version": desired_version,
            "applied_version": applied_version,
            "reported_at": reported_at,
        }

    def set_model_overrides(self, items_or_pools: Any, *, channel_concurrency: Any = None, now: Optional[int] = None) -> dict[str, Any]:
        if isinstance(items_or_pools, dict):
            cleaned_payload: Any = self._clean_model_pools(items_or_pools, require_one_enabled=True)
            if not any(cleaned_payload.values()):
                raise AuditError("请至少保留一个模型配置")
            if channel_concurrency is not None:
                cleaned_payload["channel_concurrency"] = self._clean_channel_concurrency(channel_concurrency)
        elif isinstance(items_or_pools, list):
            cleaned_payload = self._clean_model_items(items_or_pools, require_one_enabled=True)
            if not cleaned_payload:
                raise AuditError("请至少保留一个模型配置")
            if channel_concurrency is not None:
                cleaned_payload = {
                    "main": cleaned_payload,
                    "channel_concurrency": self._clean_channel_concurrency(channel_concurrency),
                }
        else:
            raise AuditError("models must be a list or pool map")
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT value FROM team_kb_audit_control WHERE key = 'model_overrides_version'"
            ).fetchone()
            next_version = int(row["value"] or 0) + 1 if row else 1
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('model_overrides', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(cleaned_payload, ensure_ascii=False),),
            )
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('model_overrides_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(next_version),),
            )
        return self.get_model_config()

    def is_run_requested(self) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM team_kb_audit_control WHERE key = 'run_requested_at'"
            ).fetchone()
        return bool(row and int(row["value"] or 0) > 0)

    def collect_nightly_queue(
        self,
        since_ts: Optional[int] = None,
        *,
        lookback_seconds: int = 86400,
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Collect today's failed questions and thumbs-down answers since ``since_ts`` (or last audit)."""
        end_ts = int(time.time()) if now is None else int(now)
        with closing(self._connect()) as conn:
            ctrl = {
                row["key"]: row["value"]
                for row in conn.execute("SELECT key, value FROM team_kb_audit_control")
            }
            if since_ts is None:
                last_end = int(ctrl.get("last_report_end") or 0)
                start_ts = last_end if last_end > 0 else max(0, end_ts - max(60, int(lookback_seconds)))
            else:
                start_ts = max(0, int(since_ts))
            run_requested = int(ctrl.get("run_requested_at") or 0) > 0

            items: list[dict[str, Any]] = []
            ownership = _SourceOwnership(conn)
            exclude_closed = ''
            if self._has_table(conn, 'qa_records'):
                exclude_closed += " AND r.status IS NOT 'archived' AND r.status IS NOT 'dismissed' "
            if self._has_table(conn, 'qa_archive'):
                exclude_closed += (" AND NOT EXISTS (SELECT 1 FROM qa_archive a WHERE a.source_message_id=q.question_id "
                                   "AND a.status='active') ")
            if self._has_table(conn, "team_kb_questions"):
                joins, columns = ownership.related('q', 'q.question_id')
                rows = conn.execute(
                    f"SELECT q.question_id, q.text, q.asked_at, q.answered_at, q.answer, q.error, {columns} "
                    f"FROM team_kb_questions q {joins} "
                    "WHERE q.source = 'team_kb' AND q.status = 'failed' "
                    "  AND NOT EXISTS (SELECT 1 FROM team_kb_feedback_coverage c WHERE c.item_id=q.question_id AND c.status='covered') "
                    "  AND NOT EXISTS (SELECT 1 FROM team_kb_feedback_review_links l WHERE l.item_id=q.question_id) "
                    f"{exclude_closed}"
                    "  AND COALESCE(NULLIF(q.answered_at, 0), q.asked_at) BETWEEN ? AND ? "
                    "ORDER BY COALESCE(NULLIF(q.answered_at, 0), q.asked_at) ASC",
                    (start_ts, end_ts),
                ).fetchall()
                for row in rows:
                    items.append({
                        "kind": "failed",
                        "id": str(row["question_id"]),
                        "question": str(row["text"] or ""),
                        "answer": str(row["answer"] or ""),
                        "error": str(row["error"] or ""),
                        "timestamp": int(row["answered_at"] or row["asked_at"] or 0),
                        **ownership.event_fields(row),
                    })

            if self._has_table(conn, "qa_records"):
                joins, columns = ownership.related('r', 'r.message_id')
                event_at = 'COALESCE(NULLIF(r.feedback_at, 0), NULLIF(r.reviewed_at, 0), r.created_at)'
                rows = conn.execute(
                    f"SELECT r.message_id, r.question, r.answer, {event_at} AS event_at, {columns} "
                    f"FROM qa_records r {joins} "
                    "WHERE r.domain = ? AND r.feedback = 'down' "
                    "  AND NOT EXISTS (SELECT 1 FROM team_kb_feedback_coverage c WHERE c.item_id=r.message_id AND c.status='covered') "
                    "  AND NOT EXISTS (SELECT 1 FROM team_kb_feedback_review_links l WHERE l.item_id=r.message_id) "
                    f"  AND {event_at} BETWEEN ? AND ? "
                    "  AND r.status NOT IN ('archived', 'dismissed') ORDER BY event_at ASC",
                    (DOMAIN_TEAM_KB, start_ts, end_ts),
                ).fetchall()
                for row in rows:
                    items.append({
                        "kind": "down",
                        "id": str(row["message_id"]),
                        "question": str(row["question"] or ""),
                        "answer": str(row["answer"] or ""),
                        "error": "feedback:down",
                        "timestamp": int(row["event_at"] or 0),
                        **ownership.event_fields(row),
                    })

        return {
            "window_start": start_ts,
            "window_end": end_ts,
            "run_requested": run_requested,
            "items": items,
        }

    def save_report(self, payload: dict[str, Any], *, now: Optional[int] = None) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise AuditError("report payload must be an object")
        ts = int(time.time()) if now is None else int(now)
        report_id = str(payload.get("report_id") or f"audit-{ts}")[:80]
        window_start = int(payload.get("window_start") or 0)
        window_end = int(payload.get("window_end") or ts)
        model = str(payload.get("model") or "")[:120]
        raw_count = max(0, int(payload.get("raw_count") or 0))
        raw_items = payload.get("items") or []
        if not isinstance(raw_items, list):
            raise AuditError("items must be a list")

        cleaned_items: list[dict[str, Any]] = []
        counts = {"gap": 0, "retrieved": 0, "ambiguous": 0, "irrelevant": 0, "cards_updated": 0, "total_hits": 0}
        for entry in raw_items[:200]:
            if not isinstance(entry, dict):
                continue
            question = str(entry.get("question") or "").strip()[:500]
            if not question:
                continue
            category = str(entry.get("category") or "gap").strip()
            if category not in AUDIT_CATEGORIES:
                category = "gap"
            hit_count = max(1, int(entry.get("hit_count") or 1))
            card_updated = 1 if entry.get("card_updated") else 0
            matched_paths = [str(p)[:300] for p in (entry.get("matched_paths") or []) if str(p).strip()][:5]
            raw_ids = entry.get("source_ids")
            source_ids = list(dict.fromkeys(mid for mid in raw_ids if isinstance(mid, str) and mid.strip())) if isinstance(raw_ids, list) else []
            counts[category] += 1
            counts["cards_updated"] += card_updated
            counts["total_hits"] += hit_count
            cleaned_items.append({
                "norm_question": str(entry.get("norm_question") or "")[:300],
                "question": question,
                "hit_count": hit_count,
                "failure_types": str(entry.get("failure_types") or "")[:100],
                "category": category,
                "diagnosis": str(entry.get("diagnosis") or "").strip()[:1000],
                "matched_paths": matched_paths,
                "suggested_group": str(entry.get("suggested_group") or "").strip(),
                "suggested_owner": str(entry.get("suggested_owner") or "").strip(),
                "source_ids": source_ids,
                "sample_answer": str(entry.get("sample_answer") or "").strip()[:3000],
                "draft_answer": str(entry.get("draft_answer") or "").strip()[:3000],
                "card_updated": card_updated,
            })

        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO team_kb_audit_reports (
                    report_id, run_at, window_start, window_end, model, raw_count, cluster_count, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_id) DO UPDATE SET
                    run_at=excluded.run_at, window_start=excluded.window_start, window_end=excluded.window_end,
                    model=excluded.model, raw_count=excluded.raw_count, cluster_count=excluded.cluster_count,
                    summary_json=excluded.summary_json
                """,
                (
                    report_id, ts, window_start, window_end, model, raw_count,
                    len(cleaned_items), json.dumps(counts, ensure_ascii=False),
                ),
            )
            conn.execute("DELETE FROM team_kb_audit_items WHERE report_id = ?", (report_id,))
            boosted_gaps = []
            for entry in cleaned_items:
                init_status = "dismissed" if entry["category"] == "irrelevant" else "open"
                inserted = conn.execute(
                    """
                    INSERT INTO team_kb_audit_items (
                        report_id, norm_question, question, hit_count, failure_types, category,
                        diagnosis, matched_paths_json, suggested_group, suggested_owner, sample_answer, draft_answer,
                        card_updated, status, archive_id, created_at, updated_at, source_ids_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        report_id, entry["norm_question"], entry["question"], entry["hit_count"],
                        entry["failure_types"], entry["category"], entry["diagnosis"],
                        json.dumps(entry["matched_paths"], ensure_ascii=False),
                        entry["suggested_group"], entry["suggested_owner"], entry["sample_answer"], entry["draft_answer"],
                        entry["card_updated"], init_status, ts, ts, json.dumps(entry["source_ids"]),
                    ),
                )
                if entry["category"] == "retrieved" and entry["card_updated"]:
                    boosted_gaps.append({"item_type": "audit", "item_id": inserted.lastrowid,
                                         "question": entry["question"], "group": entry["suggested_group"],
                                         "created_at": ts, "reopened_at": 0, "original_answer": entry["sample_answer"],
                                         "error": entry["failure_types"]})
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('run_requested_at', '0') "
                "ON CONFLICT(key) DO UPDATE SET value='0'"
            )
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('last_report_end', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(window_end),),
            )
        return {"report_id": report_id, "clusters": len(cleaned_items), "summary": counts, "boosted_gaps": boosted_gaps}

    def count_open(self) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM team_kb_audit_items WHERE status = 'open'"
            ).fetchone()
        return int(row[0]) if row else 0

    def latest_report(
        self,
        *,
        status: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            rep = conn.execute(
                "SELECT * FROM team_kb_audit_reports ORDER BY run_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            req_row = conn.execute(
                "SELECT value FROM team_kb_audit_control WHERE key = 'run_requested_at'"
            ).fetchone()
            run_requested = bool(req_row and int(req_row["value"] or 0) > 0)
            notify_chats = self.get_notify_chats()
            if rep is None:
                return {"report": None, "items": [], "total": 0, "open_count": 0, "covered_count": 0, "run_requested": run_requested, "notify_chats": notify_chats}

            report = {
                "report_id": rep["report_id"],
                "run_at": int(rep["run_at"]),
                "window_start": int(rep["window_start"]),
                "window_end": int(rep["window_end"]),
                "model": rep["model"],
                "raw_count": int(rep["raw_count"]),
                "cluster_count": int(rep["cluster_count"]),
                "summary": json.loads(rep["summary_json"] or "{}"),
            }
            clauses = ["1=1"]
            params: list[Any] = []
            if status == "all":
                clauses.append("status != 'dismissed'")
            if status in AUDIT_ITEM_STATUSES:
                clauses.append("status = ?")
                params.append(status)
            if category in AUDIT_CATEGORIES:
                clauses.append("category = ?")
                params.append(category)
            where = " AND ".join(clauses)
            total = int(conn.execute(f"SELECT COUNT(*) FROM team_kb_audit_items WHERE {where}", params).fetchone()[0])
            open_count = int(conn.execute("SELECT COUNT(*) FROM team_kb_audit_items WHERE status = 'open'").fetchone()[0])
            covered_count = conn.execute("SELECT COUNT(*) FROM team_kb_audit_items WHERE status = 'covered'").fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM team_kb_audit_items WHERE {where} "
                "ORDER BY created_at DESC, hit_count DESC, item_id ASC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            items = [self._row_to_item(row) for row in rows]
        return {
            "report": report,
            "items": items,
            "total": total,
            "open_count": open_count,
            "covered_count": covered_count,
            "run_requested": run_requested,
            "notify_chats": notify_chats,
        }

    def decide_item(
        self,
        item_id: int,
        action: str,
        *,
        qa_store: Optional[QaStore] = None,
        answer_override: Optional[str] = None,
        operator: str = "",
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM team_kb_audit_items WHERE item_id = ?", (int(item_id),)).fetchone()
            if row is None:
                raise AuditError("audit item not found")
            item = self._row_to_item(row)
            archive_id = int(item["archive_id"] or 0)
            if action == "accept":
                if qa_store is None:
                    raise AuditError("qa_store unavailable")
                answer = str(answer_override if answer_override is not None else item["draft_answer"]).strip()
                if not answer:
                    raise AuditError("draft answer cannot be empty")
                scripts = ", ".join(Path(p).stem for p in item["matched_paths"])[:300]
                archive_id = qa_store.add_archive(
                    source_message_id="",
                    canonical_question=item["question"][:300],
                    answer=answer[:3000],
                    category=TEAM_KB_CATEGORY,
                    keywords="",
                    scripts=scripts,
                    catalog_digest="",
                    operator=operator[:100] or "nightly-audit",
                    domain=DOMAIN_TEAM_KB,
                    now=ts,
                )
                new_status = "resolved"
            elif action == "resolve":
                new_status = "resolved"
            elif action == "dismiss":
                new_status = "dismissed"
            elif action == "reopen":
                if item["status"] == "covered":
                    return self.reopen_covered_item("audit", item_id, operator=operator, now=ts)
                new_status = "open"
            else:
                raise AuditError("unknown action")

            with conn:
                conn.execute(
                    "UPDATE team_kb_audit_items SET status = ?, archive_id = ?, updated_at = ? WHERE item_id = ?",
                    (new_status, archive_id, ts, int(item_id)),
                )
                if new_status == "resolved":
                    self._upsert_resolved(
                        conn,
                        source_key=f"audit:{int(item_id)}",
                        source_type="audit",
                        question=item["question"],
                        group_name=item["suggested_group"],
                        submitter=operator[:100] or "管理员",
                        submit_mode="text_archive" if action == "accept" else "manual_resolve",
                        doc_path=", ".join(item["matched_paths"]),
                        answer_summary=(answer if action == "accept" else ""),
                        resolved_at=ts,
                    )
        return {"item_id": int(item_id), "status": new_status, "archive_id": archive_id}

    def list_for_confirm(self, *, limit: int = 200) -> dict[str, Any]:
        """Return latest report summary plus all latest-report and still-active items for intranet triage."""
        with closing(self._connect()) as conn:
            rep = conn.execute("SELECT * FROM team_kb_audit_reports ORDER BY run_at DESC, rowid DESC LIMIT 1").fetchone()
            if rep is None:
                return {"report": None, "items": []}
            report = {
                "report_id": rep["report_id"],
                "run_at": int(rep["run_at"]),
                "window_start": int(rep["window_start"]),
                "window_end": int(rep["window_end"]),
                "model": rep["model"],
                "raw_count": int(rep["raw_count"]),
                "cluster_count": int(rep["cluster_count"]),
                "summary": json.loads(rep["summary_json"] or "{}"),
            }
            rows = conn.execute(
                "SELECT * FROM team_kb_audit_items "
                "WHERE report_id = ? OR status IN ('open', 'reviewing') "
                "ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'reviewing' THEN 1 ELSE 2 END, "
                "hit_count DESC, item_id DESC LIMIT ?",
                (rep["report_id"], max(1, min(int(limit), 500))),
            ).fetchall()
            items = [self._row_to_item(row) for row in rows]
        return {"report": report, "items": items}

    def confirm_item(
        self,
        item_id: int,
        *,
        mode: str,
        qa_store: Optional[QaStore] = None,
        answer: str = "",
        canonical_question: str = "",
        review_id: str = "",
        doc_path: str = "",
        operator: str = "",
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Record an intranet confirmation (text_archive, upload_review, or dismiss) against one audit item."""
        ts = int(time.time()) if now is None else int(now)
        clean_op = str(operator or "").strip()[:100]
        clean_doc = str(doc_path or "").strip()[:400]
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM team_kb_audit_items WHERE item_id = ?", (int(item_id),)).fetchone()
            if row is None:
                raise AuditError("audit item not found")
            item = self._row_to_item(row)
            archive_id = int(item["archive_id"] or 0)
            clean_rev = str(review_id or "").strip()[:80]
            clean_answer = ""
            if mode == "text_archive":
                if qa_store is None:
                    raise AuditError("qa_store unavailable")
                clean_answer = str(answer or "").strip()[:3000]
                if not clean_answer:
                    raise AuditError("文本答案不能为空")
                q_text = (str(canonical_question or "").strip() or item["question"])[:300]
                scripts = ", ".join(Path(p).stem for p in item["matched_paths"])[:300]
                archive_id = qa_store.add_archive(
                    source_message_id="",
                    canonical_question=q_text,
                    answer=clean_answer,
                    category=TEAM_KB_CATEGORY,
                    keywords="",
                    scripts=scripts,
                    catalog_digest="",
                    operator=clean_op or "intranet-audit",
                    domain=DOMAIN_TEAM_KB,
                    now=ts,
                )
                new_status = "resolved"
                clean_rev = ""
            elif mode == "upload_review":
                new_status = "reviewing" if clean_rev else "resolved"
            elif mode == "dismiss":
                new_status = "dismissed"
                clean_rev = ""
                clean_doc = ""
            else:
                raise AuditError("unknown confirm mode")
            with conn:
                conn.execute(
                    "UPDATE team_kb_audit_items SET status = ?, archive_id = ?, review_id = ?, "
                    "submitted_by = ?, submitted_mode = ?, submitted_doc = ?, updated_at = ? WHERE item_id = ?",
                    (new_status, archive_id, clean_rev, clean_op, mode, clean_doc, ts, int(item_id)),
                )
                if new_status == "resolved":
                    grp = item["suggested_group"] or (clean_doc.split("/", 1)[0] if "/" in clean_doc else "")
                    self._upsert_resolved(
                        conn,
                        source_key=f"audit:{int(item_id)}",
                        source_type="audit",
                        question=item["question"],
                        group_name=grp,
                        submitter=clean_op or "intranet-audit",
                        submit_mode="upload_doc" if mode == "upload_review" else mode,
                        doc_path=clean_doc,
                        answer_summary=clean_answer,
                        resolved_at=ts,
                    )
            updated = conn.execute("SELECT * FROM team_kb_audit_items WHERE item_id = ?", (int(item_id),)).fetchone()
        return self._row_to_item(updated)

    def _finish_feedback_review(self, conn: sqlite3.Connection, review_id: str, action: str,
                                ts: int, target_path: str = '') -> int:
        links = conn.execute('SELECT * FROM team_kb_feedback_review_links WHERE review_id=?', (review_id,)).fetchall()
        for link in links:
            mid = link['item_id']
            if action == 'reject':
                if link['previous_status']:
                    conn.execute("UPDATE qa_records SET status=?, reviewed_at=? WHERE message_id=? AND status='correcting'",
                                 (link['previous_status'], ts, mid))
                continue
            doc = link['doc_path'] or target_path
            # A failed question may have no QA row yet. Preserve existing down votes and original answers.
            changed = conn.execute(
                "INSERT INTO qa_records(message_id, question, answer, domain, status, created_at, reviewed_at, answer_model) "
                "VALUES (?, ?, ?, ?, 'archived', ?, ?, 'intranet-upload') ON CONFLICT(message_id) DO UPDATE SET "
                "status='archived', reviewed_at=excluded.reviewed_at WHERE qa_records.domain=excluded.domain "
                "AND qa_records.status NOT IN ('archived','dismissed')",
                (mid, link['question'], f'已通过补充文档解决：{doc}', DOMAIN_TEAM_KB, ts, ts))
            if changed.rowcount:
                self._upsert_resolved(conn, source_key=f'feedback:{mid}', source_type='feedback',
                                      question=link['question'], group_name=link['group_name'] or doc.partition('/')[0],
                                      submitter=link['submitter'], submit_mode='upload_doc', doc_path=doc,
                                      answer_summary='', resolved_at=ts)
        conn.execute('DELETE FROM team_kb_feedback_review_links WHERE review_id=?', (review_id,))
        return len(links)

    def on_review_applied(self, review_id: str, *, action: str, ok: bool, now: Optional[int] = None) -> int:
        """Close or reopen linked audit items once an uploaded supplement is approved or rejected."""
        clean_id = str(review_id or "").strip()
        if not clean_id or not ok:
            return 0
        ts = int(time.time()) if now is None else int(now)
        with closing(self._connect()) as conn, conn:
            if action == "approve":
                rows = conn.execute(
                    "SELECT * FROM team_kb_audit_items WHERE review_id = ? AND status = 'reviewing'",
                    (clean_id,),
                ).fetchall()
                rev_doc = ""
                if self._has_table(conn, "team_kb_reviews"):
                    rrow = conn.execute(
                        "SELECT target_path FROM team_kb_reviews WHERE review_id = ?",
                        (clean_id,),
                    ).fetchone()
                    if rrow and rrow["target_path"]:
                        rev_doc = str(rrow["target_path"])
                cur = conn.execute(
                    "UPDATE team_kb_audit_items SET status = 'resolved', "
                    "submitted_doc = CASE WHEN submitted_doc = '' THEN ? ELSE submitted_doc END, "
                    "updated_at = ? WHERE review_id = ? AND status = 'reviewing'",
                    (rev_doc, ts, clean_id),
                )
                for row in rows:
                    doc = str(row["submitted_doc"] or "") if "submitted_doc" in row.keys() else ""
                    doc = doc or rev_doc
                    grp = str(row["suggested_group"] or "") or (doc.split("/", 1)[0] if "/" in doc else "")
                    self._upsert_resolved(
                        conn,
                        source_key=f"audit:{int(row['item_id'])}",
                        source_type="audit",
                        question=str(row["question"] or ""),
                        group_name=grp,
                        submitter=str(row["submitted_by"] or ""),
                        submit_mode="upload_doc",
                        doc_path=doc,
                        answer_summary="",
                        resolved_at=ts,
                    )
                return cur.rowcount + self._finish_feedback_review(conn, clean_id, action, ts, rev_doc)
            if action == "reject":
                cur = conn.execute(
                    "UPDATE team_kb_audit_items SET status = 'open', review_id = '', submitted_by = '', "
                    "submitted_mode = '', submitted_doc = '', updated_at = ? WHERE review_id = ? AND status = 'reviewing'",
                    (ts, clean_id),
                )
                return cur.rowcount + self._finish_feedback_review(conn, clean_id, action, ts)
        return 0

    def recent_feedback_and_failures(
        self,
        *,
        days: int = 0,
        limit: int = 200,
        now: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """List Team KB thumbs-down answers and failed questions with original bot replies (days=0 means all)."""
        ts = int(time.time()) if now is None else int(now)
        raw_days = int(days or 0)
        window_days = 0 if raw_days <= 0 else min(raw_days, 30)
        cutoff = 0 if window_days == 0 else max(0, ts - window_days * 86400)
        cap = max(1, min(int(limit or 200), 300))
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        with closing(self._connect()) as conn:
            ownership = _SourceOwnership(conn)
            has_questions = 'team_kb_questions' in ownership.tables
            has_archive = 'qa_archive' in ownership.tables
            if 'qa_records' in ownership.tables:
                joins, columns = ownership.related('r', 'r.message_id')
                rows = conn.execute(
                    f"SELECT r.*, {columns} FROM qa_records r {joins} "
                    "WHERE r.domain = ? "
                    "  AND r.status != 'dismissed' "
                    "  AND (r.feedback = 'down' OR r.status IN ('correcting', 'imported')) "
                    "  AND COALESCE(NULLIF(r.feedback_at, 0), r.created_at) >= ? "
                    "ORDER BY COALESCE(NULLIF(r.feedback_at, 0), r.created_at) DESC LIMIT ?",
                    (DOMAIN_TEAM_KB, cutoff, cap),
                ).fetchall()
                for row in rows:
                    mid = str(row["message_id"])
                    seen_ids.add(mid)
                    try:
                        parsed_sources = json.loads(row["sources_json"] or "{}")
                    except (ValueError, TypeError):
                        parsed_sources = {}
                    team_sources = parsed_sources.get("team_kb") if isinstance(parsed_sources, dict) else []
                    if not isinstance(team_sources, list):
                        team_sources = []
                    group = ownership.group(row) or UNGROUPED
                    asker, _ = ownership.asker(row)
                    event_at = int(row["feedback_at"] or row["created_at"] or 0)
                    items.append({
                        "id": mid,
                        "kind": "down" if str(row["feedback"] or "") == "down" else "correcting",
                        "question": str(row["question"] or ""),
                        "original_answer": str(row["answer"] or ""),
                        "sources": team_sources,
                        "group": group,
                        "asker": asker,
                        "feedback": str(row["feedback"] or ""),
                        "feedback_user": str(row["feedback_name"] or row["feedback_user"] or ""),
                        "status": str(row["status"] or "pending"),
                        "error": str(row["q_error"] or ""),
                        "answer_model": str(row["answer_model"] or ""),
                        "event_at": event_at,
                    })

            if has_questions:
                dismiss_clause = " AND r.status IS NOT 'dismissed' " if 'qa_records' in ownership.tables else ""
                joins, columns = ownership.related('q', 'q.question_id')
                rows = conn.execute(
                    f"SELECT q.*, {columns} FROM team_kb_questions q {joins} "
                    "WHERE q.source = 'team_kb' AND q.status = 'failed' "
                    "  AND COALESCE(q.error, '') != 'cached_timeout' "
                    f"{dismiss_clause}"
                    "  AND COALESCE(NULLIF(q.answered_at, 0), q.asked_at) >= ? "
                    "ORDER BY COALESCE(NULLIF(q.answered_at, 0), q.asked_at) DESC LIMIT ?",
                    (cutoff, cap),
                ).fetchall()
                for row in rows:
                    qid = str(row["question_id"])
                    if qid in seen_ids:
                        continue
                    seen_ids.add(qid)
                    archived_row = None
                    if has_archive:
                        archived_row = conn.execute(
                            "SELECT 1 FROM qa_archive WHERE source_message_id = ? AND status = 'active' LIMIT 1",
                            (qid,),
                        ).fetchone()
                    try:
                        sources = json.loads(row["sources_json"] or "[]")
                    except (ValueError, TypeError):
                        sources = []
                    if not isinstance(sources, list):
                        sources = []
                    group = ownership.group(row) or UNGROUPED
                    asker, _ = ownership.asker(row)
                    event_at = int(row["answered_at"] or row["asked_at"] or 0)
                    items.append({
                        "id": qid,
                        "kind": "failed",
                        "question": str(row["text"] or ""),
                        "original_answer": str(row["answer"] or ""),
                        "sources": sources,
                        "group": group,
                        "asker": asker,
                        "feedback": "",
                        "feedback_user": "",
                        "status": "archived" if archived_row else "failed",
                        "error": str(row["error"] or ""),
                        "answer_model": str(row["model"] or ""),
                        "event_at": event_at,
                    })

        items.sort(key=lambda it: -int(it.get("event_at") or 0))
        return items[:cap]

    def list_open_gaps(self, limit: int = 200) -> list[dict[str, Any]]:
        cap = max(0, min(int(limit), 1000))
        with closing(self._connect()) as conn:
            gaps = [dict(row) for row in conn.execute(
                "SELECT 'audit' AS item_type, item_id, question, suggested_group AS 'group', created_at, "
                "reopened_at, sample_answer AS original_answer, failure_types AS error, report_id, category, card_updated, "
                "suggested_group, suggested_owner, source_ids_json "
                "FROM team_kb_audit_items WHERE status='open' ORDER BY created_at DESC, item_id DESC LIMIT ?", (cap,)
            )]
            for gap in gaps:
                gap['source_ids'] = json.loads(gap.pop('source_ids_json'))
            feedback = self._query_workbench_feedback(days=0, status='open', group='all', now=int(time.time()),
                                                      offset=0, limit=cap, connection=conn, for_recheck=True)
            for row in feedback['items']:
                gaps.append({'item_type': 'feedback', 'item_id': row['id'], 'created_at': row['event_at'],
                             'reopened_at': row.get('reopened_at', 0),
                             **{key: row[key] for key in ('question', 'group', 'asker', 'original_answer', 'error')}})
        return sorted(gaps, key=lambda g: -g['created_at'])[:cap]

    def mark_items_covered(self, entries: list[dict[str, Any]], *, now: Optional[int] = None) -> int:
        """Revalidate the live workbench state under a single writer lock, including manual returns."""
        ts = int(time.time() if now is None else now)
        marked = 0
        if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
            raise AuditError('invalid coverage batch')
        with closing(self._connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            ids = {str(e.get('item_id')) for e in entries if e.get('item_type') == 'feedback'}
            feedback = {}
            if ids:
                data = self._query_workbench_feedback(days=0, status='open', group='all', now=ts, offset=0,
                                                      limit=len(ids), connection=conn, for_recheck=True, ids=ids)
                feedback = {r['id']: r for r in data['items']}
            for entry in entries:
                kind, mid = entry.get('item_type'), str(entry.get('item_id') or '')
                reason = str(entry.get('reason') or entry.get('coverage_reason') or '')
                if reason not in COVERAGE_LABELS or not mid:
                    continue
                if kind == 'audit':
                    row = conn.execute("SELECT reopened_at FROM team_kb_audit_items WHERE item_id=? AND status='open'",
                                       (mid,)).fetchone()
                    if row is None:
                        continue
                    reopened = row[0]
                elif kind == 'feedback' and mid in feedback:
                    reopened = feedback[mid].get('reopened_at', 0)
                else:
                    continue
                if reopened and (reason != 'doc_update' or int(entry.get('doc_updated_at') or 0) <= reopened):
                    continue
                values = (reason, str(entry.get('coverage_doc') or entry.get('doc') or '')[:500],
                          str(entry.get('coverage_answer') or entry.get('answer') or '')[:3000],
                          max(0, int(entry.get('coverage_elapsed_ms') or entry.get('elapsed_ms') or 0)), ts, ts, mid)
                if kind == 'feedback':
                    conn.execute("INSERT OR IGNORE INTO team_kb_feedback_coverage(item_id,status) VALUES (?, 'open')", (mid,))
                    feedback.pop(mid)
                    table = 'team_kb_feedback_coverage'
                else:
                    table = 'team_kb_audit_items'
                marked += conn.execute(
                    f"UPDATE {table} SET status='covered', coverage_reason=?, coverage_doc=?, coverage_answer=?, "
                    "coverage_elapsed_ms=?, covered_at=?, updated_at=? WHERE item_id=? AND status='open'", values
                ).rowcount
        return marked

    def reopen_covered_item(self, item_type: str, item_id: str | int, *, operator: str = '',
                            now: Optional[int] = None) -> dict[str, Any]:
        ts = int(time.time() if now is None else now)
        table = {'audit': 'team_kb_audit_items', 'feedback': 'team_kb_feedback_coverage'}.get(item_type)
        if not table:
            raise AuditError('invalid item type')
        with closing(self._connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if item_type == 'feedback':
                data = self._query_workbench_feedback(days=0, status='covered', group='all', now=ts, offset=0,
                                                      limit=1, connection=conn, ids={str(item_id)})
                if not data['items']:
                    raise AuditError('条目已处理或未覆盖')
            changed = conn.execute(
                f"UPDATE {table} SET status='open', coverage_reason='', coverage_doc='', coverage_answer='', "
                "coverage_elapsed_ms=0, covered_at=0, reopened_at=?, reopened_by=?, updated_at=? "
                "WHERE item_id=? AND status='covered'", (ts, operator.strip()[:100], ts, item_id)
            )
            if not changed.rowcount:
                raise AuditError('条目已处理或未覆盖')
            row = conn.execute(f'SELECT * FROM {table} WHERE item_id=?', (item_id,)).fetchone()
            return self._row_to_item(row) if item_type == 'audit' else dict(row)

    def workbench_feedback_page(
        self,
        *,
        days: int = 0,
        status: str = "open",
        group: str = "all",
        page: int = 1,
        page_size: int = 15,
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Two-phase server-side paginated query for Team KB feedback & failed items."""
        ts = int(time.time()) if now is None else int(now)
        p = max(1, int(page or 1))
        ps = max(1, min(int(page_size or 15), 50))
        window_days, st_filter, clean_group = self._workbench_feedback_filters(days, status, group)
        data = self._query_workbench_feedback(
            days=window_days, status=st_filter, group=clean_group, now=ts, offset=(p - 1) * ps, limit=ps,
        )
        return {**data, "page": p, "page_size": ps, "days": window_days}

    @staticmethod
    def _workbench_feedback_filters(days: int, status: str, group: Optional[str]) -> tuple[int, str, str]:
        window_days = max(0, min(int(days or 0), 30))
        st_filter = str(status or "open").strip()
        if st_filter not in ("open", "all", "covered", "archived"):
            st_filter = "open"
        return window_days, st_filter, str(group or "").strip() or "all"

    def _query_workbench_feedback(
        self, *, days: int, status: str, group: str, now: int, offset: int, limit: int,
        connection: Optional[sqlite3.Connection] = None, for_recheck: bool = False,
        ids: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        cutoff = max(0, now - days * 86400) if days else 0

        meta_rows: list[tuple[int, str, str, str, str]] = []  # (event_at, src_table, id, status, group)
        seen_ids: set[str] = set()
        with (nullcontext(connection) if connection is not None else closing(self._connect())) as conn:
            ownership = _SourceOwnership(conn)
            has_questions = 'team_kb_questions' in ownership.tables
            has_qa_records = 'qa_records' in ownership.tables
            has_archive = 'qa_archive' in ownership.tables
            archived_qids: set[str] = set()
            if has_archive:
                archived_qids = {
                    str(r[0]) for r in conn.execute(
                        "SELECT DISTINCT source_message_id FROM qa_archive WHERE status = 'active' AND source_message_id != ''"
                    ).fetchall()
                }
            if has_qa_records:
                archived_qids |= {
                    str(r[0]) for r in conn.execute(
                        "SELECT message_id FROM qa_records WHERE domain = ? AND status = 'archived'",
                        (DOMAIN_TEAM_KB,),
                    ).fetchall()
                }
            if has_qa_records:
                joins, columns = ownership.related('r', 'r.message_id')
                rows = conn.execute(
                    f"SELECT r.message_id, r.status, COALESCE(NULLIF(r.feedback_at, 0), r.created_at) AS event_at, "
                    f"{columns} FROM qa_records r {joins} "
                    "WHERE r.domain = ? "
                    "  AND r.status != 'dismissed' "
                    "  AND (r.feedback = 'down' OR r.status IN ('correcting', 'imported')) "
                    "  AND COALESCE(NULLIF(r.feedback_at, 0), r.created_at) >= ?",
                    (DOMAIN_TEAM_KB, cutoff),
                ).fetchall()
                for r in rows:
                    mid = str(r["message_id"])
                    seen_ids.add(mid)
                    grp = ownership.group(r) or UNGROUPED
                    meta_rows.append((int(r["event_at"] or 0), "qa", mid, str(r["status"] or "pending"), grp))
            if has_questions:
                dismiss_clause = " AND r.status IS NOT 'dismissed' " if has_qa_records else ""
                joins, columns = ownership.related('q', 'q.question_id')
                rows = conn.execute(
                    f"SELECT q.question_id, COALESCE(NULLIF(q.answered_at, 0), q.asked_at) AS event_at, {columns} "
                    f"FROM team_kb_questions q {joins} "
                    "WHERE q.source = 'team_kb' AND q.status = 'failed' "
                    "  AND COALESCE(q.error, '') != 'cached_timeout' "
                    f"{dismiss_clause}"
                    "  AND COALESCE(NULLIF(q.answered_at, 0), q.asked_at) >= ?",
                    (cutoff,),
                ).fetchall()
                for r in rows:
                    qid = str(r["question_id"])
                    if qid in seen_ids:
                        continue
                    seen_ids.add(qid)
                    grp = ownership.group(r) or UNGROUPED
                    st_val = "archived" if qid in archived_qids else "failed"
                    meta_rows.append((int(r["event_at"] or 0), "q", qid, st_val, grp))

            covered = {r[0] for r in conn.execute("SELECT item_id FROM team_kb_feedback_coverage WHERE status='covered'")}
            pending = {r[0] for r in conn.execute("SELECT item_id FROM team_kb_feedback_review_links")}
            meta_rows = [(at, src, mid, 'archived' if mid in archived_qids else
                          'correcting' if mid in pending else 'covered' if mid in covered else st, grp)
                         for at, src, mid, st, grp in meta_rows if ids is None or mid in ids]
            open_rows = [m for m in meta_rows if m[3] not in ('archived', 'covered')]
            open_total = len(open_rows)
            covered_total = sum(m[3] == 'covered' for m in meta_rows)
            if status == 'open':
                st_rows = [m for m in open_rows if m[2] not in pending] if for_recheck else open_rows
            elif status == 'all':
                st_rows = meta_rows
            else:
                st_rows = [m for m in meta_rows if m[3] == status]

            group_counts: dict[str, int] = {}
            for _, _, _, _, grp in st_rows:
                group_counts[grp] = group_counts.get(grp, 0) + 1
            total_status = len(st_rows)

            matched = [m for m in st_rows if m[4] == group] if group != "all" else st_rows
            matched.sort(key=lambda m: (-m[0], m[2]))
            total = len(matched)
            selected = matched[offset : offset + limit]

            def load_rows(sql: str, ids: list[str]):
                # Keep export batches within older SQLite bind-parameter limits.
                for start in range(0, len(ids), 500):
                    batch = ids[start : start + 500]
                    placeholders = ",".join("?" * len(batch))
                    yield from conn.execute(f"{sql} IN ({placeholders})", batch)

            qa_ids = [m[2] for m in selected if m[1] == "qa"]
            q_ids = [m[2] for m in selected if m[1] == "q"]
            by_key: dict[tuple[str, str], dict[str, Any]] = {}

            if qa_ids:
                joins, columns = ownership.related('r', 'r.message_id')
                for row in load_rows(f"SELECT r.*, {columns} FROM qa_records r {joins} WHERE r.message_id", qa_ids):
                    mid = str(row["message_id"])
                    try:
                        parsed_sources = json.loads(row["sources_json"] or "{}")
                    except (ValueError, TypeError):
                        parsed_sources = {}
                    team_sources = parsed_sources.get("team_kb") if isinstance(parsed_sources, dict) else []
                    if not isinstance(team_sources, list):
                        team_sources = []
                    asker, _ = ownership.asker(row)
                    by_key[("qa", mid)] = {
                        "id": mid,
                        "kind": "down" if str(row["feedback"] or "") == "down" else "correcting",
                        "question": str(row["question"] or ""),
                        "original_answer": str(row["answer"] or ""),
                        "sources": team_sources,
                        "asker": asker,
                        "feedback": str(row["feedback"] or ""),
                        "feedback_user": str(row["feedback_name"] or row["feedback_user"] or ""),
                        "status": str(row["status"] or "pending"),
                        "error": str(row["q_error"] or ""),
                        "answer_model": str(row["answer_model"] or ""),
                        "event_at": int(row["feedback_at"] or row["created_at"] or 0),
                    }
            if q_ids:
                joins, columns = ownership.related('q', 'q.question_id')
                for row in load_rows(f"SELECT q.*, {columns} FROM team_kb_questions q {joins} WHERE q.question_id", q_ids):
                    qid = str(row["question_id"])
                    try:
                        sources = json.loads(row["sources_json"] or "[]")
                    except (ValueError, TypeError):
                        sources = []
                    if not isinstance(sources, list):
                        sources = []
                    asker, _ = ownership.asker(row)
                    by_key[("q", qid)] = {
                        "id": qid,
                        "kind": "failed",
                        "question": str(row["text"] or ""),
                        "original_answer": str(row["answer"] or ""),
                        "sources": sources,
                        "asker": asker,
                        "feedback": "",
                        "feedback_user": "",
                        "status": "archived" if qid in archived_qids else "failed",
                        "error": str(row["error"] or ""),
                        "answer_model": str(row["model"] or ""),
                        "event_at": int(row["answered_at"] or row["asked_at"] or 0),
                    }

            states = {r['item_id']: r for r in load_rows(
                'SELECT * FROM team_kb_feedback_coverage WHERE item_id', qa_ids + q_ids)}
            items = []
            for _, src, mid, effective, source_group in selected:
                item = by_key.get((src, mid))
                if item is None:
                    continue
                item.update(status=effective, group=source_group)
                if mid in states:
                    fields = COVERAGE_FIELDS if effective == 'covered' else ('reopened_at', 'reopened_by')
                    item.update({key: states[mid][key] for key in fields})
                items.append(item)
        return {
            "items": items,
            "total": total,
            "total_status": total_status,
            "open_count": open_total,
            "covered_count": covered_total,
            "group_counts": group_counts,
        }

    def export_workbench_feedback(
        self, *, fmt: str = "csv", days: int = 0, status: str = "open",
        group: Optional[str] = None, limit: int = 1000,
    ) -> dict[str, Any]:
        now = int(time.time())
        days, status, group = self._workbench_feedback_filters(days, status, group)
        data = self._query_workbench_feedback(
            days=days, status=status, group=group, now=now, offset=0, limit=max(0, int(limit)),
        )
        stamp = time.strftime("%Y%m%d", time.localtime(now))
        headers = [
            "ID", "类型", "状态", "归属组", "提问人", "反馈人", "时间", "问题",
            "当时机器人原回答(原结论)", "引用来源", "失败原因", "回答模型", "覆盖原因",
        ]
        rows = []
        for item in data["items"]:
            sources = (s.get("path") or s.get("title") for s in item["sources"] if isinstance(s, dict))
            event_at = item["event_at"]
            rows.append([
                item["id"], item["kind"], item["status"], item["group"], item["asker"], item["feedback_user"],
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(event_at)) if event_at else "",
                item["question"], item["original_answer"], ", ".join(str(s) for s in sources if s),
                item["error"], item["answer_model"], COVERAGE_LABELS.get(item.get("coverage_reason"), ""),
            ])

        if fmt == "md":
            day_label = f"近 {days} 天" if days else "全部时间"
            status_label = {"open": "待处理", "all": "全部状态", "archived": "已归档", "covered": "已覆盖"}[status]
            group_label = "全部分组" if group == "all" else _export_md_cell(group)
            lines = [
                "# 知识库点踩与异常", "",
                f"筛选范围：{day_label} · {status_label} · {group_label} · 导出 {len(rows)} / {data['total']} 条", "",
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join(["---"] * len(headers)) + " |",
            ]
            lines.extend("| " + " | ".join(_export_md_cell(cell) or "-" for cell in row) + " |" for row in rows)
            content = "\n".join(lines) + "\n"
            media_type = "text/markdown; charset=utf-8"
        else:
            fmt = "csv"
            buf = io.StringIO(newline="")
            writer = csv.writer(buf)
            writer.writerow(headers)
            writer.writerows([_export_csv_cell(cell) for cell in row] for row in rows)
            content = "\ufeff" + buf.getvalue()
            media_type = "text/csv; charset=utf-8"

        return {"ok": True, "content": content, "media_type": media_type, "covered_count": data["covered_count"],
                "filename": f"feedback-anomalies-{stamp}.{fmt}"}

    def workbench_audit_page(
        self,
        *,
        status: str = "open",
        group: str = "all",
        page: int = 1,
        page_size: int = 15,
    ) -> dict[str, Any]:
        """Server-side paginated query for nightly audit items in the intranet workbench."""
        p = max(1, int(page or 1))
        ps = max(1, min(int(page_size or 15), 50))
        st_filter = str(status or "open").strip()
        if st_filter not in ("all", *AUDIT_ITEM_STATUSES):
            st_filter = "open"
        clean_group = str(group or "all").strip()

        with closing(self._connect()) as conn:
            rep = conn.execute("SELECT * FROM team_kb_audit_reports ORDER BY run_at DESC, rowid DESC LIMIT 1").fetchone()
            if rep is None:
                return {
                    "report": None,
                    "summary_counts": {"active": 0, "open": 0, "reviewing": 0, "covered": 0, "resolved": 0, "dismissed": 0},
                    "open_count": 0, "covered_count": 0, "valid_total": 0,
                    "items": [],
                    "total": 0,
                    "total_status": 0,
                    "group_counts": {},
                    "page": p,
                    "page_size": ps,
                }
            report = {
                "report_id": rep["report_id"],
                "run_at": int(rep["run_at"]),
                "window_start": int(rep["window_start"]),
                "window_end": int(rep["window_end"]),
                "model": rep["model"],
                "raw_count": int(rep["raw_count"]),
                "cluster_count": int(rep["cluster_count"]),
                "summary": json.loads(rep["summary_json"] or "{}"),
            }
            base_where = "(report_id = ? OR status IN ('open', 'reviewing', 'covered', 'resolved'))"
            base_params: list[Any] = [rep["report_id"]]

            st_rows = conn.execute(
                f"SELECT status, COUNT(*) AS n FROM team_kb_audit_items WHERE {base_where} GROUP BY status",
                base_params,
            ).fetchall()
            st_map = {str(r["status"]): int(r["n"]) for r in st_rows}
            summary_counts = {
                "open": st_map.get("open", 0),
                "reviewing": st_map.get("reviewing", 0),
                "covered": st_map.get("covered", 0),
                "resolved": st_map.get("resolved", 0),
                "dismissed": st_map.get("dismissed", 0),
            }
            summary_counts["active"] = sum(summary_counts[k] for k in ('open', 'reviewing', 'covered', 'resolved'))

            if st_filter == "all":
                status_where = f"{base_where} AND status != 'dismissed'"
                status_params = list(base_params)
            else:
                status_where = f"{base_where} AND status = ?"
                status_params = [*base_params, st_filter]

            grp_rows = conn.execute(
                f"SELECT COALESCE(NULLIF(TRIM(suggested_group), ''), '未分组') AS grp, COUNT(*) AS n "
                f"FROM team_kb_audit_items WHERE {status_where} GROUP BY grp",
                status_params,
            ).fetchall()
            group_counts = {str(r["grp"]): int(r["n"]) for r in grp_rows}
            total_status = sum(group_counts.values())

            where = status_where
            params = list(status_params)
            if clean_group and clean_group != "all":
                where += " AND COALESCE(NULLIF(TRIM(suggested_group), ''), '未分组') = ?"
                params.append(clean_group)
            total = int(conn.execute(f"SELECT COUNT(*) FROM team_kb_audit_items WHERE {where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM team_kb_audit_items WHERE {where} "
                "ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'reviewing' THEN 1 ELSE 2 END, "
                "hit_count DESC, item_id DESC LIMIT ? OFFSET ?",
                (*params, ps, (p - 1) * ps),
            ).fetchall()
            items = [self._row_to_item(row) for row in rows]
        return {
            "report": report,
            "summary_counts": summary_counts,
            "open_count": summary_counts["open"], "covered_count": summary_counts["covered"],
            "valid_total": summary_counts["active"],
            "items": items,
            "total": total,
            "total_status": total_status,
            "group_counts": group_counts,
            "page": p,
            "page_size": ps,
        }

    def workbench_qa_page(self, *, status: str = 'all', group: str = 'all', q: str = '',
                          page: int = 1, page_size: int = 15) -> dict[str, Any]:
        page, page_size = max(1, page), max(1, min(50, page_size))
        return self._workbench_qa(status, group, q, page, page_size)

    def workbench_qa_export_items(self, *, status: str, group: str, q: str, limit: int) -> dict[str, Any]:
        return self._workbench_qa(status, group, q, 1, limit)

    def _workbench_qa(self, status: str, group: str, q: str, page: int, page_size: int) -> dict[str, Any]:
        archive_filters = {'archive': ARCHIVE_ACTIVE, 'retired': ARCHIVE_RETIRED}
        status_counts = dict.fromkeys(('all', *QA_LIST_FILTERS, *archive_filters), 0)
        if status not in status_counts:
            raise ValueError('未知问答状态')
        group, needle = (group or 'all').strip(), q.strip().casefold()
        is_archive = status in archive_filters
        groups: dict[str, int] = {'all': 0}
        items = []
        offset = (page - 1) * page_size
        qa = QaStore(self.database_path)
        with closing(self._connect()) as conn:
            conn.execute('BEGIN')  # Keep facets and page rows on one snapshot.
            ownership = _SourceOwnership(conn, team_kb_only=True)
            for archive in (False, True):
                table = 'qa_archive' if archive else 'qa_records'
                if table not in ownership.tables:
                    continue
                keys = ('canonical_question', 'answer', 'keywords', 'scripts') if archive else ('question', 'answer')
                id_key = 'archive_id' if archive else 'message_id'
                source_key = 'source_message_id' if archive else id_key
                order = 'hit_count DESC, updated_at DESC, archive_id DESC' if archive else 'created_at DESC, message_id DESC'
                columns = [id_key, 'status']
                columns += ['source_message_id'] if archive else ['feedback']
                if needle:
                    columns += keys
                rows = conn.execute(f'SELECT {", ".join(columns)} FROM {table} WHERE domain = ? ORDER BY {order}',
                                    (DOMAIN_TEAM_KB,)).fetchall()
                sources = ownership.by_source_id({row[source_key] for row in rows if row[source_key]})
                for row in rows:
                    source = sources.get(row[source_key])
                    fields = ownership.event_fields(source) if source is not None else {'group': '', 'asker': ''}
                    owner = fields['group'] or '未分组'
                    if needle:
                        search = [row[key] for key in keys]
                        if not archive:
                            search.append(fields['asker'])
                        if not any(needle in str(text or '').casefold() for text in search):
                            continue
                    if archive:
                        states = ['archive' if row['status'] == ARCHIVE_ACTIVE else 'retired']
                    else:
                        states = ['all', row['status']]
                        if row['feedback'] == 'down' and row['status'] in _UNRESOLVED:
                            states.append(QA_UNSATISFIED)
                    if group in ('all', owner):
                        for state in states:
                            status_counts[state] += 1
                    if status not in states:
                        continue
                    groups['all'] += 1
                    groups[owner] = groups.get(owner, 0) + 1
                    if group not in ('all', owner) or not offset < status_counts[status] <= offset + page_size:
                        continue
                    full_row = conn.execute(f'SELECT * FROM {table} WHERE {id_key} = ? AND domain = ?',
                                            (row[id_key], DOMAIN_TEAM_KB)).fetchone()
                    item = dict(full_row) if archive else qa._record_dict(full_row)
                    item.update(group=owner, asker=fields['asker'])
                    if archive and source is None:
                        item['source_message_id'] = ''
                    if not archive:
                        refs = item['sources'].get('archives', [])
                        if refs and 'qa_archive' in ownership.tables:
                            item['sources']['archives'] = [ref for ref in refs if conn.execute(
                                'SELECT 1 FROM qa_archive WHERE archive_id = ? AND domain = ?', (ref, DOMAIN_TEAM_KB),
                            ).fetchone()]
                        item['revisions'] = [dict(revision) for revision in conn.execute(
                            'SELECT round, correction, answer, model, elapsed_ms, operator, created_at '
                            'FROM qa_revisions WHERE message_id = ? ORDER BY round', (row[id_key],),
                        )]
                    items.append(item)
        if is_archive:
            qa.annotate_team_kb_stale(items)
        return {'ok': True, 'mode': 'archive' if is_archive else 'records', 'items': items,
                'total': status_counts[status], 'page': page, 'page_size': page_size,
                'status_counts': status_counts, 'group_counts': groups}

    def workbench_badge_counts(self, *, now: Optional[int] = None) -> dict[str, int]:
        """Lightweight badge counts for workbench tabs without loading record bodies."""
        with closing(self._connect()) as conn:
            audit_open = int(conn.execute("SELECT COUNT(*) FROM team_kb_audit_items WHERE status = 'open'").fetchone()[0])
            resolved_total = (
                int(conn.execute("SELECT COUNT(*) FROM team_kb_resolved_log").fetchone()[0])
                if self._has_table(conn, "team_kb_resolved_log") else 0
            )
            fb_open = 0
            has_qa = self._has_table(conn, "qa_records")
            has_q = self._has_table(conn, "team_kb_questions")
            has_arc = self._has_table(conn, "qa_archive")
            if has_qa:
                excl_archived = (
                    " AND NOT EXISTS (SELECT 1 FROM qa_archive a WHERE a.source_message_id=qa_records.message_id AND a.status='active')"
                    if has_arc else ""
                )
                fb_open += int(conn.execute(
                    "SELECT COUNT(*) FROM qa_records "
                    "WHERE domain = ? AND status NOT IN ('archived', 'dismissed') "
                    "  AND (feedback = 'down' OR status IN ('correcting', 'imported'))"
                    " AND NOT EXISTS (SELECT 1 FROM team_kb_feedback_coverage c WHERE c.item_id=qa_records.message_id AND c.status='covered')"
                    f"{excl_archived}",
                    (DOMAIN_TEAM_KB,),
                ).fetchone()[0])
            if has_q:
                excl_qa = (
                    " AND NOT EXISTS (SELECT 1 FROM qa_records r WHERE r.message_id = team_kb_questions.question_id AND (r.status IN ('archived', 'dismissed') OR r.feedback = 'down' OR r.status IN ('correcting', 'imported'))) "
                    if has_qa else ""
                )
                excl_arc = (
                    " AND NOT EXISTS (SELECT 1 FROM qa_archive a WHERE a.source_message_id = team_kb_questions.question_id AND a.status = 'active') "
                    if has_arc else ""
                )
                fb_open += int(conn.execute(
                    "SELECT COUNT(*) FROM team_kb_questions "
                    "WHERE source = 'team_kb' AND status = 'failed' "
                    "  AND COALESCE(error, '') != 'cached_timeout'"
                    " AND NOT EXISTS (SELECT 1 FROM team_kb_feedback_coverage c WHERE c.item_id=question_id AND c.status='covered')"
                    f"{excl_qa}{excl_arc}"
                ).fetchone()[0])
        return {"feedback_open": fb_open, "audit_open": audit_open, "resolved_total": resolved_total}

    @staticmethod
    def _upsert_resolved(
        conn: sqlite3.Connection,
        *,
        source_key: str,
        source_type: str,
        question: str,
        group_name: str,
        submitter: str,
        submit_mode: str,
        doc_path: str,
        answer_summary: str,
        resolved_at: int,
    ) -> None:
        conn.execute(
            """
            INSERT INTO team_kb_resolved_log (
                source_key, source_type, question, group_name, submitter, submit_mode,
                doc_path, answer_summary, resolved_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                question=excluded.question,
                group_name=CASE WHEN excluded.group_name != '' THEN excluded.group_name ELSE team_kb_resolved_log.group_name END,
                submitter=CASE WHEN excluded.submitter != '' THEN excluded.submitter ELSE team_kb_resolved_log.submitter END,
                submit_mode=excluded.submit_mode,
                doc_path=CASE WHEN excluded.doc_path != '' THEN excluded.doc_path ELSE team_kb_resolved_log.doc_path END,
                answer_summary=CASE WHEN excluded.answer_summary != '' THEN excluded.answer_summary ELSE team_kb_resolved_log.answer_summary END,
                resolved_at=excluded.resolved_at
            """,
            (
                str(source_key)[:120],
                str(source_type or "audit")[:30],
                str(question or "").strip()[:500],
                str(group_name or "").strip()[:60],
                str(submitter or "").strip()[:100],
                str(submit_mode or "").strip()[:40],
                str(doc_path or "").strip()[:400],
                str(answer_summary or "").strip()[:1000],
                int(resolved_at),
            ),
        )

    def workbench_resolved_page(
        self,
        *,
        days: int = 0,
        group: str = "all",
        submitter: str = "",
        page: int = 1,
        page_size: int = 15,
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Server-side paginated list of resolved Team KB problems with submitter, doc path, and timestamp."""
        ts = int(time.time()) if now is None else int(now)
        raw_days = int(days or 0)
        window_days = 0 if raw_days <= 0 else min(raw_days, 365)
        cutoff = 0 if window_days == 0 else max(0, ts - window_days * 86400)
        p = max(1, int(page or 1))
        ps = max(1, min(int(page_size or 15), 50))
        clean_group = str(group or "all").strip()
        clean_sub = str(submitter or "").strip()

        base_clauses = ["resolved_at >= ?"]
        base_params: list[Any] = [cutoff]
        if clean_sub:
            base_clauses.append("submitter = ?")
            base_params.append(clean_sub)
        base_where = " AND ".join(base_clauses)

        with closing(self._connect()) as conn:
            if not self._has_table(conn, "team_kb_resolved_log"):
                return {
                    "items": [], "total": 0, "total_status": 0, "group_counts": {},
                    "submitters": [], "page": p, "page_size": ps, "days": window_days,
                }
            sub_rows = conn.execute(
                "SELECT DISTINCT submitter FROM team_kb_resolved_log "
                "WHERE resolved_at >= ? AND TRIM(submitter) != '' ORDER BY submitter ASC",
                (cutoff,),
            ).fetchall()
            submitters = [str(r["submitter"]) for r in sub_rows]

            grp_rows = conn.execute(
                f"SELECT COALESCE(NULLIF(TRIM(group_name), ''), '未分组') AS grp, COUNT(*) AS n "
                f"FROM team_kb_resolved_log WHERE {base_where} GROUP BY grp",
                base_params,
            ).fetchall()
            group_counts = {str(r["grp"]): int(r["n"]) for r in grp_rows}
            total_status = sum(group_counts.values())

            where = base_where
            params = list(base_params)
            if clean_group and clean_group != "all":
                if clean_group == "未分组":
                    where += " AND TRIM(COALESCE(group_name, '')) = ''"
                else:
                    where += " AND TRIM(COALESCE(group_name, '')) = ?"
                    params.append(clean_group)
            total = int(conn.execute(f"SELECT COUNT(*) FROM team_kb_resolved_log WHERE {where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM team_kb_resolved_log WHERE {where} "
                "ORDER BY resolved_at DESC, id DESC LIMIT ? OFFSET ?",
                (*params, ps, (p - 1) * ps),
            ).fetchall()
        items = [
            {
                "id": int(r["id"]),
                "source_key": str(r["source_key"]),
                "source_type": str(r["source_type"]),
                "question": str(r["question"]),
                "group_name": str(r["group_name"]),
                "submitter": str(r["submitter"]),
                "submit_mode": str(r["submit_mode"]),
                "doc_path": str(r["doc_path"]),
                "answer_summary": str(r["answer_summary"]),
                "resolved_at": int(r["resolved_at"]),
            }
            for r in rows
        ]
        return {
            "items": items,
            "total": total,
            "total_status": total_status,
            "group_counts": group_counts,
            "submitters": submitters,
            "page": p,
            "page_size": ps,
            "days": window_days,
        }

    def export_resolved(
        self,
        *,
        days: int = 0,
        group: str = "all",
        submitter: str = "",
        fmt: str = "csv",
        now: Optional[int] = None,
    ) -> tuple[str, str, str]:
        ts = int(time.time()) if now is None else int(now)
        raw_days = int(days or 0)
        window_days = 0 if raw_days <= 0 else min(raw_days, 365)
        cutoff = 0 if window_days == 0 else max(0, ts - window_days * 86400)
        clean_group = str(group or "all").strip()
        clean_sub = str(submitter or "").strip()

        clauses = ["resolved_at >= ?"]
        params: list[Any] = [cutoff]
        if clean_sub:
            clauses.append("submitter = ?")
            params.append(clean_sub)
        if clean_group and clean_group != "all":
            if clean_group == "未分组":
                clauses.append("TRIM(COALESCE(group_name, '')) = ''")
            else:
                clauses.append("TRIM(COALESCE(group_name, '')) = ?")
                params.append(clean_group)
        where = " AND ".join(clauses)
        with closing(self._connect()) as conn:
            rows = (
                conn.execute(
                    f"SELECT * FROM team_kb_resolved_log WHERE {where} ORDER BY resolved_at DESC, id DESC LIMIT 2000",
                    params,
                ).fetchall()
                if self._has_table(conn, "team_kb_resolved_log") else []
            )

        src_map = {"audit": "夜间巡检", "feedback": "点踩/异常", "archive": "知识归档"}
        mode_map = {"text_archive": "标准答案归档", "upload_doc": "提交文档", "doc_draft": "生成文档", "manual_resolve": "人工标已补录"}
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
        if fmt == "md":
            lines = [f"# 知识库已处理问题记录（共 {len(rows)} 条）", ""]
            lines.append("| # | 来源 | 已解决问题 | 归属组 | 提交者 | 处理方式 | 提交文档 | 提交时间 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
            for r in rows:
                t_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(r["resolved_at"])))
                cells = [
                    str(r["id"]),
                    src_map.get(str(r["source_type"]), str(r["source_type"])),
                    str(r["question"]).replace("|", "/").replace("\n", " "),
                    str(r["group_name"] or "-"),
                    str(r["submitter"] or "-"),
                    mode_map.get(str(r["submit_mode"]), str(r["submit_mode"]) or "-"),
                    str(r["doc_path"] or "-").replace("|", "/"),
                    t_str,
                ]
                lines.append("| " + " | ".join(cells) + " |")
            return "\n".join(lines) + "\n", "text/markdown; charset=utf-8", f"resolved-problems-{stamp}.md"

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "来源", "已解决问题", "归属组", "提交者", "处理方式", "提交文档", "补充答案摘要", "提交时间"])
        for r in rows:
            t_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(r["resolved_at"])))
            writer.writerow([
                int(r["id"]),
                src_map.get(str(r["source_type"]), str(r["source_type"])),
                str(r["question"]),
                str(r["group_name"]),
                str(r["submitter"]),
                mode_map.get(str(r["submit_mode"]), str(r["submit_mode"])),
                str(r["doc_path"]),
                str(r["answer_summary"]),
                t_str,
            ])
        return "\ufeff" + buf.getvalue(), "text/csv; charset=utf-8", f"resolved-problems-{stamp}.csv"

    def resolve_feedback_item(
        self,
        message_id: str,
        *,
        mode: str,
        qa_store: Optional[QaStore] = None,
        answer: str = "",
        canonical_question: str = "",
        review_id: str = "",
        doc_path: str = "",
        operator: str = "",
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Resolve or attach a pending document to a recent thumbs-down/failed Team KB item."""
        mid = str(message_id or "").strip()
        if not mid or qa_store is None:
            raise AuditError("invalid feedback item or qa_store unavailable")
        ts = int(time.time()) if now is None else int(now)
        clean_op = str(operator or "").strip()[:100] or "intranet-member"
        clean_doc = str(doc_path or "").strip()[:400]
        rec = qa_store.get_record(mid)
        with closing(self._connect()) as conn:
            ownership = _SourceOwnership(conn)
            alias, table, key = ('r', 'qa_records', 'message_id') if rec is not None else (
                'q', 'team_kb_questions', 'question_id')
            if table not in ownership.tables:
                raise AuditError("feedback item not found")
            joins, columns = ownership.related(alias, f'{alias}.{key}')
            row = conn.execute(f'SELECT {alias}.*, {columns} FROM {table} {alias} {joins} WHERE {alias}.{key}=?',
                               (mid,)).fetchone()
            if row is None:
                raise AuditError("feedback item not found")
            source = ownership.event_fields(row)
        q_row = row if rec is None else None
        orig_q = str(row['question'] if rec is not None else row['text'])
        q_text = (str(canonical_question or "").strip() or orig_q)[:300]
        inferred_group = source['group']
        source_metadata = dict(asker_id=source['asker_id'], asker_name=source['asker'],
                               chat_id=source['chat_id'], group_hint=inferred_group)

        if mode == "text_archive":
            clean_ans = str(answer or "").strip()[:3000]
            if not clean_ans:
                raise AuditError("文本答案不能为空")
            archive_id = qa_store.add_archive(
                source_message_id=mid,
                canonical_question=q_text,
                answer=clean_ans,
                category=TEAM_KB_CATEGORY,
                keywords="",
                scripts="",
                catalog_digest="",
                operator=clean_op,
                domain=DOMAIN_TEAM_KB,
                now=ts,
            )
            if rec is not None:
                qa_store.set_record_status(mid, "archived", now=ts)
            with closing(self._connect()) as conn, conn:
                self._upsert_resolved(
                    conn,
                    source_key=f"feedback:{mid}",
                    source_type="feedback",
                    question=orig_q,
                    group_name=inferred_group,
                    submitter=clean_op,
                    submit_mode="text_archive",
                    doc_path="",
                    answer_summary=clean_ans,
                    resolved_at=ts,
                )
            return {"id": mid, "status": "archived", "archive_id": archive_id, "submitted_by": clean_op}
        if mode == "upload_review":
            clean_rev = str(review_id or "").strip()[:80]
            if rec is not None:
                doc_label = f"（文档：{clean_doc}）" if clean_doc else ""
                note = f"内网组员上传补充文档{doc_label}（审核单：{clean_rev or '已直接入库'}，提交人：{clean_op}）"
                qa_store.add_revision(
                    mid,
                    note,
                    note,
                    model="intranet-upload",
                    elapsed_ms=0,
                    operator=clean_op,
                    status="correcting" if clean_rev else "archived",
                    now=ts,
                )
            elif not clean_rev:
                qa_store.record(
                    mid,
                    orig_q,
                    f"已通过补充文档解决：{clean_doc}" if clean_doc else "已通过补充文档解决",
                    sources={"team_kb": []},
                    model="intranet-upload",
                    elapsed_ms=0,
                    status="archived",
                    domain=DOMAIN_TEAM_KB,
                    now=ts,
                    **source_metadata,
                )
            with closing(self._connect()) as conn, conn:
                if clean_rev:
                    conn.execute(
                        'INSERT INTO team_kb_feedback_review_links(item_id,review_id,question,group_name,submitter,doc_path,previous_status) '
                        'VALUES (?,?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET review_id=excluded.review_id, '
                        'group_name=excluded.group_name, submitter=excluded.submitter, doc_path=excluded.doc_path',
                        (mid, clean_rev, orig_q, inferred_group, clean_op, clean_doc, rec['status'] if rec else ''))
                    conn.execute("DELETE FROM team_kb_feedback_coverage WHERE item_id=? AND status='covered'", (mid,))
                    # The upload may have been reviewed before the confirmation request arrived.
                    if self._has_table(conn, 'team_kb_reviews'):
                        applied = conn.execute('SELECT status,target_path FROM team_kb_reviews WHERE review_id=? AND apply_ok=1 AND applied_at>0',
                                               (clean_rev,)).fetchone()
                        if applied:
                            action = 'approve' if applied['status'] == 'approved' else 'reject'
                            self._finish_feedback_review(conn, clean_rev, action, ts, applied['target_path'])
                            return {'id': mid, 'status': 'archived' if action == 'approve' else 'open', 'review_id': clean_rev}
                else:
                    conn.execute('DELETE FROM team_kb_feedback_review_links WHERE item_id=?', (mid,))
                    self._upsert_resolved(
                        conn,
                        source_key=f"feedback:{mid}",
                        source_type="feedback",
                        question=orig_q,
                        group_name=inferred_group,
                        submitter=clean_op,
                        submit_mode="upload_doc",
                        doc_path=clean_doc,
                        answer_summary="",
                        resolved_at=ts,
                    )
            return {"id": mid, "status": "correcting" if clean_rev else "archived", "review_id": clean_rev, "doc_path": clean_doc, "submitted_by": clean_op}
        if mode == "dismiss":
            if rec is not None:
                qa_store.set_record_status(mid, "dismissed", now=ts)
            else:
                qa_store.record(
                    mid,
                    orig_q,
                    str(q_row["answer"] or ""),
                    sources={"team_kb": []},
                    model="intranet-dismiss",
                    elapsed_ms=0,
                    status="dismissed",
                    domain=DOMAIN_TEAM_KB,
                    now=ts,
                    **source_metadata,
                )
            return {"id": mid, "status": "dismissed", "submitted_by": clean_op}
        raise AuditError("unknown confirm mode")

    def export_report(
        self,
        *,
        status: Optional[str] = None,
        fmt: str = "csv",
        group: Optional[str] = None,
        include_counts: bool = False,
    ) -> tuple[str, str, str] | dict[str, Any]:
        data = self.latest_report(status=status if status in AUDIT_ITEM_STATUSES else 'all', limit=500, offset=0)

        def output(content, media_type, filename):
            if include_counts:
                return {'ok': True, 'content': content, 'media_type': media_type, 'filename': filename,
                        'covered_count': data['covered_count'], 'open_count': data['open_count']}
            return content, media_type, filename

        report = data.get("report")
        report_id = (report or {}).get("report_id") or "empty"
        items = data.get("items") or []
        clean_group = str(group or "").strip()
        if clean_group and clean_group != "all":
            if clean_group == "未分组":
                items = [it for it in items if not str(it.get("suggested_group") or "").strip()]
            else:
                items = [it for it in items if str(it.get("suggested_group") or "").strip() == clean_group]
        if fmt == "md":
            lines = [f"# 知识库夜间巡检结果（{report_id}）", ""]
            if report:
                s = report.get("summary") or {}
                lines.append(f"模型：`{report.get('model') or '-'}` ｜ 缺失 {s.get('gap', 0)} · 补卡 {s.get('retrieved', 0)} · 残缺 {s.get('ambiguous', 0)}")
                lines.append("")
            lines.append("| # | 状态 | 分类 | 触发 | 归属组 | 提问人 | 问题 | 上次原回答(原结论) | AI 诊断 | 候选回答 | 提交人 | 覆盖原因 |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
            for it in items:
                row_cells = [
                    str(it["item_id"]), it["status"], it["category"], str(it["hit_count"]),
                    _export_md_cell(it["suggested_group"] or UNGROUPED), _export_md_cell(it["suggested_owner"]) or "-",
                    it["question"].replace("|", "/").replace("\n", " "),
                    (it.get("sample_answer") or "-").replace("|", "/").replace("\n", " "),
                    it["diagnosis"].replace("|", "/").replace("\n", " "),
                    (it.get("draft_answer") or "-").replace("|", "/").replace("\n", " "),
                    it["submitted_by"] or "-", COVERAGE_LABELS.get(it["coverage_reason"], "-"),
                ]
                lines.append("| " + " | ".join(row_cells) + " |")
            return output("\n".join(lines) + "\n", "text/markdown; charset=utf-8", f"nightly-audit-{report_id}.md")

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "ID", "报告批次", "状态", "分类", "触发次数", "故障类型", "归属组", "提问人",
            "问题", "原回答(原结论)", "AI诊断", "命中文档", "候选回答", "提交人", "提交方式", "关联审核ID", "覆盖原因",
        ])
        for it in items:
            writer.writerow([
                it["item_id"], it["report_id"], it["status"], it["category"], it["hit_count"],
                it["failure_types"], _export_csv_cell(it["suggested_group"] or UNGROUPED), _export_csv_cell(it["suggested_owner"]),
                it["question"], it.get("sample_answer") or "", it["diagnosis"], ", ".join(it["matched_paths"]),
                it["draft_answer"], it["submitted_by"], it["submitted_mode"], it["review_id"],
                COVERAGE_LABELS.get(it["coverage_reason"], ""),
            ])
        return output("\ufeff" + buf.getvalue(), "text/csv; charset=utf-8", f"nightly-audit-{report_id}.csv")

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "item_id": int(row["item_id"]),
            "report_id": row["report_id"],
            **{key: row[key] for key in COVERAGE_FIELDS},
            "norm_question": row["norm_question"],
            "question": row["question"],
            "hit_count": int(row["hit_count"]),
            "failure_types": row["failure_types"],
            "category": row["category"],
            "diagnosis": row["diagnosis"],
            "matched_paths": json.loads(row["matched_paths_json"] or "[]"),
            "source_ids": json.loads(row["source_ids_json"]),
            "suggested_group": row["suggested_group"],
            "suggested_owner": row["suggested_owner"],
            "sample_answer": str(row["sample_answer"] or "") if "sample_answer" in keys else "",
            "draft_answer": row["draft_answer"],
            "card_updated": bool(row["card_updated"]),
            "status": row["status"],
            "archive_id": int(row["archive_id"] or 0),
            "review_id": str(row["review_id"] or "") if "review_id" in keys else "",
            "submitted_by": str(row["submitted_by"] or "") if "submitted_by" in keys else "",
            "submitted_mode": str(row["submitted_mode"] or "") if "submitted_mode" in keys else "",
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }
