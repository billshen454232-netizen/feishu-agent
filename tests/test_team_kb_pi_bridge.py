"""Optional real-SDK test; run npm ci in tools/team_kb/pi first."""
import json
import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
@pytest.mark.parametrize("extra_calls", [0, 1])
def test_pi_answers_after_search_budget(monkeypatch, extra_calls):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    requests = []
    searches = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            index = len(requests)
            if index <= pi_qa.MAX_SEARCHES:
                calls = [dict(index=i, id=f"call_{index}_{i}", type="function",
                              function=dict(name="search_wiki", arguments=json.dumps({"query": f"{index}-{i}"})))
                         for i in range(1 + (extra_calls if index == pi_qa.MAX_SEARCHES else 0))]
                delta, finish = {"tool_calls": calls}, "tool_calls"
            else:
                delta, finish = {"content": "已核实部分资料，但没有完整名单。"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [(dict(role="assistant", **delta), None), ({}, finish)]:
                chunk = dict(id=f"reply-{index}", object="chat.completion.chunk", created=0,
                             model="fixture", choices=[dict(index=0, delta=payload, finish_reason=reason)])
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    def search(query):
        searches.append(query)
        return "仅有零散剧本测试记录。"

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            text, model, queries = pi_qa.answer([
                {"model": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "fixture"}
            ], 15, "Wiki 自定义提示词", "列出所有剧本的名字", "", search)
        finally:
            server.shutdown()
            thread.join()

    assert text == "已核实部分资料，但没有完整名单。" and model == "fixture"
    assert len(searches) == pi_qa.MAX_SEARCHES and queries == searches
    assert len(requests) == pi_qa.MAX_SEARCHES + 1
    assert requests[-1]["tool_choice"] == "none"
    assert any(m["role"] == "tool" and "零散剧本" in m["content"] for m in requests[-1]["messages"])
    assert "Wiki 自定义提示词" in requests[0]["messages"][0]["content"]


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
@pytest.mark.parametrize("long_result", [False, True])
def test_scoped_agent_compacts_then_reads_document_without_forced_search(monkeypatch, caplog, long_result):
    caplog.set_level("INFO", logger="pi_qa")
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    requests, calls = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(requests) == 1 or (long_result and len(requests) == 2):
                page_args = {"doc_id": "a"}
                if len(requests) == 2:
                    page_args["max_chars"] = 200
                delta = {"tool_calls": [{"index": 0, "id": f"read-{len(requests)}", "type": "function",
                                       "function": {"name": "read_wiki_doc", "arguments": json.dumps(page_args)}}]}
                finish = "tool_calls"
            else:
                delta, finish = {"content": "查阅原文得出答案。"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {"id": "answer", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                         "choices": [{"index": 0, "delta": payload, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    def tool(name, args):
        calls.append((name, args))
        if name == "compact_history":
            return {"summary": "压缩后的术语", "turns": [{"question": "最近的问题", "answer": "最近的答案"}]}
        if long_result and "max_chars" not in args:
            return {"text": "原" * 6000}
        return {"text": "测试原稿"}

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = pi_qa.run_agent([
                {"model": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "fixture"}
            ], 15, "Wiki 提示词", "请解释那个术语", tool,
                tool_names=("read_wiki_doc", "get_context_usage"),
                history={"turns": [{"question": "早期" * 500, "answer": "长段落" * 500}] * 5},
                settings={"context_window": 8192, "reserve_tokens": 1024})
        finally:
            server.shutdown()
            thread.join()

    assert result == ("查阅原文得出答案。", "fixture")
    expected = [("compact_history", {"keep": 4}), ("read_wiki_doc", {"doc_id": "a"})]
    if long_result:
        expected.append(("read_wiki_doc", {"doc_id": "a", "max_chars": 200}))
        limited = next(message for message in requests[1]["messages"] if message["role"] == "tool")
        assert "原" * 6000 not in limited["content"]
        assert any(call["id"] == limited["tool_call_id"] for message in requests[1]["messages"]
                   for call in message.get("tool_calls", []))
    assert calls == expected
    assert "Pi model_http" in caplog.text and "'status': 200" in caplog.text
    assert "Pi model_first_chunk" in caplog.text
    assert "测试原稿" not in caplog.text
    assert any("压缩后的术语" in message.get("content", "") for message in requests[0]["messages"])
    assert any(message["role"] == "tool" and "测试原稿" in message["content"]
               for message in requests[-1]["messages"])


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
def test_pi_fallback_can_answer_with_evidence_after_tool_budget(monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    caplog.set_level("INFO", logger="pi_qa")
    requests, calls = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            if len(requests) == 1:
                delta = {"tool_calls": [
                    {"index": index, "id": f"read-{index}", "type": "function", "function": {
                        "name": "read_wiki_doc", "arguments": json.dumps({"doc_id": doc_id})}}
                    for index, doc_id in enumerate(("a", "b"))
                ]}
                finish = "tool_calls"
            elif request["model"] == "primary":
                delta, finish = {"content": "片段"}, "length"
            else:
                delta, finish = {"content": "备用模型完成作答"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for content, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": request["model"],
                         "choices": [{"index": 0, "delta": content, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as service:
        worker = Thread(target=service.serve_forever)
        worker.start()
        try:
            endpoint = f"http://127.0.0.1:{service.server_port}/v1"
            result = pi_qa.run_agent([{"model": model, "base_url": endpoint, "api_key": "fixture"}
                                      for model in ("primary", "backup")], 15, "Wiki", "问题",
                                     lambda name, args: calls.append(args["doc_id"]) or {"text": "已读取原文证据"},
                                     tool_names=("read_wiki_doc",), settings={"max_tool_calls": 1},
                                     retrieval_trace_id="om_budget_fixture")
        finally:
            service.shutdown()
            worker.join()

    assert result == ("备用模型完成作答", "backup")
    assert calls == ["a"]
    assert requests[-1]["tool_choice"] == "none"
    assert any("已读取原文证据" in (message.get("content") or "") for message in requests[-1]["messages"])
    assert "stage=choice round=1 tool=read_wiki_doc blocked=True reason=unreported" in caplog.text
    assert "stage=model_payload round=1 delegate_listed=False tools_disabled=True" in caplog.text


@pytest.mark.skipif(not shutil.which("node"), reason="Node not installed")
def test_pi_watchdog_reports_process_timeout(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    entry = tmp_path / "unresponsive.mjs"
    entry.write_text("setInterval(() => {}, 1000);", encoding="utf-8")
    monkeypatch.setattr(pi_qa, "WATCHDOG_GRACE_SECONDS", 0)

    def exchange(child):
        assert child.stdout.readline() == ""
        raise pi_qa.CardError("Pi 问答进程未返回有效结果")

    with pytest.raises(pi_qa.CardError, match="外层终止子进程"):
        pi_qa._invoke(entry, 1.0, exchange)


def test_context_storage_keeps_raw_turns_and_isolates_scope(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_context

    first = pi_context.SessionStore(tmp_path / "context.db", "topic-a")
    other = pi_context.SessionStore(first.path, "topic-b")
    for index in range(50):
        first.append(str(index), f"问{index}", f"答{index}")
    compact = first.compact(2)
    assert "答47" in compact["summary"]
    assert [turn["answer"] for turn in compact["turns"]] == ["答48", "答49"]
    with pi_context.closing(first.connect()) as db:
        assert db.execute("SELECT count(*) FROM wiki_turns").fetchone()[0] == 50
        assert db.execute("SELECT count(*) FROM wiki_turn_extracts").fetchone()[0] == 48
    assert first.recall("答0")["items"][0]["source_question"] == "0"
    first.remember("讨论范围是国服", "0")
    assert first.recall("国服")["items"] and other.recall("国服")["items"] == []
    assert other.history()["turns"] == []


def test_memory_uses_same_embedding_identity_and_scope(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_context

    class Embedder:
        identity = "fixture-vectors"

        def embed(self, texts):
            return [[0, 1] if "海外" in text else [1, 0] for text in texts]

    path = tmp_path / "context.db"
    scope = pi_context.SessionStore(path, "topic-a", Embedder())
    assert scope.remember("这个话题只考虑国服", "om_source")["vectorized"]
    assert scope.recall("国内环境")["items"] == [
        {"text": "这个话题只考虑国服", "source_question": "om_source"},
    ]
    assert scope.recall("海外") == {"items": []}
    assert pi_context.SessionStore(path, "topic-b", Embedder()).recall("国服") == {"items": []}


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
def test_parallel_tool_execution_runs_same_turn_tools_concurrently(monkeypatch):
    from threading import Barrier

    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    entered = Barrier(2, timeout=5)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(requests) == 1:
                delta = {"tool_calls": [
                    {"index": i, "id": f"call_{i}", "type": "function",
                     "function": {"name": "search_wiki", "arguments": json.dumps({"query": f"q{i}"})}}
                    for i in range(2)
                ]}
                finish = "tool_calls"
            else:
                delta, finish = {"content": "并发工具已完成"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {"id": "p", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                         "choices": [{"index": 0, "delta": payload, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    def tool(name, args):
        entered.wait()
        return {"ok": True, "query": args["query"]}

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            text, model = pi_qa.run_agent([
                {"model": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "fixture"}
            ], 15, "Wiki", "并发查证", tool, tool_names=("search_wiki",))
        finally:
            server.shutdown()
            thread.join()

    assert (text, model) == ("并发工具已完成", "fixture")
    tool_msgs = [m for m in requests[1]["messages"] if m["role"] == "tool"]
    assert [json.loads(m["content"])["query"] for m in tool_msgs] == ["q0", "q1"]


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
@pytest.mark.parametrize(("hybrid", "batches", "reminders", "settings", "wiki_qa", "final_round"), [
    (True, [["repeat"], ["repeat"], ["repeat"], ["new"]], [4, 5], {}, True, None),
    (False, [["a"], ["b"], ["c"], ["d"]], [5], {}, True, None),
    (True, [["read"] * 3, ["read"] * 2], [3], {}, True, None),
    (True, [["repeat"], ["repeat"], ["repeat", "new"]], [], {}, True, None),
    (False, [["repeat"]] * 15, list(range(4, 13)), {}, True, 13),
    (False, [["repeat"]] * 5, [], {"max_wiki_retrieval_rounds": 1}, True, 2),
    (False, [["repeat"]] * 5, [], {"max_wiki_retrieval_rounds": 1}, False, None),
])
def test_wiki_qa_hybrid_prompt_and_soft_convergence(monkeypatch, hybrid, batches, reminders, settings, wiki_qa, final_round):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            round_idx = len(requests) - 1
            if round_idx < len(batches) and requests[-1].get("tools"):
                calls = []
                for i, doc in enumerate(batches[round_idx]):
                    name, args = (("read_wiki_doc", {"doc_id": f"doc-{i}"}) if doc == "read"
                                  else ("search_wiki", {"query": doc}))
                    calls.append({"index": i, "id": f"call_{round_idx}_{i}", "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}})
                delta, finish = {"tool_calls": calls}, "tool_calls"
            else:
                delta, finish = {"content": "证据核实完成"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {"id": "p", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                         "choices": [{"index": 0, "delta": payload, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    calls = []

    def tool(name, args):
        calls.append(name)
        if name == "search_wiki":
            return {"results": [{"doc_id": args["query"]}]}
        return {"document": {"doc_id": args["doc_id"]}, "text": "原文"}

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = pi_qa.run_agent([
                {"model": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "fixture"}
            ], 90, "Wiki", "查证", tool, hybrid_search=hybrid, settings=settings,
                tool_names=("search_wiki", "semantic_search_wiki", "read_wiki_doc") +
                (("get_task_time",) if wiki_qa else ()))
        finally:
            server.shutdown()
            thread.join()

    assert result == ("证据核实完成", "fixture")
    assert len(requests) == (final_round or len(batches) + 1)
    assert len(calls) == sum(map(len, batches[:len(requests) - 1]))
    actual_reminders = []
    for round_number, request in enumerate(requests, 1):
        tools = {tool["function"]["name"]: tool["function"] for tool in request.get("tools", [])}
        user = next(message["content"] for message in request["messages"] if message["role"] == "user")
        timing = json.loads(user)["task_timing"]
        assert timing["answer_reserve_ms"] == (18000 if wiki_qa else 15000)
        if round_number == final_round:
            assert not tools and timing["phase"] == "answer"
            assert "最终答案" in timing["notice"]
            assert any(message["role"] == "tool" for message in request["messages"])
            continue
        assert ("semantic_search_wiki" in tools) is not hybrid
        system = next(message["content"] for message in request["messages"] if message["role"] == "system")
        assert ("融合关键词、向量语义和本地重排" in system) is hybrid
        assert ("同一轮内并行" in tools["read_wiki_doc"]["description"]) is wiki_qa
        assert ("2-3 轮检索" in system and "Wiki 未记载该规则" in system) is wiki_qa
        notice = timing["notice"]
        if "收敛提醒" in notice:
            assert notice.count("收敛提醒") == 1 and notice.startswith("倒计时")
            assert request.get("tool_choice") != "none"
            actual_reminders.append(round_number)
    assert actual_reminders == reminders


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
def test_pi_agent_fails_over_when_primary_model_stalls(monkeypatch):
    import time

    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    seen_models = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_models.append(req["model"])
            if req["model"] == "stalling-primary":
                time.sleep(5.0)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [({"role": "assistant", "content": "备用模型已接管"}, None), ({}, "stop")]:
                chunk = {"id": "p", "object": "chat.completion.chunk", "created": 0, "model": "fast-backup",
                         "choices": [{"index": 0, "delta": payload, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            text, model = pi_qa.run_agent(
                [
                    {"model": "stalling-primary", "base_url": endpoint, "api_key": "fixture"},
                    {"model": "fast-backup", "base_url": endpoint, "api_key": "fixture"},
                ],
                4.0,
                "Wiki",
                "主模型卡死时是否自动切换",
                lambda name, args: {"ok": True},
                tool_names=("search_wiki",),
            )
        finally:
            server.shutdown()
            thread.join()

    assert (text, model) == ("备用模型已接管", "fast-backup")
    assert seen_models == ["stalling-primary", "fast-backup"]


@pytest.mark.skipif(
    not shutil.which("node") or not (TOOLS / "pi/node_modules/@earendil-works/pi-agent-core").is_dir(),
    reason="Pi Node dependencies not installed",
)
@pytest.mark.parametrize('settings, fold_second_round', [({}, False), ({'tool_history_chars': 150}, True)])
def test_agent_folds_earlier_tool_results_to_index_and_rejects_raw_dsml_markup(monkeypatch, settings, fold_second_round):
    monkeypatch.syspath_prepend(str(TOOLS))
    import pi_qa

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(req)
            idx = len(requests)
            if idx == 1:
                delta = {"tool_calls": [{"index": 0, "id": "r1", "type": "function",
                                         "function": {"name": "read_wiki_doc", "arguments": json.dumps({"doc_id": "a" * 32})}}]}
                finish = "tool_calls"
            elif idx == 2:
                delta = {"content": "已核对第一轮规则，继续查第二份。", "tool_calls": [
                    {"index": 0, "id": "r2", "type": "function",
                     "function": {"name": "read_wiki_doc", "arguments": json.dumps({"doc_id": "b" * 32})}}]}
                finish = "tool_calls"
            elif idx == 3:
                delta = {"tool_calls": [{"index": 0, "id": "r3", "type": "function",
                                         "function": {"name": "read_evidence", "arguments": '{"evidence_id":"EV-001"}'}}]}
                finish = "tool_calls"
            elif req["model"] == "primary":
                delta = {"content": "<｜DSML｜calls>\n<｜DSML｜invoke name=\"read_wiki_doc\">\n</｜DSML｜calls>"}
                finish = "stop"
            else:
                delta = {"content": "备用模型给出干净回答"}
                finish = "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
                chunk = {"id": f"c-{idx}", "object": "chat.completion.chunk", "created": 0, "model": req["model"],
                         "choices": [{"index": 0, "delta": payload, "finish_reason": reason}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    def tool(name, args):
        if name == 'read_evidence':
            assert args == {'evidence_id': 'EV-001'}
            return {'ok': True, 'evidence_id': 'EV-001', 'content': '缓存复读结果'}
        doc_id = args["doc_id"]
        label = "第一轮超长正文" if doc_id == "a" * 32 else "第二轮最新正文"
        return {
            "document": {"doc_id": doc_id, "title": f"文档-{doc_id[:4]}"},
            "start_line": 1,
            "end_line": 50,
            "text": label + ("细节" * 200),
            "_evidence_index": [{"evidence_id": 'EV-001' if doc_id[0] == 'a' else 'EV-002',
                                 "doc_id": doc_id, "title": f"文档-{doc_id[:4]}", "lines": "L1-L50",
                                 "sections": ['结算'], "match_reason": '按文档行号精读', "preview": '规则摘录'}],
        }

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        t = Thread(target=srv.serve_forever)
        t.start()
        try:
            endpoint = f"http://127.0.0.1:{srv.server_port}/v1"
            timings = []
            text, model = pi_qa.run_agent(
                [{"model": m, "base_url": endpoint, "api_key": "fixture"} for m in ("primary", "backup")],
                15, "Wiki", "测试短上下文折叠", tool, tool_names=("read_wiki_doc", "read_evidence"),
                timings=timings, settings=settings,
            )
        finally:
            srv.shutdown()
            t.join()

    assert (text, model) == ("备用模型给出干净回答", "backup")
    assert len(timings) == 5
    assert [entry['tools'] for entry in timings[:3]] == [['read_wiki_doc'], ['read_wiki_doc'], ['read_evidence']]
    assert timings[-1]["round"] == 1 and timings[-1]["stop"] == "stop" and all(t["ms"] >= 0 for t in timings)
    r2_tools = [m["content"] for m in requests[1]["messages"] if m["role"] == "tool"]
    assert len(r2_tools) == 1 and "第一轮超长正文" in r2_tools[0]
    r3_tools = [m["content"] for m in requests[2]["messages"] if m["role"] == "tool"]
    assert len(r3_tools) == 2 and "第二轮最新正文" in r3_tools[1]
    assert ('"_archived":true' in r3_tools[0]) == fold_second_round
    assert ('第一轮超长正文' in r3_tools[0]) != fold_second_round
    final_messages = requests[3]['messages']
    r4_tools = [m['content'] for m in final_messages if m['role'] == 'tool']
    card = json.loads(r4_tools[0])
    assert card['_archived'] and len(r4_tools[0]) < len(r2_tools[0])
    assert card['index'] == [{'evidence_id': 'EV-001', 'doc_id': 'a' * 32, 'title': '文档-aaaa',
                              'lines': 'L1-L50', 'sections': ['结算'], 'match_reason': '按文档行号精读',
                              'preview': '规则摘录'}]
    assert all(text in card['note'] for text in ('SQLite', 'read_evidence(evidence_id)', 'read_wiki_doc'))
    assert ('第二轮最新正文' in r4_tools[1]) != fold_second_round
    assert '缓存复读结果' in r4_tools[2]
    assert any(m['role'] == 'assistant' and '继续查第二份' in (m.get('content') or '') for m in final_messages)

