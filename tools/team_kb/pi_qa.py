"""Run one Wiki question through Pi with retrieval from the in-process index."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import threading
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
               "models": [{key: row[key] for key in ("model", "base_url", "api_key")} for row in models],
               "timeout_ms": int(budget * 1000), "max_searches": MAX_SEARCHES}
    return _invoke(ENTRY, budget, lambda child: _exchange(child, payload, search))


def run_agent(models, timeout, system, question, tool, *, tool_names=(), settings=None, history=None,
              references="", max_runtime=90.0):
    budget = min(timeout, max_runtime)
    settings = pi_context.settings_from_config(settings or {})
    model_keys = ("model", "base_url", "api_key", "context_window")
    payload = {"system": system, "question": question, "references": references, "history": history,
               "scoped": history is not None, "settings": settings, "tool_names": list(tool_names),
               "models": [{key: row[key] for key in model_keys if key in row} for row in models],
               "timeout_ms": int(budget * 1000)}
    return _invoke(PI_DIR / "agent.mjs", budget, lambda child: _agent_exchange(child, payload, tool))


def _invoke(entry, budget, exchange):
    child_env = {key: value for key, value in os.environ.items() if key.upper() not in {"NODE_OPTIONS", "NODE_PATH"}}
    try:
        child = subprocess.Popen(["node", str(entry)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, encoding="utf-8", env=child_env)
    except OSError:
        raise CardError("Pi 子进程启动失败") from None

    with child:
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
            if child.poll() is None:
                child.kill()


def _agent_exchange(child, payload, tool):
    def send(value):
        child.stdin.write(json.dumps(value, ensure_ascii=True) + "\n")
        child.stdin.flush()

    send(payload)
    allowed = set(payload["tool_names"]) - {"get_context_usage"}
    if payload["scoped"]:
        allowed.add("compact_history")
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
                logger.info("Pi %s tool=%s %s", stage, name if isinstance(name, str) and name in allowed else "-", counts)
            continue
        if kind == "tool":
            name, args = message.get("name"), message.get("args")
            if not isinstance(name, str) or name not in allowed or not isinstance(args, dict):
                break
            try:
                response = tool(name, args)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error):
                response = {"error": "工具暂不可用。"}
            send(response)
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
                                    "context_budget", "agent_runtime"):
                            attempts.append(f"{stop}/HTTP {status}" if type(status) is int and 400 <= status <= 599 else stop)
                detail = "；模型终态 " + "、".join(attempts) if attempts else ""
                raise CardError(f"Pi 问答失败（{reason}{detail}）")
            break
        else:
            break
    raise CardError("Pi 问答进程未返回有效结果")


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
