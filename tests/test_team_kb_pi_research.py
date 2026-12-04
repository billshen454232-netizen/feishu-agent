import json
import shutil
import sys
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Event, Thread

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "team_kb"
sys.path.insert(0, str(TOOLS))

import cards
import qa
from pi_research import ResearchPool


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
@pytest.mark.parametrize("decision_reason", [None, "independent_checks", "fixture-private-reason"])
def test_main_pi_delegates_to_distinct_apis_in_parallel_and_cites_their_evidence(tmp_path, caplog, decision_reason):
    caplog.set_level("INFO", logger="pi_qa")
    both_started = Barrier(2, timeout=8)
    doc_ids = {"a": "a" * 32, "b": "b" * 32}
    counts = Counter()
    delegated = {}
    keys = {"main": "key-main", "a": "key-a", "b": "key-b"}

    class Wiki:
        def call(self, name, args):
            assert name == "read_wiki_doc"
            return {"document": {"doc_id": args["doc_id"], "path": f"{args['doc_id']}.md", "title": "规则原文"},
                    "text": "原文条件"}

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            endpoint = self.path.split("/")[1]
            assert self.headers["Authorization"] == f"Bearer {keys[endpoint]}"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            counts[endpoint] += 1
            if counts[endpoint] == 1:
                if endpoint == "main":
                    name = "delegate_wiki_research"
                    schema = next(tool["function"]["parameters"] for tool in request["tools"]
                                  if tool["function"]["name"] == name)
                    assert ("decision_reason" in schema["properties"]) == (decision_reason is not None)
                    assert "decision_reason" not in schema.get("required", [])
                    args = {"tasks": ["查规则原文", "核对适用版本"]}
                    if decision_reason is not None:
                        args["decision_reason"] = decision_reason
                else:
                    # Both endpoints must receive the first request before either can answer.
                    both_started.wait()
                    user = next(message for message in request["messages"] if message["role"] == "user")
                    delegated[endpoint] = json.loads(user["content"])["question"]
                    tool_names = {tool["function"]["name"] for tool in request["tools"]}
                    assert {"read_wiki_doc", "search_wiki"} <= tool_names
                    assert not {"delegate_wiki_research", "save_memory"} & tool_names
                    name, args = "read_wiki_doc", {"doc_id": doc_ids[endpoint]}
                delta = {"tool_calls": [{"index": 0, "id": f"call-{endpoint}", "type": "function",
                                         "function": {"name": name, "arguments": json.dumps(args)}}]}
                reason = "tool_calls"
            else:
                tool_result = next(message for message in request["messages"] if message["role"] == "tool")
                if endpoint == "main":
                    reports = json.loads(tool_result["content"])["reports"]
                    assert [report["status"] for report in reports] == ["answered", "answered"]
                    assert {report["model"] for report in reports} == {"child-a", "child-b"}
                    assert all(len(report["sources"]) == 1 for report in reports)
                    delta = {"content": f"分支证据已汇总 [wiki:{doc_ids['a']}] [wiki:{doc_ids['b']}] [wiki:{'f' * 32}]"}
                else:
                    delta = {"content": f"原文条件 [wiki:{doc_ids[endpoint]}] [wiki:{'f' * 32}]"}
                reason = "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for content, stop in ((dict(role="assistant", **delta), None), ({}, reason)):
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": request["model"],
                         "choices": [{"index": 0, "delta": content, "finish_reason": stop}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        config = tmp_path / "team-kb.ai.json"
        models = {name: {"model": f"child-{name}" if name != "main" else name,
                         "base_url": f"{base}/{name}", "api_key": key} for name, key in keys.items()}
        config.write_text(json.dumps({"models": [models["main"]], "wiki_engine": "pi", "timeout_seconds": 45,
                                      "pi": {"trace_retrieval_decisions": decision_reason is not None,
                                             "subagents": {"models": [models["a"], models["b"]]}}}), encoding="utf-8")
        ai = cards.CardAI.from_file(str(config))
        try:
            answer = qa.answer_with_agent("请分别查证两条规则", ai, [], Wiki(), question_id="om_trace_fixture")
        finally:
            ai.pi_subagents.close()
            server.shutdown()
            thread.join()
    assert answer["ok"], answer
    assert answer["text"].strip() == "分支证据已汇总"
    assert [item["path"] for item in answer["sources"]] == [f"{doc_ids['a']}.md", f"{doc_ids['b']}.md"]
    assert set(delegated.values()) == {"查规则原文", "核对适用版本"}
    assert dict(counts) == {"main": 2, "a": 2, "b": 2}
    trace = [record.getMessage() for record in caplog.records if "Pi retrieval_trace" in record.getMessage()]
    if decision_reason is None:
        assert trace == []
    else:
        assert any("question_id=om_trace_fixture stage=request delegate_available=True" in line for line in trace)
        assert any("stage=model_payload round=1 delegate_listed=True tools_disabled=False" in line for line in trace)
        assert any("stage=model_end" in line and "'round': 1" in line and "'delegate_requested': True" in line
                   for line in trace)
        expected = "independent_checks" if decision_reason == "independent_checks" else "unreported"
        assert any(f"stage=choice round=1 tool=delegate_wiki_research blocked=False reason={expected}" in line
                   for line in trace)
    for value in ("请分别查证两条规则", "查规则原文", "原文条件", "fixture-private-reason", *keys.values()):
        assert value not in caplog.text


def test_delegation_timeout_returns_completed_reports_without_waiting_for_stalled_task():
    model = {"model": "fixture", "base_url": "http://127.0.0.1", "api_key": "dummy"}
    pool = ResearchPool.from_config({"models": [model], "max_parallel": 2, "timeout_seconds": 0.5})
    release = Event()

    def research(models, budget, task):
        if task == "较慢任务":
            release.wait(5)
        return {"findings": task}

    try:
        result = pool.delegate(["较快任务", "较慢任务"], 10000, research)
        assert result["reports"] == [
            {"task_index": 1, "status": "answered", "findings": "较快任务"},
            {"task_index": 2, "status": "timeout"},
        ]
        assert not release.is_set()
    finally:
        release.set()
        pool.close()


def test_delegate_returns_completed_research_when_another_task_fails():
    config = {"models": [{"model": "fixture", "base_url": "http://127.0.0.1", "api_key": "dummy"}],
              "max_parallel": 2, "timeout_seconds": 1}
    pool = ResearchPool.from_config(config)

    def research(models, budget, task):
        assert 0 < budget <= 1
        if task == "失败":
            raise cards.CardError("fixture")
        return {"findings": task}

    try:
        assert pool.delegate(["成功", "失败"], 10000, research)["reports"] == [
            {"task_index": 1, "status": "answered", "findings": "成功"},
            {"task_index": 2, "status": "failed"},
        ]
    finally:
        pool.close()


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
def test_group_scoped_delegation_injects_group_uses_fallback_and_reuses_pool(tmp_path):
    doc_id = "c" * 32
    seen_wiki_args = []
    seen_models = []

    class Wiki:
        index = type("Idx", (), {"features": [{"group": "战斗组"}, {"group": "赛季组"}]})()

        def call(self, name, args):
            seen_wiki_args.append((name, dict(args)))
            return {"results": [{"doc_id": doc_id, "path": "战斗组/甲.md", "title": "战斗规则",
                                 "group": "战斗组", "owner": "甲", "line": 1, "snippet": "命中"}],
                    "sources": [{"title": "战斗规则", "group": "战斗组", "owner": "甲", "path": "战斗组/甲.md"}]}

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            endpoint = self.path.split("/")[1]
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_models.append((endpoint, request["model"]))
            if endpoint == "sub1":
                self.send_response(503)
                self.end_headers()
                return
            if endpoint == "main":
                has_tool = any(m["role"] == "tool" for m in request["messages"])
                if not has_tool:
                    delta = {"tool_calls": [{"index": 0, "id": "del-1", "type": "function",
                                             "function": {"name": "delegate_wiki_research",
                                                          "arguments": json.dumps({"tasks": [{"task": "查战斗规则", "group": "战斗组"}]})}}]}
                    reason = "tool_calls"
                else:
                    reports = json.loads(next(m for m in request["messages"] if m["role"] == "tool")["content"])["reports"]
                    assert reports[0]["status"] == "answered" and reports[0]["group"] == "战斗组"
                    assert reports[0]["model"] == "sub-backup"
                    delta, reason = {"content": f"已汇总 [wiki:{doc_id}]"}, "stop"
            else:
                has_tool = any(m["role"] == "tool" for m in request["messages"])
                if not has_tool:
                    delta = {"tool_calls": [{"index": 0, "id": "s-1", "type": "function",
                                             "function": {"name": "search_wiki",
                                                          "arguments": json.dumps({"query": "战斗"})}}]}
                    reason = "tool_calls"
                else:
                    delta, reason = {"content": f"战斗组证据 [wiki:{doc_id}]"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, stop in ((dict(role="assistant", **delta), None), ({}, reason)):
                chunk = {"id": "f", "object": "chat.completion.chunk", "created": 0, "model": request["model"],
                         "choices": [{"index": 0, "delta": payload, "finish_reason": stop}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        config = tmp_path / "team-kb.ai.json"
        config.write_text(json.dumps({
            "models": [{"model": "main", "base_url": f"{base}/main", "api_key": "k"}],
            "wiki_engine": "pi",
            "timeout_seconds": 30,
            "pi": {"subagents": {
                "max_tool_calls": 2,
                "models": [
                    {"model": "sub-primary", "base_url": f"{base}/sub1", "api_key": "k"},
                    {"model": "sub-backup", "base_url": f"{base}/sub2", "api_key": "k"},
                ],
            }},
        }), encoding="utf-8")
        ai = cards.CardAI.from_file(str(config))
        try:
            answer = qa.answer_with_agent("战斗规则是什么", ai, [], Wiki())
        finally:
            ai.pi_subagents.close()
            server.shutdown()
            thread.join()

    assert answer["ok"] and answer["text"].strip() == "已汇总"
    assert ("search_wiki", {"query": "战斗", "group": "战斗组"}) in seen_wiki_args
    assert ("sub1", "sub-primary") in seen_models and ("sub2", "sub-backup") in seen_models
