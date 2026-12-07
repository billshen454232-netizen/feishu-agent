"""Tests for Team KB P2 optimizations: aliases weighting, group overview index, and nightly audit Feishu push."""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from src.admin_app import create_admin_app
from src.app import create_app
from src.config import FeishuConfig
from src.execution_report import ExecutionReportStore
from src.feishu_client import FeishuClient
from src.qa_library import DOMAIN_TEAM_KB, QaService, QaStore
from src.team_kb_audit import TeamKbAuditStore

_TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import build_site  # noqa: E402
import normalize  # noqa: E402
import qa  # noqa: E402
import wiki_tools  # noqa: E402

_SERVER_SPEC = importlib.util.spec_from_file_location("team_kb_server_p2", _TOOLS / "server.py")
server = importlib.util.module_from_spec(_SERVER_SPEC)
_SERVER_SPEC.loader.exec_module(server)


class _SpyFeishuClient:
    def __init__(self) -> None:
        self.sent_cards: list[tuple[str, dict]] = []

    async def send_card(self, chat_id: str, card: dict) -> str:
        self.sent_cards.append((chat_id, card))
        return f"om_sent_{len(self.sent_cards)}"


def test_normalize_extracts_aliases_builds_group_overview_and_boosts_retrieval(tmp_path):
    kb_root = tmp_path / "kb"
    (kb_root / "cases/SDK组/shentao").mkdir(parents=True)
    (kb_root / "cards/SDK组/shentao").mkdir(parents=True)

    raw_doc = (
        "---\n"
        "tags: [sdk, payment]\n"
        "aliases:\n"
        "  - 三谋官网直充\n"
        "  - web返利\n"
        "---\n"
        "# 网页支付迭代\n\n"
        "Web 端充值按档位额外赠送 1.7%–2% 黄金。\n"
    )
    stored, summary = normalize.normalize(
        raw_doc,
        title_fallback="网页支付迭代",
        group="SDK组",
        owner="shentao",
        extra_meta={"aliases": ["官网氪金"]},
    )
    assert summary["aliases"] == ["三谋官网直充", "web返利", "官网氪金"]
    assert 'aliases: ["三谋官网直充", "web返利", "官网氪金"]' in stored

    case_path = kb_root / "cases/SDK组/shentao/网页支付迭代.md"
    case_path.write_text(stored, encoding="utf-8")

    # Add a second doc in SDK组 to verify group overview aggregates both.
    (kb_root / "cases/SDK组/shentao/push排查.md").write_text(
        '---\ntitle: "Push 排查"\ngroup: SDK组\nowner: "shentao"\ncase_count: 2\n'
        'aliases: ["通知收不到"]\n---\n# Push 排查\n正文\n',
        encoding="utf-8",
    )

    built = build_site.build(kb_root)
    assert built["pages"] == 2

    page = (kb_root / "site/SDK组/shentao/网页支付迭代.md").read_text(encoding="utf-8")
    assert "**别名**：三谋官网直充、web返利、官网氪金" in page

    group_overview = (kb_root / "site/SDK组/README.md").read_text(encoding="utf-8")
    assert "# SDK组 · 检索总入口" in group_overview
    assert "三谋官网直充、web返利、官网氪金" in group_overview
    assert "[Push 排查](SDK组/shentao/push排查.md)" in group_overview

    home = (kb_root / "site/README.md").read_text(encoding="utf-8")
    assert "### [SDK组](SDK组/README.md)" in home
    sidebar = (kb_root / "site/_sidebar.md").read_text(encoding="utf-8")
    assert "  - [SDK组 · 检索总览](SDK组/README.md)" in sidebar
    index_md = (kb_root / "index.md").read_text(encoding="utf-8")
    assert "三谋官网直充、web返利、官网氪金 |" in index_md

    kb = server.KnowledgeBase(kb_root)
    kb.index.load()
    search_hit = kb.index.search("官网氪金")
    assert search_hit["features"] and search_hit["features"][0]["path"] == "SDK组/shentao/网页支付迭代.md"
    assert search_hit["features"][0]["aliases"] == ["三谋官网直充", "web返利", "官网氪金"]

    qa_hit = kb.index.qa.retrieve("web返利 怎么计算")
    assert qa_hit["kind"] == "features"
    assert qa_hit["features"][0]["path"] == "SDK组/shentao/网页支付迭代.md"
    ctx = qa.build_context(qa_hit)
    assert "别名：三谋官网直充、web返利、官网氪金" in ctx

    plain_stored, plain_summary = normalize.normalize(
        "# 无别名文档\n\n仅正文。\n",
        title_fallback="无别名文档",
        group="SDK组",
        owner="shentao",
        extra_meta={},
    )
    assert "aliases" not in plain_summary and "aliases:" not in plain_stored

    tools = wiki_tools.WikiTools(kb_root, kb.index.qa)
    fts_res = tools.call("search_wiki", {"query": "官网氪金"})
    assert fts_res["results"] and fts_res["results"][0]["path"] == "SDK组/shentao/网页支付迭代.md"
    doc = next(d for d in tools._catalog() if d.rel == "SDK组/shentao/网页支付迭代.md")
    frag = wiki_tools.WikiTools._card_fragment(doc, tools._features())
    assert "别名：三谋官网直充、web返利、官网氪金" in frag


def test_nightly_report_pushes_feishu_card_and_admin_configures_notify_chats(monkeypatch, tmp_path):
    config_path = tmp_path / "gateway-config.json"
    db_path = tmp_path / "jobs.sqlite3"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
    }), encoding="utf-8")

    spy_feishu = _SpyFeishuClient()
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: spy_feishu)
    headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

    # Admin configures notify chats cleanly.
    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    qa_store = QaStore(db_path)
    qa_store.initialize()
    audit_store = TeamKbAuditStore(db_path)
    audit_store.initialize()
    admin = TestClient(
        create_admin_app(
            rep_store,
            qa_service=QaService(answer_client=object(), store=qa_store),
            team_kb_audit=audit_store,
        ),
        base_url="http://127.0.0.1:8901",
    )
    adm_hdr = {"X-Admin-Request": "1"}
    bad = admin.put("/api/team-kb/audit/notify-chats", headers=adm_hdr, json={"chat_ids": "bad_id"})
    assert bad.status_code == 400
    saved_chats = admin.put("/api/team-kb/audit/notify-chats", headers=adm_hdr, json={"chat_ids": "oc_admin_1, oc_admin_1\noc_admin_2"})
    assert saved_chats.status_code == 200 and saved_chats.json()["notify_chats"] == ["oc_admin_1", "oc_admin_2"]
    assert admin.get("/api/team-kb/audit/latest").json()["notify_chats"] == ["oc_admin_1", "oc_admin_2"]
    assert admin.get("/api/summary").json()["team_kb_audit_notify_chats"] == ["oc_admin_1", "oc_admin_2"]
    page_html = admin.get("/").text
    assert 'id="audit-notify-form"' in page_html and "夜间巡检推送群" in page_html

    with TestClient(create_app(config_path)) as client:
        # Ambiguous-only report should NOT spam Feishu.
        no_push = client.post("/internal/team-kb/nightly-report", headers=headers, json={
            "report_id": "audit-amb-only",
            "window_start": 100,
            "window_end": 200,
            "model": "free-model",
            "raw_count": 1,
            "items": [{
                "norm_question": "这个呢",
                "question": "这个呢",
                "hit_count": 1,
                "category": "ambiguous",
                "diagnosis": "缺少主语",
            }],
        })
        assert no_push.status_code == 200
        assert spy_feishu.sent_cards == []

        # Report with gap + retrieved items pushes one concise card per configured chat.
        pushed = client.post("/internal/team-kb/nightly-report", headers=headers, json={
            "report_id": "audit-gap-1",
            "window_start": 200,
            "window_end": 300,
            "model": "free-model",
            "raw_count": 3,
            "items": [
                {
                    "norm_question": "新活动道具掉落率",
                    "question": "新活动道具掉落率多少？",
                    "hit_count": 4,
                    "category": "gap",
                    "suggested_group": "赛季组",
                    "suggested_owner": "张三",
                },
                {
                    "norm_question": "web返利比例",
                    "question": "web返利比例多少？",
                    "hit_count": 2,
                    "category": "retrieved",
                    "matched_paths": ["SDK组/网页支付迭代.md"],
                    "card_updated": True,
                },
            ],
        })
        assert pushed.status_code == 200
        assert pushed.json()["notified_chats"] == ["oc_admin_1", "oc_admin_2"]
        assert [c for c, _ in spy_feishu.sent_cards] == ["oc_admin_1", "oc_admin_2"]
        card_json = json.dumps(spy_feishu.sent_cards[0][1], ensure_ascii=False)
        assert "知识库夜间巡检日报" in card_json
        assert "新活动道具掉落率多少？" in card_json
        assert "已补卡提权" in card_json


def test_feishu_client_send_card_hits_im_messages_endpoint():
    import asyncio
    import httpx

    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok_123", "expire": 7200})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_pushed_1"}})

    async def _run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = FeishuClient(FeishuConfig(app_id="cli_x", app_secret="sec_x"), http_client=http)
            return await client.send_card("oc_group_1", {"header": {"title": {"tag": "plain_text", "content": "hi"}}})

    msg_id = asyncio.run(_run())
    assert msg_id == "om_pushed_1"
    send_req = captured[-1]
    assert send_req.url.path == "/open-apis/im/v1/messages"
    assert dict(send_req.url.params) == {"receive_id_type": "chat_id"}
    body = json.loads(send_req.content.decode("utf-8"))
    assert body["receive_id"] == "oc_group_1" and body["msg_type"] == "interactive"
