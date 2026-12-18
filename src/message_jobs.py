from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

WORKER_REGIONS = ("cn", "overseas")

JobStatus = Literal[
    "queued",
    "processing",
    "awaiting_confirmation",
    "confirmed",
    "queued_for_worker",
    "leased",
    "submission_in_progress",
    "submitted_result_unknown",
    "done",
    "failed",
    "cancelled",
    "expired",
]


@dataclass(frozen=True)
class MessageJob:
    message_id: str
    event_id: str
    chat_id: str
    chat_type: str
    user_id: str
    text: str
    status: str
    attempts: int
    created_at: int
    updated_at: int
    last_error: str
    plan_json: str
    confirmation_message_id: str
    confirmation_token: str
    confirmation_method: str
    include_execution_logs: bool
    route_region: str
    worker_id: str
    worker_leased_at: int | None
    thread_id: str = ""
    root_id: str = ""
    scope: str = ""
    user_name: str = ""


@dataclass(frozen=True)
class ConfigStale:
    revision: int
    sha256: str


class MessageJobStore:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            # WAL persists for all stores sharing this file. In-memory databases keep their own journal.
            if str(self.database_path) != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS message_jobs (
                    message_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    chat_type TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_error TEXT NOT NULL,
                    plan_json TEXT NOT NULL DEFAULT '',
                    confirmation_message_id TEXT NOT NULL DEFAULT '',
                    confirmation_token TEXT NOT NULL DEFAULT '',
                    confirmation_method TEXT NOT NULL DEFAULT 'text',
                    include_execution_logs INTEGER NOT NULL DEFAULT 1,
                    route_region TEXT NOT NULL DEFAULT '',
                    worker_id TEXT NOT NULL DEFAULT '',
                    worker_leased_at INTEGER
                )
                """
            )
            self._add_column_if_missing(conn, "chat_type", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "plan_json", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "confirmation_message_id", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "confirmation_token", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "confirmation_method", "TEXT NOT NULL DEFAULT 'text'")
            self._add_column_if_missing(conn, "include_execution_logs", "INTEGER NOT NULL DEFAULT 1")
            self._add_column_if_missing(conn, "route_region", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "env_revision", "INTEGER NOT NULL DEFAULT 0")
            self._add_column_if_missing(conn, "worker_id", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "worker_leased_at", "INTEGER")
            self._add_column_if_missing(conn, "planning_model", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "planning_ms", "INTEGER NOT NULL DEFAULT 0")
            self._add_column_if_missing(conn, "planning_calls", "INTEGER NOT NULL DEFAULT 0")
            self._add_column_if_missing(conn, "user_name", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "resume_token", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing(conn, "resume_from_step", "INTEGER")
            self._add_column_if_missing(conn, "resume_offered_at", "INTEGER")
            self._add_column_if_missing(conn, "resume_used", "INTEGER NOT NULL DEFAULT 0")
            for column in ("thread_id", "root_id", "scope"):
                self._add_column_if_missing(conn, column, "TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_jobs_worker_queue "
                "ON message_jobs (status, route_region, created_at, message_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_jobs_thread_scope ON message_jobs (thread_id, scope) "
                "WHERE thread_id != '' AND scope != ''"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_jobs_scope_thread ON message_jobs (scope, thread_id) "
                "WHERE thread_id != '' AND scope != ''"
            )
            conn.commit()

    def create_if_new(
        self,
        message_id: str,
        event_id: str,
        chat_id: str,
        user_id: str,
        text: str,
        now: int | None = None,
        *,
        chat_type: str = "",
        thread_id: str = "",
        root_id: str = "",
        scope: str = "",
    ) -> tuple[MessageJob, bool]:
        timestamp = self._now(now)
        with self._connect() as conn:
            inserted = conn.execute(
                """
                INSERT INTO message_jobs (
                    message_id, event_id, chat_id, chat_type, user_id, text,
                    status, attempts, created_at, updated_at, last_error, thread_id, root_id, scope
                )
                VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, '', ?, ?, ?)
                ON CONFLICT(message_id) DO NOTHING
                """,
                (message_id, event_id, chat_id, chat_type, user_id, text, timestamp, timestamp,
                 thread_id, root_id, scope),
            )
            conn.commit()
        job = self.get(message_id)
        if job is None:
            raise RuntimeError(f"Failed to create message job: {message_id}")
        return job, inserted.rowcount == 1

    def find_thread_scope(self, thread_id: str, owner_prefix: str) -> str:
        """Keep a native thread on its first scope, even when later events omit root_id."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT scope FROM message_jobs WHERE thread_id = ? AND thread_id != '' AND scope != '' "
                "AND scope GLOB ? ORDER BY rowid LIMIT 1",
                (thread_id, owner_prefix + "*"),
            ).fetchone()
        return row["scope"] if row is not None else ""

    def scope_has_other_thread(self, scope: str, thread_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM message_jobs WHERE scope = ? AND scope != '' AND thread_id != '' AND thread_id != ? LIMIT 1",
                (scope, thread_id),
            ).fetchone()
        return row is not None

    def get(self, message_id: str) -> MessageJob | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT message_id, event_id, chat_id, chat_type, user_id, text,
                       status, attempts, created_at, updated_at, last_error,
                       plan_json, confirmation_message_id, confirmation_token, confirmation_method,
                       include_execution_logs, route_region, worker_id, worker_leased_at, thread_id, root_id, scope, user_name
                FROM message_jobs
                WHERE message_id = ?
                """,
                (message_id,),
            ).fetchone()
        return self._row_to_job(row) if row else None

    def mark_processing(self, message_id: str, now: int | None = None) -> bool:
        # Processing is recoverable after restart. Never reopen a plan already handed to a Worker.
        with self._connect() as conn:
            updated = conn.execute(
                "UPDATE message_jobs SET status = 'processing', updated_at = ? "
                "WHERE message_id = ? AND status IN ('queued', 'processing')",
                (self._now(now), message_id),
            )
            return updated.rowcount == 1

    def mark_submission_in_progress(self, message_id: str, now: int | None = None) -> None:
        """Record that a confirmed request is being submitted to Muliu."""
        self._update_status(message_id, "submission_in_progress", self._now(now))

    def queue_read_query_for_worker(self, message_id: str, plan_json: str, route_region: str, *, env_revision: int = 0) -> bool:
        """Queue a query after the Gateway has validated its dedicated read contract."""
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET status = 'queued_for_worker', plan_json = ?, route_region = ?, env_revision = ?, updated_at = ?
                WHERE message_id = ? AND status = 'processing'
                """,
                (plan_json, route_region, env_revision, self._now(None), message_id),
            )
            conn.commit()
        return updated.rowcount == 1

    def queue_for_worker(self, message_id: str, now: int | None = None, *, env_revision: int = 0) -> bool:
        """Make a locally validated, confirmed plan available to an intranet worker."""
        timestamp = self._now(now)
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET status = 'queued_for_worker', worker_id = '', worker_leased_at = NULL,
                    env_revision = ?, updated_at = ?
                WHERE message_id = ? AND status = 'confirmed'
                      AND route_region IN (?, ?)
                """,
                (env_revision, timestamp, message_id, *WORKER_REGIONS),
            )
            conn.commit()
        return updated.rowcount == 1

    def claim_next_worker_job(
        self, worker_id: str, now: int | None = None, *, route_region: str | None = None,
        env_revision: int | None = None, env_sha256: str | None = None, baseline_sha256: str | None = None,
    ) -> MessageJob | ConfigStale | None:
        """Lease one regional queue head. Legacy callers take the oldest available head."""
        if route_region is not None and route_region not in WORKER_REGIONS:
            raise ValueError("invalid worker route_region")
        regions = WORKER_REGIONS if route_region is None else (route_region,)
        timestamp = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Publication and lease share the same SQLite write lock. Commit reports even on stale/idle claims.
            if baseline_sha256 is not None:
                reported_at = datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")
                conn.execute("INSERT OR REPLACE INTO ops_worker_sync VALUES (?,?,?,?)",
                             (worker_id, env_revision, env_sha256, reported_at))
                published = conn.execute("""SELECT revision, sha256 FROM ops_published
                    JOIN ops_publications USING (revision) WHERE id=1""").fetchone()
                revision, digest = tuple(published) if published else (0, baseline_sha256)
                if ((env_revision is not None and env_revision != revision) or
                        (env_sha256 is not None and env_sha256 != digest)):
                    return ConfigStale(revision, digest)
            # Probe only the index head of each requested region, even for a long busy queue.
            candidates = []
            for region in regions:
                busy = conn.execute(
                    "SELECT 1 FROM message_jobs WHERE status = 'leased' AND route_region = ? LIMIT 1",
                    (region,),
                ).fetchone()
                if busy is not None:
                    continue
                head = conn.execute(
                    """
                    SELECT created_at, message_id, env_revision FROM message_jobs
                    WHERE status = 'queued_for_worker' AND route_region = ?
                    ORDER BY created_at ASC, message_id ASC LIMIT 1
                    """,
                    (region,),
                ).fetchone()
                if head is not None:
                    candidates.append(head)
            row = min(candidates, key=tuple, default=None)
            if row is None:
                return None
            if env_revision is not None and env_revision < row["env_revision"]:
                return ConfigStale(row["env_revision"], "")
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET status = 'leased', worker_id = ?, worker_leased_at = ?, updated_at = ?
                WHERE message_id = ? AND status = 'queued_for_worker'
                """,
                (worker_id, timestamp, timestamp, row["message_id"]),
            )
            if updated.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
        return self.get(str(row["message_id"]))

    def complete_worker_job(
        self,
        message_id: str,
        worker_id: str,
        *,
        status: str,
        error: str = "",
        now: int | None = None,
    ) -> MessageJob | None:
        """Store a terminal result reported by the worker that owns the lease."""
        if status not in {"done", "failed", "submitted_result_unknown"}:
            raise ValueError("worker terminal status is invalid")
        timestamp = self._now(now)
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET status = ?, last_error = ?, updated_at = ?
                WHERE message_id = ? AND status = 'leased' AND worker_id = ?
                """,
                (status, error, timestamp, message_id, worker_id),
            )
            conn.commit()
        if updated.rowcount != 1:
            return None
        return self.get(message_id)

    def renew_worker_lease(self, message_id: str, worker_id: str, now: int | None = None) -> bool:
        """Renew only the lease owned by the calling worker."""
        timestamp = self._now(now)
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET worker_leased_at = ?, updated_at = ?
                WHERE message_id = ? AND status = 'leased' AND worker_id = ?
                """,
                (timestamp, timestamp, message_id, worker_id),
            )
            conn.commit()
        return updated.rowcount == 1

    def expire_worker_leases(
        self,
        lease_timeout_seconds: float,
        now: int | None = None,
    ) -> list[MessageJob]:
        """Mark lost worker leases unknown instead of allowing a remote replay."""
        timestamp = self._now(now)
        latest_allowed_lease = timestamp - lease_timeout_seconds
        reason = "内网 Worker 心跳超时，无法确认已领取操作是否已提交给 Muliu；请勿重复确认或重试"
        expired_ids: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT message_id
                FROM message_jobs
                WHERE status = 'leased' AND worker_leased_at IS NOT NULL
                      AND worker_leased_at < ?
                ORDER BY worker_leased_at ASC
                """,
                (latest_allowed_lease,),
            ).fetchall()
            for row in rows:
                updated = conn.execute(
                    """
                    UPDATE message_jobs
                    SET status = 'submitted_result_unknown', last_error = ?, updated_at = ?
                    WHERE message_id = ? AND status = 'leased' AND worker_leased_at < ?
                    """,
                    (reason, timestamp, row["message_id"], latest_allowed_lease),
                )
                if updated.rowcount == 1:
                    expired_ids.append(str(row["message_id"]))
            conn.commit()
        return [job for message_id in expired_ids if (job := self.get(message_id)) is not None]

    def mark_submitted_result_unknown(self, message_id: str, reason: str, now: int | None = None) -> None:
        """Preserve an accepted or interrupted operation without allowing replay."""
        timestamp = self._now(now)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE message_jobs
                SET status = 'submitted_result_unknown', last_error = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (reason, timestamp, message_id),
            )
            conn.commit()

    def mark_submission_failed(self, message_id: str, error: str, now: int | None = None) -> None:
        """Mark an operation failed only when Muliu was not known to accept it."""
        timestamp = self._now(now)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE message_jobs
                SET status = 'failed', attempts = attempts + 1, last_error = ?, updated_at = ?
                WHERE message_id = ? AND status = 'submission_in_progress'
                """,
                (error, timestamp, message_id),
            )
            conn.commit()

    def mark_done(self, message_id: str, now: int | None = None) -> None:
        self._update_status(message_id, "done", self._now(now))

    def find_text_confirmation(
        self, chat_id: str, confirmation_token: str, max_age_seconds: int, now: int | None = None,
    ) -> MessageJob | None:
        """Resolve a legacy text token without claiming it while it waits for its owner's lane."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM message_jobs
                WHERE chat_id = ? AND confirmation_token = ? AND confirmation_method = 'text'
                      AND status = 'awaiting_confirmation' AND created_at >= ?
                ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                (chat_id, confirmation_token, self._now(now) - max_age_seconds),
            ).fetchone()
        return self._row_to_job(row) if row else None

    def claim_confirmation(
        self,
        chat_id: str,
        confirmation_token: str,
        max_age_seconds: int,
        now: int | None = None,
        *,
        expected_message_id: str | None = None,
    ) -> MessageJob | None:
        """Recheck the selected plan at dispatch. A repeated token must not switch owners."""
        timestamp = self._now(now)
        job = self.find_text_confirmation(chat_id, confirmation_token, max_age_seconds, timestamp)
        if job is None or (expected_message_id is not None and job.message_id != expected_message_id):
            return None
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE message_jobs SET status = 'confirmed', updated_at = ?
                WHERE message_id = ? AND status = 'awaiting_confirmation' AND chat_id = ?
                      AND confirmation_token = ? AND confirmation_method = 'text' AND created_at >= ?
                """,
                (timestamp, job.message_id, chat_id, confirmation_token, timestamp - max_age_seconds),
            )
            return job if updated.rowcount == 1 else None

    def claim_card_confirmation(
        self,
        request_message_id: str,
        confirmation_message_id: str,
        chat_id: str,
        user_id: str,
        confirmation_token: str,
        max_age_seconds: int,
        now: int | None = None,
        *,
        include_execution_logs: bool = False,
    ) -> MessageJob | None:
        """Atomically confirm the exact stored card plan for its original requester.

        Card payloads are untrusted identifiers only. This lookup never receives a
        script path or argument list from Feishu, and the subsequent executor still
        parses the plan persisted in ``message_jobs``.
        """
        timestamp = self._now(now)
        minimum_created_at = timestamp - max_age_seconds
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT message_id, event_id, chat_id, chat_type, user_id, text,
                       status, attempts, created_at, updated_at, last_error,
                       plan_json, confirmation_message_id, confirmation_token, confirmation_method,
                       include_execution_logs, route_region, worker_id, worker_leased_at, thread_id, root_id, scope
                FROM message_jobs
                WHERE message_id = ? AND confirmation_message_id = ?
                      AND chat_id = ? AND user_id = ?
                      AND confirmation_token = ?
                      AND status = 'awaiting_confirmation' AND created_at >= ?
                """,
                (
                    request_message_id,
                    confirmation_message_id,
                    chat_id,
                    user_id,
                    confirmation_token,
                    minimum_created_at,
                ),
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET status = 'confirmed', include_execution_logs = ?, updated_at = ?
                WHERE message_id = ? AND status = 'awaiting_confirmation'
                """,
                (int(include_execution_logs), timestamp, request_message_id),
            )
            if updated.rowcount != 1:
                return None
            conn.commit()
        return self.get(request_message_id)

    def cancel_card_confirmation(
        self,
        request_message_id: str,
        confirmation_message_id: str,
        chat_id: str,
        user_id: str,
        confirmation_token: str,
        max_age_seconds: int,
        now: int | None = None,
    ) -> MessageJob | None:
        """Atomically cancel an exact pending card plan for its original requester."""
        timestamp = self._now(now)
        minimum_created_at = timestamp - max_age_seconds
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT message_id, event_id, chat_id, chat_type, user_id, text,
                       status, attempts, created_at, updated_at, last_error,
                       plan_json, confirmation_message_id, confirmation_token, confirmation_method,
                       include_execution_logs, route_region, worker_id, worker_leased_at, thread_id, root_id, scope
                FROM message_jobs
                WHERE message_id = ? AND confirmation_message_id = ?
                      AND chat_id = ? AND user_id = ?
                      AND confirmation_token = ?
                      AND status = 'awaiting_confirmation' AND created_at >= ?
                """,
                (
                    request_message_id,
                    confirmation_message_id,
                    chat_id,
                    user_id,
                    confirmation_token,
                    minimum_created_at,
                ),
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                """
                UPDATE message_jobs
                SET status = 'cancelled', last_error = ?, updated_at = ?
                WHERE message_id = ? AND status = 'awaiting_confirmation'
                """,
                ("请求人已在交互卡片中取消待确认操作", timestamp, request_message_id),
            )
            if updated.rowcount != 1:
                return None
            conn.commit()
        return self._row_to_job(row)

    def offer_resume(self, message_id: str, from_step: int, token: str, now: int | None = None) -> None:
        """Remember that steps from ``from_step`` were never submitted and may be continued once."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE message_jobs SET resume_token = ?, resume_from_step = ?, resume_offered_at = ?, resume_used = 0 "
                "WHERE message_id = ? AND status = 'failed'",
                (token, from_step, self._now(now), message_id),
            )
            conn.commit()

    def get_resume_offer(self, message_id: str) -> tuple[int, str] | None:
        """``(from_step, token)`` of an unused continue offer, if any."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT resume_from_step, resume_token FROM message_jobs "
                "WHERE message_id = ? AND status = 'failed' AND resume_used = 0 AND resume_token != ''",
                (message_id,),
            ).fetchone()
        return (int(row["resume_from_step"]), str(row["resume_token"])) if row and row["resume_from_step"] else None

    def resume_consumed(self, message_id: str) -> bool:
        """True once the requester continued this job; its card now belongs to the resumed job."""
        with self._connect() as conn:
            row = conn.execute("SELECT resume_used FROM message_jobs WHERE message_id = ?", (message_id,)).fetchone()
        return bool(row and row["resume_used"])

    def claim_resume(
        self,
        message_id: str,
        *,
        confirmation_message_id: str,
        chat_id: str,
        user_id: str,
        token: str,
        max_age_seconds: int,
        now: int | None = None,
    ) -> int | None:
        """Atomically consume a continue offer; only the original requester, once, within the window."""
        timestamp = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT resume_from_step FROM message_jobs
                WHERE message_id = ? AND status = 'failed' AND resume_used = 0 AND resume_token = ?
                      AND resume_token != '' AND confirmation_message_id = ? AND chat_id = ? AND user_id = ?
                      AND resume_offered_at >= ?
                """,
                (message_id, token, confirmation_message_id, chat_id, user_id, timestamp - max_age_seconds),
            ).fetchone()
            if row is None or not row["resume_from_step"]:
                conn.rollback()
                return None
            conn.execute("UPDATE message_jobs SET resume_used = 1 WHERE message_id = ?", (message_id,))
            conn.commit()
        return int(row["resume_from_step"])

    def create_resume_job(
        self,
        original: MessageJob,
        message_id: str,
        *,
        text: str,
        plan_json: str,
        now: int | None = None,
    ) -> MessageJob | None:
        """Create the already-confirmed job that runs the remaining steps of ``original``."""
        timestamp = self._now(now)
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO message_jobs (
                    message_id, event_id, chat_id, chat_type, user_id, text, status, attempts,
                    created_at, updated_at, last_error, plan_json, confirmation_message_id,
                    confirmation_token, confirmation_method, include_execution_logs, route_region, thread_id, root_id, scope
                )
                VALUES (?, ?, ?, ?, ?, ?, 'confirmed', 0, ?, ?, '', ?, ?, '', 'card', ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    "{}:resume".format(original.event_id),
                    original.chat_id,
                    original.chat_type,
                    original.user_id,
                    text,
                    timestamp,
                    timestamp,
                    plan_json,
                    original.confirmation_message_id,
                    1 if original.include_execution_logs else 0,
                    original.route_region,
                    original.thread_id,
                    original.root_id,
                    original.scope,
                ),
            )
            conn.commit()
        return self.get(message_id) if cursor.rowcount > 0 else None

    def set_user_name(self, message_id: str, user_name: str) -> None:
        """Store the requester's Feishu display name (review page only; never sent to AI)."""
        with self._connect() as conn:
            conn.execute("UPDATE message_jobs SET user_name = ? WHERE message_id = ?", (user_name[:64], message_id))
            conn.commit()

    def record_planning(self, message_id: str, model: str, elapsed_ms: int, calls: int) -> None:
        """Remember which planning model produced this job's plan (observability only)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE message_jobs SET planning_model = ?, planning_ms = ?, planning_calls = ? WHERE message_id = ?",
                (model, elapsed_ms, calls, message_id),
            )
            conn.commit()

    def mark_awaiting_confirmation(
        self,
        message_id: str,
        plan_json: str,
        confirmation_message_id: str,
        confirmation_token: str,
        confirmation_method: str = "text",
        route_region: str = "",
        now: int | None = None,
    ) -> None:
        timestamp = self._now(now)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE message_jobs
                SET status = 'awaiting_confirmation', plan_json = ?,
                    confirmation_message_id = ?, confirmation_token = ?,
                    confirmation_method = ?, route_region = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (
                    plan_json,
                    confirmation_message_id,
                    confirmation_token,
                    confirmation_method,
                    route_region,
                    timestamp,
                    message_id,
                ),
            )
            conn.commit()

    def mark_failed(self, message_id: str, error: str, now: int | None = None) -> None:
        timestamp = self._now(now)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE message_jobs
                SET status = 'failed', attempts = attempts + 1, last_error = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (error, timestamp, message_id),
            )
            conn.commit()

    def list_recoverable_unfinished(self, now: int | None, recovery_window_seconds: int) -> list[MessageJob]:
        timestamp = self._now(now)
        minimum_created_at = timestamp - recovery_window_seconds
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT message_id, event_id, chat_id, chat_type, user_id, text,
                       status, attempts, created_at, updated_at, last_error,
                       plan_json, confirmation_message_id, confirmation_token, confirmation_method,
                       include_execution_logs, route_region, worker_id, worker_leased_at, thread_id, root_id, scope
                FROM message_jobs
                WHERE status IN ('queued', 'processing') AND created_at >= ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (minimum_created_at,),
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def expire_stale_unfinished(self, now: int | None, recovery_window_seconds: int) -> list[MessageJob]:
        timestamp = self._now(now)
        maximum_created_at = timestamp - recovery_window_seconds
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT message_id, event_id, chat_id, chat_type, user_id, text,
                       status, attempts, created_at, updated_at, last_error,
                       plan_json, confirmation_message_id, confirmation_token, confirmation_method,
                       include_execution_logs, route_region, worker_id, worker_leased_at, thread_id, root_id, scope
                FROM message_jobs
                WHERE status IN ('queued', 'processing', 'awaiting_confirmation') AND created_at < ?
                ORDER BY created_at ASC
                """,
                (maximum_created_at,),
            ).fetchall()
            conn.execute(
                """
                UPDATE message_jobs
                SET status = 'expired', updated_at = ?
                WHERE status IN ('queued', 'processing', 'awaiting_confirmation') AND created_at < ?
                """,
                (timestamp, maximum_created_at),
            )
            conn.execute(
                """
                UPDATE message_jobs
                SET status = 'submitted_result_unknown',
                    last_error = ?, updated_at = ?
                WHERE status IN ('submission_in_progress', 'confirmed')
                """,
                ("机器人重启时无法确认已提交操作的最终结果；请勿重复确认或重试", timestamp),
            )
            conn.commit()
        return [self._row_to_job(row) for row in rows]

    def _update_status(self, message_id: str, status: JobStatus, timestamp: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE message_jobs SET status = ?, updated_at = ? WHERE message_id = ?",
                (status, timestamp, message_id),
            )
            conn.commit()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # timeout sets SQLite's per-connection busy_timeout. The connection context alone
        # commits/rolls back but leaves the file and WAL handles open until collection.
        with closing(sqlite3.connect(self.database_path, timeout=10.0)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    @staticmethod
    def _now(now: int | None) -> int:
        return int(time.time()) if now is None else now

    @staticmethod
    def _add_column_if_missing(conn: sqlite3.Connection, column_name: str, definition: str) -> None:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(message_jobs)")}
        if column_name not in columns:
            conn.execute("ALTER TABLE message_jobs ADD COLUMN {} {}".format(column_name, definition))

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> MessageJob:
        return MessageJob(
            message_id=str(row["message_id"]),
            event_id=str(row["event_id"]),
            chat_id=str(row["chat_id"]),
            chat_type=str(row["chat_type"]),
            user_id=str(row["user_id"]),
            text=str(row["text"]),
            status=str(row["status"]),
            attempts=int(row["attempts"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
            last_error=str(row["last_error"]),
            plan_json=str(row["plan_json"]),
            confirmation_message_id=str(row["confirmation_message_id"]),
            confirmation_token=str(row["confirmation_token"]),
            confirmation_method=str(row["confirmation_method"]),
            include_execution_logs=bool(row["include_execution_logs"]),
            route_region=str(row["route_region"]),
            worker_id=str(row["worker_id"]),
            worker_leased_at=(int(row["worker_leased_at"]) if row["worker_leased_at"] is not None else None),
            thread_id=row["thread_id"],
            root_id=row["root_id"],
            scope=row["scope"],
            user_name=str(row["user_name"] or "") if "user_name" in row.keys() else "",
        )
