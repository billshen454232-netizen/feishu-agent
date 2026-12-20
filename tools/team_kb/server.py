#!/usr/bin/env python3
"""Team knowledge base service: server-side search and web upload (design: docs/superpowers/specs/2026-11-10-team-knowledge-base.md).

    server.py --root /opt/team-kb [--port 8091]

Listens on 127.0.0.1 only; nginx serves the static site and forwards /api/ here. Intranet, no login (owner's
decision 2026-11-10); every upload is recorded in the knowledge base's local git with the uploader as author.
Standard library only, Python 3.9+.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import inspect
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse, urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ad_auth  # noqa: E402
import build_site  # noqa: E402
import cards  # noqa: E402
import gap_coverage  # noqa: E402
import nightly_audit  # noqa: E402
import normalize  # noqa: E402
import pi_context  # noqa: E402
import pi_qa  # noqa: E402
import qa  # noqa: E402
import qa_vector_store  # noqa: E402
import snapshots  # noqa: E402
import split_upload  # noqa: E402
import table_qa  # noqa: E402

logger = logging.getLogger("team-kb")

ENTRY_PAGES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/upload.html": "upload.html",
    "/audit-confirm.html": "audit-confirm.html",
    "/workbench.html": "workbench.html",
}


_CSS_COMMENT = rb"/\*.*?\*/"
_CSS_STRING = rb'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')'''
_CSS_SPACE = rb"(?:\s|" + _CSS_COMMENT + rb")*"
# Match comments and strings too, so text resembling an import inside them is left alone.
_CSS_IMPORT_OR_LITERAL = re.compile(
    rb"@import" + _CSS_SPACE
    + rb"(?:url\(" + _CSS_SPACE + rb"(?P<url>" + _CSS_STRING + rb"|(?:\\.|[^\s\\()'\"])+)"
    + _CSS_SPACE + rb"\)|(?P<string>" + _CSS_STRING + rb"))"
    + rb"(?:" + _CSS_COMMENT + rb"|" + _CSS_STRING + rb"|[^;{}'\"/]|/(?!\*))*;"
    + rb"|" + _CSS_COMMENT + rb"|" + _CSS_STRING,
    re.IGNORECASE | re.DOTALL,
)
_GOOGLE_FONTS_URL = re.compile(rb"https?://fonts\.googleapis\.com(?:[/?#]|$)", re.IGNORECASE)


def _strip_external_font_imports(site: Path) -> None:
    def strip_import(match: re.Match[bytes]) -> bytes:
        url = match["url"] or match["string"]
        if url and _GOOGLE_FONTS_URL.match(url.strip(b"'\"")):
            return b""
        return match[0]

    assets = site / "_assets"
    try:
        stylesheets = list(assets.iterdir())
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("Could not scan CSS assets in %s: %s", assets, exc)
        return

    for path in stylesheets:
        if path.suffix.lower() != ".css":
            continue
        try:
            if not path.is_file():
                continue
            data = path.read_bytes()
            cleaned = _CSS_IMPORT_OR_LITERAL.sub(strip_import, data)
            if cleaned != data:
                path.write_bytes(cleaned)
                logger.info("Removed Google Fonts imports from %s", path)
        except OSError as exc:
            logger.warning("Could not strip Google Fonts imports from %s: %s", path, exc)


def _sync_entry_pages(site: Path, include_audit_confirm: bool = False) -> None:
    """Keep static entry HTML pages inside <kb_root>/site synchronized for nginx static serving."""
    site.mkdir(parents=True, exist_ok=True)
    src_dir = Path(__file__).resolve().parent
    for filename in sorted(set(ENTRY_PAGES.values())):
        dst = site / filename
        if filename == "audit-confirm.html" and not include_audit_confirm:
            if dst.exists():
                dst.unlink()
            continue
        src = src_dir / filename
        if not src.is_file():
            continue
        data = src.read_bytes()
        if not dst.is_file() or dst.read_bytes() != data:
            dst.write_bytes(data)
    _strip_external_font_imports(site)


DEFAULT_GROUPS = ("系统组", "赛季组", "国服", "其他")
GROUP_NAME = re.compile(r"[0-9A-Za-z_·一-龥][0-9A-Za-z_·一-龥 -]{0,19}")
NAME = re.compile(r"^[0-9A-Za-z_·一-龥]{1,20}$")
FILE_NAME = re.compile(r'^[^/\\:*?"<>|]{1,80}\.md$')
DIR_SEGMENT = re.compile(r'^[^/\\:*?"<>|.\x00-\x1f][^/\\:*?"<>|\x00-\x1f]{0,79}$')
MAX_PATH_DEPTH = 5
MAX_REL_PATH_CHARS = 220
MAX_FILE_BYTES = 3 * 1024 * 1024
MAX_FILES = 20
MAX_BODY_BYTES = 45 * 1024 * 1024
MAX_QA_IMPORT_BODY = 4 * ((10 * 1024 * 1024 + 2) // 3) + 65536
QA_XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
WORKBENCH_QA_PATHS = {
    "GET": r"qa(?:/export)?",
    "POST": r"qa/(?:import|archive-imported|[^/]+/(?:correct|draft|archive|feedback|dismiss|restore))",
    "PUT": r"qa-archive/[0-9]+",
    "DELETE": r"(?:qa/[^/]+|qa-archive/[0-9]+)",
}
WORKBENCH_QA_ERRORS = {400: "问答请求有误", 404: "问答不存在", 409: "问答状态已变化，请刷新后重试",
                       502: "网关问答操作失败", 503: "网关问答服务不可用"}
MAX_ADVISE_BYTES = 64 * 1024
MAX_QUERY = 50
REVIEW_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")
SYNC_INTERVAL_SECONDS = 15


class SearchIndex:
    """In-memory rows of every case table plus one entry per feature; rebuilt after each upload."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self.features: List[Dict] = []
        self.rows: List[Dict] = []
        self.qa = qa.QAIndex([], [])

    def load(self) -> None:
        features, rows, qa_features = [], [], []
        cases, cards = self._root / "cases", self._root / "cards"
        for path in sorted(cases.rglob("*.md")):
            rel = path.relative_to(cases).as_posix()
            info = path.stat()
            meta, body = build_site.parse_frontmatter(path.read_text(encoding="utf-8"))
            card_path = cards / rel
            card = build_site.parse_card(card_path.read_text(encoding="utf-8")) if card_path.is_file() else {}
            title = meta.get("title") or path.stem
            one = card.get("一句话", "")
            one = "" if build_site.missing(one) else one
            keywords = card.get("关键词", "")
            keywords = "" if build_site.missing(keywords) else keywords
            aliases = [str(a).strip() for a in (meta.get("aliases") or []) if str(a).strip()]
            features.append({
                "path": rel, "title": title, "owner": meta.get("owner", ""), "group": rel.split("/")[0],
                "cases": int(meta.get("case_count") or 0), "summary": one, "aliases": aliases,
                "_updated_at": _stamp_epoch(meta.get("uploaded_at", "")),
                "_text": " ".join([title, " ".join(aliases), keywords, one, " ".join(meta.get("modules") or []), meta.get("owner", "")]).lower(),
                "_title": title.lower(),
                "_aliases": " ".join(aliases).lower(),
            })
            qa_features.append(dict(features[-1], card=card, modules=meta.get("modules") or [],
                                    _case_mtime_ns=info.st_mtime_ns, _case_size=info.st_size))
            rows.extend(self._rows(rel, title, meta.get("owner", ""), body))
        self.features, self.rows, self.qa = features, rows, qa.QAIndex(qa_features, rows)
        logger.warning("search index loaded: %s features, %s rows", len(features), len(rows))

    @staticmethod
    def _clean_md_text(text: str) -> str:
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"`([^`]+)`", r"\1", text)
        return re.sub(r"[ \t]+", " ", text).strip()

    @classmethod
    def _prose_rows(cls, rel: str, title: str, owner: str, body: str) -> List[Dict]:
        rows: List[Dict] = []
        lines = body.splitlines()
        heading_stack: List[Tuple[int, str]] = []
        buf: List[str] = []
        buf_chars = 0
        in_table = False
        in_case_table = False
        seen_first_h1 = False

        def section_label() -> str:
            if not heading_stack:
                return ""
            joined = " / ".join(h for _, h in heading_stack[-2:])
            return joined if len(joined) <= 80 else heading_stack[-1][1][:80]

        def flush_buf() -> None:
            nonlocal buf, buf_chars
            if not buf:
                return
            sec = section_label()
            leaf = heading_stack[-1][1] if heading_stack else buf[0]
            joined = " ".join(buf)
            rows.append({
                "path": rel,
                "title": title,
                "owner": owner,
                "module": sec or "正文",
                "level": "",
                "item": joined[:160],
                "expected": "",
                "find": leaf[:40],
                "_body": "\n".join(buf),
                "_text": (title + " " + sec + " " + joined).lower(),
            })
            buf = []
            buf_chars = 0

        for idx, line in enumerate(lines):
            stripped = line.strip()
            if line.lstrip().startswith("|"):
                if not in_table:
                    flush_buf()
                    in_table = True
                    if idx + 1 < len(lines) and normalize.SEP.match(lines[idx + 1]):
                        header_cells = normalize.cells(line)
                        in_case_table = "预期结果" in header_cells
                        continue
                    in_case_table = False
                if in_case_table or normalize.SEP.match(line):
                    continue
                cells = [cls._clean_md_text(c) for c in normalize.cells(line) if c.strip()]
                if cells:
                    sec = section_label()
                    row_text = " | ".join(cells)
                    anchor = next((c for c in cells if len(c) >= 2 and c != "-"), cells[0])
                    rows.append({
                        "path": rel,
                        "title": title,
                        "owner": owner,
                        "module": sec or "正文表格",
                        "level": "",
                        "item": row_text[:160],
                        "expected": "",
                        "find": anchor[:40],
                        "_text": (title + " " + sec + " " + row_text).lower(),
                    })
                continue

            in_table = False
            in_case_table = False

            heading_match = re.match(r"^(#{1,4})[ \t]+(.+?)\s*$", stripped)
            if heading_match:
                flush_buf()
                level = len(heading_match.group(1))
                htext = cls._clean_md_text(heading_match.group(2))
                if level == 1 and not seen_first_h1:
                    seen_first_h1 = True
                    continue
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                if htext:
                    heading_stack.append((level, htext))
                continue

            if not stripped:
                continue

            clean = re.sub(r"^(?:[-*+]\s+|>\s+)", "", stripped)
            clean = cls._clean_md_text(clean)
            if not clean or re.match(r"^来源：.*本组\s*\d+\s*条", clean):
                continue
            if buf_chars + len(clean) > 1200 and buf:
                flush_buf()
            buf.append(clean)
            buf_chars += len(clean) + 1

        flush_buf()
        return rows

    @classmethod
    def _rows(cls, rel: str, title: str, owner: str, body: str) -> List[Dict]:
        rows = []
        for record in normalize.case_records(body):
            item = record.get("测试项") or record.get("执行步骤") or ""
            rows.append({
                "path": rel, "title": title, "owner": owner,
                "module": " / ".join(v for v in (record.get("模块", ""), record.get("二级模块", "")) if v),
                "level": record.get("分级", ""), "item": item[:160], "expected": record.get("预期结果", "")[:160],
                "find": item[:40],
                "_text": (title + " " + " ".join(record.values())).lower(),  # feature name counts too
            })
        if not rows:
            rows.extend(cls._prose_rows(rel, title, owner, body))
        return rows

    def search(self, query: str, limit: int = 40) -> Dict:
        query = query.strip().lower()[:MAX_QUERY]
        terms = [t for t in query.split() if t]
        if not terms:
            return {"query": query, "features": [], "rows": []}
        grams = []
        for term in terms:
            grams.extend([term] if len(term) <= 2 else [term[i:i + 2] for i in range(len(term) - 1)])

        def score(text: str, title: str = "", aliases: str = "") -> float:
            if all(t in text for t in terms):
                title_hit = 30 if any(t in title for t in terms) else (20 if aliases and any(t in aliases for t in terms) else 0)
                return 100.0 + (50 if query in text else 0) + title_hit
            hit = sum(1 for g in grams if g in text)
            coverage = hit / len(grams)
            return coverage * 60 if coverage >= 0.6 else 0.0

        features = []
        for feature in self.features:
            value = score(feature["_text"], feature["_title"], feature.get("_aliases", ""))
            if value:
                features.append((value, feature))
        rows = []
        for row in self.rows:
            value = score(row["_text"], row["title"].lower(), row.get("module", "").lower())
            if value:
                rows.append((value + {"P0": 3, "P1": 2, "P2": 1}.get(row["level"], 0), row))
        features.sort(key=lambda item: -item[0])
        rows.sort(key=lambda item: -item[0])

        def format_row(row: Dict) -> Dict:
            out = {k: v for k, v in row.items() if not k.startswith("_")}
            body_text = row.get("_body")
            if body_text and not all(t in out["module"].lower() for t in terms):
                best_line = ""
                best_hits = 0
                for raw_line in body_text.splitlines():
                    low = raw_line.lower()
                    hits = sum(1 for t in terms if t in low)
                    if hits > best_hits:
                        best_hits = hits
                        best_line = raw_line
                if best_line:
                    out["item"] = best_line[:160]
                    out["find"] = best_line[:40]
            return out

        public = lambda item: {k: v for k, v in item.items() if not k.startswith("_")}  # noqa: E731
        return {
            "query": query, "terms": terms,
            "features": [public(f) for _, f in features[:10]],
            "rows": [format_row(r) for _, r in rows[:limit]],
            "row_total": len(rows),
        }


class KnowledgeBase:
    def __init__(
        self,
        root: Path,
        public_url: str = "",
        *,
        require_review: bool = True,
        backup_root: Optional[Path] = None,
    ) -> None:
        self.root = root
        self.public_url = public_url.rstrip("/")
        self.require_review = require_review
        self.index = SearchIndex(root)
        self.lock = threading.Lock()
        self.cards: Optional["CardWorker"] = None  # set when an AI is configured
        self.ai: Optional["cards.CardAI"] = None  # answers Feishu questions; None = list the best features only
        self.ai_config_path: Optional[Path] = None
        self._ai_lock = threading.Lock()
        self._on_index_loaded = None
        self.coverage_queue: Optional[gap_coverage.CoverageQueue] = None
        self._tools_lock = threading.Lock()
        self._wiki_tools = None
        self._wiki_index = None
        self._wiki_embedding = None
        self._wiki_reranker_key = None
        self.qa_vectors: Optional[qa_vector_store.QaVectorStore] = None
        self.snapshots = snapshots.SnapshotManager(
            self.root,
            backup_root=backup_root,
            lock=self.lock,
            reload_fn=self._reload_index,
            post_restore_fn=self._after_restore,
        )

    def _after_restore(self) -> None:
        if self.qa_vectors is not None:
            self.qa_vectors.clear_failure_cache()

    def wiki_tools(self, embedding=None, *, ai=None):
        from reranker import Reranker
        from wiki_tools import WikiTools

        with self._tools_lock:
            index = self.index.qa
            reranker = Reranker.from_config(getattr(ai if ai is not None else self.ai, "pi_reranker", None))
            reranker_key = reranker.config_key if reranker is not None else None
            if (self._wiki_tools is None or self._wiki_index is not index
                    or getattr(self._wiki_embedding, "identity", None) != getattr(embedding, "identity", None)
                    or self._wiki_reranker_key != reranker_key):
                self._wiki_tools = WikiTools(self.root, index, embedding, reranker=reranker)
                self._wiki_index = index
                self._wiki_embedding = embedding
                self._wiki_reranker_key = reranker_key
            return self._wiki_tools

    def _reload_index(self) -> None:
        self.index.load()
        if self._on_index_loaded is not None:
            self._on_index_loaded()

    @staticmethod
    def _normalize_api_base(raw_url: str) -> str:
        url = str(raw_url or "").strip().rstrip("/")
        for suffix in ("/chat/completions", "/responses", "/messages", "/models"):
            if url.endswith(suffix):
                url = url[: -len(suffix)].rstrip("/")
                break
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username is not None or parsed.password is not None:
            raise ValueError("API 链接必须是以 http:// 或 https:// 开头的合法地址")
        if parsed.query or parsed.fragment:
            raise ValueError("API 链接不能包含查询参数或锚点")
        return url

    @classmethod
    def _channel_fingerprint(cls, base_url: str, api_key: str) -> str:
        clean = cls._normalize_api_base(base_url) if base_url else ""
        return hashlib.sha256(f"{clean}\0{api_key}".encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def _mask_key(api_key: str) -> str:
        key = str(api_key or "").strip()
        if len(key) <= 6:
            return "***"
        if len(key) <= 10:
            return f"{key[:2]}***{key[-2:]}"
        return f"{key[:4]}***{key[-4:]}"

    @classmethod
    def _sanitize_list(cls, roster: List[Dict], *, include_channel: bool = False) -> List[Dict]:
        items: List[Dict] = []
        for m in roster:
            if not isinstance(m, dict) or not m.get("model"):
                continue
            entry: Dict = {
                "model": str(m.get("model") or ""),
                "priority": int(m.get("priority", 0)),
                "enabled": m.get("enabled", True) is not False,
            }
            if include_channel:
                url = str(m.get("base_url") or "").strip()
                key = str(m.get("api_key") or "").strip()
                if url and key:
                    try:
                        entry["channel_id"] = cls._channel_fingerprint(url, key)
                    except ValueError:
                        entry["channel_id"] = cls._channel_fingerprint("", key)
                    entry["source"] = urlsplit(url).netloc or ""
                entry["provider"] = str(m.get("provider") or "openai_compatible")
            items.append(entry)
        return items

    @classmethod
    def _collect_channels_from_data(cls, data: Dict) -> Tuple[List[Dict], Dict[str, Dict[str, str]]]:
        raw_entries: List[Dict] = []
        if isinstance(data.get("models"), list):
            raw_entries.extend(m for m in data["models"] if isinstance(m, dict))
        pi_cfg = data.get("pi") if isinstance(data.get("pi"), dict) else {}
        conc_raw = pi_cfg.get("channel_concurrency") if isinstance(pi_cfg.get("channel_concurrency"), dict) else {}
        for pool_name in ("subagents", "nightly_audit"):
            pool_raw = pi_cfg.get(pool_name) if isinstance(pi_cfg.get(pool_name), dict) else {}
            if isinstance(pool_raw.get("models"), list):
                raw_entries.extend(m for m in pool_raw["models"] if isinstance(m, dict))
        channels_out: List[Dict] = []
        secret_map: Dict[str, Dict[str, str]] = {}
        for m in raw_entries:
            url = str(m.get("base_url") or "").strip()
            key = str(m.get("api_key") or "").strip()
            if not url or not key:
                continue
            try:
                clean = cls._normalize_api_base(url)
                cid = cls._channel_fingerprint(clean, key)
            except ValueError:
                clean = url.rstrip("/")
                cid = cls._channel_fingerprint("", key)
            if cid not in secret_map:
                secret_map[cid] = {"base_url": clean, "api_key": key, "provider": "openai_compatible"}
                entry_out = {
                    "channel_id": cid,
                    "label": urlsplit(clean).netloc or clean,
                    "endpoint": clean,
                    "key_hint": cls._mask_key(key),
                    "provider": "openai_compatible",
                }
                cap = conc_raw.get(cid)
                if type(cap) is int and 1 <= cap <= 128:
                    entry_out["concurrency"] = cap
                channels_out.append(entry_out)
        return channels_out, secret_map

    def sanitized_models(self) -> List[Dict]:
        """Return main model names, priorities, and enabled flags without leaking keys or URLs."""
        ai = self.ai
        if ai is None:
            return []
        roster = getattr(ai, "all_models", None) or getattr(ai, "models", None) or []
        return self._sanitize_list(roster, include_channel=False)

    def sanitized_model_pools(self) -> Dict:
        """Return sanitized rosters and channel summaries for all Wiki AI pools."""
        ai = self.ai
        if ai is None:
            return {"pools": {"main": [], "subagents": [], "nightly_audit": []}, "channels": [], "embedding_model": ""}
        sub = getattr(ai, "pi_subagents", None)
        sub_roster = (getattr(sub, "all_models", None) or getattr(sub, "_models", None) or []) if sub is not None else []
        na = getattr(ai, "pi_nightly_audit", None) or {}
        na_roster = na.get("all_models") or na.get("models") or []
        emb = getattr(ai, "pi_embedding", None) or {}
        channels: List[Dict] = []
        if self.ai_config_path is not None and self.ai_config_path.is_file():
            try:
                data = json.loads(self.ai_config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    channels, _ = self._collect_channels_from_data(data)
            except (OSError, ValueError):
                channels = []
        if not channels:
            fake_data = {
                "models": getattr(ai, "all_models", None) or getattr(ai, "models", None) or [],
                "pi": {
                    "subagents": {"models": list(sub_roster)},
                    "nightly_audit": {"models": list(na_roster)},
                    "channel_concurrency": dict(getattr(ai, "pi_channel_concurrency", None) or {}),
                },
            }
            channels, _ = self._collect_channels_from_data(fake_data)
        return {
            "pools": {
                "main": self._sanitize_list(getattr(ai, "all_models", None) or getattr(ai, "models", None) or [], include_channel=True),
                "subagents": self._sanitize_list(list(sub_roster), include_channel=True),
                "nightly_audit": self._sanitize_list(list(na_roster), include_channel=True),
            },
            "channels": channels,
            "embedding_model": str(emb.get("model") or ""),
            "worker_concurrency": QuestionPoller.WORKERS,
        }

    def apply_model_overrides(self, overrides, *, new_channels: Optional[Dict] = None,
                              channel_concurrency: Optional[Dict] = None) -> bool:
        """Apply pool additions, removals, priority & enabled updates to ``ai_config_path`` and hot-reload."""
        if not overrides or self.ai_config_path is None or not self.ai_config_path.is_file():
            return False
        conc_spec = channel_concurrency
        if isinstance(overrides, list):
            legacy_mode = True
            pool_overrides = {"main": overrides}
        elif isinstance(overrides, dict):
            legacy_mode = False
            pool_overrides = {
                key: val for key, val in overrides.items()
                if key in ("main", "subagents", "nightly_audit") and isinstance(val, list)
            }
            if conc_spec is None and isinstance(overrides.get("channel_concurrency"), dict):
                conc_spec = overrides.get("channel_concurrency")
        else:
            return False
        if not pool_overrides and conc_spec is None:
            return False

        def apply_legacy_entries(entries: List[Dict], spec_list: List[Dict]) -> bool:
            by_name = {
                str(o.get("model") or ""): o
                for o in spec_list
                if isinstance(o, dict) and str(o.get("model") or "").strip()
            }
            updated = False
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                spec = by_name.get(str(entry.get("model") or ""))
                if not spec:
                    continue
                new_prio = int(spec.get("priority", entry.get("priority", 0)))
                new_enabled = bool(spec.get("enabled", True))
                if entry.get("priority") != new_prio or (entry.get("enabled", True) is not False) != new_enabled:
                    entry["priority"] = new_prio
                    entry["enabled"] = new_enabled
                    updated = True
            return updated

        def rebuild_pool_entries(existing: List[Dict], spec_list: List[Dict], channel_secrets: Dict[str, Dict[str, str]],
                                 *, allow_empty: bool) -> Tuple[List[Dict], bool]:
            if not spec_list and not allow_empty:
                return existing, False
            by_key: Dict[Tuple[str, str], Dict] = {}
            by_name: Dict[str, Dict] = {}
            for item in existing:
                if not isinstance(item, dict) or not item.get("model"):
                    continue
                mname = str(item.get("model") or "")
                url = str(item.get("base_url") or "").strip()
                key = str(item.get("api_key") or "").strip()
                cid = self._channel_fingerprint(url, key) if (url and key) else ""
                by_key.setdefault((mname, cid), dict(item))
                by_name.setdefault(mname, dict(item))
            rebuilt: List[Dict] = []
            seen: set = set()
            for spec in spec_list:
                if not isinstance(spec, dict):
                    continue
                name = str(spec.get("model") or "").strip()
                if not name:
                    continue
                cid = str(spec.get("channel_id") or "").strip()
                prio = int(spec.get("priority", 0))
                enabled = bool(spec.get("enabled", True))
                base_item = None
                if cid and (name, cid) in by_key:
                    base_item = dict(by_key[(name, cid)])
                elif cid and cid in channel_secrets:
                    ch = channel_secrets[cid]
                    base_item = {"model": name, "base_url": ch["base_url"], "api_key": ch["api_key"]}
                elif name in by_name:
                    base_item = dict(by_name[name])
                if base_item is None:
                    continue
                actual_cid = cid or self._channel_fingerprint(str(base_item.get("base_url") or ""), str(base_item.get("api_key") or ""))
                if (name, actual_cid) in seen:
                    continue
                seen.add((name, actual_cid))
                base_item["priority"] = prio
                base_item["enabled"] = enabled
                spec_prov = str(spec.get("provider") or "").strip()
                if spec_prov in ("openai_compatible", "openai_responses", "claude_messages"):
                    base_item["provider"] = spec_prov
                rebuilt.append(base_item)
            if not rebuilt and not allow_empty:
                return existing, False
            if rebuilt and not any(m.get("enabled", True) is not False for m in rebuilt):
                return existing, False
            rebuilt.sort(key=lambda m: (-int(m.get("priority", 0)), str(m.get("model") or "")))
            return rebuilt, rebuilt != existing

        with self._ai_lock:
            old_ai = self.ai
            raw = self.ai_config_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            _, channel_secrets = self._collect_channels_from_data(data)
            cid_alias: Dict[str, str] = {}
            if isinstance(new_channels, dict):
                for cid, ch in new_channels.items():
                    if isinstance(ch, dict) and ch.get("base_url") and ch.get("api_key"):
                        try:
                            clean = self._normalize_api_base(str(ch["base_url"]))
                        except ValueError:
                            continue
                        key = str(ch["api_key"]).strip()
                        actual_cid = self._channel_fingerprint(clean, key)
                        secret_entry = {"base_url": clean, "api_key": key, "provider": "openai_compatible"}
                        channel_secrets[str(cid)] = secret_entry
                        channel_secrets[actual_cid] = secret_entry
                        cid_alias[str(cid)] = actual_cid
            changed = False
            if legacy_mode:
                if "main" in pool_overrides and isinstance(data.get("models"), list):
                    changed |= apply_legacy_entries(data["models"], pool_overrides["main"])
            else:
                if "main" in pool_overrides and isinstance(data.get("models"), list):
                    rebuilt, pool_changed = rebuild_pool_entries(
                        data["models"], pool_overrides["main"], channel_secrets, allow_empty=False,
                    )
                    if pool_changed:
                        data["models"] = rebuilt
                        changed = True
                # Patch only the managed keys of the persisted Pi config, preserving pi.reranker.
                pi_cfg = data.setdefault("pi", {}) if isinstance(data.get("pi"), dict) or "pi" not in data else {}
                if isinstance(pi_cfg, dict):
                    if "subagents" in pool_overrides:
                        sub_cfg = pi_cfg.setdefault("subagents", {})
                        if isinstance(sub_cfg, dict):
                            cur_sub = sub_cfg.get("models") if isinstance(sub_cfg.get("models"), list) else []
                            rebuilt, pool_changed = rebuild_pool_entries(
                                cur_sub, pool_overrides["subagents"], channel_secrets, allow_empty=False,
                            )
                            if pool_changed:
                                sub_cfg["models"] = rebuilt
                                changed = True
                    if "nightly_audit" in pool_overrides:
                        na_cfg = pi_cfg.setdefault("nightly_audit", {})
                        if isinstance(na_cfg, dict):
                            cur_na = na_cfg.get("models") if isinstance(na_cfg.get("models"), list) else []
                            rebuilt, pool_changed = rebuild_pool_entries(
                                cur_na, pool_overrides["nightly_audit"], channel_secrets, allow_empty=True,
                            )
                            if pool_changed:
                                na_cfg["models"] = rebuilt
                                changed = True
                    if isinstance(conc_spec, dict):
                        next_conc: Dict[str, int] = {}
                        for raw_cid, raw_val in conc_spec.items():
                            resolved_cid = cid_alias.get(str(raw_cid), str(raw_cid).strip())
                            if not resolved_cid or raw_val is None or raw_val == "":
                                continue
                            if type(raw_val) is int and 1 <= raw_val <= 128:
                                next_conc[resolved_cid] = raw_val
                        prev_conc = pi_cfg.get("channel_concurrency") if isinstance(pi_cfg.get("channel_concurrency"), dict) else {}
                        if next_conc != prev_conc:
                            if next_conc:
                                pi_cfg["channel_concurrency"] = next_conc
                            else:
                                pi_cfg.pop("channel_concurrency", None)
                            changed = True
            if changed:
                tmp = self.ai_config_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                tmp.replace(self.ai_config_path)
            existing_sub = getattr(old_ai, "pi_subagents", None) if old_ai is not None else None
            pi_after = data.get("pi") if isinstance(data.get("pi"), dict) else {}
            new_ai = cards.CardAI.from_file(str(self.ai_config_path), init_subagents=(existing_sub is None))
            if new_ai is not None:
                if existing_sub is not None:
                    sub_models = [
                        m for m in ((pi_after.get("subagents") or {}).get("models") or [])
                        if isinstance(m, dict) and m.get("api_key") and m.get("model")
                        and str(m.get("base_url") or "").startswith(("http://", "https://"))
                    ]
                    if sub_models:
                        existing_sub.update_models(sub_models)
                    new_ai.pi_subagents = existing_sub
                self.ai = new_ai
                if self.cards is not None:
                    self.cards.ai = new_ai
                logger.warning("team-kb AI pools updated: %s", self.sanitized_model_pools())
        return changed

    def resolve_channel(self, channel_id: str = "", base_url: str = "", api_key: str = "") -> Tuple[str, str]:
        """Resolve (base_url, api_key) against intranet ai.json channels without returning keys externally."""
        secret_map: Dict[str, Dict[str, str]] = {}
        if self.ai_config_path is not None and self.ai_config_path.is_file():
            try:
                data = json.loads(self.ai_config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    _, secret_map = self._collect_channels_from_data(data)
            except (OSError, ValueError):
                secret_map = {}
        cid = str(channel_id or "").strip()
        clean_url = str(base_url or "").strip()
        clean_key = str(api_key or "").strip()
        if cid and cid in secret_map:
            stored = secret_map[cid]
            return (self._normalize_api_base(clean_url) if clean_url else stored["base_url"], clean_key or stored["api_key"])
        if not clean_url:
            raise ValueError("请输入 API 链接或选择一个已存渠道")
        if not clean_key:
            raise ValueError("新渠道必须填写 API Key")
        return self._normalize_api_base(clean_url), clean_key

    def discover_models(self, *, channel_id: str = "", base_url: str = "", api_key: str = "", timeout: float = 15.0) -> Dict:
        url, key = self.resolve_channel(channel_id=channel_id, base_url=base_url, api_key=api_key)
        target = f"{url}/models" if (url.endswith("/v1") or "/v1/" in url) else f"{url}/v1/models"
        req = Request(target, method="GET", headers={"Authorization": "Bearer " + key, "User-Agent": "curl/8.0", "Accept": "application/json"})
        try:
            with urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:180]
            raise ValueError(f"HTTP {exc.code}: {body or exc.reason}") from None
        except (URLError, OSError, TimeoutError) as exc:
            raise ValueError(f"连接失败：{exc}") from None
        raw_items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw_items, list):
            raise ValueError("接口响应缺少 data 模型数组")
        seen: set = set()
        models: List[Dict[str, str]] = []
        for item in raw_items:
            mid = str(item.get("id") or "").strip() if isinstance(item, dict) else str(item or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            suggested = "claude_messages" if mid.lower().startswith("claude") else "openai_compatible"
            models.append({"id": mid, "suggested_provider": suggested})
        models.sort(key=lambda m: m["id"].lower())
        return {"endpoint": url, "models": models}

    def probe_models(self, models: List[str], *, channel_id: str = "", base_url: str = "", api_key: str = "",
                     timeout: float = 15.0) -> Dict:
        url, key = self.resolve_channel(channel_id=channel_id, base_url=base_url, api_key=api_key)
        cleaned = [str(m).strip() for m in models[:10] if str(m).strip()]

        def _endpoint(suffix: str) -> str:
            return f"{url}{suffix}" if (url.endswith("/v1") or "/v1/" in url) else f"{url}/v1{suffix}"

        def _one(mid: str) -> Dict:
            started = time.monotonic()
            order = (
                ("claude_messages", "openai_compatible", "openai_responses")
                if mid.lower().startswith("claude")
                else ("openai_compatible", "openai_responses", "claude_messages")
            )
            last_error = ""
            for proto in order:
                attempt_start = time.monotonic()
                if proto == "openai_compatible":
                    target = _endpoint("/chat/completions")
                    body = json.dumps({"model": mid, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}).encode("utf-8")
                    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "curl/8.0"}
                elif proto == "openai_responses":
                    target = _endpoint("/responses")
                    body = json.dumps({"model": mid, "input": "hi", "max_output_tokens": 16}).encode("utf-8")
                    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "curl/8.0"}
                else:
                    target = _endpoint("/messages")
                    body = json.dumps({"model": mid, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}).encode("utf-8")
                    headers = {"x-api-key": key, "Authorization": "Bearer " + key, "anthropic-version": "2023-06-01",
                               "Content-Type": "application/json", "User-Agent": "curl/8.0"}
                req = Request(target, method="POST", data=body, headers=headers)
                try:
                    with urlopen(req, timeout=timeout) as resp:
                        _ = resp.read(256)
                    return {"model": mid, "ok": True, "provider": proto, "rtt_ms": int((time.monotonic() - attempt_start) * 1000), "error": ""}
                except HTTPError as exc:
                    err_body = exc.read().decode("utf-8", "replace").replace("\n", " ")[:160]
                    last_error = f"HTTP {exc.code}: {err_body}"
                    if exc.code in (401, 403):
                        break
                except (URLError, OSError, TimeoutError) as exc:
                    last_error = f"连接失败：{exc}"
            return {"model": mid, "ok": False, "provider": order[0], "rtt_ms": int((time.monotonic() - started) * 1000), "error": last_error or "探测失败"}

        if not cleaned:
            return {"results": []}
        with ThreadPoolExecutor(max_workers=min(4, len(cleaned))) as pool:
            results = list(pool.map(_one, cleaned))
        return {"results": results}

    def groups(self) -> Tuple[str, ...]:
        try:
            groups = json.loads((self.root / "groups.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return DEFAULT_GROUPS
        except (OSError, ValueError) as exc:
            raise ValueError("无法读取 groups.json，请检查文件权限和 JSON 格式。") from exc
        if not isinstance(groups, list) or not groups or any(
            not isinstance(group, str) or group != group.strip() or not GROUP_NAME.fullmatch(group)
            for group in groups
        ):
            raise ValueError("groups.json 需填写组名数组，组名限 20 个字符，可用中文、字母、数字、空格、下划线、短横线和中点。")
        if len(groups) != len(set(groups)):
            raise ValueError("groups.json 含有重复组名。")
        return tuple(groups)

    def upload(self, payload: Dict) -> Dict:
        try:
            groups = self.groups()
        except ValueError as exc:
            return {"ok": False, "errors": [str(exc)], "files": []}
        uploader = str(payload.get("uploader") or "").strip()
        group = str(payload.get("group") or "").strip()
        owner = str(payload.get("owner") or "").strip() or uploader
        files = payload.get("files") or []
        problems = []
        if not NAME.match(uploader):
            problems.append("上传人必填：中文、字母、数字或下划线，20 字以内")
        if group not in groups:
            problems.append("组别必须是：" + "、".join(groups))
        if not NAME.match(owner):
            problems.append("测试（作者）格式不对：中文、字母、数字或下划线，20 字以内")
        if not isinstance(files, list) or not files:
            problems.append("没有选择文件")
        elif len(files) > MAX_FILES:
            problems.append("一次最多上传 {} 个文件".format(MAX_FILES))
        if problems:
            return {"ok": False, "errors": problems, "files": []}

        with self.lock:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            inbox = self.root / "inbox" / "{}-{}".format(stamp, uploader)
            inbox.mkdir(parents=True, exist_ok=True)
            results, written = [], []
            for item in files:
                results.append(self._one_file(item, uploader, group, owner, stamp, inbox, written))
            if written:
                build_site.build(self.root)
                self._git_commit(uploader, written)
                self._reload_index()
                if self.coverage_queue:
                    self.coverage_queue.submit(written)
        return {"ok": True, "errors": [], "files": results}

    def _one_file(self, item: Dict, uploader: str, group: str, owner: str, stamp: str, inbox: Path, written: List[str]) -> Dict:
        display_name = str((item or {}).get("rel_path") or (item or {}).get("name") or "")
        result = {"name": display_name, "status": "rejected", "reasons": [], "warnings": []}
        subpath = _safe_upload_subpath(item)
        if subpath is None:
            result["reasons"].append("文件名或相对路径不合法（只接受 .md，不能包含 ..、隐藏目录或 / \\ : * ? \" < > | 以外的非法字符，最多 4 级子目录）")
            return result
        name = subpath.as_posix()
        result["name"] = name
        try:
            raw = base64.b64decode(str(item.get("content") or ""), validate=True)
        except ValueError:
            result["reasons"].append("文件内容读取失败")
            return result
        if not raw or len(raw) > MAX_FILE_BYTES:
            result["reasons"].append("文件为空或超过 {} MB".format(MAX_FILE_BYTES // 1024 // 1024))
            return result
        inbox_file = inbox / subpath
        inbox_file.parent.mkdir(parents=True, exist_ok=True)
        inbox_file.write_bytes(raw)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = raw.decode("gb18030")
            except UnicodeDecodeError:
                result["reasons"].append("无法识别文件编码（请另存为 UTF-8）")
                return result
        try:
            sections = split_upload.split(text)
            if sections is not None:
                if any(not NAME.fullmatch(section.owner) for section in sections):
                    raise ValueError("总文档中有不符合组内 Wiki 命名规则的负责人。")
                if self.cards is None:
                    raise ValueError("总文档入库需要启用功能卡片生成。")
                if normalize.masked_hits(text):
                    raise ValueError("总文档命中敏感信息检查。原件已留存，请处理敏感内容后重新上传。")
                if self.require_review:
                    dup_pending = self._find_pending_raw_duplicate(raw)
                    if dup_pending:
                        result["reasons"].append(f"相同总文档正在待审核队列中（编号 {dup_pending}），请勿重复提交")
                        return result
                    review_id = self._hold_import(raw, name, sections, uploader, group, owner)
                    total_cases = sum(section.rows for section in sections)
                    result.update(
                        status="held",
                        path=f"{group}/{name}",
                        cases=total_cases,
                        title=subpath.stem,
                        review_id=review_id,
                        warnings=[f"总文档已拆解预览（{len(sections)} 份文档 / {total_cases} 条用例），已进入待审核区，管理员在后台通过后开始入库"],
                    )
                    return result
                identifier = self.stage_import(raw, sections, uploader, group, stamp)
                return {**result, "status": "queued", "import_id": identifier,
                        "cases": sum(section.rows for section in sections)}
        except ValueError as exc:
            result["reasons"].append(str(exc))
            return result
        rel = Path(group, owner, subpath) if group in ("系统组", "赛季组") or owner != uploader else Path(group, subpath)
        stored, summary = normalize.normalize(
            text, title_fallback=subpath.stem, group=group, owner=owner,
            extra_meta={"uploaded_by": uploader, "uploaded_at": stamp},
        )
        target = self.root / "cases" / rel
        existed = target.is_file()
        if existed and _same_content(target.read_text(encoding="utf-8"), stored):
            result.update(status="unchanged", path=rel.as_posix(), cases=summary["cases"], title=summary["title"])
            return result
        dup_path = self._find_case_duplicate(rel, stored)
        if dup_path:
            result["reasons"].append(f"与现有文档内容完全相同（已存在于 {dup_path}），请勿重复上传；如需调整组别请先清理旧文件")
            return result
        dup_pending = self._find_pending_duplicate(stored)
        if dup_pending:
            result["reasons"].append(f"相同内容的文档已在待审核队列中（{dup_pending[1]}，编号 {dup_pending[0]}），请勿重复上传")
            return result
        hits = normalize.masked_hits(text)
        if hits or self.require_review:
            review_id = self._hold(raw, name, rel, stored, summary, hits, uploader, group, owner)
            if hits:
                where = "；".join("{} 第 {} 行".format(h["kind"], h["line"]) for h in hits[:5]) + ("…" if len(hits) > 5 else "")
                warning = "命中 IP / 密码等规则（{}），已提交管理员审核，通过后自动入库".format(where)
            else:
                warning = "已进入待审核区，管理员在后台通过后自动入库"
            result.update(status="held", path=rel.as_posix(), cases=summary["cases"], title=summary["title"], review_id=review_id,
                          warnings=[warning])
            return result
        result.update(path=rel.as_posix(), cases=summary["cases"], unrated=summary["unrated"], title=summary["title"],
                      **self._write_case(rel, stored, summary))
        written.append(rel.as_posix())
        return result

    def stage_import(self, raw: bytes, sections: List[split_upload.Section], uploader: str, group: str, stamp: str) -> str:
        identity = json.dumps([group, uploader], ensure_ascii=False).encode("utf-8")
        identifier = hashlib.sha256(identity + b"\0" + raw).hexdigest()[:32]
        folder = self.root / "inbox" / "_imports" / identifier
        state_path = folder / "state.json"
        if state_path.is_file():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state["status"] == "failed":
                state.update(status="queued", error="")
                _save_import_state(folder, state)
                self.cards.enqueue("@import:" + identifier)
            return identifier

        folder.mkdir(parents=True, exist_ok=True)
        parts = []
        for index, section in enumerate(sections):
            rel = Path(group, section.owner, section.filename)
            stored, summary = normalize.normalize(section.markdown, title_fallback=section.title, group=group,
                                                  owner=section.owner, extra_meta={"uploaded_by": uploader, "uploaded_at": stamp})
            if summary["cases"] != section.rows:
                raise ValueError(f"{section.filename} 规范化后的记录数不一致。")
            target = self.root / "cases" / rel
            original = target.read_text(encoding="utf-8") if target.is_file() else None
            part = {"path": rel.as_posix(), "original": _document_digest(original)}
            build_site.write(folder / f"{index}.md", stored)
            parts.append(part)
        _save_import_state(folder, {"status": "queued", "uploader": uploader, "parts": parts, "ready": 0})
        self.cards.enqueue("@import:" + identifier)
        return identifier

    def _write_case(self, rel: Path, stored: str, summary: Dict) -> Dict:
        target = self.root / "cases" / rel
        existed = target.is_file()
        target.parent.mkdir(parents=True, exist_ok=True)
        build_site.write(target, stored)
        warnings = list(summary.get("warnings") or [])
        if self.cards is not None and cards.any_card_input(stored) is not None:
            self.cards.enqueue(rel.as_posix())
            warnings.append("摘要卡片由 AI 在后台生成，约 1 分钟后刷新页面可见")
        elif (self.root / "cards" / rel).is_file():
            if existed:
                warnings.append("摘要卡片仍是旧版本，用例已更新")
        else:
            warnings.append("暂无摘要卡片")
        return {"status": "updated" if existed else "added", "warnings": warnings}

    # ---- admin review of held files (design §4.1 + full upload gate) ----------------------------
    @staticmethod
    def _canonical_body_digest(text: str) -> str:
        _, body = build_site.parse_frontmatter(text)
        return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()

    def _find_case_duplicate(self, rel: Path, stored: str) -> Optional[str]:
        cases_dir = self.root / "cases"
        if not cases_dir.is_dir():
            return None
        needle = self._canonical_body_digest(stored)
        rel_posix = rel.as_posix()
        for path in sorted(cases_dir.rglob("*.md")):
            if not path.is_file():
                continue
            existing_rel = path.relative_to(cases_dir).as_posix()
            if existing_rel == rel_posix:
                continue
            try:
                if self._canonical_body_digest(path.read_text(encoding="utf-8")) == needle:
                    return existing_rel
            except OSError:
                continue
        return None

    def _find_pending_duplicate(self, stored: str) -> Optional[Tuple[str, str]]:
        pending_dir = self.root / "pending"
        if not pending_dir.is_dir():
            return None
        needle = self._canonical_body_digest(stored)
        for meta_path in sorted(pending_dir.glob("*/meta.json")):
            box = meta_path.parent
            stored_path = box / "stored.md"
            if not stored_path.is_file():
                continue
            try:
                if self._canonical_body_digest(stored_path.read_text(encoding="utf-8")) == needle:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    return str(meta.get("id") or box.name), str(meta.get("path") or meta.get("name") or "")
            except (OSError, ValueError):
                continue
        return None

    def _find_pending_raw_duplicate(self, raw: bytes) -> Optional[str]:
        pending_dir = self.root / "pending"
        if not pending_dir.is_dir():
            return None
        needle = hashlib.sha256(raw).hexdigest()
        for meta_path in sorted(pending_dir.glob("*/meta.json")):
            box = meta_path.parent
            raw_path = box / "raw.md"
            if not raw_path.is_file():
                continue
            try:
                if hashlib.sha256(raw_path.read_bytes()).hexdigest() == needle:
                    return box.name
            except OSError:
                continue
        return None

    def _next_review_id(self, raw: bytes) -> str:
        base = "{}-{}".format(time.strftime("%Y%m%d-%H%M%S"), hashlib.sha1(raw).hexdigest()[:8])
        pending = self.root / "pending"
        candidate = base
        suffix = 1
        while any((pending / folder / candidate).exists() for folder in ("", "_done", "_rejected")):
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def _hold(self, raw: bytes, name: str, rel: Path, stored: str, summary: Dict, hits: List[Dict],
              uploader: str, group: str, owner: str) -> str:
        review_id = self._next_review_id(raw)
        box = self.root / "pending" / review_id
        box.mkdir(parents=True, exist_ok=True)
        (box / "raw.md").write_bytes(raw)
        build_site.write(box / "stored.md", stored)
        preview = ""
        if not hits:
            _, body = build_site.parse_frontmatter(stored)
            body_clean = body.strip()
            preview = body_clean[:900] + ("\n…" if len(body_clean) > 900 else "")
        kind = "sensitive" if hits else "routine"
        meta = {
            "id": review_id, "uploader": uploader, "group": group, "owner": owner, "name": name, "path": rel.as_posix(),
            "title": summary["title"], "cases": summary["cases"], "hits": hits, "uploaded_at": int(time.time()),
            "view_url": "{}/api/pending/{}".format(self.public_url, review_id) if self.public_url else "",
            "kind": kind, "preview": preview,
            "summary": summary, "reported": False,
        }
        build_site.write(box / "meta.json", json.dumps(meta, ensure_ascii=False, indent=1))
        logger.warning("upload held for review id=%s kind=%s uploader=%s path=%s hits=%s", review_id, kind, uploader, rel, len(hits))
        return review_id

    def _hold_import(self, raw: bytes, name: str, sections: List[split_upload.Section],
                     uploader: str, group: str, owner: str) -> str:
        review_id = self._next_review_id(raw)
        box = self.root / "pending" / review_id
        box.mkdir(parents=True, exist_ok=True)
        (box / "raw.md").write_bytes(raw)
        total_cases = sum(section.rows for section in sections)
        section_lines = [
            f"- {group}/{s.owner}/{s.filename}（{s.rows} 条）" for s in sections[:20]
        ]
        if len(sections) > 20:
            section_lines.append(f"… 另有 {len(sections) - 20} 份子文档")
        preview = f"总文档将拆分为 {len(sections)} 份子文档（共 {total_cases} 条用例）：\n" + "\n".join(section_lines)
        meta = {
            "id": review_id, "uploader": uploader, "group": group, "owner": owner, "name": name,
            "path": f"{group}/{name}", "title": Path(name).stem, "cases": total_cases, "hits": [],
            "uploaded_at": int(time.time()),
            "view_url": "{}/api/pending/{}".format(self.public_url, review_id) if self.public_url else "",
            "kind": "import", "preview": preview[:1200],
            "summary": {"title": Path(name).stem, "cases": total_cases}, "reported": False,
        }
        build_site.write(box / "meta.json", json.dumps(meta, ensure_ascii=False, indent=1))
        logger.warning("import held for review id=%s uploader=%s name=%s sections=%s cases=%s", review_id, uploader, name, len(sections), total_cases)
        return review_id

    def unreported(self) -> List[Dict]:
        items = []
        for meta_path in sorted((self.root / "pending").glob("*/meta.json")):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not meta.get("reported"):
                items.append(meta)
        return items

    def mark_reported(self, review_ids: List[str]) -> None:
        with self.lock:
            for review_id in review_ids:
                meta_path = self.root / "pending" / review_id / "meta.json"
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    meta["reported"] = True
                    build_site.write(meta_path, json.dumps(meta, ensure_ascii=False, indent=1))

    def apply_decision(self, decision: Dict) -> Tuple[bool, str]:
        review_id = str(decision.get("id") or "")
        if not REVIEW_ID.fullmatch(review_id):
            return False, "无效的审核编号"
        pending = self.root / "pending"
        with self.lock:
            if any((pending / done / review_id).is_dir() for done in ("_done", "_rejected")):
                return True, "此前已处理"
            box = pending / review_id
            if not box.is_dir():
                return False, "内网找不到这个待审核文件"
            meta = json.loads((box / "meta.json").read_text(encoding="utf-8"))
            if decision.get("action") == "approve":
                if meta.get("kind") == "import":
                    raw = (box / "raw.md").read_bytes()
                    text = raw.decode("utf-8-sig")
                    sections = split_upload.split(text)
                    if sections is None:
                        return False, "总文档格式解析失败"
                    if self.cards is None:
                        return False, "总文档入库需要启用功能卡片生成"
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    identifier = self.stage_import(raw, sections, meta["uploader"], meta["group"], stamp)
                    destination, message = "_done", f"已通过并开始导入（{len(sections)} 份文档 / {meta.get('cases', 0)} 条，批次 {identifier[:8]}）"
                else:
                    rel = Path(meta["path"])
                    outcome = self._write_case(rel, (box / "stored.md").read_text(encoding="utf-8"), meta.get("summary") or {})
                    build_site.build(self.root)
                    self._git_commit(meta["uploader"], [meta["path"]], approved_by=str(decision.get("operator") or "管理员"))
                    self._reload_index()
                    destination, message = "_done", "已入库（{}）：{}".format("更新" if outcome["status"] == "updated" else "新增", meta["path"])
            else:
                destination, message = "_rejected", "已拒绝，未入库"
            (pending / destination).mkdir(exist_ok=True)
            box.rename(pending / destination / review_id)
            if destination == '_done' and meta.get('kind') != 'import' and self.coverage_queue:
                self.coverage_queue.submit([meta['path']])
        logger.warning("review applied id=%s action=%s", review_id, decision.get("action"))
        return True, message

    def pending_text(self, review_id: str) -> Optional[str]:
        """Full text of a held file, for the admin's intranet-only link."""
        if not REVIEW_ID.fullmatch(review_id):
            return None
        for folder in ("", "_done", "_rejected"):
            raw_path = self.root / "pending" / folder / review_id / "raw.md"
            if raw_path.is_file():
                raw = raw_path.read_bytes()
                try:
                    return raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    return raw.decode("gb18030", errors="replace")
        return None

    def _git_commit(self, uploader: str, written: List[str], approved_by: str = "", *, include_cards: bool = False) -> None:
        author = "{} <{}@team-kb>".format(uploader, "upload")
        message = "upload by {}{}: {}".format(uploader, " (approved by {})".format(approved_by) if approved_by else "",
                                             ", ".join(written[:5]) + (" …" if len(written) > 5 else ""))
        paths = ["cases", "index.md"]
        commit_paths = []
        if include_cards:
            paths = ["index.md"] + [f"{area}/{rel}" for rel in written for area in ("cases", "cards")]
            commit_paths = ["--only", "--", *paths]
        try:
            subprocess.run(["git", "add", "-A", "--", *paths], cwd=self.root, check=True, capture_output=True)
            subprocess.run(["git", "-c", "user.name=team-kb", "-c", "user.email=team-kb@localhost", "commit", "-q",
                            "--author", author, "-m", message, *commit_paths], cwd=self.root, check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            logger.error("git commit failed: %s", getattr(exc, "stderr", exc))


def _safe_upload_subpath(item: Dict) -> Optional[Path]:
    raw = str((item or {}).get("rel_path") or (item or {}).get("name") or "").strip()
    if not raw or len(raw) > MAX_REL_PATH_CHARS or raw.startswith(("/", "\\")) or raw.endswith(("/", "\\")):
        return None
    normalized = raw.replace("\\", "/")
    parts = normalized.split("/")
    if not 1 <= len(parts) <= MAX_PATH_DEPTH:
        return None
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        return None
    if any(not DIR_SEGMENT.fullmatch(part) for part in parts[:-1]):
        return None
    if not FILE_NAME.fullmatch(parts[-1]):
        return None
    return Path(*parts)


def _stamp_epoch(stamp: str) -> int:
    """``uploaded_at`` (``YYYYmmdd-HHMMSS``, Worker local time) as epoch seconds; 0 when missing."""
    try:
        return int(time.mktime(time.strptime(str(stamp), "%Y%m%d-%H%M%S")))
    except (TypeError, ValueError):
        return 0


def _same_content(old: str, new: str) -> bool:
    strip = lambda text: re.sub(r"^uploaded_(by|at): .*\n", "", text, flags=re.M)  # noqa: E731
    return strip(old) == strip(new)


def _document_digest(text: Optional[str]) -> Optional[str]:
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None


def _save_import_state(folder: Path, state: Dict) -> None:
    temporary = folder / "state.tmp"
    build_site.write(temporary, json.dumps(state, ensure_ascii=False))
    temporary.replace(folder / "state.json")


class Handler(BaseHTTPRequestHandler):
    kb: Optional[KnowledgeBase] = None
    auth: Optional[ad_auth.AuthManager] = None
    gateway_call: Optional[Callable[..., Any]] = None
    sync: Optional["GatewaySync"] = None
    audit_confirm_enabled: bool = False

    def _call_gateway(self, method: str, path: str, payload: Optional[Dict] = None) -> Any:
        fn = type(self).__dict__.get("gateway_call")
        if isinstance(fn, staticmethod):
            fn = fn.__func__
        if fn is None:
            fn = self.gateway_call
        return fn(method, path, payload)

    def log_message(self, fmt: str, *args) -> None:  # one line per request in journald
        logger.info("%s %s", self.address_string(), fmt % args)

    def _json(self, status: int, payload: Dict, headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, limit: int) -> Tuple[Optional[Dict], Optional[Tuple[int, Dict]]]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > limit:
            return None, (413, {"ok": False, "errors": ["请求内容为空或过大"], "error": "请求内容为空或过大"})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None, (400, {"ok": False, "errors": ["请求格式不对"], "error": "请求格式不对"})
        return (payload if isinstance(payload, dict) else {}), None

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path in ENTRY_PAGES:
            if url.path == "/audit-confirm.html" and not self.audit_confirm_enabled:
                return self._json(404, {"error": "not found"})
            body = Path(__file__).with_name(ENTRY_PAGES[url.path]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path == "/api/health":
            return self._json(200, {"ok": True, "features": len(self.kb.index.features), "rows": len(self.kb.index.rows)})
        imported = re.fullmatch(r"/api/imports/([a-f0-9]{32})", url.path)
        if imported:
            path = self.kb.root / "inbox" / "_imports" / imported[1] / "state.json"
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return self._json(404, {"error": "找不到导入记录"})
            return self._json(200, {"status": state["status"], "ready": state["ready"], "total": len(state["parts"]),
                                    "error": state.get("error", "")})
        if url.path == "/api/auth/me":
            try:
                groups = list(self.kb.groups())
            except ValueError as exc:
                return self._json(503, {"error": str(exc)})
            if self.auth is None:
                return self._json(200, {"auth_required": False, "authenticated": False, "user": None, "groups": groups})
            user = self.auth.session_from_headers(self.headers.get("Cookie", ""))
            return self._json(200, {"auth_required": True, "authenticated": user is not None, "user": user, "groups": groups})
        if url.path == "/api/groups":
            try:
                groups = self.kb.groups()
            except ValueError as exc:
                return self._json(503, {"error": str(exc)})
            return self._json(200, {"groups": groups})
        if url.path.startswith("/api/pending/"):
            text = self.kb.pending_text(url.path[len("/api/pending/"):])
            if text is None:
                return self._json(404, {"error": "not found"})
            body = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return None
        if url.path == "/api/search":
            query = (parse_qs(url.query).get("q") or [""])[0]
            started = time.perf_counter()
            result = self.kb.index.search(query)
            result["ms"] = round((time.perf_counter() - started) * 1000, 1)
            return self._json(200, result)
        if self._matches_workbench_qa("GET", url.path):
            return self._proxy_workbench_qa("GET", url)
        if url.path in (
            "/api/workbench/summary",
            "/api/workbench/feedback",
            "/api/workbench/audit",
            "/api/workbench/reviews",
            "/api/workbench/resolved",
        ):
            return self._proxy_workbench_get(url)
        if url.path == "/api/workbench/overview":
            if self.auth is not None:
                session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
                if session is None:
                    return self._json(401, {"ok": False, "error": "请先使用公司 Windows 域账号登录后再查看协作台"})
            if self.gateway_call is None:
                return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法读取协作数据"})
            qs = parse_qs(url.query)
            try:
                raw_days = int((qs.get("days") or ["0"])[0])
                days = 0 if raw_days <= 0 else min(raw_days, 30)
            except ValueError:
                days = 0
            try:
                data = dict(self._call_gateway("GET", f"/internal/team-kb/workbench?days={days}") or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning("fetch workbench overview failed: %s", exc)
                return self._json(502, {"ok": False, "error": f"读取网关协作数据失败：{exc}"})
            try:
                groups = list(self.kb.groups())
            except ValueError:
                groups = []
            data["ok"] = True
            data["groups"] = groups
            data["public_url"] = self.kb.public_url
            return self._json(200, data)
        if url.path in ("/api/workbench/audit/export", "/api/workbench/feedback/export"):
            is_feedback = url.path == "/api/workbench/feedback/export"
            if self.auth is not None:
                session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
                if session is None:
                    return self._json(401, {"ok": False, "error": "请先登录域账号后再导出"})
            if self.gateway_call is None:
                return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法导出"})
            qs = parse_qs(url.query)
            fmt = "md" if ((qs.get("format") or ["csv"])[0] == "md") else "csv"
            status_val = str((qs.get("status") or [""])[0] or "").strip()
            group_val = str((qs.get("group") or [""])[0] or "").strip()
            query_parts = [f"format={fmt}"]
            gateway_path = "/internal/team-kb/audit/export"
            fallback_name = f"nightly-audit.{fmt}"
            if is_feedback:
                gateway_path = "/internal/team-kb/workbench/feedback/export"
                fallback_name = f"feedback-anomalies.{fmt}"
                try:
                    days = max(0, min(int((qs.get("days") or ["0"])[0]), 30))
                except ValueError:
                    days = 0
                query_parts.append(f"days={days}")
            if status_val:
                query_parts.append(f"status={quote(status_val, safe='')}")
            if group_val:
                query_parts.append(f"group={quote(group_val, safe='')}")
            try:
                res = dict(self._call_gateway("GET", gateway_path + "?" + "&".join(query_parts)) or {})
                if is_feedback and not res.get("ok"):
                    raise ValueError(str(res.get("error") or "网关未返回导出结果"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("export %s failed: %s", url.path, exc)
                return self._json(502, {"ok": False, "error": f"导出失败：{exc}"})
            body = str(res.get("content") or "").encode("utf-8")
            media_type = str(res.get("media_type") or ("text/markdown; charset=utf-8" if fmt == "md" else "text/csv; charset=utf-8"))
            filename = re.sub(r'[^A-Za-z0-9._-]+', "-", str(res.get("filename") or fallback_name)).strip("-") or fallback_name
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return None
        if url.path == "/api/workbench/resolved/export":
            if self.auth is not None:
                session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
                if session is None:
                    return self._json(401, {"ok": False, "error": "请先登录域账号后再导出"})
            if self.gateway_call is None:
                return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法导出"})
            qs = parse_qs(url.query)
            fmt = "md" if ((qs.get("format") or ["csv"])[0] == "md") else "csv"
            try:
                raw_days = int((qs.get("days") or ["0"])[0])
                days = 0 if raw_days <= 0 else min(raw_days, 365)
            except ValueError:
                days = 0
            group_val = str((qs.get("group") or [""])[0] or "").strip()
            sub_val = str((qs.get("submitter") or [""])[0] or "").strip()
            query_parts = [f"format={fmt}", f"days={days}"]
            if group_val:
                query_parts.append(f"group={quote(group_val, safe='')}")
            if sub_val:
                query_parts.append(f"submitter={quote(sub_val, safe='')}")
            try:
                res = dict(self._call_gateway("GET", "/internal/team-kb/workbench/resolved/export?" + "&".join(query_parts)) or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning("export workbench resolved failed: %s", exc)
                return self._json(502, {"ok": False, "error": f"导出失败：{exc}"})
            body = str(res.get("content") or "").encode("utf-8")
            media_type = str(res.get("media_type") or ("text/markdown; charset=utf-8" if fmt == "md" else "text/csv; charset=utf-8"))
            filename = re.sub(r'[^A-Za-z0-9._-]+', "-", str(res.get("filename") or f"resolved-problems.{fmt}")).strip("-") or f"resolved-problems.{fmt}"
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return None
        if url.path == "/api/audit/items":
            if not self.audit_confirm_enabled:
                return self._json(404, {"error": "not found"})
            if self.auth is not None:
                session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
                if session is None:
                    return self._json(401, {"ok": False, "error": "请先使用公司 Windows 域账号登录后再查看夜间巡检待确认"})
            if self.gateway_call is None:
                return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法读取夜间巡检条目"})
            try:
                data = dict(self._call_gateway("GET", "/internal/team-kb/audit/items") or {})
            except Exception as exc:  # noqa: BLE001
                logger.warning("fetch audit items failed: %s", exc)
                return self._json(502, {"ok": False, "error": f"读取网关巡检条目失败：{exc}"})
            try:
                groups = list(self.kb.groups())
            except ValueError:
                groups = []
            data["ok"] = True
            data["groups"] = groups
            data["public_url"] = self.kb.public_url
            return self._json(200, data)
        return self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        if self._matches_workbench_qa("POST", path):
            return self._proxy_workbench_qa("POST", url)
        if path == "/internal/advise":
            return self._advise()
        if path == "/api/auth/login":
            if self.auth is None:
                return self._json(404, {"ok": False, "error": "not enabled"})
            payload, err = self._read_json_body(65536)
            if err is not None:
                return self._json(err[0], {"ok": False, "error": err[1]["error"]})
            try:
                res = self.auth.authenticate(
                    str(payload.get("username") or ""),
                    str(payload.get("password") or ""),
                    chosen_group=str(payload.get("group") or ""),
                )
            except ad_auth.AuthError as exc:
                return self._json(401, {"ok": False, "error": str(exc)})
            headers = None
            if not res.get("needs_group"):
                token = self.auth.issue_token(res["user"])
                headers = {
                    "Set-Cookie": f"{ad_auth.COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ad_auth.SESSION_TTL_SECONDS}"
                }
            return self._json(200, res, headers=headers)
        if path == "/api/auth/logout":
            return self._json(
                200,
                {"ok": True},
                headers={"Set-Cookie": f"{ad_auth.COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"},
            )
        if path == '/api/workbench/coverage/reopen':
            session = self.auth.session_from_headers(self.headers.get('Cookie', '')) if self.auth else None
            if not session or not session.get('username'):
                return self._json(401, {'ok': False, 'error': '请先使用公司 Windows 域账号登录'})
            if self.gateway_call is None:
                return self._json(503, {'ok': False, 'error': '尚未连接网关'})
            payload, err = self._read_json_body(8192)
            if err:
                return self._json(err[0], err[1])
            try:
                result = self._call_gateway('POST', '/internal/team-kb/workbench/coverage/reopen', {
                    'item_type': payload.get('item_type'), 'item_id': payload.get('item_id'),
                    'operator': session['username'],
                })
            except Exception as exc:
                logger.warning('reopen coverage failed: %s', exc)
                return self._json(502, {'ok': False, 'error': '退回失败，请刷新后重试'})
            return self._json(200, result)
        wb_audit_confirm = re.fullmatch(r"/api/workbench/audit/items/([0-9]+)/confirm", path)
        if wb_audit_confirm:
            return self._confirm_to_gateway(
                f"/internal/team-kb/audit/items/{wb_audit_confirm[1]}/confirm",
                f"巡检补充_{wb_audit_confirm[1]}",
            )
        wb_feedback_confirm = re.fullmatch(r"/api/workbench/feedback/([A-Za-z0-9_.:-]+)/confirm", path)
        if wb_feedback_confirm:
            mid = wb_feedback_confirm[1]
            return self._confirm_to_gateway(
                f"/internal/team-kb/feedback/{quote(mid, safe='')}/confirm",
                f"问答补充_{mid[:16]}",
            )
        audit_confirm = re.fullmatch(r"/api/audit/items/([0-9]+)/confirm", path)
        if audit_confirm:
            if not self.audit_confirm_enabled:
                return self._json(404, {"error": "not found"})
            return self._confirm_to_gateway(
                f"/internal/team-kb/audit/items/{audit_confirm[1]}/confirm",
                f"巡检补充_{audit_confirm[1]}",
            )
        if path != "/api/upload":
            return self._json(404, {"error": "not found"})
        session = None
        if self.auth is not None:
            session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
            if session is None:
                return self._json(401, {"ok": False, "errors": ["请先使用公司 Windows 域账号登录后再上传"]})
        payload, err = self._read_json_body(MAX_BODY_BYTES)
        if err is not None:
            return self._json(err[0], {"ok": False, "errors": err[1]["errors"]})
        self._apply_upload_session(payload, session)
        try:
            result = self.kb.upload(payload)
        except Exception:  # noqa: BLE001
            logger.exception("upload failed")
            return self._json(500, {"ok": False, "errors": ["服务器处理失败，请联系管理员"]})
        logger.warning("upload uploader=%s files=%s", payload.get("uploader"),
                       [(f["name"], f["status"]) for f in result.get("files", [])])
        return self._json(200, result)

    @staticmethod
    def _apply_upload_session(payload: Dict, session: Optional[Dict]) -> None:
        if session is not None:
            payload["uploader"] = session["name"]
            if session.get("group") and not payload.get("allow_cross_group"):
                payload["group"] = session["group"]
            if not str(payload.get("owner") or "").strip():
                payload["owner"] = session["name"]

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch_workbench_qa_write("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch_workbench_qa_write("DELETE")

    def _dispatch_workbench_qa_write(self, method: str) -> None:
        url = urlparse(self.path)
        if self._matches_workbench_qa(method, url.path):
            return self._proxy_workbench_qa(method, url)
        self._json(404, {"ok": False, "error": "接口不存在"})

    @staticmethod
    def _matches_workbench_qa(method: str, path: str) -> bool:
        return re.fullmatch(r"/api/workbench/" + WORKBENCH_QA_PATHS[method], path) is not None

    def _proxy_workbench_qa(self, method: str, url) -> None:
        session = self.auth.session_from_headers(self.headers.get("Cookie", "")) if self.auth is not None else None
        if (self.auth is not None or method != "GET") and not session:
            return self._json(401, {"ok": False, "error": "请先使用公司 Windows 域账号登录"})
        if self.gateway_call is None:
            return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法操作问答"})

        segments = url.path.removeprefix("/api/workbench/").split("/")
        decoded = [unquote(part) for part in segments]
        if any(part in (".", "..") or any(ch in part for ch in "/\\\x00") for part in decoded):
            return self._json(400, {"ok": False, "error": "问答编号有误"})
        endpoint = "/".join(quote(part, safe="") for part in decoded)
        path = "/internal/team-kb/workbench/" + endpoint
        payload = None
        if method == "GET":
            filters = parse_qs(url.query)
            keys = ("status", "group", "q", "page", "page_size") if endpoint == "qa" else ("status", "group", "q")
            params = {key: filters[key][0] for key in keys if key in filters}
            for key, fallback in (("page", "1"), ("page_size", "15")):
                if key in params:
                    try:
                        int(params[key])
                    except ValueError:
                        params[key] = fallback
            if params:
                path += "?" + urlencode(params)
        else:
            operator = str(session.get("name") or session.get("username") or "").strip()
            if not operator:
                return self._json(401, {"ok": False, "error": "公司账号登录态无效"})
            if method == "DELETE":
                path += "?" + urlencode({"operator": operator})
            else:
                limit = MAX_QA_IMPORT_BODY if endpoint == "qa/import" else 256 * 1024
                try:
                    payload, err = self._read_json_body(limit)
                except ValueError:
                    return self._json(400, {"ok": False, "error": "请求格式不对"})
                if err is not None:
                    return self._json(400, {"ok": False, "error": err[1]["error"]})
                payload["operator"] = operator

        try:
            result = self._call_gateway(method, path, payload)
            if endpoint == "qa/export":
                if not isinstance(result, bytes):
                    raise ValueError("expected XLSX bytes")
            elif not isinstance(result, dict):
                raise ValueError("expected JSON object")
        except WorkbenchQaGatewayError as exc:
            return self._json(exc.status, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - do not expose transport internals
            logger.warning("workbench QA gateway failed: %s", type(exc).__name__)
            return self._json(502, {"ok": False, "error": WORKBENCH_QA_ERRORS[502]})

        if endpoint == "qa/export":
            self.send_response(200)
            self.send_header("Content-Type", QA_XLSX_TYPE)
            self.send_header("Content-Disposition", 'attachment; filename="team-kb-qa.xlsx"')
            self.send_header("Content-Length", str(len(result)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(result)
            return
        if endpoint == "qa":
            try:
                result["groups"] = list(self.kb.groups())
            except ValueError:
                result["groups"] = []
        if method != "GET" and self.sync is not None and (
            endpoint.startswith("qa-archive/") or endpoint == "qa/archive-imported"
            or endpoint.endswith(("/archive", "/feedback")) or method == "DELETE"
        ):
            try:
                self.sync.wake()
            except Exception as exc:  # noqa: BLE001 - the Gateway already saved the change
                logger.warning("workbench QA sync wake failed: %s", type(exc).__name__)
        return self._json(200, {**result, "ok": True})

    def _proxy_workbench_get(self, url) -> None:
        if self.auth is not None:
            session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
            if session is None:
                return self._json(401, {"ok": False, "error": "请先使用公司 Windows 域账号登录后再查看协作台"})
        if self.gateway_call is None:
            return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法读取协作数据"})
        qs = parse_qs(url.query)
        endpoint = url.path[len("/api/workbench/"):]
        parts: List[str] = []
        if endpoint in ("feedback", "resolved"):
            max_days = 365 if endpoint == "resolved" else 30
            try:
                raw_days = int((qs.get("days") or ["0"])[0])
                days = 0 if raw_days <= 0 else min(raw_days, max_days)
            except ValueError:
                days = 0
            parts.append(f"days={days}")
        if endpoint == "resolved":
            sub = str((qs.get("submitter") or [""])[0] or "").strip()
            if sub:
                parts.append(f"submitter={quote(sub, safe='')}")
        if endpoint in ("feedback", "audit", "reviews", "resolved"):
            st = str((qs.get("status") or [""])[0] or "").strip()
            grp = str((qs.get("group") or [""])[0] or "").strip()
            try:
                page = max(1, int((qs.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            try:
                page_size = max(1, min(int((qs.get("page_size") or ["15"])[0]), 50))
            except ValueError:
                page_size = 15
            if st:
                parts.append(f"status={quote(st, safe='')}")
            if grp:
                parts.append(f"group={quote(grp, safe='')}")
            parts.append(f"page={page}")
            parts.append(f"page_size={page_size}")
        gw_path = f"/internal/team-kb/workbench/{endpoint}" + ("?" + "&".join(parts) if parts else "")
        try:
            data = dict(self._call_gateway("GET", gw_path) or {})
        except Exception as exc:  # noqa: BLE001
            logger.warning("fetch workbench %s failed: %s", endpoint, exc)
            return self._json(502, {"ok": False, "error": f"读取网关协作数据失败：{exc}"})
        try:
            groups = list(self.kb.groups())
        except ValueError:
            groups = []
        data["ok"] = True
        data["groups"] = groups
        return self._json(200, data)

    def _confirm_to_gateway(self, gateway_path: str, default_stem: str) -> None:
        session = None
        if self.auth is not None:
            session = self.auth.session_from_headers(self.headers.get("Cookie", ""))
            if session is None:
                return self._json(401, {"ok": False, "error": "请先使用公司 Windows 域账号登录后再提交确认"})
        if self.gateway_call is None:
            return self._json(503, {"ok": False, "error": "尚未连接网关，暂时无法保存确认"})
        payload, err = self._read_json_body(MAX_BODY_BYTES)
        if err is not None:
            return self._json(err[0], {"ok": False, "error": err[1]["error"]})

        mode = str(payload.get("mode") or "").strip()
        operator = (session["name"] if session else str(payload.get("operator") or "").strip()) or "管理员"

        if mode == "dismiss":
            try:
                res = self._call_gateway(
                    "POST",
                    gateway_path,
                    {"mode": "dismiss", "operator": operator},
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("confirm dismiss failed path=%s: %s", gateway_path, exc)
                return self._json(502, {"ok": False, "error": f"忽略操作失败：{exc}"})
            return self._json(200, res)

        if mode == "text_archive":
            answer = str(payload.get("answer") or "").strip()
            if not answer:
                return self._json(400, {"ok": False, "error": "请填写标准答案后再提交归档"})
            try:
                res = self._call_gateway(
                    "POST",
                    gateway_path,
                    {
                        "mode": "text_archive",
                        "answer": answer,
                        "canonical_question": str(payload.get("canonical_question") or "").strip(),
                        "operator": operator,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("confirm text_archive failed path=%s: %s", gateway_path, exc)
                return self._json(502, {"ok": False, "error": f"提交网关归档失败：{exc}"})
            if self.sync is not None:
                self.sync.wake()
            return self._json(200, res)

        if mode not in ("doc_draft", "upload_review"):
            return self._json(400, {"ok": False, "error": "不支持的确认模式"})

        if mode == "doc_draft":
            answer = str(payload.get("answer") or "").strip()
            if not answer:
                return self._json(400, {"ok": False, "error": "请填写事实说明或答案后再生成文档"})
            title = str(payload.get("title") or payload.get("canonical_question") or default_stem).strip()
            title_stem = re.sub(r'[\\/:*?"<>|\r\n]+', "_", title).strip(" .")[:40] or default_stem
            canonical_q = str(payload.get("canonical_question") or title).strip()
            group_label = str(payload.get("group") or (session.get("group") if session else "") or "").strip()
            draft_md = (
                f"# {title}\n\n"
                f"## 对应问题\n{canonical_q}\n\n"
                f"## 事实结论（人工确认补充）\n{answer}\n"
            )
            upload_payload: Dict[str, Any] = {
                "uploader": operator,
                "group": group_label,
                "owner": str(payload.get("owner") or "").strip() or operator,
                "allow_cross_group": bool(payload.get("allow_cross_group")),
                "files": [{
                    "name": f"{title_stem}.md",
                    "content": base64.b64encode(draft_md.encode("utf-8")).decode("ascii"),
                }],
            }
        else:
            upload_payload = dict(payload)
            upload_payload.pop("mode", None)

        self._apply_upload_session(upload_payload, session)
        try:
            upload_res = self.kb.upload(upload_payload)
        except Exception:  # noqa: BLE001
            logger.exception("confirm upload failed path=%s", gateway_path)
            return self._json(500, {"ok": False, "error": "文档上传处理失败，请联系管理员"})

        if not upload_res.get("ok"):
            return self._json(400, {
                "ok": False,
                "error": "；".join(upload_res.get("errors") or ["文档校验未通过"]),
                "upload": upload_res,
            })

        files_out = upload_res.get("files") or []
        accepted = [f for f in files_out if f.get("status") in ("held", "added", "updated")]
        if not accepted:
            details: List[str] = []
            for f in files_out:
                details.extend(f.get("reasons") or f.get("warnings") or [f"{f.get('name', '文件')}: {f.get('status', '未入库')}"])
            return self._json(400, {
                "ok": False,
                "error": "；".join(details) or "上传文档未通过入库校验",
                "upload": upload_res,
            })

        held_review_id = next((str(f.get("review_id") or "") for f in accepted if f.get("status") == "held" and f.get("review_id")), "")
        if any(f.get("status") == "held" for f in accepted) and not held_review_id:
            return self._json(500, {"ok": False, "error": "待审核记录缺少 review_id", "upload": upload_res})

        doc_paths = ", ".join(str(f.get("path") or "").strip() for f in accepted if str(f.get("path") or "").strip())
        try:
            confirm_res = self._call_gateway(
                "POST",
                gateway_path,
                {
                    "mode": "upload_review",
                    "review_id": held_review_id,
                    "doc_path": doc_paths,
                    "operator": upload_payload.get("uploader") or operator,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("confirm upload_review gateway call failed path=%s: %s", gateway_path, exc)
            return self._json(502, {
                "ok": False,
                "error": f"文档已提交审核，但同步状态失败：{exc}",
                "upload": upload_res,
            })
        if self.sync is not None:
            self.sync.wake()
        return self._json(200, {
            "ok": True,
            "item": confirm_res.get("item"),
            "upload": upload_res,
        })

    def _advise(self) -> None:
        """Test advice for a TAPD requirement row (excel_to_tapd on this host). nginx only forwards /api/, so
        /internal/ stays local and the intranet site cannot spend AI calls through it."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_ADVISE_BYTES:
            return self._json(413, {"ok": False, "error": "请求为空或过大"})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"ok": False, "error": "请求格式不对"})
        if not isinstance(payload, dict) or not str(payload.get("title") or "").strip():
            return self._json(400, {"ok": False, "error": "缺少 title（需求主题）"})
        try:
            result = qa.advise(payload, self.kb.index.qa, self.kb.ai)
        except Exception:  # noqa: BLE001
            logger.exception("advise failed")
            return self._json(500, {"ok": False, "error": "服务器处理失败"})
        logger.info("advise hit=%s ok=%s model=%s ms=%s", result["hit"], result["ok"], result["model"], result["elapsed_ms"])
        return self._json(200, result)


class GatewaySync(threading.Thread):
    """Report held files to the Gateway admin page and apply the admin's decisions (Worker pulls; Gateway never calls in)."""

    def __init__(self, kb: KnowledgeBase, base_url: str, token: str, interval: float = SYNC_INTERVAL_SECONDS) -> None:
        super().__init__(name="team-kb-gateway-sync", daemon=True)
        self.kb, self.base_url, self.token, self.interval = kb, base_url.rstrip("/"), token, interval
        self._last_error = ""
        self._features_digest = ""
        self._features_warned = False
        self._qa_sync_warned = False
        self._models_warned = False
        self._applied_model_version = 0
        self._wake = threading.Event()

    def wake(self) -> None:
        self._wake.set()

    def run(self) -> None:
        while True:
            try:
                self.sync_once()
                if self._last_error:
                    logger.warning("gateway sync recovered")
                self._last_error = ""
            except Exception as exc:  # noqa: BLE001 - keep retrying; log each new kind of failure once
                message = "{}: {}".format(type(exc).__name__, exc)
                if message != self._last_error:
                    logger.error("gateway sync failed: %s", message)
                self._last_error = message
            self._wake.wait(self.interval)
            self._wake.clear()

    def sync_once(self) -> None:
        features = [{"path": f["path"], "title": f["title"], "updated_at": f.get("_updated_at", 0)}
                    for f in self.kb.index.features]
        digest = hashlib.sha1(json.dumps(features, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        if digest != self._features_digest:  # last upload time per feature: the Gateway flags archives built on old cases
            try:
                self._call("POST", "/internal/team-kb/features", {"items": features})
                self._features_digest = digest
            except RuntimeError as exc:  # an older Gateway without the endpoint must not stop reviews below
                if not self._features_warned:
                    logger.warning("feature times not reported (retrying each sync): %s", exc)
                self._features_warned = True
        unreported = self.kb.unreported()
        if unreported:
            fields = ("id", "uploader", "group", "owner", "name", "path", "title", "cases", "hits", "uploaded_at", "view_url", "kind", "preview")
            self._call("POST", "/internal/team-kb/reviews", {"items": [{k: m.get(k) for k in fields} for m in unreported[:100]]})
            self.kb.mark_reported([m["id"] for m in unreported[:100]])
        decisions_resp = self._call("GET", "/internal/team-kb/decisions")
        if "require_review" in decisions_resp:
            desired_review = bool(decisions_resp["require_review"])
            if self.kb.require_review != desired_review:
                self.kb.require_review = desired_review
                logger.warning("team kb require_review synced from gateway: %s", desired_review)
        for decision in decisions_resp.get("items", []):
            ok, message = self.kb.apply_decision(decision)
            self._call("POST", "/internal/team-kb/reviews/{}/applied".format(decision.get("id")), {"ok": ok, "message": message})
        if self.kb.qa_vectors is not None:
            try:
                items = self._call("GET", "/internal/team-kb/qa-sync").get("items", [])
                self.kb.qa_vectors.sync_reviewed(items, qa_index=self.kb.index.qa)
                self._qa_sync_warned = False
            except RuntimeError as exc:
                if not self._qa_sync_warned:
                    logger.warning("qa-sync failed (retrying each sync): %s", exc)
                self._qa_sync_warned = True
        if self.kb.ai is not None:
            try:
                payload = self.kb.sanitized_model_pools()
                resp = self._call("POST", "/internal/team-kb/models", {
                    "items": payload["pools"]["main"],
                    "pools": payload["pools"],
                    "channels": payload["channels"],
                    "embedding_model": payload["embedding_model"],
                    "worker_concurrency": payload.get("worker_concurrency", QuestionPoller.WORKERS),
                    "applied_version": self._applied_model_version,
                })
                self._models_warned = False
                desired_ver = int(resp.get("desired_version") or 0)
                overrides = resp.get("overrides")
                if desired_ver > self._applied_model_version and overrides:
                    self.kb.apply_model_overrides(overrides, new_channels=resp.get("new_channels"))
                    self._applied_model_version = desired_ver
                    after = self.kb.sanitized_model_pools()
                    self._call("POST", "/internal/team-kb/models", {
                        "items": after["pools"]["main"],
                        "pools": after["pools"],
                        "channels": after["channels"],
                        "embedding_model": after["embedding_model"],
                        "worker_concurrency": after.get("worker_concurrency", QuestionPoller.WORKERS),
                        "applied_version": self._applied_model_version,
                    })
            except RuntimeError as exc:
                if not self._models_warned:
                    logger.warning("model config sync failed (retrying each sync): %s", exc)
                self._models_warned = True

    def _call(self, method: str, path: str, payload: Optional[Dict] = None) -> Dict:
        return gateway_request(self.base_url, self.token, method, path, payload)


class ModelTaskPoller(threading.Thread):
    """Long-polls Gateway for intranet model discovery / probing / immediate sync tasks."""

    WAIT_SECONDS = 15

    def __init__(self, kb: KnowledgeBase, base_url: str, token: str, sync: Optional[GatewaySync] = None) -> None:
        super().__init__(name="team-kb-model-tasks", daemon=True)
        self.kb, self.base_url, self.token, self.sync = kb, base_url.rstrip("/"), token, sync
        self._last_error = ""

    def run(self) -> None:
        while True:
            try:
                task = gateway_request(
                    self.base_url,
                    self.token,
                    "GET",
                    f"/internal/team-kb/model-tasks/next?wait={self.WAIT_SECONDS}",
                    timeout=self.WAIT_SECONDS + 10,
                )
                if self._last_error:
                    logger.warning("model task poller recovered")
                self._last_error = ""
                if task and task.get("task_id"):
                    self.handle_task(task)
            except Exception as exc:  # noqa: BLE001
                msg = f"{type(exc).__name__}: {exc}"
                if msg != self._last_error:
                    logger.warning("model task poller error (retrying): %s", msg)
                self._last_error = msg
                time.sleep(3)

    def handle_task(self, task: Dict) -> None:
        task_id = str(task.get("task_id") or "")
        kind = str(task.get("kind") or "")
        payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
        result: Dict
        try:
            if kind == "discover":
                data = self.kb.discover_models(
                    channel_id=str(payload.get("channel_id") or ""),
                    base_url=str(payload.get("base_url") or payload.get("endpoint") or ""),
                    api_key=str(payload.get("api_key") or ""),
                )
                result = {"ok": True, "data": data}
            elif kind == "probe":
                data = self.kb.probe_models(
                    list(payload.get("models") or []),
                    channel_id=str(payload.get("channel_id") or ""),
                    base_url=str(payload.get("base_url") or payload.get("endpoint") or ""),
                    api_key=str(payload.get("api_key") or ""),
                )
                result = {"ok": True, "data": data}
            elif kind == "sync_models":
                if self.sync is not None:
                    self.sync.wake()
                result = {"ok": True, "data": {"woken": True}}
            elif kind == "kb_backups_list":
                data = self.kb.snapshots.list_history(commit_limit=int(payload.get("commit_limit") or 30))
                result = {"ok": True, "data": data}
            elif kind == "kb_backup_create":
                data = self.kb.snapshots.create_snapshot(kind="manual", note=str(payload.get("note") or "管理员手动快照"))
                result = {"ok": True, "data": data}
            elif kind == "kb_restore_preview":
                data = self.kb.snapshots.preview_restore(str(payload.get("mode") or ""), str(payload.get("target") or ""))
                result = {"ok": True, "data": data}
            elif kind == "kb_restore_apply":
                data = self.kb.snapshots.apply_restore(
                    str(payload.get("mode") or ""),
                    str(payload.get("target") or ""),
                    operator=str(payload.get("operator") or "管理员"),
                )
                result = {"ok": True, "data": data}
            else:
                result = {"ok": False, "error": f"unknown task kind: {kind}"}
        except ValueError as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}
        gateway_request(
            self.base_url,
            self.token,
            "POST",
            f"/internal/team-kb/model-tasks/{quote(task_id, safe='')}/result",
            result,
        )


class _LockedSession:
    """Serialize only SQLite session operations per topic without blocking parallel AI calls."""

    def __init__(self, store, lock: threading.Lock) -> None:
        self._store = store
        self._lock = lock

    def history(self):
        with self._lock:
            return self._store.history()

    def append(self, question_id, question, answer):
        with self._lock:
            return self._store.append(question_id, question, answer)

    def compact(self, keep):
        with self._lock:
            return self._store.compact(keep)

    def remember(self, text, question_id):
        with self._lock:
            return self._store.remember(text, question_id)

    def recall(self, query):
        with self._lock:
            return self._store.recall(query)


class QuestionPoller(threading.Thread):
    """Long-polls the Gateway for Feishu questions (design §5.1) and answers them in a small thread pool."""

    WAIT_SECONDS = 25
    WORKERS = 12

    def __init__(self, kb: KnowledgeBase, base_url: str, token: str, workers: int = WORKERS, *, table_answer=None,
                 agent_pool: Optional[pi_qa.AgentPool] = None) -> None:
        super().__init__(name="team-kb-table-questions" if table_answer else "team-kb-questions", daemon=True)
        self.kb, self.base_url, self.token = kb, base_url.rstrip("/"), token
        self._table_answer = table_answer
        self._agent_pool = agent_pool
        self._queue_path = "/internal/team-kb/table-questions-v2" if table_answer else "/internal/team-kb/questions"
        self._workers = max(1, int(workers))
        self._pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="team-kb-answer") if not table_answer else None
        self._quota_cond = threading.Condition()
        self._in_flight = 0
        self._channel_inflight: Dict[str, int] = {}
        self._last_error = ""
        self._session_locks = [threading.Lock() for _ in range(32)]

    @staticmethod
    def _model_channel_id(model_entry: Dict) -> str:
        url = str(model_entry.get("base_url") or "").strip()
        key = str(model_entry.get("api_key") or "").strip()
        if not (url and key):
            return ""
        try:
            clean = KnowledgeBase._normalize_api_base(url)
        except ValueError:
            clean = url.rstrip("/")
        return KnowledgeBase._channel_fingerprint(clean, key)

    def _enabled_main_channel_caps(self) -> Optional[Dict[str, Optional[int]]]:
        if self._table_answer is not None or self.kb is None or self.kb.ai is None:
            return None
        models = list(getattr(self.kb.ai, "models", None) or ())
        if not models:
            return None
        conc_map = getattr(self.kb.ai, "pi_channel_concurrency", None) or {}
        caps: Dict[str, Optional[int]] = {}
        for m in models:
            if not isinstance(m, dict) or m.get("enabled", True) is False:
                continue
            cid = self._model_channel_id(m)
            if cid not in caps:
                raw_cap = conc_map.get(cid)
                caps[cid] = raw_cap if (type(raw_cap) is int and 1 <= raw_cap <= 128) else None
        return caps or None

    def _available_slots_locked(self) -> int:
        free_workers = self._workers - self._in_flight
        if free_workers <= 0:
            return 0
        caps = self._enabled_main_channel_caps()
        if caps is None:
            return free_workers
        api_free = 0
        for cid, cap in caps.items():
            if cap is None:
                api_free += free_workers
            else:
                api_free += max(0, cap - self._channel_inflight.get(cid, 0))
        return max(0, min(free_workers, api_free))

    def _reserve_channel_locked(self) -> Optional[str]:
        caps = self._enabled_main_channel_caps()
        if not caps:
            return None
        for cid, cap in caps.items():
            if cap is None or self._channel_inflight.get(cid, 0) < cap:
                self._channel_inflight[cid] = self._channel_inflight.get(cid, 0) + 1
                return cid
        return None

    def _release_slot(self, leased_cid: Optional[str]) -> None:
        with self._quota_cond:
            self._in_flight = max(0, self._in_flight - 1)
            if leased_cid:
                cur = self._channel_inflight.get(leased_cid, 0)
                if cur <= 1:
                    self._channel_inflight.pop(leased_cid, None)
                else:
                    self._channel_inflight[leased_cid] = cur - 1
            self._quota_cond.notify_all()

    def _ai_for_lease(self, ai, leased_cid: Optional[str]):
        models = list(getattr(ai, "models", None) or ())
        if not leased_cid or len(models) <= 1:
            return ai
        with self._quota_cond:
            caps = self._enabled_main_channel_caps() or {}
            inflight = dict(self._channel_inflight)
        preferred: List[Dict] = []
        unsaturated: List[Dict] = []
        saturated: List[Dict] = []
        for m in models:
            cid = self._model_channel_id(m) if isinstance(m, dict) else ""
            if cid == leased_cid:
                preferred.append(m)
            else:
                cap = caps.get(cid)
                if cap is None or inflight.get(cid, 0) < cap:
                    unsaturated.append(m)
                else:
                    saturated.append(m)
        ai_copy = copy.copy(ai)
        ai_copy.models = preferred + unsaturated + saturated
        return ai_copy

    def _wiki_agent(self, item, question_id, leased_cid: Optional[str] = None):
        from wiki_tools import Embeddings

        started = time.perf_counter()
        ai = self._ai_for_lease(self.kb.ai, leased_cid)
        index = self.kb.index.qa
        question, references = str(item.get("text") or ""), item.get("references") or []
        scope = item.get("scope")
        scoped = isinstance(scope, str) and re.fullmatch(r"feishu-v1-[a-f0-9]{32}-[a-f0-9]{32}", scope)
        tools = self.kb.wiki_tools(Embeddings.from_config(ai.pi_embedding), ai=ai)
        session = None
        if scoped:
            lock = self._session_locks[hash(scope) % len(self._session_locks)]
            with lock:
                store = pi_context.SessionStore(self.kb.root / "registry" / "pi-sessions.sqlite3", scope, tools.embedding)
            session = _LockedSession(store, lock)
        clean_question = normalize.mask_text(question.strip()[:500])
        feature_times = {
            str(f.get("path") or ""): int(f.get("_updated_at") or 0)
            for f in self.kb.index.features
            if f.get("path")
        }
        kb_version = f"{len(self.kb.index.features)}:{max(feature_times.values(), default=0)}"
        standalone = (not references) and qa_vector_store.is_standalone_question(clean_question)
        if standalone and session is not None:
            hist = session.history() or {}
            standalone = not (hist.get("turns") or hist.get("summary"))
        if standalone and self.kb.qa_vectors is not None:
            hit = self.kb.qa_vectors.lookup(
                clean_question,
                kb_version=kb_version,
                feature_times=feature_times,
                qa_index=index,
            )
            if hit is not None:
                if hit.get("is_failure"):
                    return {
                        "ok": False,
                        "partial": bool(hit["sources"] and hit["answer"]),
                        "text": hit["answer"],
                        "sources": hit["sources"],
                        "model": "qa-failure-cache",
                        "error": "cached_timeout",
                        "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    }
                result = {
                    "ok": True,
                    "text": hit["answer"],
                    "sources": hit["sources"],
                    "model": "qa-archive" if hit["tier"] == "reviewed" else "qa-cache",
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                }
                if session is not None:
                    session.append(question_id, clean_question, result["text"])
                return result
        if not references:
            retrieval = index.retrieve(clean_question)
            if retrieval["kind"] == "owner":
                result = qa.format_owner_answer(retrieval, started)
                if session is not None:
                    session.append(question_id, clean_question, result["text"])
                return result
        evidence_store = pi_context.EvidenceStore(self.kb.root / "registry" / "pi-sessions.sqlite3")
        extra_kwargs = {"pool": self._agent_pool}
        agent_sig = inspect.signature(qa.answer_with_agent).parameters
        if "evidence_store" in agent_sig:
            extra_kwargs["evidence_store"] = evidence_store
        group_hint = str(item.get("group_hint") or "").strip()[:40]
        if group_hint and "group_hint" in agent_sig:
            extra_kwargs["group_hint"] = group_hint
        if session is None:
            if "question_id" in agent_sig:
                extra_kwargs["question_id"] = question_id
            result = qa.answer_with_agent(question, ai, references, tools, **extra_kwargs)
        else:
            result = qa.answer_with_agent(question, ai, references, tools, session, question_id, **extra_kwargs)
        if standalone and self.kb.qa_vectors is not None:
            self.kb.qa_vectors.record_fast(clean_question, result, kb_version, qa_index=index)
        return result

    def _run_pooled(self, item: Dict, leased_cid: Optional[str]) -> None:
        try:
            self.answer_one(item, leased_cid=leased_cid)
        finally:
            self._release_slot(leased_cid)

    def run(self) -> None:
        while True:
            try:
                if self._pool is None:
                    for item in self.poll_once():
                        self.answer_one(item)
                else:
                    with self._quota_cond:
                        slots = self._available_slots_locked()
                        while slots <= 0:
                            self._quota_cond.wait(timeout=1.0)
                            slots = self._available_slots_locked()
                    items = self.poll_once(limit=slots)
                    if items:
                        with self._quota_cond:
                            for item in items:
                                self._in_flight += 1
                                leased_cid = self._reserve_channel_locked()
                                self._pool.submit(self._run_pooled, item, leased_cid)
                if self._last_error:
                    logger.warning("question polling recovered")
                self._last_error = ""
            except Exception as exc:  # noqa: BLE001 - keep polling; log each new kind of failure once
                message = "{}: {}".format(type(exc).__name__, exc)
                if message != self._last_error:
                    logger.error("question polling failed: %s", message)
                self._last_error = message
                time.sleep(15 if "HTTP 404" in message else 5)

    def poll_once(self, limit: Optional[int] = None) -> List[Dict]:
        path = "{}?wait={}".format(self._queue_path, self.WAIT_SECONDS)
        if limit is not None and self._table_answer is None:
            path += "&limit={}".format(max(1, int(limit)))
        return list(self._call("GET", path, timeout=self.WAIT_SECONDS + 15).get("items") or [])

    def answer_one(self, item: Dict, *, leased_cid: Optional[str] = None) -> Dict:
        question_id = str(item.get("id") or "")
        if self._table_answer is not None:
            try:
                result = self._table_answer(item)
            except Exception:
                logger.warning("table lookup failed")
                result = {"ok": False, "reason": "lookup_failed"}
            try:
                self._call("POST", "{}/{}/answer".format(self._queue_path, quote(question_id, safe="")), result,
                           timeout=10)
            except Exception:
                logger.warning("table answer delivery failed")
            return result
        try:
            if getattr(self.kb.ai, "wiki_engine", "direct") == "pi" and hasattr(self.kb.ai, "pi_settings"):
                result = self._wiki_agent(item, question_id, leased_cid=leased_cid)
            else:
                result = qa.answer(str(item.get("text") or ""), self.kb.index.qa, self.kb.ai,
                                   references=item.get("references") or [])
        except Exception as exc:  # noqa: BLE001 - the asker still gets a reply from the Gateway
            logger.exception("question failed id=%s", question_id)
            result = {"ok": False, "reason": type(exc).__name__, "text": "", "sources": []}
        logger.warning("question answered id=%s ok=%s sources=%s model=%s ms=%s error=%s", question_id, result.get("ok"),
                       [s.get("title") for s in result.get("sources") or []], result.get("model"),
                       result.get("elapsed_ms"), result.get("error", ""))
        try:
            self._call("POST", "/internal/team-kb/questions/{}/answer".format(quote(question_id, safe="")), result)
        except Exception as exc:  # noqa: BLE001
            logger.error("answer delivery failed id=%s: %s", question_id, exc)
        return result

    def _call(self, method: str, path: str, payload: Optional[Dict] = None, timeout: float = 20) -> Dict:
        return gateway_request(self.base_url, self.token, method, path, payload, timeout=timeout)


class WorkbenchQaGatewayError(RuntimeError):
    def __init__(self, status: int, detail: str = "") -> None:
        self.status = status if status in WORKBENCH_QA_ERRORS else 502
        super().__init__(detail or WORKBENCH_QA_ERRORS[self.status])


def gateway_request(base_url: str, token: str, method: str, path: str, payload: Optional[Dict] = None,
                    timeout: float = 20) -> Any:
    endpoint = path.split("?", 1)[0]
    is_workbench_qa = endpoint.startswith(("/internal/team-kb/workbench/qa/", "/internal/team-kb/workbench/qa-archive/")) or endpoint == "/internal/team-kb/workbench/qa"
    if is_workbench_qa and method == "POST" and endpoint.endswith(("/correct", "/draft", "/archive-imported")):
        timeout = max(timeout, 120)
    request = Request(
        base_url + path, method=method,
        data=None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        # Own User-Agent: Cloudflare rejects the default "Python-urllib/x.y" (error 1010).
        headers={"Authorization": "Bearer " + token, "X-Feishu-Worker-Id": "team-kb",
                 "Content-Type": "application/json", "User-Agent": "team-kb/1.0"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read()
            if endpoint == "/internal/team-kb/workbench/qa/export":
                if response.headers.get_content_type() != QA_XLSX_TYPE:
                    raise WorkbenchQaGatewayError(502)
                return body
            return json.loads(body.decode("utf-8") or "{}")
    except HTTPError as exc:
        if is_workbench_qa:
            detail = ""
            with exc:
                if exc.code in WORKBENCH_QA_ERRORS:
                    try:
                        data = json.loads(exc.read(4096))
                        message = data.get("detail") if isinstance(data, dict) else None
                        if isinstance(message, str) and len(message) <= 300 and message.isprintable():
                            detail = message
                    except (ValueError, OSError):
                        pass
            raise WorkbenchQaGatewayError(exc.code, detail) from None
        raise RuntimeError("{} {} -> HTTP {}".format(method, path.split("?")[0], exc.code)) from None
    except URLError as exc:
        raise RuntimeError("{} {} -> {}".format(method, path.split("?")[0], exc.reason)) from None


class CardWorker(threading.Thread):
    """Writes the feature card of each stored upload in the background (one AI call takes ~10–60 s)."""

    RETRY_SECONDS = 60

    def __init__(self, kb: KnowledgeBase, ai: "cards.CardAI") -> None:
        super().__init__(name="team-kb-cards", daemon=True)
        self.kb, self.ai = kb, ai
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._queued: set = set()
        self._guard = threading.Lock()

    def enqueue(self, rel: str) -> None:
        with self._guard:
            if rel in self._queued:
                return
            self._queued.add(rel)
        self._queue.put(rel)

    def run(self) -> None:
        while True:
            rel = self._queue.get()
            with self._guard:
                self._queued.discard(rel)
            for attempt in (1, 2):
                try:
                    if rel.startswith("@import:"):
                        self.process_import(rel.removeprefix("@import:"))
                    else:
                        logger.warning("card %s: %s", rel, self.process(rel))
                    break
                except Exception as exc:  # noqa: BLE001 - one retry, then the page keeps showing no card
                    logger.error("card failed (attempt %s) path=%s: %s", attempt, rel, exc)
                    if attempt == 1:
                        time.sleep(self.RETRY_SECONDS)

    def resume_imports(self) -> None:
        for path in (self.kb.root / "inbox" / "_imports").glob("*/state.json"):
            if not re.fullmatch(r"[a-f0-9]{32}", path.parent.name):
                continue
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.warning("cannot read Wiki import state id=%s", path.parent.name)
                continue
            if state.get("status") in {"queued", "running"}:
                self.enqueue("@import:" + path.parent.name)

    def process_import(self, identifier: str) -> None:
        folder = self.kb.root / "inbox" / "_imports" / identifier
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        if state["status"] not in {"queued", "running"}:
            return
        state.update(status="running", ready=0)
        _save_import_state(folder, state)
        try:
            prepared = []
            for index, part in enumerate(state["parts"]):
                rel = Path(part["path"])
                target = self.kb.root / "cases" / rel
                target_card = self.kb.root / "cards" / rel
                staged_card = folder / f"{index}.card.md"
                stored = (folder / f"{index}.md").read_text(encoding="utf-8")
                old = target.read_text(encoding="utf-8") if target.is_file() else None
                reuse = old is not None and _same_content(old, stored) and target_card.is_file()
                prepared.append((part, target, target_card, stored, staged_card, reuse))

            pending = [(str(index), item[3]) for index, item in enumerate(prepared)
                       if not item[-1] and not item[-2].is_file()]
            state["ready"] = len(prepared) - len(pending)
            _save_import_state(folder, state)

            def stage_card(doc_id, card, sources=None):
                target = prepared[int(doc_id)][-2]
                if sources:
                    evidence = folder / f"{doc_id}.sources.json"
                    temporary = evidence.with_suffix(".tmp")
                    build_site.write(temporary, json.dumps(sources, ensure_ascii=False))
                    temporary.replace(evidence)
                temporary = target.with_suffix(".tmp")
                build_site.write(temporary, card)
                temporary.replace(target)
                state["ready"] += 1
                _save_import_state(folder, state)

            size = getattr(self.ai, "pi_import_batch_size", 0)
            if size and pending:
                from pi_cards import ImportContext, generate_batch

                context = ImportContext(getattr(self.ai, "pi_import_background", ()))
                for index, (_, _, _, stored, staged_card, _) in enumerate(prepared):
                    evidence = folder / f"{index}.sources.json"
                    if staged_card.is_file() and evidence.is_file():
                        try:
                            sources = json.loads(evidence.read_text(encoding="utf-8"))
                        except (ValueError, OSError):
                            logger.warning("Cannot restore Pi card evidence for import %s, document %s", identifier, index)
                        else:
                            context.remember(str(index), stored, sources)

                def generate(members):
                    result = generate_batch(self.ai.models, self.ai.timeout, members,
                                            settings=self.ai.pi_settings, context=context)
                    for doc_id, stored in members:
                        if doc_id in result.cards:
                            stage_card(doc_id, result.cards[doc_id], result.sources[doc_id])
                            context.remember(doc_id, stored, result.sources[doc_id])
                    return result

                for offset in range(0, len(pending), size):
                    batch = pending[offset:offset + size]
                    result = generate(batch)
                    for doc_id, stored in batch:
                        if doc_id not in result.cards:
                            partial = generate([(doc_id, stored)])
                            if doc_id not in partial.cards:
                                raise cards.CardError("Pi 未能生成可追溯的卡片。")
            else:
                for doc_id, stored in pending:
                    card_data = cards.card_input(stored)
                    if card_data is None:
                        raise ValueError("用例无法生成卡片。")
                    card, _ = self.ai.generate(*card_data)
                    if not card:
                        raise cards.CardError("卡片为空。")
                    stage_card(doc_id, card)

            with self.kb.lock:
                for part, target, target_card, stored, _, reuse in prepared:
                    old = target.read_text(encoding="utf-8") if target.is_file() else None
                    same = old is not None and _same_content(old, stored)
                    if (not same and _document_digest(old) != part["original"]) or (reuse and (not same or not target_card.is_file())):
                        raise ValueError("等候生成卡片期间有同名用例更新，请核对新版本。")
                publishing = folder / "publishing"
                if any(not item[-1] for item in prepared):
                    publishing.touch()
                for _, target, target_card, stored, staged_card, reuse in prepared:
                    if not reuse:
                        # Write the companion first so the case can only match the staged version once its card is present.
                        for path, content in ((target_card, staged_card.read_text(encoding="utf-8")), (target, stored)):
                            path.parent.mkdir(parents=True, exist_ok=True)
                            temporary = path.with_suffix(".import-tmp")
                            build_site.write(temporary, content)
                            temporary.replace(path)
                if publishing.is_file():
                    build_site.build(self.kb.root)
                    self.kb._git_commit(state["uploader"], [part["path"] for part in state["parts"]], include_cards=True)
                    self.kb._reload_index()
                    if self.kb.coverage_queue:
                        self.kb.coverage_queue.submit([part['path'] for part in state['parts']])
                state["status"] = "done"
                _save_import_state(folder, state)
        except (OSError, ValueError, cards.CardError) as exc:
            logger.warning("Wiki import failed id=%s ready=%s kind=%s", identifier, state["ready"], type(exc).__name__)
            reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("等候生成卡片") else "导入未完成，可以重传原文继续。"
            state.update(status="failed", error=reason)
            _save_import_state(folder, state)

    def process(self, rel: str) -> str:
        case_path = self.kb.root / "cases" / rel
        if not case_path.is_file():
            return "skipped: case file gone"
        stored = case_path.read_text(encoding="utf-8")
        is_prose = False
        source = cards.card_input(stored)
        if source is None:
            source = cards.prose_card_input(stored)
            is_prose = True
        if source is None:
            return "skipped: empty or index document"
        gen = getattr(self.ai, "generate_prose", None) if is_prose else None
        card, model = (gen or self.ai.generate)(*source)  # slow; outside the lock
        with self.kb.lock:
            if not case_path.is_file() or case_path.read_text(encoding="utf-8") != stored:
                return "skipped: case changed meanwhile (the newer upload queued its own card)"
            target = self.kb.root / "cards" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            build_site.write(target, card)
            build_site.build(self.kb.root)
            try:
                cards.commit(self.kb.root, [rel], model)
            except (OSError, subprocess.CalledProcessError) as exc:
                logger.error("git commit (card) failed: %s", getattr(exc, "stderr", exc))
            self.kb._reload_index()
        return "written by " + model


def _gateway_settings(agent_config: str) -> Optional[Tuple[str, str]]:
    if not agent_config or not Path(agent_config).is_file():
        return None
    runtime = json.loads(Path(agent_config).read_text(encoding="utf-8")).get("runtime") or {}
    base_url, token = str(runtime.get("gateway_base_url") or ""), str(runtime.get("worker_token") or "")
    return (base_url, token) if base_url.startswith(("http://", "https://")) and token else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True)
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--public-url", default="", help="intranet base URL of the site, for the admin's full-text links")
    parser.add_argument("--backup-dir", default="", help="directory for daily snapshots (defaults to <root>-backups)")
    parser.add_argument("--agent-config", default="", help="feishu-agent Worker config.json (gateway_base_url, worker_token)")
    parser.add_argument("--ai-config", default="", help="ai.json with the card models (see cards.py); absent = no cards")
    parser.add_argument("--audit-now", action="store_true", help="run one nightly gap audit against Gateway immediately and exit")
    parser.add_argument("--no-auth", action="store_true", help="disable AD login requirement on /api/upload")
    parser.add_argument("--enable-audit-confirm", action="store_true", help="expose intranet /audit-confirm.html confirmation workflow")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    kb = KnowledgeBase(
        Path(args.root),
        public_url=args.public_url,
        backup_root=Path(args.backup_dir) if args.backup_dir else None,
    )
    kb.index.load()
    Handler.kb = kb
    Handler.audit_confirm_enabled = bool(args.enable_audit_confirm or os.getenv("TEAM_KB_AUDIT_CONFIRM", "").strip() == "1")
    Handler.auth = None if (args.no_auth or args.audit_now) else ad_auth.AuthManager(kb.root, groups_fn=kb.groups)
    gateway = _gateway_settings(args.agent_config)
    ai = cards.CardAI.from_file(args.ai_config)
    kb.ai = ai
    kb.ai_config_path = Path(args.ai_config) if args.ai_config else None
    agent_pool = None
    if gateway and ai is not None and ai.wiki_engine == "pi":
        from wiki_tools import Embeddings

        pi_context.SessionStore.initialize(kb.root / "registry" / "pi-sessions.sqlite3")
        kb.qa_vectors = qa_vector_store.QaVectorStore(
            kb.root / "registry" / "qa-vectors.sqlite3",
            Embeddings.from_config(ai.pi_embedding) if ai.pi_embedding else None,
        )
        agent_pool = pi_qa.AgentPool(QuestionPoller.WORKERS)
        try:
            agent_pool.warm()
            if ai.pi_subagents is not None:
                ai.pi_subagents._agent_pool.warm()
        except cards.CardError as exc:
            logger.error("Pi 常驻进程初始化失败 %s", exc)
        if ai.pi_embedding:
            def schedule_preindex():
                def run_preindex():
                    from wiki_tools import Embeddings

                    tools = kb.wiki_tools(Embeddings.from_config(ai.pi_embedding))
                    stats = tools.preindex_vectors()
                    logger.info("Wiki 向量预热完成 %s", stats)

                threading.Thread(target=run_preindex, name="team-kb-vector-preindex", daemon=True).start()

            kb._on_index_loaded = schedule_preindex
            if not args.audit_now:
                schedule_preindex()
    if args.audit_now:
        if not gateway:
            raise SystemExit("--audit-now requires --agent-config with runtime.gateway_base_url / worker_token")
        result = nightly_audit.run_once(
            kb, lambda method, path, payload=None: gateway_request(*gateway, method, path, payload), force=True,
        )
        print(json.dumps(result or {}, ensure_ascii=False))
        return
    if gateway:
        sync_thread = GatewaySync(kb, *gateway)
        Handler.gateway_call = staticmethod(lambda method, path, payload=None: gateway_request(*gateway, method, path, payload))
        Handler.sync = sync_thread
        if ai is not None and ai.wiki_engine == 'pi':
            kb.coverage_queue = gap_coverage.CoverageQueue(kb, Handler.gateway_call)
        sync_thread.start()
        ModelTaskPoller(kb, *gateway, sync=sync_thread).start()
        QuestionPoller(kb, *gateway, agent_pool=agent_pool).start()
        if ai is not None and ai.wiki_engine == "pi":
            nightly_audit.NightlyAuditWorker(
                kb, lambda method, path, payload=None: gateway_request(*gateway, method, path, payload),
            ).start()
        legacy_origins = os.getenv("WECOM_TABLE_AI_ORIGINS", "").strip()
        if legacy_origins or (ai is not None and ai.wecom_tables_configured):
            table_ai = table_qa.select_company_ai(ai, legacy_origins)
            QuestionPoller(kb, *gateway, table_answer=lambda item: table_qa.answer_table(item, table_ai)).start()
            if table_ai is None:
                logger.warning("WeCom table model configuration does not match a usable HTTPS model")
    else:
        logger.warning("gateway sync and Feishu questions disabled: no --agent-config with runtime.gateway_base_url / worker_token")
    if ai:
        kb.cards = CardWorker(kb, ai)
        kb.cards.resume_imports()
        kb.cards.start()
        logger.warning("card generation enabled: %s", ", ".join(m["model"] for m in ai.models))
    else:
        logger.warning("card generation disabled: no usable --ai-config")
    snapshot_scheduler = None
    if not args.audit_now:
        _sync_entry_pages(kb.root / "site", include_audit_confirm=Handler.audit_confirm_enabled)
        snapshot_scheduler = snapshots.SnapshotScheduler(kb.snapshots)
        snapshot_scheduler.start()
    try:
        with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
            logger.warning("team-kb service listening on 127.0.0.1:%s", args.port)
            server.serve_forever()
    finally:
        if kb.coverage_queue:
            kb.coverage_queue.close()
        if snapshot_scheduler is not None:
            snapshot_scheduler.stop()
        if agent_pool is not None:
            agent_pool.close()
        if ai is not None and ai.pi_subagents is not None:
            ai.pi_subagents.close()


if __name__ == "__main__":
    main()
