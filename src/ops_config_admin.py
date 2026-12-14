"""Admin-only draft endpoints; no runtime publishing or execution endpoints."""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from .ops_config_drafts import MAX_DRAFT_BYTES, DraftConflict, OpsConfigDraftStore, OpsConfigError, decode_json
from .ops_config_page import OPS_CONFIG_HTML

_NO_STORE = {"Cache-Control": "no-store"}


def create_ops_config_router(store: OpsConfigDraftStore, editor_email: str) -> APIRouter:
    router = APIRouter()

    def can_edit(request: Request) -> bool:
        return bool(editor_email and request.state.access_user_email == editor_email)

    async def read_edit(request: Request) -> Any:
        if not can_edit(request):
            raise HTTPException(403, "仅指定的 Cloudflare Access 用户可以编辑运维配置")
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
    def state(request: Request) -> JSONResponse:
        return JSONResponse({**store.state(), "can_edit": can_edit(request)}, headers=_NO_STORE)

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
            # The history is visible to read-only users; don't store or show the login account.
            subject = request.state.access_user_subject
            editor = f"editor-{sha256(subject.encode('utf-8', errors='surrogatepass')).hexdigest()[:12]}"
            revision = await run_in_threadpool(store.save, payload, editor=editor)
        except DraftConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except OpsConfigError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"revision": revision}, headers=_NO_STORE)

    return router
