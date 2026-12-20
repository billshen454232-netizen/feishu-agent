import csv
import importlib.util
import io
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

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

        # Cached failures retain their own source identity for nightly counts.
        qstore.ask("om_fail_cached", "oc_1", "超长表尾行规则", now=now - 8)
        qstore.claim(now=now - 7)
        qstore.finish("om_fail_cached", {"ok": False, "text": "cached", "sources": [], "model": "qa-failure-cache", "error": "cached_timeout"}, now=now - 6)

        qa_store.record("om_down", "网页支付加赠比例", "旧回答", sources={"team_kb": []}, model="pi", elapsed_ms=50, domain=DOMAIN_TEAM_KB, now=now - 5)
        qa_store.set_feedback("om_down", "down", user_id="ou_1", now=now - 4)

        qdata = client.get("/internal/team-kb/nightly-queue", headers=headers).json()
        assert {it["id"] for it in qdata["items"]} == {"om_fail_real", "om_fail_cached", "om_down"}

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

    # Cache lifetime is unchanged; report counts come from Gateway events.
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
                "suggested_group": "AI猜测组",
                "suggested_owner": "AI猜测人",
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

    posted_reports, marks = [], []
    def fake_verify(gap, **kwargs):
        assert posted_reports
        return dict(gap, reason='weight_optimization')
    monkeypatch.setattr(server.gap_coverage, 'verify_gap_coverage', fake_verify)

    def fake_gw(method, path, payload=None):
        if '/open-gaps?' in path:
            return {'items': [{'item_type': 'audit', 'item_id': 42, 'report_id': posted_reports[0]['report_id']},
                              *[{'item_type': 'feedback', 'item_id': str(i)} for i in range(30)]]}
        if path.endswith('/coverage/mark'):
            marks.extend(payload['entries'])
            return {'marked': len(marks)}
        if method == "GET" and path.startswith("/internal/team-kb/nightly-queue"):
            return {
                "window_start": 100,
                "window_end": 2000,
                "run_requested": False,
                "items": [
                    {"kind": "failed", "id": "om_1", "question": "网页端充值黄金怎么赠送", "error": "timeout",
                     "group": "A组", "asker": "张三", "asker_id": "ou_a", "timestamp": 200},
                    {"kind": "down", "id": "om_2", "question": "网页端充值黄金怎么赠送", "answer": "答错了",
                     "group": "A组", "asker": "李四", "asker_id": "ou_b", "timestamp": 250},
                    {"kind": "failed", "id": "om_cached", "question": "网页端充值黄金怎么赠送？", "error": "cached_timeout",
                     "group": "A组", "asker": "张三", "asker_id": "ou_a", "timestamp": 300},
                    {"kind": "failed", "id": "om_other_group", "question": "网页端充值黄金怎么赠送", "error": "timeout",
                     "group": "B组", "asker": "王五", "timestamp": 400},
                    {"kind": "failed", "id": "om_3", "question": "新未知机制怎么触发", "answer": "", "error": "timeout"},
                ],
            }
        if method == "POST" and path == "/internal/team-kb/nightly-report":
            posted_reports.append(payload)
            return {"report_id": payload["report_id"], "clusters": len(payload["items"]), "summary": {"ok": 1},
                    "boosted_gaps": [{"item_type": "audit", "item_id": 42}]}
        return {}

    ts_1959 = int(datetime(2026, 12, 7, 19, 59).timestamp())
    ts_2001 = int(datetime(2026, 12, 7, 20, 1).timestamp())

    # Before 20:00 and not requested -> skips automatically.
    assert nightly_audit.run_once(kb, fake_gw, now=ts_1959) is None

    # After 20:00 -> executes triage, boosts card, clears failure cache, pushes report.
    saved = nightly_audit.run_once(kb, fake_gw, now=ts_2001)
    assert saved is not None and len(posted_reports) == 1
    assert [m['item_id'] for m in marks] == [42, *map(str, range(20))]
    items = {it["suggested_group"]: it for it in posted_reports[0]["items"]}
    assert items["A组"]["hit_count"] == 3
    assert items["A组"]["category"] == "retrieved"
    assert items["A组"]["sample_answer"] == "答错了"
    assert items["A组"]["card_updated"] is True
    assert items["A组"]["suggested_owner"] == "张三、李四"
    assert items["A组"]["source_ids"] == ["om_1", "om_2", "om_cached"]
    assert items["B组"]["suggested_owner"] == "王五" and items["B组"]["hit_count"] == 1
    assert items["B组"]["source_ids"] == ["om_other_group"]
    assert items[""]["category"] == "gap"

    # Card was created/enriched cleanly for prose doc with boosted keywords & questions.
    card_text = (kb_root / "cards" / "SDK组" / "网页支付迭代.md").read_text(encoding="utf-8")
    assert "网页充值返利" in card_text and "网页端充值黄金怎么赠送" in card_text

    # Failure cache was cleared after nightly run.
    assert kb.qa_vectors.failure_hit_counts() == {}

    # Running again same calendar day without force/request skips cleanly.
    assert nightly_audit.run_once(kb, fake_gw, now=ts_2001 + 120) is None


def test_audit_export_group_cards_and_review_lifecycle(monkeypatch, tmp_path):
    config_path = tmp_path / "gateway-config.json"
    db_path = tmp_path / "jobs.sqlite3"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
        "team_kb": {
            "enabled": True,
            "wiki_group_hints": {"oc_season": "赛季组", "oc_battle": "战斗组"},
        },
    }), encoding="utf-8")

    sent_cards = []

    class SpyFeishu(FakeFeishuClient):
        async def send_card(self, chat_id: str, card: dict) -> str:
            sent_cards.append((chat_id, card))
            return f"om_card_{len(sent_cards)}"

    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: SpyFeishu())
    headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    rep_store.set_wiki_group_hints({"oc_season": "赛季组", "oc_battle": "战斗组"})
    qa_store = QaStore(db_path)
    audit_store = TeamKbAuditStore(db_path)
    audit_store.initialize()
    audit_store.set_notify_chats(["oc_admin"])

    with TestClient(create_app(config_path)) as client:
        posted = client.post("/internal/team-kb/nightly-report", headers=headers, json={
            "report_id": "audit-export-1",
            "window_start": 100,
            "window_end": 200,
            "model": "deepseek-v4.1-flash",
            "public_url": "http://10.27.0.36:8090",
            "raw_count": 3,
            "items": [
                {
                    "norm_question": "中兴活动什么霸业阶段开启",
                    "question": "中兴活动什么霸业阶段开启",
                    "hit_count": 2,
                    "failure_types": "点踩 1 / 超时 1",
                    "category": "gap",
                    "diagnosis": "全库未命中",
                    "suggested_group": "赛季组",
                    "suggested_owner": "金阳",
                    "sample_answer": "上次错答：霸业阶段一开启",
                },
                {
                    "norm_question": "震怖机制触发条件",
                    "question": "震怖机制触发条件",
                    "hit_count": 1,
                    "failure_types": "超时 1",
                    "category": "gap",
                    "diagnosis": "全库未命中",
                    "suggested_group": "战斗组",
                    "suggested_owner": "",
                },
                {
                    "norm_question": "网页端充值返利",
                    "question": "网页端充值返利",
                    "hit_count": 1,
                    "failure_types": "点踩 1",
                    "category": "retrieved",
                    "diagnosis": "已补充卡片",
                    "matched_paths": ["SDK组/网页支付.md"],
                    "draft_answer": "赠送 1.7%-2% 黄金。",
                    "card_updated": True,
                },
            ],
        })
        assert posted.status_code == 200

        # Group cards + summary card pushed with unmasked intranet links.
        by_chat = {cid: json.dumps(card, ensure_ascii=False) for cid, card in sent_cards}
        assert set(by_chat) == {"oc_season", "oc_battle", "oc_admin"}
        assert "http://10.27.0.36:8090/audit-confirm.html#group=%E8%B5%9B%E5%AD%A3%E7%BB%84" in by_chat["oc_season"]
        assert "[内部IP]" not in by_chat["oc_season"]
        assert "中兴活动什么霸业阶段开启" in by_chat["oc_season"]
        assert "震怖机制触发条件" not in by_chat["oc_season"]
        assert "http://10.27.0.36:8090/audit-confirm.html#group=%E6%88%98%E6%96%97%E7%BB%84" in by_chat["oc_battle"]
        assert "http://10.27.0.36:8090/audit-confirm.html" in by_chat["oc_admin"]

        # Admin CSV & Markdown export.
        from src.team_kb_reviews import TeamKbReviewStore
        review_store = TeamKbReviewStore(db_path)
        review_store.initialize()
        admin = TestClient(
            create_admin_app(
                rep_store,
                qa_service=QaService(answer_client=FakeAIClient(), store=qa_store),
                team_kb_reviews=review_store,
                team_kb_audit=audit_store,
            ),
            base_url="http://127.0.0.1:8901",
        )
        adm_hdr = {"X-Admin-Request": "1"}
        csv_resp = admin.get("/api/team-kb/audit/export?format=csv")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]
        assert "原回答(原结论)" in csv_resp.text and "上次错答：霸业阶段一开启" in csv_resp.text
        assert "中兴活动什么霸业阶段开启" in csv_resp.text and "震怖机制触发条件" in csv_resp.text
        csv_group_resp = admin.get("/api/team-kb/audit/export?format=csv&group=%E8%B5%9B%E5%AD%A3%E7%BB%84")
        assert csv_group_resp.status_code == 200 and "中兴活动什么霸业阶段开启" in csv_group_resp.text and "震怖机制触发条件" not in csv_group_resp.text
        md_resp = admin.get("/api/team-kb/audit/export?format=md&status=open")
        assert md_resp.status_code == 200
        assert "audit-export-1" in md_resp.text and "上次原回答(原结论)" in md_resp.text and "上次错答：霸业阶段一开启" in md_resp.text

        items = client.get("/internal/team-kb/audit/items", headers=headers).json()["items"]
        season_item = next(it for it in items if it["question"] == "中兴活动什么霸业阶段开启")
        battle_item = next(it for it in items if it["question"] == "震怖机制触发条件")

        # 1) Text answer -> qa_archive (resolves immediately).
        c1 = client.post(
            f"/internal/team-kb/audit/items/{battle_item['item_id']}/confirm",
            headers=headers,
            json={"mode": "text_archive", "answer": "处于控制状态下无法行动并触发震怖。", "operator": "滕景霖"},
        )
        assert c1.status_code == 200 and c1.json()["item"]["status"] == "resolved"
        assert any("无法行动" in row["answer"] for row in qa_store.team_kb_sync_items())

        # 2) A document can address both the audit item and the original down vote.
        qa_store.record('down-review', season_item['question'], '原回答', sources={'team_kb': []},
                        model='test', elapsed_ms=1, domain=DOMAIN_TEAM_KB)
        qa_store.set_feedback('down-review', 'down', user_id='u')
        def link_feedback(review_id):
            response = client.post('/internal/team-kb/feedback/down-review/confirm', headers=headers,
                                   json={'mode': 'upload_review', 'review_id': review_id, 'operator': '金阳'})
            assert response.status_code == 200 and response.json()['item']['status'] == 'correcting'

        assert client.post("/internal/team-kb/reviews", headers=headers, json={"items": [{
            "id": "rev-audit-1",
            "path": "赛季组/金阳/中兴活动.md",
            "name": "中兴活动.md",
            "group": "赛季组",
            "uploader": "金阳",
            "owner": "金阳",
            "cases": 1,
            "uploaded_at": 1000,
        }]}).status_code == 200
        c2 = client.post(
            f"/internal/team-kb/audit/items/{season_item['item_id']}/confirm",
            headers=headers,
            json={"mode": "upload_review", "review_id": "rev-audit-1", "operator": "金阳"},
        )
        assert c2.status_code == 200 and c2.json()["item"]["status"] == "reviewing"
        link_feedback('rev-audit-1')

        assert admin.post("/api/team-kb/reviews/rev-audit-1/decision", headers=adm_hdr, json={"action": "reject", "note": "缺阶段条件"}).status_code == 200
        assert client.post("/internal/team-kb/reviews/rev-audit-1/applied", headers=headers, json={"ok": True}).status_code == 200
        reopened = next(it for it in client.get("/internal/team-kb/audit/items", headers=headers).json()["items"] if it["item_id"] == season_item["item_id"])
        assert reopened["status"] == "open" and reopened["review_id"] == ""
        assert qa_store.get_record('down-review')['status'] == 'pending'

        # Resubmit and approve -> auto-resolves audit item.
        assert client.post("/internal/team-kb/reviews", headers=headers, json={"items": [{
            "id": "rev-audit-2",
            "path": "赛季组/金阳/中兴活动.md",
            "name": "中兴活动.md",
            "group": "赛季组",
            "uploader": "金阳",
            "owner": "金阳",
            "cases": 1,
            "uploaded_at": 1005,
        }]}).status_code == 200
        assert client.post(
            f"/internal/team-kb/audit/items/{season_item['item_id']}/confirm",
            headers=headers,
            json={"mode": "upload_review", "review_id": "rev-audit-2", "operator": "金阳"},
        ).status_code == 200
        link_feedback('rev-audit-2')
        assert admin.post("/api/team-kb/reviews/rev-audit-2/decision", headers=adm_hdr, json={"action": "approve"}).status_code == 200
        assert qa_store.get_record('down-review')['status'] == 'correcting'
        assert client.post("/internal/team-kb/reviews/rev-audit-2/applied", headers=headers, json={"ok": True}).status_code == 200
        resolved = next(it for it in client.get("/internal/team-kb/audit/items", headers=headers).json()["items"] if it["item_id"] == season_item["item_id"])
        assert resolved["status"] == "resolved"
        assert qa_store.get_record('down-review')['status'] == 'archived'
        log = audit_store.workbench_resolved_page()['items']
        fb = next(row for row in log if row['source_type'] == 'feedback')
        assert fb['doc_path'] == '赛季组/金阳/中兴活动.md' and fb['submit_mode'] == 'upload_doc'


def test_intranet_audit_confirm_endpoints(monkeypatch, tmp_path):
    import base64
    import http.cookiejar
    import threading
    import urllib.error
    import urllib.request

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
    gw_headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    kb_root = tmp_path / "kb"
    (kb_root / "cases" / "系统组").mkdir(parents=True)
    (kb_root / "cases" / "赛季组").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root, public_url="http://10.27.0.36:8090")
    server._sync_entry_pages(kb_root / "site")
    assert not (kb_root / "site" / "audit-confirm.html").exists()

    def fake_ldap(**kwargs):
        assert kwargs.get("password") == "ok"
        return {"username": "shentao", "display_name": "沈涛(shentao)", "cn": "沈涛", "department": "测试"}

    auth = server.ad_auth.AuthManager(tmp_path / "auth", groups_fn=kb.groups, ldap_fn=fake_ldap)

    with TestClient(create_app(config_path)) as gw_client:
        gw_client.post("/internal/team-kb/nightly-report", headers=gw_headers, json={
            "report_id": "audit-jks-1",
            "window_start": 100,
            "window_end": 200,
            "model": "m",
            "raw_count": 3,
            "items": [
                {"norm_question": "q1", "question": "问题一", "hit_count": 1, "category": "gap", "suggested_group": "系统组"},
                {"norm_question": "q2", "question": "问题二", "hit_count": 1, "category": "gap", "suggested_group": "系统组"},
                {"norm_question": "q3", "question": "问题三", "hit_count": 1, "category": "gap", "suggested_group": "赛季组"},
            ],
        })

        def gw_bridge(method, path, payload=None):
            if method == "GET":
                r = gw_client.get(path, headers=gw_headers)
            else:
                r = gw_client.post(path, headers=gw_headers, json=payload or {})
            assert r.status_code < 400, r.text
            return r.json()

        class FakeSync:
            def __init__(self):
                self.woken = 0
            def wake(self):
                self.woken += 1

        sync_spy = FakeSync()
        monkeypatch.setattr(server.Handler, "kb", kb)
        monkeypatch.setattr(server.Handler, "auth", auth)
        monkeypatch.setattr(server.Handler, "gateway_call", gw_bridge)
        monkeypatch.setattr(server.Handler, "sync", sync_spy)
        monkeypatch.setattr(server.KnowledgeBase, "_git_commit", lambda self, *a, **kw: None)

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        def call(method, path, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        try:
            # Hidden by default when audit_confirm_enabled=False.
            st, hidden_page = call("GET", "/audit-confirm.html")
            assert st == 404
            st, hidden_api = call("GET", "/api/audit/items")
            assert st == 404

            # Enable explicitly to verify full workflow while feature flag is off in prod.
            monkeypatch.setattr(server.Handler, "audit_confirm_enabled", True)
            server._sync_entry_pages(kb_root / "site", include_audit_confirm=True)
            assert (kb_root / "site" / "audit-confirm.html").is_file()

            with urllib.request.urlopen(base + "/audit-confirm.html", timeout=5) as resp:
                assert resp.status == 200 and "夜间巡检人工确认与补充" in resp.read().decode("utf-8")

            st, denied = call("GET", "/api/audit/items")
            assert st == 401

            st, login = call("POST", "/api/auth/login", {"username": "shentao", "password": "ok", "group": "系统组"})
            assert st == 200 and login["user"]["name"] == "沈涛"

            st, data = call("GET", "/api/audit/items")
            assert st == 200 and data["ok"] is True and len(data["items"]) == 3
            items_by_q = {it["question"]: it for it in data["items"]}

            # Mode 1: text_archive -> directly resolved, zero files in cases/ or pending/.
            st, res1 = call("POST", f"/api/audit/items/{items_by_q['问题一']['item_id']}/confirm", {
                "mode": "text_archive",
                "canonical_question": "问题一标准问法",
                "answer": "直接归档标准答案",
            })
            assert st == 200 and res1["ok"] is True and res1["item"]["status"] == "resolved"
            assert not list((kb_root / "cases").rglob("*.md"))

            # Mode 2: doc_draft -> held in pending/, item status becomes reviewing, NOT committed to cases/.
            st, res2 = call("POST", f"/api/audit/items/{items_by_q['问题二']['item_id']}/confirm", {
                "mode": "doc_draft",
                "canonical_question": "问题二标准问法",
                "answer": "需要管理员审核进库的规则说明。",
            })
            assert st == 200 and res2["ok"] is True and res2["item"]["status"] == "reviewing"
            assert res2["upload"]["files"][0]["status"] == "held"
            assert res2["item"]["review_id"] == res2["upload"]["files"][0]["review_id"]
            assert not list((kb_root / "cases").rglob("*.md"))

            # Mode 3: upload_review -> real .md upload held in pending/, item status becomes reviewing.
            md_body = "# 问题三补充\n\n## 开启条件\n- 霸业阶段三开启\n".encode("utf-8")
            st, res3 = call("POST", f"/api/audit/items/{items_by_q['问题三']['item_id']}/confirm", {
                "mode": "upload_review",
                "allow_cross_group": True,
                "group": "赛季组",
                "files": [{"name": "问题三.md", "content": base64.b64encode(md_body).decode("ascii")}],
            })
            assert st == 200 and res3["ok"] is True and res3["item"]["status"] == "reviewing"
            assert res3["item"]["submitted_by"] == "沈涛"
            assert sync_spy.woken >= 3
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_export_workbench_feedback_matches_list_filters_and_order(monkeypatch, tmp_path):
    db_path = tmp_path / "feedback.sqlite3"
    store = TeamKbAuditStore(db_path)
    qa = QaStore(db_path)
    questions = TeamKbQuestionStore(db_path)
    store.initialize()
    qa.initialize()
    questions.initialize()
    now = int(time.time())
    monkeypatch.setattr("src.team_kb_audit.time.time", lambda: now)
    group = "系统组 & 工具"
    question = '问题, 带"引号"\n第二行 | <备注>'
    original = '原回答, "结论"\r\n下一行'

    def record(mid, at, *, grp=group, text="问题", answer="原回答", status="pending", sources=None):
        if sources is None:
            sources = [{"group": grp, "title": "文档"}] if grp else []
        qa.record(mid, text, answer, sources={"team_kb": sources}, model="model-qa",
                  elapsed_ms=1, domain=DOMAIN_TEAM_KB, now=at - 1, status=status,
                  group_hint=grp, asker_name="原提问人乙")
        assert qa.set_feedback(mid, "down", user_id="ou_export", user_name="反馈人甲", now=at)

    def fail(mid, at, *, error):
        questions.ask(mid, "oc_export", "失败问题", now=at - 2, group_hint=group)
        assert [q["id"] for q in questions.claim(now=at - 1)] == [mid]
        assert questions.finish(mid, {"ok": False, "text": "", "sources": [], "model": "model-failed", "error": error}, now=at)

    def csv_rows(**filters):
        result = store.export_workbench_feedback(**filters)
        assert result["ok"] is True and result["content"].startswith("\ufeff")
        return list(csv.DictReader(io.StringIO(result["content"][1:], newline="")))

    sources = [{"group": group, "path": '系统组/手册, "A".md'}, {"title": "备用来源"}]
    record("target-z", now - 100, text=question, answer=original, sources=sources)
    fail("target-a", now - 100, error="timeout")
    for i in range(53):
        record(f"target-{i:02d}", now - 120 - i)
    record("other-newer", now - 10, grp="其他组")
    record("ungrouped", now - 20, grp="", text="=1+1")
    record("old", now - 2 * 86400)
    record("archived", now - 30, status="archived")
    record("dismissed", now - 35, status="dismissed")
    fail("cached", now - 40, error="cached_timeout")

    filters = {"days": 1, "status": "open", "group": group}
    rows = csv_rows(**filters)
    page1 = store.workbench_feedback_page(**filters, page_size=50, now=now)
    page2 = store.workbench_feedback_page(**filters, page=2, page_size=50, now=now)
    assert page1["total"] == len(rows) == 55
    assert [row["ID"] for row in rows] == [item["id"] for item in page1["items"] + page2["items"]]
    assert [row["ID"] for row in csv_rows(**filters, limit=2)] == ["target-a", "target-z"]
    assert rows[0]["类型"] == "failed" and rows[0]["失败原因"] == "timeout"
    assert rows[0]["回答模型"] == "model-failed" and rows[0]["当时机器人原回答(原结论)"] == ""
    assert rows[1] == {
        "ID": "target-z", "类型": "down", "状态": "pending", "归属组": group, "提问人": "原提问人乙", "反馈人": "反馈人甲",
        "时间": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 100)),
        "问题": question, "当时机器人原回答(原结论)": original,
        "引用来源": '系统组/手册, "A".md, 备用来源', "失败原因": "", "回答模型": "model-qa", "覆盖原因": "",
    }
    assert csv_rows(days=1, status="archived", group=group)[0]["ID"] == "archived"
    assert len(csv_rows(days=1, status="all", group=group)) == 56
    assert csv_rows(group=group)[-1]["ID"] == "old"
    assert csv_rows(days=1, status="unknown", group="all")[0]["ID"] == "other-newer"
    ungrouped = csv_rows(days=1, group="未分组")
    assert [(r["ID"], r["归属组"], r["问题"]) for r in ungrouped] == [("ungrouped", "未分组", "'=1+1")]

    result = store.export_workbench_feedback(group="不存在")
    assert result["media_type"] == "text/csv; charset=utf-8"
    assert re.fullmatch(r"feedback-anomalies-\d{8}\.csv", result["filename"])
    assert list(csv.reader(io.StringIO(result["content"].removeprefix("\ufeff")))) == [list(rows[1])]
    md = store.export_workbench_feedback(fmt="md", **filters, limit=2)
    assert md["ok"] is True and md["media_type"] == "text/markdown; charset=utf-8"
    assert re.fullmatch(r"feedback-anomalies-\d{8}\.md", md["filename"])
    assert not md["content"].startswith("\ufeff")
    assert "近 1 天 · 待处理 · 系统组 &amp; 工具 · 导出 2 / 55 条" in md["content"]
    assert '问题, 带"引号"<br>第二行 \\| &lt;备注&gt;' in md["content"]
    assert '原回答, "结论"<br>下一行' in md["content"]
    assert "备用来源" in md["content"] and "timeout" in md["content"]
    assert "导出 0 / 0 条" in store.export_workbench_feedback(fmt="md", group="不存在")["content"]


def test_member_workbench_sample_answer_feedback_and_reviews(monkeypatch, tmp_path):
    import http.cookiejar
    import threading
    import urllib.error
    import urllib.request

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
    gw_headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    kb_root = tmp_path / "kb"
    (kb_root / "cases" / "系统组").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root, public_url="http://10.27.0.36:8090")
    server._sync_entry_pages(kb_root / "site")
    assert (kb_root / "site" / "workbench.html").is_file()
    assert not (kb_root / "site" / "audit-confirm.html").exists()

    def fake_ldap(**kwargs):
        assert kwargs.get("password") == "ok"
        return {"username": "shentao", "display_name": "沈涛(shentao)", "cn": "沈涛", "department": "测试"}

    auth = server.ad_auth.AuthManager(tmp_path / "auth", groups_fn=kb.groups, ldap_fn=fake_ldap)

    with TestClient(create_app(config_path)) as gw_client:
        now = int(time.time())
        qstore = TeamKbQuestionStore(db_path)
        qa_store = QaStore(db_path)
        # 1) Recent thumbs-down QA with original bot reply and group hint
        qstore.ask("om_down_today", "oc_sys", "内城地转化可以转化多少块", group_hint="系统组", now=now - 100)
        qstore.claim(now=now - 95)
        qstore.finish("om_down_today", parse_answer({
            "ok": True, "text": "原回答：可以转化8块。", "model": "m",
            "sources": [{"title": "内城建筑", "group": "系统组", "owner": "张宇杰", "path": "系统组/张宇杰/内城建筑.md"}],
        }), now=now - 90)
        qa_store.record(
            "om_down_today", "内城地转化可以转化多少块", "原回答：可以转化8块。",
            sources={"team_kb": [{"title": "内城建筑", "group": "系统组", "owner": "张宇杰", "path": "系统组/张宇杰/内城建筑.md"}]},
            model="m", elapsed_ms=100, domain=DOMAIN_TEAM_KB, now=now - 90,
        )
        qa_store.set_feedback("om_down_today", "down", user_id="ou_1", user_name="张三", now=now - 60)

        # 2) Recent failed question
        qstore.ask("om_fail_today", "oc_sys", "迁城冷却多久", group_hint="系统组", now=now - 50)
        qstore.claim(now=now - 45)
        qstore.finish("om_fail_today", {"ok": False, "text": "", "sources": [], "model": "", "error": "timeout"}, now=now - 30)

        # 3) Nightly audit item with sample_answer
        gw_client.post("/internal/team-kb/nightly-report", headers=gw_headers, json={
            "report_id": "audit-wb-1",
            "window_start": now - 3600,
            "window_end": now,
            "model": "m",
            "raw_count": 1,
            "items": [{
                "norm_question": "立国需要多长时间",
                "question": "立国需要多长时间",
                "hit_count": 2,
                "failure_types": "点踩 2",
                "category": "gap",
                "diagnosis": "缺失立国耗时数值",
                "suggested_group": "系统组",
                "suggested_owner": "苍安琪",
                "sample_answer": "原回答：需要12小时。",
            }],
        })

        # 4) Pending review upload
        gw_client.post("/internal/team-kb/reviews", headers=gw_headers, json={"items": [{
            "id": "rev-wb-1",
            "path": "系统组/张宇杰/内城建筑.md",
            "name": "内城建筑.md",
            "group": "系统组",
            "uploader": "张宇杰",
            "owner": "张宇杰",
            "cases": 15,
            "uploaded_at": now - 40,
        }]})

        feedback_export_path = "/api/workbench/feedback/export"
        feedback_gateway_path = "/internal/team-kb/workbench/feedback/export"
        assert gw_client.get(feedback_gateway_path).status_code == 401
        assert gw_client.get(feedback_gateway_path, headers={"Authorization": "Bearer secret-token"}).status_code == 400
        export_queries = []

        def gw_bridge(method, path, payload=None):
            if method == "GET":
                url = urlsplit(path)
                if url.path == feedback_gateway_path:
                    export_queries.append(parse_qs(url.query))
                r = gw_client.get(path, headers=gw_headers)
            else:
                r = gw_client.post(path, headers=gw_headers, json=payload or {})
            assert r.status_code < 400, r.text
            return r.json()

        class FakeSync:
            def __init__(self):
                self.woken = 0
            def wake(self):
                self.woken += 1

        sync_spy = FakeSync()
        monkeypatch.setattr(server.Handler, "kb", kb)
        monkeypatch.setattr(server.Handler, "auth", auth)
        monkeypatch.setattr(server.Handler, "gateway_call", gw_bridge)
        monkeypatch.setattr(server.Handler, "sync", sync_spy)

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        def call(method, path, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode("utf-8")

        try:
            with urllib.request.urlopen(base + "/workbench.html", timeout=5) as resp:
                html = resp.read().decode("utf-8")
                assert resp.status == 200 and "知识库组员协作工作台" in html
                for button_id, label in (("group-csv", "导出当前分组 CSV"), ("all-csv", "导出全部 CSV"), ("md", "导出 Markdown")):
                    assert f'<a id="fb-export-{button_id}" class="btn btn-outline btn-sm" href="#">{label}</a>' in html
                assert "'api/workbench/feedback/export?format='" in html

                assert html.count('<option value="covered">已覆盖</option>') == 2
                assert "仍未解决 / 退回待处理" in html and "fetch('api/workbench/coverage/reopen'" in html
                assert "it.card_updated ? '已召回 · 已补卡' : '已召回'" in html
                assert "attachCoverage(card, it, 'feedback')" in html and "attachCoverage(card, it, 'audit')" in html
                assert 'return refreshCurrentView()' in html and 'coverage_elapsed_ms' in html

            reopen_path = '/api/workbench/coverage/reopen'
            assert call('POST', reopen_path, {})[0] == 401
            assert call("GET", feedback_export_path)[0] == 401
            assert export_queries == []
            st, _ = call("GET", "/api/workbench/overview?days=3")
            assert st == 401

            st, _ = call("POST", "/api/auth/login", {"username": "shentao", "password": "ok", "group": "系统组"})
            assert st == 200

            st, raw_ov = call("GET", "/api/workbench/overview?days=3")
            ov = json.loads(raw_ov)
            assert st == 200 and ov["ok"] is True
            assert len(ov["feedback_items"]) == 2
            down_it = next(x for x in ov["feedback_items"] if x["id"] == "om_down_today")
            assert down_it["original_answer"] == "原回答：可以转化8块。" and down_it["group"] == "系统组"
            assert ov["audit"]["items"][0]["sample_answer"] == "原回答：需要12小时。"
            assert len(ov["reviews"]["pending"]) == 1 and ov["reviews"]["pending"][0]["review_id"] == "rev-wb-1"

            internal = '/internal/team-kb/workbench'
            assert gw_client.get(internal + '/open-gaps').status_code in (401, 403)
            gaps = gw_bridge('GET', internal + '/open-gaps?limit=3')['items']
            assert len(gaps) == 3
            entries = [dict(g, reason='doc_update', coverage_doc='系统组/规则.md') for g in gaps]
            assert gw_bridge('POST', internal + '/coverage/mark', {'entries': entries})['marked'] == 3
            counts = json.loads(call('GET', '/api/workbench/summary')[1])['counts']
            assert counts['feedback_open'] == counts['audit_open'] == 0
            for tab, count in [('audit', 1), ('feedback', 2)]:
                page = json.loads(call('GET', '/api/workbench/' + tab + '?status=covered')[1])
                assert page['total'] == page['covered_count'] == count and page['open_count'] == 0
                assert '文档更新' in call('GET', '/api/workbench/' + tab + '/export?status=covered&format=md')[1]
            for entry in entries:
                st, raw = call('POST', reopen_path, dict(entry, operator='forged'))
                assert st == 200 and json.loads(raw)['item']['reopened_by'] == 'shentao'

            # Server-side paginated per-tab endpoints + summary counts
            st, sum_raw = call("GET", "/api/workbench/summary")
            sum_data = json.loads(sum_raw)
            assert st == 200 and sum_data["counts"] == {
                "feedback_open": 2, "audit_open": 1, "reviews_pending": 1, "resolved_total": 0,
                "qa_pending_count": 1, "qa_total_count": 1,
            }

            st, fbp1_raw = call("GET", "/api/workbench/feedback?days=0&status=open&page=1&page_size=1")
            fbp1 = json.loads(fbp1_raw)
            assert st == 200 and fbp1["total"] == 2 and len(fbp1["items"]) == 1 and fbp1["group_counts"]["系统组"] == 2
            st, fbp2_raw = call("GET", "/api/workbench/feedback?days=0&status=open&page=2&page_size=1")
            fbp2 = json.loads(fbp2_raw)
            assert st == 200 and len(fbp2["items"]) == 1 and fbp2["items"][0]["id"] != fbp1["items"][0]["id"]

            st, aup_raw = call("GET", "/api/workbench/audit?status=open&group=%E7%B3%BB%E7%BB%9F%E7%BB%84&page=1&page_size=1")
            aup = json.loads(aup_raw)
            assert st == 200 and aup["total"] == 1 and aup["summary_counts"]["active"] == 1 and aup["items"][0]["sample_answer"] == "原回答：需要12小时。"

            st, rvp_raw = call("GET", "/api/workbench/reviews?status=pending&page=1&page_size=1")
            rvp = json.loads(rvp_raw)
            assert st == 200 and rvp["total"] == 1 and rvp["items"][0]["review_id"] == "rev-wb-1"

            filters = urlencode({"days": 3, "status": "open", "group": "系统组", "page_size": 1})
            with opener.open(base + feedback_export_path + "?" + filters, timeout=5) as resp:
                content = resp.read()
                assert resp.status == 200 and content.startswith(b"\xef\xbb\xbf")
                assert resp.headers["Content-Type"] == "text/csv; charset=utf-8"
                assert int(resp.headers["Content-Length"]) == len(content)
                assert re.fullmatch(r'attachment; filename="feedback-anomalies-\d{8}\.csv"', resp.headers["Content-Disposition"])
                assert resp.headers["Cache-Control"] == "no-store"
            rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))
            assert [row["ID"] for row in rows] == ["om_fail_today", "om_down_today"]
            assert rows[0]["失败原因"] == "timeout" and rows[1]["当时机器人原回答(原结论)"] == "原回答：可以转化8块。"
            assert export_queries[-1] == {"format": ["csv"], "days": ["3"], "status": ["open"], "group": ["系统组"]}

            with opener.open(base + feedback_export_path + "?format=md&days=1&status=all", timeout=5) as resp:
                assert resp.headers["Content-Type"] == "text/markdown; charset=utf-8"
                assert "近 1 天 · 全部状态 · 全部分组" in resp.read().decode("utf-8")
            assert export_queries[-1] == {"format": ["md"], "days": ["1"], "status": ["all"]}

            with monkeypatch.context() as patch:
                patch.setattr(server.Handler, "gateway_call", None)
                assert call("GET", feedback_export_path)[0] == 503

                def failing_gateway(*args):
                    raise RuntimeError("gateway unavailable")

                patch.setattr(server.Handler, "gateway_call", failing_gateway)
                assert call("GET", feedback_export_path)[0] == 502

            st, csv_text = call("GET", "/api/workbench/audit/export?format=csv&group=%E7%B3%BB%E7%BB%9F%E7%BB%84")
            assert st == 200 and "原回答(原结论)" in csv_text and "原回答：需要12小时。" in csv_text

            st, fb_res_raw = call("POST", "/api/workbench/feedback/om_down_today/confirm", {
                "mode": "text_archive",
                "canonical_question": "内城地转化上限",
                "answer": "内城单资源地块上限改为12块。",
            })
            fb_res = json.loads(fb_res_raw)
            assert st == 200 and fb_res["ok"] is True and fb_res["item"]["status"] == "archived"
            assert qa_store.get_record("om_down_today")["status"] == "archived"
            assert any("12块" in x["answer"] for x in qa_store.team_kb_sync_items())

            # Direct doc upload (require_review=False) resolves failed question and logs doc_path
            kb.require_review = False
            import base64
            md_b64 = base64.b64encode("# 迁城规则\n\n## 用例\n| 模块 | 用例标题 | 预期结果 |\n| --- | --- | --- |\n| 迁城 | 冷却时间 | 迁城冷却时间为 24 小时 |\n".encode("utf-8")).decode("ascii")
            st, up_fb_raw = call("POST", "/api/workbench/feedback/om_fail_today/confirm", {
                "mode": "upload_review",
                "group": "系统组",
                "files": [{"name": "迁城冷却规则.md", "content": md_b64}],
            })
            up_fb = json.loads(up_fb_raw)
            assert st == 200 and up_fb["ok"] is True and up_fb["item"]["status"] == "archived"

            # Verify resolved problems tab API + filters + CSV/MD export
            st, sum2_raw = call("GET", "/api/workbench/summary")
            assert st == 200 and json.loads(sum2_raw)["counts"]["resolved_total"] == 2
            st, res_list_raw = call("GET", "/api/workbench/resolved?days=0&page=1&page_size=15")
            res_list = json.loads(res_list_raw)
            assert st == 200 and res_list["total"] == 2 and "沈涛" in res_list["submitters"]
            doc_entry = next(x for x in res_list["items"] if x["question"] == "迁城冷却多久")
            assert doc_entry["submitter"] == "沈涛" and doc_entry["doc_path"].endswith("迁城冷却规则.md") and doc_entry["submit_mode"] == "upload_doc"
            txt_entry = next(x for x in res_list["items"] if x["question"] == "内城地转化可以转化多少块")
            assert txt_entry["submitter"] == "沈涛" and txt_entry["submit_mode"] == "text_archive" and "12块" in txt_entry["answer_summary"]

            st, res_csv = call("GET", "/api/workbench/resolved/export?format=csv&submitter=%E6%B2%88%E6%B6%9B")
            assert st == 200 and "已解决问题" in res_csv and "提交者" in res_csv and "提交文档" in res_csv and "迁城冷却规则.md" in res_csv
            st, res_md = call("GET", "/api/workbench/resolved/export?format=md&group=%E7%B3%BB%E7%BB%9F%E7%BB%84")
            assert st == 200 and "知识库已处理问题记录" in res_md and "迁城冷却规则.md" in res_md

            # Dismiss audit item from workbench (should NOT appear in resolved log)
            audit_id = ov["audit"]["items"][0]["item_id"]
            st, dis_au_raw = call("POST", f"/api/workbench/audit/items/{audit_id}/confirm", {"mode": "dismiss"})
            assert st == 200 and json.loads(dis_au_raw)["item"]["status"] == "dismissed"
            st, sum3_raw = call("GET", "/api/workbench/summary")
            assert st == 200 and json.loads(sum3_raw)["counts"]["resolved_total"] == 2

            st, ov2_raw = call("GET", "/api/workbench/overview?days=3")
            ov2 = json.loads(ov2_raw)
            assert ov2["audit"]["items"][0]["status"] == "dismissed"

            # Wrong-group ops command is auto-classified irrelevant & auto-dismissed on save
            verdict, model_used = nightly_audit.triage_cluster(
                {"question": "国服2003清档 改开服时间为 11月28日10:00 然后起服", "failure_types": "超时 1"},
                evidence=[],
                audit_ai=None,
            )
            assert verdict["category"] == "irrelevant" and model_used == ""
            assert nightly_audit._is_wrong_group_ops_command("清档的流程是什么") is False
            saved_irr = gw_client.post("/internal/team-kb/nightly-report", headers=gw_headers, json={
                "report_id": "audit-wb-irr",
                "window_start": now - 100,
                "window_end": now,
                "model": "m",
                "raw_count": 1,
                "items": [{
                    "norm_question": "国服2003清档",
                    "question": "国服2003清档 改开服时间为 11月28日10:00 然后起服",
                    "hit_count": 1,
                    "category": "irrelevant",
                    "diagnosis": "运维指令问错群",
                }],
            })
            assert saved_irr.status_code == 200 and saved_irr.json()["summary"]["irrelevant"] == 1
            irr_items = gw_client.get("/internal/team-kb/audit/items", headers=gw_headers).json()["items"]
            assert irr_items[0]["category"] == "irrelevant" and irr_items[0]["status"] == "dismissed"
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_admin_review_toggle_syncs_to_jks_and_allows_direct_upload(monkeypatch, tmp_path):
    import base64
    from src.team_kb_reviews import TeamKbReviewStore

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
    gw_headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    review_store = TeamKbReviewStore(db_path)
    review_store.initialize()
    admin = TestClient(
        create_admin_app(rep_store, team_kb_reviews=review_store),
        base_url="http://127.0.0.1:8901",
    )
    adm_hdr = {"X-Admin-Request": "1"}

    # Default is require_review=True
    assert admin.get("/api/summary").json()["team_kb_require_review"] is True
    assert admin.get("/api/team-kb/reviews?status=pending").json()["require_review"] is True
    assert admin.put("/api/team-kb/reviews/settings", headers=adm_hdr, json={"require_review": "yes"}).status_code == 400

    # Turn off review gate on Admin
    toggled = admin.put("/api/team-kb/reviews/settings", headers=adm_hdr, json={"require_review": False})
    assert toggled.status_code == 200 and toggled.json()["require_review"] is False
    assert admin.get("/api/summary").json()["team_kb_require_review"] is False

    kb_root = tmp_path / "kb"
    (kb_root / "cases" / "系统组").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root, require_review=True)
    monkeypatch.setattr(server.KnowledgeBase, "_git_commit", lambda self, *a, **kw: None)

    with TestClient(create_app(config_path)) as gw_client:
        sync = server.GatewaySync(kb, "http://gw.invalid", "secret-token")

        def fake_call(method, path, payload=None):
            if method == "GET":
                r = gw_client.get(path, headers=gw_headers)
            else:
                r = gw_client.post(path, headers=gw_headers, json=payload or {})
            assert r.status_code < 400, r.text
            return r.json()

        monkeypatch.setattr(sync, "_call", fake_call)
        sync.sync_once()
        assert kb.require_review is False

        # Routine clean .md upload now writes directly to cases/ without holding in pending/
        clean_md = "# 测试功能\n\n## 规则\n- 常规说明内容\n".encode("utf-8")
        res = kb.upload({
            "uploader": "沈涛",
            "group": "系统组",
            "owner": "沈涛",
            "files": [{"name": "常规说明.md", "content": base64.b64encode(clean_md).decode("ascii")}],
        })
        assert res["ok"] is True and res["files"][0]["status"] == "added"
        assert (kb_root / "cases" / "系统组" / "沈涛" / "常规说明.md").is_file()

        # Sensitive hit (IP/password) is STILL held even when routine review is off
        secret_md = "# 危险文档\n\n数据库地址 10.27.0.99 密码 password=12345678\n".encode("utf-8")
        res_hit = kb.upload({
            "uploader": "沈涛",
            "group": "系统组",
            "owner": "沈涛",
            "files": [{"name": "含敏感词.md", "content": base64.b64encode(secret_md).decode("ascii")}],
        })
        assert res_hit["ok"] is True and res_hit["files"][0]["status"] == "held"

        # Turning review back on syncs back to require_review=True
        assert admin.put("/api/team-kb/reviews/settings", headers=adm_hdr, json={"require_review": True}).status_code == 200
        sync.sync_once()
        assert kb.require_review is True


def test_backfill_keeps_existing_group_without_wiki_mapping(tmp_path):
    db = tmp_path / "backfill.sqlite3"
    audit, questions, reports = TeamKbAuditStore(db), TeamKbQuestionStore(db), ExecutionReportStore(db)
    for store in (audit, questions, reports):
        store.initialize()
    questions.ask("source", "oc_system", "登录 失败？", now=110, chat_type="group", user_name="张三")
    audit.save_report({"report_id": "legacy", "window_start": 100, "window_end": 120, "items": [
        {"question": "登录失败", "suggested_group": "历史组"},
    ]}, now=120)

    assert reports.wiki_group_hints() == {}
    assert audit.backfill_audit_ownership() == 1
    x, = audit.workbench_audit_page()["items"]
    assert (x["suggested_group"], x["suggested_owner"], x["source_ids"]) == ("历史组", "张三", ["source"])
    assert audit.backfill_audit_ownership() == 0


def test_recompute_ungrouped_audit_items_matches_current_origin_groups(tmp_path):
    from src.message_jobs import MessageJobStore

    db = tmp_path / "recompute.sqlite3"
    audit, questions, reports, qa, jobs = (
        TeamKbAuditStore(db), TeamKbQuestionStore(db), ExecutionReportStore(db), QaStore(db), MessageJobStore(db))
    for store in (audit, questions, reports, qa, jobs):
        store.initialize()
    qa.record("qa", "问题", "原回答", sources={}, model="", elapsed_ms=0, domain=DOMAIN_TEAM_KB,
              chat_id="oc_a", group_hint="旧映射", asker_name="张三", now=108)
    questions.ask("same", "oc_same", "同组问题", now=109, chat_type="group", user_name="李四")
    questions.ask("other", "oc_b", "其他组问题", now=111, chat_type="group")
    questions.ask("unknown", "oc_unknown", "无映射问题", now=112, chat_type="group")
    questions.ask("outside", "oc_b", "旧题文", now=220, chat_type="group")
    jobs.create_if_new("job", "evt", "oc_a", "ou_job", "问题：旧 题文？", chat_type="group", now=115)
    jobs.set_user_name("job", "王五")
    cases = [
        ("linked", "open", " 未分组 ", "", ["qa", "same", "expired"]),
        ("owner", "reviewing", "   ", "已有提问人", ["same"]),
        ("job_only", "covered", "", "", ["job"]),
        ("旧题文", "covered", "", "", []),
        ("conflict", "open", "未分组", "", ["same", "other"]),
        ("partial", "open", "未分组", "", ["same", "unknown"]),
        ("unmapped", "open", "未分组", "", ["unknown"]),
        ("no_source", "open", "未分组", "", ["expired"]),
        ("resolved", "resolved", "未分组", "", ["same"]),
        ("ignored", "ignored", "未分组", "", ["same"]),
        ("dismissed", "dismissed", "未分组", "", ["same"]),
        ("grouped", "open", "原有组", "", ["same"]),
    ]
    audit.save_report({"report_id": "old", "window_start": 100, "window_end": 120, "items": [
        dict(question=question, source_ids=ids) for question, _, _, _, ids in cases
    ]}, now=120)
    with sqlite3.connect(db) as conn:
        conn.executemany("UPDATE team_kb_audit_items SET status=?, suggested_group=?, suggested_owner=? WHERE question=?",
                         [(status, group, owner, question) for question, status, group, owner, _ in cases])
        conn.execute("UPDATE team_kb_audit_items SET source_ids_json='' WHERE question='旧题文'")
    reports.set_wiki_group_hints({"oc_a": "系统组", "oc_same": "系统组", "oc_b": "战斗组"})

    assert audit.recompute_ungrouped_audit_items() == 4
    assert audit.recompute_ungrouped_audit_items() == 0
    with sqlite3.connect(db) as conn:
        actual = {q: (st, group, owner, json.loads(ids)) for q, st, group, owner, ids in conn.execute(
            "SELECT question, status, suggested_group, suggested_owner, source_ids_json FROM team_kb_audit_items"
        )}
    assert actual == {
        **{q: (st, group, owner, ids) for q, st, group, owner, ids in cases[4:]},
        "linked": ("open", "系统组", "李四、张三", ["qa", "same", "expired"]),
        "owner": ("reviewing", "系统组", "已有提问人", ["same"]),
        "job_only": ("covered", "系统组", "王五", ["job"]),
        "旧题文": ("covered", "系统组", "王五", ["job"]),
    }

    reports.set_wiki_group_hints({"oc_unknown": "补配组"})
    audit.initialize()
    assert [row["question"] for row in audit.workbench_audit_page(group="补配组")["items"]] == ["unmapped"]


def test_feedback_and_nightly_queue_derive_group_and_asker_from_origin(tmp_path):
    from src.message_jobs import MessageJobStore

    db = tmp_path / "origin.sqlite3"
    qa, questions, audit, reports, jobs = (
        QaStore(db), TeamKbQuestionStore(db), TeamKbAuditStore(db), ExecutionReportStore(db), MessageJobStore(db))
    for store in (qa, questions, audit, reports, jobs):
        store.initialize()
    reports.set_wiki_group_hints({"oc_current": "映射组", "oc_private": "错误映射"})
    sources = [{"group": "文档组", "title": "引用资料"}]
    jobs.create_if_new("mapped", "evt_mapped", "oc_current", "ou_job", "群聊问题", chat_type="group", now=100)
    jobs.set_user_name("mapped", "当前消息姓名")
    jobs.create_if_new("private", "evt_private", "oc_private", "ou_known", "私聊问题", chat_type="p2p", now=100)
    jobs.create_if_new("historical", "evt_history", "oc_else", "ou_known", "历史问题", chat_type="group", now=90)
    jobs.set_user_name("historical", "历史姓名")

    for mid, identity in (
        ("mapped", {}), ("private", {}), ("hint", dict(group_hint="QA 来源组", asker_name="QA 提问人")),
        ("no_map", dict(chat_id="oc_unknown")), ("unknown_name", dict(asker_id="ou_unknown")),
    ):
        qa.record(mid, "问答问题", "回答", sources={"team_kb": sources}, model="", elapsed_ms=0,
                  domain=DOMAIN_TEAM_KB, now=101, **identity)
        qa.set_feedback(mid, "down", user_id="ou_voter", user_name="点踩操作人", now=102)
    questions.ask("hint", "oc_mapped", "有快照的问题", group_hint="问题表来源组", user_name="问题表姓名", now=100)
    questions.ask("failed", "oc_unknown", "失败问题", user_id="ou_known", now=100)
    questions.ask("failed_hint", "oc_mapped", "另一失败", group_hint="问题表来源组", user_name="问题表姓名", now=100)
    questions.claim(now=101)
    for mid in ("failed", "failed_hint"):
        questions.finish(mid, {"ok": False, "text": "", "sources": sources, "model": "", "error": "timeout"}, now=103)

    expected = {
        "mapped": ("映射组", "当前消息姓名"), "private": ("未分组", "历史姓名"),
        "hint": ("QA 来源组", "QA 提问人"), "no_map": ("未分组", "点踩操作人"),
        "unknown_name": ("未分组", "ou_unknown"), "failed": ("未分组", "历史姓名"),
        "failed_hint": ("问题表来源组", "问题表姓名"),
    }
    page = audit.workbench_feedback_page()
    assert page["group_counts"] == {"映射组": 1, "未分组": 4, "QA 来源组": 1, "问题表来源组": 1}
    for items in (page["items"], audit.recent_feedback_and_failures()):
        assert {row["id"]: (row["group"], row["asker"]) for row in items} == expected
        assert next(row for row in items if row["id"] == "private")["feedback_user"] == "点踩操作人"
    assert audit.workbench_feedback_page(group="文档组")["total"] == 0
    for fmt in ("csv", "md"):
        content = audit.export_workbench_feedback(fmt=fmt, group="映射组")["content"]
        assert all(value in content for value in ("归属组", "提问人", "当前消息姓名", "点踩操作人"))
        assert "历史姓名" not in content
    events = {row["id"]: row for row in audit.collect_nightly_queue(since_ts=100, now=105)["items"]}
    assert {mid: (row["group"] or "未分组", row["asker"]) for mid, row in events.items()} == expected
    assert (events["mapped"]["chat_id"], events["mapped"]["asker_id"]) == ("oc_current", "ou_job")
    reports.set_wiki_group_hints({"oc_mapped": "新映射组", "oc_unknown": "补配组"})
    for group, ids in (("新映射组", {"hint", "failed_hint"}), ("补配组", {"no_map", "failed"})):
        page = audit.workbench_feedback_page(group=group)
        assert page["total"] == 2
        assert {(row["id"], row["group"]) for row in page["items"]} == {(mid, group) for mid in ids}
        content = audit.export_workbench_feedback(fmt="csv", group=group)["content"]
        exported = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
        assert {(row["ID"], row["归属组"]) for row in exported} == {(mid, group) for mid in ids}


def test_qa_feedback_recovers_user_name_from_db_after_restart(tmp_path):
    from types import SimpleNamespace
    from src.message_worker import MessageJobProcessor

    db_path = tmp_path / "qa.sqlite3"
    qa_store = QaStore(db_path)
    qa_store.initialize()
    qa_store.record("om_hist", "历史问题", "历史回答", sources={}, model="m", elapsed_ms=10, domain=DOMAIN_TEAM_KB, now=100)
    qa_store.set_feedback("om_hist", "down", user_id="ou_abc123", user_name="沈涛", now=110)

    qa_store.record("om_new", "新问题", "新回答", sources={}, model="m", elapsed_ms=10, domain=DOMAIN_TEAM_KB, now=200)

    # Simulate cold _member_names cache right after Gateway restart
    proc = object.__new__(MessageJobProcessor)
    proc._qa_service = SimpleNamespace(store=qa_store)
    proc._member_names = {}

    assert proc.record_qa_feedback("om_new", "up", "ou_abc123") is True
    assert proc._member_names["ou_abc123"] == "沈涛"
    rec = qa_store.get_record("om_new")
    assert rec["feedback_name"] == "沈涛"
    archives, _ = qa_store.list_archive("active", limit=20, offset=0)
    assert any(a["canonical_question"] == "新问题" and a["operator"] == "沈涛" for a in archives)
