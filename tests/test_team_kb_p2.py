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


def test_wiki_model_roster_sync_and_hot_reload(monkeypatch, tmp_path):
    ai_path = tmp_path / "team-kb.ai.json"
    ai_path.write_text(json.dumps({
        "wiki_engine": "pi",
        "models": [
            {"model": "gpt-6.2-sol", "base_url": "http://127.0.0.1:8317/v1", "api_key": "secret-1", "priority": 110},
            {"model": "deepseek-v4.1-flash", "base_url": "https://api.example.com/v1", "api_key": "secret-2", "priority": 100},
        ],
    }), encoding="utf-8")

    kb_root = tmp_path / "kb"
    (kb_root / "cases").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root)
    kb.index.load()
    kb.ai_config_path = ai_path
    import cards  # noqa: E402
    kb.ai = cards.CardAI.from_file(str(ai_path))

    assert kb.sanitized_models() == [
        {"model": "gpt-6.2-sol", "priority": 110, "enabled": True},
        {"model": "deepseek-v4.1-flash", "priority": 100, "enabled": True},
    ]

    config_path = tmp_path / "gateway-config.json"
    db_path = tmp_path / "jobs.sqlite3"
    config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: _SpyFeishuClient())
    gw_headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}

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

    with TestClient(create_app(config_path)) as gw:
        # 1. Worker syncs sanitized models to Gateway.
        sync = server.GatewaySync(kb, "http://gw.test", "secret-token")
        monkeypatch.setattr(
            sync,
            "_call",
            lambda method, path, payload=None: (
                gw.post(path, headers=gw_headers, json=payload).json()
                if method == "POST"
                else gw.get(path, headers=gw_headers).json()
            ),
        )
        sync.sync_once()
        summary = admin.get("/api/summary").json()
        assert [m["model"] for m in summary["team_kb_models"]["models"]] == ["gpt-6.2-sol", "deepseek-v4.1-flash"]
        assert 'id="wiki-models-form"' in admin.get("/").text

        # 2. Admin rejects disabling every model, then switches priority + disables stalling primary.
        bad = admin.put("/api/team-kb/models", headers=adm_hdr, json={
            "models": [
                {"model": "gpt-6.2-sol", "priority": 100, "enabled": False},
                {"model": "deepseek-v4.1-flash", "priority": 115, "enabled": False},
            ],
        })
        assert bad.status_code == 400
        saved = admin.put("/api/team-kb/models", headers=adm_hdr, json={
            "models": [
                {"model": "gpt-6.2-sol", "priority": 90, "enabled": False},
                {"model": "deepseek-v4.1-flash", "priority": 120, "enabled": True},
            ],
        })
        assert saved.status_code == 200 and saved.json()["desired_version"] == 1

        # 3. Next Worker sync pulls overrides, updates ai.json preserving secrets, and hot-reloads kb.ai.
        sync.sync_once()
        assert [m["model"] for m in kb.ai.models] == ["deepseek-v4.1-flash"]
        assert kb.sanitized_models() == [
            {"model": "deepseek-v4.1-flash", "priority": 120, "enabled": True},
            {"model": "gpt-6.2-sol", "priority": 90, "enabled": False},
        ]
        reloaded_raw = json.loads(ai_path.read_text(encoding="utf-8"))
        by_name = {m["model"]: m for m in reloaded_raw["models"]}
        assert by_name["gpt-6.2-sol"]["api_key"] == "secret-1"
        assert by_name["deepseek-v4.1-flash"]["api_key"] == "secret-2"
        after = admin.get("/api/team-kb/models").json()
        assert after["applied_version"] == 1 and after["desired_version"] == 1


def test_wiki_multi_pool_models_and_gateway_hot_reload(monkeypatch, tmp_path):
    ai_path = tmp_path / "team-kb.ai.json"
    ai_path.write_text(json.dumps({
        "wiki_engine": "pi",
        "models": [
            {"model": "gpt-6.2-sol", "base_url": "http://127.0.0.1:8317/v1", "api_key": "secret-1", "priority": 110},
            {"model": "deepseek-v4.1-flash", "base_url": "https://api.example.com/v1", "api_key": "secret-2", "priority": 100},
        ],
        "pi": {
            "subagents": {
                "max_workers": 2,
                "models": [
                    {"model": "MiniMax-M3.1-Flash", "base_url": "https://api.example.com/v1", "api_key": "sub-1"},
                    {"model": "gpt-6-luna", "base_url": "http://127.0.0.1:8317/v1", "api_key": "sub-2"},
                ],
            },
            "nightly_audit": {"models": []},
            "embedding": {"model": "bge-m3"},
        },
    }), encoding="utf-8")

    kb_root = tmp_path / "kb"
    (kb_root / "cases").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root)
    kb.index.load()
    kb.ai_config_path = ai_path
    import cards  # noqa: E402
    kb.ai = cards.CardAI.from_file(str(ai_path))
    sub_pool_before = kb.ai.pi_subagents
    assert sub_pool_before is not None

    gw_config_path = tmp_path / "gateway-config.json"
    db_path = tmp_path / "jobs.sqlite3"
    base_model = {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "gw-secret"}
    gw_config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {
            "pools": {
                "fast": {"strategy": "random", "models": [dict(base_model, model="gpt-6-luna")]},
                "strong": {"strategy": "fallback", "models": [dict(base_model, model="gpt-5.6-terra")]},
            },
            "routing": {"planning": "fast", "chat": "fast", "interpretation": "strong"},
        },
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
    }), encoding="utf-8")

    class _FakeRoleClient:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def generate(self, _history, _user_message) -> str:
            return self.tag

        async def generate_with_provenance(self, _history, _user_message):
            from src.ai_client import AIGeneration
            return AIGeneration(self.tag, self.tag, False)

    monkeypatch.setattr("src.app.create_ai_client", lambda pool: _FakeRoleClient(pool.models[0].model))
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: _SpyFeishuClient())

    from src.ai_client import SwitchableAIClient
    from src.app import _GatewayAIController
    from src.config import load_config

    gw_headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}
    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    qa_store = QaStore(db_path)
    qa_store.initialize()
    audit_store = TeamKbAuditStore(db_path)
    audit_store.initialize()

    init_cfg = load_config(gw_config_path)
    planning_wrapper = SwitchableAIClient(_FakeRoleClient(init_cfg.ai_for("planning").models[0].model))
    gw_ctrl = _GatewayAIController(gw_config_path, {"planning": [planning_wrapper], "chat": [], "interpretation": []})
    admin = TestClient(
        create_admin_app(
            rep_store,
            qa_service=QaService(answer_client=object(), store=qa_store),
            team_kb_audit=audit_store,
            gateway_ai=gw_ctrl,
        ),
        base_url="http://127.0.0.1:8901",
    )
    adm_hdr = {"X-Admin-Request": "1"}

    with TestClient(create_app(gw_config_path)) as gw:
        sync = server.GatewaySync(kb, "http://gw.test", "secret-token")
        monkeypatch.setattr(
            sync,
            "_call",
            lambda method, path, payload=None: (
                gw.post(path, headers=gw_headers, json=payload).json()
                if method == "POST"
                else gw.get(path, headers=gw_headers).json()
            ),
        )
        sync.sync_once()
        summary = admin.get("/api/summary").json()
        assert summary["team_kb_models"]["embedding_model"] == "bge-m3"
        assert [m["model"] for m in summary["team_kb_models"]["pools"]["subagents"]] == [
            "MiniMax-M3.1-Flash", "gpt-6-luna"
        ]
        assert summary["gateway_models"]["routing"]["planning"] == "fast"
        assert "gw-secret" not in json.dumps(summary)

        # Admin reorders subagents pool + switches Gateway planning role -> strong.
        wiki_resp = admin.put("/api/team-kb/models", headers=adm_hdr, json={
            "pools": {
                "main": [
                    {"model": "gpt-6.2-sol", "priority": 110, "enabled": True},
                    {"model": "deepseek-v4.1-flash", "priority": 100, "enabled": True},
                ],
                "subagents": [
                    {"model": "MiniMax-M3.1-Flash", "priority": 80, "enabled": False},
                    {"model": "gpt-6-luna", "priority": 120, "enabled": True},
                ],
                "nightly_audit": [],
            },
        })
        assert wiki_resp.status_code == 200
        sync.sync_once()
        # ResearchPool instance is reused in-place with updated model roster + secrets intact.
        assert kb.ai.pi_subagents is sub_pool_before
        assert [m["model"] for m in kb.ai.pi_subagents._models] == ["gpt-6-luna"]
        assert [m["model"] for m in kb.ai.pi_subagents.all_models] == ["gpt-6-luna", "MiniMax-M3.1-Flash"]
        reloaded_wiki = json.loads(ai_path.read_text(encoding="utf-8"))
        assert {m["model"]: m["api_key"] for m in reloaded_wiki["pi"]["subagents"]["models"]} == {
            "MiniMax-M3.1-Flash": "sub-1",
            "gpt-6-luna": "sub-2",
        }

        import asyncio
        assert asyncio.run(planning_wrapper.generate([], "hi")) == "gpt-6-luna"
        gw_resp = admin.put("/api/gateway/models", headers=adm_hdr, json={
            "routing": {"planning": "strong"},
        })
        assert gw_resp.status_code == 200
        assert gw_resp.json()["routing"]["planning"] == "strong"
        assert asyncio.run(planning_wrapper.generate([], "hi")) == "gpt-5.6-terra"


def test_model_discovery_probing_and_cross_channel_pool_edits(monkeypatch, tmp_path):
    import asyncio
    import sqlite3
    import httpx
    from src.model_discovery import discover_models, probe_models_batch

    requests_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, str(request.url), request.headers.get("user-agent")))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-6.2-sol"}, {"id": "claude-sonnet-5-5"}]})
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            if body["model"] == "claude-sonnet-5-5":
                return httpx.Response(400, json={"error": {"message": "use /v1/messages"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"content": [{"text": "ok"}]})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    disc = asyncio.run(discover_models("https://cli.ttlink.asia/v1/models", "sk-demo-1234", transport=transport))
    assert disc["endpoint"] == "https://cli.ttlink.asia/v1"
    assert [m["id"] for m in disc["models"]] == ["claude-sonnet-5-5", "gpt-6.2-sol"]
    assert all(ua == "curl/8.0" for _, _, ua in requests_seen)

    probed = asyncio.run(probe_models_batch(
        "https://cli.ttlink.asia/v1", "sk-demo-1234", ["gpt-6.2-sol", "claude-sonnet-5-5"], transport=transport,
    ))
    by_probe = {r["model"]: r for r in probed}
    assert by_probe["gpt-6.2-sol"]["ok"] and by_probe["gpt-6.2-sol"]["provider"] == "openai_compatible"
    assert by_probe["claude-sonnet-5-5"]["ok"] and by_probe["claude-sonnet-5-5"]["provider"] == "claude_messages"

    # End-to-end Wiki discovery + new_channels transient relay (never persisted into SQLite).
    ai_path = tmp_path / "team-kb.ai.json"
    ai_path.write_text(json.dumps({
        "wiki_engine": "pi",
        "models": [
            {"model": "gpt-6.2-sol", "base_url": "http://127.0.0.1:8317/v1", "api_key": "secret-intranet-1", "priority": 110},
        ],
        "pi": {
            "subagents": {
                "max_workers": 1,
                "models": [
                    {"model": "MiniMax-M3.1-Flash", "base_url": "https://api.minimax.chat/v1", "api_key": "sub-key-1"},
                ],
            },
            "nightly_audit": {"models": []},
        },
    }), encoding="utf-8")
    kb_root = tmp_path / "kb"
    (kb_root / "cases").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root)
    kb.index.load()
    kb.ai_config_path = ai_path
    import cards  # noqa: E402
    kb.ai = cards.CardAI.from_file(str(ai_path))

    gw_config_path = tmp_path / "gateway-config.json"
    db_path = tmp_path / "jobs.sqlite3"
    gw_config_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "secret-token", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {
            "pools": {
                "fast": {"models": [{"provider": "openai_compatible", "base_url": "https://cli.ttlink.asia/v1", "api_key": "gw-k1", "model": "gpt-6-luna"}]},
            },
            "routing": {"planning": "fast", "chat": "fast", "interpretation": "fast"},
        },
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: _SpyFeishuClient())

    from src.app import _TeamKbModelBroker
    gw_headers = {"Authorization": "Bearer secret-token", "X-Feishu-Worker-Id": "team-kb"}
    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    qa_store = QaStore(db_path)
    qa_store.initialize()
    audit_store = TeamKbAuditStore(db_path)
    audit_store.initialize()
    broker = _TeamKbModelBroker()
    admin = TestClient(
        create_admin_app(
            rep_store,
            qa_service=QaService(answer_client=object(), store=qa_store),
            team_kb_audit=audit_store,
            team_kb_model_broker=broker,
        ),
        base_url="http://127.0.0.1:8901",
    )
    adm_hdr = {"X-Admin-Request": "1"}

    with TestClient(create_app(gw_config_path)) as gw:
        sync = server.GatewaySync(kb, "http://gw.test", "secret-token")
        monkeypatch.setattr(
            sync,
            "_call",
            lambda method, path, payload=None: (
                gw.post(path, headers=gw_headers, json=payload).json()
                if method == "POST"
                else gw.get(path, headers=gw_headers).json()
            ),
        )
        # Share the same broker instance cleanly via /api/team-kb/models + sync_once.
        sync.sync_once()
        summary = admin.get("/api/summary").json()
        assert len(summary["team_kb_models"]["channels"]) == 2
        assert "secret-intranet-1" not in json.dumps(summary)
        cid_intranet = next(
            ch["channel_id"] for ch in summary["team_kb_models"]["channels"] if "8317" in ch["endpoint"]
        )

        # JKS handles intranet discover task cleanly without exposing key.
        poller = server.ModelTaskPoller(kb, "http://gw.test", "secret-token", sync=sync)
        posted = []
        monkeypatch.setattr(server, "gateway_request", lambda _u, _t, _m, p, payload=None, **_kw: posted.append((p, payload)) or {})
        monkeypatch.setattr(
            kb, "discover_models",
            lambda **kw: {"endpoint": "http://127.0.0.1:8317/v1", "models": [{"id": "qwen4-max", "suggested_provider": "openai_compatible"}]},
        )
        poller.handle_task({"task_id": "t1", "kind": "discover", "payload": {"channel_id": cid_intranet}})
        assert posted[0][1]["data"]["models"][0]["id"] == "qwen4-max"

        # Save: add existing-channel qwen4-max to main + new external-channel model to subagents & nightly_audit, remove MiniMax from subagents.
        resp = admin.put("/api/team-kb/models", headers=adm_hdr, json={
            "pools": {
                "main": [
                    {"model": "qwen4-max", "priority": 120, "enabled": True, "channel_id": cid_intranet},
                ],
                "subagents": [
                    {"model": "kimi-k3", "priority": 110, "enabled": True, "channel_id": "new_1"},
                ],
                "nightly_audit": [
                    {"model": "qwen4-max", "priority": 100, "enabled": True, "channel_id": cid_intranet},
                ],
            },
            "new_channels": {
                "new_1": {"base_url": "http://llmapi.bilibili.co/v1", "api_key": "transient-new-key"},
            },
        })
        assert resp.status_code == 200
        # Secret must NEVER appear in SQLite.
        with sqlite3.connect(db_path) as conn:
            dump = "\n".join(row[0] for row in conn.execute("SELECT value FROM team_kb_audit_control").fetchall())
        assert "transient-new-key" not in dump

        # Sync via app's internal route using broker's remembered channel.
        ver = resp.json()["desired_version"]
        extra = broker.channels_for(ver, applied_version=0)
        assert extra["new_1"]["api_key"] == "transient-new-key"
        kb.apply_model_overrides(admin.get("/api/team-kb/models").json()["pools"], new_channels=extra)
        # Verify JKS ai.json updated, ResearchPool updated, and transient channel purged after ACK.
        assert [m["model"] for m in kb.ai.models] == ["qwen4-max"]
        assert [m["model"] for m in kb.ai.pi_subagents._models] == ["kimi-k3"]
        assert [m["model"] for m in kb.ai.pi_nightly_audit["models"]] == ["qwen4-max"]
        reloaded = json.loads(ai_path.read_text(encoding="utf-8"))
        assert reloaded["models"][0]["api_key"] == "secret-intranet-1"
        assert reloaded["pi"]["subagents"]["models"][0]["api_key"] == "transient-new-key"
        assert broker.channels_for(ver, applied_version=ver) == {}


def test_model_discovery_and_probe_results_are_cached(tmp_path):
    db_path = tmp_path / "jobs.sqlite3"
    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    audit_store = TeamKbAuditStore(db_path)
    audit_store.initialize()
    audit_store.save_reported_models(
        [{"model": "m1", "priority": 100, "enabled": True, "channel_id": "ch_wiki", "source": "llmapi"}],
        channels=[{"channel_id": "ch_wiki", "label": "llmapi", "endpoint": "https://llmapi.example/v1", "key_hint": "p***1"}],
    )

    class _FakeGwAi:
        def get(self):
            return {
                "mode": "pools",
                "routing": {"planning": "fast", "chat": "fast", "interpretation": "fast"},
                "pools": {"fast": {"strategy": "random", "models": [{"model": "gpt-6-luna", "enabled": True, "priority": 100, "channel_id": "ch_gw"}]}},
                "channels": [{"channel_id": "ch_gw", "label": "cli.example", "endpoint": "https://cli.example/v1", "key_hint": "s***9", "provider": "openai_compatible"}],
                "strategies": ["random", "fallback"],
            }

        async def discover(self, _payload):
            return {"endpoint": "https://cli.example/v1", "models": [{"id": "gpt-6-luna", "suggested_provider": "openai_compatible"}, {"id": "gpt-6.2-sol", "suggested_provider": "openai_compatible"}]}

        async def probe(self, _payload):
            return {"results": [{"model": "gpt-6-luna", "ok": True, "provider": "openai_compatible", "rtt_ms": 420, "error": ""}]}

    class _FakeBroker:
        async def run_task(self, kind, _payload):
            if kind == "discover":
                return {"endpoint": "https://llmapi.example/v1", "models": [{"id": "deepseek-v4.1-flash", "suggested_provider": "openai_compatible"}]}
            return {"results": [{"model": "deepseek-v4.1-flash", "ok": True, "provider": "openai_compatible", "rtt_ms": 310, "error": ""}]}

    admin = TestClient(
        create_admin_app(
            rep_store,
            team_kb_audit=audit_store,
            gateway_ai=_FakeGwAi(),
            team_kb_model_broker=_FakeBroker(),
        ),
        base_url="http://127.0.0.1:8901",
    )
    adm_hdr = {"X-Admin-Request": "1"}

    # Discover & probe for both scopes populate persistent cache without extra live calls on reload.
    d_gw = admin.post("/api/gateway/models/discover", headers=adm_hdr, json={"channel_id": "ch_gw"}).json()
    assert len(d_gw["models"]) == 2 and d_gw["cache_key"] == "ch_gw" and d_gw["fetched_at"] > 0
    p_gw = admin.post("/api/gateway/models/probe", headers=adm_hdr, json={"channel_id": "ch_gw", "models": ["gpt-6-luna"]}).json()
    assert p_gw["probes"]["gpt-6-luna"]["rtt_ms"] == 420

    d_wk = admin.post("/api/team-kb/models/discover", headers=adm_hdr, json={"channel_id": "ch_wiki"}).json()
    assert d_wk["models"][0]["id"] == "deepseek-v4.1-flash"
    admin.post("/api/team-kb/models/probe", headers=adm_hdr, json={"channel_id": "ch_wiki", "models": ["deepseek-v4.1-flash"]})

    # Re-opening summary / endpoint APIs returns cached discovery & probe snapshots directly from SQLite.
    summary = admin.get("/api/summary").json()
    gw_cached = summary["gateway_models"]["discovered_cache"]["ch_gw"]
    wk_cached = summary["team_kb_models"]["discovered_cache"]["ch_wiki"]
    assert [m["id"] for m in gw_cached["models"]] == ["gpt-6-luna", "gpt-6.2-sol"]
    assert gw_cached["probes"]["gpt-6-luna"]["rtt_ms"] == 420
    assert [m["id"] for m in wk_cached["models"]] == ["deepseek-v4.1-flash"]
    assert wk_cached["probes"]["deepseek-v4.1-flash"]["rtt_ms"] == 310


def test_openai_responses_protocol_support_end_to_end(monkeypatch, tmp_path):
    import asyncio
    import io
    import urllib.error
    import httpx
    from src.ai_client import OpenAIResponsesClient, create_ai_client
    from src.config import AIConfig
    from src.model_discovery import probe_model
    import cards  # noqa: E402
    import pi_qa  # noqa: E402

    # 1. Gateway discovery probe falls back from /chat/completions -> /responses cleanly.
    def gw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(400, json={"error": {"code": "model_protocol_not_supported", "message": "use v1_responses"}})
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "回应正常"}]}]})
        return httpx.Response(404)

    transport = httpx.MockTransport(gw_handler)
    probed = asyncio.run(probe_model("https://llmapi.example/v1", "sk-1", "gpt-6.2-sol", transport=transport))
    assert probed["ok"] and probed["provider"] == "openai_responses"

    # 2. Gateway runtime OpenAIResponsesClient works via create_ai_client.
    async def run_gw_client():
        async with httpx.AsyncClient(transport=transport) as http_client:
            client = create_ai_client(
                AIConfig(provider="openai_responses", base_url="https://llmapi.example/v1", api_key="sk-1", model="gpt-6.2-sol"),
                http_client=http_client,
            )
            assert isinstance(client, OpenAIResponsesClient)
            return await client.generate([], "hello")

    assert asyncio.run(run_gw_client()) == "回应正常"

    # 3. JKS Wiki probe_models falls back /chat/completions -> /responses, and CardAI._chat + pi_qa support openai_responses.
    class _FakeResp:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *_args):
            return self._raw

    seen_urls = []

    def fake_urlopen(req, timeout=15):
        seen_urls.append(req.full_url)
        if req.full_url.endswith("/chat/completions"):
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error":{"code":"model_protocol_not_supported"}}'),
            )
        if req.full_url.endswith("/responses"):
            return _FakeResp({"output_text": "Wiki 回答成功"})
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"not found"))

    monkeypatch.setattr(server, "urlopen", fake_urlopen)
    kb_root = tmp_path / "kb"
    (kb_root / "cases").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root)
    res = kb.probe_models(["gpt-6.2-sol"], base_url="http://llmapi.example/v1", api_key="k1")
    assert res["results"][0]["ok"] and res["results"][0]["provider"] == "openai_responses"
    assert seen_urls == ["http://llmapi.example/v1/chat/completions", "http://llmapi.example/v1/responses"]

    # CardAI._chat with openai_responses & claude_messages.
    def fake_urlopen_all(req, timeout=15):
        seen_urls.append(req.full_url)
        if req.full_url.endswith("/chat/completions"):
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error":{"code":"model_protocol_not_supported"}}'),
            )
        if req.full_url.endswith("/responses"):
            return _FakeResp({"output_text": "Wiki 回答成功"})
        if req.full_url.endswith("/messages"):
            return _FakeResp({"content": [{"type": "text", "text": "Claude 回答成功"}]})
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"not found"))

    ai = cards.CardAI([
        {"model": "gpt-6.2-sol", "base_url": "http://llmapi.example/v1", "api_key": "k1", "provider": "openai_responses"},
    ])
    ai._open = fake_urlopen_all
    text, used_model = ai.complete("sys", "user")
    assert text == "Wiki 回答成功" and used_model == "gpt-6.2-sol"

    ai_claude = cards.CardAI([
        {"model": "claude-sonnet-5-5", "base_url": "http://llmapi.example/v1", "api_key": "k1", "provider": "claude_messages"},
    ])
    ai_claude._open = fake_urlopen_all
    text_c, used_c = ai_claude.complete("sys", "user")
    assert text_c == "Claude 回答成功" and used_c == "claude-sonnet-5-5"

    # Real pi_qa.run_agent preserves provider field in the serialized Node config payload.
    class _FakeChild:
        def __init__(self, written):
            self.stdin = io.StringIO()
            self._written = written

    seen_agent_cfg = []

    def fake_invoke(_entry, _budget, exchange):
        child = _FakeChild(seen_agent_cfg)
        try:
            exchange(child)
        except Exception:
            pass
        return ("ok", "gpt-6.2-sol", [])

    monkeypatch.setattr(pi_qa, "_invoke", fake_invoke)
    monkeypatch.setattr(pi_qa, "_agent_exchange", lambda child, payload, _tool: seen_agent_cfg.append(payload) or {})
    pi_qa.run_agent([{"model": "gpt-6.2-sol", "base_url": "http://llmapi.example/v1", "api_key": "k1", "provider": "openai_responses"}], 30, "sys", "q", lambda *_: {})
    assert seen_agent_cfg[0]["models"][0]["provider"] == "openai_responses"


def test_channel_concurrency_config_syncs_and_claims_by_limit(monkeypatch, tmp_path):
    from src.app import _TeamKbModelBroker, create_app
    from src.team_kb_questions import TeamKbQuestionStore

    db_path = tmp_path / "jobs.sqlite3"
    rep_store = ExecutionReportStore(db_path)
    rep_store.initialize()
    audit_store = TeamKbAuditStore(db_path)
    audit_store.initialize()
    broker = _TeamKbModelBroker()

    kb_root = tmp_path / "kb"
    (kb_root / "cases").mkdir(parents=True)
    kb = server.KnowledgeBase(kb_root)
    ai_path = tmp_path / "team-kb.ai.json"
    reranker_config = {"enabled": True, "timeout_ms": 1800, "candidate_k": 24, "hybrid": False,
                       "score_scale": "logit", "prefetch_min_score": 0.7}
    ai_path.write_text(json.dumps({
        "wiki_engine": "pi",
        "pi": {"reranker": reranker_config},
        "models": [
            {"model": "MiniMax-M4", "base_url": "https://api.minimax.chat/v1", "api_key": "k1", "priority": 100, "enabled": True},
            {"model": "deepseek-v4.1-flash", "base_url": "https://llmapi.example/v1", "api_key": "k2", "priority": 90, "enabled": True},
        ],
    }), encoding="utf-8")
    kb.ai_config_path = ai_path
    import cards  # noqa: E402
    kb.ai = cards.CardAI.from_file(str(ai_path))

    pools = kb.sanitized_model_pools()
    assert pools["worker_concurrency"] == 12
    cids = {ch["label"]: ch["channel_id"] for ch in pools["channels"]}
    audit_store.save_reported_models(
        pools["pools"]["main"], pools=pools["pools"], channels=pools["channels"], worker_concurrency=12,
    )

    admin = TestClient(
        create_admin_app(rep_store, team_kb_audit=audit_store, team_kb_model_broker=broker),
        base_url="http://127.0.0.1:8901",
    )
    resp = admin.put("/api/team-kb/models", headers={"X-Admin-Request": "1"}, json={
        "pools": pools["pools"],
        "channel_concurrency": {cids["api.minimax.chat"]: 3, cids["llmapi.example"]: 2},
    })
    assert resp.status_code == 200
    assert resp.json()["worker_concurrency"] == 12
    pending_ch = {ch["channel_id"]: ch.get("concurrency") for ch in resp.json()["channels"]}
    assert pending_ch[cids["api.minimax.chat"]] == 3 and pending_ch[cids["llmapi.example"]] == 2

    cfg_disk = audit_store.get_model_config()
    kb.apply_model_overrides(
        {"main": cfg_disk["pools"]["main"], "channel_concurrency": {cids["api.minimax.chat"]: 3, cids["llmapi.example"]: 2}},
    )
    assert kb.ai.pi_channel_concurrency == {cids["api.minimax.chat"]: 3, cids["llmapi.example"]: 2}
    assert json.loads(ai_path.read_text(encoding="utf-8"))["pi"]["reranker"] == reranker_config
    assert kb.wiki_tools()._reranker.config_key[2:] == (1800, 24, False, "logit", 0.7)
    assert {ch["channel_id"]: ch.get("concurrency") for ch in kb.sanitized_model_pools()["channels"]} == pending_ch

    # Gateway /internal/team-kb/questions respects ?limit=N
    cfg_path = tmp_path / "gw-config.json"
    cfg_path.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "tok-kb", "lease_timeout_seconds": 60},
        "feishu": {"app_id": "app", "app_secret": "sec", "verification_token": "ver"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "k", "model": "m"},
        "job_queue": {"database_path": str(db_path), "recovery_window_seconds": 600},
    }), encoding="utf-8")
    monkeypatch.setattr("src.app.create_ai_client", lambda _cfg: object())
    monkeypatch.setattr("src.app.FeishuClient", lambda _cfg: object())
    with TestClient(create_app(cfg_path)) as gw_client:
        questions = TeamKbQuestionStore(db_path)
        for i in range(4):
            questions.ask(f"om_lim_{i}", "oc_1", f"问题{i}")
        claimed = gw_client.get(
            "/internal/team-kb/questions?wait=0&limit=2",
            headers={"Authorization": "Bearer tok-kb", "X-Feishu-Worker-Id": "team-kb"},
        ).json()["items"]
        assert [it["id"] for it in claimed] == ["om_lim_0", "om_lim_1"]

