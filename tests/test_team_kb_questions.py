import json
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from src.app import _deliver_expired_team_kb_questions, create_app
from src.config import RuntimeConfig
from src.conversation import ConversationStore
from src.event_handler import FeishuEventHandler
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor, MessageJobQueue
from src.muliu_plan import MuliuPlan, MuliuPlanKind, parse_plan
from src.muliu_planner import MuliuPlanGeneration, MuliuPlanner
from src.team_kb_questions import (
    CLAIMED_TIMEOUT_REPLY, FAILED_REPLY, UNAVAILABLE_REPLY, QuestionError, TeamKbQuestionStore,
    format_reply, parse_answer, strip_prefix,
)
from tests.test_message_worker import FakeAIClient, FakeFeishuClient, make_config

ANSWER = {"ok": True, "text": "浮桥建造需要同盟（浮桥 用例集 · 金阳）。", "model": "m",
          "sources": [{"title": "浮桥 用例集", "group": "赛季组", "owner": "金阳", "path": "赛季组/金阳/浮桥用例集.md"}]}


def _store(tmp_path):
    store = TeamKbQuestionStore(tmp_path / "db.sqlite3")
    store.initialize()
    return store


def test_store_claims_once_answers_only_claimed_and_expires_slow_questions(tmp_path):
    store = _store(tmp_path)
    assert store.ask("om_1", "oc_1", "浮桥谁测的", now=1000) and not store.ask("om_1", "oc_1", "again", now=1000)
    assert store.finish("om_1", parse_answer(ANSWER), now=1001) is None  # not claimed yet
    assert store.claim(now=1002) == [{"id": "om_1", "text": "浮桥谁测的", "asked_at": 1000, "references": []}]
    assert store.claim(now=1003) == []
    done = store.finish("om_1", parse_answer(ANSWER), now=1010)
    assert done["status"] == "answered" and done["sources"][0]["owner"] == "金阳" and done["chat_id"] == "oc_1"
    assert store.finish("om_1", parse_answer(ANSWER), now=1011) is None  # answered twice

    store.ask("om_2", "oc_1", "领了没答", now=2000)
    store.ask("om_3", "oc_1", "没人领", now=2001)
    assert [q["id"] for q in store.claim(limit=1, now=2001)] == ["om_2"]  # oldest first
    assert store.expire(now=2150) == []
    expired = {q["question_id"]: q for q in store.expire(now=2151)}
    assert expired["om_3"]["error"] == "timeout: nobody claimed it"
    assert expired["om_2"]["error"] == "timeout: no answer in time"
    assert store.finish("om_2", parse_answer(ANSWER), now=2152) is None


def test_failed_wiki_question_keeps_partial_result_and_citations(tmp_path):
    store = _store(tmp_path)
    assert store.ask("om_partial", "oc_1", "浮桥建造有哪些限制", now=1000)
    store.claim(now=1001)
    answer = parse_answer({**ANSWER, "ok": False, "partial": True, "error": "timeout"})
    saved = store.finish("om_partial", answer, now=1090)
    assert saved["status"] == "failed" and saved["error"] == "timeout"
    assert saved["answer"] == ANSWER["text"] and saved["sources"] == ANSWER["sources"]
    reply = format_reply(answer)
    assert "本次未完成" in reply and ANSWER["text"] in reply and "来源：浮桥 用例集" in reply
    assert format_reply(parse_answer({"ok": False, "partial": True, "text": "无出处的描述"})) == FAILED_REPLY


def test_duty_queue_isolated_from_team_kb_and_rejects_late_result(tmp_path):
    store = _store(tmp_path)
    assert store.ask("om_kb", "oc_group", "产品问题", now=1000)
    assert store.ask("om_duty", "oc_group", "2026-11-23", now=1000, source="wecom_duty")
    assert [item["id"] for item in store.claim(now=1001)] == ["om_kb"]
    assert [item["id"] for item in store.claim(now=1001, source="wecom_duty")] == ["om_duty"]
    answer = parse_answer(ANSWER)
    assert store.finish("om_duty", answer, now=1002) is None
    assert store.finish("om_kb", answer, now=1002, source="wecom_duty") is None
    assert store.finish("om_kb", answer, now=1002) is not None
    assert store.finish("om_duty", answer, now=1121, source="wecom_duty", max_age=120) is None
    assert store.expire(now=1121) == []
    assert [item["question_id"] for item in store.expire(now=1121, source="wecom_duty")] == ["om_duty"]


def test_question_scope_migration_keeps_existing_claim_packets(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.executescript("""
            CREATE TABLE team_kb_questions (
                question_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, text TEXT NOT NULL,
                status TEXT NOT NULL, asked_at INTEGER NOT NULL, claimed_at INTEGER NOT NULL DEFAULT 0,
                answered_at INTEGER NOT NULL DEFAULT 0, answer TEXT NOT NULL DEFAULT '',
                sources_json TEXT NOT NULL DEFAULT '[]', model TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO team_kb_questions (question_id, chat_id, text, status, asked_at)
            VALUES ('om_old', 'oc_group', 'old', 'pending', 10);
        """)
    store = TeamKbQuestionStore(database)
    store.initialize()
    store.initialize()
    assert store.claim(now=11) == [{"id": "om_old", "text": "old", "asked_at": 10, "references": []}]
    assert store.get("om_old")["scope"] == store.get("om_old")["user_name"] == ""
    assert store.ask("om_new", "oc_group", "new", now=12, scope="scope-one", thread_id="omt_topic",
                     user_id="ou_a", user_name="张三")
    assert not store.ask("om_new", "oc_group", "duplicate", now=13, scope="scope-two")
    assert store.claim(now=14) == [{"id": "om_new", "text": "new", "asked_at": 12, "references": [], "scope": "scope-one"}]
    assert store.get("om_new")["thread_id"] == "omt_topic"
    assert store.get("om_new")["user_name"] == "张三"


def _scope_event(message_id, *, chat_id="oc_group", sender="ou_a", **metadata):
    return {
        "header": {"event_id": "ev_" + message_id, "event_type": "im.message.receive_v1", "token": "verify"},
        "event": {
            "sender": {"sender_id": {"open_id": sender}},
            "message": {
                "chat_type": "group", "chat_id": chat_id, "message_id": message_id, "message_type": "text",
                "content": json.dumps({"text": "@_user_1 问题 浮桥谁测的"}),
                "mentions": [{"key": "@_user_1"}], **metadata,
            },
        },
    }


@pytest.mark.asyncio
async def test_gateway_persists_scopes_through_event_restart_and_question_claim(tmp_path):
    config = make_config(runtime=RuntimeConfig(role="gateway"))
    jobs = MessageJobStore(tmp_path / "jobs.sqlite3")
    jobs.initialize()
    queue = MessageJobQueue()
    handler = FeishuEventHandler(config, jobs, queue)
    inputs = [
        _scope_event("om_start", scope="caller-supplied"),
        _scope_event("om_next"),
        _scope_event("om_reply", root_id="om_start", thread_id="omt_topic"),
        _scope_event("om_thread", thread_id="omt_topic"),
        _scope_event("om_root_only", root_id="om_start"),
        _scope_event("om_other_user", root_id="om_start", thread_id="omt_topic", sender="ou_b"),
        _scope_event("om_other_chat", root_id="om_start", thread_id="omt_topic", chat_id="oc_other"),
        _scope_event("om_other_topic", root_id="om_start", thread_id="omt_different"),
        _scope_event("om_malformed", root_id={"id": "om_start"}, thread_id="invalid"),
        _scope_event("om_unknown_sender", root_id="om_start", thread_id="omt_topic", sender=None),
        _scope_event("om_unknown_sender_2", root_id="om_start", thread_id="omt_topic", sender=None),
    ]
    for payload in inputs:
        assert await handler.handle(payload) == {"code": 0}

    recovered = MessageJobStore(jobs.database_path)
    recovered.initialize()
    questions = _store(tmp_path)
    conversations = ConversationStore(4)
    processor = MessageJobProcessor(config, recovered, conversations, FakeAIClient(), FakeFeishuClient(),
                                    team_kb_questions=questions)
    for payload in inputs:
        message_id = payload["event"]["message"]["message_id"]
        assert (await queue.get()).message_id == message_id
        await processor.process_one(message_id)
    claimed = {item["id"]: item for item in questions.claim(limit=len(inputs))}
    scopes = {message_id: item["scope"] for message_id, item in claimed.items()}
    for message_id in ("om_reply", "om_thread", "om_root_only"):
        assert scopes[message_id] == scopes["om_start"]
    assert len(set(scopes.values())) == len(inputs) - 3
    assert all(scope.startswith("feishu-v1-") for scope in scopes.values())
    assert set(claimed["om_reply"]) == {"id", "text", "asked_at", "references", "scope"}
    job = recovered.get("om_reply")
    stored = questions.get("om_reply")
    assert {key: stored[key] for key in ("chat_id", "chat_type", "user_id", "root_id", "thread_id", "scope")} == {
        "chat_id": "oc_group", "chat_type": "group", "user_id": "ou_a", "root_id": "om_start",
        "thread_id": "omt_topic", "scope": job.scope,
    }
    assert job.root_id == "om_start" and job.thread_id == "omt_topic"
    assert recovered.get("om_other_chat").root_id == recovered.get("om_malformed").root_id == ""
    answer = parse_answer(ANSWER)
    await processor.deliver_team_kb_answer(questions.finish("om_reply", answer), format_reply(answer), answer=answer)
    assert conversations.get("oc_group") == []
    await processor.wait_for_background()


@pytest.mark.asyncio
async def test_gateway_without_verification_cannot_resume_context(tmp_path):
    config = make_config(runtime=RuntimeConfig(role="gateway"))
    config = replace(config, feishu=replace(config.feishu, verification_token=""))
    jobs = MessageJobStore(tmp_path / "jobs.sqlite3")
    jobs.initialize()
    handler = FeishuEventHandler(config, jobs, MessageJobQueue())
    for message_id in ("om_one", "om_two"):
        await handler.handle(_scope_event(message_id, thread_id="omt_topic"))
    one, two = jobs.get("om_one"), jobs.get("om_two")
    assert one.scope and two.scope and one.scope != two.scope
    assert one.thread_id == two.thread_id == ""


def test_prefix_answer_validation_and_reply_format():
    assert strip_prefix("问题 浮桥谁测的") == "浮桥谁测的" and strip_prefix(" 问题：浮桥") == "浮桥"
    assert strip_prefix("问题, 浮桥") == "浮桥" and strip_prefix("问题") == "" and strip_prefix("问题：") == ""
    assert strip_prefix("问题是 5000 服起不来") is None and strip_prefix("浮桥的问题 谁测的") is None
    assert format_reply(parse_answer(ANSWER)) == (
        "📒 组内知识库\n\n浮桥建造需要同盟（浮桥 用例集 · 金阳）。\n\n来源：浮桥 用例集（赛季组 · 金阳）")
    assert format_reply(parse_answer({"ok": True, "text": "没找到"})) == "📒 组内知识库\n\n没找到"
    assert format_reply(parse_answer({"ok": False, "reason": "AI 挂了"})) == FAILED_REPLY
    with pytest.raises(QuestionError):
        parse_answer({"ok": True, "text": ""})
    with pytest.raises(QuestionError):
        parse_answer("x")


def test_planner_accepts_the_team_kb_kind_without_steps():
    plan = parse_plan('{"kind":"team_kb","summary":"浮桥谁测的","steps":[]}', allow_legacy_kind=False)
    assert plan.kind is MuliuPlanKind.TEAM_KB
    with pytest.raises(Exception):
        parse_plan('{"kind":"team_kb","summary":"x","steps":[{"path":"/a","args":[],"description":"d"}]}')
    assert "`team_kb`" in MuliuPlanner._build_prompt("浮桥谁测的", "catalog")


class _Planner:
    def __init__(self, kind):
        self.kind, self.calls = kind, []

    async def create_plan_with_trace(self, text):
        self.calls.append(text)
        return MuliuPlanGeneration(plan=MuliuPlan(summary="浮桥谁测的", steps=[], kind=self.kind), raw_responses=())


def _processor(tmp_path, planner, questions):
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), FakeAIClient(), feishu,
                                    operation_planner=planner, team_kb_questions=questions)
    return processor, store, feishu


@pytest.mark.asyncio
async def test_planner_team_kb_and_prefix_queue_the_question_and_finish_the_job(tmp_path):
    questions = _store(tmp_path)
    planner = _Planner(MuliuPlanKind.TEAM_KB)
    processor, store, feishu = _processor(tmp_path, planner, questions)
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "浮桥之前谁测的", now=1000)
    store.create_if_new("om_2", "evt_2", "oc_1", "ou_1", "问题 重启 5000 服要注意什么", now=1000)
    await processor.process_one("om_1")
    await processor.process_one("om_2")
    assert planner.calls == ["浮桥之前谁测的"]  # the prefixed message never reaches the planner
    assert [q["text"] for q in questions.claim(now=1001)] == ["浮桥之前谁测的", "重启 5000 服要注意什么"]
    assert store.get("om_1").status == "done" and feishu.replies == []

    await processor.deliver_team_kb_answer(questions.finish("om_1", parse_answer(ANSWER)), format_reply(parse_answer(ANSWER)))
    assert feishu.replies[0][0] == "om_1" and feishu.replies[0][1].startswith("📒 组内知识库\n\n浮桥建造需要同盟")


@pytest.mark.asyncio
async def test_without_a_gateway_store_the_asker_is_told_it_is_off(tmp_path):
    processor, store, feishu = _processor(tmp_path, _Planner(MuliuPlanKind.TEAM_KB), None)
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "浮桥之前谁测的", now=1000)
    await processor.process_one("om_1")
    assert feishu.replies == [("om_1", "📒 组内知识库问答未启用。")]


@pytest.mark.asyncio
async def test_expired_questions_distinguish_unclaimed_and_claimed_replies(tmp_path):
    questions = _store(tmp_path)
    processor, _, feishu = _processor(tmp_path, _Planner(MuliuPlanKind.TEAM_KB), questions)
    questions.ask("om_claimed", "oc_1", "浮桥", now=1)
    assert questions.claim(now=2)
    questions.ask("om_unclaimed", "oc_1", "浮桥", now=2)
    await _deliver_expired_team_kb_questions(questions, processor)
    assert dict(feishu.replies) == {"om_unclaimed": UNAVAILABLE_REPLY, "om_claimed": CLAIMED_TIMEOUT_REPLY}
    assert "内网知识库服务没有响应" in UNAVAILABLE_REPLY
    assert "整理超时" in CLAIMED_TIMEOUT_REPLY and "没有响应" not in CLAIMED_TIMEOUT_REPLY


def test_gateway_question_endpoints_long_poll_and_deliver(monkeypatch, tmp_path):
    config_path = tmp_path / "gateway-config.json"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(tmp_path / "jobs.sqlite3"), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    feishu = FakeFeishuClient()
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: feishu)
    headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}
    clock = [2000]
    monkeypatch.setattr("src.team_kb_questions.time", type("Clock", (), {"time": staticmethod(lambda: clock[0])}))
    with TestClient(create_app(config_path)) as client:
        assert client.get("/internal/team-kb/questions").status_code == 401
        assert client.get("/internal/team-kb/questions?wait=0", headers=headers).json() == {"items": []}
        questions = TeamKbQuestionStore(tmp_path / "jobs.sqlite3")
        questions.ask("om_expired", "oc_1", "已错过认领窗口", now=1850)
        questions.ask("om_1", "oc_1", "浮桥谁测的", now=1851)
        questions.ask("om_scoped", "oc_1", "追问", scope="opaque-scope", user_id="ou_private")
        claimed = {item["id"]: item for item in client.get("/internal/team-kb/questions?wait=5", headers=headers).json()["items"]}
        assert set(claimed) == {"om_1", "om_scoped"}
        assert set(claimed["om_1"]) == {"id", "text", "asked_at", "references"}
        assert set(claimed["om_scoped"]) == {"id", "text", "asked_at", "references", "scope"}
        assert claimed["om_scoped"]["scope"] == "opaque-scope"
        assert client.post("/internal/team-kb/questions/om_1/answer", json={"ok": True}, headers=headers).status_code == 422
        clock[0] = 2123
        assert questions.expire() and questions.get("om_1")["status"] == "claimed"
        assert client.post("/internal/team-kb/questions/om_1/answer", json=ANSWER, headers=headers).json() == {"status": "ok"}
        assert client.post("/internal/team-kb/questions/om_1/answer", json=ANSWER, headers=headers).status_code == 404
        clock[0] = 2150
        assert client.post("/internal/team-kb/questions/om_scoped/answer", json=ANSWER, headers=headers).status_code == 404
    assert feishu.replies == [("om_1", format_reply(parse_answer(ANSWER)))]


@pytest.mark.parametrize("mention_key", ["@_user_1", "@_user_2"])
def test_live_table_queue_requires_current_protocol_and_replies_to_original_message(monkeypatch, tmp_path, mention_key):
    config_path = tmp_path / "gateway-config.json"
    database = tmp_path / "jobs.sqlite3"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "fixture", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "fixture-app-secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(database), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    monkeypatch.setenv("FEISHU_DUTY_BOT_OPEN_ID", "ou_testbot")
    monkeypatch.delenv("FEISHU_WECOM_TABLE_IDS", raising=False)
    feishu = FakeFeishuClient()
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: feishu)
    headers = {"Authorization": "Bearer fixture", "X-Feishu-Worker-Id": "team-kb"}
    legacy_base = "/internal/team-kb/table-questions"
    base = legacy_base + "-v2"
    event = {
        "header": {"event_id": "ev_test", "event_type": "im.message.receive_v1", "token": "verify"},
        "event": {"message": {
            "chat_type": "group", "chat_id": "oc_test", "message_id": "om_table", "message_type": "text",
            "content": json.dumps({"text": "@_user_1 查表 本周还有哪些任务未完成？"}),
            "mentions": [{"key": mention_key, "id": {"open_id": "ou_other"}}],
        }},
    }
    with TestClient(create_app(config_path)) as client:
        assert client.get(base).status_code == 401
        assert client.post("/feishu/events", json=event).status_code == 200
        assert client.get(base, headers=headers).json() == {"items": []}
        event["event"]["message"]["mentions"][0]["id"]["open_id"] = "ou_testbot"
        assert client.post("/feishu/events", json=event).status_code == 200
        assert client.get("/internal/team-kb/questions", headers=headers).json() == {"items": []}
        assert client.get(legacy_base, headers=headers).status_code == 404
        claimed = client.get(base, headers=headers).json()["items"][0]
        assert "table_ids" not in claimed
        assert claimed["text"] == "本周还有哪些任务未完成？"
        response_path = base + "/om_table/answer"
        answer = {"ok": True, "table_id": "test-plan", "text": "待验收。\n来源：计划 B4:C4\nhttps://example.invalid/internal"}
        assert client.post(legacy_base + "/om_table/answer", headers=headers, json=answer).status_code == 404
        assert client.post(response_path, json=answer).status_code == 401
        assert client.post(response_path, headers=headers, json={**answer, "table_id": "bad/id"}).status_code == 422
        assert client.post(response_path, headers=headers, json=answer).status_code == 200
        assert client.post(response_path, headers=headers, json=answer).status_code == 404
    assert TeamKbQuestionStore(database).get("om_table")["answer"] == ""
    assert feishu.replies == [("om_table", "待验收。\n来源：计划 B4:C4\n[链接已脱敏]")]


def _qa_processor(tmp_path, questions):
    from src.qa_library import QaService, QaStore

    qa_store = QaStore(tmp_path / "jobs.sqlite3")
    qa_store.initialize()
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(make_config(), store, ConversationStore(4), FakeAIClient(), feishu,
                                    operation_planner=_Planner(MuliuPlanKind.TEAM_KB), team_kb_questions=questions,
                                    qa_service=QaService(answer_client=FakeAIClient(), store=qa_store))
    return processor, store, feishu, qa_store


@pytest.mark.asyncio
async def test_reviewed_answers_are_reused_or_sent_along_and_new_answers_go_to_review(tmp_path):
    questions = _store(tmp_path)
    processor, store, feishu, qa_store = _qa_processor(tmp_path, questions)
    kb_id = qa_store.add_archive(source_message_id="om_0", canonical_question="浮桥之前是谁测的", answer="唐黎艳测的",
                                 category="知识库", keywords="浮桥, 谁测, 测试人", scripts="", catalog_digest="",
                                 operator="me", domain="team_kb")

    from src.execution_report import ExecutionReportStore

    reports = ExecutionReportStore(tmp_path / "db.sqlite3")
    reports.initialize()
    reports.set_wiki_group_hints({"oc_1": "来源组"})
    processor._report_store = reports
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "浮桥之前是谁测的？", chat_type="group", now=1000)
    store.set_user_name("om_1", "原提问人")
    processor._member_names["ou_1"] = "缓存姓名"
    await processor.process_one("om_1")
    assert feishu.replies == [("om_1", "📒 组内知识库（已审核答案，问答 #{}）\n\n唐黎艳测的".format(kb_id))]
    reused = qa_store.get_record("om_1")
    assert questions.claim() == [] and reused["status"] == "reused"
    assert tuple(reused[key] for key in ("asker_id", "asker_name", "chat_id", "group_hint")) == (
        "ou_1", "原提问人", "oc_1", "来源组")

    store.create_if_new("om_2", "evt_2", "oc_1", "ou_1", "浮桥是谁测的", now=1000)
    await processor.process_one("om_2")
    claimed = questions.claim()
    assert claimed[0]["references"] == [{"id": kb_id, "question": "浮桥之前是谁测的", "answer": "唐黎艳测的", "stale": False}]

    round_timings = [
        {"round": 1, "ms": 3400, "stop": "toolUse", "tools": ["search_wiki"]},
        {"round": 2, "ms": 1200, "stop": "stop"},
    ]
    answer = parse_answer({**ANSWER, "text": "浮桥由唐黎艳测试（浮桥 用例集 · 唐黎艳）", "round_timings": round_timings})
    assert answer["round_timings"] == round_timings
    asked = questions.get("om_2")["asked_at"]
    await processor.deliver_team_kb_answer(questions.finish("om_2", answer, now=asked + 5), format_reply(answer), answer=answer)
    record = qa_store.get_record("om_2")
    assert record["domain"] == "team_kb" and record["status"] == "pending" and record["answer_ms"] == 5000
    assert record["sources"] == {"team_kb": ANSWER["sources"], "archives": [kb_id]}
    assert record["round_timings"] == round_timings


class CardFeishu(FakeFeishuClient):
    def __init__(self):
        super().__init__()
        self.cards = []

    async def reply_card(self, message_id, card):
        self.cards.append((message_id, card))
        return "om_card"


@pytest.mark.asyncio
async def test_team_kb_answers_go_out_as_feedback_cards_and_votes_reach_the_record(tmp_path):
    questions = _store(tmp_path)
    processor, store, _, qa_store = _qa_processor(tmp_path, questions)
    feishu = CardFeishu()
    processor._feishu_client = feishu
    from src.execution_report import ExecutionReportStore

    reports = ExecutionReportStore(tmp_path / "db.sqlite3")
    reports.initialize()
    reports.set_wiki_group_hints({"oc_1": "来源组"})
    processor._report_store = reports
    store.create_if_new("om_1", "evt_1", "oc_1", "ou_1", "浮桥之前是谁测的", chat_type="group", now=1000)
    processor._member_names["ou_1"] = "张三"
    await processor.process_one("om_1")
    questions.claim()
    answer = parse_answer(ANSWER)
    await processor.deliver_team_kb_answer(questions.finish("om_1", answer), format_reply(answer), answer=answer)
    message_id, card = feishu.cards[0]
    assert message_id == "om_1" and card["header"]["title"]["content"] == "📒 组内知识库"
    assert card["elements"][0]["text"]["content"] == "浮桥建造需要同盟（浮桥 用例集 · 金阳）。\n\n来源：浮桥 用例集（赛季组 · 金阳）"
    assert card["elements"][2]["actions"][1]["value"] == {"action": "qa_feedback", "request_message_id": "om_1", "vote": "down"}
    assert processor.record_qa_feedback("om_1", "down", "ou_9") and qa_store.get_record("om_1")["feedback"] == "down"
    record = qa_store.get_record("om_1")
    assert tuple(record[key] for key in ("asker_id", "asker_name", "chat_id", "group_hint", "feedback_user")) == (
        "ou_1", "张三", "oc_1", "来源组", "ou_9")
    assert not processor.record_qa_feedback("om_unknown", "down", "ou_9")

    await processor.deliver_team_kb_answer(questions.get("om_1"), UNAVAILABLE_REPLY, kind="team_kb_unavailable")
    assert feishu.replies == [("om_1", UNAVAILABLE_REPLY)]  # notices stay plain text, without buttons


@pytest.mark.asyncio
async def test_team_kb_question_passes_group_hint_through_claim(tmp_path):
    from src.execution_report import ExecutionReportStore, MESSAGE_ROUTING_WIKI_GROUP

    questions = _store(tmp_path)
    processor, store, _, _ = _qa_processor(tmp_path, questions)
    processor._config = replace(processor._config, runtime=RuntimeConfig(role="gateway"))
    reports = ExecutionReportStore(tmp_path / "reports.sqlite3")
    reports.initialize()
    reports.set_message_routing_groups({"oc_battle": "wiki", "oc_general": "wiki"})
    reports.set_wiki_group_hints({"oc_battle": "战斗组"})
    reports.set_message_routing_mode(MESSAGE_ROUTING_WIKI_GROUP)
    processor._report_store = reports

    store.create_if_new("om_b1", "evt_b1", "oc_battle", "ou_1", "连击怎么结算", chat_type="group", now=1000)
    store.create_if_new("om_g1", "evt_g1", "oc_general", "ou_1", "通用问题", chat_type="group", now=1001)
    await processor.process_one("om_b1")
    await processor.process_one("om_g1")
    claimed = {item["id"]: item for item in questions.claim(now=1002)}
    assert claimed["om_b1"]["group_hint"] == "战斗组"
    assert "group_hint" not in claimed["om_g1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("late_name", [False, True])
async def test_failed_question_keeps_requester_and_group(tmp_path, monkeypatch, late_name):
    import asyncio
    from src.execution_report import ExecutionReportStore

    questions = _store(tmp_path)
    processor, jobs, _, qa = _qa_processor(tmp_path, questions)
    reports = ExecutionReportStore(tmp_path / "db.sqlite3")
    reports.initialize()
    reports.set_wiki_group_hints({"oc_group": "来源组"})
    processor._report_store = reports
    jobs.create_if_new("om_failed", "evt", "oc_group", "ou_asker", "问题 浮桥怎么建", chat_type="group")
    if not late_name:
        qa.record("old", "历史问题", "回答", sources={}, model="", elapsed_ms=0)
        qa.set_feedback("old", "up", user_id="ou_asker", user_name="张三")
    else:
        release_lookup = asyncio.Event()

        async def members(chat_id):
            assert chat_id == "oc_group"
            await release_lookup.wait()
            return {"ou_asker": "张三"}

        monkeypatch.setattr(processor._feishu_client, "list_chat_member_names", members, raising=False)
    await asyncio.wait_for(processor.process_one("om_failed"), timeout=2)
    if late_name:
        assert questions.get("om_failed")["user_name"] == ""
        release_lookup.set()
        await processor.wait_for_background()
    questions.claim()
    answer = parse_answer({**ANSWER, "ok": False, "partial": True, "error": "timeout"})
    failed = questions.finish("om_failed", answer)
    assert failed["status"] == "failed"
    assert tuple(failed[key] for key in ("user_id", "user_name", "chat_id", "group_hint")) == (
        "ou_asker", "张三", "oc_group", "来源组")
