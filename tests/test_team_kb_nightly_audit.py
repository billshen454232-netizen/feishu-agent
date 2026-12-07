import importlib.util
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.admin_app import create_admin_app
from src.app import create_app
from src.execution_report import ExecutionReportStore
from src.qa_library import DOMAIN_TEAM_KB, QaService, QaStore
from src.team_kb_audit import TeamKbAuditStore
from src.team_kb_questions import FAILED_REPLY, TeamKbQuestionStore, format_reply, parse_answer
from tests.test_team_kb_qa_vectors import _FakeEmbedding
from tests.test_team_kb_questions import FakeAIClient, FakeFeishuClient

_TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))
_SERVER_SPEC = importlib.util.spec_from_file_location("team_kb_server", _TOOLS / "server.py")
server = importlib.util.module_from_spec(_SERVER_SPEC)
_SERVER_SPEC.loader.exec_module(server)

qa_vector_store = server.qa_vector_store
nightly_audit = server.nightly_audit
QaVectorStore = qa_vector_store.QaVectorStore


def test_structural_timeout_cache_ttl_and_reply_formatting(tmp_path):
    store = QaVectorStore(tmp_path / "qa-vectors.sqlite3", _FakeEmbedding())
    kb_v1 = "1:1000"
    ftimes = {"cases/a.md": 500}

    # Transient HTTP 429 / busy errors must NOT be cached in fast_qa.
    assert store.record_fast(
        "浮桥怎么建造",
        {"ok": False, "text": "", "sources": [], "model": "", "error": "Pi 问答失败（HTTP 429）"},
        kb_v1,
        now=1000,
    ) is False

    # Structural timeout with partial excerpts IS cached and increments hit_count on reuse.
    assert store.record_fast(
        "浮桥怎么建造",
        {
            "ok": False,
            "partial": True,
            "text": "初步线索：建造需要同盟条件。",
            "sources": [{"path": "cases/a.md", "title": "浮桥", "group": "赛季组", "owner": "张三"}],
            "model": "pi-sonnet",
            "error": "Pi 问答超时（外层终止子进程）",
        },
        kb_v1,
        now=1000,
        failure_ttl_seconds=3600,
    ) is True

    hit = store.lookup("如何修建浮桥", kb_version=kb_v1, feature_times=ftimes, now=1500)
    assert hit is not None and hit["is_failure"] is True and hit["hit_count"] == 1
    assert hit["answer"] == "初步线索：建造需要同盟条件。"
    assert store.failure_hit_counts()["浮桥怎么建造"] == 2  # 1 initial + 1 cached hit

    # format_reply handles both partial failure cache and notice-only failure cache cleanly.
    ans_partial = parse_answer({
        "ok": False, "partial": True, "text": hit["answer"],
        "sources": hit["sources"], "model": "qa-failure-cache", "error": "cached_timeout",
    })
    assert "以下为阶段结果" in format_reply(ans_partial)

    ans_notice = parse_answer({
        "ok": False, "text": qa_vector_store.DEFAULT_FAILURE_NOTICE,
        "sources": [], "model": "qa-failure-cache", "error": "cached_timeout",
    })
    assert "20:00" in format_reply(ans_notice) and format_reply(ans_notice) != FAILED_REPLY

    # Valid cached answer cannot be overwritten by a later structural failure.
    assert store.record_fast(
        "网页支付怎么返利",
        {"ok": True, "text": "赠送 1.7%-2% 黄金。", "sources": [], "model": "pi-sonnet"},
        kb_v1,
        now=1600,
    ) is True
    assert store.record_fast(
        "网页支付怎么返利",
        {"ok": False, "text": "", "sources": [], "model": "", "error": "timeout"},
        kb_v1,
        now=1700,
    ) is False

    # Failure cache expires by TTL, kb_version change, or clear_failure_cache().
    assert store.lookup("浮桥怎么建造", kb_version=kb_v1, feature_times=ftimes, now=5000) is None

    store.record_fast("S15 羁绊规则是什么", {"ok": False, "text": "", "sources": [], "model": "", "error": "context_budget"}, kb_v1, now=2000)
    assert store.clear_failure_cache() == 1
    assert store.lookup("S15 羁绊规则是什么", kb_version=kb_v1, feature_times=ftimes, now=2100) is None


def test_poller_caches_structural_timeout_and_skips_second_pi_call(monkeypatch, tmp_path):
    kb = server.KnowledgeBase(tmp_path / "kb")
    kb.index.features = [{"path": "g/u/doc.md", "title": "超长系统", "_updated_at": 100}]
    kb.ai = SimpleNamespace(pi_embedding={"model": "stub-emb", "base_url": "https://stub.invalid/v1"})
    kb.qa_vectors = QaVectorStore(tmp_path / "kb" / "registry" / "qa-vectors.sqlite3", _FakeEmbedding())

    poller = server.QuestionPoller(kb, "https://gw.invalid", "tok")
    poller._tools = SimpleNamespace(embedding=_FakeEmbedding())
    poller._tool_index = kb.index.qa
    calls = []

    def fake_agent(question, ai, references, tools, session=None, question_id="", pool=None):
        calls.append(question)
        return {"ok": False, "text": "", "sources": [], "model": "", "error": "Pi 问答超时（外层终止子进程）", "elapsed_ms": 90000}

    monkeypatch.setattr(server.qa, "answer_with_agent", fake_agent)

    r1 = poller._wiki_agent({"text": "超长系统第99条怎么测"}, "om_t1")
    assert r1["ok"] is False and len(calls) == 1

    r2 = poller._wiki_agent({"text": "超长系统第99条怎么测"}, "om_t2")
    assert r2["ok"] is False and r2["model"] == "qa-failure-cache" and r2["error"] == "cached_timeout"
    assert len(calls) == 1  # Zero extra LLM call!


def test_gateway_audit_queue_report_and_admin_workflow(monkeypatch, tmp_path):
    config_path = tmp_path / "gateway-config.json"
    db_path = tmp_path / "jobs.sqlite3"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: FakeFeishuClient())
    headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    with TestClient(create_app(config_path)) as client:
        assert client.get("/internal/team-kb/nightly-queue").status_code == 401

        qstore = TeamKbQuestionStore(db_path)
        qa_store = QaStore(db_path)
        now = int(time.time())
        qstore.ask("om_fail_real", "oc_1", "超长表尾行规则", now=now - 20)
        qstore.claim(now=now - 19)
        qstore.finish("om_fail_real", {"ok": False, "text": "", "sources": [], "model": "", "error": "timeout"}, now=now - 10)

        # Cached repeat failure is excluded from raw queue (tracked via hit_count on JKS).
        qstore.ask("om_fail_cached", "oc_1", "超长表尾行规则", now=now - 8)
        qstore.claim(now=now - 7)
        qstore.finish("om_fail_cached", {"ok": False, "text": "cached", "sources": [], "model": "qa-failure-cache", "error": "cached_timeout"}, now=now - 6)

        qa_store.record("om_down", "网页支付加赠比例", "旧回答", sources={"team_kb": []}, model="pi", elapsed_ms=50, domain=DOMAIN_TEAM_KB, now=now - 5)
        qa_store.set_feedback("om_down", "down", user_id="ou_1", now=now - 4)

        qdata = client.get("/internal/team-kb/nightly-queue", headers=headers).json()
        assert {it["id"] for it in qdata["items"]} == {"om_fail_real", "om_down"}

        posted = client.post("/internal/team-kb/nightly-report", headers=headers, json={
            "report_id": "audit-test-1",
            "window_start": qdata["window_start"],
            "window_end": qdata["window_end"],
            "model": "deepseek-v4.1-flash",
            "raw_count": 2,
            "items": [{
                "norm_question": "网页支付加赠比例",
                "question": "网页支付加赠比例",
                "hit_count": 3,
                "failure_types": "点踩 1 / 超时/失败 2",
                "category": "retrieved",
                "diagnosis": "命中 网页支付迭代.md",
                "matched_paths": ["SDK组/网页支付迭代.md"],
                "draft_answer": "网页充值额外赠送 1.7%–2% 黄金。",
                "card_updated": True,
            }],
        })
        assert posted.status_code == 200 and posted.json()["summary"]["retrieved"] == 1

    # Admin API inspects report, requests run-now, and accepts draft straight into qa_archive.
    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    qa_store = QaStore(db_path)
    audit_store = TeamKbAuditStore(db_path)
    admin = TestClient(
        create_admin_app(
            rep_store,
            qa_service=QaService(answer_client=FakeAIClient(), store=qa_store),
            team_kb_audit=audit_store,
        ),
        base_url="http://127.0.0.1:8901",
    )
    adm_hdr = {"X-Admin-Request": "1"}
    assert admin.get("/api/summary").json()["team_kb_audit_open"] == 1
    latest = admin.get("/api/team-kb/audit/latest").json()
    assert latest["items"][0]["hit_count"] == 3
    item_id = latest["items"][0]["item_id"]

    decided = admin.post(
        f"/api/team-kb/audit/items/{item_id}/decision",
        headers=adm_hdr,
        json={"action": "accept", "answer": "网页充值赠送额外 1.7%–2% 黄金（已确认）。"},
    ).json()
    assert decided["status"] == "resolved" and decided["archive_id"] > 0
    synced = qa_store.team_kb_sync_items()
    assert len(synced) == 1 and "1.7%–2%" in synced[0]["answer"]

    assert admin.post("/api/team-kb/audit/run-now", headers=adm_hdr).status_code == 200
    assert audit_store.is_run_requested() is True


def test_nightly_prescan_clustering_card_boost_and_schedule(monkeypatch, tmp_path):
    kb_root = tmp_path / "kb"
    cases_dir = kb_root / "cases"
    # Create 70 docs (past MAX_RECENT_DOCS=64) plus a 20,000-char doc (past 7,200-char chunk cap) + prose doc without card.
    (cases_dir / "SDK组").mkdir(parents=True)
    for i in range(68):
        (cases_dir / "SDK组" / f"filler_{i:02d}.md").write_text(f"---\ntitle: filler_{i}\ngroup: SDK组\nowner: a\n---\n无关内容 {i}\n", encoding="utf-8")

    long_tail = ("无关前置内容。\n" * 1200) + "| 网页充值 | 加赠黄金 | P0 | web端充值 | 完成支付 | 额外赠送 1.7%–2% 黄金 | | |\n"
    (cases_dir / "SDK组" / "网页支付迭代.md").write_text(
        "---\ntitle: 网页支付迭代\ngroup: SDK组\nowner: shentao\n---\n# 网页支付迭代\n" + long_tail,
        encoding="utf-8",
    )

    kb = server.KnowledgeBase(kb_root)
    kb.index.load()
    kb.qa_vectors = QaVectorStore(kb_root / "registry" / "qa-vectors.sqlite3", _FakeEmbedding())
    kb.ai = SimpleNamespace(
        models=[{"model": "gpt-6.2-sol", "base_url": "https://api.invalid/v1", "api_key": "k", "priority": 100}],
        pi_embedding=None,
        pi_subagents=SimpleNamespace(_models=[{"model": "deepseek-v4.1-flash", "base_url": "https://api.invalid/v1", "api_key": "k"}]),
        pi_nightly_audit={"enabled": True, "hour": 20, "minute": 0, "lookback_hours": 24, "max_clusters": 20, "models": []},
    )

    # Record daytime cached timeout so we verify clustering folds hit_count & nightly audit clears it.
    kb.qa_vectors.record_fast("网页端充值黄金怎么赠送", {"ok": False, "text": "", "sources": [], "model": "", "error": "timeout"}, "70:100", now=1000)
    kb.qa_vectors.lookup("网页端充值黄金怎么赠送", kb_version="70:100", feature_times={}, now=1100)  # hit_count=1 -> total=2

    # Prescan finds the answer even past 20,000 chars and past 68 docs!
    prescan = nightly_audit.full_text_prescan("网页端充值黄金怎么赠送", kb)
    assert prescan and prescan[0]["path"] == "SDK组/网页支付迭代.md"
    assert any("1.7%–2%" in s["text"] for s in prescan[0]["snippets"])

    # Mock cheap audit model response.
    def fake_complete(self, system, user, max_tokens=700):
        if "网页端充值" in user or "网页支付" in user:
            return json.dumps({
                "category": "retrieved",
                "diagnosis": "正文深处有明确规则但白天超长截断未搜到",
                "matched_paths": ["SDK组/网页支付迭代.md"],
                "draft_answer": "在网页充值中心，额外赠送 1.7%–2% 黄金。",
                "card_keywords": ["网页充值返利", "web加赠"],
                "card_questions": ["网页端充值黄金怎么赠送"],
            }, ensure_ascii=False), "deepseek-v4.1-flash"
        return json.dumps({
            "category": "gap",
            "diagnosis": "全库确实缺少该玩法说明",
            "matched_paths": [],
            "draft_answer": "",
            "card_keywords": [],
            "card_questions": [],
            "suggested_group": "战斗组",
            "suggested_owner": "",
        }, ensure_ascii=False), "deepseek-v4.1-flash"

    monkeypatch.setattr(server.cards.CardAI, "complete", fake_complete)
    monkeypatch.setattr(server.cards, "commit", lambda *a, **kw: None)

    posted_reports = []

    def fake_gw(method, path, payload=None):
        if method == "GET" and path.startswith("/internal/team-kb/nightly-queue"):
            return {
                "window_start": 100,
                "window_end": 2000,
                "run_requested": False,
                "items": [
                    {"kind": "failed", "id": "om_1", "question": "网页端充值黄金怎么赠送", "answer": "", "error": "timeout"},
                    {"kind": "down", "id": "om_2", "question": "网页端充值黄金怎么赠送", "answer": "答错了", "error": "feedback:down"},
                    {"kind": "failed", "id": "om_3", "question": "新未知机制怎么触发", "answer": "", "error": "timeout"},
                ],
            }
        if method == "POST" and path == "/internal/team-kb/nightly-report":
            posted_reports.append(payload)
            return {"report_id": payload["report_id"], "clusters": len(payload["items"]), "summary": {"ok": 1}}
        return {}

    ts_1959 = int(datetime(2026, 12, 7, 19, 59).timestamp())
    ts_2001 = int(datetime(2026, 12, 7, 20, 1).timestamp())

    # Before 20:00 and not requested -> skips automatically.
    assert nightly_audit.run_once(kb, fake_gw, now=ts_1959) is None

    # After 20:00 -> executes triage, boosts card, clears failure cache, pushes report.
    saved = nightly_audit.run_once(kb, fake_gw, now=ts_2001)
    assert saved is not None and len(posted_reports) == 1
    items_by_q = {it["question"]: it for it in posted_reports[0]["items"]}
    assert items_by_q["网页端充值黄金怎么赠送"]["hit_count"] == 3  # 2 cached failures + 1 down
    assert items_by_q["网页端充值黄金怎么赠送"]["category"] == "retrieved"
    assert items_by_q["网页端充值黄金怎么赠送"]["card_updated"] is True
    assert items_by_q["新未知机制怎么触发"]["category"] == "gap"

    # Card was created/enriched cleanly for prose doc with boosted keywords & questions.
    card_text = (kb_root / "cards" / "SDK组" / "网页支付迭代.md").read_text(encoding="utf-8")
    assert "网页充值返利" in card_text and "网页端充值黄金怎么赠送" in card_text

    # Failure cache was cleared after nightly run.
    assert kb.qa_vectors.failure_hit_counts() == {}

    # Running again same calendar day without force/request skips cleanly.
    assert nightly_audit.run_once(kb, fake_gw, now=ts_2001 + 120) is None
