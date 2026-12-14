#!/usr/bin/env python3
"""Feature cards (design §3.2) written by an external AI after an upload; same rules as the first 133 cards.

The AI sees only a compact summary of the feature (module tree + at most 8 sample cases, P0 first) with every
sensitive value masked. Models live in /opt/team-kb/ai.json (chmod 600, never in git).
They are tried from highest to lowest integer priority (default 0), with ties in file order.

    {"models": [{"base_url": "https://…/v1", "api_key": "…", "model": "…", "priority": 100}, …], "timeout_seconds": 120}

The team-kb service queues a card after every stored upload. One-off use (prints the cards; with --write stores and
commits them — restart team-kb afterwards so its search index picks them up):

    cards.py --root /opt/team-kb --ai-config /opt/team-kb/ai.json --missing --limit 3 [--write]

Standard library only, Python 3.9+.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_site  # noqa: E402
import normalize  # noqa: E402

SKIP = re.compile(r"README|索引")
MAX_SAMPLES = 8
LEVEL_ORDER = {"P0": 0, "P1": 1, "P2": 2}
PROMPT = """你是游戏测试组的资料整理员。我会给你一个「功能用例摘要」，包含：功能名、组别、作者、用例数、模块结构、最多 8 条用例样例。
请输出一张「功能卡片」，供组内知识库检索使用。

严格规则：
1. 只根据给定内容写，不要补充你自己知道的游戏知识，不要编造数值、配置、ID、时间。
2. 不要改写或纠正用例内容；样例只用来理解功能。
3. 信息不足的字段写「（信息不足）」，不要猜。
4. 使用简体中文；术语保持原文写法（如「霸业」「剧本9」「军令」）。
5. 只输出卡片本身，不要任何解释、前言或总结，不要用代码块包裹。
6. 摘要里的 *** 是打码，不要还原或猜测被打码的内容。
7. 只有模块名、没有样例覆盖的模块，测试关注点只写「模块名：二级模块列表」，没有二级模块就只写模块名。具体测试行为必须有对应样例支持。
8. 一句话和简介仅使用样例或模块结构中已有的说法。模块名本身不足以推断流程，比如「存盘」不足以推出「重新登录」，「科技」不足以推出「科技树」。

卡片格式（字段名和顺序不能改）：

功能名：<与输入一致>
一句话：<这个功能是什么，30 字以内>
简介：<2–3 句：功能的玩法/机制，以及这份用例主要验证哪些方面>
测试关注点：
- <3–6 条，每条一句。依据规则 7 写测试关注点，只有模块结构时写原有模块名和二级模块名。>
关键词：<8–15 个，用顿号分隔；包含功能名、主要模块名、测试人员可能使用的同义说法>
典型问题：
- <3 条测试人员可能会问机器人、且能用这份用例回答的问题，例如「XX 开启条件是什么」「XX 有哪些 P0 用例」>
"""

PROSE_PROMPT = """你是游戏测试组的资料整理员。我会给你一份「需求 / SOP / 机制说明文档摘要」，包含文档标题、组别、作者、章节目录和正文摘录（不含用例表格）。
请输出一张「功能卡片」，供组内知识库检索使用。

严格规则：
1. 只根据给定内容写，不要补充你自己知道的游戏知识，不要编造数值、配置、ID、时间或人员。
2. 信息不足的字段写「（信息不足）」，不要猜。
3. 使用简体中文；术语和英文缩写保持原文写法（如「SDK」「App Push」「HTTP」）。
4. 只输出卡片本身，不要任何解释、前言或总结，不要用代码块包裹。
5. 摘要里的 *** 是打码，不要还原或猜测被打码的内容。
6. 测试关注点写该文档中明确涉及的操作步骤、校验重点、限制条件或边界情况。

卡片格式（字段名和顺序不能改）：

功能名：<与输入一致>
一句话：<这份文档/功能讲什么，30 字以内>
简介：<2–3 句：功能背景、核心规则/流程以及文档主要覆盖哪些方面>
测试关注点：
- <3–6 条，每条一句，严格依据正文内容总结>
关键词：<8–15 个，用顿号分隔；包含文档标题、核心模块词、常见口语同义词或英文缩写>
典型问题：
- <3 条组员可能会问机器人、且能用这份文档回答的问题>
"""


class CardError(RuntimeError):
    pass


def card_input(stored: str) -> Optional[Tuple[str, str]]:
    """``(title, masked summary for the AI)`` of a stored case file, or None when it needs no card."""
    meta, body = build_site.parse_frontmatter(stored)
    title = meta.get("title") or ""
    # Rows split off a multi-line Excel cell (「2.停起服」 in 模块) would fill the module tree with noise.
    records = [r for r in normalize.case_records(body)
               if not normalize.SPILL.match(r.get("模块") or "") and not normalize.SPILL.match(r.get("二级模块") or "")]
    if not title or not records or SKIP.search(title):
        return None
    modules: "OrderedDict[str, OrderedDict]" = OrderedDict()
    for record in records:
        subs = modules.setdefault(record.get("模块") or "（未写模块）", OrderedDict())
        if record.get("二级模块"):
            subs[record["二级模块"]] = None
    levels = {k: v for k, v in (meta.get("levels") or {}).items() if k in normalize.LEVELS or k == "未分级"}
    lines = [
        "# 功能：" + title,
        "- 组别：{}；作者：{}；用例数：{}；分级：{}".format(
            meta.get("group", ""), meta.get("owner") or "—", int(meta.get("case_count") or 0) or len(records),
            "、".join("{} {}".format(k, v) for k, v in sorted(levels.items())) or "—"),
        "",
        "## 模块结构（模块：二级模块）",
    ]
    for module, subs in list(modules.items())[:25]:
        sub = "、".join(list(subs)[:12])
        lines.append("- {}：{}".format(module, sub) if sub else "- " + module)
    lines += ["", "## 用例样例（P0 优先，最多 {} 条）".format(MAX_SAMPLES)]
    seen = set()
    for record in sorted(records, key=lambda r: (LEVEL_ORDER.get(r.get("分级", ""), 3), not r.get("预期结果"))):
        item = record.get("测试项") or record.get("执行步骤") or record.get("前置条件") or ""
        module = record.get("模块") or "（未写模块）"
        submodule = record.get("二级模块")
        module_path = f"{module} / {submodule}" if submodule else module
        line = "- [{}] {}｜{}｜预期：{}".format(record.get("分级", ""), module_path, item[:80], record.get("预期结果", "")[:80])
        original = record.get("附加:原始记录")
        if original and not record.get("预期结果"):
            line += "｜原表记录：" + original[:240]
        if line not in seen:
            seen.add(line)
            lines.append(line)
        if len(seen) >= MAX_SAMPLES:
            break
    return title, normalize.mask_text("\n".join(lines))


def prose_card_input(stored: str) -> Optional[Tuple[str, str]]:
    """``(title, masked summary)`` for a prose/SOP/requirement doc without a case table, or None."""
    meta, body = build_site.parse_frontmatter(stored)
    title = str(meta.get("title") or "").strip()
    if not title or SKIP.search(title) or card_input(stored) is not None:
        return None
    stripped = re.sub(r"\A\s*# [^\n]*\n", "", body).strip()
    if len(re.sub(r"\s+", "", stripped)) < 20:
        return None
    headings: List[str] = []
    for line in stripped.splitlines():
        s = line.strip()
        if s.startswith(("## ", "### ")):
            headings.append(s.lstrip("# ").strip()[:60])
        if len(headings) >= 25:
            break
    if len(stripped) <= 2400:
        excerpt = stripped
    else:
        excerpt = stripped[:1600].rstrip() + "\n…（中略）…\n" + stripped[-700:].lstrip()
    lines = [
        "# 文档：" + title,
        "- 组别：{}；作者：{}".format(meta.get("group", ""), meta.get("owner") or "—"),
        "",
    ]
    if headings:
        lines += ["## 章节结构", *[f"- {h}" for h in headings], ""]
    lines += ["## 正文摘录", excerpt]
    return title, normalize.mask_text("\n".join(lines))


def any_card_input(stored: str) -> Optional[Tuple[str, str]]:
    """Card summary input for either a case-table doc or a non-table prose/SOP doc."""
    return card_input(stored) or prose_card_input(stored)


def clean_card(content: str, title: str) -> Optional[str]:
    """The model's reply rebuilt in the fixed card layout, or None when a field is missing."""
    text = re.sub(r"```[A-Za-z]*", "", content or "")
    start = text.find("功能名：")
    if start < 0:
        return None
    card = build_site.parse_card(text[start:])
    if not all(card.get(field) for field in ("一句话", "简介", "测试关注点", "关键词")):
        return None
    lines = ["功能名：" + title, "一句话：" + card["一句话"], "简介：" + card["简介"], "测试关注点："]
    lines += ["- " + item for item in card["测试关注点"]]
    lines.append("关键词：" + card["关键词"])
    lines.append("典型问题：")
    lines += ["- " + item for item in card.get("典型问题") or []]
    return "\n".join(lines) + "\n"


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CardAI:
    """OpenAI-compatible chat models from ai.json, tried in order (cards and Feishu answers); errors never contain the key."""

    def __init__(self, models: List[Dict], timeout: float = 120.0, *, allow_redirects: bool = True) -> None:
        self.models, self.timeout = models, timeout
        self.all_models: List[Dict] = list(models)
        self.wiki_engine = "direct"
        self.pi_system_prompt: Optional[str] = None
        self.pi_settings: Dict = {}
        self.pi_embedding: Optional[Dict] = None
        self.pi_reranker: Optional[Dict] = None
        self.pi_subagents = None
        self.pi_import_batch_size = 0
        self.pi_import_background: tuple[dict, ...] = ()
        self.pi_nightly_audit: Dict = {}
        self.pi_channel_concurrency: Dict[str, int] = {}
        self.wecom_tables_configured = any('wecom_tables' in model for model in models)
        self._open = None if allow_redirects else build_opener(_NoRedirects()).open

    @classmethod
    def from_file(cls, path: str, *, init_subagents: bool = True) -> Optional["CardAI"]:
        if not path or not Path(path).is_file():
            return None
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = [m for m in data.get("models") or [] if isinstance(m, dict)]
        models = [m for m in entries if m.get("api_key") and m.get("model")
                  and str(m.get("base_url") or "").startswith(("http://", "https://"))]
        if not models:
            return None

        def priority(model: Dict) -> int:
            value = model.get("priority", 0)
            if type(value) is not int:
                raise ValueError("ai.json 的 models[].priority 必须是整数")
            return value

        for m in models:
            if "enabled" in m and type(m["enabled"]) is not bool:
                raise ValueError("ai.json 的 models[].enabled 必须是布尔值")
            prov = m.get("provider")
            if prov is not None and prov not in ("openai_compatible", "openai_responses", "claude_messages"):
                raise ValueError("ai.json 的 models[].provider 不合法")

        models.sort(key=priority, reverse=True)
        enabled_models = [m for m in models if m.get("enabled", True) is not False] or list(models)
        ai = cls(enabled_models, float(data.get("timeout_seconds") or 120))
        ai.all_models = list(models)
        ai.wiki_engine = data.get("wiki_engine", "direct")
        if ai.wiki_engine not in ("direct", "pi"):
            raise ValueError("ai.json 的 wiki_engine 必须是 direct 或 pi")
        from pi_context import import_background_from_config, settings_from_config
        from reranker import parse_config as parse_reranker_config

        pi = data.get("pi", {})
        ai.pi_settings = settings_from_config(pi)
        ai.pi_reranker = parse_reranker_config(pi.get("reranker"))
        ai.pi_import_background = import_background_from_config(pi.get("import_background", []))
        for model in models:
            if "context_window" in model:
                settings_from_config({**ai.pi_settings, "context_window": model["context_window"],
                                      "reserve_tokens": 512})
        ai.pi_embedding = pi.get("embedding")
        if ai.pi_embedding is not None and not isinstance(ai.pi_embedding, dict):
            raise ValueError("ai.json 的 pi.embedding 必须是对象")
        batch_size = pi.get("import_batch_size", 0)
        if type(batch_size) is not int or not 0 <= batch_size <= 8:
            raise ValueError("ai.json 的 pi.import_batch_size 须为 0–8 的整数")
        ai.pi_import_batch_size = batch_size
        if "system_prompt" in pi:
            prompt = pi["system_prompt"]
            if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 12000:
                raise ValueError("ai.json 的 pi.system_prompt 必须是 1–12000 字符的非空文本")
            ai.pi_system_prompt = prompt.strip()
        from pi_research import ResearchPool

        if init_subagents:
            ai.pi_subagents = ResearchPool.from_config(pi.get("subagents"))
        nightly = pi.get("nightly_audit")
        if nightly is not None:
            if not isinstance(nightly, dict):
                raise ValueError("ai.json 的 pi.nightly_audit 必须是对象")
            enabled = nightly.get("enabled", True)
            hour = nightly.get("hour", 20)
            minute = nightly.get("minute", 0)
            lookback = nightly.get("lookback_hours", 24)
            max_clusters = nightly.get("max_clusters", 30)
            if type(enabled) is not bool:
                raise ValueError("ai.json 的 pi.nightly_audit.enabled 必须是布尔值")
            if type(hour) is not int or not 0 <= hour <= 23:
                raise ValueError("ai.json 的 pi.nightly_audit.hour 须为 0–23 的整数")
            if type(minute) is not int or not 0 <= minute <= 59:
                raise ValueError("ai.json 的 pi.nightly_audit.minute 须为 0–59 的整数")
            if type(lookback) is not int or not 1 <= lookback <= 168:
                raise ValueError("ai.json 的 pi.nightly_audit.lookback_hours 须为 1–168 的整数")
            if type(max_clusters) is not int or not 1 <= max_clusters <= 100:
                raise ValueError("ai.json 的 pi.nightly_audit.max_clusters 须为 1–100 的整数")
            extra_models = nightly.get("models") or []
            if not isinstance(extra_models, list):
                raise ValueError("ai.json 的 pi.nightly_audit.models 必须是数组")
            valid_models = [
                m for m in extra_models
                if isinstance(m, dict) and m.get("api_key") and m.get("model")
                and str(m.get("base_url") or "").startswith(("http://", "https://"))
            ]
            for m in valid_models:
                if "priority" in m and type(m["priority"]) is not int:
                    raise ValueError("ai.json 的 pi.nightly_audit.models[].priority 必须是整数")
                if "enabled" in m and type(m["enabled"]) is not bool:
                    raise ValueError("ai.json 的 pi.nightly_audit.models[].enabled 必须是布尔值")
                prov = m.get("provider")
                if prov is not None and prov not in ("openai_compatible", "openai_responses", "claude_messages"):
                    raise ValueError("ai.json 的 pi.nightly_audit.models[].provider 不合法")
            valid_models.sort(key=lambda m: int(m.get("priority", 0)), reverse=True)
            active_nightly = [m for m in valid_models if m.get("enabled", True) is not False]
            ai.pi_nightly_audit = {
                "enabled": enabled, "hour": hour, "minute": minute,
                "lookback_hours": lookback, "max_clusters": max_clusters,
                "models": active_nightly or valid_models, "all_models": valid_models,
            }
        # A marked entry with missing fields must not trigger the legacy fallback.
        chan_conc = pi.get("channel_concurrency")
        if chan_conc is not None:
            if not isinstance(chan_conc, dict):
                raise ValueError("ai.json 的 pi.channel_concurrency 必须是对象")
            parsed_conc: Dict[str, int] = {}
            for cid, limit in chan_conc.items():
                if not isinstance(cid, str) or not cid.strip():
                    continue
                if limit is None:
                    continue
                if type(limit) is not int or not 1 <= limit <= 128:
                    raise ValueError("ai.json 的 pi.channel_concurrency 值须为 1–128 的整数")
                parsed_conc[cid.strip()[:64]] = limit
            ai.pi_channel_concurrency = parsed_conc
        ai.wecom_tables_configured = any('wecom_tables' in model for model in entries)
        return ai

    def complete(self, system: str, user: str, max_tokens: int = 800) -> Tuple[str, str]:
        """``(reply text, model name)`` from the first model that answers; raises CardError when none does."""
        problems = []
        for model in self.models:
            try:
                text = self._chat(model, user, system=system, max_tokens=max_tokens).strip()
            except CardError as exc:
                problems.append("{}: {}".format(model["model"], exc))
                continue
            if text:
                return text, model["model"]
            problems.append("{}: 空回复".format(model["model"]))
        raise CardError("；".join(problems))

    def _generate_with_system(self, title: str, summary: str, system: str) -> Tuple[str, str]:
        """``(card text, model name)``; raises CardError when every model fails."""
        problems = []
        for model in self.models:
            try:
                card = clean_card(self._chat(model, summary, system=system), title)
            except CardError as exc:
                problems.append("{}: {}".format(model["model"], exc))
                continue
            if card:
                return card, model["model"]
            problems.append("{}: 输出格式不符".format(model["model"]))
        raise CardError("；".join(problems))

    def generate(self, title: str, summary: str) -> Tuple[str, str]:
        """``(card text, model name)`` for a case-table feature; raises CardError when every model fails."""
        return self._generate_with_system(title, summary, PROMPT)

    def generate_prose(self, title: str, summary: str) -> Tuple[str, str]:
        """``(card text, model name)`` for a non-table SOP/requirement doc; raises CardError when every model fails."""
        return self._generate_with_system(title, summary, PROSE_PROMPT)

    @staticmethod
    def _extract_responses_text(data: Dict) -> str:
        direct = data.get("output_text")
        if isinstance(direct, str) and direct.strip():
            return direct
        texts: List[str] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") in ("output_text", "text") and block.get("text"):
                    texts.append(str(block["text"]))
        return "".join(texts)

    def _chat(self, model: Dict, user: str, system: str = PROMPT, max_tokens: int = 1500) -> str:
        provider = str(model.get("provider") or "openai_compatible")
        base = str(model["base_url"]).rstrip("/")
        api_key = str(model["api_key"])
        headers = {"Content-Type": "application/json", "User-Agent": "team-kb/1.0"}
        if provider == "openai_responses":
            url = f"{base}/responses" if (base.endswith("/v1") or "/v1/" in base) else f"{base}/v1/responses"
            headers["Authorization"] = "Bearer " + api_key
            payload = {"model": model["model"], "instructions": system, "input": user, "max_output_tokens": max(16, max_tokens)}
        elif provider == "claude_messages":
            url = f"{base}/messages" if (base.endswith("/v1") or "/v1/" in base) else f"{base}/v1/messages"
            headers["x-api-key"] = api_key
            headers["Authorization"] = "Bearer " + api_key
            headers["anthropic-version"] = "2023-06-01"
            payload = {"model": model["model"], "system": system, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": user}]}
        else:
            url = base + "/chat/completions"
            headers["Authorization"] = "Bearer " + api_key
            payload = {"model": model["model"], "temperature": 0.2, "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        request = Request(url, method="POST", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
        try:
            with (self._open or urlopen)(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            if provider == "openai_responses":
                return self._extract_responses_text(data)
            if provider == "claude_messages":
                return "".join(str(b.get("text") or "") for b in (data.get("content") or []) if b.get("type") == "text")
            return str(data["choices"][0]["message"]["content"] or "")
        except HTTPError as exc:
            raise CardError("HTTP {}".format(exc.code)) from None
        except (URLError, OSError) as exc:
            raise CardError(str(getattr(exc, "reason", exc))[:120]) from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise CardError("返回内容无法解析") from None


def commit(root: Path, rels: List[str], model: str) -> None:
    message = "card: {} ({})".format(", ".join(rels[:5]) + (" …" if len(rels) > 5 else ""), model)
    subprocess.run(["git", "add", "-A", "cards", "index.md"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=team-kb", "-c", "user.email=team-kb@localhost", "commit", "-q",
                    "--author", "AI 卡片 <ai-card@team-kb>", "-m", message], cwd=root, check=True, capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True)
    parser.add_argument("--ai-config", required=True)
    parser.add_argument("paths", nargs="*", help="case paths under cases/, e.g. 赛季组/张三/浮桥.md")
    parser.add_argument("--missing", action="store_true", help="every case without a card")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--write", action="store_true", help="store the cards, rebuild the site and commit")
    args = parser.parse_args()
    root = Path(args.root)
    ai = CardAI.from_file(args.ai_config)
    if ai is None:
        sys.exit("no usable model in " + args.ai_config)
    rels = list(args.paths)
    if args.missing:
        rels += [p.relative_to(root / "cases").as_posix() for p in sorted((root / "cases").rglob("*.md"))
                 if not (root / "cards" / p.relative_to(root / "cases")).is_file()]
    rels = rels[:args.limit] if args.limit else rels
    written = []
    for rel in rels:
        stored = (root / "cases" / rel).read_text(encoding="utf-8")
        is_prose = False
        source = card_input(stored)
        if source is None:
            source = prose_card_input(stored)
            is_prose = True
        if source is None:
            print("SKIP (empty or index page):", rel)
            continue
        try:
            card, model = ai.generate_prose(*source) if is_prose else ai.generate(*source)
        except CardError as exc:
            print("FAIL", rel, exc)
            continue
        print("== {} ({})\n{}".format(rel, model, card))
        if args.write:
            target = root / "cards" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            build_site.write(target, card)
            written.append(rel)
    if written:
        build_site.build(root)
        commit(root, written, "cards.py")
        print("written", len(written), "— restart team-kb to reload the search index")


if __name__ == "__main__":
    main()
