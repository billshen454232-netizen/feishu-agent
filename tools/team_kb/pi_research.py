"""Parallel read-only Wiki research for tasks chosen by the main Pi Agent."""
from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import cards
import normalize
import pi_context
import pi_qa

logger = logging.getLogger(__name__)


DEFAULT_SUBAGENT_MAX_TOOL_CALLS = 4


class ResearchPool:
    def __init__(self, models, max_parallel, timeout, max_tool_calls=DEFAULT_SUBAGENT_MAX_TOOL_CALLS):
        self.all_models = tuple(models)
        enabled = [m for m in self.all_models if m.get("enabled", True) is not False] or list(self.all_models)
        self._models = tuple(enabled)
        self._active = [0] * len(self._models)
        self._next = 0
        self._lock = Lock()
        self._timeout = timeout
        self._max_tool_calls = max_tool_calls
        self._executor = ThreadPoolExecutor(max_workers=max_parallel, thread_name_prefix="wiki-research")
        self._agent_pool = pi_qa.AgentPool(max_parallel)

    def update_models(self, models) -> None:
        all_list = sorted(list(models), key=lambda m: int(m.get("priority", 0)), reverse=True)
        enabled = [m for m in all_list if m.get("enabled", True) is not False] or all_list
        with self._lock:
            self.all_models = tuple(all_list)
            self._models = tuple(enabled)
            self._active = [0] * len(self._models)
            self._next = 0

    @classmethod
    def from_config(cls, value):
        if value is None:
            return None
        label = "pi.subagents"
        if not isinstance(value, dict):
            raise ValueError(f"{label} 须为对象或 null")
        models = value.get("models", [])
        if not isinstance(models, list):
            raise ValueError(f"{label}.models 须为数组")
        parallel = value.get("max_parallel")
        if parallel is None:
            parallel = len(models)
        elif type(parallel) is not int or parallel < 1:
            raise ValueError(f"{label}.max_parallel 须为正整数或 null")
        timeout = value.get("timeout_seconds")
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError(f"{label}.timeout_seconds 须为正数或 null")
        max_calls = value.get("max_tool_calls", DEFAULT_SUBAGENT_MAX_TOOL_CALLS)
        if max_calls is not None and (type(max_calls) is not int or max_calls < 1):
            raise ValueError(f"{label}.max_tool_calls 须为正整数或 null")
        for model in models:
            if not isinstance(model, dict) or any(
                not isinstance(model.get(key), str) or not model[key].strip()
                for key in ("model", "base_url", "api_key")
            ):
                raise ValueError(f"{label}.models 每项须填写 model、base_url 和 api_key")
            try:
                url = urlsplit(model["base_url"])
                valid_url = url.scheme in ("http", "https") and url.hostname and url.username is None
                valid_url = valid_url and not (url.query or url.fragment)
                _ = url.port
            except ValueError:
                valid_url = False
            if not valid_url:
                raise ValueError(f"{label}.models 中有不合法的 base_url")
            if "context_window" in model:
                pi_context.settings_from_config({"context_window": model["context_window"], "reserve_tokens": 512})
            if "priority" in model and type(model["priority"]) is not int:
                raise ValueError(f"{label}.models[].priority 必须是整数")
            if "enabled" in model and type(model["enabled"]) is not bool:
                raise ValueError(f"{label}.models[].enabled 必须是布尔值")
        sorted_models = sorted(models, key=lambda m: int(m.get("priority", 0)), reverse=True)
        return cls(sorted_models, parallel, timeout, max_calls) if sorted_models else None

    @staticmethod
    def _parse_task(item):
        if isinstance(item, str):
            text = item.strip()
            if 1 <= len(text) <= 500:
                return normalize.mask_text(text)
            return None
        if isinstance(item, dict) and set(item) <= {"task", "group"}:
            text = item.get("task")
            group = item.get("group")
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 500:
                return None
            if group is not None and (not isinstance(group, str) or len(group.strip()) > 100):
                return None
            clean_task = normalize.mask_text(text.strip())
            clean_group = normalize.mask_text(group.strip()) if isinstance(group, str) and group.strip() else ""
            return {"task": clean_task, "group": clean_group} if clean_group else clean_task
        return None

    def delegate(self, tasks, remaining_ms, research):
        if not isinstance(tasks, list) or not tasks:
            return {"error": "请提供一个或多个检索任务，每项 1 到 500 字符。"}
        parsed = [self._parse_task(item) for item in tasks]
        if any(item is None for item in parsed):
            return {"error": "请提供一个或多个检索任务，每项 1 到 500 字符。"}
        available = remaining_ms / 1000
        if self._timeout is not None:
            available = min(available, self._timeout)
        if available <= 0:
            return {"error": "当前作答时限内已没有剩余检索时间。"}
        started = monotonic()
        deadline = started + available
        logger.info("Pi delegate_start tasks=%d groups=%s timeout_s=%.1f",
                    len(parsed), [item.get("group", "-") if isinstance(item, dict) else "-" for item in parsed], available)
        futures = [self._executor.submit(self._research, research, deadline, item)
                   for item in parsed]
        done, pending = wait(futures, timeout=max(0, deadline - monotonic()))
        for future in pending:
            future.cancel()
        reports = [dict(task_index=index, **(future.result() if future in done else {"status": "timeout"}))
                   for index, future in enumerate(futures, 1)]
        logger.info("Pi delegate_end summary=%s ms=%d",
                    [(r.get("group", "-"), r.get("status"), r.get("model", "")) for r in reports],
                    int((monotonic() - started) * 1000))
        return {"reports": reports}

    def _research(self, research, deadline, task):
        started = monotonic()
        budget = deadline - started
        group = task.get("group", "-") if isinstance(task, dict) else "-"
        if budget <= 0:
            return {"status": "timeout"}
        with self._lock:
            current_models = tuple(self._models)
            size = len(current_models)
            order = [(self._next + offset) % size for offset in range(size)]
            index = min(order, key=self._active.__getitem__)
            self._active[index] += 1
            self._next = (index + 1) % size
        models = [current_models[(index + offset) % size] for offset in range(size)]
        try:
            report = research(models, budget, task)
            logger.info("Pi subagent_done group=%s model=%s status=answered ms=%d",
                        group, report.get("model", ""), int((monotonic() - started) * 1000))
            return {"status": "answered", **report}
        except (cards.CardError, OSError, ValueError):
            status = "timeout" if monotonic() >= deadline else "failed"
            logger.info("Pi subagent_done group=%s status=%s ms=%d",
                        group, status, int((monotonic() - started) * 1000))
            return {"status": status}
        finally:
            with self._lock:
                self._active[index] -= 1

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._agent_pool.close()


RESEARCH_PROMPT = """你是主 Pi 委派的 Wiki 查证子代理。根据分配的查证任务自行选择检索工具和顺序。
若任务指定了分组（group），检索工具仅限在该分组内查证，快速提取要点。
返回简短的原文依据、适用范围和未核实的点。实际使用的资料用 [wiki:文档ID] 引用。
候选目录只能用于定位资料。原文证据不足时说明缺口。"""


def run_research(models, budget, task, wiki_call, tool_names, settings, *, pool=None, max_tool_calls=None,
                 hybrid_search=False):
    group = ""
    prompt_task = task
    if isinstance(task, dict):
        group = str(task.get("group") or "").strip()
        prompt_task = str(task.get("task") or "").strip()
        if group:
            prompt_task = f"[限定分组：{group}] {prompt_task}"
    sub_settings = dict(settings) if settings else {}
    if max_tool_calls is not None:
        sub_settings["max_tool_calls"] = max_tool_calls

    def scoped_call(name, args):
        if group and name in ("search_wiki", "semantic_search_wiki", "list_wiki_docs") and not args.get("group"):
            args = {**args, "group": group}
        return wiki_call(name, args)

    findings, model = pi_qa.run_agent(models, budget, RESEARCH_PROMPT, prompt_task, scoped_call,
                                      tool_names=tool_names, settings=sub_settings, pool=pool,
                                      hybrid_search=hybrid_search)
    result = {"findings": normalize.mask_text(findings), "model": normalize.mask_text(model)}
    if group:
        result["group"] = group
    return result
