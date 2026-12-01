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
