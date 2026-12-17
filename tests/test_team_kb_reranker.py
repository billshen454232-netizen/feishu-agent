import io
import json
import logging
import sqlite3
from urllib.error import HTTPError
from urllib.request import ProxyHandler

import pytest

from test_team_kb_wiki_tools import TOOLS, index, publish


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    import reranker
    import wiki_tools
    return reranker, wiki_tools


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_http_request_and_input_order(modules, monkeypatch, host):
    client, _ = modules
    captured = []

    class Opener:
        def open(self, request, timeout):
            assert request.get_method() == "POST"
            assert timeout == 0.5
            captured.append(json.loads(request.data))
            return io.BytesIO(b'{"results":[{"index":1,"relevance_score":0.8},{"index":0,"relevance_score":0.1}]}')

    def build(*handlers):
        assert any(isinstance(handler, ProxyHandler) and handler.proxies == {} for handler in handlers)
        return Opener()

    monkeypatch.setattr(client, "build_opener", build)
    reranker = client.Reranker.from_config({"enabled": True, "url": f"http://{host}:8092/rerank",
                                           "timeout_ms": 500})
    assert reranker.rerank("问题", ["甲", "乙"]) == [0.1, 0.8]
    assert captured == [{"model": client.DEFAULTS["model"], "query": "问题", "documents": ["甲", "乙"]}]


@pytest.mark.parametrize("reply", [
    TimeoutError(), HTTPError("http://localhost", 500, "test", None, None), b"{",
    b'{"results":{}}', b'{"results":[{"index":0,"relevance_score":1}]}',
    b'{"results":[{"index":0,"relevance_score":1},{"index":2,"relevance_score":0}]}',
    b'{"results":[{"index":0,"relevance_score":1},{"index":0,"relevance_score":0}]}',
    b'{"results":[{"index":0,"relevance_score":NaN},{"index":1,"relevance_score":0}]}',
    b'{"results":[{"index":true,"relevance_score":1},{"index":0,"relevance_score":0}]}',
    b'{"results":[{"index":0,"relevance_score":"1"},{"index":1,"relevance_score":0}]}',
])
def test_bad_http_response_falls_back_to_lexical_order(modules, tmp_path, monkeypatch, caplog, reply):
    client, kb = modules

    class Opener:
        def open(self, request, timeout):
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(reply)

    monkeypatch.setattr(client, "build_opener", lambda *handlers: Opener())
    publish(tmp_path, "alpha/strict.md", "alpha beta\n")
    publish(tmp_path, "alpha/loose.md", "beta\n")
    reranker = client.Reranker.from_config({"enabled": True})
    wiki = kb.WikiTools(tmp_path, index(kb), reranker=reranker)
    result = wiki.call("search_wiki", {"query": "alpha beta"})
    assert reranker.rerank("alpha beta", ["one", "two"]) is None
    assert result["ok"] and [row["title"] for row in result["results"]] == ["strict", "loose"]
    assert [row["path"] for row in result["results"]] == [row["path"] for row in result["sources"]]
    assert "Team KB rerank failed" in caplog.text


class Embedding:
    identity = "test-vectors"

    def embed(self, texts):
        return [[1.0, 0.0] if text in ("alpha beta", "needle") or "vector first" in text
                else [0.6, 0.8] if "alpha beta" in text else [0.0, 1.0] for text in texts]


class RecordingReranker:
    candidate_k = 4
    hybrid = True

    def __init__(self, callback):
        self.callback = callback
        self.calls = []

    def rerank(self, query, documents):
        self.calls.append((query, documents))
        return self.callback(documents)


def test_hybrid_rrf_rerank_group_and_connection_lifetime(modules, tmp_path, monkeypatch):
    _, kb = modules
    publish(tmp_path, "G/strict.md", "alpha beta\nstrict fragment")
    publish(tmp_path, "G/loose.md", "alpha only")
    publish(tmp_path, "G/vector.md", "vector first")
    publish(tmp_path, "Other/excluded.md", "alpha beta vector first")
    connections = []

    def record_connect():
        conn = kb.WikiTools._connect(wiki)
        connections.append(conn)
        return conn

    def scores(documents):
        assert len(connections) == 2
        for conn in connections:
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        assert not wiki._cache_lock.locked()
        assert documents == ["strict | G | G/strict.md\nalpha beta", "vector | G | G/vector.md\nvector first",
                             "loose | G | G/loose.md\nalpha only"]
        return [0.5, 0.5, 0.9]

    ranker = RecordingReranker(scores)
    wiki = kb.WikiTools(tmp_path, index(kb), Embedding(), ranker)
    monkeypatch.setattr(wiki, "_connect", record_connect)
    args = {"query": "alpha beta", "group": "g", "limit": 2}
    result = wiki.call("search_wiki", args)
    assert result["ok"] and [row["title"] for row in result["results"]] == ["loose", "strict"]
    assert [row["title"] for row in result["sources"]] == ["loose", "strict"]
    assert all(row["group"] == "G" for row in result["results"])
    assert len(ranker.calls) == 1
    legacy = kb.WikiTools(tmp_path, index(kb), Embedding())
    assert [row["title"] for row in legacy.call("search_wiki", args)["results"]] == ["strict"]


def test_semantic_preserves_vector_metadata_and_falls_back(modules, tmp_path):
    _, kb = modules
    publish(tmp_path, "G/vector.md", "vector first")
    publish(tmp_path, "G/strict.md", "alpha beta")
    publish(tmp_path, "Other/excluded.md", "vector first")
    ranker = RecordingReranker(lambda docs: [0.1, 0.9])
    args = {"query": "needle", "group": "G", "limit": 1}
    wiki = kb.WikiTools(tmp_path, index(kb), Embedding(), ranker)
    result = wiki.call("semantic_search_wiki", args)
    assert ranker.calls == [("needle", ["vector | G | G/vector.md\nvector first", "strict | G | G/strict.md\nalpha beta"])]
    assert result["ok"] and result["results"][0]["score"] == 0.6
    assert result["results"][0]["title"] == result["sources"][0]["title"] == "strict"
    assert (result["indexed_chunks"], result["total_chunks"], result["partial"]) == (2, 2, False)
    ranker.callback = lambda docs: None
    fallback = wiki.call("semantic_search_wiki", args)
    legacy = kb.WikiTools(tmp_path, index(kb), Embedding()).call("semantic_search_wiki", args)
    assert fallback == legacy and fallback["results"][0]["title"] == "vector"


@pytest.mark.parametrize("mode", ["missing", "failing", "disabled"])
def test_lexical_only_chinese_or_and_empty_candidates(modules, tmp_path, mode):
    _, kb = modules
    publish(tmp_path, "G/strict.md", "武将举荐")
    publish(tmp_path, "G/loose.md", "提供举荐入口")

    class Failure(Embedding):
        def embed(self, texts):
            raise RuntimeError("embedding offline")

    ranker = RecordingReranker(lambda docs: None)
    ranker.hybrid = mode != "disabled"
    wiki = kb.WikiTools(tmp_path, index(kb), None if mode == "missing" else Failure(), ranker)
    got = wiki.call("search_wiki", {"query": "武将举荐"})
    assert [row["title"] for row in got["results"]] == ["strict", "loose"]
    assert got["results"][1]["line"] == 1 and got["results"][1]["snippet"] == "提供举荐入口"
    assert wiki.call("search_wiki", {"query": "武将举荐", "group": "missing"})["results"] == []
    assert wiki.call("search_wiki", {"query": "nohit"})["results"] == []
    assert len(ranker.calls) == 1


@pytest.mark.parametrize("cfg, status", [({}, "off"), ({"enabled": True, "hybrid": False}, "ok"),
                                         ({"enabled": True}, "fallback")])
def test_wiki_diagnostics_and_qa_tool_registration(modules, tmp_path, monkeypatch, caplog, cfg, status):
    from types import SimpleNamespace

    client, kb = modules
    publish(tmp_path, "G/rules.md", "alpha beta vector first\n" + "line\n" * 200)
    ranker = client.Reranker.from_config(cfg)
    if ranker is not None:
        monkeypatch.setattr(ranker, "rerank", lambda query, docs: None if ranker.hybrid else [0.0] * len(docs))
    class MatchingEmbedding(Embedding):
        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    wiki = kb.WikiTools(tmp_path, index(kb), MatchingEmbedding(), ranker)
    caplog.set_level(logging.INFO, logger=kb.__name__)
    search = wiki.call("search_wiki", {"query": "alpha beta", "group": "G"})
    doc_id = search["results"][0]["doc_id"]
    read = wiki.call("read_wiki_doc", {"doc_id": doc_id, "start_line": 2, "end_line": 200})
    assert (read["start_line"], read["end_line"], read["truncated"]) == (2, 181, True)
    secret = "do-not-log-this-fixture"
    semantic = wiki.call("semantic_search_wiki", {"query": f"api_key={secret} " + "长" * 70, "group": "G"})
    assert semantic["ok"] and semantic["results"]
    search_log, read_log, semantic_log = [r.message for r in caplog.records if "wiki_call" in r.message]
    assert "query='alpha beta' group='G' ok=True hits=1 partial=False" in search_log
    assert f"doc_id={doc_id} start_line=2 end_line=181" in read_log
    assert f"query='*** {'长' * 46}'" in semantic_log and secret not in caplog.text
    for log in (search_log, semantic_log):
        assert f"rerank_status={status} rerank_ms=" in log and "elapsed_ms=" in log
    assert "elapsed_ms=" in read_log
    assert not {"rerank_status", "rerank_ms", "elapsed_ms"} & search.keys()

    ai = SimpleNamespace(pi_embedding=True, pi_system_prompt=None, models=[], timeout=20, pi_settings={})

    def agent(models, timeout, system, question, tool, **options):
        assert options.get("hybrid_search", False) is (status == "fallback")
        assert ("semantic_search_wiki" in options["tool_names"]) is (status != "fallback")
        return "请明确规则范围。", "fixture"

    monkeypatch.setattr(kb.qa.pi_qa, "run_agent", agent)
    assert kb.qa.answer_with_agent("查证问题", ai, [], wiki)["ok"]


def test_card_ai_parsing_and_wiki_cache_refresh(modules, tmp_path):
    client, _ = modules
    import cards
    import server

    path = tmp_path / "test-ai.json"
    data = {"models": [{"model": "test", "base_url": "https://example.test", "api_key": "dummy"}]}
    kb = server.KnowledgeBase(tmp_path)

    def reload_ai(config=None):
        if config is not None:
            data["pi"] = {"reranker": config}
        path.write_text(json.dumps(data), encoding="utf-8")
        kb.ai = cards.CardAI.from_file(str(path))
        assert "reranker" not in kb.ai.pi_settings
        return kb.wiki_tools()

    disabled = reload_ai()
    assert kb.ai.pi_reranker == client.DEFAULTS and disabled._reranker is None
    assert client.Reranker.from_config({"enabled": True, "url": ""}) is None
    config = {"enabled": True, "timeout_ms": 12, "candidate_k": 500, "hybrid": False}
    enabled = reload_ai(config)
    assert enabled is not disabled and enabled is reload_ai(config)
    assert enabled._reranker.config_key[:5] == (client.DEFAULTS["url"], client.DEFAULTS["model"], 200, 40, False)
    gate_changed = reload_ai({**config, "prefetch_min_score": 0.7, "score_scale": "logit"})
    assert gate_changed is not enabled and gate_changed._reranker.config_key[5:] == ("logit", 0.7)
    changed = reload_ai({**config, "timeout_ms": 20000, "candidate_k": 0})
    assert changed is not enabled and changed._reranker.config_key[2:4] == (10000, 4)
    assert reload_ai({"enabled": False})._reranker is None
    with pytest.raises(ValueError, match="pi.reranker.enabled"):
        reload_ai({"enabled": "false"})
