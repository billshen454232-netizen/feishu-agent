import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.app import create_app
from src.message_worker import ConversationStore, MessageJobProcessor, MessageJobStore
from src.qa_library import (
    DOMAIN_TEAM_KB,
    QA_PENDING,
    QA_REUSED,
    QaService,
    QaStore,
    is_standalone_question,
)
from src.team_kb_questions import TeamKbQuestionStore
from tests.test_team_kb_questions import FakeAIClient, FakeFeishuClient, make_config

_TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))
_SERVER_SPEC = importlib.util.spec_from_file_location("team_kb_server", _TOOLS / "server.py")
server = importlib.util.module_from_spec(_SERVER_SPEC)
_SERVER_SPEC.loader.exec_module(server)
qa_vector_store = server.qa_vector_store
QaVectorStore = qa_vector_store.QaVectorStore


class _FakeEmbedding:
    """Deterministic unit-ish embedder mapping semantic clusters to close vectors."""

    model = "stub-emb"
    base_url = "https://stub.invalid/v1"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            low = text.lower()
            if "浮桥" in text:
                vectors.append([0.99, 0.10, 0.0] if "修" in text or "建" in text else [0.98, 0.14, 0.0])
            elif "解锁" in text or "武将" in text:
                # Deliberately high vector similarity between 关羽 and 张飞 to verify entity guard.
                if "张飞" in text:
                    vectors.append([0.0, 0.995, 0.09])
                elif "关羽" in text:
                    vectors.append([0.0, 0.994, 0.10])
                else:
                    vectors.append([0.0, 0.99, 0.12])
            elif "进入" in text or "玩法" in text:
                vectors.append([0.1, 0.1, 0.98] if "s3" in low else [0.1, 0.11, 0.979])
            elif "报错" in text or "bug" in low or "err" in low:
                vectors.append([0.7, 0.7, 0.1] if "err_101" in low else [0.7, 0.71, 0.09])
            else:
                # Hash fallback so unrelated queries stay nearly orthogonal.
                h = abs(hash(text)) % 100
                vectors.append([0.1 + (h % 5), 0.1 + ((h // 5) % 5), 0.1 + ((h // 25) % 5)])
        return vectors


def _qa_store(tmp_path: Path) -> QaStore:
    store = QaStore(tmp_path / "db.sqlite3")
    store.initialize()
    return store


def test_qa_store_promote_feedback_conflict_retirement_and_sync_items(tmp_path):
    store = _qa_store(tmp_path)
    sources = {"team_kb": [{"title": "浮桥 用例集", "group": "赛季组", "owner": "唐黎艳", "path": "赛季组/唐黎艳/浮桥.md"}]}

    store.record("om_1", "浮桥怎么建造", "需要同盟且消耗木材", sources=sources, model="pi-sonnet", elapsed_ms=120, domain=DOMAIN_TEAM_KB, now=100)
    store.record("om_follow", "它怎么解锁？", "随口一答", sources=sources, model="pi-sonnet", elapsed_ms=90, domain=DOMAIN_TEAM_KB, now=110)

    # Clicking up promotes standalone team_kb answer to active reviewed archive.
    promoted = store.promote_team_kb_feedback("om_1", "up", now=200)
    assert promoted is not None
    items = store.team_kb_sync_items()
    assert len(items) == 1
    assert items[0]["archive_id"] == promoted
    assert items[0]["canonical_question"] == "浮桥怎么建造"
    assert items[0]["answer"] == "需要同盟且消耗木材"
    assert items[0]["source_paths"] == ["赛季组/唐黎艳/浮桥.md"]
    assert items[0]["stale"] is False

    # Follow-up question with pronoun prefix is NOT auto-promoted on thumbs-up.
    assert not is_standalone_question("它怎么解锁？")
    assert store.promote_team_kb_feedback("om_follow", "up", now=210) is None
    assert len(store.team_kb_sync_items()) == 1

    # Clicking down retires auto-archived item created by thumbs-up.
    store.promote_team_kb_feedback("om_1", "down", now=220)
    assert store.team_kb_sync_items() == []
    assert store.get_archive(promoted)["status"] == "retired"

    # Manual / newer archive with the same normalized question retires older duplicate active archive.
    old_id = store.add_archive(
        source_message_id="om_1", canonical_question="浮桥怎么建造？", answer="旧答案",
        category="知识库", keywords="", scripts="浮桥", catalog_digest="", operator="admin",
        domain=DOMAIN_TEAM_KB, now=300,
    )
    new_id = store.add_archive(
        source_message_id="om_1", canonical_question="浮桥怎么建造", answer="新审核答案",
        category="知识库", keywords="", scripts="浮桥", catalog_digest="", operator="admin",
        domain=DOMAIN_TEAM_KB, now=400,
    )
    synced = store.team_kb_sync_items()
    assert [it["archive_id"] for it in synced] == [new_id]
    assert synced[0]["answer"] == "新审核答案"
    assert store.get_archive(old_id)["status"] == "retired"


def test_gateway_qa_sync_endpoint_and_delivery_status(monkeypatch, tmp_path):
    config_path = tmp_path / "gateway-config.json"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(tmp_path / "jobs.sqlite3"), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: FakeFeishuClient())
    headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    with TestClient(create_app(config_path)) as client:
        assert client.get("/internal/team-kb/qa-sync").status_code == 401
        assert client.get("/internal/team-kb/qa-sync", headers=headers).json() == {"items": []}
        qa_store = QaStore(tmp_path / "jobs.sqlite3")
        qa_store.record("om_s", "浮桥怎么建造", "初始答案", sources={"team_kb": []}, model="m", elapsed_ms=10, domain=DOMAIN_TEAM_KB)
        aid = qa_store.add_archive(
            source_message_id="om_s", canonical_question="浮桥怎么建造", answer="审核后答案",
            category="知识库", keywords="", scripts="", catalog_digest="", operator="alice",
            domain=DOMAIN_TEAM_KB, now=100,
        )
        res = client.get("/internal/team-kb/qa-sync", headers=headers)
        assert res.status_code == 200
        assert [it["archive_id"] for it in res.json()["items"]] == [aid]

    # Delivery sets QA_REUSED only for model == "qa-archive"; qa-cache stays QA_PENDING and feedback promotes/retires.
    jobs = MessageJobStore(tmp_path / "delivery.sqlite3")
    jobs.initialize()
    qa_store = QaStore(tmp_path / "delivery.sqlite3")
    qa_store.initialize()
    questions = TeamKbQuestionStore(tmp_path / "delivery.sqlite3")
    questions.initialize()
    feishu = FakeFeishuClient()
    processor = MessageJobProcessor(
        make_config(), jobs, ConversationStore(4), FakeAIClient(), feishu,
        qa_service=QaService(answer_client=FakeAIClient(), store=qa_store),
    )
    questions.ask("om_cached", "oc_1", "浮桥怎么建造", now=100)
    questions.ask("om_rev", "oc_1", "浮桥怎么建造", now=101)
    questions.claim(now=102)
    ans_cached = {"ok": True, "text": "快速缓存回答", "sources": [], "model": "qa-cache", "error": "", "elapsed_ms": 5}
    ans_rev = {"ok": True, "text": "审核通过回答", "sources": [], "model": "qa-archive", "error": "", "elapsed_ms": 5}
    q_cached = questions.finish("om_cached", ans_cached, now=103)
    q_rev = questions.finish("om_rev", ans_rev, now=104)
    import asyncio
    asyncio.run(processor.deliver_team_kb_answer(q_cached, "📒 组内知识库\n\n快速缓存回答", answer=ans_cached))
    asyncio.run(processor.deliver_team_kb_answer(q_rev, "📒 组内知识库\n\n审核通过回答", answer=ans_rev))
    assert qa_store.get_record("om_cached")["status"] == QA_PENDING
    assert qa_store.get_record("om_rev")["status"] == QA_REUSED

    processor.record_qa_feedback("om_cached", "up", "ou_1")
    assert len(qa_store.active_archive(DOMAIN_TEAM_KB)) == 1
    processor.record_qa_feedback("om_cached", "down", "ou_1")
    assert qa_store.active_archive(DOMAIN_TEAM_KB) == []


def test_qa_vector_store_tiers_conflict_freshness_and_entity_guard(tmp_path):
    store = QaVectorStore(tmp_path / "qa-vectors.sqlite3", _FakeEmbedding())
    kb_v1 = "1:1000"
    feature_times = {"赛季组/唐黎艳/浮桥.md": 500}

    # 1. Fast QA auto-caches standalone answer including paraphrased semantic lookup & hit_count increment.
    assert store.record_fast(
        "浮桥怎么建造",
        {"ok": True, "text": "需要同盟。", "sources": [{"path": "赛季组/唐黎艳/浮桥.md", "title": "浮桥"}], "model": "pi-sonnet"},
        kb_v1,
        now=1000,
    )
    hit = store.lookup("如何修建浮桥？", kb_version=kb_v1, feature_times=feature_times)
    assert hit is not None and hit["tier"] == "fast" and hit["answer"] == "需要同盟。"

    # Newer fast answer for conflicting question overwrites older fast answer.
    assert store.record_fast(
        "如何修建浮桥",
        {"ok": True, "text": "需要同盟且消耗木材。", "sources": [{"path": "赛季组/唐黎艳/浮桥.md", "title": "浮桥"}], "model": "pi-sonnet"},
        kb_v1,
        now=1100,
    )
    hit2 = store.lookup("浮桥怎么建造", kb_version=kb_v1, feature_times=feature_times)
    assert hit2 is not None and hit2["tier"] == "fast" and hit2["answer"] == "需要同盟且消耗木材。"

    # 2. Grounded fast answer expires when its source feature is updated.
    assert store.lookup("浮桥怎么建造", kb_version=kb_v1, feature_times={"赛季组/唐黎艳/浮桥.md": 1200}) is None

    # 3. Not-found answer caches under fast_qa for identical kb_version and expires on kb_version change.
    assert store.record_fast(
        "未知系统规则是什么",
        {"ok": True, "text": "知识库里没有相关记录。", "sources": [], "model": "pi-sonnet"},
        kb_v1,
        now=1300,
    )
    nf_hit = store.lookup("未知系统规则是什么", kb_version=kb_v1, feature_times=feature_times)
    assert nf_hit is not None and nf_hit["tier"] == "fast"
    assert store.lookup("未知系统规则是什么", kb_version="2:1400", feature_times=feature_times) is None

    # 4. Reviewed QA takes priority over fast QA even if fast QA is newer, and sync_reviewed purges conflicting fast rows.
    store.record_fast(
        "浮桥怎么建造",
        {"ok": True, "text": "未审核新回答", "sources": [{"path": "赛季组/唐黎艳/浮桥.md"}], "model": "pi-sonnet"},
        kb_v1,
        now=2000,
    )
    sync_stats = store.sync_reviewed([{
        "archive_id": 7,
        "canonical_question": "如何修建浮桥",
        "source_question": "浮桥怎么建造",
        "answer": "已审核权威答案：木材 9000",
        "sources": [{"path": "赛季组/唐黎艳/浮桥.md", "title": "浮桥"}],
        "source_paths": ["赛季组/唐黎艳/浮桥.md"],
        "scripts": "浮桥 用例集",
        "stale": False,
        "updated_at": 1500,  # older than fast created_at=2000, yet Tier 1 still wins & purges fast
    }])
    assert sync_stats == {"synced": 1, "removed": 0, "purged_fast": 1}
    rev_hit = store.lookup("浮桥怎么建造", kb_version=kb_v1, feature_times=feature_times)
    assert rev_hit is not None and rev_hit["tier"] == "reviewed" and rev_hit["answer"] == "已审核权威答案：木材 9000"

    # Fast cache refuses to record over an active non-stale reviewed answer.
    assert store.record_fast("浮桥怎么建造", {"ok": True, "text": "覆盖失败", "sources": [], "model": "pi-sonnet"}, kb_v1, now=3000) is False

    # 5. Entity compatibility guard prevents cross-entity, cross-season, and cross-error-code false hits.
    store.record_fast("张飞怎么解锁", {"ok": True, "text": "卡包抽取张飞", "sources": [], "model": "pi-sonnet"}, kb_v1, now=1500)
    assert store.lookup("关羽怎么解锁", kb_version=kb_v1, feature_times=feature_times) is None
    assert store.lookup("张飞怎么解锁", kb_version=kb_v1, feature_times=feature_times)["answer"] == "卡包抽取张飞"

    store.record_fast("s3 怎么进入", {"ok": True, "text": "S3 入口在赛季界面", "sources": [], "model": "pi-sonnet"}, kb_v1, now=1500)
    assert store.lookup("s2 怎么进入", kb_version=kb_v1, feature_times=feature_times) is None

    store.record_fast("err_101 怎么排查", {"ok": True, "text": "检查端口", "sources": [], "model": "pi-sonnet"}, kb_v1, now=1500)
    assert store.lookup("err_202 怎么排查", kb_version=kb_v1, feature_times=feature_times) is None

    # 6. Follow-up question neither hits nor records.
    assert store.record_fast("它怎么配合队友", {"ok": True, "text": "随便回答", "sources": [], "model": "pi-sonnet"}, kb_v1, now=1600) is False
    assert store.lookup("它怎么配合队友", kb_version=kb_v1, feature_times=feature_times) is None


def test_worker_poller_and_gateway_sync_integration(monkeypatch, tmp_path):
    kb = server.KnowledgeBase(tmp_path / "kb")
    (tmp_path / "kb" / "groups" / "g" / "u").mkdir(parents=True)
    kb.index.features = [{"path": "groups/g/u/bridge.md", "title": "浮桥", "_updated_at": 1000}]
    kb.ai = SimpleNamespace(pi_embedding={"model": "stub-emb", "base_url": "https://stub.invalid/v1"})
    kb.qa_vectors = QaVectorStore(tmp_path / "kb" / "registry" / "qa-vectors.sqlite3", _FakeEmbedding())

    # GatewaySync tolerates missing qa-sync (404/RuntimeError), then syncs reviewed items when available.
    sync = server.GatewaySync(kb, "https://gw.invalid", "tok")
    responses = [
        RuntimeError("HTTP 404"),
        {
            "items": [{
                "archive_id": 12,
                "canonical_question": "浮桥怎么建造",
                "source_question": "",
                "answer": "权威答案：需同盟",
                "sources": [],
                "source_paths": [],
                "scripts": "",
                "stale": False,
                "updated_at": 2000,
            }],
        },
    ]

    def fake_call(method, path, payload=None):
        if path == "/internal/team-kb/features":
            return {"ok": True}
        if path == "/internal/team-kb/decisions":
            return {"items": []}
        if path == "/internal/team-kb/qa-sync":
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return {}

    sync._call = fake_call
    sync.sync_once()  # first sync hits RuntimeError on qa-sync without crashing
    assert sync._qa_sync_warned is True

    # Setup QuestionPoller with mocked tools & pi answer_with_agent.
    fake_tools = SimpleNamespace(embedding=_FakeEmbedding())
    poller = server.QuestionPoller(kb, "https://gw.invalid", "tok")
    poller._tools = fake_tools
    poller._tool_index = kb.index.qa
    agent_calls: list[str] = []

    def fake_answer_with_agent(question, ai, references, tools, session=None, question_id="", pool=None):
        agent_calls.append(question)
        return {"ok": True, "text": "Pi 首次回答", "sources": [{"path": "groups/g/u/bridge.md", "title": "浮桥"}], "model": "pi-sonnet"}

    monkeypatch.setattr(server.qa, "answer_with_agent", fake_answer_with_agent)
    server.pi_context.SessionStore.initialize(kb.root / "registry" / "pi-sessions.sqlite3")

    # First standalone question -> calls Pi agent -> saved in fast_qa.
    res1 = poller._wiki_agent({"text": "如何修建浮桥"}, "om_p1")
    assert res1["model"] == "pi-sonnet" and len(agent_calls) == 1

    # Paraphrased standalone question -> hits fast_qa without invoking Pi agent.
    res2 = poller._wiki_agent({"text": "浮桥怎么建造"}, "om_p2")
    assert res2["ok"] is True and res2["model"] == "qa-cache" and res2["text"] == "Pi 首次回答"
    assert len(agent_calls) == 1

    # Now GatewaySync receives reviewed QA from Gateway -> overrides fast_qa -> hits qa-archive.
    sync.sync_once()
    assert sync._qa_sync_warned is False
    res3 = poller._wiki_agent({"text": "如何修建浮桥"}, "om_p3")
    assert res3["ok"] is True and res3["model"] == "qa-archive" and res3["text"] == "权威答案：需同盟"
    assert len(agent_calls) == 1

    # Scoped session with existing turn bypasses qa_vectors lookup & record_fast.
    scope = "feishu-v1-" + ("a" * 32) + "-" + ("b" * 32)
    sess = server.pi_context.SessionStore(kb.root / "registry" / "pi-sessions.sqlite3", scope, fake_tools.embedding)
    sess.append("om_prev", "前一个问题", "前一个回答")
    res4 = poller._wiki_agent({"text": "浮桥怎么建造", "scope": scope}, "om_p4")
    assert res4["model"] == "pi-sonnet" and len(agent_calls) == 2
