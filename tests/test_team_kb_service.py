import base64
import importlib.util
import json
import shutil
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

_TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"
sys.path.insert(0, str(_TOOLS))
_SPEC = importlib.util.spec_from_file_location("team_kb_server", _TOOLS / "server.py")
server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(server)
normalize = server.normalize


@pytest.mark.parametrize(
    "font_import",
    [
        b"@import url(https://fonts.googleapis.com/css?family=Roboto+Mono|Source+Sans+Pro:300,400,600);",
        b'''@import url("http://fonts.googleapis.com/css?family=Roboto");''',
        b"@import url('https://fonts.googleapis.com/css?family=Roboto');",
        b"@import 'https://fonts.googleapis.com/css?family=Roboto';",
        b'''@import "http://fonts.googleapis.com/css?family=Roboto" screen;''',
    ],
)
def test_sync_entry_pages_strips_google_fonts_once(tmp_path, monkeypatch, caplog, font_import):
    site = tmp_path / "site"
    assets = site / "_assets"
    assets.mkdir(parents=True)
    stylesheet = assets / "vue.css"
    local_css = (
        b"body{font-family:Roboto,sans-serif}\r\n"
        b"/* @import 'https://fonts.googleapis.com/example'; */\r\n"
        b'''a::before{content:"@import 'https://fonts.googleapis.com/example';"}\r\n'''
    )
    stylesheet.write_bytes(font_import + local_css)
    local_stylesheet = assets / "local.css"
    local_imports = b'@import "local-theme.css";@import url(https://fonts.googleapis.com.example/css);'
    local_stylesheet.write_bytes(local_imports)

    writes = []
    write_bytes = Path.write_bytes

    def record_write(path, data):
        writes.append(path)
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", record_write)
    with caplog.at_level("INFO", logger="team-kb"):
        server._sync_entry_pages(site)
        assert stylesheet.read_bytes() == local_css
        assert local_stylesheet.read_bytes() == local_imports
        assert [path for path in writes if path.parent == assets] == [stylesheet]
        assert "Removed Google Fonts imports" in caplog.text

        writes.clear()
        caplog.clear()
        server._sync_entry_pages(site)
        assert stylesheet.read_bytes() == local_css
        assert writes == []
        assert "Removed Google Fonts imports" not in caplog.text


def test_sync_entry_pages_continues_after_css_write_error(tmp_path, monkeypatch, caplog):
    site = tmp_path / "site"
    assets = site / "_assets"
    assets.mkdir(parents=True)
    blocked = assets / "blocked.css"
    writable = assets / "writable.css"
    font_import = b"@import url(https://fonts.googleapis.com/css?family=Roboto);"
    for path in (blocked, writable):
        path.write_bytes(font_import + b"body{}")
    write_bytes = Path.write_bytes

    def fail_blocked_write(path, data):
        if path == blocked:
            raise PermissionError("mock read-only CSS")
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail_blocked_write)
    server._sync_entry_pages(site)
    assert (site / "index.html").is_file()
    assert blocked.read_bytes() == font_import + b"body{}"
    assert writable.read_bytes() == b"body{}"
    assert "blocked.css" in caplog.text
    assert "mock read-only CSS" in caplog.text


def test_docsify_aliases_nested_sidebars_to_root():
    index = (_TOOLS / "index.html").read_text(encoding="utf-8")
    assert "alias: { '/.*/_sidebar.md': '/_sidebar.md' }" in index


TABLE = """---
负责人: 唐黎艳
状态: 待补充
---
# 浮桥 用例集
| 模块 | 二级 | 分级 | 前置条件 | 执行步骤 | 预期结果 | 实际结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 浮桥 | 建造 | P0 | 有同盟 | 点击建造浮桥 | 浮桥开始建造 |  |  |
|  |  |  | 无同盟 | 点击建造 | 提示需要同盟 |  |  |
| 浮桥 | 拆除 | p1 | 已建造 | 拆除浮桥 | 木材×9000\\|铁矿×9000 |  |  |
"""


def test_live_table_poller_uses_registered_excerpts_and_actual_coordinates():
    api_calls, sheet_calls, prompts, token_budgets = [], [], [], []
    catalog = [
        {"id": "plan", "name": "周计划", "description": "查本周任务 https://example.invalid/private", "revision": "rev-plan"},
        {"id": "smoke", "name": "冒烟", "description": "查服号", "revision": "rev-smoke"},
    ]
    preview = {"name": "周计划", "revision": "rev-plan", "skippedTabs": 0, "tabs": [
        {"title": "版本A", "coverage": ["B4:E6"], "partial": True, "rows": [
            {"row": 4, "column": 2, "values": ["测试计划", None, "发布状态", None]},
            {"row": 5, "column": 2, "values": ["任务", "进度", "状态", "测试账号密码"]},
            {"row": 6, "column": 2, "values": ["回归", None, "待完成", "fixture-secret-value"]},
        ]},
        {"title": "版本B", "coverage": [], "partial": True, "unavailable": True, "rows": []},
    ]}
    item = {"id": "om_table", "text": "本周有哪些任务还未完成？"}

    def read(path):
        sheet_calls.append(path)
        return {"/tables": {"policy": "explicit-v1", "tables": catalog}, "/tables/plan": preview}[path]

    class Model:
        def complete(self, system, user, max_tokens):
            prompts.append(json.loads(user))
            token_budgets.append(max_tokens)
            if len(prompts) == 1:
                return '{"id":"plan"}', "stub"
            return '{"answer":"回归任务待完成。", "citations":["S1R6"]}', "stub"

    model = Model()
    poller = server.QuestionPoller(None, "https://example.invalid", "fixture", table_answer=lambda q: server.table_qa.answer_table(q, model, read))

    def call(method, path, payload=None, timeout=20):
        api_calls.append((method, path, payload))
        return {"items": [item]} if method == "GET" else {}

    poller._call = call
    result = poller.answer_one(poller.poll_once()[0])
    assert token_budgets == [4096, 4096]
    assert sheet_calls == ["/tables", "/tables/plan", "/tables"]
    assert [table["id"] for table in prompts[0]["tables"]] == ["plan", "smoke"]
    assert "example.invalid" not in json.dumps(prompts, ensure_ascii=False)
    assert "fixture-secret-value" not in json.dumps(prompts, ensure_ascii=False)
    row = next(row for row in prompts[1]["excerpts"] if row["id"] == "S1R6")
    assert row["cells"] == {"B6": "回归", "D6": "待完成"}
    assert prompts[1]["partial"] is True
    assert result == {
        "ok": True, "table_id": "plan",
        "text": "回归任务待完成。\n\n来源：周计划\n版本A!B6:D6\n本次仅核对了表格摘录。",
    }
    assert api_calls == [
        ("GET", "/internal/team-kb/table-questions-v2?wait=25", None),
        ("POST", "/internal/team-kb/table-questions-v2/om_table/answer", result),
    ]


def test_live_table_rejects_unregistered_selection_and_uncited_answers():
    item = {"text": "最近通过了吗"}
    calls = []

    def read(path):
        calls.append(path)
        if path == "/tables":
            return {"policy": "explicit-v1", "tables": [
                {"id": "enabled", "name": "冒烟表", "description": "查询结果", "revision": "rev-enabled"},
            ]}
        assert path == "/tables/enabled"
        return {"name": "冒烟表", "revision": "rev-enabled", "tabs": [{"title": "结果", "coverage": ["D8:E8"], "rows": [
            {"row": 8, "column": 4, "values": ["最新", "通过"]},
        ]}]}

    class Model:
        def __init__(self, selection):
            self.selection = selection

        def complete(self, system, user, max_tokens):
            answer = {"id": self.selection} if "tables" in json.loads(user) else {
                "answer": "有记录", "citations": ["S1R30"],
            }
            return json.dumps(answer), "stub"

    assert server.table_qa.answer_table(item, Model("other"), read)["reason"] == "no_match"
    assert calls == ["/tables"]
    assert server.table_qa.answer_table(item, Model("enabled"), read)["reason"] == "no_evidence"
    assert calls == ["/tables", "/tables", "/tables/enabled"]


def test_live_table_rejects_legacy_catalog_and_stops_reply_after_unsharing():
    item = {"text": "查冒烟表"}
    catalog_entry = {"id": "smoke", "name": "冒烟表", "description": "版本结果", "revision": "rev-smoke"}

    class Model:
        def complete(self, system, user, max_tokens):
            return '{"answer":"通过", "citations":["S1R8"]}', "stub"

    assert server.table_qa.answer_table(item, Model(), lambda path: {"tables": [catalog_entry]}) == {
        "ok": False, "reason": "lookup_failed",
    }

    reads = iter([
        {"policy": "explicit-v1", "tables": [catalog_entry]},
        {"name": "冒烟表", "revision": "rev-smoke", "tabs": [
            {"title": "结果", "coverage": ["D8:E8"], "rows": [{"row": 8, "column": 4, "values": ["最新", "通过"]}]},
        ]},
        {"policy": "explicit-v1", "tables": []},
    ])
    assert server.table_qa.answer_table(item, Model(), lambda path: next(reads)) == {
        "ok": False, "reason": "lookup_failed",
    }


def test_live_table_model_uses_only_confirmed_https_origins():
    ai = server.cards.CardAI([
        {"model": "first", "base_url": "https://other.example.invalid/v1"},
        {"model": "approved", "base_url": "https://company.example.invalid/v1"},
        {"model": "unencrypted", "base_url": "http://company.example.invalid/v1"},
        {"model": "lookalike", "base_url": "https://company.example.invalid.other.invalid/v1"},
    ])
    selected = server.table_qa.select_company_ai(ai, "https://company.example.invalid")
    assert [model["model"] for model in selected.models] == ["approved"]
    assert selected.timeout == 16
    assert selected._open is not None
    assert server.table_qa.select_company_ai(ai, "") is None
    assert server.table_qa.select_company_ai(ai, "https://company.example.invalid/v1") is None


def test_live_table_model_can_be_enabled_in_ai_json(tmp_path):
    config = tmp_path / "ai.json"
    models = [
        {"model": "default", "base_url": "https://default.example.invalid/v1"},
        {"model": "approved", "base_url": "https://company.example.invalid/v1", "wecom_tables": True},
        {"model": "disabled", "base_url": "https://default.example.invalid/v1", "wecom_tables": False},
        {"model": "unencrypted", "base_url": "http://company.example.invalid/v1", "wecom_tables": True},
        {"model": "string-flag", "base_url": "https://default.example.invalid/v1", "wecom_tables": "true"},
    ]
    config.write_text(json.dumps({"models": [{**entry, "api_key": "fixture"} for entry in models]}), encoding="utf-8")
    ai = server.cards.CardAI.from_file(str(config))

    selected = server.table_qa.select_company_ai(ai)
    assert [model["model"] for model in selected.models] == ["approved"]
    assert selected._open is not None
    selected_with_legacy_setting = server.table_qa.select_company_ai(ai, "https://default.example.invalid")
    assert [model["model"] for model in selected_with_legacy_setting.models] == ["approved"]

    ai.models[1]["wecom_tables"] = False
    assert server.table_qa.select_company_ai(ai, "https://default.example.invalid") is None

    config.write_text(json.dumps({"models": [
        {**models[0], "api_key": "fixture"},
        {**models[1], "wecom_tables": True},  # This entry has no key and is filtered out.
    ]}), encoding="utf-8")
    incomplete = server.cards.CardAI.from_file(str(config))
    assert server.table_qa.select_company_ai(incomplete, "https://default.example.invalid") is None


def _b64(text, encoding="utf-8"):
    return base64.b64encode(text.encode(encoding)).decode()


def test_normalize_fills_merged_cells_marks_unrated_and_keeps_properties():
    stored, summary = normalize.normalize(TABLE, title_fallback="x", group="赛季组", owner="唐黎艳", extra_meta={"uploaded_by": "沈涛"})
    assert summary == {"title": "浮桥 用例集", "cases": 3, "unrated": 1, "warnings": []}
    assert "> 原文档属性：负责人: 唐黎艳；状态: 待补充" in stored
    assert "| 模块 | 二级模块 | 分级 | 前置条件 | 执行步骤 | 预期结果 | 实际结果 | 备注 |" in stored
    assert "| 浮桥 | 建造 | 未分级 | 无同盟 | 点击建造 | 提示需要同盟 |  |  |" in stored
    assert "| 浮桥 | 拆除 | P1 | 已建造 | 拆除浮桥 | 木材×9000\\|铁矿×9000 |  |  |" in stored
    assert 'uploaded_by: "沈涛"' in stored and "levels: {P0: 1, P1: 1, 未分级: 1}" in stored


def test_sensitive_values_are_found_but_versions_and_tapd_links_are_not():
    assert normalize.sensitive_hits("版本 1.2.3.4，见 https://www.tapd.cn/123") == []
    hits = normalize.sensitive_hits("服务器 10.20.30.40\n密码：abc123\n联系 13812345678")
    assert [h.split("：")[0] for h in hits] == ["IP 地址", "密码", "手机号"]


def test_spilled_multiline_cells_are_warned():
    text = TABLE + "| 2.点击前往 |  |  |  |  | x |  |  |\n"
    _, summary = normalize.normalize(text, title_fallback="x", group="赛季组", owner="a", extra_meta={})
    assert any("单元格内换行" in w for w in summary["warnings"])


def _kb(tmp_path, *, require_review: bool = False):
    for name in ("cases", "cards", "site"):
        (tmp_path / name).mkdir()
    (tmp_path / "site/index.html").write_text("keep", encoding="utf-8")
    kb = server.KnowledgeBase(tmp_path, require_review=require_review)
    kb.index.load()
    return kb


def test_wiki_entry_pages_are_read_from_checkout_not_data_directory(tmp_path, monkeypatch):
    import threading
    from urllib.error import HTTPError
    from urllib.request import urlopen

    kb = _kb(tmp_path)
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    for name in ("index.html", "upload.html"):
        (site / name).write_text("旧版页面", encoding="utf-8")
    monkeypatch.setattr(server.Handler, "kb", kb)
    with server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        try:
            for path, name in (("/", "index.html"), ("/index.html", "index.html"), ("/upload.html", "upload.html")):
                with urlopen(base + path, timeout=5) as response:
                    assert response.read() == (_TOOLS / name).read_bytes()
                    assert response.headers["Content-Type"] == "text/html; charset=utf-8"
            with pytest.raises(HTTPError) as error:
                urlopen(base + "/server.py", timeout=5)
            assert error.value.code == 404
        finally:
            httpd.shutdown()
            thread.join()


def test_configured_upload_groups_reload_on_next_request(tmp_path, monkeypatch):
    import threading
    from urllib.error import HTTPError
    from urllib.request import urlopen

    kb = _kb(tmp_path)
    config = tmp_path / "groups.json"
    monkeypatch.setattr(server.Handler, "kb", kb)
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/api/groups"
    payload = {"uploader": "tester", "group": "海外组", "files": [{"name": "用例.md", "content": _b64(TABLE)}]}
    try:
        with urlopen(url, timeout=5) as response:
            assert json.load(response)["groups"] == ["系统组", "赛季组", "国服", "其他"]
        assert not kb.upload(payload)["ok"]
        config.write_text(json.dumps(["赛季组", "海外组"]), encoding="utf-8")
        with urlopen(url, timeout=5) as response:
            assert json.load(response)["groups"] == ["赛季组", "海外组"]
            assert response.headers["Cache-Control"] == "no-store"
        assert kb.upload(payload)["files"][0]["path"] == "海外组/用例.md"
        config.write_text(json.dumps(["../逃逸"]), encoding="utf-8")
        with pytest.raises(HTTPError) as error:
            urlopen(url, timeout=5)
        assert error.value.code == 503
        assert not kb.upload(payload)["ok"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_upload_stores_rebuilds_and_becomes_searchable(tmp_path):
    kb = _kb(tmp_path)
    result = kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                        "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE, "gbk")}]})

    assert result["ok"] and result["files"][0]["status"] == "added"
    assert result["files"][0]["path"] == "赛季组/唐黎艳/浮桥用例集.md"
    assert "暂无摘要卡片" in result["files"][0]["warnings"]
    assert (tmp_path / "site/赛季组/唐黎艳/浮桥用例集.md").is_file()
    assert (tmp_path / "site/index.html").read_text(encoding="utf-8") == "keep"
    assert list((tmp_path / "inbox").iterdir())[0].name.endswith("-沈涛")

    found = kb.index.search("同盟 建造")
    assert found["features"] == [] or found["features"][0]["title"] == "浮桥 用例集"
    assert found["rows"][0]["item"] == "点击建造浮桥" and found["rows"][0]["level"] == "P0"
    assert kb.index.search("浮桥")["features"][0]["path"] == "赛季组/唐黎艳/浮桥用例集.md"

    again = kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                       "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    assert again["files"][0]["status"] == "unchanged"


def test_upload_rejects_bad_names_and_holds_sensitive_files_for_review(tmp_path):
    kb = _kb(tmp_path)
    assert kb.upload({"uploader": "", "group": "赛季组", "files": [{"name": "a.md", "content": _b64("x")}]})["ok"] is False
    result = kb.upload({"uploader": "沈涛", "group": "赛季组", "files": [
        {"name": "../evil.md", "content": _b64("x")},
        {"name": "a.txt", "content": _b64("x")},
        {"name": "密码.md", "content": _b64("# 登录\n登录密码：hunter22\n")},
    ]})
    assert [f["status"] for f in result["files"]] == ["rejected", "rejected", "held"]
    held = result["files"][2]
    assert "管理员审核" in held["warnings"][0] and "hunter22" not in json.dumps(result, ensure_ascii=False)
    assert list((tmp_path / "cases").rglob("*.md")) == []
    meta = kb.unreported()[0]
    assert meta["id"] == held["review_id"] and meta["hits"][0]["context"] == "登录密码：***22"
    assert "hunter22" in kb.pending_text(held["review_id"])  # full text only through the intranet link


def _held(kb):
    result = kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                        "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE + "测试服 10.20.30.40\n")}]})
    return result["files"][0]["review_id"]


def test_approved_review_is_stored_committed_and_searchable(tmp_path):
    kb = _kb(tmp_path)
    review_id = _held(kb)
    assert kb.apply_decision({"id": review_id, "action": "approve", "operator": "boss"}) == (True, "已入库（新增）：赛季组/唐黎艳/浮桥用例集.md")
    assert (tmp_path / "cases/赛季组/唐黎艳/浮桥用例集.md").is_file()
    assert (tmp_path / "pending/_done" / review_id).is_dir() and kb.unreported() == []
    assert kb.index.search("浮桥")["features"]
    assert kb.apply_decision({"id": review_id, "action": "approve"}) == (True, "此前已处理")


def test_rejected_review_is_archived_without_storing(tmp_path):
    kb = _kb(tmp_path)
    review_id = _held(kb)
    assert kb.apply_decision({"id": review_id, "action": "reject"}) == (True, "已拒绝，未入库")
    assert list((tmp_path / "cases").rglob("*.md")) == []
    assert (tmp_path / "pending/_rejected" / review_id).is_dir()
    assert kb.apply_decision({"id": "20990101-000000-00000000", "action": "approve"}) == (False, "内网找不到这个待审核文件")
    assert kb.apply_decision({"id": "../../etc", "action": "approve"})[0] is False


def test_gateway_sync_reports_once_and_applies_decisions(tmp_path):
    kb = _kb(tmp_path)
    review_id = _held(kb)
    calls = []

    def fake_call(method, path, payload=None):
        calls.append((method, path, payload))
        if path == "/internal/team-kb/decisions":
            return {"items": [{"id": review_id, "action": "reject", "operator": "boss"}]}
        return {}

    sync = server.GatewaySync(kb, "https://gateway.example", "token")
    sync._call = fake_call
    sync.sync_once()
    assert calls[0][1] == "/internal/team-kb/features" and calls[0][2]["items"] == []  # nothing stored yet
    calls.pop(0)
    reported = calls[0][2]["items"][0]
    assert calls[0][1] == "/internal/team-kb/reviews" and reported["id"] == review_id
    assert "summary" not in reported and "10.20.30.40" not in json.dumps(reported, ensure_ascii=False)
    assert calls[-1] == ("POST", f"/internal/team-kb/reviews/{review_id}/applied", {"ok": True, "message": "已拒绝，未入库"})
    calls.clear()
    sync.sync_once()
    assert [c[1] for c in calls] == ["/internal/team-kb/decisions", f"/internal/team-kb/reviews/{review_id}/applied"]


cards = server.cards
REPLY = """好的，卡片如下：
```
=== 浮桥用例集.md ===
功能名：浮桥
一句话：同盟可建造和拆除的浮桥。
简介：浮桥需要同盟才能建造。
用例验证建造与拆除。
测试关注点：
- 建造：有同盟才能建造。
- 拆除：拆除返还资源。
关键词：浮桥、同盟、建造、拆除
典型问题：
- 浮桥建造需要什么条件？
```
以上。"""


def test_card_input_is_masked_compact_and_p0_first():
    title, summary = cards.card_input(normalize.normalize(TABLE + "| 浮桥 | 运维 | P2 | 无 | 登录 10.20.30.40 重启 | 正常 |  |  |\n",
                                                          title_fallback="x", group="赛季组", owner="唐黎艳", extra_meta={})[0])
    assert title == "浮桥 用例集"
    assert "- 浮桥：建造、拆除、运维" in summary and "用例数：4" in summary
    assert summary.index("[P0]") < summary.index("[P1]") < summary.index("[P2]")
    assert "10.20.30.40" not in summary and "10.***40" in summary
    assert cards.card_input("---\ntitle: \"README\"\n---\n| 预期结果 |\n|---|\n| x |\n") is None
    assert cards.card_input("---\ntitle: \"说明\"\n---\n只有文字\n") is None


def test_card_samples_identify_the_parent_module_when_submodule_names_match():
    text = (
        '| 模块 | 二级模块 | 分级 | 测试项 | 预期结果 |\n'
        '| --- | --- | --- | --- | --- |\n'
        '| 存盘 | 基础 | P0 | 保存战报 | 写入成功 |\n'
        '| 科技 | 基础 | P1 | 保存战报 | 写入成功 |\n'
    )
    stored, _ = normalize.normalize(text, title_fallback="战斗", group="战斗组", owner="测试员", extra_meta={})
    _, summary = cards.card_input(stored)
    assert "- [P0] 存盘 / 基础｜保存战报" in summary
    assert "- [P1] 科技 / 基础｜保存战报" in summary


def test_card_input_skips_spilled_rows_and_counts_rows_when_the_header_was_not_recognised():
    spilled = TABLE + "| 2.停起服 | 数据存盘 |  |  |  | x |  |  |\n| （第4天中午12点前） | 初始状态 | ui |  | 点击 | y |  |  |\n"
    _, summary = cards.card_input(normalize.normalize(spilled, title_fallback="x", group="赛季组", owner="a", extra_meta={})[0])
    assert "停起服" not in summary and "第4天" not in summary and "- 浮桥：建造、拆除" in summary

    odd = ('---\ntitle: "弱网"\ncase_count: 0\nlevels: {未分级: 2, 快速切换: 1}\n---\n| 模块 | 列B | 预期结果 |\n|---|---|---|\n'
           '| 登录 | 切服 |  |\n| 登录 | 切服 | 正常切换服务器 |\n| 登录 | 切服 | 正常切换服务器 |\n')
    _, summary = cards.card_input(odd)
    assert "用例数：3" in summary and "分级：未分级 2\n" in summary and "- 登录\n" in summary
    samples = summary.split("最多 8 条）\n")[1].splitlines()
    assert samples == ["- [] 登录｜｜预期：正常切换服务器", "- [] 登录｜｜预期："]  # filled first, duplicates once


def test_clean_card_rebuilds_layout_and_rejects_incomplete_replies():
    card = cards.clean_card(REPLY, "浮桥 用例集")
    assert card.startswith("功能名：浮桥 用例集\n一句话：同盟可建造和拆除的浮桥。\n简介：浮桥需要同盟才能建造。用例验证建造与拆除。\n")
    assert "```" not in card and "===" not in card and "以上" not in card
    assert card.endswith("典型问题：\n- 浮桥建造需要什么条件？\n")
    assert cards.clean_card("功能名：浮桥\n一句话：x\n", "浮桥") is None
    assert cards.clean_card("对不起，我无法处理", "浮桥") is None


def test_card_ai_falls_back_to_the_next_model_and_reports_without_keys(tmp_path):
    ai = cards.CardAI([{"model": "a", "api_key": "sk-secret", "base_url": "https://x"},
                       {"model": "b", "api_key": "sk-secret", "base_url": "https://x"}])
    replies = {"a": cards.CardError("HTTP 502"), "b": REPLY}

    def fake_chat(model, summary, **_):
        reply = replies[model["model"]]
        if isinstance(reply, Exception):
            raise reply
        return reply

    ai._chat = fake_chat
    assert ai.generate("浮桥", "摘要")[1] == "b"
    replies["b"] = "不知道"
    with pytest.raises(cards.CardError) as error:
        ai.generate("浮桥", "摘要")
    assert str(error.value) == "a: HTTP 502；b: 输出格式不符" and "sk-secret" not in str(error.value)

    assert cards.CardAI.from_file(str(tmp_path / "none.json")) is None
    (tmp_path / "ai.json").write_text(json.dumps({"models": [{"model": "m", "api_key": "", "base_url": "https://x"}]}), encoding="utf-8")
    assert cards.CardAI.from_file(str(tmp_path / "ai.json")) is None


def test_ai_json_priority_orders_fallback_and_preserves_ties(tmp_path):
    config = tmp_path / "ai.json"
    models = [
        {"model": "default"},
        {"model": "high-first", "priority": 100},
        {"model": "zero", "priority": 0},
        {"model": "high-second", "priority": 100},
        {"model": "low", "priority": -10},
    ]
    config.write_text(json.dumps({"models": [
        {**model, "base_url": "https://fixture.example.invalid/v1", "api_key": "fixture"}
        for model in models
    ]}), encoding="utf-8")
    ai = cards.CardAI.from_file(str(config))
    assert [model["model"] for model in ai.models] == ["high-first", "high-second", "default", "zero", "low"]
    attempts = []

    def fake_chat(model, user, **kwargs):
        attempts.append(model["model"])
        if model["model"] == "high-first":
            raise cards.CardError("HTTP 502")
        return "测试答复"

    ai._chat = fake_chat
    assert ai.complete("提示", "问题") == ("测试答复", "high-second")
    assert attempts == ["high-first", "high-second"]


class FakeAI:
    def __init__(self, before_return=None):
        self.calls, self.before_return = [], before_return

    def generate(self, title, summary):
        self.calls.append(summary)
        if self.before_return:
            self.before_return()
        return cards.clean_card(REPLY, title), "fake-model"


def test_structured_import_matches_sections_and_resumes_without_publishing_partial_batch(tmp_path):
    kb = _kb(tmp_path)
    document = """# 战斗组总文档

## 赛季导航
说明
## 来源编号
B01 示例
## S6/W3 赛季示例
### 功能与分工
- 纯索引
### S6/W3 赛季示例｜存盘｜测试员｜历史用例
来源：示例。本组 1 条。
- **S6｜测试员｜存盘｜B01 第2行**　模块：存盘；测试项：保存战报；预期结果：保存成功
### S6/W3 赛季示例｜实验矩阵｜待确认｜补充对照实验
来源：示例。本组 1 条。
- **S6｜待确认｜实验矩阵｜B01 第3行**　开放问题：观测是否一致；观测指标：战报
"""
    ai = FakeAI()
    original_generate = ai.generate

    def fail_second(title, summary):
        if title == "实验矩阵":
            raise cards.CardError("fixture failure")
        return original_generate(title, summary)

    ai.generate = fail_second
    kb.cards = server.CardWorker(kb, ai)
    queued = []
    kb.cards.enqueue = queued.append
    payload = {"uploader": "tester", "group": "赛季组", "files": [{"name": "总文档.md", "content": _b64(document.replace("\n", "\r\n"))}]}
    item = kb.upload(payload)["files"][0]
    identifier = item["import_id"]
    manifest = tmp_path / "inbox" / "_imports" / identifier / "state.json"
    assert item["status"] == "queued" and item["cases"] == 2
    assert queued == ["@import:" + identifier]

    kb.cards.process_import(identifier)
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "failed"
    assert not list((tmp_path / "cases").rglob("*.md"))
    assert len(ai.calls) == 1

    ai.generate = original_generate
    assert kb.upload(payload)["files"][0]["import_id"] == identifier
    kb.cards.process_import(identifier)
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "done"
    assert len(ai.calls) == 2 and "观测指标：战报" in ai.calls[1]
    expected = {"赛季组/测试员/S6-存盘-测试员.md", "赛季组/待确认/S6-实验矩阵-待确认.md"}
    for area in ("cases", "cards", "site"):
        assert {path.relative_to(tmp_path / area).as_posix() for path in (tmp_path / area).rglob("*.md")} >= expected
    assert {feature["path"] for feature in kb.index.features} == expected
    assert len(kb.index.rows) == 2
    assert kb.upload(payload)["files"][0]["import_id"] == identifier and len(queued) == 2


@pytest.mark.parametrize("resume", [False, True])
def test_pi_import_keeps_valid_partial_cards_and_only_regenerates_rejected_member(tmp_path, monkeypatch, resume):
    import pi_cards

    kb = _kb(tmp_path)
    ai = FakeAI()
    ai.pi_import_batch_size, ai.models, ai.timeout, ai.pi_settings = 2, [], 20, {}
    kb.cards = server.CardWorker(kb, ai)
    kb.cards.enqueue = lambda key: None
    sections = [server.split_upload.Section(
        title, "测试员", f"{title}.md",
        TABLE.replace("# 浮桥 用例集\n", f"# 浮桥 用例集\n\n> S16/W13 星命｜{title}｜测试员｜历史用例\n\n"), 3,
    ) for title in ("第一页", "第二页")]
    identifier = kb.stage_import(b"fixture", sections, "tester", "赛季组", "20261202-000000")
    folder = tmp_path / "inbox" / "_imports" / identifier
    calls = []

    def generate_batch(models, timeout, members, *, settings, context):
        ids = [doc_id for doc_id, _ in members]
        calls.append(ids)
        first = ids[0]
        tools = pi_cards.BatchTools(members, context)
        if first == "1":
            assert json.loads((folder / "state.json").read_text(encoding="utf-8"))["ready"] == 1
            assert not list((tmp_path / "cases").rglob("*.md"))
            recalled = tools("recall_import_context", {"doc_id": first})
            assert [item["doc_id"] for item in recalled["earlier_excerpts"]] == ["0"]
            if resume and len(calls) == 2:
                raise cards.CardError("fixture interrupted")
        row = tools("search_wiki", {"query": "点击建造浮桥"})["results"][0]
        source = [{"doc_id": first, "line": row["line"], "quote": "点击建造浮桥"}]
        return pi_cards.BatchResult({first: REPLY}, {first: source}, {key: "invalid_entry" for key in ids[1:]})

    monkeypatch.setattr(pi_cards, "generate_batch", generate_batch)
    kb.cards.process_import(identifier)
    if resume:
        assert json.loads((folder / "state.json").read_text(encoding="utf-8"))["status"] == "failed"
        assert kb.stage_import(b"fixture", sections, "tester", "赛季组", "20261202-000000") == identifier
        kb.cards = server.CardWorker(kb, ai)
        kb.cards.process_import(identifier)
    assert calls == [["0", "1"], ["1"]] + ([["1"]] if resume else [])
    state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    assert state["ready"] == 2 and state["status"] == "done"
    assert (folder / "0.sources.json").is_file() and (folder / "1.sources.json").is_file()
    assert len(kb.index.features) == 2
    assert not ai.calls


def test_upload_queues_an_ai_card_that_becomes_searchable(tmp_path):
    kb = _kb(tmp_path)
    kb.cards = server.CardWorker(kb, FakeAI())
    queued = []
    kb.cards.enqueue = queued.append  # run it by hand instead of in the thread
    result = kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                        "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    assert queued == ["赛季组/唐黎艳/浮桥用例集.md"]
    assert any("AI 在后台生成" in w for w in result["files"][0]["warnings"])
    assert kb.index.search("同盟可建造")["features"] == []

    assert kb.cards.process(queued[0]) == "written by fake-model"
    assert (tmp_path / "cards/赛季组/唐黎艳/浮桥用例集.md").read_text(encoding="utf-8").startswith("功能名：浮桥 用例集\n")
    assert kb.index.search("浮桥")["features"][0]["summary"] == "同盟可建造和拆除的浮桥。"
    assert "> 同盟可建造和拆除的浮桥。" in (tmp_path / "site/赛季组/唐黎艳/浮桥用例集.md").read_text(encoding="utf-8")

    unchanged = kb.upload({"uploader": "另一位上传人", "group": "赛季组", "owner": "唐黎艳",
                           "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    assert unchanged["files"][0]["status"] == "unchanged"
    assert queued == ["赛季组/唐黎艳/浮桥用例集.md"]
    assert len(kb.cards.ai.calls) == 1


def test_card_is_dropped_when_the_case_changed_during_the_ai_call(tmp_path):
    kb = _kb(tmp_path)
    kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
               "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    case = tmp_path / "cases/赛季组/唐黎艳/浮桥用例集.md"
    worker = server.CardWorker(kb, FakeAI(before_return=lambda: case.write_text(case.read_text(encoding="utf-8") + "\n新内容\n", encoding="utf-8")))
    assert worker.process("赛季组/唐黎艳/浮桥用例集.md").startswith("skipped: case changed")
    assert not (tmp_path / "cards/赛季组/唐黎艳/浮桥用例集.md").exists()
    assert worker.process("赛季组/唐黎艳/没有.md") == "skipped: case file gone"


def test_search_ranks_full_matches_and_falls_back_to_partial_bigrams(tmp_path):
    kb = _kb(tmp_path)
    kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
               "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    assert kb.index.search("提示需要同盟")["rows"][0]["expected"] == "提示需要同盟"
    assert kb.index.search("需要同盟了吗")["rows"]  # 60% of the bigrams match
    assert kb.index.search("完全无关的词")["rows"] == []


QA_CARD = "功能名：浮桥 用例集\n一句话：同盟可建造和拆除的浮桥。\n简介：浮桥需要同盟才能建造。\n测试关注点：\n- 建造需要同盟\n关键词：浮桥、渡河、同盟建筑\n典型问题：\n- 浮桥建造需要什么条件？\n"
OTHER = "# 亲卫队\n| 模块 | 二级 | 分级 | 测试项 | 预期结果 |\n|---|---|---|---|---|\n| 亲卫队 | 补兵 | P0 | 补兵额度用完 | 显示今日补兵额度已全部消耗 |\n| 亲卫队 | 服务器 | P1 | 连接 10.20.30.40 | 正常 |\n"


def _qa_kb(tmp_path):
    kb = _kb(tmp_path)
    (tmp_path / "cards/赛季组/唐黎艳").mkdir(parents=True)
    (tmp_path / "cards/赛季组/唐黎艳/浮桥用例集.md").write_text(QA_CARD, encoding="utf-8")
    kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
               "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    kb.apply_decision({"id": kb.upload({"uploader": "沈涛", "group": "系统组", "owner": "张宇杰",
                                        "files": [{"name": "亲卫队.md", "content": _b64(OTHER)}]})["files"][0]["review_id"],
                       "action": "approve"})
    return kb


class FakeAnswerAI:
    def __init__(self, reply="浮桥建造需要有同盟（浮桥 用例集 · 唐黎艳）。服务器 10.20.30.40", error=None):
        self.reply, self.error, self.calls = reply, error, []

    def complete(self, system, user, max_tokens=800):
        self.calls.append(user)
        if self.error:
            raise server.cards.CardError(self.error)
        return self.reply, "fake-model"


qa = server.qa


def test_retrieval_finds_features_by_card_keywords_owners_and_misses_unrelated(tmp_path):
    index = _qa_kb(tmp_path).index.qa
    found = index.retrieve("渡河的同盟建筑之前有没有测过")
    assert found["kind"] == "features" and found["features"][0]["title"] == "浮桥 用例集"
    assert found["rows"][0]["item"] == "点击建造浮桥"  # P0 first when the question names no case
    assert index.retrieve("补兵额度用完后界面显示什么")["rows"][0]["expected"] == "显示今日补兵额度已全部消耗"
    owner = index.retrieve("张宇杰测过哪些功能")
    assert owner["kind"] == "owner" and [f["title"] for f in owner["features"]] == ["亲卫队"]
    assert index.retrieve("张宇杰的补兵额度")["kind"] == "features"
    assert index.retrieve("帮我重启5000服")["kind"] == "none"
    assert qa.evaluate(index)["top1"] == 1.0


def test_answer_masks_context_and_reply_and_lists_used_sources(tmp_path):
    index = _qa_kb(tmp_path).index.qa
    ai = FakeAnswerAI()
    result = qa.answer("亲卫队连接哪个服务器，浮桥呢", index, ai)
    assert "10.20.30.40" not in ai.calls[0] and "10.***40" in ai.calls[0]
    assert result["ok"] and result["model"] == "fake-model" and "10.20.30.40" not in result["text"]
    assert [s["title"] for s in result["sources"]] == ["浮桥 用例集"]  # 亲卫队 was in the context but not used

    owner = qa.answer("唐黎艳测过哪些", index, ai)
    assert owner["text"] == "唐黎艳 在知识库里有 1 份用例：\n- 浮桥 用例集（赛季组，3 条）" and owner["sources"] == []
    assert qa.answer("帮我重启5000服", index, ai)["text"] == qa.NOT_FOUND and len(ai.calls) == 1


def test_pi_answer_uses_masked_index_results_and_reports_matching_sources(tmp_path, monkeypatch):
    index = _qa_kb(tmp_path).index.qa
    config = tmp_path / "ai.json"
    config.write_text(json.dumps({
        "wiki_engine": "pi",
        "pi": {"system_prompt": "自定义 Wiki 问答规则"},
        "models": [{"model": "fixture", "api_key": "fixture", "base_url": "https://fixture.example.invalid/v1"}],
    }), encoding="utf-8")
    pi_ai = cards.CardAI.from_file(str(config))
    assert pi_ai is not None

    def agent(models, timeout, system, question, references, search):
        assert system == "自定义 Wiki 问答规则"
        assert question == "补兵连接地址"
        query = "亲卫队连接服务器"
        context = search(query)
        assert "10.20.30.40" not in context and "10.***40" in context
        return "见亲卫队用例。", "pi-fixture", [query]

    monkeypatch.setattr(qa.pi_qa, "answer", agent)
    result = qa.answer("补兵连接地址", index, pi_ai)
    assert result["model"] == "pi-fixture" and result["text"] == "见亲卫队用例。"
    assert [item["title"] for item in result["sources"]] == ["亲卫队"]


def test_pi_sources_include_only_cited_evidence_and_failures_are_unsuccessful(monkeypatch):
    from types import SimpleNamespace

    ai = SimpleNamespace(pi_embedding=None, pi_system_prompt=None, models=[], timeout=20, pi_settings={})
    candidate = {"doc_id": "a" * 32, "path": "group/old.md", "title": "同名"}
    actual = {"doc_id": "b" * 32, "path": "group/new.md", "title": "同名"}

    class Wiki:
        def call(self, name, args):
            if name == "list_wiki_docs":
                return {"documents": [candidate, actual], "sources": [candidate, actual]}
            return {"document": actual, "sources": [actual]}

    def agent(models, timeout, system, question, tool, **options):
        tool("list_wiki_docs", {})
        if question == "目录":
            return "请明确赛季。", "fixture"
        tool("read_wiki_doc", {"doc_id": actual["doc_id"]})
        return f"有资料 [wiki:{candidate['doc_id']}][wiki:{actual['doc_id']}]", "fixture"

    monkeypatch.setattr(qa.pi_qa, "run_agent", agent)
    assert qa.answer_with_agent("目录", ai, [], Wiki())["sources"] == []
    result = qa.answer_with_agent("查证", ai, [], Wiki())
    assert result["sources"] == [qa.source(actual)] and "[wiki:" not in result["text"]

    def fail(*args, **kwargs):
        raise cards.CardError("timeout")

    monkeypatch.setattr(qa.pi_qa, "run_agent", fail)
    assert not qa.answer_with_agent("查证", ai, [], Wiki())["ok"]


def test_pi_timeout_keeps_raw_excerpts_without_a_checkpoint(monkeypatch):
    from types import SimpleNamespace

    ai = SimpleNamespace(pi_embedding=None, pi_system_prompt=None, models=[], timeout=20, pi_settings={})
    doc_id = "a" * 32
    evidence = {"doc_id": doc_id, "title": "亲卫队", "path": "系统组/亲卫队.md",
                "excerpts": [{"line": 4, "text": "补兵额度用完后显示提示"}]}
    wiki = SimpleNamespace(initial_evidence=lambda question: [evidence])

    def timeout(models, budget, system, question, tool, **options):
        assert not tool("save_wiki_checkpoint", {"conclusion": f"无依据 [wiki:{'b' * 32}]"})["ok"]
        raise cards.CardError("Pi 问答超时（外层终止子进程）")

    monkeypatch.setattr(qa.pi_qa, "run_agent", timeout)
    result = qa.answer_with_agent("补兵额度", ai, [], wiki)
    assert not result["ok"] and result["partial"]
    assert "尚未完成分析" in result["text"] and evidence["excerpts"][0]["text"] in result["text"]
    assert result["sources"] == [qa.source(evidence)]


@pytest.mark.skipif(
    not shutil.which("node") or not (_TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
@pytest.mark.parametrize("checkpoint_then_fail", [False, True])
def test_pi_receives_initial_evidence_and_can_keep_a_checkpoint(tmp_path, checkpoint_then_fail):
    from wiki_tools import WikiTools

    kb = _qa_kb(tmp_path)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            user = next(message for message in request["messages"] if message["role"] == "user")
            question = json.loads(user["content"])
            assert question["question"] == "介绍一下亲卫队"
            evidence = question["initial_wiki_evidence"]
            assert len(evidence) == 1 and evidence[0]["title"] == "亲卫队"
            assert evidence[0]["evidence_id"] == "EV-001" and "亲卫队" in evidence[0]["sections"]
            assert "显示今日补兵额度已全部消耗" in json.dumps(evidence, ensure_ascii=False)
            assert "10.20.30.40" not in user["content"]
            assert {tool["function"]["name"] for tool in request["tools"]} >= {"search_wiki", "read_wiki_doc"}
            assert request.get("tool_choice") not in ("none", "required")
            timing = question["task_timing"]
            assert timing["total_ms"] == 30_000 and timing["answer_reserve_ms"] == 6000
            assert 0 < timing["remaining_ms"] <= timing["total_ms"]
            assert timing["phase"] == "retrieval"
            assert timing["retrieval_remaining_ms"] == timing["remaining_ms"] - timing["answer_reserve_ms"]
            answer = f"用例覆盖亲卫队的补兵额度提示。[wiki:{evidence[0]['doc_id']}]"
            if checkpoint_then_fail and len(requests) == 1:
                calls = [("get_task_time", {}), ("save_wiki_checkpoint", {
                    "conclusion": answer, "unresolved": "其他版本"})]
                delta = {"tool_calls": [{"index": index, "id": f"fixture-{index}", "type": "function",
                                         "function": {"name": name, "arguments": json.dumps(args)}}
                                        for index, (name, args) in enumerate(calls)]}
                finish = "tool_calls"
            elif checkpoint_then_fail:
                assert request["messages"][:2] == requests[0]["messages"][:2]
                outcomes = [json.loads(message["content"]) for message in request["messages"] if message["role"] == "tool"]
                assert outcomes[0]["total_ms"] == 30_000
                assert outcomes[0]["remaining_ms"] <= timing["remaining_ms"]
                assert outcomes[1]["ok"] is True
                delta, finish = {"content": "此段尚未生成完毕"}, "length"
            else:
                delta, finish = {"content": answer}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for delta, finish in ((dict(role="assistant", **delta), None), ({}, finish)):
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                         "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as endpoint:
        worker = Thread(target=endpoint.serve_forever)
        worker.start()
        try:
            base = f"http://127.0.0.1:{endpoint.server_port}/v1"
            ai = server.cards.CardAI([{"model": "fixture", "base_url": base, "api_key": "fixture"}], timeout=30)
            result = qa.answer_with_agent("介绍一下亲卫队", ai, [], WikiTools(kb.root, kb.index.qa))
        finally:
            endpoint.shutdown()
            worker.join()
    if checkpoint_then_fail:
        assert not result["ok"] and result["partial"], result
        assert len(requests) == 2
        assert "待核实：其他版本" in result["text"]
        assert "此段尚未生成完毕" not in result["text"]
    else:
        assert result["ok"], result
        assert len(requests) == 1
        assert result["text"] == "用例覆盖亲卫队的补兵额度提示。"
    assert [item["title"] for item in result["sources"]] == ["亲卫队"]


@pytest.mark.skipif(
    not shutil.which("node") or not (_TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
def test_resident_pi_reuses_process_and_recalls_scoped_sqlite_memory_after_restart(tmp_path):
    requests = []
    memory = "测试记忆甲"
    first_scope = "feishu-v1-" + "a" * 32 + "-" + "b" * 32
    other_scope = "feishu-v1-" + "a" * 32 + "-" + "c" * 32

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/embeddings":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{"index": i, "embedding": [1, 0]}
                                                       for i, _ in enumerate(request["input"])]}).encode())
                return
            requests.append(request)
            turn = len(requests)
            tools = {1: ("save_memory", {"text": memory}), 3: ("recall_memory", {"query": "找一条旧记忆"}),
                     5: ("recall_memory", {"query": "找一条旧记忆"}), 7: ("recall_memory", {"query": "找一条旧记忆"})}
            if turn in tools:
                name, args = tools[turn]
                delta = {"tool_calls": [{"index": 0, "id": f"call-{turn}", "type": "function",
                                        "function": {"name": name, "arguments": json.dumps(args)}}]}
                finish = "tool_calls"
            else:
                delta, finish = {"content": "问答完成"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                         "choices": [{"index": 0, "delta": payload, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    def ask(poller, scope, number):
        answer = poller.answer_one({"id": f"om_{number}", "text": f"问题{number}", "scope": scope})
        assert answer["ok"], answer

    kb = _qa_kb(tmp_path)
    database = kb.root / "registry/pi-sessions.sqlite3"
    server.pi_context.SessionStore.initialize(database)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as endpoint:
        thread = Thread(target=endpoint.serve_forever)
        thread.start()
        pool = server.pi_qa.AgentPool(1)
        restarted = server.pi_qa.AgentPool(1)
        try:
            base = f"http://127.0.0.1:{endpoint.server_port}/v1"
            ai = server.cards.CardAI([{"model": "fixture", "base_url": base, "api_key": "fixture"}], timeout=20)
            ai.wiki_engine = "pi"
            ai.pi_embedding = {"model": "fixture-embedding", "base_url": base}
            kb.ai = ai
            pool.warm()
            child = pool.run(10, lambda child: child)
            poller = server.QuestionPoller(kb, base, "fixture", workers=1, agent_pool=pool)
            poller._call = lambda *args, **kwargs: {}
            ask(poller, first_scope, 1)
            ask(poller, first_scope, 2)
            assert pool.run(10, lambda proc: proc.pid) == child.pid and child.poll() is None
            pool.close()
            assert child.poll() is not None
            poller._agent_pool = restarted
            ask(poller, first_scope, 3)
            ask(poller, other_scope, 4)
            with server.pi_context.closing(sqlite3.connect(database)) as db:
                saved = db.execute("SELECT scope, text, vector FROM wiki_memories").fetchall()
                assert len(saved) == 1 and saved[0][:2] == (first_scope, memory)
                assert json.loads(saved[0][2]) == [1, 0]
                assert db.execute("SELECT count(*) FROM wiki_turns WHERE scope=?", (first_scope,)).fetchone()[0] == 3
        finally:
            pool.close()
            restarted.close()
            endpoint.shutdown()
            thread.join()
    assert len(requests) == 8
    assert any("问题1" in (message.get("content") or "") for message in requests[2]["messages"])
    for request in (requests[3], requests[5]):
        assert any(message["role"] == "tool" and memory in message["content"] for message in request["messages"])
    assert all("问题1" not in (message.get("content") or "") for message in requests[6]["messages"])
    assert any(message["role"] == "tool" and json.loads(message["content"]) == {"items": []}
               for message in requests[7]["messages"])


def test_pi_failure_labels_sources_as_candidates_without_repeating_them(tmp_path, monkeypatch):
    index = _qa_kb(tmp_path).index.qa
    ai = FakeAnswerAI()
    ai.wiki_engine, ai.models, ai.timeout = "pi", [], 20

    def fail(*args):
        raise cards.CardError("Pi 问答失败（tool_limit）")

    monkeypatch.setattr(qa.pi_qa, "answer", fail)
    result = qa.answer("浮桥建造条件", index, ai)
    assert result["ok"] and not result["model"]
    assert "未能完成作答" in result["text"] and "候选资料" in result["text"]
    assert "浮桥 用例集" not in result["text"]
    assert [item["title"] for item in result["sources"]] == ["浮桥 用例集"]


def test_answer_falls_back_to_the_feature_list_when_the_ai_fails(tmp_path):
    index = _qa_kb(tmp_path).index.qa
    result = qa.answer("浮桥建造条件", index, FakeAnswerAI(error="a: HTTP 502"))
    assert result["ok"] and result["error"] == "a: HTTP 502"
    assert result["text"].startswith("AI 暂时不可用") and "浮桥 用例集（赛季组 · 唐黎艳）：同盟可建造和拆除的浮桥。" in result["text"]


def test_question_poller_answers_and_posts_back(tmp_path):
    kb = _qa_kb(tmp_path)
    kb.ai = FakeAnswerAI()
    poller = server.QuestionPoller(kb, "https://gateway.example", "token")
    calls = []
    poller._call = lambda method, path, payload=None, timeout=20: calls.append((method, path, payload)) or {
        "items": [{"id": "om_1", "text": "浮桥建造条件"}]}
    assert poller.poll_once() == [{"id": "om_1", "text": "浮桥建造条件"}]
    assert calls[0][:2] == ("GET", "/internal/team-kb/questions?wait=25")
    poller.answer_one({"id": "om_1", "text": "浮桥建造条件"})
    method, path, payload = calls[-1]
    assert (method, path) == ("POST", "/internal/team-kb/questions/om_1/answer") and payload["ok"] and payload["sources"]


def test_reviewed_answers_lead_the_context_and_work_without_any_feature_hit(tmp_path):
    index = _qa_kb(tmp_path).index.qa
    ai = FakeAnswerAI(reply="浮桥由唐黎艳测试（浮桥 用例集 · 唐黎艳）")
    refs = [{"id": 7, "question": "浮桥之前是谁测的", "answer": "唐黎艳测的，服务器 10.20.30.40"}]
    qa.answer("浮桥建造条件", index, ai, references=refs)
    assert ai.calls[0].startswith("资料：\n【已审核答案 #7】") and "10.20.30.40" not in ai.calls[0]

    result = qa.answer("帮我重启5000服", index, ai, references=refs)  # no feature hit: still answered from the reference
    assert len(ai.calls) == 2 and result["sources"] == [] and "【功能" not in ai.calls[1]
    fallback = qa.answer("帮我重启5000服", index, FakeAnswerAI(error="down"), references=refs)
    assert fallback["text"].startswith("AI 暂时不可用，以下是最接近的已审核答案（问答 #7）") and "10.20.30.40" not in fallback["text"]


def test_feature_upload_times_are_synced_and_stale_references_are_labelled(tmp_path):
    kb = _kb(tmp_path)
    kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳", "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    calls = []
    sync = server.GatewaySync(kb, "https://gateway.example", "token")
    sync._call = lambda method, path, payload=None: calls.append((path, payload)) or {}
    sync.sync_once()
    sync.sync_once()
    features = [payload for path, payload in calls if path == "/internal/team-kb/features"]
    assert len(features) == 1 and features[0]["items"][0]["path"] == "赛季组/唐黎艳/浮桥用例集.md"
    assert features[0]["items"][0]["updated_at"] > 1_700_000_000  # the upload stamp, as epoch seconds
    assert server._stamp_epoch("bad") == 0

    text = qa.reference_context([{"id": 3, "question": "q", "answer": "a", "stale": True}, {"id": 4, "question": "q", "answer": "b"}])
    assert "【已审核答案 #3（归档后相关用例又更新过，可能过时" in text and "【已审核答案 #4】" in text


def test_an_old_gateway_without_the_feature_endpoint_does_not_block_reviews(tmp_path):
    kb = _kb(tmp_path)
    review_id = _held(kb)
    calls = []

    def fake_call(method, path, payload=None):
        calls.append(path)
        if path == "/internal/team-kb/features":
            raise RuntimeError("POST /internal/team-kb/features -> HTTP 404")
        return {}

    sync = server.GatewaySync(kb, "https://gateway.example", "token")
    sync._call = fake_call
    sync.sync_once()
    assert calls == ["/internal/team-kb/features", "/internal/team-kb/reviews", "/internal/team-kb/decisions"]
    assert kb.unreported() == [] and review_id


def test_advise_writes_masked_test_advice_from_related_features(tmp_path):
    index = _qa_kb(tmp_path).index.qa
    ai = FakeAnswerAI(reply="相关历史功能：\n- 浮桥（唐黎艳）：同一建筑\n测试重点：\n- 无同盟时建造提示（浮桥 用例集 · 唐黎艳）\n"
                            "测试环境准备：\n- 准备有同盟的账号，服务器 10.20.30.40")
    result = qa.advise({"title": "【10.23完成】【提交到ob】浮桥建造需要同盟", "note": "预期：无同盟时提示", "group": "赛季组",
                        "update_type": "BUG修复"}, index, ai)
    assert result["ok"] and result["hit"] and result["model"] == "fake-model"
    assert [s["title"] for s in result["sources"]] == ["浮桥 用例集"] and "10.20.30.40" not in result["text"]
    prompt = ai.calls[0]
    assert prompt.startswith("需求：\n主题：【10.23完成】") and "更新类型：BUG修复" in prompt and "浮桥 用例集" in prompt


def test_advise_skips_the_ai_without_related_features_and_reports_ai_failures(tmp_path):
    index = _qa_kb(tmp_path).index.qa
    ai = FakeAnswerAI()
    nothing = qa.advise({"title": "帮我重启5000服"}, index, ai)
    assert nothing == {"ok": True, "hit": False, "text": qa.NO_SIMILAR, "sources": [], "model": "",
                       "elapsed_ms": nothing["elapsed_ms"]} and ai.calls == []
    unrelated = qa.advise({"title": "浮桥文本重叠"}, index, FakeAnswerAI(reply="知识库无相似功能"))
    assert unrelated["ok"] and not unrelated["hit"] and unrelated["sources"] == [] and unrelated["text"] == qa.NO_SIMILAR
    failed = qa.advise({"title": "浮桥建造"}, index, FakeAnswerAI(error="a: HTTP 502"))
    assert not failed["ok"] and failed["text"] == "" and failed["error"] == "a: HTTP 502"


def test_advise_endpoint_is_internal_only(tmp_path):
    import threading
    import urllib.error
    import urllib.request

    kb = _qa_kb(tmp_path)
    kb.ai = FakeAnswerAI(reply="测试重点：\n- 建造需要同盟（浮桥 用例集 · 唐黎艳）")
    server.Handler.kb = kb
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:{}".format(httpd.server_address[1])

    def post(path, payload):
        request = urllib.request.Request(base + path, data=json.dumps(payload).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        status, body = post("/internal/advise", {"title": "浮桥建造"})
        assert status == 200 and body["hit"] and body["sources"][0]["title"] == "浮桥 用例集"
        assert post("/internal/advise", {"note": "没有主题"})[0] == 400
        assert post("/api/advise", {"title": "浮桥建造"})[0] == 404  # nginx forwards /api/ only
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_wiki_agent_uses_fast_owner_path_without_calling_ai(tmp_path, monkeypatch):
    kb = _qa_kb(tmp_path)
    ai = cards.CardAI([{"model": "fixture", "base_url": "https://fixture.example.invalid/v1", "api_key": "fixture"}])
    ai.wiki_engine = "pi"
    kb.ai = ai
    database = kb.root / "registry/pi-sessions.sqlite3"
    server.pi_context.SessionStore.initialize(database)

    def fail_run(*args, **kwargs):
        raise AssertionError("owner fast path must not call Pi agent")

    monkeypatch.setattr(server.qa.pi_qa, "run_agent", fail_run)
    poller = server.QuestionPoller(kb, "https://gateway.example", "token", workers=2)
    scope = "feishu-v1-" + "a" * 32 + "-" + "b" * 32
    result = poller._wiki_agent({"id": "om_owner", "text": "唐黎艳测过哪些功能", "scope": scope}, "om_owner")
    assert result["ok"] and result["model"] == "" and result["sources"] == []
    assert "唐黎艳 在知识库里有 1 份用例：\n- 浮桥 用例集（赛季组，3 条）" == result["text"]
    store = server.pi_context.SessionStore(database, scope)
    assert len(store.history()["turns"]) == 1


def test_search_indexes_non_case_markdown_headings_prose_and_tables_without_duplicating_cases(tmp_path):
    kb = _kb(tmp_path)
    (tmp_path / "groups.json").write_text(json.dumps(["系统组", "赛季组", "战斗组"], ensure_ascii=False), encoding="utf-8")
    case_res = kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                          "files": [{"name": "浮桥用例集.md", "content": _b64(TABLE)}]})
    assert case_res["ok"] and case_res["files"][0]["status"] == "added"
    prose_doc = (
        "# 三国谋定天下 全量武将与战法知识库\n\n"
        "## 武将索引\n\n"
        "### 武将：陆抗（吴 / S3 / 辅助）\n"
        "- 定位：吴国辅助核心\n"
        "- 自带战法：**文武兼资**，提升友军谋略伤害。\n\n"
        "### 战法表\n"
        "| 战法名 | 类型 | 效果 |\n"
        "|---|---|---|\n"
        "| 韬光养晦 | 指挥 | 谋略减伤 |\n"
    )
    prose_res = kb.upload({"uploader": "滕景霖", "group": "战斗组", "owner": "滕景霖",
                           "files": [{"name": "全量知识库.md", "content": _b64(prose_doc)}]})
    assert prose_res["ok"] and prose_res["files"][0]["status"] == "added"

    case_hits = kb.index.search("提示需要同盟")
    assert case_hits["row_total"] == 1 and case_hits["rows"][0]["expected"] == "提示需要同盟"

    hero_hits = kb.index.search("陆抗")
    assert hero_hits["row_total"] >= 1
    assert "陆抗" in hero_hits["rows"][0]["module"]
    assert hero_hits["rows"][0]["path"] == "战斗组/全量知识库.md"

    tactic_hits = kb.index.search("文武兼资")
    assert tactic_hits["row_total"] >= 1
    assert "文武兼资" in tactic_hits["rows"][0]["item"]
    assert "文武兼资" in tactic_hits["rows"][0]["find"]

    table_hits = kb.index.search("韬光养晦")
    assert table_hits["row_total"] == 1
    assert table_hits["rows"][0]["find"] == "韬光养晦"

    prefetch = kb.wiki_tools().initial_evidence("陆抗的自带战法是什么")
    assert any(item["path"] == "战斗组/全量知识库.md" for item in prefetch)


def test_default_kb_holds_all_uploads_until_admin_approves_and_prevents_cross_group_duplicates(tmp_path):
    for name in ("cases", "cards", "site"):
        (tmp_path / name).mkdir()
    (tmp_path / "groups.json").write_text(json.dumps(["系统组", "赛季组", "战斗组"], ensure_ascii=False), encoding="utf-8")
    kb = server.KnowledgeBase(tmp_path)  # default require_review=True
    kb.index.load()

    res = kb.upload({"uploader": "滕景霖", "group": "战斗组", "owner": "滕景霖",
                     "files": [{"name": "全量.md", "content": _b64(TABLE)}]})
    assert res["ok"] and res["files"][0]["status"] == "held"
    review_id = res["files"][0]["review_id"]
    assert list((tmp_path / "cases").rglob("*.md")) == []
    assert kb.index.search("提示需要同盟")["rows"] == []

    meta = kb.unreported()[0]
    assert meta["id"] == review_id and meta["kind"] == "routine" and meta["hits"] == []
    assert "点击建造浮桥" in meta["preview"]

    dup_pending = kb.upload({"uploader": "滕景霖", "group": "系统组", "owner": "滕景霖",
                             "files": [{"name": "全量.md", "content": _b64(TABLE)}]})
    assert dup_pending["files"][0]["status"] == "rejected"
    assert "待审核队列" in dup_pending["files"][0]["reasons"][0]

    ok, msg = kb.apply_decision({"id": review_id, "action": "approve", "operator": "admin"})
    assert ok and "已入库" in msg
    assert (tmp_path / "cases/战斗组/全量.md").is_file()
    assert kb.index.search("提示需要同盟")["row_total"] == 1

    dup_cross = kb.upload({"uploader": "滕景霖", "group": "系统组", "owner": "滕景霖",
                           "files": [{"name": "全量副本.md", "content": _b64(TABLE)}]})
    assert dup_cross["files"][0]["status"] == "rejected"
    assert "战斗组/全量.md" in dup_cross["files"][0]["reasons"][0]


def test_default_kb_holds_total_import_until_approved(tmp_path):
    for name in ("cases", "cards", "site"):
        (tmp_path / name).mkdir()
    kb = server.KnowledgeBase(tmp_path)
    kb.index.load()
    kb.cards = server.CardWorker(kb, FakeAI())
    queued = []
    kb.cards.enqueue = queued.append

    document = (
        "# 战斗组总文档\n\n## 赛季导航\n说明\n## 来源编号\nB01 示例\n## S6/W3 赛季示例\n"
        "### S6/W3 赛季示例｜存盘｜测试员｜历史用例\n来源：示例。本组 1 条。\n"
        "- **S6｜测试员｜存盘｜B01 第2行**　模块：存盘；测试项：保存战报；预期结果：保存成功\n"
    )
    held = kb.upload({"uploader": "tester", "group": "赛季组", "files": [{"name": "总文档.md", "content": _b64(document)}]})["files"][0]
    assert held["status"] == "held" and held["cases"] == 1
    assert queued == [] and list((tmp_path / "cases").rglob("*.md")) == []

    meta = kb.unreported()[0]
    assert meta["kind"] == "import" and "S6-存盘-测试员.md" in meta["preview"]

    ok, _ = kb.apply_decision({"id": held["review_id"], "action": "approve", "operator": "admin"})
    assert ok and len(queued) == 1 and queued[0].startswith("@import:")
    kb.cards.process_import(queued[0].split(":", 1)[1])
    assert (tmp_path / "cases/赛季组/测试员/S6-存盘-测试员.md").is_file()


def _in_memory_case_history(kb, monkeypatch):
    """Exercise snapshot parsing and conflict detection without writing Git history."""
    from subprocess import CompletedProcess

    history = {}
    previous = {}

    def record(*args, **kwargs):
        current = {p.relative_to(kb.root).as_posix(): p.read_bytes() for p in (kb.root / 'cases').rglob('*.md')}
        changes = {p: 'A' if p not in previous else 'D' if p not in current else 'M'
                   for p in current.keys() | previous.keys() if current.get(p) != previous.get(p)}
        if changes:
            history[f'{len(history) + 1:040x}'] = changes
        previous.clear()
        previous.update(current)
        return next(reversed(history), '')

    def git_read(cmd, *args, **kwargs):
        if cmd == 'rev-parse':
            out = next(reversed(history), '') if args[-1] == 'HEAD' else args[-1].split('^')[0]
        elif cmd == 'show':
            out = f'{args[-1]}\x1f1\x1ftester\x1fchange'
        elif cmd == 'diff-tree':
            out = '\n'.join(f'{status}\t{path}' for path, status in history[args[-3]].items())
        elif cmd == 'log' and '..HEAD' in args[0]:
            out = '\n'.join(key for key, changes in history.items() if key > args[0].split('.')[0] and args[-1] in changes)
        elif cmd == 'log':
            out = '\n'.join(f'__COMMIT__\n{key}\x1f1\x1ftester\x1fchange' for key in reversed(history))
        else:
            raise AssertionError(cmd)
        return CompletedProcess(args, 0, stdout=out)

    monkeypatch.setattr(kb, '_git_commit', record)
    monkeypatch.setattr(kb.snapshots, '_git_commit_all', record)
    monkeypatch.setattr(kb.snapshots, '_git', git_read)


def test_snapshots_daily_retention_preview_restore_and_commit_revert(tmp_path, monkeypatch):
    import os
    import subprocess

    kb_dir = tmp_path / "kb"
    backup_dir = tmp_path / "kb-backups"
    for name in ("cases", "cards", "site"):
        (kb_dir / name).mkdir(parents=True)
    subprocess.run(["git", "-C", str(kb_dir), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(kb_dir), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(kb_dir), "config", "user.email", "test@example.invalid"], check=True)

    kb = server.KnowledgeBase(kb_dir, require_review=False, backup_root=backup_dir)
    if os.environ.get('PYTEST_NO_GIT_WRITES'):
        _in_memory_case_history(kb, monkeypatch)
    kb.index.load()
    assert kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                      "files": [{"name": "浮桥.md", "content": _b64(TABLE)}]})["files"][0]["status"] == "added"
    head_1 = kb.snapshots.list_history()["current_head"]
    assert head_1

    # Daily scheduler skips before 03:00, runs once per day >= 03:00
    from datetime import datetime
    ts_02 = datetime(2026, 12, 1, 2, 30).timestamp()
    ts_04 = datetime(2026, 12, 1, 4, 0).timestamp()
    assert kb.snapshots.maybe_run_daily(now=ts_02) is None
    first_snap = kb.snapshots.maybe_run_daily(now=ts_04)
    assert first_snap is not None and first_snap["kind"] == "daily" and first_snap["feature_count"] == 1
    assert kb.snapshots.maybe_run_daily(now=ts_04 + 60) is None

    # Retention keeps at most 7 daily snapshots; snap_1 stays as latest kept daily snapshot
    snap_1 = first_snap
    for day in range(2, 11):
        snap_1 = kb.snapshots.maybe_run_daily(now=datetime(2026, 12, day, 4, 0).timestamp())
        assert snap_1 is not None
    assert sum(1 for s in kb.snapshots.list_history()["snapshots"] if s["kind"] == "daily") == 7

    # Commit 2 adds a second doc; Commit 3 modifies doc 1
    doc_b = "# 亲卫队\n| 模块 | 二级 | 分级 | 测试项 | 预期结果 |\n|---|---|---|---|---|\n| 亲卫队 | 补兵 | P0 | 补兵额度用完 | 显示今日补兵额度已全部消耗 |\n"
    assert kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "张宇杰",
                      "files": [{"name": "亲卫队.md", "content": _b64(doc_b)}]})["files"][0]["status"] == "added"
    commit_2 = kb.snapshots.list_commits()[0]["sha"]
    assert kb.upload({"uploader": "沈涛", "group": "赛季组", "owner": "唐黎艳",
                      "files": [{"name": "浮桥.md", "content": _b64(TABLE + "| 浮桥 | 新增 | P2 | x | s | y |  |  |\n")}]})["files"][0]["status"] == "updated"

    # Commit 1 is blocked from single revert because Commit 3 modified the same file
    conflict_preview = kb.snapshots.preview_restore("commit", head_1)
    assert conflict_preview["can_apply"] is False and "赛季组/唐黎艳/浮桥.md" in conflict_preview["conflicts"]

    # Commit 2 (亲卫队) can be safely reverted without losing Commit 3's update to 浮桥
    p2 = kb.snapshots.preview_restore("commit", commit_2)
    assert p2["can_apply"] is True and p2["delete"] == ["赛季组/张宇杰/亲卫队.md"]
    rev = kb.snapshots.apply_restore("commit", commit_2, operator="tester")
    assert rev["ok"] and rev["pre_restore_id"]
    assert not (kb_dir / "cases/赛季组/张宇杰/亲卫队.md").exists()
    assert (kb_dir / "cases/赛季组/唐黎艳/浮桥.md").is_file()
    assert kb.index.search("新增")["row_total"] == 1

    # Full snapshot restore back to snap_1 removes Commit 3 update and creates another pre-restore snapshot
    ps = kb.snapshots.preview_restore("snapshot", snap_1["id"])
    assert ps["can_apply"] is True and "赛季组/唐黎艳/浮桥.md" in ps["overwrite"]
    res = kb.snapshots.apply_restore("snapshot", snap_1["id"], operator="tester")
    assert res["ok"] and kb.index.search("新增")["row_total"] == 0
    assert kb.index.search("提示需要同盟")["row_total"] == 1


def test_ad_auth_login_group_resolution_cookie_and_upload_identity_lock(tmp_path, monkeypatch):
    import http.cookiejar
    import threading
    import urllib.error
    import urllib.request

    kb = _kb(tmp_path, require_review=True)
    (tmp_path / "groups.json").write_text(json.dumps(["系统组", "赛季组", "战斗组"], ensure_ascii=False), encoding="utf-8")
    (tmp_path / "cases/战斗组/滕景霖").mkdir(parents=True)

    def fake_ldap(*, username, password, **kwargs):
        if password != "secret-pass":
            raise server.ad_auth.AuthError("域账号或密码错误")
        if username == "tengjinglin":
            return {"username": "tengjinglin", "display_name": "滕景霖(tengjinglin)", "cn": "滕景霖", "department": "游戏研发"}
        return {"username": "b_shentao", "display_name": "沈涛(b_shentao)", "cn": "沈涛", "department": "游戏测试"}

    auth = server.ad_auth.AuthManager(tmp_path, groups_fn=kb.groups, ldap_fn=fake_ldap)

    # Group inferred automatically from existing cases/<group>/<name> directory
    auto_login = auth.authenticate("BILIBILI\\tengjinglin", "secret-pass")
    assert auto_login["needs_group"] is False and auto_login["user"]["name"] == "滕景霖" and auto_login["user"]["group"] == "战斗组"

    monkeypatch.setattr(server.Handler, "kb", kb)
    monkeypatch.setattr(server.Handler, "auth", auth)
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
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
        # Browsing and search remain accessible without login
        with urllib.request.urlopen(base + "/api/search?q=x", timeout=5) as resp:
            assert resp.status == 200
        st, me = call("GET", "/api/auth/me")
        assert st == 200 and me["auth_required"] is True and me["authenticated"] is False

        # Unauthenticated upload is rejected with 401
        st, denied = call("POST", "/api/upload", {"uploader": "坏人", "group": "系统组", "files": [{"name": "a.md", "content": _b64(TABLE)}]})
        assert st == 401 and "登录" in denied["errors"][0]

        # Wrong domain password fails with 401
        st, bad = call("POST", "/api/auth/login", {"username": "b_shentao@bilibili.local", "password": "wrong"})
        assert st == 401 and bad["ok"] is False

        # First login without group prompts group binding once, then issues session cookie & saves users.json
        st, step1 = call("POST", "/api/auth/login", {"username": "b_shentao@bilibili.local", "password": "secret-pass"})
        assert st == 200 and step1["needs_group"] is True and step1["user"]["name"] == "沈涛"
        st, step2 = call("POST", "/api/auth/login", {"username": "b_shentao", "password": "secret-pass", "group": "系统组"})
        assert st == 200 and step2["needs_group"] is False and step2["user"]["group"] == "系统组"

        st, me2 = call("GET", "/api/auth/me")
        assert st == 200 and me2["authenticated"] is True and me2["user"] == {"username": "b_shentao", "name": "沈涛", "group": "系统组"}

        # Upload locks uploader to logged-in user and group to user's group even if client sent spoofed fields
        st, up = call("POST", "/api/upload", {
            "uploader": "别人", "group": "战斗组", "owner": "",
            "files": [{"name": "测试用.md", "content": _b64(TABLE)}],
        })
        assert st == 200 and up["ok"] and up["files"][0]["status"] == "held"
        assert up["files"][0]["path"] == "系统组/沈涛/测试用.md"
        meta = kb.unreported()[-1]
        assert meta["uploader"] == "沈涛" and meta["group"] == "系统组"

        # Logout clears session
        assert call("POST", "/api/auth/logout", {})[0] == 200
        assert call("GET", "/api/auth/me")[1]["authenticated"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_evidence_store_and_output_judge_rescue_malformed_or_incomplete_stage1(tmp_path, monkeypatch):
    from types import SimpleNamespace

    db_path = tmp_path / "registry/pi-sessions.sqlite3"
    evidence_store = server.pi_context.EvidenceStore(db_path)
    doc_a = {"doc_id": "a" * 32, "path": "国服/S12.md", "title": "S12 弈定江淮", "group": "国服", "owner": "王良振"}
    doc_b = {"doc_id": "b" * 32, "path": "国服/S15.md", "title": "S15 赤壁惊涛", "group": "国服", "owner": "王良振"}

    class Wiki:
        def call(self, name, args):
            if name == "search_wiki":
                return {"results": [{**doc_a, "line": 12, "snippet": "S12 剧本开启武卫营玩法"}]}
            if name == "read_wiki_doc":
                return {"document": doc_b, "start_line": 1, "end_line": 40, "text": "S15 剧本同样开启武卫营，前置条件为霸业三阶段"}
            return {"results": []}

    judge_calls = []

    class JudgeAI:
        models = [{"model": "judge-model"}]
        timeout = 20
        pi_embedding = None
        pi_system_prompt = None
        pi_subagents = None
        pi_settings = {"output_judge": "on_error"}

        def complete(self, system, user, max_tokens=2048):
            judge_calls.append((system, user))
            return f"武卫营在以下剧本开启：`[wiki:{doc_a['doc_id']}]` [wiki:{doc_b['doc_id']}]\n- S12《弈定江淮》\n- S15《赤壁惊涛》", "judge-model"

    # Case A: Clean normal Stage 1 answer under output_judge="on_error" skips external Judge (no extra LLM call)
    def stage1_clean(models, timeout, system, question, tool, **options):
        tool("search_wiki", {"query": "武卫营"})
        return f"武卫营在 S12 剧本开启。[wiki:{doc_a['doc_id']}]", "draft-model"

    monkeypatch.setattr(qa.pi_qa, "run_agent", stage1_clean)
    res_clean = qa.answer_with_agent(
        "武卫营在哪些剧本开启", JudgeAI(), [], Wiki(),
        question_id="om_q0", evidence_store=evidence_store,
    )
    assert res_clean["ok"] is True and res_clean["model"] == "draft-model" and judge_calls == []

    # Case B: Incomplete placeholder draft ("我先查一下 S12。") triggers Judge and cleans empty backticks
    def stage1_sloppy(models, timeout, system, question, tool, **options):
        r1 = tool("search_wiki", {"query": "武卫营"})
        assert r1["_evidence_index"][0]["doc_id"] == doc_a["doc_id"]
        r2 = tool("read_wiki_doc", {"doc_id": doc_b["doc_id"]})
        assert r2["_evidence_index"][0]["lines"] == "L1-L40"
        return "我先查一下 S12。", "draft-model"

    monkeypatch.setattr(qa.pi_qa, "run_agent", stage1_sloppy)
    res1 = qa.answer_with_agent(
        "武卫营在哪些剧本开启", JudgeAI(), [], Wiki(),
        question_id="om_q1", evidence_store=evidence_store,
    )
    assert res1["ok"] is True and res1["model"] == "judge-model"
    assert res1["round_timings"][-1]["stage"] == "judge" and res1["round_timings"][-1]["stop"] == "judge"
    assert "S12" in res1["text"] and "S15" in res1["text"] and "[wiki:" not in res1["text"] and "``" not in res1["text"]
    assert {s["title"] for s in res1["sources"]} == {"S12 弈定江淮", "S15 赤壁惊涛"}
    persisted = evidence_store.list_for("om_q1")
    assert len(persisted) == 2 and "武卫营" in persisted[0]["content"]
    assert "S12 剧本开启武卫营玩法" in judge_calls[0][1] and "S15 剧本同样开启武卫营" in judge_calls[0][1]

    # Case C: Stage 1 times out (90s) after gathering evidence under on_error -> Stage 2 rescues cleanly
    def stage1_timeout(models, timeout, system, question, tool, **options):
        tool("search_wiki", {"query": "武卫营"})
        raise server.cards.CardError("Pi 问答超时（外层终止子进程）")

    monkeypatch.setattr(qa.pi_qa, "run_agent", stage1_timeout)
    res2 = qa.answer_with_agent(
        "武卫营在哪些剧本开启", JudgeAI(), [], Wiki(),
        question_id="om_q2", evidence_store=evidence_store,
    )
    assert res2["ok"] is True and res2["model"] == "judge-model" and "S12" in res2["text"]

    # Case D: Stage 1 throws malformed_tool_markup even with default settings -> Stage 2 rescues cleanly
    def stage1_dsml_crash(models, timeout, system, question, tool, **options):
        tool("search_wiki", {"query": "武卫营"})
        raise server.cards.CardError("Pi 问答失败（no_valid_answer；模型终态 malformed_tool_markup）")

    monkeypatch.setattr(qa.pi_qa, "run_agent", stage1_dsml_crash)
    ai_no_flag = SimpleNamespace(
        models=[{"model": "judge-model"}], timeout=20, pi_embedding=None,
        pi_system_prompt=None, pi_subagents=None, pi_settings={},
        complete=JudgeAI().complete,
    )
    res3 = qa.answer_with_agent(
        "武卫营在哪些剧本开启", ai_no_flag, [], Wiki(),
        question_id="om_q3", evidence_store=evidence_store,
    )
    assert res3["ok"] is True and res3["model"] == "judge-model" and "S12" in res3["text"]


def test_question_poller_workers_and_api_channel_quota(tmp_path):
    assert server.QuestionPoller.WORKERS == 12
    kb = _kb(tmp_path)
    ai_path = tmp_path / "team-kb.ai.json"
    c1 = kb._channel_fingerprint("https://api.one.example/v1", "k1")
    c2 = kb._channel_fingerprint("https://api.two.example/v1", "k2")
    ai_path.write_text(json.dumps({
        "wiki_engine": "pi",
        "models": [
            {"model": "m-primary", "base_url": "https://api.one.example/v1", "api_key": "k1", "priority": 100, "enabled": True},
            {"model": "m-backup", "base_url": "https://api.two.example/v1", "api_key": "k2", "priority": 90, "enabled": True},
        ],
        "pi": {"channel_concurrency": {c1: 2, c2: 1}},
    }), encoding="utf-8")
    kb.ai_config_path = ai_path
    kb.ai = server.cards.CardAI.from_file(str(ai_path))

    poller = server.QuestionPoller(kb, "https://gw.invalid", "tok")
    with poller._quota_cond:
        assert poller._available_slots_locked() == 3  # min(WORKERS=12, c1(2)+c2(1)=3)
        poller._in_flight += 1
        lease1 = poller._reserve_channel_locked()
        poller._in_flight += 1
        lease2 = poller._reserve_channel_locked()
        assert lease1 == c1 and lease2 == c1
        assert poller._available_slots_locked() == 1
        # Next request prefers c2 while c1 is at 2/2.
        ai_third = poller._ai_for_lease(kb.ai, c2)
        assert [m["model"] for m in ai_third.models] == ["m-backup", "m-primary"]
        poller._in_flight += 1
        lease3 = poller._reserve_channel_locked()
        assert lease3 == c2
        assert poller._available_slots_locked() == 0

    poller._release_slot(lease1)
    with poller._quota_cond:
        assert poller._available_slots_locked() == 1
        assert poller.poll_once.__name__ == "poll_once"
    # Verify poll_once includes ?limit= when provided.
    seen_paths = []
    poller._call = lambda _m, path, **_kw: seen_paths.append(path) or {"items": []}
    poller.poll_once(limit=3)
    assert seen_paths == ["/internal/team-kb/questions?wait=25&limit=3"]


def test_group_hint_reaches_prefetch_and_prompt_when_subagents_are_enabled(monkeypatch):
    from types import SimpleNamespace

    seen_calls = []

    def fake_run(models, timeout, system, question, tool, **opts):
        seen_calls.append((system, opts.get("group_hint")))
        return "已核实。[wiki:doc1]", "test-model"

    monkeypatch.setattr(qa.pi_qa, "run_agent", fake_run)
    prefetch_hints = []

    class FakeWiki:
        def initial_evidence(self, q, group_hint=""):
            prefetch_hints.append(group_hint)
            return [{"doc_id": "doc1", "title": "战斗结算规则", "path": "战斗组/张三/战斗结算规则.md", "group": "战斗组", "owner": "张三", "excerpts": [{"line": 1, "text": "先计算增伤"}]}]

    FakeWiki.index = SimpleNamespace(features=[{"group": "战斗组"}, {"group": "系统组"}])
    ai = SimpleNamespace(models=[{"model": "test-model"}], timeout=20, pi_embedding=None, pi_system_prompt=None,
                         pi_subagents=object(), pi_settings={})
    res = qa.answer_with_agent("结算规则", ai, [], FakeWiki(), group_hint="战斗组")
    assert res["ok"] and prefetch_hints == ["战斗组"]
    assert seen_calls[0][1] == "战斗组" and "来源线索：当前提问来自「战斗组」关联问答群" in seen_calls[0][0]
    assert "现有分组：" in seen_calls[0][0]





