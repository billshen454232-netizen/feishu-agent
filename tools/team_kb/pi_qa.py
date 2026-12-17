"""Run one Wiki question through Pi with retrieval from the in-process index."""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Tuple

from cards import CardError

import pi_context

PI_DIR = Path(__file__).resolve().parent / "pi"
ENTRY = PI_DIR / "answer.mjs"
MAX_RESPONSE_CHARS = 16000
MAX_SEARCHES = 3
WATCHDOG_GRACE_SECONDS = 2.0
logger = logging.getLogger(__name__)


def answer(models: List[Dict], timeout: float, system: str, question: str, references: str,
           search: Callable[[str], str]) -> Tuple[str, str, List[str]]:
    # Leave time for Gateway delivery within the question's 120-second lease.
    budget = min(timeout, 90.0)
    payload = {"system": system, "question": question, "references": references,
               "models": [{key: row[key] for key in ("model", "base_url", "api_key", "provider") if key in row} for row in models],
               "timeout_ms": int(budget * 1000), "max_searches": MAX_SEARCHES}
    return _invoke(ENTRY, budget, lambda child: _exchange(child, payload, search))


def run_agent(models, timeout, system, question, tool, *, tool_names=(), settings=None, history=None,
              references="", max_runtime=90.0, pool=None, retrieval_trace_id=None, initial_evidence=None,
              timings=None, group_hint=None, hybrid_search=False):
    budget = min(timeout, max_runtime)
    settings = pi_context.settings_from_config(settings or {})
    model_keys = ("model", "base_url", "api_key", "context_window", "provider")
    payload = {"system": system, "question": question, "references": references, "history": history,
               "scoped": history is not None, "settings": settings, "tool_names": list(tool_names),
               "models": [{key: row[key] for key in model_keys if key in row} for row in models],
               "timeout_ms": int(budget * 1000)}
    if hybrid_search:
        payload["hybrid_search"] = True
        payload["tool_names"] = [name for name in payload["tool_names"] if name != "semantic_search_wiki"]
    if initial_evidence:
        payload["initial_evidence"] = initial_evidence
    if isinstance(group_hint, str) and group_hint.strip():
        payload["group_hint"] = group_hint.strip()[:40]
    if retrieval_trace_id is not None:
        payload["trace_retrieval_decisions"] = True
        payload["retrieval_trace_id"] = (retrieval_trace_id if re.fullmatch(r"om_[A-Za-z0-9_-]{1,120}", retrieval_trace_id)
                                         else "local")
    exchange = (
        (lambda child: _agent_exchange(child, payload, tool, timings=timings))
        if timings is not None
        else (lambda child: _agent_exchange(child, payload, tool))
    )
    if pool is not None:
        return pool.run(budget, exchange)
    return _invoke(PI_DIR / "agent.mjs", budget, exchange)


class _AgentTerminalError(CardError):
    """A complete error response from Node, leaving the pipe ready for the next task."""


class AgentPool:
    """Keep a bounded number of Node processes for independent Wiki questions."""

    def __init__(self, workers):
        self._slots = queue.LifoQueue(maxsize=workers)
        for _ in range(workers):
            self._slots.put_nowait(None)
        self._children = set()
        self._lock = threading.Lock()
        self._closed = False

    def warm(self):
        self.run(10.0, lambda child: child.pid)

    def run(self, budget, exchange):
        try:
            child = self._slots.get(timeout=budget)
        except queue.Empty:
            raise CardError("Pi 常驻进程繁忙") from None
        reusable = False
        try:
            with self._lock:
                if self._closed:
                    raise CardError("Pi 常驻进程池已关闭")
                if child is not None and child.poll() is not None:
                    self._children.discard(child)
                    _close_child(child)
                    child = None
                if child is None:
                    child = _start_child(PI_DIR / "agent.mjs", "--resident")
                    self._children.add(child)
                    started = True
                else:
                    started = False
            if started:
                def await_ready(process):
                    if json.loads(process.stdout.readline(1024)) != {"type": "ready"}:
                        raise CardError("Pi 常驻进程未返回就绪信号")

                _timed_exchange(child, 10.0, await_ready)
                logger.info("Pi 常驻进程已就绪 pid=%s", child.pid)
            try:
                result = _timed_exchange(child, budget, exchange)
            except _AgentTerminalError:
                reusable = True
                raise
            reusable = True
            return result
        finally:
            with self._lock:
                if child is not None and (not reusable or self._closed):
                    if child in self._children:
                        self._children.remove(child)
                        _close_child(child)
                    child = None
                self._slots.put_nowait(child)

    def close(self):
        with self._lock:
            self._closed = True
            for child in self._children:
                _close_child(child)
            self._children.clear()


def _start_child(entry, *args):
    child_env = {key: value for key, value in os.environ.items() if key.upper() not in {"NODE_OPTIONS", "NODE_PATH"}}
    try:
        return subprocess.Popen(["node", str(entry), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, encoding="utf-8", env=child_env)
    except OSError:
        raise CardError("Pi 子进程启动失败") from None


def _close_child(child):
    with child:
        if child.poll() is None:
            child.kill()


def _invoke(entry, budget, exchange):
    child = _start_child(entry)
    try:
        return _timed_exchange(child, budget, exchange)
    finally:
        _close_child(child)


def _timed_exchange(child, budget, exchange):
    watchdog_expired = threading.Event()

    def stop_unresponsive_child():
        if child.poll() is None:
            watchdog_expired.set()
            child.kill()

    # Let the child report its own deadline before terminating an unresponsive process.
    timer = threading.Timer(budget + WATCHDOG_GRACE_SECONDS, stop_unresponsive_child)
    timer.daemon = True
    timer.start()
    try:
        return exchange(child)
    except (CardError, OSError, ValueError) as exc:
        if watchdog_expired.is_set():
            raise CardError("Pi 问答超时（外层终止子进程）") from None
        status = child.poll()
        if status not in (None, 0):
            raise CardError(f"Pi 子进程异常退出（退出码 {status}）") from None
        if isinstance(exc, CardError):
            raise
        raise CardError("Pi 桥接未返回有效结果") from None
    finally:
        timer.cancel()
        timer.join()


def _agent_exchange(child, payload, tool, *, timings=None):
    write_lock = threading.Lock()
    closed = threading.Event()

    def send(value):
        data = json.dumps(value, ensure_ascii=True) + "\n"
        with write_lock:
            if closed.is_set():
                return
            try:
                child.stdin.write(data)
                child.stdin.flush()
            except (OSError, ValueError):
                pass

    send(payload)
    allowed = set(payload["tool_names"]) - {"get_context_usage", "get_task_time"}
    trace_id = payload.get("retrieval_trace_id")
    if trace_id:
        logger.info("Pi retrieval_trace question_id=%s stage=request delegate_available=%s",
                    trace_id, "delegate_wiki_research" in allowed)
    if payload["scoped"]:
        allowed.add("compact_history")
    tool_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="pi-tool")

    def run_tool(name, args, msg_id):
        try:
            response = tool(name, args)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error):
            if name == 'read_evidence':
                response = {'ok': False, 'error': 'evidence_unavailable', 'available_evidence_ids': []}
            else:
                response = {'error': '工具暂不可用。'}
        send({"id": msg_id, "result": response} if msg_id is not None else response)

    try:
        while True:  # Node owns tool scheduling. The watchdog bounds a stalled exchange.
            raw = child.stdout.readline(262145)
            if len(raw) > 262144:
                raise CardError("Pi 桥接消息超出传输上限")
            if not raw.endswith("\n"):
                break
            message = json.loads(raw)
            if not isinstance(message, dict):
                break
            kind = message.get("type")
            if kind == "progress":
                stage = message.get("stage")
                if stage in ("model_start", "model_http", "model_first_chunk", "model_end", "tool_start", "tool_end"):
                    name = message.get("name")
                    counts = {key: message[key] for key in ("round", "elapsed_ms", "final", "status")
                              if type(message.get(key)) in (int, bool)}
                    stop = message.get("stop")
                    if stop in ("stop", "length", "toolUse", "error", "aborted", "deferred"):
                        counts["stop"] = stop
                    tool_name = name if isinstance(name, str) and name in allowed else "-"
                    if trace_id:
                        if stage == "model_end" and type(message.get("delegate_requested")) is bool:
                            counts["delegate_requested"] = message["delegate_requested"]
                        logger.info("Pi retrieval_trace question_id=%s stage=%s tool=%s %s", trace_id, stage, tool_name, counts)
                    else:
                        logger.info("Pi %s tool=%s %s", stage, tool_name, counts)
                    if stage == "model_end" and isinstance(timings, list):
                        entry = {
                            "round": message["round"] if type(message.get("round")) is int else len(timings) + 1,
                            "ms": max(0, int(message.get("elapsed_ms") or 0)),
                        }
                        if stop in ("stop", "length", "toolUse", "error", "aborted", "deferred"):
                            entry["stop"] = stop
                        tools_used = message.get("tools")
                        if isinstance(tools_used, list):
                            allowed_tools = allowed | {"get_task_time", "get_context_usage", "save_wiki_checkpoint"}
                            clean_tools = [t for t in tools_used[:8] if isinstance(t, str) and t in allowed_tools]
                            if clean_tools:
                                entry["tools"] = clean_tools
                        timings.append(entry)
                elif trace_id and stage == "model_payload":
                    round_number = message.get("round")
                    delegate_listed = message.get("delegate_listed")
                    tools_disabled = message.get("tools_disabled")
                    if type(round_number) is int and type(delegate_listed) is bool and type(tools_disabled) is bool:
                        logger.info("Pi retrieval_trace question_id=%s stage=model_payload round=%d delegate_listed=%s tools_disabled=%s",
                                    trace_id, round_number, delegate_listed, tools_disabled)
                elif trace_id and stage == "retrieval_choice":
                    name, reason = message.get("name"), message.get("reason")
                    round_number, blocked = message.get("round"), message.get("blocked")
                    if isinstance(name, str) and name in allowed and type(round_number) is int and type(blocked) is bool:
                        if reason not in ("single_lookup", "known_document", "dependent_checks", "independent_checks",
                                          "more_evidence", "other"):
                            reason = "unreported"
                        logger.info("Pi retrieval_trace question_id=%s stage=choice round=%d tool=%s blocked=%s reason=%s",
                                    trace_id, round_number, name, blocked, reason)
                continue
            if kind == "tool":
                name, args = message.get("name"), message.get("args")
                msg_id = message.get("id")
                if not isinstance(name, str) or name not in allowed or not isinstance(args, dict):
                    break
                if msg_id is not None and type(msg_id) is int:
                    tool_pool.submit(run_tool, name, args, msg_id)
                else:
                    run_tool(name, args, None)
            elif kind == "answer":
                text, model = message.get("text"), message.get("model")
                if isinstance(text, str) and text.strip() and model in [row["model"] for row in payload["models"]]:
                    return text, model
                break
            elif kind == "error":
                reason = message.get("kind")
                if reason in {"timeout", "no_valid_answer", "context_budget", "agent_runtime"}:
                    attempts = []
                    details = message.get("attempts")
                    if isinstance(details, list):
                        for attempt in details[:len(payload["models"])]:
                            if not isinstance(attempt, dict):
                                continue
                            stop, status = attempt.get("reason"), attempt.get("status")
                            if stop in ("stop", "length", "toolUse", "error", "aborted", "deferred", "no_reply",
                                        "malformed_tool_markup", "context_budget", "agent_runtime"):
                                attempts.append(f"{stop}/HTTP {status}" if type(status) is int and 400 <= status <= 599 else stop)
                    detail = "；模型终态 " + "、".join(attempts) if attempts else ""
                    raise _AgentTerminalError(f"Pi 问答失败（{reason}{detail}）")
                break
            else:
                break
        raise CardError("Pi 问答进程未返回有效结果")
    finally:
        closed.set()
        tool_pool.shutdown(wait=False, cancel_futures=True)


def _exchange(child: subprocess.Popen, payload: Dict, search: Callable[[str], str]) -> Tuple[str, str, List[str]]:
    def send(value: Dict) -> None:
        child.stdin.write(json.dumps(value, ensure_ascii=True) + "\n")
        child.stdin.flush()

    send(payload)
    queries = set()
    for _ in range(MAX_SEARCHES + 1):
        raw = child.stdout.readline(MAX_RESPONSE_CHARS + 1)
        if not raw.endswith("\n") or len(raw) > MAX_RESPONSE_CHARS:
            break
        message = json.loads(raw)
        if not isinstance(message, dict):
            break
        if message.get("type") == "search":
            query = message.get("query")
            if not isinstance(query, str) or not 1 <= len(query) <= 500 or len(queries) >= MAX_SEARCHES:
                break
            queries.add(query)
            send({"context": search(query)})
        elif message.get("type") == "answer":
            model, text, used = message.get("model"), message.get("text"), message.get("queries")
            if (model in [m["model"] for m in payload["models"]] and isinstance(text, str) and text.strip()
                    and isinstance(used, list) and all(isinstance(q, str) and q in queries for q in used)):
                return text, model, used
            break
        elif message.get("type") == "error":
            kind = message.get("kind")
            if kind in ("timeout", "model_unavailable", "tool_limit"):
                raise CardError(f"Pi 问答失败（{kind}）")
            break
        else:
            break
    raise CardError("Pi 问答进程未返回有效结果")
