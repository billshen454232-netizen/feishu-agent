"""Gateway storage for nightly Team KB gap-audit queues and triage reports."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Optional

from .qa_library import DOMAIN_TEAM_KB, TEAM_KB_CATEGORY, QaStore

AUDIT_CATEGORIES = frozenset({"gap", "retrieved", "ambiguous"})
AUDIT_ITEM_STATUSES = frozenset({"open", "resolved", "dismissed"})


class AuditError(ValueError):
    """Invalid nightly audit payload or item action."""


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
                    draft_answer TEXT NOT NULL DEFAULT '',
                    card_updated INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'open',
                    archive_id INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_items_report_status
                    ON team_kb_audit_items (report_id, status, hit_count DESC);
                CREATE TABLE IF NOT EXISTS team_kb_audit_control (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _has_table(conn: sqlite3.Connection, name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    def request_run(self, *, now: Optional[int] = None) -> int:
        ts = int(time.time()) if now is None else int(now)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('run_requested_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(ts),),
            )
        return ts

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
            if self._has_table(conn, "team_kb_questions"):
                rows = conn.execute(
                    "SELECT question_id, text, asked_at, answered_at, answer, error, model "
                    "FROM team_kb_questions "
                    "WHERE source = 'team_kb' AND status = 'failed' "
                    "  AND COALESCE(error, '') != 'cached_timeout' "
                    "  AND COALESCE(NULLIF(answered_at, 0), asked_at) >= ? "
                    "ORDER BY COALESCE(NULLIF(answered_at, 0), asked_at) ASC",
                    (start_ts,),
                ).fetchall()
                for row in rows:
                    items.append({
                        "kind": "failed",
                        "id": str(row["question_id"]),
                        "question": str(row["text"] or ""),
                        "answer": str(row["answer"] or ""),
                        "error": str(row["error"] or ""),
                        "timestamp": int(row["answered_at"] or row["asked_at"] or 0),
                    })

            if self._has_table(conn, "qa_records"):
                rows = conn.execute(
                    "SELECT message_id, question, answer, sources_json, feedback_at, reviewed_at, created_at, answer_model "
                    "FROM qa_records "
                    "WHERE domain = ? AND feedback = 'down' "
                    "  AND COALESCE(NULLIF(feedback_at, 0), NULLIF(reviewed_at, 0), created_at) >= ? "
                    "  AND status NOT IN ('archived', 'dismissed') "
                    "ORDER BY COALESCE(NULLIF(feedback_at, 0), NULLIF(reviewed_at, 0), created_at) ASC",
                    (DOMAIN_TEAM_KB, start_ts),
                ).fetchall()
                for row in rows:
                    ts = int(row["feedback_at"] or row["reviewed_at"] or row["created_at"] or 0)
                    items.append({
                        "kind": "down",
                        "id": str(row["message_id"]),
                        "question": str(row["question"] or ""),
                        "answer": str(row["answer"] or ""),
                        "error": "feedback:down",
                        "timestamp": ts,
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
        counts = {"gap": 0, "retrieved": 0, "ambiguous": 0, "cards_updated": 0, "total_hits": 0}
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
                "suggested_group": str(entry.get("suggested_group") or "").strip()[:60],
                "suggested_owner": str(entry.get("suggested_owner") or "").strip()[:60],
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
            for entry in cleaned_items:
                conn.execute(
                    """
                    INSERT INTO team_kb_audit_items (
                        report_id, norm_question, question, hit_count, failure_types, category,
                        diagnosis, matched_paths_json, suggested_group, suggested_owner, draft_answer,
                        card_updated, status, archive_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0, ?, ?)
                    """,
                    (
                        report_id, entry["norm_question"], entry["question"], entry["hit_count"],
                        entry["failure_types"], entry["category"], entry["diagnosis"],
                        json.dumps(entry["matched_paths"], ensure_ascii=False),
                        entry["suggested_group"], entry["suggested_owner"], entry["draft_answer"],
                        entry["card_updated"], ts, ts,
                    ),
                )
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('run_requested_at', '0') "
                "ON CONFLICT(key) DO UPDATE SET value='0'"
            )
            conn.execute(
                "INSERT INTO team_kb_audit_control(key, value) VALUES ('last_report_end', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(window_end),),
            )
        return {"report_id": report_id, "clusters": len(cleaned_items), "summary": counts}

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
                "SELECT * FROM team_kb_audit_reports ORDER BY run_at DESC LIMIT 1"
            ).fetchone()
            req_row = conn.execute(
                "SELECT value FROM team_kb_audit_control WHERE key = 'run_requested_at'"
            ).fetchone()
            run_requested = bool(req_row and int(req_row["value"] or 0) > 0)
            if rep is None:
                return {"report": None, "items": [], "total": 0, "open_count": 0, "run_requested": run_requested}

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
            if status in AUDIT_ITEM_STATUSES:
                clauses.append("status = ?")
                params.append(status)
            if category in AUDIT_CATEGORIES:
                clauses.append("category = ?")
                params.append(category)
            where = " AND ".join(clauses)
            total = int(conn.execute(f"SELECT COUNT(*) FROM team_kb_audit_items WHERE {where}", params).fetchone()[0])
            open_count = int(conn.execute("SELECT COUNT(*) FROM team_kb_audit_items WHERE status = 'open'").fetchone()[0])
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
            "run_requested": run_requested,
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
                new_status = "open"
            else:
                raise AuditError("unknown action")

            with conn:
                conn.execute(
                    "UPDATE team_kb_audit_items SET status = ?, archive_id = ?, updated_at = ? WHERE item_id = ?",
                    (new_status, archive_id, ts, int(item_id)),
                )
        return {"item_id": int(item_id), "status": new_status, "archive_id": archive_id}

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "item_id": int(row["item_id"]),
            "report_id": row["report_id"],
            "norm_question": row["norm_question"],
            "question": row["question"],
            "hit_count": int(row["hit_count"]),
            "failure_types": row["failure_types"],
            "category": row["category"],
            "diagnosis": row["diagnosis"],
            "matched_paths": json.loads(row["matched_paths_json"] or "[]"),
            "suggested_group": row["suggested_group"],
            "suggested_owner": row["suggested_owner"],
            "draft_answer": row["draft_answer"],
            "card_updated": bool(row["card_updated"]),
            "status": row["status"],
            "archive_id": int(row["archive_id"] or 0),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }
