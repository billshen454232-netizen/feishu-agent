import json
import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "team_kb"))
import normalize
import pi_cards


def _stored(title="浮桥", scope="S6/W3", note="验证状态：待确认"):
    raw = f"""# {title}

> {scope} 剧本9｜{title}｜负责人｜测试记录

来源：来源7（本组 1 条）

| 模块 | 前置条件 | 预期结果 | 实际结果 | 原始记录 |
|---|---|---|---|---|
| {title} | 只有军令≥3 | 允许进入 |  | 来源7；{note}；token: fixtureSensitiveValue |
"""
    return normalize.normalize(raw, title_fallback=title, group="赛季组", owner="负责人",
                               extra_meta={"uploaded_by": "private-uploader"})[0]


def _card(title="浮桥"):
    return f"""功能名：{title}
一句话：覆盖剧本9的条件检查。
简介：条件为军令≥3，预期允许进入。实际状态待确认。
测试关注点：
- 军令≥3
关键词：剧本9、军令
典型问题：
- 进入条件是什么？
"""


def _entry(tool, doc_id, title="浮桥"):
    rows = tool("read_wiki_doc", {"doc_id": doc_id})["lines"]
    row = next(row for row in rows if "只有军令≥3" in row["text"])
    return {"card": _card(title), "sources": [{"doc_id": doc_id, "line": row["line"], "quote": "只有军令≥3"}]}


def test_catalog_and_reads_are_scoped_masked_and_paginated():
    tools = pi_cards.BatchTools([("a", _stored()), ("b", _stored(scope="S7/W4"))])
    first = tools("list_wiki_docs", {"group": "赛季组", "limit": 1})
    assert first["total"] == 2 and first["next_offset"] == 1
    assert first["docs"][0]["doc_id"] == "a"
    assert tools("list_wiki_docs", {"query": "s7/w4"})["docs"][0]["doc_id"] == "b"
    start = next(s["start_line"] for s in first["docs"][0]["sections"] if s["title"] == "用例表")
    result = tools("read_wiki_doc", {"doc_id": "a", "start_line": start, "limit": 2})
    assert result["next_start_line"] == start + 2
    row = tools("read_wiki_doc", {"doc_id": "a", "start_line": start + 2})["lines"][0]
    assert row["line"] == start + 2
    assert "附加:原始记录" in result["lines"][0]["text"]
    assert "验证状态：待确认" in row["text"]
    assert "fixtureSensitiveValue" not in row["text"] and "***" in row["text"]
    assert "private-uploader" not in json.dumps(tools("read_wiki_doc", {"doc_id": "a"}))
    assert "error" in tools("read_wiki_doc", {"doc_id": "../a"})
    assert "error" in tools("read_wiki_doc", {"doc_id": "a", "start_line": True})
    found = tools("search_wiki", {"query": "只有军令", "limit": 1})["results"][0]
    assert found["doc_id"] == "a" and "只有军令≥3" in found["snippet"]
    assert tools("search_wiki", {"query": "不存在的规则"})["results"] == []


def test_one_session_validates_cards_independently_and_rejects_cross_doc_sources():
    invocations = []

    def agent(models, timeout, system, question, tool, *, tool_names, settings):
        invocations.append((models, timeout, settings))
        assert tool_names == (*pi_cards.TOOL_NAMES, "submit_import_card")
        assert "前置条件" in system and "不能写成已通过" in system and "6 份" in question
        assert tool("list_wiki_docs", {})["total"] == 6
        good = _entry(tool, "a")
        crossed = _entry(tool, "b")
        crossed["sources"].append(good["sources"][0])
        unread = {"card": _card(), "sources": [{**good["sources"][0], "doc_id": "c"}]}
        wrong_title = _entry(tool, "d", title="别的功能")
        wrong_quote = _entry(tool, "e")
        wrong_quote["sources"][0]["quote"] = "只有军令≥5"
        response = {"a": good, "b": crossed, "c": unread, "d": wrong_title, "e": wrong_quote, "invented": good}
        return json.dumps(response), "fixture"

    models = [{"model": "fixture"}]
    settings = {"max_tool_calls": 10}
    result = pi_cards.generate_batch(models, 90, [(doc_id, _stored()) for doc_id in "abcdef"],
                                    settings=settings, runner=agent)
    assert invocations == [(models, 90, {**settings, "reserve_tokens": 7200})]
    assert result.cards == {"a": _card()} and result.model == "fixture"
    assert result.sources["a"][0]["quote"] == "只有军令≥3"
    assert result.rejected == {"b": "invalid_sources", "c": "invalid_sources", "d": "invalid_card",
                               "e": "invalid_sources", "f": "missing_card"}
    assert result.unexpected_count == 1


def test_evidence_id_resolves_exact_text_only_for_its_document():
    def agent(_models, _timeout, _system, _question, tool, **_kwargs):
        row = tool("search_wiki", {"query": "只有军令", "limit": 1})["results"][0]
        correct = {"evidence_id": row["evidence_id"]}
        assert row["evidence_id"].startswith("e") and row["doc_id"] == "a"
        return json.dumps({
            "a": {"card": _card(), "sources": [correct]},
            "b": {"card": _card(), "sources": [correct]},
            "c": {"card": _card(), "sources": [{"evidence_id": "e-unknown"}]},
        }), "fixture"

    result = pi_cards.generate_batch([], 90, [(doc_id, _stored()) for doc_id in "abc"], runner=agent)
    assert list(result.cards) == ["a"]
    assert "只有军令≥3" in result.sources["a"][0]["quote"]
    assert result.rejected == {"b": "invalid_sources", "c": "invalid_sources"}


def test_reviewed_background_and_earlier_evidence_respect_group_and_version():
    from pi_context import import_background_from_config

    approved = import_background_from_config([
        {"group": "赛季组", "scope": "S6/W3 剧本9", "source": "复核记录", "text": "适配版本术语"},
        {"group": "赛季组", "scope": "S7/W4 剧本9", "source": "复核记录", "text": "其他赛季术语"},
        {"group": "战斗组", "scope": "*", "source": "复核记录", "text": "其他组术语"},
        {"group": "赛季组", "scope": "*", "source": "术语表", "text": "通用术语"},
    ])
    previous = _stored("旧用例")
    row = _entry(pi_cards.BatchTools([("old", previous)]), "old", "旧用例")["sources"][0]
    context = pi_cards.ImportContext(approved)
    context.remember("old", previous, [row, {**row, "quote": "伪造事实"}])
    context.remember("other", _stored(scope="S7/W4"), [{**row, "doc_id": "other"}])

    def agent(_models, _timeout, _system, _question, tool, *, tool_names, **_kwargs):
        assert "recall_import_context" in tool_names
        recalled = tool("recall_import_context", {"doc_id": "new"})
        assert [item["text"] for item in recalled["approved_background"]] == ["适配版本术语", "通用术语"]
        assert [item["doc_id"] for item in recalled["earlier_excerpts"]] == ["old"]
        assert tool("recall_import_context", {"doc_id": "old"})["error"]
        return json.dumps({"new": {"card": _card(), "sources": [row]}}), "fixture"

    result = pi_cards.generate_batch([], 90, [("new", _stored())], runner=agent, context=context)
    assert result.rejected == {"new": "invalid_sources"}


def test_tool_submission_can_correct_a_citation_and_keeps_accepted_cards_on_timeout():
    def agent(_models, _timeout, _system, _question, tool, **_kwargs):
        args = {"doc_id": "a", "card": _card(), "evidence_ids": ["unread"]}
        assert tool("submit_import_card", args)["error"] == "invalid_sources"
        page = tool("read_wiki_doc", {"doc_id": "a"})
        number = next(row["evidence_id"] for row in page["lines"] if "只有军令≥3" in row["text"])
        accepted = tool("submit_import_card", {**args, "evidence_ids": [number]})
        assert accepted == {"doc_id": "a", "accepted": True, "complete": False}
        raise pi_cards.cards.CardError("timeout")

    result = pi_cards.generate_batch([], 90, [(key, _stored()) for key in ("a", "b")], runner=agent)
    assert result.cards == {"a": _card()}
    assert result.rejected == {"b": "generation_interrupted"}


@pytest.mark.skipif(
    not shutil.which("node") or not (Path(pi_cards.__file__).parent / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
def test_pi_sdk_finishes_when_all_cards_have_been_submitted():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            if len(requests) == 1:
                name, arguments = "read_wiki_doc", {"doc_id": "a"}
            else:
                tool_data = json.loads(next(message["content"] for message in reversed(request["messages"])
                                            if message["role"] == "tool"))
                row = next(item for item in tool_data["lines"] if "只有军令≥3" in item["text"])
                name = "submit_import_card"
                arguments = {"doc_id": "a", "card": _card(), "evidence_ids": [row["evidence_id"]]}
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"call-{len(requests)}",
                     "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for content, finish in ((delta, None), ({}, "tool_calls")):
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                         "choices": [{"index": 0, "delta": content, "finish_reason": finish}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as endpoint:
        worker = Thread(target=endpoint.serve_forever)
        worker.start()
        try:
            models = [{"model": "fixture", "base_url": f"http://127.0.0.1:{endpoint.server_port}/v1", "api_key": "fixture"}]
            result = pi_cards.generate_batch(models, 30, [("a", _stored())])
        finally:
            endpoint.shutdown()
            worker.join()
    assert result.cards == {"a": _card()} and not result.rejected
    assert result.model == "fixture" and len(requests) == 2


def test_duplicate_keys_do_not_overwrite_or_reject_other_cards():
    def agent(_models, _timeout, _system, _question, tool, **_kwargs):
        a = json.dumps(_entry(tool, "a"))
        b = json.dumps(_entry(tool, "b"))
        return '{"a":' + a + ', "b":' + b + ', "a":{}}', "fixture"

    result = pi_cards.generate_batch([], 90, [(doc_id, _stored()) for doc_id in "ab"], runner=agent)
    assert result.cards == {"b": _card()}
    assert result.rejected == {"a": "invalid_entry"}


@pytest.mark.parametrize("answer", ["{", "[]", "null"])
def test_unusable_answer_reports_each_requested_id(answer):
    result = pi_cards.generate_batch([], 90, [("a", _stored())], runner=lambda *_args, **_kw: (answer, "fixture"))
    assert not result.cards and not result.sources
    assert result.rejected == {"a": "invalid_json"}


def _comparison_fixture(tmp_path):
    root = tmp_path / "data"
    import_id = "a" * 32
    stage = root / "inbox" / "_imports" / import_id
    stage.mkdir(parents=True)
    rels = [f"赛季组/负责人/功能{i}.md" for i in range(78)]
    manifest = stage / "state.json"
    manifest.write_text(json.dumps({"status": "done", "ready": 78, "parts": [{"path": rel} for rel in rels]}),
                        encoding="utf-8")
    for index in (50, 61, 74):
        title = f"功能{index}"
        stored = _stored(title)
        old = f"旧卡 {index}；token: oldSensitiveValue"
        (stage / f"{index}.md").write_text(stored, encoding="utf-8")
        if index == 61:
            for area, value in (("cases", stored.replace("private-uploader", "another-uploader")), ("cards", old)):
                path = root / area / rels[index]
                path.parent.mkdir(parents=True)
                path.write_text(value, encoding="utf-8")
        else:
            (stage / f"{index}.card.md").write_text(old, encoding="utf-8")
    config = root / "ai.json"
    config.write_text(json.dumps({"models": [{"model": "fixture", "base_url": "https://example.invalid/v1",
                                             "api_key": "config-only"}], "timeout_seconds": 75,
                                  "pi": {"reserve_tokens": 4096}}), encoding="utf-8")
    return root, stage, config, rels


def test_comparison_cli_uses_zero_based_staged_batch_and_writes_masked_report(tmp_path, capsys):
    root, stage, config, _ = _comparison_fixture(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    calls = []

    def agent(models, timeout, system, question, tool, *, tool_names, settings):
        assert timeout == 75 and models[0]["model"] == "fixture" and settings["reserve_tokens"] == 4096
        docs = tool("list_wiki_docs", {})["docs"]
        calls.append([doc["doc_id"] for doc in docs])
        response = {doc["doc_id"]: _entry(tool, doc["doc_id"], doc["title"]) for doc in docs if doc["doc_id"] != "74"}
        return json.dumps(response), "fixture"

    output = tmp_path / "comparison"
    pi_cards.main(["--root", str(root), "--ai-config", str(config), "--indices", "50,61,74",
                   "--output", str(output), "--batch-size", "2"], runner=agent)
    report = output / "comparison.json"
    assert capsys.readouterr().out.strip() == str(report)
    assert calls == [["50", "61"], ["74"]]
    text = report.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["import_id"] == stage.name
    assert [row["index"] for row in data["comparisons"]] == [50, 61, 74]
    assert data["comparisons"][1]["existing_card"].startswith("旧卡 61")
    assert data["comparisons"][1]["pi_card"] == _card("功能61")
    assert data["comparisons"][2]["rejection"] == "missing_card"
    assert data["comparisons"][2]["pi_card"] is None
    assert "oldSensitiveValue" not in text and "config-only" not in text and "***" in text
    assert before == {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_comparison_will_not_pair_a_reused_card_with_a_different_case_version(tmp_path):
    root, stage, config, rels = _comparison_fixture(tmp_path)
    (root / "cases" / rels[61]).write_text("# 已改动的发布文档", encoding="utf-8")
    output = tmp_path / "comparison"
    with pytest.raises(ValueError, match="版本不同"):
        pi_cards.compare_import(root, config, [61], output, import_state=stage / "state.json",
                                runner=lambda *_args, **_kw: pytest.fail("should not invoke Agent"))
    assert not output.exists()
    with pytest.raises(ValueError, match="输出目录"):
        pi_cards.compare_import(root, config, [50], root / "cards" / "comparison")
