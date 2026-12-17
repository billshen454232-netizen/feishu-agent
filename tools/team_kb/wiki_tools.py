"""Read-only retrieval over published Team KB case documents (Python 3.9+).

All tool responses include ``ok`` and ``sources``. Document IDs identify paths
relative to cases/, and stay stable across edits. Retrieved text is evidence
only. The private SQLite sidecar is derived data and can be rebuilt.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import normalize
import qa
from reranker import DEFAULTS as RERANK_DEFAULTS, relevance_probability

MAX_DOC_BYTES = 6 * 1024 * 1024
MAX_QUERY = 240
MAX_HITS = 12
MAX_PAGE = 40
MAX_LINE_COUNT = 180
MAX_READ_CHARS = 10000
PREFETCH_DOCS = 3
PREFETCH_TOTAL_CHARS = 5000
PREFETCH_DOC_CHARS = 1800
MAX_SNIPPET = 420
MAX_RECENT_DOCS = 64
MAX_RECENT_BYTES = 4 * 1024 * 1024
RG_TIMEOUT = 5
MAX_SEMANTIC_DOCS = 2000
CHUNK_SIZE = 1200
CHUNKS_PER_DOC = 400
NEW_CHUNKS_PER_QUERY = 12
MAX_DIMENSIONS = 4096
MAX_EMBED_RESPONSE = 4 * 1024 * 1024
EMBED_TIMEOUT = 8
DB_NAME = ".wiki-tools.sqlite3"
RRF_CONSTANT = 60
MAX_RERANK_DOCUMENT = 1200
logger = logging.getLogger(__name__)

HAN = r"[㐀-鿿豈-﫿\U00020000-\U000323af]"
TOKENS = re.compile(HAN + r"|(?:(?!" + HAN + r")[^\W_])+", re.UNICODE)
HAN_TERMS = re.compile(HAN + "+")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
PRIVATE_KEY = re.compile(r"-----BEGIN [^\n-]*PRIVATE KEY-----[^\n]*(?:\n.*?-----END [^\n-]*PRIVATE KEY-----[^\n]*|\Z|\n.*\Z)", re.DOTALL)
ASSIGNMENT = re.compile(
    r"(?:\b(?:[a-z\d]+[_-])*(?:password|passwd|pwd|token|secret|access[_-]?key(?:[_-]?id)?|"
    r"app[_-]?secret|api[_-]?key|authorization|session[_-]?id)\b|密码|密钥)[\"']?[ \t]*[:=：][ \t]*"
    r"(?:\"(?:[^\"\\\n]|\\[^\n])*(?:\"|$)|'(?:[^'\\\n]|\\[^\n])*(?:'|$)|"
    r"(?:Bearer|Basic)[ \t]+[^\s|,;&]+|[^\s|,;&]+)", re.I | re.M,
)
COOKIE = re.compile(r"(?i)\b(?:set-)?cookie[\"']?[ \t]*:[^\n|]*")
METADATA = re.compile(r"(?m)^(title|owner):[ \t]*(.*)$")
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
SENSITIVE_LITERAL = re.compile(
    r"(?i)\bBearer[ \t]+[A-Za-z0-9=_./+-]{8,}|"
    r"\b(?:mongodb(?:\+srv)?|postgres(?:ql)?|mysql|redis(?:s)?|amqps?)://[^\s|<>]+|"
    r"\bhttps?://[^\s/|<>]+:[^\s/|<>]+@[^\s|<>]+|"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AKIA[A-Z0-9]{16})\b"
)


class _ToolError(ValueError):
    pass


class EmbeddingError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _mask(text: str) -> str:
    # Keep physical line numbers stable even when an entire key block is redacted.
    text = PRIVATE_KEY.sub(lambda m: "***" + "\n" * m[0].count("\n"), text)
    text = ASSIGNMENT.sub("***", COOKIE.sub("***", text))
    return normalize.mask_text(SENSITIVE_LITERAL.sub("***", CONTROL.sub(" ", text)))


def evidence_match_reason(channel: str, query: str) -> str:
    return f'{channel}：{_mask(query)}'


def _log_label(value: object) -> str:
    # Redact before truncation so a credential crossing the cutoff is still masked.
    return " ".join(_mask(value).split())[:50] if isinstance(value, str) else ""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _vectors(raw, count: int) -> list[list[float]]:
    if not isinstance(raw, list) or len(raw) != count:
        raise EmbeddingError("embedding_invalid_response")
    dimensions = None
    vectors = []
    for vector in raw:
        if not isinstance(vector, list) or not 1 <= len(vector) <= MAX_DIMENSIONS:
            raise EmbeddingError("embedding_invalid_response")
        if dimensions is None:
            dimensions = len(vector)
        if len(vector) != dimensions or any(type(value) not in (int, float) for value in vector):
            raise EmbeddingError("embedding_invalid_response")
        try:
            values = [float(value) for value in vector]
        except OverflowError:
            raise EmbeddingError("embedding_invalid_response") from None
        if not all(map(math.isfinite, values)) or not any(values):
            raise EmbeddingError("embedding_invalid_response")
        vectors.append(values)
    return vectors


def _unit(vector: list[float]) -> list[float]:
    scale = max(map(abs, vector))
    scaled = [value / scale for value in vector]
    norm = math.sqrt(sum(value * value for value in scaled))
    return [value / norm for value in scaled]


class Embeddings:
    """Client for a configured OpenAI-compatible /embeddings endpoint."""

    def __init__(self, base_url: str, model: str, api_key: str = "") -> None:
        if (not isinstance(base_url, str) or not base_url.strip() or not isinstance(model, str)
                or not model.strip() or len(model) > 200 or not isinstance(api_key, str)
                or (api_key and not re.fullmatch(r"[!-~]+", api_key))):
            raise ValueError("invalid_embedding_config")
        endpoint = base_url.strip().rstrip("/")
        try:
            url = urlsplit(endpoint)
            valid = (url.scheme in {"http", "https"} and url.hostname and url.username is None
                     and not url.query and not url.fragment and not re.search(r"[\s?#]", endpoint))
            _ = url.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("invalid_embedding_config")
        self._url = endpoint if url.path.endswith("/embeddings") else endpoint + "/embeddings"
        self._model = model.strip()
        self._api_key = api_key
        self.identity = _digest(self._url + "\n" + self._model)
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    @classmethod
    def from_config(cls, config: dict | None) -> Embeddings | None:
        if config is None or config == {}:
            return None
        if not isinstance(config, dict):
            raise ValueError("invalid_embedding_config")
        return cls(config.get("base_url"), config.get("model"), config.get("api_key") or "")

    def embed(self, texts: list[str]) -> list[list[float]]:
        if (not isinstance(texts, list) or not 1 <= len(texts) <= NEW_CHUNKS_PER_QUERY + 1
                or any(not isinstance(text, str) or not 1 <= len(text) <= CHUNK_SIZE + 192 for text in texts)):
            raise EmbeddingError("embedding_invalid_input")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = "Bearer " + self._api_key
        body = json.dumps({"model": self._model, "input": texts, "encoding_format": "float"}).encode()
        deadline = time.monotonic() + EMBED_TIMEOUT
        try:
            request = Request(self._url, body, headers, method="POST")
            with self._opener.open(request, timeout=EMBED_TIMEOUT) as response:
                content = bytearray()
                while len(content) <= MAX_EMBED_RESPONSE:
                    data = response.read1(min(65536, MAX_EMBED_RESPONSE + 1 - len(content)))
                    if time.monotonic() >= deadline:
                        raise EmbeddingError("embedding_timeout")
                    if not data:
                        break
                    content.extend(data)
                if len(content) > MAX_EMBED_RESPONSE:
                    raise EmbeddingError("embedding_invalid_response")
        except TimeoutError:
            raise EmbeddingError("embedding_timeout") from None
        except (OSError, ValueError):
            raise EmbeddingError("embedding_request_failed") from None
        try:
            payload = json.loads(content)
            data = payload["data"]
            if not isinstance(data, list) or len(data) != len(texts):
                raise ValueError
            ordered = [None] * len(texts)
            for item in data:
                index = item["index"]
                if type(index) is not int or not 0 <= index < len(texts) or ordered[index] is not None:
                    raise ValueError
                ordered[index] = item["embedding"]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise EmbeddingError("embedding_invalid_response") from None
        return _vectors(ordered, len(texts))


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _stamp(info: os.stat_result) -> str:
    # Windows path and handle stat can expose different ctime values for the same file.
    fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if os.name != "nt":
        fields += (info.st_ctime_ns,)
    return ":".join(map(str, fields))


@dataclass(frozen=True)
class _Doc:
    path: Path
    rel: str
    doc_id: str
    stamp: str
    size: int
    updated: int


def _tokens(text: str) -> str:
    return " ".join(match[0] for match in TOKENS.finditer(text))


def _string(args: dict, key: str, default: str = "") -> str:
    value = args.get(key, default)
    if (not isinstance(value, str) or len(value) > MAX_QUERY or CONTROL.search(value)
            or "\n" in value or "\t" in value or re.search(r"[\ud800-\udfff]", value)):
        raise _ToolError("invalid_" + key)
    return value.strip()


def _integer(args: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    value = args.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise _ToolError("invalid_" + key)
    return value


def _query(args: dict) -> str:
    value = _mask(_string(args, "query"))
    if not value or not value.replace("*", "").strip():
        raise _ToolError("invalid_query")
    return value


def _snippet(text: str, pattern: re.Pattern) -> tuple[int, str] | None:
    for number, line in enumerate(text.split("\n"), 1):
        match = pattern.search(line)
        if match:
            start = max(0, match.start() - MAX_SNIPPET // 3)
            return number, line[start:start + MAX_SNIPPET].strip()
    return None


def _sections(lines: list[str], start: int, end: int, path: str) -> list[str]:
    """Collect the active Markdown heading stack and headings inside the window."""
    stack = []
    sections = dict.fromkeys(path.split('/')[:-1])
    fence = ''
    for number, line in enumerate(lines, 1):
        if number > end:
            break
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ''
        elif marker:
            fence = marker[1]
        elif heading := HEADING.match(line):
            level = len(heading[1])
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading[2][:120]))
        if number == start or (number > start and stack):
            sections.update(dict.fromkeys(label for _, label in stack))
    return list(sections)[:12]


def _prose_window(lines: list[str], anchor: int, budget: int, terms: set[str]) -> tuple[int, int, str]:
    """Expand around a hit, preferring whole lines and stopping at section boundaries."""
    lo = hi = anchor - 1
    size = len(lines[lo])
    if size > budget:
        line = lines[lo]
        positions = [line.lower().find(term) for term in terms]
        first_hit = min((pos for pos in positions if pos >= 0), default=0)
        offset = min(max(0, first_hit - budget // 3), size - budget)
        return anchor, anchor, line[offset:offset + budget]
    # Keep the paragraph first, then add neighbors on either side within the section.
    for paragraph in (True, False):
        while True:
            moved = False
            if (lo > 0 and not HEADING.match(lines[lo])
                    and (not paragraph or lines[lo - 1].strip())
                    and size + len(lines[lo - 1]) + 1 <= budget):
                lo -= 1
                size += len(lines[lo]) + 1
                moved = True
            if (hi + 1 < len(lines) and not HEADING.match(lines[hi + 1])
                    and (not paragraph or lines[hi + 1].strip())
                    and size + len(lines[hi + 1]) + 1 <= budget):
                hi += 1
                size += len(lines[hi]) + 1
                moved = True
            if not moved:
                break
    return lo + 1, hi + 1, '\n'.join(lines[lo:hi + 1])


class WikiTools:
    """Dispatch the five retrieval tools using only the publish directory."""

    def __init__(self, root: Path, index: qa.QAIndex, embedding=None, reranker=None) -> None:
        self.root = root.resolve()
        self.cases = self.root / "cases"
        self.index = index
        self.embedding = embedding
        self._reranker = reranker
        self._cache_lock = threading.Lock()
        self._text_cache: dict[str, tuple[str, str]] = {}
        self._fts_signature: tuple[tuple[str, str, str], ...] | None = None
        self._vector_cache: dict[tuple[str, str, int], tuple[str, tuple[float, ...]]] = {}
        self._preindexing = threading.Event()
        self._preindex_lock = threading.Lock()

    @property
    def hybrid_search(self) -> bool:
        return self._reranker is not None and self._reranker.hybrid

    def initial_evidence(self, question: str, group_hint: str = "") -> list[dict]:
        query = _mask(qa.INTRO_PREFIX.sub('', question).strip(' \t？?。！!')[:MAX_QUERY])
        terms = set(qa.grams(query))
        if not terms:
            return []
        ranker = self._reranker
        candidate_k = ranker.candidate_k if ranker is not None else RERANK_DEFAULTS['candidate_k']
        diagnostics = {}
        fused, lexical, vector = self._hybrid_candidates(query, candidate_k, '', diagnostics, use_vector=True,
                                                         preferred_group=group_hint)
        reranked = (self._rerank_candidates(query, fused, candidate_k, diagnostics, gate_prefetch=True)
                    if ranker is not None else fused)
        lexical_hits = {r['doc_id']: r for r in lexical['results']}
        vector_hits = {r['doc_id']: r for r in vector['results']}
        docs = {doc.doc_id: doc for doc in self._catalog()}
        remaining = PREFETCH_TOTAL_CHARS
        evidence = []
        for result in reranked['results']:
            doc_id = result['doc_id']
            doc = docs.get(doc_id)
            text = self._read(doc) if doc is not None else None
            if not text:
                continue
            bm_hit, vec_hit = lexical_hits.get(doc_id, {}), vector_hits.get(doc_id, {})
            channel = '+'.join(label for hit, label in ((bm_hit, 'BM25'), (vec_hit, '向量')) if hit)
            lines = text.rstrip('\n').split('\n')
            frontmatter_end = text.find('\n---\n', 4) if text.startswith('---\n') else -1
            body_offset = text.count('\n', 0, frontmatter_end) + 2 if frontmatter_end >= 0 else 0
            body = lines[body_offset:]
            if not any(line.strip() for line in body):
                continue
            match_line = result.get('line') or vec_hit.get('line') or 1
            anchor = max(1, min(match_line - body_offset, len(body)))
            # Prefer a matching body line over an equally relevant heading or chunk start.
            ranked_lines = ((len(terms.intersection(qa.grams(line))), not HEADING.match(line),
                             -abs(number - anchor), number) for number, line in enumerate(body, 1))
            matched, _, _, best_line = max(ranked_lines)
            if matched:
                anchor = best_line
            start, end, content = _prose_window(body, anchor, min(PREFETCH_DOC_CHARS, remaining), terms)
            if diagnostics.get('rerank_status') != 'ok':
                distinctive = (len(terms) == 1 and len(next(iter(terms))) >= 4
                                 and (bm_hit.get('line') is not None or query.casefold() in result['title'].casefold()))
                coverage = len(terms.intersection(qa.grams(content))) / len(terms)
                lexical_ok = bm_hit and (distinctive or (matched >= 2 and coverage >= 0.55))
                score = vec_hit.get('score', 0)
                vector_ok = score >= 0.85 or (score >= 0.72 and matched >= 1 and bool(bm_hit))
                if not lexical_ok and not vector_ok:
                    continue
            else:
                channel += '+本地重排'
            start, end = start + body_offset, end + body_offset
            evidence.append({**result, 'content': content, 'lines': f'L{start}-L{end}',
                             'sections': _sections(lines, start, end, result['path']),
                             'match_reason': f'{channel}：{query}'})
            remaining -= len(content)
            if len(evidence) == PREFETCH_DOCS or remaining <= 0:
                break
        return evidence

    def call(self, name: str, args: dict) -> dict:
        tools = {
            "search_wiki": (self._search, {"query", "limit", "group"}),
            "search_recent_wiki": (self._recent, {"query", "limit", "mode"}),
            "semantic_search_wiki": (self._semantic, {"query", "limit", "group"}),
            "list_wiki_docs": (self._list, {"offset", "limit", "title", "category"}),
            "read_wiki_doc": (self._read_slice, {"doc_id", "start_line", "end_line", "char_offset", "max_chars"}),
        }
        search = name in ("search_wiki", "semantic_search_wiki")
        observed = search or name == "read_wiki_doc"
        started = time.perf_counter() if observed else None
        diagnostics = {"rerank_status": "off"} if search else None
        try:
            tool = tools.get(name) if isinstance(name, str) else None
            if tool is None:
                raise _ToolError("unknown_tool")
            method, allowed = tool
            if not isinstance(args, dict) or args.keys() - allowed:
                raise _ToolError("invalid_arguments")
            payload = method(args, diagnostics) if search else method(args)
            result = {"ok": True, "sources": [], **payload}
            if name in ("search_wiki", "semantic_search_wiki", "search_recent_wiki") and result.get("results"):
                docs = {doc.doc_id: doc for doc in self._catalog()}
                for hit in result["results"]:
                    doc = docs.get(hit["doc_id"])
                    text = self._read(doc) if doc is not None and hit.get("line") else None
                    line = hit.get("line") or 1
                    hit["sections"] = _sections(text.split('\n') if text else [], line, line, hit["path"])
        except _ToolError as exc:
            result = {"ok": False, "error": str(exc), "sources": []}
        except sqlite3.Error as exc:
            error = "fts5_unavailable" if "no such module: fts5" in str(exc) else "wiki_index_failed"
            result = {"ok": False, "error": error, "sources": []}
        except OSError:
            result = {"ok": False, "error": "wiki_io_failed", "sources": []}
        if observed and logger.isEnabledFor(logging.INFO):
            self._log_call(name, args, result, diagnostics, int((time.perf_counter() - started) * 1000))
        return result

    @staticmethod
    def _log_call(name, args, result, diagnostics, elapsed_ms):
        args = args if isinstance(args, dict) else {}
        if diagnostics is not None:
            logger.info("Team KB wiki_call tool=%s query=%r group=%r ok=%s hits=%d partial=%s "
                        "rerank_status=%s rerank_ms=%d elapsed_ms=%d", name,
                        _log_label(args.get("query")), _log_label(args.get("group")), result["ok"],
                        len(result.get("results", [])), diagnostics.get("vector_failed", False) or
                        result.get("partial", not result["ok"]),
                        diagnostics["rerank_status"], diagnostics.get("rerank_ms", 0), elapsed_ms)
        else:
            doc_id = args.get("doc_id")
            if not isinstance(doc_id, str) or not re.fullmatch(r"[0-9a-f]{32}", doc_id):
                doc_id = "-"
            logger.info("Team KB wiki_call tool=%s doc_id=%s start_line=%s end_line=%s ok=%s elapsed_ms=%d",
                        name, doc_id, result.get("start_line", "-"), result.get("end_line", "-"),
                        result["ok"], elapsed_ms)

    def _catalog(self) -> list[_Doc]:
        try:
            info = self.cases.lstat()
        except FileNotFoundError:
            return []
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise _ToolError("unsafe_cases_directory")
        docs = []
        for directory, subdirs, names in os.walk(self.cases):
            base = Path(directory)
            subdirs[:] = [name for name in subdirs if self._is_dir(base / name)]
            for name in names:
                path = base / name
                if path.suffix.lower() != ".md":
                    continue
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if _linked(info) or not stat.S_ISREG(info.st_mode):
                    continue
                rel = path.relative_to(self.cases).as_posix()
                if re.search(r"[\ud800-\udfff]", rel):
                    continue
                docs.append(_Doc(path, rel, _digest(rel)[:32], _stamp(info), info.st_size, info.st_mtime_ns))
        return sorted(docs, key=lambda doc: doc.rel)

    @staticmethod
    def _is_dir(path: Path) -> bool:
        try:
            info = path.lstat()
            return stat.S_ISDIR(info.st_mode) and not _linked(info)
        except FileNotFoundError:
            return False

    def _read(self, doc: _Doc) -> str | None:
        if doc.size > MAX_DOC_BYTES:
            return None
        try:
            if any(not self._is_dir(parent) for parent in doc.path.parents if parent.is_relative_to(self.cases)):
                return None
            info = doc.path.lstat()
            if _linked(info) or not stat.S_ISREG(info.st_mode) or _stamp(info) != doc.stamp:
                return None
            with self._cache_lock:
                cached = self._text_cache.get(doc.rel)
            if cached is not None and cached[0] == doc.stamp:
                return cached[1]
            if doc.path.resolve(strict=True) != doc.path:
                return None
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(doc.path, flags), "rb") as handle:
                before = os.fstat(handle.fileno())
                if not stat.S_ISREG(before.st_mode) or _stamp(before) != doc.stamp:
                    return None
                data = handle.read(MAX_DOC_BYTES + 1)
                if (len(data) > MAX_DOC_BYTES or _stamp(os.fstat(handle.fileno())) != doc.stamp
                        or _stamp(doc.path.lstat()) != doc.stamp or doc.path.resolve(strict=True) != doc.path):
                    return None
        except FileNotFoundError:
            return None
        try:
            masked = _mask(data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n"))
        except UnicodeDecodeError:
            return None
        with self._cache_lock:
            self._text_cache[doc.rel] = (doc.stamp, masked)
        return masked

    def _features(self) -> dict:
        return {feature["path"]: feature for feature in self.index.features}

    @staticmethod
    def _source(doc: _Doc, features: dict, text: str = "") -> dict:
        feature = features.get(doc.rel)
        end = text.find("\n---\n", 4) if text.startswith("---\n") else -1
        if feature is None or end >= 0:
            meta = {key: value.strip().strip('"') for key, value in METADATA.findall(text[4:end])} if end >= 0 else {}
            feature = {"path": doc.rel, "title": meta.get("title") or doc.path.stem,
                       "group": doc.rel.split("/")[0] if "/" in doc.rel else "", "owner": meta.get("owner", "")}
        result = {key: _mask(str(value))[:160] for key, value in qa.source(feature).items() if key != "path"}
        result["path"] = _mask(doc.rel)[:1024]
        return result

    @staticmethod
    def _result(doc: _Doc, source: dict, **fields) -> dict:
        return {"doc_id": doc.doc_id, **source, **fields}

    def _connect(self) -> sqlite3.Connection:
        path = self.root / DB_NAME
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                info = path.with_name(path.name + suffix).lstat()
            except FileNotFoundError:
                continue
            if _linked(info) or not stat.S_ISREG(info.st_mode):
                raise _ToolError("unsafe_index_path")
        return sqlite3.connect(path, timeout=3)

    def _refresh_fts(self, db: sqlite3.Connection, docs: list[_Doc], features: dict) -> bool:
        signature = tuple((doc.doc_id, doc.stamp, self._source(doc, features)["title"]) for doc in docs)
        with self._cache_lock:
            if self._fts_signature == signature:
                return False
        partial = False
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS fts_stamps (doc_id TEXT PRIMARY KEY, stamp TEXT, title TEXT)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS case_fts USING fts5(doc_id UNINDEXED, title, body)")
            stamps = {doc_id: (stamp, title) for doc_id, stamp, title in db.execute("SELECT * FROM fts_stamps")}
            current = {doc.doc_id for doc in docs}
            stale = stamps.keys() - current
            db.executemany("DELETE FROM case_fts WHERE doc_id = ?", ((doc_id,) for doc_id in stale))
            db.executemany("DELETE FROM fts_stamps WHERE doc_id = ?", ((doc_id,) for doc_id in stale))
            for doc in docs:
                # The external title can also change when the in-memory index is rebuilt.
                title_key = self._source(doc, features)["title"]
                if stamps.get(doc.doc_id) == (doc.stamp, title_key):
                    continue
                if doc.doc_id in stamps:
                    db.execute("DELETE FROM case_fts WHERE doc_id = ?", (doc.doc_id,))
                    db.execute("DELETE FROM fts_stamps WHERE doc_id = ?", (doc.doc_id,))
                text = self._read(doc)
                if text is None:
                    partial = True
                    continue
                source_info = self._source(doc, features, text)
                aliases = (features.get(doc.rel) or {}).get("aliases") or []
                fts_title = " ".join([source_info["title"], *(str(a) for a in aliases if str(a).strip())])
                db.execute("INSERT INTO case_fts VALUES (?, ?, ?)", (doc.doc_id, _tokens(fts_title), _tokens(text)))
                db.execute("INSERT INTO fts_stamps VALUES (?, ?, ?)", (doc.doc_id, doc.stamp, title_key))
        if not partial:
            with self._cache_lock:
                self._fts_signature = signature
        return partial

    def _search(self, args: dict, diagnostics: dict) -> dict:
        query, limit = _query(args), _integer(args, "limit", 6, 1, MAX_HITS)
        group = _string(args, "group")
        if self._reranker is None:
            return self._bm25_candidates(query, limit, group)

        fused, _, _ = self._hybrid_candidates(query, self._reranker.candidate_k, group, diagnostics,
                                              use_vector=self._reranker.hybrid)
        return self._rerank_candidates(query, fused, limit, diagnostics)

    def _hybrid_candidates(self, query, candidate_k, group, diagnostics, *, use_vector, preferred_group=''):
        lexical = self._bm25_candidates(query, candidate_k, group, loose=True)
        vector = {"results": [], "sources": [], "partial": False}
        if use_vector and self.embedding is not None:
            try:
                vector = self._semantic_candidates(query, candidate_k, group)
            except Exception as exc:
                diagnostics["vector_failed"] = True
                logger.warning("Team KB hybrid vector recall failed (%s)", type(exc).__name__)
        return self._fuse(lexical, vector, candidate_k, preferred_group), lexical, vector

    @staticmethod
    def _fuse(lexical: dict, vector: dict, limit: int, preferred_group: str = '') -> dict:
        scores, representatives = {}, {}
        for candidates in (lexical, vector):
            for rank, (result, source) in enumerate(zip(candidates["results"], candidates["sources"]), 1):
                doc_id = result["doc_id"]
                scores[doc_id] = scores.get(doc_id, 0.0) + 1 / (RRF_CONSTANT + rank)
                if doc_id not in representatives or rank < representatives[doc_id][0]:
                    representatives[doc_id] = (rank, result, source)
        if preferred_group:
            for key, (_, result, _) in representatives.items():
                if result['group'].casefold() == preferred_group.casefold():
                    scores[key] *= 1.08
        ordered = sorted(scores, key=scores.__getitem__, reverse=True)[:limit]
        return {"results": [representatives[key][1] for key in ordered],
                "sources": [representatives[key][2] for key in ordered],
                "partial": lexical["partial"] or vector["partial"]}

    def _rerank_candidates(self, query: str, candidates: dict, limit: int, diagnostics: dict,
                           *, gate_prefetch: bool = False) -> dict:
        results = candidates["results"]
        if not results:
            return candidates
        sources = candidates["sources"]
        documents = []
        for result in results:
            # Reserve space for the fragment even if the path is very long.
            header = " | ".join(result[key] for key in ("title", "group", "path"))
            documents.append(f"{header[:720]}\n{result['snippet']}"[:MAX_RERANK_DOCUMENT])
        started = time.perf_counter()
        scores = self._reranker.rerank(query, documents)
        diagnostics.update(rerank_status="fallback" if scores is None else "ok",
                           rerank_ms=int((time.perf_counter() - started) * 1000))
        order = range(len(results))
        if scores is not None:
            order = sorted(order, key=scores.__getitem__, reverse=True)
            if gate_prefetch:
                scale = getattr(self._reranker, 'score_scale', RERANK_DEFAULTS['score_scale'])
                if any(not 0 <= score <= 1 for score in scores):
                    scale = 'logit'
                threshold = getattr(self._reranker, 'prefetch_min_score', RERANK_DEFAULTS['prefetch_min_score'])
                order = [idx for idx in order if relevance_probability(scores[idx], scale) >= threshold]
        selected = order[:limit]
        return {**candidates, "results": [results[idx] for idx in selected],
                "sources": [sources[idx] for idx in selected]}

    def _bm25_candidates(self, query: str, limit: int, group: str, *, loose: bool = False) -> dict:
        group = group.casefold()
        terms = [_tokens(term) for term in query.split()]
        phrases = [f'"{term}"' for term in terms if term]
        if not phrases:
            raise _ToolError("invalid_query")
        han_terms = HAN_TERMS.findall(query)
        visible = re.compile("|".join(map(re.escape, sorted(query.split(), key=len, reverse=True))), re.I)
        docs = {doc.doc_id: doc for doc in self._catalog()}
        features = self._features()
        results, sources = [], []
        with closing(self._connect()) as db:
            partial = self._refresh_fts(db, list(docs.values()), features)
            modes = [(" AND ".join(phrases), True, visible)]
            if loose:
                # Chinese questions often have no spaces. Reuse the KB's bigrams
                # to match and locate passages containing part of the question.
                loose_terms = qa.grams(query)
                loose_phrases = list(dict.fromkeys(phrases + [f'"{tok}"' for term in loose_terms if (tok := _tokens(term))]))
                if len(loose_phrases) > 1:
                    snippet_terms = sorted(set(query.split() + loose_terms), key=lambda term: (-len(term), term))
                    loose_visible = re.compile("|".join(map(re.escape, snippet_terms)), re.I)
                    modes.append((" OR ".join(loose_phrases), False, loose_visible))
            seen = set()
            for match, strict, pattern in modes:
                if len(results) >= limit:
                    break
                hits = db.execute("SELECT case_fts.doc_id, fts_stamps.stamp FROM case_fts JOIN fts_stamps USING (doc_id) "
                                  "WHERE case_fts MATCH ? ORDER BY bm25(case_fts, 0, 5, 1), case_fts.doc_id", (match,))
                for doc_id, stamp in hits:
                    if doc_id in seen:
                        continue
                    doc = docs.get(doc_id)
                    if doc is None or doc.stamp != stamp:
                        partial = True
                        continue
                    if group and "/" in doc.rel and doc.rel.split("/", 1)[0].casefold() != group:
                        feature = features.get(doc.rel)
                        if feature is not None and str(feature.get("group") or "").casefold() != group:
                            continue
                    text = self._read(doc)
                    if text is None:
                        partial = True
                        continue
                    source = self._source(doc, features, text)
                    if group and source["group"].casefold() != group:
                        continue
                    if strict and any(term not in source["title"] and term not in text for term in han_terms):
                        continue
                    line, snippet = _snippet(text, pattern) or (None, source["title"])
                    results.append(self._result(doc, source, line=line, snippet=snippet))
                    sources.append(source)
                    seen.add(doc_id)
                    if len(results) == limit:
                        break
        return {"results": results, "sources": sources, "partial": partial}

    def _recent(self, args: dict) -> dict:
        query, limit = _query(args), _integer(args, "limit", 6, 1, MAX_HITS)
        executable = shutil.which("rg")
        if executable is None:
            raise _ToolError("rg_unavailable")
        mode = args.get("mode", "literal")
        if mode not in ("literal", "regex"):
            raise _ToolError("invalid_search_mode")
        docs = sorted(self._catalog(), key=lambda doc: (-doc.updated, doc.rel))
        snapshots, payload = [], bytearray()
        partial = len(docs) > MAX_RECENT_DOCS
        for doc in docs[:MAX_RECENT_DOCS]:
            if doc.size > MAX_RECENT_BYTES:
                partial = True
                continue
            text = self._read(doc)
            if text is None:
                partial = True
                continue
            # One input record per document so rg emits at most one hit per case.
            # NUL keeps literals from matching across physical line boundaries.
            record = (text if mode == "regex" else text.replace("\n", "\0")).encode("utf-8") + b"\n"
            if len(payload) + len(record) > MAX_RECENT_BYTES:
                partial = True
                break
            snapshots.append((doc, text))
            payload.extend(record)
        results, sources = [], []
        if not snapshots:
            return {"results": results, "sources": sources, "partial": partial}
        engine = ["--fixed-strings"] if mode == "literal" else ["--engine", "default"]
        command = [executable, "--no-config", "--text", *engine, "--ignore-case",
                   "--line-number", "--no-filename", "--color", "never", "--max-count", str(limit), "-e", query, "--", "-"]
        try:
            proc = subprocess.run(command, input=bytes(payload), stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=RG_TIMEOUT, check=False)
        except FileNotFoundError:
            raise _ToolError("rg_unavailable") from None
        except subprocess.TimeoutExpired:
            raise _ToolError("rg_timeout") from None
        if mode == "regex" and proc.returncode == 2:
            raise _ToolError("invalid_rg_regex: 使用 Rust 正则，无前后顾和反向引用")
        if proc.returncode not in {0, 1} or len(proc.stdout) > MAX_RECENT_BYTES + 16 * limit:
            raise _ToolError("rg_failed")
        features = self._features()
        if mode == "regex":
            ends = []
            for _, text in snapshots:
                ends.append((ends[-1] if ends else 0) + text.count("\n") + 1)
            matched = set()
            for row in proc.stdout.split(b"\n", limit)[:limit]:
                raw_number, _, raw_text = row.partition(b":")
                if not raw_number.isdigit() or len(raw_number) > 8:
                    continue
                number = int(raw_number)
                index = bisect.bisect_left(ends, number)
                if index >= len(snapshots) or index in matched:
                    continue
                matched.add(index)
                doc, text = snapshots[index]
                source = self._source(doc, features, text)
                line = number - (ends[index - 1] if index else 0)
                results.append(self._result(doc, source, line=line,
                                            snippet=raw_text.decode("utf-8", errors="replace")[:MAX_SNIPPET]))
                sources.append(source)
            return {"results": results, "sources": sources, "partial": partial}
        literal = re.compile(re.escape(query), re.I)
        seen = set()
        for row in proc.stdout.split(b"\n", limit)[:limit]:
            number = row.partition(b":")[0]
            if not number.isdigit() or len(number) > 3 or not 1 <= int(number) <= len(snapshots):
                continue
            doc, text = snapshots[int(number) - 1]
            match = _snippet(text, literal)
            if match is None or doc.doc_id in seen:
                continue
            seen.add(doc.doc_id)
            source = self._source(doc, features, text)
            line, snippet = match
            results.append(self._result(doc, source, line=line, snippet=snippet))
            sources.append(source)
        return {"results": results, "sources": sources, "partial": partial}

    def _list(self, args: dict) -> dict:
        offset = _integer(args, "offset", 0, 0, 2**31 - 1)
        limit = _integer(args, "limit", 20, 1, MAX_PAGE)
        title, category = (_string(args, key).casefold() for key in ("title", "category"))
        features = self._features()
        page, sources = [], []
        total = 0
        for doc in self._catalog():
            feature = features.get(doc.rel, {})
            fresh = feature.get("_case_mtime_ns") == doc.updated and feature.get("_case_size") == doc.size
            source = self._source(doc, features, "" if fresh else self._read(doc) or "")
            if title not in source["title"].casefold() or (category and category != source["group"].casefold()):
                continue
            if offset <= total < offset + limit:
                page.append(self._result(doc, source))
                sources.append(source)
            total += 1
        return {"documents": page, "sources": sources, "total": total,
                "next_offset": offset + limit if offset + limit < total else None}

    def _read_slice(self, args: dict) -> dict:
        doc_id = _string(args, "doc_id")
        if not re.fullmatch(r"[0-9a-f]{32}", doc_id):
            raise _ToolError("invalid_doc_id")
        start = _integer(args, "start_line", 1, 1, 2**31 - 1)
        end = _integer(args, "end_line", 2**32, start, 2**32)
        doc = next((doc for doc in self._catalog() if doc.doc_id == doc_id), None)
        if doc is None:
            raise _ToolError("doc_not_found")
        text = self._read(doc)
        if text is None:
            raise _ToolError("doc_unavailable")
        source = self._source(doc, self._features(), text)
        lines = text.split("\n")
        if lines[-1] == "":
            lines.pop()
        if start > len(lines):
            raise _ToolError("line_out_of_range")
        offset = _integer(args, "char_offset", 0, 0, MAX_DOC_BYTES)
        if offset and offset >= len(lines[start - 1]):
            raise _ToolError("char_offset_out_of_range")
        pieces = []
        remaining = _integer(args, "max_chars", MAX_READ_CHARS, 1, MAX_READ_CHARS)
        next_line, next_offset = start, offset
        for number in range(start, min(end, start + MAX_LINE_COUNT - 1, len(lines)) + 1):
            prefix = 1 if pieces else 0
            if remaining <= prefix:
                break
            text_at_line = lines[number - 1]
            begin = offset if number == start else 0
            take = min(len(text_at_line) - begin, remaining - prefix)
            pieces.append(text_at_line[begin:begin + take])
            remaining -= prefix + take
            if begin + take < len(text_at_line):
                next_line, next_offset = number, begin + take
                break
            next_line, next_offset = number + 1, 0
        last = start + len(pieces) - 1
        return {"document": self._result(doc, source), "sources": [source], "text": "\n".join(pieces),
                "sections": _sections(lines, start, last, source['path']),
                "start_line": start, "end_line": last, "total_lines": len(lines),
                "truncated": bool(next_offset) or last < min(end, len(lines)),
                "next_line": next_line if next_line <= len(lines) else None, "next_char_offset": next_offset}

    def _embedding_identity(self) -> str:
        if self.embedding is None:
            raise _ToolError("embeddings_unconfigured")
        identity = getattr(self.embedding, "identity", None)
        if not isinstance(identity, str) or not identity or len(identity) > 512:
            raise _ToolError("invalid_embedding_identity")
        return hashlib.sha256(identity.encode("utf-8", errors="surrogatepass")).hexdigest()

    @staticmethod
    def _card_fragment(doc: _Doc, features: dict) -> str:
        feature = features.get(doc.rel) or {}
        card = feature.get("card") or {}
        if not isinstance(card, dict):
            return ""
        lines = []
        for field in ("一句话", "简介", "关键词"):
            value = str(card.get(field) or "").strip()
            if value and "信息不足" not in value:
                lines.append(f"{field}：{value}")
        points = [str(item).strip() for item in (card.get("测试关注点") or [])
                  if str(item).strip() and "信息不足" not in str(item)]
        if points:
            lines.append("测试关注点：" + "；".join(points))
        modules = [str(item).strip() for item in (feature.get("modules") or []) if str(item).strip()]
        if modules:
            lines.append("模块：" + "、".join(modules[:20]))
        aliases = [str(item).strip() for item in (feature.get("aliases") or []) if str(item).strip()]
        if aliases:
            lines.append("别名：" + "、".join(aliases[:20]))
        if not lines:
            return ""
        return _mask("[功能卡摘要]\n" + "\n".join(lines))[:CHUNK_SIZE]

    def _collect_chunks(self, group: str = "") -> tuple[dict, dict, bool]:
        docs = sorted(self._catalog(), key=lambda doc: (-doc.updated, doc.rel))
        features = self._features()
        if group:
            group_cf = group.casefold()
            filtered = []
            for doc in docs:
                feature = features.get(doc.rel)
                if feature is not None and str(feature.get("group") or "").casefold() != group_cf:
                    continue
                filtered.append(doc)
            docs = filtered
        partial = len(docs) > MAX_SEMANTIC_DOCS
        sources = {}
        chunks = {}
        for doc in docs[:MAX_SEMANTIC_DOCS]:
            text = self._read(doc)
            if text is None:
                partial = True
                continue
            source = self._source(doc, features, text)
            if group and source["group"].casefold() != group.casefold():
                continue
            sources[doc.doc_id] = source
            card_fragment = self._card_fragment(doc, features)
            if card_fragment:
                content = source["title"] + "\n" + card_fragment
                chunks[(doc.doc_id, -1)] = (doc, 1, card_fragment, content, _digest(content))
            line = 1
            doc_chunks = min(CHUNKS_PER_DOC, max(1, (len(text) + CHUNK_SIZE - 1) // CHUNK_SIZE))
            for number in range(doc_chunks):
                fragment = text[number * CHUNK_SIZE:(number + 1) * CHUNK_SIZE]
                if fragment.strip():
                    content = source["title"] + "\n" + fragment
                    chunks[(doc.doc_id, number)] = (doc, line, fragment, content, _digest(content))
                line += fragment.count("\n")
            partial |= len(text) > CHUNKS_PER_DOC * CHUNK_SIZE
        return sources, chunks, partial

    def _load_cached_vectors(self, db: sqlite3.Connection, identity: str, chunks: dict) -> dict:
        cached = {}
        need_sql = False
        with self._cache_lock:
            for key, item in chunks.items():
                hit = self._vector_cache.get((identity, key[0], key[1]))
                if hit is not None and hit[0] == item[4]:
                    cached[key] = hit[1]
                else:
                    need_sql = True
        if need_sql:
            loaded = {}
            for doc_id, number, digest, blob in db.execute(
                "SELECT doc_id, chunk, digest, vector FROM vectors WHERE identity = ?", (identity,)
            ):
                key = (doc_id, number)
                if key in chunks and chunks[key][4] == digest and 0 < len(blob) <= MAX_DIMENSIONS * 4 and len(blob) % 4 == 0:
                    vec = struct.unpack(f"<{len(blob) // 4}f", blob)
                    cached[key] = vec
                    loaded[(identity, doc_id, number)] = (digest, vec)
            if loaded:
                with self._cache_lock:
                    self._vector_cache.update(loaded)
        return cached

    def preindex_vectors(self, batch_size: int = 8) -> dict:
        """Warm the SQLite and in-memory vector cache in the background."""
        if self.embedding is None:
            return {"indexed": 0, "total": 0, "added": 0}
        if not self._preindex_lock.acquire(blocking=False):
            return {"indexed": 0, "total": 0, "added": 0, "busy": True}
        self._preindexing.set()
        added = 0
        try:
            identity = self._embedding_identity()
            _, chunks, _ = self._collect_chunks()
            if not chunks:
                return {"indexed": 0, "total": 0, "added": 0}
            with closing(self._connect()) as db:
                with db:
                    db.execute("CREATE TABLE IF NOT EXISTS vectors (identity TEXT, doc_id TEXT, chunk INTEGER, "
                               "digest TEXT, vector BLOB, PRIMARY KEY(identity, doc_id, chunk))")
                cached = self._load_cached_vectors(db, identity, chunks)
                missing = [key for key in sorted(chunks, key=lambda key: (key[1], key[0])) if key not in cached]
                step = min(max(1, batch_size), NEW_CHUNKS_PER_QUERY)
                consecutive_failures = 0
                for offset in range(0, len(missing), step):
                    batch = missing[offset:offset + step]
                    vectors = None
                    for attempt in range(3):
                        try:
                            vectors = _vectors(self.embedding.embed([chunks[key][3] for key in batch]), len(batch))
                            break
                        except EmbeddingError:
                            if attempt < 2:
                                time.sleep(1.5 * (attempt + 1))
                    if vectors is None:
                        consecutive_failures += 1
                        if consecutive_failures >= 5:
                            break
                        continue
                    consecutive_failures = 0
                    with db:
                        new_mem = {}
                        for key, vector in zip(batch, vectors):
                            unit = _unit(vector)
                            cached[key] = unit
                            new_mem[(identity, key[0], key[1])] = (chunks[key][4], unit)
                            blob = struct.pack(f"<{len(unit)}f", *unit)
                            db.execute("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?, ?)",
                                       (identity, *key, chunks[key][4], blob))
                        with self._cache_lock:
                            self._vector_cache.update(new_mem)
                    added += len(batch)
            return {"indexed": len(cached), "total": len(chunks), "added": added}
        finally:
            self._preindexing.clear()
            self._preindex_lock.release()

    def _semantic(self, args: dict, diagnostics: dict) -> dict:
        query, limit = _query(args), _integer(args, "limit", 6, 1, MAX_HITS)
        group = _string(args, "group")
        if self._reranker is None:
            return self._semantic_candidates(query, limit, group)
        candidates = self._semantic_candidates(query, self._reranker.candidate_k, group)
        return self._rerank_candidates(query, candidates, limit, diagnostics)

    def _semantic_candidates(self, query: str, limit: int, group: str) -> dict:
        identity = self._embedding_identity()
        sources, chunks, partial = self._collect_chunks(group)
        if not chunks:
            return {"results": [], "sources": [], "indexed_chunks": 0, "total_chunks": 0, "partial": partial}
        with closing(self._connect()) as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS vectors (identity TEXT, doc_id TEXT, chunk INTEGER, "
                           "digest TEXT, vector BLOB, PRIMARY KEY(identity, doc_id, chunk))")
            cached = self._load_cached_vectors(db, identity, chunks)
            missing = [key for key in sorted(chunks, key=lambda key: (key[1], key[0])) if key not in cached]
            batch = [] if self._preindexing.is_set() else missing[:NEW_CHUNKS_PER_QUERY]
            try:
                vectors = _vectors(self.embedding.embed([query] + [chunks[key][3] for key in batch]), len(batch) + 1)
            except EmbeddingError as exc:
                if batch and str(exc) == "embedding_timeout" and cached:
                    batch = []
                    try:
                        vectors = _vectors(self.embedding.embed([query]), 1)
                    except Exception:
                        raise _ToolError("embedding_failed") from None
                else:
                    raise _ToolError("embedding_failed") from None
            except Exception:
                raise _ToolError("embedding_failed") from None
            needle = _unit(vectors[0])
            if batch:
                with db:
                    new_mem = {}
                    for key, vector in zip(batch, vectors[1:]):
                        unit = _unit(vector)
                        cached[key] = unit
                        new_mem[(identity, key[0], key[1])] = (chunks[key][4], unit)
                        blob = struct.pack(f"<{len(needle)}f", *unit)
                        db.execute("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?, ?)",
                                   (identity, *key, chunks[key][4], blob))
                    with self._cache_lock:
                        self._vector_cache.update(new_mem)
            # If dimensions change for the same configured identity, re-index on the next call.
            bad_keys = [key for key, vector in cached.items()
                        if len(vector) != len(needle) or not all(map(math.isfinite, vector))]
            if bad_keys:
                with db:
                    for key in bad_keys:
                        db.execute("DELETE FROM vectors WHERE identity = ? AND doc_id = ? AND chunk = ? AND digest = ?",
                                   (identity, *key, chunks[key][4]))
                        del cached[key]
                with self._cache_lock:
                    for key in bad_keys:
                        self._vector_cache.pop((identity, key[0], key[1]), None)
        best = {}
        for key, vector in cached.items():
            doc_id, _ = key
            score = sum(a * b for a, b in zip(vector, needle))
            if score > 0 and (doc_id not in best or score > best[doc_id][0]):
                best[doc_id] = (score, key)
        results, matched_sources = [], []
        for doc_id, (score, key) in sorted(best.items(), key=lambda item: (-item[1][0], item[0]))[:limit]:
            doc, line, fragment, _, _ = chunks[key]
            source = sources[doc_id]
            results.append(self._result(doc, source, score=round(min(score, 1.0), 6), line=line,
                                        snippet=fragment[:MAX_SNIPPET].strip()))
            matched_sources.append(source)
        return {"results": results, "sources": matched_sources, "indexed_chunks": len(cached),
                "total_chunks": len(chunks), "partial": partial or len(cached) < len(chunks)}
