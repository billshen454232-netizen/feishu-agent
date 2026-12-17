"""Focused tests for the Phase 2 Team KB retrieval interface."""
import io
import json
import math
import os
import subprocess
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"


@pytest.fixture
def kb(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    import wiki_tools
    return wiki_tools


def publish(root, rel, text):
    path = root / "cases" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def index(kb, *features):
    return kb.qa.QAIndex(list(features), [])


def test_fts_chinese_short_terms_sources_and_refresh(kb, tmp_path):
    feature = dict(title="亲卫队用例集", path="系统组/一.md", group="系统组", owner="测试甲")
    path = publish(tmp_path, feature["path"], '# 亲卫队\n补兵额度: 触发校验\n{"password":"fake secret value"}\n')
    publish(tmp_path, "赛季组/空.md", "# 亲 卫\n本页与补-兵无关\n")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "待审.md").write_text("亲卫 补兵额度", encoding="utf-8")
    wiki = kb.WikiTools(tmp_path, index(kb, feature))

    for term in ("亲卫", "补兵", "额"):
        got = wiki.call("search_wiki", {"query": term})
        assert got["ok"] and got["sources"] == [kb.qa.source(feature)]
        assert len(got["results"]) == 1
    first = got["results"][0]
    assert first["line"] == 2 and "补兵额度" in first["snippet"]
    assert wiki.call("search_wiki", {"query": '"亲卫" OR "未匹配"'})["sources"] == []
    assert b"fake secret value" not in (tmp_path / kb.DB_NAME).read_bytes()

    path.write_text("# 亲卫队\n增援改为边界校验", encoding="utf-8")
    reopened = kb.WikiTools(tmp_path, index(kb, feature))
    assert reopened.call("search_wiki", {"query": "补兵"})["sources"] == []
    assert reopened.call("search_wiki", {"query": "增援"})["results"][0]["doc_id"] == first["doc_id"]
    path.unlink()
    assert reopened.call("search_wiki", {"query": "增援"})["results"] == []


def test_list_pagination_filters_and_masked_read(kb, tmp_path):
    a = publish(tmp_path, "系统组/甲.md", '---\ntitle: "补兵规则"\nowner: "甲"\n---\n正文\n'
                'OPENAI_API_KEY="synthetic key includes spaces"\n'
                'Authorization: Bearer example-test-token\n'
                '-----BEGIN PRIVATE KEY-----\nsynthetic-private-material\n-----END PRIVATE KEY-----\n'
                '最后一行\n' + '\n'.join(f"用例 {n}" for n in range(200)))
    publish(tmp_path, "系统组/乙.md", '---\ntitle: "补兵边界"\n---\n第二份\n')
    publish(tmp_path, "赛季组/丙.md", '---\ntitle: "不同内容"\n---\n第三份\n')
    wiki = kb.WikiTools(tmp_path, index(kb))
    first = wiki.call("list_wiki_docs", {"title": "补兵", "category": "系统组", "limit": 1})
    second = wiki.call("list_wiki_docs", {"title": "补兵", "category": "系统组", "limit": 1,
                                         "offset": first["next_offset"]})
    assert first["total"] == second["total"] == 2 and second["next_offset"] is None
    assert {page["documents"][0]["title"] for page in (first, second)} == {"补兵规则", "补兵边界"}
    doc = next(page["documents"][0] for page in (first, second) if page["documents"][0]["path"].endswith(a.name))
    got = wiki.call("read_wiki_doc", {"doc_id": doc["doc_id"], "start_line": 5, "end_line": 11})
    assert (got["start_line"], got["end_line"], got["text"].split("\n")[-1]) == (5, 11, "最后一行")
    assert got["text"].count("\n") == 6 and got["text"].count("***") == 3
    assert all(secret not in repr(got) for secret in ("synthetic key", "example-test-token", "synthetic-private-material"))
    bounded = wiki.call("read_wiki_doc", {"doc_id": doc["doc_id"]})
    assert bounded["end_line"] == 180 and bounded["truncated"]
    assert bounded["next_line"] == 181
    a.write_text("x" * (kb.MAX_READ_CHARS + 120) + "\nnext", encoding="utf-8")
    long_line = wiki.call("read_wiki_doc", {"doc_id": doc["doc_id"]})
    assert len(long_line["text"]) == 10000 and long_line["next_line"] == 1
    assert wiki.call("read_wiki_doc", {"doc_id": doc["doc_id"], "max_chars": 6000})["text"] == "x" * 6000
    assert long_line["truncated"] and long_line["next_char_offset"] == kb.MAX_READ_CHARS
    rest = wiki.call("read_wiki_doc", {"doc_id": doc["doc_id"], "start_line": long_line["next_line"],
                                      "char_offset": long_line["next_char_offset"]})
    assert rest["text"] == "x" * 120 + "\nnext"
    assert wiki.call("read_wiki_doc", {"doc_id": "../inbox/待审.md"})["error"] == "invalid_doc_id"
    assert wiki.call("read_wiki_doc", {"doc_id": doc["doc_id"], "start_line": True})["error"] == "invalid_start_line"


def test_document_tools_pick_current_title_and_owner_after_edit(kb, tmp_path):
    path = publish(tmp_path, "系统组/用例.md", '---\ntitle: "旧标题"\nowner: "甲"\n---\n正文\n')
    info = path.stat()
    indexed = dict(title="旧标题", path="系统组/用例.md", group="系统组", owner="甲",
                   _case_mtime_ns=info.st_mtime_ns, _case_size=info.st_size)
    wiki = kb.WikiTools(tmp_path, index(kb, indexed))
    first = wiki.call("list_wiki_docs", {"title": "旧标题"})["documents"][0]
    path.write_text('---\ntitle: "修改后的标题"\nowner: "乙"\n---\n正文\n', encoding="utf-8")
    listing = wiki.call("list_wiki_docs", {"title": "修改后的标题"})["documents"][0]
    read = wiki.call("read_wiki_doc", {"doc_id": first["doc_id"]})["document"]
    assert listing == read
    assert listing["title"] == "修改后的标题" and listing["owner"] == "乙"


def test_catalog_rejects_symlinked_file_and_directory(kb, tmp_path):
    path = publish(tmp_path, "系统组/公开.md", "批准发布")
    wiki = kb.WikiTools(tmp_path, index(kb))
    doc_id = wiki.call("list_wiki_docs", {})["documents"][0]["doc_id"]
    assert wiki.call("search_wiki", {"query": "发布"})["sources"]
    outside = tmp_path / "inbox"
    outside.mkdir()
    unpublished = outside / "待审.md"
    unpublished.write_text("禁止发布", encoding="utf-8")
    path.unlink()
    try:
        path.symlink_to(unpublished)
        (tmp_path / "cases" / "隐藏").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks requires platform privileges")
    assert wiki.call("list_wiki_docs", {})["documents"] == []
    assert wiki.call("read_wiki_doc", {"doc_id": doc_id})["error"] == "doc_not_found"
    assert wiki.call("search_wiki", {"query": "发布"})["sources"] == []


def test_recent_uses_only_masked_published_snapshots_and_fixed_options(kb, tmp_path, monkeypatch):
    publish(tmp_path, "系统组/公开.md", "开始\n--glob .* 字面命中 password: synthetic-password\n")
    unpublished = tmp_path / "inbox"
    unpublished.mkdir()
    (unpublished / "待审.md").write_text("--glob .* unpublished marker", encoding="utf-8")
    wiki = kb.WikiTools(tmp_path, index(kb))
    monkeypatch.setattr(kb.shutil, "which", lambda name: "rg-fixture" if name == "rg" else None)

    def run(command, **kwargs):
        assert command[-4:] == ["-e", "--glob .*", "--", "-"]
        assert "--fixed-strings" in command and "--no-config" in command and "shell" not in kwargs
        payload = kwargs["input"].decode("utf-8")
        assert "字面命中" in payload and "***" in payload
        assert "unpublished marker" not in payload and "synthetic-password" not in payload
        assert kwargs["timeout"] == kb.RG_TIMEOUT
        return subprocess.CompletedProcess(command, 0, stdout=b"1:irrelevant stdout\n")

    monkeypatch.setattr(kb.subprocess, "run", run)
    got = wiki.call("search_recent_wiki", {"query": "--glob .*"})
    assert got["results"][0]["line"] == 2 and "字面命中" in got["results"][0]["snippet"]
    assert got["sources"][0]["path"] == "系统组/公开.md"
    assert wiki.call("search_recent_wiki", {"query": "发布", "path": "inbox"})["error"] == "invalid_arguments"
    monkeypatch.setattr(kb.shutil, "which", lambda name: None)
    assert wiki.call("search_recent_wiki", {"query": "发布"}) == {"ok": False, "error": "rg_unavailable", "sources": []}


def test_recent_with_real_rg_if_available(kb, tmp_path):
    if not kb.shutil.which("rg"):
        pytest.skip("rg is not on PATH")
    old = publish(tmp_path, "系统组/旧.md", "第一行\n活动 .* 较早\n")
    new = publish(tmp_path, "系统组/新.md", "活动 .* 最新\n")
    for path, stamp in ((old, 1000000000), (new, 1100000000)):
        os.utime(path, (stamp, stamp))
    publish(tmp_path, "系统组/其他.md", "活动 XYZ 不匹配\n")
    wiki = kb.WikiTools(tmp_path, index(kb))
    got = wiki.call("search_recent_wiki", {"query": "活动 .*", "limit": 2})
    assert got["ok"]
    assert [item["path"] for item in got["results"]] == ["系统组/新.md", "系统组/旧.md"]
    assert [item["line"] for item in got["results"]] == [1, 2]
    regex = wiki.call("search_recent_wiki", {"query": r"活动 (?:\.\*|XYZ)", "mode": "regex"})
    assert regex["ok"] and {item["path"] for item in regex["results"]} == {
        "系统组/新.md", "系统组/旧.md", "系统组/其他.md",
    }
    unsupported = wiki.call("search_recent_wiki", {"query": "活动(?= )", "mode": "regex"})
    assert not unsupported["ok"] and unsupported["error"].startswith("invalid_rg_regex")


def test_semantic_bounded_persistent_cache_and_identity(kb, tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "NEW_CHUNKS_PER_QUERY", 1)
    first = publish(tmp_path, "系统组/甲.md", "增援 兵力\npassword: synthetic-password\n")
    publish(tmp_path, "系统组/乙.md", "匹配 赛季\n")

    class Embedder:
        def __init__(self, identity):
            self.identity = identity
            self.calls = []

        def embed(self, texts):
            assert all("synthetic-password" not in text for text in texts)
            self.calls.append(texts)
            return [[0.0, 1.0] if "赛季" in text else [1.0, 0.0] for text in texts]

    args = {"query": "补兵"}
    assert kb.WikiTools(tmp_path, index(kb)).call("semantic_search_wiki", args)["error"] == "embeddings_unconfigured"
    embedder = Embedder("model-a")
    wiki = kb.WikiTools(tmp_path, index(kb), embedder)
    initial = wiki.call("semantic_search_wiki", args)
    assert initial["indexed_chunks"] == 1 and initial["partial"] is True
    completed = wiki.call("semantic_search_wiki", args)
    assert completed["indexed_chunks"] == 2 and completed["partial"] is False
    assert completed["sources"][0]["path"] == "系统组/甲.md" and len(completed["sources"]) == 1

    same = Embedder("model-a")
    reopened = kb.WikiTools(tmp_path, index(kb), same)
    assert reopened.call("semantic_search_wiki", args)["sources"] == completed["sources"]
    assert same.calls == [["补兵"]]
    first.write_text("更新后的增援说明", encoding="utf-8")
    assert reopened.call("semantic_search_wiki", args)["indexed_chunks"] == 2
    assert "更新后的增援说明" in same.calls[-1][1]
    different = Embedder("model-b")
    assert kb.WikiTools(tmp_path, index(kb), different).call("semantic_search_wiki", args)["partial"] is True
    assert len(different.calls[0]) == 2


def test_embedding_client_request_order_response_validation_and_safe_errors(kb, monkeypatch):
    assert kb.Embeddings.from_config(None) is None
    config = {"base_url": "http://127.0.0.1:8000/v1/", "model": "fixture", "api_key": "synthetic-auth"}
    client = kb.Embeddings.from_config(config)
    assert client.identity == kb.Embeddings.from_config(dict(config, api_key="rotated-key")).identity
    assert client.identity != kb.Embeddings.from_config(dict(config, model="other")).identity
    with pytest.raises(ValueError, match="^invalid_embedding_config$"):
        kb.Embeddings.from_config(dict(config, base_url="http://name:secret@127.0.0.1/v1"))

    response = {"data": [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]}

    def open_request(request, *, timeout):
        assert request.full_url == "http://127.0.0.1:8000/v1/embeddings"
        assert request.get_header("Authorization") == "Bearer synthetic-auth"
        assert json.loads(request.data)["input"] == ["甲", "乙"]
        assert 0 < timeout <= kb.EMBED_TIMEOUT
        return io.BytesIO(json.dumps(response).encode("utf-8"))

    monkeypatch.setattr(client._opener, "open", open_request)
    assert client.embed(["甲", "乙"]) == [[1.0, 0.0], [0.0, 1.0]]
    response["data"][0]["embedding"][0] = float("nan")
    with pytest.raises(kb.EmbeddingError, match="^embedding_invalid_response$"):
        client.embed(["甲", "乙"])
    response["data"][0]["index"] = 0
    with pytest.raises(kb.EmbeddingError, match="^embedding_invalid_response$"):
        client.embed(["甲", "乙"])

    def transport_error(*args, **kwargs):
        raise OSError("request failure including synthetic-auth")

    monkeypatch.setattr(client._opener, "open", transport_error)
    with pytest.raises(kb.EmbeddingError, match="^embedding_request_failed$"):
        client.embed(["甲", "乙"])


def test_group_filtered_search_preindex_and_timeout_fallback(kb, tmp_path):
    f1 = dict(title="战斗浮桥", path="战斗组/甲.md", group="战斗组", owner="甲")
    f2 = dict(title="赛季浮桥", path="赛季组/乙.md", group="赛季组", owner="乙")
    publish(tmp_path, f1["path"], "# 战斗浮桥\n战斗规则 浮桥\n")
    publish(tmp_path, f2["path"], "# 赛季浮桥\n赛季规则 浮桥\n")

    class Embedder:
        identity = "group-test"

        def __init__(self):
            self.fail_batch = False

        def embed(self, texts):
            if self.fail_batch and len(texts) > 1:
                raise kb.EmbeddingError("embedding_timeout")
            return [[1.0, 0.2] if "战斗" in text else [0.2, 1.0] for text in texts]

    embedder = Embedder()
    wiki = kb.WikiTools(tmp_path, index(kb, f1, f2), embedder)

    # FTS group filter
    fts_combat = wiki.call("search_wiki", {"query": "浮桥", "group": "战斗组"})
    assert fts_combat["ok"] and [s["path"] for s in fts_combat["sources"]] == ["战斗组/甲.md"]

    # Background preindex covers all chunks cleanly
    stats = wiki.preindex_vectors(batch_size=1)
    assert stats["indexed"] == 2 and stats["total"] == 2 and stats["added"] == 2

    # Semantic group filter returns only the requested group
    sem_season = wiki.call("semantic_search_wiki", {"query": "战斗", "group": "赛季组"})
    assert sem_season["ok"] and [s["path"] for s in sem_season["sources"]] == ["赛季组/乙.md"]

    # When a new doc exists and batch embedding times out, live search falls back to cached vectors
    f3 = dict(title="国服浮桥", path="国服/丙.md", group="国服", owner="丙")
    publish(tmp_path, f3["path"], "# 国服浮桥\n国服规则\n")
    embedder.fail_batch = True
    fallback = wiki.call("semantic_search_wiki", {"query": "战斗"})
    assert fallback["ok"] and fallback["partial"] is True and fallback["sources"]


def test_semantic_indexes_feature_card_summary_even_when_case_table_is_huge(kb, tmp_path):
    long_body = ("# 巨型武将表\n" + ("| 模块 | 占位 | 预期 |\n" * 500))
    publish(tmp_path, "战斗组/大表.md", long_body)
    feature = {
        "title": "武将",
        "path": "战斗组/大表.md",
        "group": "战斗组",
        "owner": "祝霆锋",
        "modules": ["武将战法", "举荐韬略"],
        "card": {
            "一句话": "S1武将战法预期与状态限制，含定军扬威。",
            "简介": "涵盖黄忠、张飞等武将触发校验。password: secretValue",
            "测试关注点": ["缴械限制", "混乱敌我不分"],
            "关键词": "黄忠、定军扬威、举荐",
        },
    }

    class Embedder:
        identity = "card-summary-test"

        def embed(self, texts):
            assert all("secretValue" not in t for t in texts)
            return [[1.0, 0.1] if "定军扬威" in t or "黄忠" in t else [0.0, 1.0] for t in texts]

    wiki = kb.WikiTools(tmp_path, index(kb, feature), Embedder())
    stats = wiki.preindex_vectors(batch_size=4)
    expected_chunks = math.ceil(len(long_body) / kb.CHUNK_SIZE)
    assert stats["indexed"] == stats["total"] == 1 + expected_chunks
    got = wiki.call("semantic_search_wiki", {"query": "黄忠 定军扬威"})
    assert got["ok"] and got["sources"][0]["path"] == "战斗组/大表.md"
    assert "[功能卡摘要]" in got["results"][0]["snippet"] and "secretValue" not in got["results"][0]["snippet"]


def test_semantic_indexes_deep_tail_beyond_7200_chars(kb, tmp_path):
    tail_rule = "跨服远征胜利后额外获得霸业玉玺奖励。"
    long_doc = "# 超长机制\n" + ("通用占位描述。\n" * 3000) + "\n## 尾部细则\n" + tail_rule + "\n"
    assert len(long_doc) > 20000
    publish(tmp_path, "战斗组/超长机制.md", long_doc)

    class TailEmbedder:
        identity = "tail-chunk-test"

        def embed(self, texts):
            return [[1.0, 0.0] if "霸业玉玺" in t else [0.0, 1.0] for t in texts]

    wiki = kb.WikiTools(tmp_path, index(kb, dict(title="超长机制", path="战斗组/超长机制.md", group="战斗组", owner="甲")), TailEmbedder())
    stats = wiki.preindex_vectors(batch_size=8)
    assert stats["indexed"] == stats["total"] == math.ceil(len(long_doc) / kb.CHUNK_SIZE)
    got = wiki.call("semantic_search_wiki", {"query": "霸业玉玺"})
    assert got["ok"] and got["partial"] is False
    assert "霸业玉玺" in got["results"][0]["snippet"]
