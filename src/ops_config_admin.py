"""Admin-only endpoints for live planning diagnostics and configuration drafts."""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from .ops_config_catalog import build_capabilities
from .ops_config_drafts import MAX_DRAFT_BYTES, DraftConflict, OpsConfigDraftStore, OpsConfigError, decode_json
from .ops_config_page import OPS_CONFIG_HTML
from .ops_config_simulator import OpsConfigSimulator

_NO_STORE = {"Cache-Control": "no-store"}
_MAX_SIMULATE_CHARS = 1000
# 1000 characters can each take up to 12 bytes in escaped JSON.
_MAX_SIMULATE_BYTES = 16 * 1024


def create_ops_config_router(
    store: OpsConfigDraftStore, simulator: OpsConfigSimulator | None = None,
) -> APIRouter:
    router = APIRouter()

    def operator(request: Request) -> str:
        identity = request.state.access_identity
        return f"editor-{sha256(identity.encode()).hexdigest()[:12]}" if identity else "admin"

    async def read_edit(request: Request) -> Any:
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "运维配置请求必须使用 application/json")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_DRAFT_BYTES + 4096:
                raise HTTPException(413, "配置超过 256 KiB 上限")
            body.extend(chunk)
        return decode_json(bytes(body))

    @router.get("/ops-config", response_class=HTMLResponse)
    async def page() -> HTMLResponse:
        return HTMLResponse(OPS_CONFIG_HTML, headers=_NO_STORE)

    @router.get("/api/ops-config")
    def state() -> JSONResponse:
        data = store.state()
        return JSONResponse({
            **data,
            "can_edit": True,
            "simulator_enabled": simulator is not None,
            "capabilities": build_capabilities(data["baseline"]["catalog"]),
        }, headers=_NO_STORE)

    @router.post("/api/ops-config/simulate")
    async def simulate(request: Request) -> JSONResponse:
        def error(status: int, detail: str) -> HTTPException:
            return HTTPException(status, detail, headers=_NO_STORE)

        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise error(415, "模拟解析请求必须使用 application/json")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_SIMULATE_BYTES:
                raise error(400, "模拟解析请求体超过 16 KiB 上限")
            body.extend(chunk)
        try:
            payload = decode_json(bytes(body))
        except OpsConfigError as exc:
            raise error(400, str(exc)) from exc
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text) > _MAX_SIMULATE_CHARS:
            raise error(400, "text 必须是非空文本，且不能超过 1000 字符")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise error(400, "text 含无效的 Unicode 字符") from exc
        if simulator is None:
            raise error(503, "本管理台尚未启用在线试跑，请联系维护人员。")
        with store.pin():
            return JSONResponse(await simulator.simulate(text.strip()), headers=_NO_STORE)

    async def release(request: Request, mode: str) -> JSONResponse:
        try:
            payload = await read_edit(request)
            result = await run_in_threadpool(store.publish, payload, editor=operator(request), mode=mode)
        except DraftConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except OpsConfigError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(result, headers=_NO_STORE)

    @router.post("/api/ops-config/servers/publish")
    async def servers(request: Request) -> JSONResponse:
        return await release(request, "servers")

    @router.post("/api/ops-config/publish")
    async def publish(request: Request) -> JSONResponse:
        return await release(request, "publish")

    @router.post("/api/ops-config/rollback")
    async def rollback(request: Request) -> JSONResponse:
        return await release(request, "rollback")

    @router.get("/api/ops-config/revisions/{revision}")
    def revision_detail(revision: int) -> JSONResponse:
        revision_data = store.revision(revision) if 0 <= revision <= 2**63 - 1 else None
        if revision_data is None:
            raise HTTPException(404, "草稿版本不存在")
        return JSONResponse(revision_data, headers=_NO_STORE)

    @router.post("/api/ops-config/preview")
    async def preview(request: Request) -> JSONResponse:
        try:
            payload = await read_edit(request)
            result = await run_in_threadpool(store.preview, payload)
        except DraftConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except OpsConfigError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(result, headers=_NO_STORE)

    @router.put("/api/ops-config/draft")
    async def save(request: Request) -> JSONResponse:
        try:
            payload = await read_edit(request)
            revision = await run_in_threadpool(store.save, payload, editor=operator(request))
        except DraftConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except OpsConfigError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"revision": revision}, headers=_NO_STORE)

    return router
