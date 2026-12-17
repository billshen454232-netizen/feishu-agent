"""Nightly 20:00 full-text KB gap inspection & card-weight boosting using cheap/free models."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Optional

import build_site
import cards
import gap_coverage
import normalize
import qa
import qa_vector_store
import wiki_tools

logger = logging.getLogger(__name__)

_ASCII_TOKENS = re.compile(r"[a-z0-9_.-]{2,}", re.I)
_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)
_OPS_COMMAND_RE = re.compile(r"(清档|起服|停服|重启服|关服|改开服时间|修改开服时间|合服|导表热更|拉起服务)")
_KNOWLEDGE_ASK_RE = re.compile(r"(怎么|如何|流程|规则|什么意思|是什么|步骤|文档|介绍|为什么|哪里)")

AUDIT_SYSTEM_PROMPT = """你是游戏测试组知识库的夜间质量巡检员。
我会给你一个「高频失败/差评问题」以及后台解除截断限制后全库扫描到的「候选文档原文片段」。
请严格依据这些片段判断，只输出一个合法 JSON 对象，不要输出任何额外解释或代码块以外的文字：
{
  "category": "retrieved" 或 "gap" 或 "ambiguous" 或 "irrelevant",
  "diagnosis": "一句话说明结论（为何找不到、命中了哪份文档、或为何属于无关/问错群）",
  "matched_paths": ["仅填写能直接回答该问题的候选文档 path；没有就填 []"],
  "draft_answer": "仅当 category=retrieved 时填写，严格依据片段写出简洁可直接回复的中文答案（<=280字）；否则填 \"\"",
  "card_keywords": ["仅当 category=retrieved 时补充 2-6 个用户口语同义词/模块关键词，提升卡片检索权重；否则填 []"],
  "card_questions": ["仅当 category=retrieved 时补充 1-2 个典型用户问法；否则填 []"],
  "suggested_group": "仅当 category=gap 时猜测最可能负责的组别，未知填 \"\"",
  "suggested_owner": "仅当 category=gap 时猜测或留空 \"\""
}
规则：
1. 只有在候选片段里确实能找到可核实答案时，才把 category 设为 "retrieved" 并填 matched_paths。
2. 片段不相关或证据不足以回答问题，就设为 "gap"（确认知识库缺这类资料）。
3. 问题本身没有主语或只是残缺追问（如“这个呢”“为什么报错”），设为 "ambiguous"。
4. 如果明显不是知识库问答（例如发错群的开服/清档/起服/改时间等具体服务器运维操作指令、纯闲聊、无意义测试打字），设为 "irrelevant"（系统会自动忽略，不再进入待处理）。
5. 绝不编造片段里没有的数值、规则、人员；*** 为脱敏打码，不要猜测还原。"""


def select_audit_models(ai: Optional[cards.CardAI]) -> list[dict]:
    """Prefer dedicated nightly models, then cheap subagent models, then lowest-priority main models."""
    if ai is None:
        return []
    cfg = getattr(ai, "pi_nightly_audit", None) or {}
    if cfg.get("models"):
        return sorted(cfg["models"], key=lambda m: int(m.get("priority", 0)), reverse=True)
    sub = getattr(ai, "pi_subagents", None)
    if sub is not None and getattr(sub, "_models", None):
        return list(sub._models)
    return sorted(list(ai.models), key=lambda m: int(m.get("priority", 0)))


def cluster_questions(
    raw_items: list[dict[str, Any]],
    qa_vectors: Optional[qa_vector_store.QaVectorStore] = None,
    failure_hits: Optional[dict[str, int]] = None,
    qa_index: Optional[qa.QAIndex] = None,
) -> list[dict[str, Any]]:
    """Merge repeated failed/thumbs-down questions and fold daytime cached timeout hit counts."""
    failure_hits = dict(failure_hits or {})
    clusters: list[dict[str, Any]] = []
    vectors_ready = qa_vectors is not None and qa_vectors.embedding is not None

    texts = []
    valid_items = []
    for item in raw_items:
        q = normalize.mask_text(str(item.get("question") or "").strip())[:500]
        if not q:
            continue
        valid_items.append((item, q))
        texts.append(q)

    vecs: list[Optional[tuple[float, ...]]] = (
        qa_vectors._embed_many(texts) if vectors_ready and texts else [None] * len(texts)
    )

    for (item, q), vec in zip(valid_items, vecs):
        norm_q = qa_vector_store.normalize_question(q)
        if not norm_q:
            continue
        kind = str(item.get("kind") or "failed")
        matched = None
        for c in clusters:
            if c["norm_question"] == norm_q:
                matched = c
                break
            if vec is not None and c["vector"] is not None:
                score = qa_vector_store._cosine(vec, c["vector"])
                if score >= qa_vector_store.SEMANTIC_THRESHOLD:
                    if qa_vector_store._entities_compatible(q, c["question"], "", qa_index=qa_index):
                        matched = c
                        break
        if matched is None:
            matched = {
                "norm_question": norm_q,
                "question": q,
                "vector": vec,
                "raw_failed": 0,
                "raw_down": 0,
                "sample_answer": str(item.get("answer") or "")[:1500],
                "norms": {norm_q},
            }
            clusters.append(matched)
        elif not matched["sample_answer"] and item.get("answer"):
            matched["sample_answer"] = str(item.get("answer") or "")[:1500]
        matched["norms"].add(norm_q)
        if kind == "down":
            matched["raw_down"] += 1
        else:
            matched["raw_failed"] += 1

    for c in clusters:
        cached_total = sum(failure_hits.get(nq, 0) for nq in c["norms"])
        failed_hits = max(c["raw_failed"], cached_total) if c["raw_failed"] else cached_total
        c["hit_count"] = max(1, failed_hits + c["raw_down"])
        tags = []
        if c["raw_failed"] or cached_total:
            tags.append(f"超时/失败 {failed_hits}")
        if c["raw_down"]:
            tags.append(f"点踩 {c['raw_down']}")
        c["failure_types"] = " / ".join(tags) or "异常"

    clusters.sort(key=lambda c: (-c["hit_count"], c["question"]))
    return clusters


def full_text_prescan(
    question: str,
    kb,
    tools: Optional[wiki_tools.WikiTools] = None,
    *,
    max_docs: int = 4,
    max_chars: int = 6000,
) -> list[dict[str, Any]]:
    """Unlimited local full-text scan across ALL cases/**/*.md (ignores 64-doc and 7200-char caps)."""
    clean_q = normalize.mask_text((question or "").strip())[:500]
    if not clean_q:
        return []

    by_path: dict[str, dict[str, Any]] = {}

    def add_snippet(path: str, title: str, group: str, owner: str, line_no: int, text: str, score: float) -> None:
        doc = by_path.setdefault(path, {
            "path": path, "title": title, "group": group, "owner": owner,
            "score": 0.0, "snippets": {},
        })
        doc["score"] = max(doc["score"], score)
        masked = wiki_tools._mask(text.strip())[:wiki_tools.MAX_SNIPPET]
        if masked:
            prev = doc["snippets"].get(line_no)
            if prev is None or score > prev[0]:
                doc["snippets"][line_no] = (score, masked)

    # 1. Existing FTS5 and semantic signals if available.
    if tools is not None:
        for tool_name in ("search_wiki", "semantic_search_wiki"):
            try:
                res = tools.call(tool_name, {"query": clean_q, "limit": 6})
            except Exception:  # noqa: BLE001
                continue
            for item in res.get("results") or []:
                path = str(item.get("path") or "")
                if not path:
                    continue
                add_snippet(
                    path,
                    str(item.get("title") or Path(path).stem),
                    str(item.get("group") or ""),
                    str(item.get("owner") or ""),
                    int(item.get("line") or 1),
                    str(item.get("snippet") or ""),
                    8.0 if tool_name == "search_wiki" else 6.0,
                )

    # 2. Unlimited line-by-line scan across every markdown file in cases/ (including 390k+ tables).
    terms = sorted(
        {g for g in qa.grams(clean_q) if len(g) >= 2}
        | {t.lower() for t in _ASCII_TOKENS.findall(clean_q)},
        key=lambda t: (-len(t), t),
    )
    phrase = clean_q.strip("？?。！! ").lower()
    cases_dir = Path(kb.root) / "cases"
    meta_by_path = {f["path"]: f for f in getattr(kb.index, "features", []) if f.get("path")}
    if cases_dir.is_dir() and (terms or phrase):
        need_terms = 2 if len(terms) >= 2 else 1
        for path in sorted(cases_dir.rglob("*.md")):
            rel = path.relative_to(cases_dir).as_posix()
            try:
                raw_text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fmeta = meta_by_path.get(rel) or {}
            title = str(fmeta.get("title") or path.stem)
            group = str(fmeta.get("group") or (rel.split("/")[0] if "/" in rel else ""))
            owner = str(fmeta.get("owner") or "")
            low_title = title.lower()
            title_bonus = 2.0 if any(t in low_title for t in terms) else 0.0
            for idx, line in enumerate(raw_text.splitlines(), 1):
                stripped = line.strip()
                if not stripped or stripped.startswith("---") or normalize.SEP.fullmatch(stripped):
                    continue
                low = stripped.lower()
                exact_hit = 10.0 if (phrase and len(phrase) >= 2 and phrase in low) else 0.0
                term_hits = sum(1 for t in terms if t in low)
                if exact_hit or term_hits >= need_terms or (title_bonus and term_hits >= 1):
                    add_snippet(rel, title, group, owner, idx, stripped, exact_hit + term_hits + title_bonus)

    ranked_docs = sorted(by_path.values(), key=lambda d: (-d["score"], d["path"]))[:max_docs]
    output: list[dict[str, Any]] = []
    used_chars = 0
    for doc in ranked_docs:
        top_snips = sorted(doc["snippets"].items(), key=lambda kv: (-kv[1][0], kv[0]))[:4]
        snips = []
        for line_no, (_, snippet_text) in top_snips:
            if used_chars + len(snippet_text) > max_chars:
                break
            snips.append({"line": line_no, "text": snippet_text})
            used_chars += len(snippet_text)
        if snips:
            output.append({
                "path": doc["path"], "title": doc["title"],
                "group": doc["group"], "owner": doc["owner"],
                "snippets": snips,
            })
    return output


def _parse_audit_json(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    m = _FENCED_JSON.search(text)
    if m:
        text = m.group(1).strip()
    else:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_suggested_group(group: str, active_groups: Optional[list[str]] = None) -> str:
    value = str(group or "").strip()[:60]
    active = [str(g).strip() for g in (active_groups or []) if str(g).strip()]
    if value == "国服" and active and "国服" not in active and "赛季组" in active:
        return "赛季组"
    return value


def _is_wrong_group_ops_command(question: str) -> bool:
    text = str(question or "").strip()
    if not text:
        return False
    return bool(_OPS_COMMAND_RE.search(text) and not _KNOWLEDGE_ASK_RE.search(text))


def triage_cluster(
    cluster: dict[str, Any],
    evidence: list[dict[str, Any]],
    audit_ai: Optional[cards.CardAI],
    active_groups: Optional[list[str]] = None,
) -> tuple[dict[str, Any], str]:
    """Classify one cluster and draft answer/card keywords using cheap/free model."""
    if _is_wrong_group_ops_command(cluster.get("question", "")):
        return {
            "category": "irrelevant",
            "diagnosis": "属于具体服务器运维操作指令（疑似问错群），非知识库资料问题，已自动忽略。",
            "matched_paths": [],
            "draft_answer": "",
            "card_keywords": [],
            "card_questions": [],
            "suggested_group": "",
            "suggested_owner": "",
        }, ""
    valid_paths = {doc["path"] for doc in evidence}
    if not evidence:
        return {
            "category": "gap",
            "diagnosis": "全库扫描未命中相关原文片段，确认知识库缺少该内容。",
            "matched_paths": [],
            "draft_answer": "",
            "card_keywords": [],
            "card_questions": [],
            "suggested_group": "",
            "suggested_owner": "",
        }, ""

    if audit_ai is None:
        return {
            "category": "gap",
            "diagnosis": "全库扫到候选片段，但未配置巡检模型进行精判。",
            "matched_paths": [],
            "draft_answer": "",
            "card_keywords": [],
            "card_questions": [],
            "suggested_group": _normalize_suggested_group(evidence[0].get("group", ""), active_groups),
            "suggested_owner": evidence[0].get("owner", ""),
        }, ""

    ev_lines = []
    for doc in evidence:
        ev_lines.append(f"[path: {doc['path']}] 标题: {doc['title']}（{doc['group']} · {doc['owner'] or '—'}）")
        for s in doc["snippets"]:
            ev_lines.append(f"  L{s['line']}: {s['text']}")
    groups_hint = f"可选组别：{', '.join(active_groups)}\n" if active_groups else ""
    user_prompt = (
        f"问题：{cluster['question']}\n"
        f"历史异常类型：{cluster['failure_types']}\n"
        f"上次返回：{cluster.get('sample_answer') or '（无）'}\n"
        f"{groups_hint}\n"
        f"全库扫描候选原文：\n" + "\n".join(ev_lines)
    )
    raw, used_model = audit_ai.complete(AUDIT_SYSTEM_PROMPT, user_prompt, max_tokens=700)
    parsed = _parse_audit_json(raw)
    category = str(parsed.get("category") or "gap").strip()
    if category not in ("retrieved", "gap", "ambiguous", "irrelevant"):
        category = "gap"
    matched_paths = [str(p) for p in (parsed.get("matched_paths") or []) if str(p) in valid_paths][:4]
    draft_answer = normalize.mask_text(str(parsed.get("draft_answer") or "").strip())[:3000]
    if category == "retrieved" and (not matched_paths or not draft_answer):
        category = "gap"
        matched_paths = []
        draft_answer = ""
    keywords = [str(k).strip()[:40] for k in (parsed.get("card_keywords") or []) if str(k).strip()][:8]
    questions = [str(q).strip()[:120] for q in (parsed.get("card_questions") or []) if str(q).strip()][:3]
    raw_group = parsed.get("suggested_group") or (evidence[0].get("group", "") if category == "gap" else "")
    return {
        "category": category,
        "diagnosis": normalize.mask_text(str(parsed.get("diagnosis") or "").strip())[:500] or "已完成夜间复核。",
        "matched_paths": matched_paths,
        "draft_answer": draft_answer,
        "card_keywords": keywords,
        "card_questions": questions,
        "suggested_group": _normalize_suggested_group(str(raw_group or ""), active_groups),
        "suggested_owner": str(parsed.get("suggested_owner") or "")[:60],
    }, used_model


def _build_lightweight_card(title: str, stored_text: str, extra_keywords: list[str], extra_questions: list[str]) -> str:
    """Create a baseline summary card for non-table prose docs so they enter QAIndex and chunk=-1 vectors."""
    _, body = build_site.parse_frontmatter(stored_text)
    headings = []
    summary_line = ""
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("---"):
            continue
        if s.startswith(">") and not summary_line:
            summary_line = s.lstrip("> ").strip()[:120]
        elif s.startswith("## "):
            headings.append(s.lstrip("# ").strip()[:40])
        elif not summary_line and not s.startswith("#") and not s.startswith("|"):
            summary_line = s[:120]
    one_line = (summary_line or title)[:30]
    intro = summary_line or f"介绍 {title} 的相关机制与操作说明。"
    focus = [f"核对模块：{h}" for h in headings[:4]] or [f"查阅《{title}》正文规范与说明"]
    kw = "、".join(dict.fromkeys([title, *extra_keywords])) or title
    qs = list(dict.fromkeys([q for q in extra_questions if q]))[:6] or [f"{title} 怎么配置或测试"]
    lines = ["功能名：" + title, "一句话：" + one_line, "简介：" + intro, "测试关注点："]
    lines += ["- " + f for f in focus]
    lines.append("关键词：" + kw)
    lines.append("典型问题：")
    lines += ["- " + q for q in qs]
    return normalize.mask_text("\n".join(lines)) + "\n"


def boost_card_for_doc(
    kb,
    rel_path: str,
    extra_keywords: list[str],
    extra_questions: list[str],
    *,
    audit_ai: Optional[cards.CardAI] = None,
) -> bool:
    """Create or enrich ``cards/<rel_path>`` with missed user phrasing/keywords; returns True if modified."""
    case_path = Path(kb.root) / "cases" / rel_path
    if not case_path.is_file():
        return False
    stored_text = case_path.read_text(encoding="utf-8", errors="replace")
    meta, _ = build_site.parse_frontmatter(stored_text)
    title = str(meta.get("title") or case_path.stem)
    card_path = Path(kb.root) / "cards" / rel_path

    if card_path.is_file():
        existing_raw = card_path.read_text(encoding="utf-8", errors="replace")
        parsed = build_site.parse_card(existing_raw)
        if not all(parsed.get(f) for f in ("一句话", "简介", "测试关注点", "关键词")):
            return False
        cur_kw = [k.strip() for k in re.split(r"[、,，]+", parsed.get("关键词", "")) if k.strip()]
        merged_kw = list(dict.fromkeys([*cur_kw, *[k for k in extra_keywords if k]]))[:20]
        cur_qs = [q.strip() for q in (parsed.get("典型问题") or []) if q.strip()]
        merged_qs = list(dict.fromkeys([*cur_qs, *[q for q in extra_questions if q]]))[:6]
        if merged_kw == cur_kw and merged_qs == cur_qs:
            return False
        lines = [
            "功能名：" + title,
            "一句话：" + parsed["一句话"],
            "简介：" + parsed["简介"],
            "测试关注点：",
            *["- " + item for item in parsed["测试关注点"]],
            "关键词：" + "、".join(merged_kw),
            "典型问题：",
            *["- " + item for item in merged_qs],
        ]
        new_card = normalize.mask_text("\n".join(lines)) + "\n"
    else:
        base_card = None
        if audit_ai is not None:
            card_in = cards.card_input(stored_text)
            if card_in is not None:
                try:
                    base_card, _ = audit_ai.generate(*card_in)
                except cards.CardError:
                    base_card = None
        if base_card is not None:
            parsed = build_site.parse_card(base_card)
            cur_kw = [k.strip() for k in re.split(r"[、,，]+", parsed.get("关键词", "")) if k.strip()]
            merged_kw = list(dict.fromkeys([*cur_kw, *[k for k in extra_keywords if k]]))[:20]
            cur_qs = [q.strip() for q in (parsed.get("典型问题") or []) if q.strip()]
            merged_qs = list(dict.fromkeys([*cur_qs, *[q for q in extra_questions if q]]))[:6]
            lines = [
                "功能名：" + title,
                "一句话：" + parsed["一句话"],
                "简介：" + parsed["简介"],
                "测试关注点：",
                *["- " + item for item in parsed["测试关注点"]],
                "关键词：" + "、".join(merged_kw),
                "典型问题：",
                *["- " + item for item in merged_qs],
            ]
            new_card = normalize.mask_text("\n".join(lines)) + "\n"
        else:
            new_card = _build_lightweight_card(title, stored_text, extra_keywords, extra_questions)

    card_path.parent.mkdir(parents=True, exist_ok=True)
    build_site.write(card_path, new_card)
    return True


def _state_path(kb) -> Path:
    return Path(kb.root) / "registry" / "nightly-audit-state.json"


def _load_state(kb) -> dict[str, Any]:
    path = _state_path(kb)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(kb, state: dict[str, Any]) -> None:
    path = _state_path(kb)
    path.parent.mkdir(parents=True, exist_ok=True)
    build_site.write(path, json.dumps(state, ensure_ascii=False, indent=1))


def should_run_scheduled(kb, cfg: dict[str, Any], *, now: Optional[float] = None) -> bool:
    if cfg.get("enabled") is False:
        return False
    dt = datetime.fromtimestamp(time.time() if now is None else now)
    target_h = int(cfg.get("hour", 20))
    target_m = int(cfg.get("minute", 0))
    if (dt.hour, dt.minute) < (target_h, target_m):
        return False
    today = dt.strftime("%Y-%m-%d")
    state = _load_state(kb)
    return state.get("last_run_date") != today


def _recheck_gaps(kb, gateway_call, saved, max_recheck):
    # Gateway returns the actual inserted IDs. Never infer them from question text or ordering.
    gaps = list(saved.get('boosted_gaps') or [])
    if max_recheck > 0:
        try:
            data = gateway_call('GET', f'{gap_coverage.WORKBENCH}/open-gaps?limit={min(1000, max_recheck + 200)}')
            history = []
            for row in data.get('items') or []:
                if row.get('report_id') and row['report_id'] == saved.get('report_id'):
                    continue
                history.append(row)
            gaps.extend(history[:max_recheck])
        except Exception:
            logger.exception('nightly open-gap fetch failed')
    gap_coverage.check_and_mark(gaps, kb, gateway_call)


def run_once(
    kb,
    gateway_call: Callable[..., dict],
    *,
    tools: Optional[wiki_tools.WikiTools] = None,
    force: bool = False,
    now: Optional[int] = None,
    max_recheck: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Run one nightly audit if scheduled (20:00), manually requested by Admin, or ``force=True``."""
    ai = getattr(kb, "ai", None)
    cfg = (getattr(ai, "pi_nightly_audit", None) or {}) if ai is not None else {}
    ts = int(time.time()) if now is None else int(now)
    scheduled = force or should_run_scheduled(kb, cfg, now=float(ts))
    lookback_seconds = int(cfg.get("lookback_hours", 24)) * 3600

    queue_data = gateway_call("GET", f"/internal/team-kb/nightly-queue?lookback={lookback_seconds}")
    run_requested = bool(queue_data.get("run_requested"))
    if not scheduled and not run_requested:
        return None

    raw_items = list(queue_data.get("items") or [])
    qa_vectors = getattr(kb, "qa_vectors", None)
    failure_hits = qa_vectors.failure_hit_counts() if qa_vectors is not None else {}
    max_clusters = int(cfg.get("max_clusters", 30))

    clusters = cluster_questions(
        raw_items,
        qa_vectors=qa_vectors,
        failure_hits=failure_hits,
        qa_index=getattr(kb.index, "qa", None),
    )[:max_clusters]

    model_pool = select_audit_models(ai)
    audit_ai = cards.CardAI(model_pool, timeout=45.0) if model_pool else None

    if tools is None and ai is not None and getattr(ai, "pi_embedding", None):
        tools = kb.wiki_tools(wiki_tools.Embeddings.from_config(ai.pi_embedding))

    active_groups = [str(g).strip() for g in (kb.groups() if hasattr(kb, "groups") else []) if str(g).strip()]

    def process_cluster(cluster: dict[str, Any]) -> tuple[dict[str, Any], str]:
        evidence = full_text_prescan(cluster["question"], kb, tools)
        try:
            verdict, model_used = triage_cluster(cluster, evidence, audit_ai, active_groups=active_groups)
        except cards.CardError as exc:
            logger.warning("nightly audit cluster failed q=%s err=%s", cluster["question"][:60], exc)
            verdict = {
                "category": "gap",
                "diagnosis": f"巡检模型调用异常（{exc}），待人工确认。",
                "matched_paths": [doc["path"] for doc in evidence[:2]],
                "draft_answer": "",
                "card_keywords": [],
                "card_questions": [cluster["question"]],
                "suggested_group": _normalize_suggested_group(evidence[0].get("group", "") if evidence else "", active_groups),
                "suggested_owner": "",
            }
            model_used = ""
        return {**cluster, **verdict}, model_used

    if len(clusters) > 1:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="team-kb-audit") as pool:
            triaged = list(pool.map(process_cluster, clusters))
    else:
        triaged = [process_cluster(c) for c in clusters]

    updated_cards: list[str] = []
    used_models: list[str] = []
    report_items: list[dict[str, Any]] = []
    with kb.lock:
        for item, model_used in triaged:
            if model_used:
                used_models.append(model_used)
            card_updated = False
            if item["category"] == "retrieved" and (item["card_keywords"] or item["card_questions"] or item["matched_paths"]):
                for rel_path in item["matched_paths"]:
                    kw = item["card_keywords"] or []
                    qs = item["card_questions"] or [item["question"]]
                    if boost_card_for_doc(kb, rel_path, kw, qs, audit_ai=audit_ai):
                        updated_cards.append(rel_path)
                        card_updated = True
            report_items.append({
                "norm_question": item["norm_question"],
                "question": item["question"],
                "hit_count": item["hit_count"],
                "failure_types": item["failure_types"],
                "category": item["category"],
                "diagnosis": item["diagnosis"],
                "matched_paths": item["matched_paths"],
                "suggested_group": item["suggested_group"],
                "suggested_owner": item["suggested_owner"],
                "sample_answer": normalize.mask_text(str(item.get("sample_answer") or ""))[:1500],
                "draft_answer": item["draft_answer"],
                "card_updated": card_updated,
            })
        if updated_cards:
            build_site.build(Path(kb.root))
            try:
                cards.commit(Path(kb.root), list(dict.fromkeys(updated_cards)), "nightly-audit")
            except Exception as exc:  # noqa: BLE001
                logger.warning("nightly audit card git commit skipped: %s", exc)
            kb.index.load()
            if tools is None and kb._on_index_loaded is not None:
                kb._on_index_loaded()

    if updated_cards and tools is not None:
        try:
            tools.preindex_vectors()
        except Exception as exc:  # noqa: BLE001
            logger.warning("nightly audit preindex failed: %s", exc)

    if qa_vectors is not None:
        qa_vectors.clear_failure_cache()

    model_label = ", ".join(dict.fromkeys(used_models)) or (model_pool[0]["model"] if model_pool else "")
    audit_confirm_public = (
        str(getattr(kb, "public_url", "") or "").rstrip("/")
        if os.getenv("TEAM_KB_AUDIT_CONFIRM", "").strip() == "1"
        else ""
    )
    report_payload = {
        "report_id": f"audit-{datetime.fromtimestamp(ts).strftime('%Y%m%d-%H%M%S')}",
        "window_start": int(queue_data.get("window_start") or 0),
        "window_end": int(queue_data.get("window_end") or ts),
        "model": model_label,
        "public_url": audit_confirm_public,
        "raw_count": len(raw_items),
        "items": report_items,
    }
    saved = gateway_call("POST", "/internal/team-kb/nightly-report", report_payload)
    state = _load_state(kb)
    if scheduled or run_requested:
        state["last_run_date"] = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        state["last_run_at"] = ts
    _save_state(kb, state)
    if ai is not None:
        try:
            cap = int(cfg.get('max_recheck', 20) if max_recheck is None else max_recheck)
            _recheck_gaps(kb, gateway_call, saved, cap)
        except Exception:
            logger.exception('nightly gap verification failed after report submission')
    logger.warning("nightly audit finished raw=%d clusters=%d boosted_cards=%d",
                   len(raw_items), len(report_items), len(updated_cards))
    return saved


class NightlyAuditWorker(threading.Thread):
    """Background daemon polling every 45s for scheduled 20:00 run or Admin manual trigger."""

    CHECK_INTERVAL_SECONDS = 45.0

    def __init__(self, kb, gateway_call: Callable[..., dict], *, interval: float = CHECK_INTERVAL_SECONDS) -> None:
        super().__init__(name="team-kb-nightly-audit", daemon=True)
        self.kb = kb
        self._call = gateway_call
        self.interval = interval
        self._warned = False

    def run(self) -> None:
        while True:
            try:
                run_once(self.kb, self._call)
                self._warned = False
            except RuntimeError as exc:  # e.g. older Gateway without nightly endpoints
                if not self._warned:
                    logger.warning("nightly audit endpoint unavailable (retrying): %s", exc)
                self._warned = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("nightly audit failed: %s", exc)
            time.sleep(self.interval)
