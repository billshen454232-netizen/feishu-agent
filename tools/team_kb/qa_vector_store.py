"""Two-tier QA vector store on Team KB Worker (reviewed archive + fast auto-cache)."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from typing import Any, Optional

import normalize
import qa

logger = logging.getLogger(__name__)

SEMANTIC_THRESHOLD = 0.88
CONFLICT_THRESHOLD = 0.85
MAX_DIMENSIONS = 4096
DEFAULT_FAILURE_TTL_SECONDS = 8 * 3600

_NON_WORD = re.compile(r"[^\w\u4e00-\u9fff]+")
_FOLLOWUP_PREFIX = re.compile(r"^(?:它|他|她|那它|那他|那她|这个|那个|这些|那些|上面|上述|刚才|继续|再问|补充|前面)")
_ASCII_CODE = re.compile(r"[a-z0-9_.-]+")
_SEASON_CODE = re.compile(r"\b(?:s|w)\d+\b", re.I)
_GENERIC_TERMS = frozenset({
    "介绍", "一下", "怎么", "什么", "如何", "哪些", "配合", "队友", "条件", "规则", "限制",
    "效果", "机制", "功能", "用例", "测试", "影响", "作用", "区别", "解锁", "获取", "攻略",
    "说明", "详情", "玩法", "系统", "问题", "负责", "对应", "相关", "具体", "内容",
    "建造", "修建", "搭建", "使用", "制作", "开启", "方法", "步骤", "方式", "操作", "流程",
})
_GENERIC_PATTERN = re.compile("|".join(sorted(_GENERIC_TERMS, key=len, reverse=True)))
_NOT_FOUND_MARKERS = ("知识库里没有相关记录", "没有找到和这个问题相关", "知识库中没有匹配资料", "未检索到", "没有相关记录")
_TRANSIENT_FAILURE_MARKERS = (
    "HTTP 429", "HTTP 50", "HTTP 52", "HTTP 53", "HTTP 54",
    "繁忙", "启动失败", "未返回就绪", "已关闭", "连接", "unavailable",
)
_STRUCTURAL_FAILURE_MARKERS = ("timeout", "超时", "context_budget", "no_valid_answer", "length", "toolUse")
DEFAULT_FAILURE_NOTICE = "该问题在线检索耗时较长（已超在线时限），已自动记入今晚 20:00 后台深度巡检队列；请稍后查阅归档结果或补充相关文档。"


def is_structural_failure(answer: dict[str, Any]) -> bool:
    """True when an unsuccessful answer reflects overload/timeout rather than a transient API hiccup."""
    if answer.get("ok") is not False:
        return False
    if str(answer.get("model") or "").startswith("qa-"):
        return False
    err = str(answer.get("error") or "")
    if any(marker.lower() in err.lower() for marker in _TRANSIENT_FAILURE_MARKERS):
        return False
    return bool(answer.get("partial") is True or any(m in err for m in _STRUCTURAL_FAILURE_MARKERS))


def normalize_question(text: str) -> str:
    return _NON_WORD.sub("", (text or "").lower())


def is_standalone_question(question: str) -> bool:
    clean = (question or "").strip()
    return len(clean) >= 3 and not _FOLLOWUP_PREFIX.match(clean)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unit(vector: list[float]) -> tuple[float, ...]:
    scale = max(map(abs, vector)) or 1.0
    scaled = [float(value) / scale for value in vector]
    norm = math.sqrt(sum(value * value for value in scaled)) or 1.0
    return tuple(value / norm for value in scaled)


def _pack(vector: tuple[float, ...]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _unpack(blob: bytes | None) -> tuple[float, ...] | None:
    if not blob or len(blob) % 4 != 0 or len(blob) > MAX_DIMENSIONS * 4:
        return None
    vec = struct.unpack(f"<{len(blob) // 4}f", blob)
    return vec if all(map(math.isfinite, vec)) and any(vec) else None


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right))


def _rare_terms(text: str, qa_index: Optional[qa.QAIndex]) -> tuple[set[str], bool]:
    stripped = _GENERIC_PATTERN.sub(" ", qa.QUESTION_WORDS.sub(" ", (text or "").lower()))
    has_idf = bool(qa_index is not None and getattr(qa_index, "_idf", None))
    terms = set()
    for gram in qa.grams(stripped):
        if len(gram) < 2 or gram in _GENERIC_TERMS:
            continue
        if has_idf:
            if qa_index._idf.get(gram, 0.0) >= 2.0:
                terms.add(gram)
        else:
            terms.add(gram)
    return terms, has_idf


def _entities_compatible(query: str, cand_question: str, cand_context: str,
                         qa_index: Optional[qa.QAIndex] = None) -> bool:
    q_low = (query or "").lower()
    c_low = f"{cand_question} {cand_context}".lower()
    q_codes = {tok for tok in _ASCII_CODE.findall(q_low) if any(ch.isdigit() for ch in tok) or len(tok) >= 3}
    for code in q_codes:
        if code not in c_low:
            return False
    q_seasons = set(_SEASON_CODE.findall(q_low))
    c_seasons = set(_SEASON_CODE.findall((cand_question or "").lower()))
    if q_seasons and c_seasons and not (q_seasons <= c_seasons):
        return False

    q_rare, has_idf = _rare_terms(query, qa_index)
    c_rare, _ = _rare_terms(cand_question, qa_index)
    min_q_ratio = 0.6 if has_idf else 0.5
    if q_rare:
        q_hits = sum(1 for term in q_rare if term in c_low)
        if q_hits / len(q_rare) < min_q_ratio:
            return False
    if c_rare:
        c_hits = sum(1 for term in c_rare if term in q_low)
        if c_hits / len(c_rare) < 0.5:
            return False
    return True


def _is_not_found_answer(answer: dict[str, Any]) -> bool:
    if answer.get("sources"):
        return False
    text = str(answer.get("text") or "")
    return any(marker in text for marker in _NOT_FOUND_MARKERS)


class QaVectorStore:
    """Two-tier semantic QA store: reviewed archive (authoritative) + fast auto-cache."""

    def __init__(self, path: Path, embedding=None) -> None:
        self.path = Path(path)
        self.embedding = embedding
        self._lock = threading.Lock()
        self.initialize(self.path)

    @staticmethod
    def initialize(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(sqlite3.connect(path, timeout=4)) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS reviewed_qa (
                    archive_id INTEGER PRIMARY KEY,
                    question TEXT NOT NULL,
                    source_question TEXT NOT NULL DEFAULT '',
                    norm_question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    source_paths_json TEXT NOT NULL DEFAULT '[]',
                    scripts TEXT NOT NULL DEFAULT '',
                    stale INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    embedding_id TEXT NOT NULL DEFAULT '',
                    digest TEXT NOT NULL DEFAULT '',
                    vector BLOB
                );
                CREATE TABLE IF NOT EXISTS fast_qa (
                    qa_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    norm_question TEXT NOT NULL,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    source_paths_json TEXT NOT NULL DEFAULT '[]',
                    is_not_found INTEGER NOT NULL DEFAULT 0,
                    is_failure INTEGER NOT NULL DEFAULT 0,
                    expires_at INTEGER NOT NULL DEFAULT 0,
                    kb_version TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    embedding_id TEXT NOT NULL DEFAULT '',
                    digest TEXT NOT NULL DEFAULT '',
                    vector BLOB
                );
                """
            )
            cols = {row[1] for row in db.execute("PRAGMA table_info(fast_qa)")}
            if "is_failure" not in cols:
                db.execute("ALTER TABLE fast_qa ADD COLUMN is_failure INTEGER NOT NULL DEFAULT 0")
            if "expires_at" not in cols:
                db.execute("ALTER TABLE fast_qa ADD COLUMN expires_at INTEGER NOT NULL DEFAULT 0")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=4)
        conn.row_factory = sqlite3.Row
        return conn

    def _embed_id(self) -> str:
        return str(getattr(self.embedding, "identity", "") or "")

    def _embed_one(self, text: str) -> Optional[tuple[float, ...]]:
        if self.embedding is None or not text.strip():
            return None
        try:
            vectors = self.embedding.embed([text[:1200]])
        except Exception as exc:  # noqa: BLE001
            logger.warning("QA 向量计算失败（%s）", type(exc).__name__)
            return None
        if not vectors or not vectors[0]:
            return None
        return _unit(vectors[0])

    def _embed_many(self, texts: list[str]) -> list[Optional[tuple[float, ...]]]:
        if self.embedding is None or not texts:
            return [None] * len(texts)
        results: list[Optional[tuple[float, ...]]] = []
        for offset in range(0, len(texts), 8):
            batch = [t[:1200] for t in texts[offset:offset + 8]]
            try:
                vectors = self.embedding.embed(batch)
                results.extend(_unit(v) for v in vectors)
            except Exception as exc:  # noqa: BLE001
                logger.warning("QA 批量向量计算失败（%s）", type(exc).__name__)
                results.extend([None] * len(batch))
        return results

    def sync_reviewed(self, items: list[dict[str, Any]], *, qa_index: Optional[qa.QAIndex] = None) -> dict[str, int]:
        """Mirror Gateway active team-kb archives and purge conflicting fast_qa entries."""
        emb_id = self._embed_id()
        with self._lock, closing(self._connect()) as db:
            existing = {
                int(row["archive_id"]): dict(row)
                for row in db.execute("SELECT * FROM reviewed_qa")
            }
            active_ids = {int(item["archive_id"]) for item in items if item.get("archive_id")}
            removed = [aid for aid in existing if aid not in active_ids]
            need_embed: list[tuple[dict[str, Any], str, str]] = []
            prepared: list[tuple[dict[str, Any], str, str, Optional[bytes]]] = []

            for item in items:
                aid = int(item["archive_id"])
                q = normalize.mask_text(str(item.get("canonical_question") or "").strip())[:300]
                sq = normalize.mask_text(str(item.get("source_question") or "").strip())[:300]
                ans = normalize.mask_text(str(item.get("answer") or "").strip())[:3000]
                scripts = normalize.mask_text(str(item.get("scripts") or "").strip())[:300]
                if not q or not ans:
                    continue
                embed_text = f"{q}\n{scripts}".strip() if scripts else q
                dig = _digest(f"{q}\n{sq}\n{ans}\n{scripts}")
                prev = existing.get(aid)
                if prev and prev["digest"] == dig and prev["embedding_id"] == emb_id and prev["vector"] is not None:
                    prepared.append((item, q, dig, prev["vector"]))
                elif self.embedding is not None:
                    need_embed.append((item, q, dig))
                else:
                    prepared.append((item, q, dig, None))

            if need_embed:
                vecs = self._embed_many([
                    f"{q}\n{item.get('scripts', '')}".strip() if item.get("scripts") else q
                    for item, q, _ in need_embed
                ])
                for (item, q, dig), vec in zip(need_embed, vecs):
                    prepared.append((item, q, dig, _pack(vec) if vec is not None else None))

            with db:
                if removed:
                    placeholders = ",".join("?" for _ in removed)
                    db.execute(f"DELETE FROM reviewed_qa WHERE archive_id IN ({placeholders})", removed)
                for item, q, dig, blob in prepared:
                    aid = int(item["archive_id"])
                    sq = normalize.mask_text(str(item.get("source_question") or "").strip())[:300]
                    ans = normalize.mask_text(str(item.get("answer") or "").strip())[:3000]
                    scripts = normalize.mask_text(str(item.get("scripts") or "").strip())[:300]
                    db.execute(
                        """
                        INSERT INTO reviewed_qa (
                            archive_id, question, source_question, norm_question, answer,
                            sources_json, source_paths_json, scripts, stale, updated_at,
                            embedding_id, digest, vector
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(archive_id) DO UPDATE SET
                            question=excluded.question, source_question=excluded.source_question,
                            norm_question=excluded.norm_question, answer=excluded.answer,
                            sources_json=excluded.sources_json, source_paths_json=excluded.source_paths_json,
                            scripts=excluded.scripts, stale=excluded.stale, updated_at=excluded.updated_at,
                            embedding_id=excluded.embedding_id, digest=excluded.digest, vector=excluded.vector
                        """,
                        (
                            aid, q, sq, normalize_question(q), ans,
                            json.dumps(item.get("sources") or [], ensure_ascii=False),
                            json.dumps(item.get("source_paths") or [], ensure_ascii=False),
                            scripts, 1 if item.get("stale") else 0, int(item.get("updated_at") or 0),
                            emb_id, dig, blob,
                        ),
                    )
                purged = self._purge_conflicting_fast_locked(db, emb_id, qa_index=qa_index)
            return {"synced": len(prepared), "removed": len(removed), "purged_fast": purged}

    def _purge_conflicting_fast_locked(self, db: sqlite3.Connection, emb_id: str, *,
                                       qa_index: Optional[qa.QAIndex] = None) -> int:
        reviewed_rows = db.execute("SELECT * FROM reviewed_qa").fetchall()
        fast_rows = db.execute("SELECT * FROM fast_qa").fetchall()
        if not reviewed_rows or not fast_rows:
            return 0
        delete_ids: set[int] = set()
        rev_norms = []
        for rev in reviewed_rows:
            norms = {rev["norm_question"]}
            if rev["source_question"]:
                norms.add(normalize_question(rev["source_question"]))
            norms.discard("")
            vec = _unpack(rev["vector"]) if rev["embedding_id"] == emb_id else None
            rev_norms.append((rev, norms, vec))

        for fast in fast_rows:
            f_vec = _unpack(fast["vector"]) if fast["embedding_id"] == emb_id else None
            for rev, norms, r_vec in rev_norms:
                if fast["norm_question"] and fast["norm_question"] in norms:
                    delete_ids.add(int(fast["qa_id"]))
                    break
                if f_vec is not None and r_vec is not None and _cosine(f_vec, r_vec) >= CONFLICT_THRESHOLD:
                    context = f"{rev['scripts']} {rev['answer']}"
                    if _entities_compatible(fast["question"], rev["question"], context, qa_index=qa_index):
                        delete_ids.add(int(fast["qa_id"]))
                        break
        if delete_ids:
            placeholders = ",".join("?" for _ in delete_ids)
            db.execute(f"DELETE FROM fast_qa WHERE qa_id IN ({placeholders})", tuple(delete_ids))
        return len(delete_ids)

    def record_fast(self, question: str, answer: dict[str, Any], kb_version: str, *,
                    qa_index: Optional[qa.QAIndex] = None, now: Optional[int] = None,
                    failure_ttl_seconds: int = DEFAULT_FAILURE_TTL_SECONDS) -> bool:
        """Store a standalone Pi answer (or structural timeout fallback) into fast_qa, purging older conflicts."""
        model_name = str(answer.get("model") or "")
        if model_name.startswith("qa-"):
            return False
        is_ok = answer.get("ok") is True
        is_fail = not is_ok and is_structural_failure(answer)
        if not is_ok and not is_fail:
            return False
        q = normalize.mask_text((question or "").strip())[:500]
        raw_text = str(answer.get("text") or "").strip()
        if is_fail and not raw_text:
            raw_text = DEFAULT_FAILURE_NOTICE
        text = normalize.mask_text(raw_text)[:3000]
        if not q or not text or not is_standalone_question(q):
            return False
        norm_q = normalize_question(q)
        if not norm_q:
            return False

        sources = [s for s in (answer.get("sources") or []) if isinstance(s, dict)][:5]
        source_paths = [str(s.get("path") or "") for s in sources if s.get("path")]
        is_nf = 1 if (is_ok and _is_not_found_answer(answer)) else 0
        timestamp = int(time.time()) if now is None else int(now)
        expires_at = timestamp + max(60, int(failure_ttl_seconds)) if is_fail else 0
        emb_id = self._embed_id()
        vec = self._embed_one(q)
        blob = _pack(vec) if vec is not None else None
        dig = _digest(f"{q}\n{text}")

        with self._lock, closing(self._connect()) as db:
            # Skip storing in fast_qa if an active non-stale reviewed answer already covers this question.
            for rev in db.execute("SELECT * FROM reviewed_qa WHERE stale = 0"):
                rev_norms = {rev["norm_question"], normalize_question(rev["source_question"])}
                if norm_q in rev_norms:
                    return False
                if vec is not None and rev["embedding_id"] == emb_id:
                    r_vec = _unpack(rev["vector"])
                    if r_vec is not None and _cosine(vec, r_vec) >= SEMANTIC_THRESHOLD:
                        if _entities_compatible(q, rev["question"], f"{rev['scripts']} {rev['answer']}", qa_index=qa_index):
                            return False

            # Deduplicate / overwrite older conflicting rows inside fast_qa (never let a failure clobber a valid answer).
            conflicts: list[int] = []
            for row in db.execute("SELECT * FROM fast_qa"):
                same = row["norm_question"] == norm_q
                if not same and vec is not None and row["embedding_id"] == emb_id:
                    r_vec = _unpack(row["vector"])
                    if r_vec is not None and _cosine(vec, r_vec) >= SEMANTIC_THRESHOLD:
                        same = _entities_compatible(q, row["question"], row["answer"], qa_index=qa_index)
                if same:
                    row_valid = (not row["is_failure"]) and (not row["expires_at"] or int(row["expires_at"]) > timestamp)
                    if is_fail and row_valid:
                        return False
                    conflicts.append(int(row["qa_id"]))
            with db:
                if conflicts:
                    placeholders = ",".join("?" for _ in conflicts)
                    db.execute(f"DELETE FROM fast_qa WHERE qa_id IN ({placeholders})", conflicts)
                db.execute(
                    """
                    INSERT INTO fast_qa (
                        norm_question, question, answer, sources_json, source_paths_json,
                        is_not_found, is_failure, expires_at, kb_version, created_at, hit_count,
                        embedding_id, digest, vector
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        norm_q, q, text, json.dumps(sources, ensure_ascii=False),
                        json.dumps(source_paths, ensure_ascii=False), is_nf, 1 if is_fail else 0,
                        expires_at, kb_version, timestamp, emb_id, dig, blob,
                    ),
                )
        return True

    def clear_failure_cache(self, *, created_before: Optional[int] = None) -> int:
        """Remove cached timeout/overload entries (e.g. after nightly audit refreshes cards/reports)."""
        with self._lock, closing(self._connect()) as db, db:
            if created_before is None:
                cursor = db.execute("DELETE FROM fast_qa WHERE is_failure = 1")
            else:
                cursor = db.execute("DELETE FROM fast_qa WHERE is_failure = 1 AND created_at <= ?", (int(created_before),))
            return int(cursor.rowcount)

    def failure_hit_counts(self) -> dict[str, int]:
        """Return total daytime triggers (1 initial + cached hits) per normalized failure question."""
        with self._lock, closing(self._connect()) as db:
            rows = db.execute(
                "SELECT norm_question, SUM(hit_count + 1) FROM fast_qa WHERE is_failure = 1 GROUP BY norm_question"
            ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows if row[0]}

    def lookup(self, question: str, *, kb_version: str, feature_times: dict[str, int],
               qa_index: Optional[qa.QAIndex] = None, now: Optional[int] = None) -> Optional[dict[str, Any]]:
        """Look up reviewed_qa first, then valid fast_qa; returns None on miss."""
        current_ts = int(time.time()) if now is None else int(now)
        q = normalize.mask_text((question or "").strip())[:500]
        if not is_standalone_question(q):
            return None
        norm_q = normalize_question(q)
        if not norm_q:
            return None
        emb_id = self._embed_id()
        q_vec = self._embed_one(q)

        with self._lock, closing(self._connect()) as db:
            # 1. Reviewed QA (authoritative, non-stale only)
            best_rev = None
            best_rev_score = 0.0
            for row in db.execute("SELECT * FROM reviewed_qa WHERE stale = 0 ORDER BY updated_at DESC, archive_id DESC"):
                norms = {row["norm_question"]}
                if row["source_question"]:
                    norms.add(normalize_question(row["source_question"]))
                if norm_q in norms:
                    best_rev, best_rev_score = row, 1.0
                    break
                if q_vec is not None and row["embedding_id"] == emb_id:
                    r_vec = _unpack(row["vector"])
                    if r_vec is None:
                        continue
                    score = _cosine(q_vec, r_vec)
                    if score >= SEMANTIC_THRESHOLD and score > best_rev_score:
                        context = f"{row['scripts']} {row['answer']}"
                        if _entities_compatible(q, row["question"], context, qa_index=qa_index):
                            best_rev, best_rev_score = row, score
            if best_rev is not None:
                return {
                    "tier": "reviewed",
                    "archive_id": int(best_rev["archive_id"]),
                    "answer": best_rev["answer"],
                    "sources": json.loads(best_rev["sources_json"] or "[]"),
                    "score": round(min(best_rev_score, 1.0), 4),
                }

            # 2. Fast QA (auto-cache), pruning expired entries
            expired_ids: list[int] = []
            best_fast = None
            best_fast_score = 0.0
            for row in db.execute("SELECT * FROM fast_qa ORDER BY created_at DESC, qa_id DESC"):
                paths = json.loads(row["source_paths_json"] or "[]")
                if row["expires_at"] and current_ts >= int(row["expires_at"]):
                    expired_ids.append(int(row["qa_id"]))
                    continue
                if row["is_not_found"] or row["is_failure"]:
                    if row["kb_version"] != kb_version:
                        expired_ids.append(int(row["qa_id"]))
                        continue
                if paths and any(feature_times.get(path, 0) > int(row["created_at"]) for path in paths):
                    expired_ids.append(int(row["qa_id"]))
                    continue

                if row["norm_question"] == norm_q:
                    best_fast, best_fast_score = row, 1.0
                    break
                if q_vec is not None and row["embedding_id"] == emb_id:
                    f_vec = _unpack(row["vector"])
                    if f_vec is None:
                        continue
                    score = _cosine(q_vec, f_vec)
                    if score >= SEMANTIC_THRESHOLD and score > best_fast_score:
                        if _entities_compatible(q, row["question"], row["answer"], qa_index=qa_index):
                            best_fast, best_fast_score = row, score

            with db:
                if expired_ids:
                    placeholders = ",".join("?" for _ in expired_ids)
                    db.execute(f"DELETE FROM fast_qa WHERE qa_id IN ({placeholders})", expired_ids)
                if best_fast is not None:
                    db.execute("UPDATE fast_qa SET hit_count = hit_count + 1 WHERE qa_id = ?", (best_fast["qa_id"],))

            if best_fast is not None:
                return {
                    "tier": "fast",
                    "qa_id": int(best_fast["qa_id"]),
                    "answer": best_fast["answer"],
                    "sources": json.loads(best_fast["sources_json"] or "[]"),
                    "score": round(min(best_fast_score, 1.0), 4),
                    "is_failure": bool(best_fast["is_failure"]),
                    "hit_count": int(best_fast["hit_count"]) + 1,
                }
        return None
