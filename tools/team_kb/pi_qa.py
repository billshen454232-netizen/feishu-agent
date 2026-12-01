"""Run one Wiki question through Pi with retrieval from the in-process index."""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Callable, Dict, List, Tuple

from cards import CardError

ENTRY = Path(__file__).resolve().parent / "pi" / "answer.mjs"
MAX_RESPONSE_CHARS = 16000
MAX_SEARCHES = 3


def answer(models: List[Dict], timeout: float, system: str, question: str, references: str,
           search: Callable[[str], str]) -> Tuple[str, str, List[str]]:
    # Leave time for Gateway delivery within the question's 120-second lease.
    budget = min(timeout, 90.0)
    payload = {"system": system, "question": question, "references": references,
               "models": [{key: row[key] for key in ("model", "base_url", "api_key")} for row in models],
               "timeout_ms": int(budget * 1000), "max_searches": MAX_SEARCHES}
    child_env = {key: value for key, value in os.environ.items() if key.upper() not in {"NODE_OPTIONS", "NODE_PATH"}}
    try:
        with subprocess.Popen(["node", str(ENTRY)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, encoding="utf-8", env=child_env) as child:
            timer = threading.Timer(budget, child.kill)
            timer.daemon = True
            timer.start()
            try:
                return _exchange(child, payload, search)
            finally:
                timer.cancel()
                if child.poll() is None:
                    child.kill()
    except (OSError, ValueError) as exc:
        raise CardError("Pi 问答进程未返回有效结果") from exc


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
