"""Parallel read-only Wiki research for tasks chosen by the main Pi Agent."""
from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import cards
import normalize
import pi_context
import pi_qa


class ResearchPool:
    def __init__(self, models, max_parallel, timeout):
        self._models = tuple(models)
        self._active = [0] * len(models)
        self._next = 0
        self._lock = Lock()
        self._timeout = timeout
        self._executor = ThreadPoolExecutor(max_workers=max_parallel, thread_name_prefix="wiki-research")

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
        return cls(models, parallel, timeout) if models else None

    def delegate(self, tasks, remaining_ms, research):
        if not isinstance(tasks, list) or not tasks or any(
            not isinstance(task, str) or not 1 <= len(task.strip()) <= 500 for task in tasks
        ):
            return {"error": "请提供一个或多个检索任务，每项 1 到 500 字符。"}
        available = remaining_ms / 1000
        if self._timeout is not None:
            available = min(available, self._timeout)
        if available <= 0:
            return {"error": "当前作答时限内已没有剩余检索时间。"}
        deadline = monotonic() + available
        futures = [self._executor.submit(self._research, research, deadline, normalize.mask_text(task.strip()))
                   for task in tasks]
        done, pending = wait(futures, timeout=max(0, deadline - monotonic()))
        for future in pending:
            future.cancel()
        return {"reports": [dict(task_index=index, **(future.result() if future in done else {"status": "timeout"}))
                            for index, future in enumerate(futures, 1)]}

    def _research(self, research, deadline, task):
        budget = deadline - monotonic()
        if budget <= 0:
            return {"status": "timeout"}
        with self._lock:
            size = len(self._models)
            order = [(self._next + offset) % size for offset in range(size)]
            index = min(order, key=self._active.__getitem__)
            self._active[index] += 1
            self._next = (index + 1) % size
        try:
            report = research([self._models[index]], budget, task)
            return {"status": "answered", **report}
        except (cards.CardError, OSError, ValueError):
            return {"status": "timeout" if monotonic() >= deadline else "failed"}
        finally:
            with self._lock:
                self._active[index] -= 1

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=True)


RESEARCH_PROMPT = """你是主 Pi 委派的 Wiki 查证子代理。根据分配的查证任务自行选择检索工具和顺序。
返回简短的原文依据、适用范围和未核实的点。实际使用的资料用 [wiki:文档ID] 引用。
候选目录只能用于定位资料。原文证据不足时说明缺口。"""


def run_research(models, budget, task, wiki_call, tool_names, settings):
    findings, model = pi_qa.run_agent(models, budget, RESEARCH_PROMPT, task, wiki_call,
                                      tool_names=tool_names, settings=settings)
    return {"findings": normalize.mask_text(findings), "model": normalize.mask_text(model)}
