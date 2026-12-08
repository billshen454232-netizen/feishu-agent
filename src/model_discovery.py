"""Remote OpenAI/Anthropic model discovery and lightweight endpoint probing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

DISCOVERY_USER_AGENT = "curl/8.0"


class ModelDiscoveryError(ValueError):
    """Raised when an AI endpoint URL is invalid or /v1/models fails."""


def normalize_base_url(raw_url: str) -> str:
    """Normalize a user-supplied OpenAI/Claude API base URL without storing secrets."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ModelDiscoveryError("API 链接不能为空")
    for suffix in ("/chat/completions", "/responses", "/messages", "/models"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
            break
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ModelDiscoveryError("API 链接必须是以 http:// 或 https:// 开头的合法地址")
    if parsed.query or parsed.fragment:
        raise ModelDiscoveryError("API 链接不能包含查询参数或锚点")
    return url


def channel_fingerprint(base_url: str, api_key: str) -> str:
    """Stable opaque identifier for a (normalized_url, api_key) credential pair."""
    clean_url = normalize_base_url(base_url) if base_url else ""
    digest = hashlib.sha256(f"{clean_url}\0{api_key}".encode("utf-8")).hexdigest()
    return digest[:12]


def mask_api_key(api_key: str) -> str:
    """Return a non-reversible masked preview of an API key for admin UI display."""
    key = str(api_key or "").strip()
    if len(key) <= 6:
        return "***"
    if len(key) <= 10:
        return f"{key[:2]}***{key[-2:]}"
    return f"{key[:4]}***{key[-4:]}"


def source_host(base_url: str) -> str:
    """Extract host[:port] from a URL for compact UI source pills."""
    return urlsplit(str(base_url or "")).netloc or ""


def _endpoint_path(base_url: str, suffix: str) -> str:
    clean = normalize_base_url(base_url)
    if clean.endswith("/v1") or "/v1/" in clean:
        return f"{clean}{suffix}"
    return f"{clean}/v1{suffix}"


def _extract_error_detail(status: int, body_text: str) -> str:
    detail = ""
    try:
        parsed = json.loads(body_text)
        err = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err, dict):
            detail = str(err.get("message") or err.get("code") or "")
        elif isinstance(err, str):
            detail = err
        elif isinstance(parsed, dict):
            detail = str(parsed.get("message") or "")
    except (ValueError, TypeError):
        detail = ""
    text = (detail or body_text or "").strip().replace("\n", " ")[:180]
    return f"HTTP {status}" + (f": {text}" if text else "")


async def discover_models(
    base_url: str,
    api_key: str,
    *,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Fetch available model IDs from ``GET /v1/models``."""
    clean_url = normalize_base_url(base_url)
    key = str(api_key or "").strip()
    if not key:
        raise ModelDiscoveryError("API Key 不能为空")
    target = _endpoint_path(clean_url, "/models")
    headers = {
        "Authorization": f"Bearer {key}",
        "User-Agent": DISCOVERY_USER_AGENT,
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, transport=transport) as client:
            resp = await client.get(target, headers=headers)
    except httpx.HTTPError as exc:
        raise ModelDiscoveryError(f"连接失败：{exc}") from exc
    if resp.status_code != 200:
        raise ModelDiscoveryError(_extract_error_detail(resp.status_code, resp.text))
    try:
        payload = resp.json()
    except (ValueError, TypeError) as exc:
        raise ModelDiscoveryError("接口返回非 JSON 数据") from exc
    raw_items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        raise ModelDiscoveryError("接口响应缺少 data 模型数组")
    seen: set[str] = set()
    models: list[dict[str, str]] = []
    for item in raw_items:
        mid = str(item.get("id") or "").strip() if isinstance(item, dict) else str(item or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        suggested = "claude_messages" if mid.lower().startswith("claude") else "openai_compatible"
        models.append({"id": mid, "suggested_provider": suggested})
    models.sort(key=lambda m: m["id"].lower())
    return {"endpoint": clean_url, "models": models}


async def probe_model(
    base_url: str,
    api_key: str,
    model: str,
    *,
    preferred_provider: str | None = None,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Probe single-turn reachability and protocol compatibility (/chat, /responses, /messages)."""
    clean_url = normalize_base_url(base_url)
    key = str(api_key or "").strip()
    model_id = str(model or "").strip()
    if not key or not model_id:
        return {"model": model_id, "ok": False, "provider": preferred_provider or "openai_compatible", "rtt_ms": 0, "error": "缺少 API Key 或模型名"}

    lower = model_id.lower()
    if preferred_provider in ("openai_compatible", "openai_responses", "claude_messages"):
        base_order = [preferred_provider, "openai_compatible", "openai_responses", "claude_messages"]
        order = tuple(dict.fromkeys(base_order))
    elif lower.startswith("claude"):
        order = ("claude_messages", "openai_compatible", "openai_responses")
    else:
        order = ("openai_compatible", "openai_responses", "claude_messages")

    last_error = ""
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, transport=transport) as client:
        for proto in order:
            attempt_start = time.monotonic()
            try:
                if proto == "openai_compatible":
                    resp = await client.post(
                        _endpoint_path(clean_url, "/chat/completions"),
                        headers={
                            "Authorization": f"Bearer {key}",
                            "Content-Type": "application/json",
                            "User-Agent": DISCOVERY_USER_AGENT,
                        },
                        json={"model": model_id, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
                    )
                elif proto == "openai_responses":
                    resp = await client.post(
                        _endpoint_path(clean_url, "/responses"),
                        headers={
                            "Authorization": f"Bearer {key}",
                            "Content-Type": "application/json",
                            "User-Agent": DISCOVERY_USER_AGENT,
                        },
                        json={"model": model_id, "input": "hi", "max_output_tokens": 16},
                    )
                else:
                    resp = await client.post(
                        _endpoint_path(clean_url, "/messages"),
                        headers={
                            "x-api-key": key,
                            "Authorization": f"Bearer {key}",
                            "anthropic-version": "2023-06-01",
                            "Content-Type": "application/json",
                            "User-Agent": DISCOVERY_USER_AGENT,
                        },
                        json={"model": model_id, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
                    )
            except httpx.HTTPError as exc:
                last_error = f"连接失败：{exc}"
                continue
            rtt_ms = int((time.monotonic() - attempt_start) * 1000)
            if resp.status_code == 200:
                return {"model": model_id, "ok": True, "provider": proto, "rtt_ms": rtt_ms, "error": ""}
            last_error = _extract_error_detail(resp.status_code, resp.text)
            if resp.status_code in (401, 403):
                break
    return {
        "model": model_id,
        "ok": False,
        "provider": order[0],
        "rtt_ms": int((time.monotonic() - started) * 1000),
        "error": last_error or "探测失败",
    }


async def probe_models_batch(
    base_url: str,
    api_key: str,
    models: list[str],
    *,
    preferred_provider: str | None = None,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Probe up to 10 models with bounded concurrency."""
    cleaned = [str(m).strip() for m in models[:10] if str(m).strip()]
    sem = asyncio.Semaphore(4)

    async def _one(mid: str) -> dict[str, Any]:
        async with sem:
            return await probe_model(
                base_url,
                api_key,
                mid,
                preferred_provider=preferred_provider,
                timeout=timeout,
                transport=transport,
            )

    return list(await asyncio.gather(*(_one(mid) for mid in cleaned)))
