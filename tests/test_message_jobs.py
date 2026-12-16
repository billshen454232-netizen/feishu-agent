import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.message_jobs import MessageJobStore


def test_job_store_wal_reader_does_not_block_writer_and_releases_files(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    store = MessageJobStore(path)
    store.initialize()
    with store._connect() as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM message_jobs").fetchone()[0] == 0
        store.create_if_new("mid", "evt", "chat", "user", "hello")
        assert reader.execute("SELECT COUNT(*) FROM message_jobs").fetchone()[0] == 0
    assert store.get("mid").status == "queued"
    path.unlink()
    assert not list(tmp_path.glob("jobs.sqlite3-*"))


def test_create_if_new_persists_queued_job(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()

    job, created = store.create_if_new(
        message_id="om_1",
        event_id="evt_1",
        chat_id="oc_1",
        user_id="ou_1",
        text="你好",
        now=1000,
        chat_type="group",
    )

    assert created is True
    assert job.message_id == "om_1"
    assert job.chat_type == "group"
    assert job.status == "queued"
    assert job.attempts == 0
    assert job.created_at == 1000
    assert store.get("om_1") == job


def test_create_if_new_returns_existing_job_for_duplicate_message_id(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    first, created_first = store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "first", now=1000)

    second, created_second = store.create_if_new("om_1", "evt_2", "oc_1", "ou_1", "duplicate", now=1005)

    assert created_first is True
    assert created_second is False
    assert second == first
    assert store.get("om_1").text == "first"


def test_state_transitions_update_status_attempts_and_error(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "你好", now=1000)

    store.mark_processing("om_1", now=1001)
    processing = store.get("om_1")
    assert processing.status == "processing"
    assert processing.updated_at == 1001

    store.mark_failed("om_1", "AI timeout", now=1002)
    failed = store.get("om_1")
    assert failed.status == "failed"
    assert failed.attempts == 1
    assert failed.last_error == "AI timeout"
    assert failed.updated_at == 1002

    store.mark_done("om_1", now=1003)
    done = store.get("om_1")
    assert done.status == "done"
    assert done.updated_at == 1003


def test_submission_unknown_state_is_not_recoverable_or_expired(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("submitted", "evt", "oc", "ou", "启动 5000 服", now=100)
    store.mark_submission_in_progress("submitted", now=101)
    store.mark_submitted_result_unknown("submitted", "Muliu 已接受但尚未取得终态", now=102)

    recoverable = store.list_recoverable_unfinished(now=10000, recovery_window_seconds=1)
    expired = store.expire_stale_unfinished(now=10000, recovery_window_seconds=1)

    assert recoverable == []
    assert expired == []
    assert store.get("submitted").status == "submitted_result_unknown"


def test_restart_converts_in_progress_submission_to_result_unknown(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("submitted", "evt", "oc", "ou", "启动 5000 服", now=100)
    store.mark_submission_in_progress("submitted", now=101)

    store.expire_stale_unfinished(now=102, recovery_window_seconds=600)

    job = store.get("submitted")
    assert job.status == "submitted_result_unknown"
    assert "机器人重启时无法确认" in job.last_error


def test_recovery_lists_recent_unfinished_and_expires_old_unfinished(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("recent", "evt_recent", "oc_1", "ou_1", "recent text", now=950)
    store.create_if_new("old", "evt_old", "oc_1", "ou_1", "old text", now=300)
    store.mark_processing("old", now=301)
    store.create_if_new("done", "evt_done", "oc_1", "ou_1", "done text", now=900)
    store.mark_done("done", now=901)

    recoverable = store.list_recoverable_unfinished(now=1000, recovery_window_seconds=600)
    expired = store.expire_stale_unfinished(now=1000, recovery_window_seconds=600)

    assert [job.message_id for job in recoverable] == ["recent"]
    assert [job.message_id for job in expired] == ["old"]
    assert store.get("old").status == "expired"
    assert store.get("done").status == "done"


def test_text_confirmation_cannot_claim_card_pending_plan(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "关闭 5000 服", now=1000)
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json='{"kind":"operation","summary":"关闭 5000 服","steps":[]}',
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        confirmation_method="card",
        now=1001,
    )

    claimed = store.claim_confirmation("oc_group", "ABC123", 600, now=1002)

    assert claimed is None
    assert store.get("om_request").status == "awaiting_confirmation"


def test_card_confirmation_requires_original_requester_and_confirmation_card(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "关闭 5000 服", now=1000)
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json='{"kind":"operation","summary":"关闭 5000 服","steps":[]}',
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        now=1001,
    )

    wrong_user = store.claim_card_confirmation(
        "om_request", "om_card", "oc_group", "ou_other", "ABC123", 600, now=1002
    )
    wrong_card = store.claim_card_confirmation(
        "om_request", "om_other_card", "oc_group", "ou_requester", "ABC123", 600, now=1002
    )
    claimed = store.claim_card_confirmation(
        "om_request", "om_card", "oc_group", "ou_requester", "ABC123", 600, now=1002
    )

    assert wrong_user is None
    assert wrong_card is None
    assert claimed is not None
    assert claimed.include_execution_logs is False
    assert store.get("om_request").status == "confirmed"


def test_card_confirmation_persists_summary_only_display_preference(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "关闭 5000 服", now=1000)
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json='{"kind":"operation","summary":"关闭 5000 服","steps":[]}',
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        now=1001,
    )

    claimed = store.claim_card_confirmation(
        "om_request", "om_card", "oc_group", "ou_requester", "ABC123", 600,
        now=1002,
        include_execution_logs=False,
    )

    assert claimed is not None
    assert claimed.include_execution_logs is False
    assert store.get("om_request").include_execution_logs is False


def test_card_cancel_is_atomic_and_prevents_later_confirmation(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_request", "evt", "oc_group", "ou_requester", "关闭 5000 服", now=1000)
    store.mark_awaiting_confirmation(
        "om_request",
        plan_json='{"kind":"operation","summary":"关闭 5000 服","steps":[]}',
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        now=1001,
    )

    cancelled = store.cancel_card_confirmation(
        "om_request", "om_card", "oc_group", "ou_requester", "ABC123", 600, now=1002
    )
    confirmed_after_cancel = store.claim_card_confirmation(
        "om_request", "om_card", "oc_group", "ou_requester", "ABC123", 600, now=1003
    )

    assert cancelled is not None
    assert store.get("om_request").status == "cancelled"
    assert confirmed_after_cancel is None


def test_initialize_migrates_legacy_database_with_empty_chat_type(tmp_path):
    database_path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            """
            CREATE TABLE message_jobs (
                message_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                last_error TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO message_jobs (
                message_id, event_id, chat_id, user_id, text, status,
                attempts, created_at, updated_at, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("legacy", "evt_legacy", "oc_legacy", "ou_legacy", "旧任务", "queued", 0, 1000, 1000, ""),
        )

    store = MessageJobStore(database_path)
    store.initialize()

    job = store.get("legacy")
    assert job is not None
    assert job.chat_type == ""
    assert (job.thread_id, job.root_id, job.scope) == ("", "", "")
    assert store.list_recoverable_unfinished(now=1001, recovery_window_seconds=10) == [job]
    assert job.include_execution_logs is True


def _queue_confirmed_worker_job(store, message_id, now=1000):
    store.create_if_new(message_id, "evt_{}".format(message_id), "oc", "ou", "操作", now=now)
    store.mark_awaiting_confirmation(
        message_id,
        plan_json=(
            '{"kind":"operation","summary":"操作","steps":['
            '{"path":"/home/serverGeneralScript/basic_info.sh","args":["6001"],'
            '"description":"查询"}]}'
        ),
        confirmation_message_id="om_card_{}".format(message_id),
        confirmation_token="ABC123",
        route_region="overseas",
        now=now,
    )
    claimed = store.claim_card_confirmation(
        message_id,
        "om_card_{}".format(message_id),
        "oc",
        "ou",
        "ABC123",
        600,
        now=now + 1,
    )
    assert claimed is not None
    assert store.queue_for_worker(message_id, now=now + 2)


def test_worker_queue_rejects_confirmed_job_without_valid_route_region(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("missing-route", "evt", "oc", "ou", "查询", now=1000)
    store.mark_awaiting_confirmation(
        "missing-route",
        plan_json='{"kind":"operation","summary":"查询","steps":[]}',
        confirmation_message_id="om_card",
        confirmation_token="ABC123",
        now=1001,
    )
    store.claim_card_confirmation("missing-route", "om_card", "oc", "ou", "ABC123", 600, now=1002)

    assert store.queue_for_worker("missing-route", now=1003) is False
    assert store.get("missing-route").status == "confirmed"


def test_confirmed_worker_route_region_persists_with_the_job(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("route", "evt_route", "oc", "ou", "查询 2003 服", now=1000)
    store.mark_awaiting_confirmation(
        "route",
        plan_json='{"kind":"operation","summary":"查询","steps":[]}',
        confirmation_message_id="om_card_route",
        confirmation_token="ABC123",
        route_region="cn",
        now=1001,
    )

    job = store.get("route")

    assert job is not None
    assert job.route_region == "cn"


def test_worker_claim_is_serialized_per_region_and_owned_by_one_worker(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    _queue_confirmed_worker_job(store, "first", now=1000)
    _queue_confirmed_worker_job(store, "second", now=1010)

    first = store.claim_next_worker_job("worker-a", now=1020)
    blocked = store.claim_next_worker_job("worker-b", now=1021)
    wrong_heartbeat = store.renew_worker_lease("first", "worker-b", now=1022)
    wrong_result = store.complete_worker_job("first", "worker-b", status="done", now=1022)
    completed = store.complete_worker_job("first", "worker-a", status="done", now=1023)
    second = store.claim_next_worker_job("worker-b", now=1024)

    assert first is not None
    assert first.message_id == "first"
    assert first.route_region == "overseas"
    assert blocked is None
    assert wrong_heartbeat is False
    assert wrong_result is None
    assert completed is not None
    assert completed.status == "done"
    assert second is not None
    assert second.message_id == "second"
    assert second.worker_id == "worker-b"


def _queue_query(store, message_id, region, now=1000):
    store.create_if_new(message_id, "evt_" + message_id, "oc", "ou", "查询", now=now)
    store.mark_processing(message_id, now=now)
    assert store.queue_read_query_for_worker(message_id, "{}", region)


def test_worker_region_race_and_recovery_preserve_both_leases(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    for region in ("cn", "overseas"):
        for suffix in ("-b", "-a"):
            _queue_query(store, region + suffix, region)

    def claim(region):
        return store.claim_next_worker_job("shared", now=1010, route_region=region)

    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = list(pool.map(claim, ["cn", "overseas", None] * 2))
    assert sorted(job.message_id for job in jobs if job) == ["cn-a", "overseas-a"]
    store.initialize()
    assert store.expire_stale_unfinished(now=1020, recovery_window_seconds=10) == []
    assert store.list_recoverable_unfinished(now=1020, recovery_window_seconds=60) == []
    assert claim(None) is claim("cn") is claim("overseas") is None
    assert store.renew_worker_lease("overseas-a", "shared", now=1035)
    expired = store.expire_worker_leases(30, now=1041)
    assert [(job.message_id, job.status) for job in expired] == [("cn-a", "submitted_result_unknown")]
    assert store.complete_worker_job("cn-a", "shared", status="done") is None
    assert store.claim_next_worker_job("other", route_region="cn").message_id == "cn-b"
    assert store.claim_next_worker_job("other", route_region="overseas") is None
    assert store.complete_worker_job("overseas-a", "shared", status="done")
    assert store.claim_next_worker_job("legacy").message_id == "overseas-b"


def test_legacy_worker_selects_oldest_free_region_and_ignores_dirty_rows(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    for region in ("", "global"):
        _queue_query(store, "bad-" + region, region, now=900)
        _queue_query(store, "busy-" + region, region, now=901)
    with sqlite3.connect(store.database_path) as conn:
        conn.execute("UPDATE message_jobs SET status='leased' WHERE message_id LIKE 'busy-%'")
    _queue_query(store, "b", "cn")
    _queue_query(store, "a", "overseas")
    _queue_query(store, "z", "overseas", now=999)
    with pytest.raises(ValueError, match="route_region"):
        store.claim_next_worker_job("worker", route_region="unknown")
    assert store.claim_next_worker_job("legacy").message_id == "z"
    assert store.claim_next_worker_job("legacy").message_id == "b"
    assert store.claim_next_worker_job("legacy") is None
    assert store.complete_worker_job("z", "legacy", status="done")
    assert store.complete_worker_job("b", "legacy", status="done")
    _queue_query(store, "c", "cn")
    assert store.claim_next_worker_job("legacy").message_id == "a"
    assert store.claim_next_worker_job("legacy").message_id == "c"
    assert store.claim_next_worker_job("legacy") is None


def test_worker_lease_timeout_becomes_result_unknown_without_requeue(tmp_path):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    _queue_confirmed_worker_job(store, "request", now=1000)
    leased = store.claim_next_worker_job("worker-a", now=1010)

    assert leased is not None
    assert store.renew_worker_lease("request", "worker-a", now=1020) is True
    assert store.expire_worker_leases(30, now=1049) == []

    expired = store.expire_worker_leases(30, now=1051)

    assert [job.message_id for job in expired] == ["request"]
    job = store.get("request")
    assert job is not None
    assert job.status == "submitted_result_unknown"
    assert "请勿重复确认或重试" in job.last_error
    assert store.claim_next_worker_job("worker-b", now=1052) is None
