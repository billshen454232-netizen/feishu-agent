"""Template review page for the execution report library.

Served by a second uvicorn server bound to 127.0.0.1 only, separate from the
public Feishu/Worker listener. Reach it through ``ssh -L``. Mutating requests
must carry ``X-Admin-Request: 1`` (blocks cross-site form posts against
localhost) and the Host header must be a loopback name (blocks DNS rebinding).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse

from .access_auth import AccessDenied, CloudflareAccessVerifier
from .config import ConfigError
from .hotfix_thresholds import ThresholdError, ThresholdStore, review_threshold
from .plan_board import PlanError, PlanStore
from .plan_page import PLAN_HTML
from .threshold_page import THRESHOLDS_HTML
from .routes_page import ROUTES_HTML
from .ops_config_admin import create_ops_config_router
from .ops_config_drafts import OpsConfigDraftStore
from .ops_config_simulator import OpsConfigSimulator
from .execution_routes import ExecutionRouteStore, RouteError
from . import qa_excel
from .team_kb_reviews import REVIEW_PENDING, REVIEW_STATUSES, ReviewError, TeamKbReviewStore
from .team_kb_audit import AUDIT_ITEM_STATUSES, AuditError, TeamKbAuditStore
from .qa_library import (
    ARCHIVE_ACTIVE,
    ARCHIVE_STATUSES,
    CATEGORIES,
    DOMAIN_SCRIPT,
    DOMAIN_TEAM_KB,
    FIX_ACCEPTED,
    FIX_IGNORED,
    FIX_PENDING,
    FIX_STATUSES,
    QA_ARCHIVED,
    QA_CORRECTING,
    QA_DISMISSED,
    QA_IMPORTED,
    QA_LIST_FILTERS,
    QA_PENDING,
    QA_UNSATISFIED,
    TEAM_KB_CATEGORY,
    QA_STATUSES,
    QaService,
)
from .execution_report import (
    MESSAGE_ROUTING_MODES,
    MESSAGE_ROUTING_WIKI_GROUP,
    PATTERN_CANDIDATE,
    PATTERN_OUTCOMES,
    PATTERN_STATUSES,
    PATTERN_VERIFIED,
    READ_SUCCESS_MODES,
    ExecutionReportStore,
    rewrite_diagnosis,
)

logger = logging.getLogger(__name__)

ADMIN_HOST = "127.0.0.1"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
_MAX_DIAGNOSIS_CHARS = 4000


# nginx sets this header on every request it forwards (clients cannot strip it).
# Requests carrying it came from the public site and must hold a valid Access JWT;
# requests without it reached 127.0.0.1 directly (SSH tunnel).
PROXY_HEADER = "x-admin-proxy"
PROXY_HEADER_VALUE = "cloudflare-access"


def create_admin_app(
    store: ExecutionReportStore,
    *,
    access_verifier: CloudflareAccessVerifier | None = None,
    qa_service: QaService | None = None,
    plan_store: PlanStore | None = None,
    threshold_store: ThresholdStore | None = None,
    review_client: Any | None = None,
    route_store: ExecutionRouteStore | None = None,
    route_contracts: Any | None = None,
    team_kb_reviews: TeamKbReviewStore | None = None,
    team_kb_audit: TeamKbAuditStore | None = None,
    wiki_chat_routing_available: bool = False,
    gateway_ai: Any | None = None,
    team_kb_model_broker: Any | None = None,
    ops_config_drafts: OpsConfigDraftStore | None = None,
    ops_config_editor_email: str = "",
    ops_config_simulator: OpsConfigSimulator | None = None,
) -> FastAPI:
    app = FastAPI(title="执行结果模板审批", docs_url=None, redoc_url=None, openapi_url=None)
    if ops_config_drafts is not None:
        app.include_router(create_ops_config_router(ops_config_drafts, ops_config_simulator))

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        if _request_host(request) not in _LOOPBACK_HOSTS:
            return PlainTextResponse("forbidden host", status_code=403)
        request.state.operator = "ssh-tunnel"
        request.state.access_identity = ""
        self_reported = request.headers.get("x-admin-operator", "")
        if request.headers.get(PROXY_HEADER) is None and re.fullmatch(r"[\w.@-]{1,40}", self_reported):
            # Loopback callers (SSH tunnel, Claude Code via MCP) may name themselves for the audit trail.
            request.state.operator = self_reported
        if request.headers.get(PROXY_HEADER) is not None:
            if request.headers.get(PROXY_HEADER) != PROXY_HEADER_VALUE or access_verifier is None:
                return PlainTextResponse("public access is not configured", status_code=403)
            token = request.headers.get("cf-access-jwt-assertion") or request.cookies.get("CF_Authorization", "")
            try:
                claims = await access_verifier.verify(token)
            except AccessDenied as exc:
                logger.warning("review page access denied reason=%s", exc)
                return PlainTextResponse("access denied", status_code=403)
            request.state.operator = str(claims.get("email") or claims.get("sub") or "cloudflare-access")
            email = claims.get("email")
            if isinstance(email, str):
                request.state.access_identity = email.strip().casefold()
        if request.method not in {"GET", "HEAD"} and request.headers.get("x-admin-request") != "1":
            return PlainTextResponse("missing admin header", status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def prevent_simulation_caching(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        if request.url.path.rstrip("/") == "/api/ops-config/simulate":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        # no-cache: after a Gateway update the browser must not keep the old page script (2026-11-11 stale-tab issue).
        ops_link = '<a class="plan-link" href="/ops-config" target="_blank" rel="noopener">运维配置</a>' if ops_config_drafts is not None else ""
        return HTMLResponse(_INDEX_HTML.replace("<!-- OPS_CONFIG_LINK -->", ops_link), headers={"Cache-Control": "no-cache"})

    @app.get("/plan", response_class=HTMLResponse)
    async def plan_board() -> HTMLResponse:
        if plan_store is None:
            return HTMLResponse("项目计划未启用", status_code=404)
        return HTMLResponse(PLAN_HTML, headers={"Cache-Control": "no-cache"})

    @app.get("/routes", response_class=HTMLResponse)
    async def routes_page() -> HTMLResponse:
        if route_store is None or route_contracts is None:
            return HTMLResponse("执行路线未启用", status_code=404)
        return HTMLResponse(ROUTES_HTML, headers={"Cache-Control": "no-cache"})

    @app.get("/thresholds", response_class=HTMLResponse)
    async def thresholds_page() -> HTMLResponse:
        if threshold_store is None:
            return HTMLResponse("热更阈值注册表未启用", status_code=404)
        return HTMLResponse(THRESHOLDS_HTML, headers={"Cache-Control": "no-cache"})

    @app.get("/api/summary")
    async def summary() -> dict[str, Any]:
        result: dict[str, Any] = {"counts": store.count_patterns(), "read_success_mode": store.read_success_mode()}
        if qa_service is not None and qa_service.store is not None:
            result["qa"] = qa_service.store.count_records()
            result["qa_archive"] = qa_service.store.count_archive()
            result["doc_fixes"] = qa_service.store.count_doc_fixes()
        if team_kb_reviews is not None:
            result["team_kb_pending"] = team_kb_reviews.count_pending()
            result["team_kb_require_review"] = team_kb_reviews.get_require_review()
        if team_kb_audit is not None:
            result["team_kb_audit_open"] = team_kb_audit.count_open()
            result["team_kb_audit_notify_chats"] = team_kb_audit.get_notify_chats()
            wiki_cfg = team_kb_audit.get_model_config()
            wiki_cfg["discovered_cache"] = store.get_discovered_models("wiki")
            result["team_kb_models"] = wiki_cfg
        if wiki_chat_routing_available:
            result["message_routing_mode"] = store.message_routing_mode()
            result["message_routing_groups"] = store.message_routing_groups()
            result["wiki_group_hints"] = store.wiki_group_hints()
        if gateway_ai is not None:
            gw_cfg = gateway_ai.get()
            gw_cfg["discovered_cache"] = store.get_discovered_models("gateway")
            result["gateway_models"] = gw_cfg
        return result

    @app.get("/api/patterns")
    async def list_patterns(status: str = PATTERN_CANDIDATE, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if status not in PATTERN_STATUSES:
            raise HTTPException(status_code=400, detail="unknown status")
        page, page_size = _paging(page, page_size)
        total = store.count_patterns().get(status, 0)
        patterns = store.list_patterns(status, limit=page_size, offset=(page - 1) * page_size)
        return {
            "patterns": [pattern.as_jsonable() for pattern in patterns],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @app.get("/api/executions")
    async def executions(page: int = 1, page_size: int = 20, include_details: bool = True) -> dict[str, Any]:
        page, page_size = _paging(page, page_size)
        return {
            "executions": store.list_recent_executions(page_size, (page - 1) * page_size, include_details=include_details),
            "total": store.count_executions(),
            "page": page,
            "page_size": page_size,
        }

    @app.get("/api/executions/{message_id}")
    async def execution_detail(message_id: str) -> dict[str, str]:
        detail = store.get_execution_detail(message_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="执行记录不存在或已过保留期")
        return detail

    @app.get("/api/patterns/{pattern_id}/samples")
    async def samples(pattern_id: int) -> dict[str, Any]:
        pattern = store.get_pattern(pattern_id)
        if pattern is None:
            raise HTTPException(status_code=404, detail="not found")
        return {"samples": store.list_artifacts(pattern.sample_message_ids)}

    @app.put("/api/patterns/{pattern_id}")
    async def edit(pattern_id: int, payload: dict[str, Any], request: Request) -> dict[str, str]:
        diagnosis = payload.get("diagnosis")
        if not isinstance(diagnosis, str) or not diagnosis.strip() or len(diagnosis) > _MAX_DIAGNOSIS_CHARS:
            raise HTTPException(status_code=400, detail="diagnosis must be 1-{} chars".format(_MAX_DIAGNOSIS_CHARS))
        if not store.update_diagnosis(pattern_id, diagnosis.strip()):
            raise HTTPException(status_code=404, detail="not found")
        logger.info("template review edit pattern=%s operator=%s", pattern_id, request.state.operator)
        return {"status": "ok"}

    @app.post("/api/patterns/{pattern_id}/rewrite")
    async def rewrite(pattern_id: int, payload: dict[str, Any], request: Request) -> dict[str, str]:
        """AI rewrite around the reviewer's notes; returns a draft only (the reviewer saves it)."""
        if review_client is None:
            raise HTTPException(status_code=503, detail="AI 未配置")
        pattern = store.get_pattern(pattern_id)
        if pattern is None:
            raise HTTPException(status_code=404, detail="not found")
        draft = payload.get("diagnosis")
        if not isinstance(draft, str) or not draft.strip() or len(draft) > _MAX_DIAGNOSIS_CHARS:
            raise HTTPException(status_code=400, detail="diagnosis must be 1-{} chars".format(_MAX_DIAGNOSIS_CHARS))
        try:
            result = await rewrite_diagnosis(review_client, pattern, draft.strip())
        except Exception as exc:  # noqa: BLE001 - surface the reason on the page, nothing was changed
            logger.warning("template diagnosis rewrite failed pattern=%s", pattern_id, exc_info=True)
            raise HTTPException(status_code=502, detail="AI 重写失败：{}".format(type(exc).__name__)) from exc
        logger.info("template diagnosis rewritten pattern=%s operator=%s", pattern_id, request.state.operator)
        return result

    @app.put("/api/patterns/{pattern_id}/outcome")
    async def set_outcome(pattern_id: int, payload: dict[str, Any], request: Request) -> dict[str, str]:
        outcome = payload.get("outcome")
        if outcome not in PATTERN_OUTCOMES:
            raise HTTPException(status_code=400, detail="unknown outcome")
        if not store.set_pattern_outcome(pattern_id, outcome):
            raise HTTPException(status_code=404, detail="not found")
        logger.info("template review pattern=%s outcome=%s operator=%s", pattern_id, outcome, request.state.operator)
        return {"outcome": outcome}

    @app.post("/api/patterns/batch")
    async def batch(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        ids = payload.get("ids")
        action = payload.get("action")
        if not isinstance(ids, list) or not all(isinstance(item, int) for item in ids) or not ids:
            raise HTTPException(status_code=400, detail="ids must be a non-empty integer list")
        if action == "approve":
            changed = store.set_pattern_status(ids, PATTERN_VERIFIED)
        elif action == "revert":
            changed = store.set_pattern_status(ids, PATTERN_CANDIDATE)
        elif action == "delete":
            changed = store.delete_patterns(ids)
        else:
            raise HTTPException(status_code=400, detail="unknown action")
        logger.info("template review action=%s ids=%s changed=%s operator=%s", action, ids, changed, request.state.operator)
        return {"changed": changed}

    @app.put("/api/settings/read-success-mode")
    async def set_mode(payload: dict[str, Any], request: Request) -> dict[str, str]:
        mode = payload.get("mode")
        if mode not in READ_SUCCESS_MODES:
            raise HTTPException(status_code=400, detail="unknown mode")
        store.set_read_success_mode(mode)
        logger.info("template review read_success_mode=%s operator=%s", mode, request.state.operator)
        return {"read_success_mode": mode}

    @app.put("/api/settings/message-routing-mode")
    async def set_message_routing_mode(payload: dict[str, Any], request: Request) -> dict[str, str]:
        if not wiki_chat_routing_available:
            raise HTTPException(status_code=409, detail="仅 Gateway 支持消息分流设置")
        mode = payload.get("mode")
        if mode not in MESSAGE_ROUTING_MODES:
            raise HTTPException(status_code=400, detail="无效的消息分流策略")
        if mode == MESSAGE_ROUTING_WIKI_GROUP and "wiki" not in store.message_routing_groups().values():
            raise HTTPException(status_code=409, detail="请先保存至少一个 Wiki 问答群")
        store.set_message_routing_mode(mode)
        logger.info("message routing mode=%s operator=%s", mode, request.state.operator)
        return {"message_routing_mode": mode}

    @app.put("/api/settings/message-routing-groups")
    async def set_message_routing_groups(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if not wiki_chat_routing_available:
            raise HTTPException(status_code=409, detail="仅 Gateway 支持消息分流设置")
        groups: dict[str, str] = {}
        hints: dict[str, str] = {}
        raw_hints = payload.get("wiki_hints")
        if raw_hints is not None and not isinstance(raw_hints, dict):
            raise HTTPException(status_code=400, detail="wiki_hints must be an object")
        for route in ("wiki", "operations"):
            ids = payload.get(route)
            if not isinstance(ids, list):
                raise HTTPException(status_code=400, detail="请同时提供 Wiki 和运维群 ID 列表")
            for raw_entry in ids:
                if not isinstance(raw_entry, str):
                    raise HTTPException(status_code=400, detail="群 ID 必须以 oc_ 开头")
                cleaned = raw_entry.strip()
                if route == "wiki":
                    m = re.fullmatch(r"(oc_[A-Za-z0-9_-]+)(?:[\s|,，:：]+(.+))?", cleaned)
                    if not m:
                        if re.match(r"oc_[A-Za-z0-9_-]+[^\x00-\x7f\s]", cleaned):
                            raise HTTPException(status_code=400, detail="群 ID 与组名之间必须用空格分隔，例如：oc_xxx 战斗组")
                        raise HTTPException(status_code=400, detail="群 ID 必须以 oc_ 开头")
                    chat_id = m.group(1)
                    hint = (m.group(2) or "").strip()
                    if isinstance(raw_hints, dict) and chat_id in raw_hints:
                        hint = str(raw_hints[chat_id] or "").strip()
                    if hint:
                        if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 _.-]{1,20}", hint):
                            raise HTTPException(status_code=400, detail="群对应分组名限 20 个字符，可用中文、字母、数字、空格、下划线、短横线和中点")
                        hints[chat_id] = hint
                else:
                    chat_id = cleaned
                    if not re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id):
                        raise HTTPException(status_code=400, detail="群 ID 必须以 oc_ 开头")
                if chat_id in groups:
                    raise HTTPException(status_code=400, detail="群 ID 不可重复，也不能同时属于两条线路")
                groups[chat_id] = route
        if "wiki" not in groups.values() and store.message_routing_mode() == MESSAGE_ROUTING_WIKI_GROUP:
            raise HTTPException(status_code=409, detail="请先切回原 AI 规划，再清空 Wiki 问答群")
        store.set_message_routing_groups(groups)
        store.set_wiki_group_hints(hints)
        logger.info("message routing groups updated count=%s hints=%s operator=%s", len(groups), len(hints), request.state.operator)
        recomputed = 0
        if team_kb_audit is not None:
            try:
                recomputed = await run_in_threadpool(team_kb_audit.recompute_ungrouped_audit_items)
            except Exception:
                logger.exception("failed to recompute ungrouped audit items after saving routing groups")
        res: dict[str, Any] = {"message_routing_groups": groups, "recomputed_audit_items": recomputed}
        if hints:
            res["wiki_group_hints"] = hints
        return res

    if qa_service is not None and qa_service.store is not None:
        _add_qa_routes(app, qa_service)

    # Team knowledge base: uploads held for review on the intranet (masked hits only).
    @app.get("/api/team-kb/reviews")
    async def list_team_kb_reviews(status: str = REVIEW_PENDING, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if team_kb_reviews is None:
            raise HTTPException(status_code=404, detail="team kb reviews unavailable")
        if status not in REVIEW_STATUSES:
            raise HTTPException(status_code=400, detail="unknown status")
        page, page_size = _paging(page, page_size)
        items, total = team_kb_reviews.list_reviews(status, limit=page_size, offset=(page - 1) * page_size)
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "require_review": team_kb_reviews.get_require_review(),
        }

    @app.put("/api/team-kb/reviews/settings")
    async def set_team_kb_review_settings(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if team_kb_reviews is None:
            raise HTTPException(status_code=404, detail="team kb reviews unavailable")
        if "require_review" not in payload or not isinstance(payload.get("require_review"), bool):
            raise HTTPException(status_code=400, detail="require_review must be a boolean")
        enabled = team_kb_reviews.set_require_review(bool(payload["require_review"]))
        if team_kb_model_broker is not None:
            team_kb_model_broker.wake_sync()
        logger.info("team kb review setting updated require_review=%s operator=%s", enabled, request.state.operator)
        return {"require_review": enabled}

    @app.post("/api/team-kb/reviews/{review_id}/decision")
    async def decide_team_kb_review(review_id: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if team_kb_reviews is None:
            raise HTTPException(status_code=404, detail="team kb reviews unavailable")
        try:
            result = team_kb_reviews.decide(review_id, str(payload.get("action") or ""), operator=request.state.operator,
                                            note=str(payload.get("note") or ""))
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if team_kb_model_broker is not None:
            team_kb_model_broker.wake_sync()
        logger.info("team kb review decided id=%s status=%s operator=%s", review_id, result["status"], request.state.operator)
        return result

    @app.get("/api/team-kb/backups")
    async def list_team_kb_backups() -> dict[str, Any]:
        if team_kb_model_broker is None:
            raise HTTPException(status_code=404, detail="team kb backup service unavailable")
        try:
            res = await team_kb_model_broker.run_task("kb_backups_list", {"commit_limit": 30}, timeout=20.0)
        except ConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        snapshots = res.get("snapshots") or []
        commits = res.get("commits") or []
        return {**res, "snapshots": snapshots, "commits": commits, "total": len(snapshots) + len(commits)}

    @app.post("/api/team-kb/backups")
    async def create_team_kb_backup(request: Request, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if team_kb_model_broker is None:
            raise HTTPException(status_code=404, detail="team kb backup service unavailable")
        note = str((payload or {}).get("note") or "").strip() or f"由 {request.state.operator} 手动创建"
        try:
            res = await team_kb_model_broker.run_task("kb_backup_create", {"note": note}, timeout=45.0)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("team kb manual backup created id=%s operator=%s", res.get("id"), request.state.operator)
        return res

    @app.post("/api/team-kb/backups/preview")
    async def preview_team_kb_restore(payload: dict[str, Any]) -> dict[str, Any]:
        if team_kb_model_broker is None:
            raise HTTPException(status_code=404, detail="team kb backup service unavailable")
        try:
            return await team_kb_model_broker.run_task(
                "kb_restore_preview",
                {"mode": str(payload.get("mode") or ""), "target": str(payload.get("target") or "")},
                timeout=20.0,
            )
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/team-kb/backups/restore")
    async def apply_team_kb_restore(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if team_kb_model_broker is None:
            raise HTTPException(status_code=404, detail="team kb backup service unavailable")
        mode = str(payload.get("mode") or "")
        target = str(payload.get("target") or "")
        try:
            res = await team_kb_model_broker.run_task(
                "kb_restore_apply",
                {"mode": mode, "target": target, "operator": request.state.operator},
                timeout=45.0,
            )
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.warning("team kb restored mode=%s target=%s operator=%s pre=%s", mode, target, request.state.operator, res.get("pre_restore_id"))
        return res

    @app.get("/api/team-kb/audit/latest")
    async def get_team_kb_audit_latest(status: str = "open", page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        if status not in AUDIT_ITEM_STATUSES:
            raise HTTPException(status_code=400, detail="unknown audit status")
        page, page_size = _paging(page, page_size)
        return team_kb_audit.latest_report(status=status, limit=page_size, offset=(page - 1) * page_size)

    @app.get("/api/team-kb/audit/export")
    async def export_team_kb_audit(
        status: Optional[str] = None,
        format: str = "csv",
        group: Optional[str] = None,
    ) -> Response:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        fmt = "md" if format == "md" else "csv"
        content, media_type, filename = team_kb_audit.export_report(status=status, fmt=fmt, group=group)
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/team-kb/audit/run-now")
    async def request_team_kb_audit_run(request: Request) -> dict[str, Any]:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        requested_at = team_kb_audit.request_run()
        logger.info("team kb audit requested operator=%s", request.state.operator)
        return {"requested_at": requested_at}

    @app.put("/api/team-kb/audit/notify-chats")
    async def set_team_kb_audit_notify_chats(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        try:
            chats = team_kb_audit.set_notify_chats(payload.get("chat_ids"))
        except AuditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("team kb audit notify_chats updated count=%s operator=%s", len(chats), request.state.operator)
        return {"notify_chats": chats}

    def _discover_cache_key(payload: dict[str, Any], endpoint: str = "") -> str:
        cid = str(payload.get("channel_id") or "").strip()
        if cid:
            return cid
        raw_url = str(endpoint or payload.get("base_url") or payload.get("endpoint") or "").strip().rstrip("/")
        return hashlib.sha256(raw_url.encode("utf-8")).hexdigest()[:12] if raw_url else ""

    @app.get("/api/team-kb/models")
    async def get_team_kb_models() -> dict[str, Any]:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        cfg = team_kb_audit.get_model_config()
        cfg["discovered_cache"] = store.get_discovered_models("wiki")
        return cfg

    @app.put("/api/team-kb/models")
    async def set_team_kb_models(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        try:
            target = payload["pools"] if "pools" in payload else payload.get("models")
            config = team_kb_audit.set_model_overrides(target, channel_concurrency=payload.get("channel_concurrency"))
        except AuditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if team_kb_model_broker is not None:
            new_channels = payload.get("new_channels")
            if isinstance(new_channels, dict) and new_channels:
                team_kb_model_broker.remember_channels(config["desired_version"], new_channels)
            team_kb_model_broker.wake_sync()
        config["discovered_cache"] = store.get_discovered_models("wiki")
        logger.info("team kb models updated count=%s desired_version=%s operator=%s",
                    len(config["models"]), config["desired_version"], request.state.operator)
        return config

    @app.post("/api/team-kb/models/discover")
    async def discover_team_kb_models(payload: dict[str, Any]) -> dict[str, Any]:
        if team_kb_model_broker is None:
            raise HTTPException(status_code=404, detail="team kb model discovery unavailable")
        try:
            res = await team_kb_model_broker.run_task("discover", payload)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        endpoint = str(res.get("endpoint") or "")
        ckey = _discover_cache_key(payload, endpoint)
        saved = store.save_discovered_models("wiki", ckey, endpoint=endpoint, models=res.get("models") or [])
        return {**res, "cache_key": ckey, "fetched_at": saved.get("fetched_at", 0), "probes": saved.get("probes", {})}

    @app.post("/api/team-kb/models/probe")
    async def probe_team_kb_models(payload: dict[str, Any]) -> dict[str, Any]:
        if team_kb_model_broker is None:
            raise HTTPException(status_code=404, detail="team kb model probing unavailable")
        try:
            res = await team_kb_model_broker.run_task("probe", payload)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ckey = _discover_cache_key(payload)
        probes = store.save_probe_results(
            "wiki", ckey, res.get("results") or [],
            endpoint=str(payload.get("base_url") or payload.get("endpoint") or ""),
        )
        return {**res, "cache_key": ckey, "probes": probes}

    @app.get("/api/gateway/models")
    async def get_gateway_models() -> dict[str, Any]:
        if gateway_ai is None:
            raise HTTPException(status_code=404, detail="gateway models unavailable")
        cfg = gateway_ai.get()
        cfg["discovered_cache"] = store.get_discovered_models("gateway")
        return cfg

    @app.post("/api/gateway/models/discover")
    async def discover_gateway_models_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
        if gateway_ai is None:
            raise HTTPException(status_code=404, detail="gateway models unavailable")
        try:
            res = await gateway_ai.discover(payload)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        endpoint = str(res.get("endpoint") or "")
        ckey = _discover_cache_key(payload, endpoint)
        saved = store.save_discovered_models("gateway", ckey, endpoint=endpoint, models=res.get("models") or [])
        return {**res, "cache_key": ckey, "fetched_at": saved.get("fetched_at", 0), "probes": saved.get("probes", {})}

    @app.post("/api/gateway/models/probe")
    async def probe_gateway_models_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
        if gateway_ai is None:
            raise HTTPException(status_code=404, detail="gateway models unavailable")
        try:
            res = await gateway_ai.probe(payload)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ckey = _discover_cache_key(payload)
        probes = store.save_probe_results(
            "gateway", ckey, res.get("results") or [],
            endpoint=str(payload.get("base_url") or payload.get("endpoint") or ""),
        )
        return {**res, "cache_key": ckey, "probes": probes}

    @app.put("/api/gateway/models")
    async def set_gateway_models(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if gateway_ai is None:
            raise HTTPException(status_code=404, detail="gateway models unavailable")
        try:
            updated = gateway_ai.update(payload)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated["discovered_cache"] = store.get_discovered_models("gateway")
        logger.info("gateway models updated routing=%s operator=%s",
                    updated.get("routing"), request.state.operator)
        return updated

    @app.post("/api/team-kb/audit/items/{item_id}/decision")
    async def decide_team_kb_audit_item(item_id: int, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        store_for_accept = qa_service.store if qa_service is not None else None
        try:
            result = team_kb_audit.decide_item(
                item_id,
                str(payload.get("action") or ""),
                qa_store=store_for_accept,
                answer_override=payload.get("answer"),
                operator=request.state.operator,
            )
        except AuditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("team kb audit item decided id=%s action=%s status=%s operator=%s",
                    item_id, payload.get("action"), result["status"], request.state.operator)
        return result

    if plan_store is not None:
        _add_plan_routes(app, plan_store)
    if threshold_store is not None:
        _add_threshold_routes(app, threshold_store, review_client)
    if route_store is not None and route_contracts is not None:
        _add_execution_route_routes(app, route_store, route_contracts)

    return app


def _add_execution_route_routes(app: FastAPI, routes: ExecutionRouteStore, contracts: Any) -> None:
    """Per capability × region: Muliu or Server Manager API (takes effect at the next Worker claim)."""

    @app.get("/api/routes")
    async def list_routes() -> dict[str, Any]:
        return {"items": routes.overview(contracts)}

    @app.put("/api/routes/{contract}")
    async def set_route(contract: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        try:
            item = routes.set_backend(
                contract, str(payload.get("region", "")), str(payload.get("backend", "")), operator=request.state.operator
            )
        except RouteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.warning("execution route changed contract=%s region=%s backend=%s operator=%s",
                       contract, item["region"], item["backend"], request.state.operator)
        return item

    @app.get("/api/routes/events")
    async def route_events(contract: Optional[str] = None, limit: int = 50) -> dict[str, Any]:
        return {"events": routes.list_events(contract, max(1, min(limit, 200)))}


def _add_threshold_routes(app: FastAPI, thresholds: ThresholdStore, review_client: Any | None) -> None:
    """Hotfix threshold registry: edits take effect on the next Feishu request (the Planner reads it live)."""

    @app.get("/api/thresholds")
    async def list_thresholds(state: Optional[str] = None) -> dict[str, Any]:
        items = thresholds.list_thresholds()
        if state:
            items = [item for item in items if item["state"] == state]
        return {"thresholds": items}

    @app.post("/api/thresholds")
    async def create_threshold(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        try:
            item = thresholds.create(payload, operator=request.state.operator)
        except ThresholdError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("threshold created key=%s operator=%s", item["key"], request.state.operator)
        return item

    @app.put("/api/thresholds/{key}")
    async def update_threshold(key: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        payload.pop("key", None)
        try:
            item = thresholds.update(key, payload, operator=request.state.operator)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="not found") from exc
        except ThresholdError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("threshold updated key=%s fields=%s operator=%s", key, sorted(payload), request.state.operator)
        return item

    @app.delete("/api/thresholds/{key}")
    async def delete_threshold(key: str, request: Request) -> dict[str, str]:
        try:
            deleted = thresholds.delete(key, operator=request.state.operator)
        except ThresholdError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="not found")
        logger.info("threshold deleted key=%s operator=%s", key, request.state.operator)
        return {"status": "deleted"}

    @app.get("/api/thresholds/events")
    async def threshold_events(key: Optional[str] = None, limit: int = 50) -> dict[str, Any]:
        return {"events": thresholds.list_events(key, max(1, min(limit, 200)))}

    @app.post("/api/thresholds/review")
    async def review(payload: dict[str, Any]) -> dict[str, Any]:
        if review_client is None:
            raise HTTPException(status_code=503, detail="AI 审核未配置")
        try:
            return await review_threshold(review_client, payload, thresholds.list_thresholds())
        except Exception as exc:  # noqa: BLE001 - advisory only; surface the reason on the page
            logger.warning("threshold review failed", exc_info=True)
            raise HTTPException(status_code=502, detail="AI 审核失败：{}".format(type(exc).__name__)) from exc


def _add_plan_routes(app: FastAPI, plans: PlanStore) -> None:
    """Server-backed project plan board. ``GET /api/plan`` is also the read API for AI assistants."""

    @app.get("/api/plan")
    async def get_plan(status: Optional[str] = None) -> dict[str, Any]:
        """``status=active,todo`` narrows ``steps`` (counts stay global) — e.g. an assistant's work queue."""
        plan = plans.get_plan()
        if status:
            wanted = {item.strip() for item in status.split(",") if item.strip()}
            plan["steps"] = [step for step in plan["steps"] if step["status"] in wanted]
        return plan

    @app.put("/api/plan/steps/{step_id}")
    async def update_step(step_id: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        try:
            step = plans.update_step(step_id, payload, operator=request.state.operator)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="not found") from exc
        except PlanError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("plan step updated id=%s fields=%s operator=%s", step_id, sorted(payload), request.state.operator)
        return step

    @app.post("/api/plan/steps")
    async def create_step(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        try:
            step = plans.create_step(payload, operator=request.state.operator)
        except PlanError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("plan step created id=%s operator=%s", step["id"], request.state.operator)
        return step

    @app.delete("/api/plan/steps/{step_id}")
    async def delete_step(step_id: str, request: Request) -> dict[str, str]:
        if not plans.delete_step(step_id, operator=request.state.operator):
            raise HTTPException(status_code=404, detail="not found")
        logger.info("plan step deleted id=%s operator=%s", step_id, request.state.operator)
        return {"status": "deleted"}

    @app.get("/api/plan/events")
    async def events(step_id: Optional[str] = None, limit: int = 50) -> dict[str, Any]:
        return {"events": plans.list_events(step_id, max(1, min(limit, 200)))}

    @app.post("/api/plan/migrate-local")
    async def migrate_local(payload: dict[str, Any], request: Request) -> dict[str, int]:
        overrides = payload.get("overrides") or {}
        notes = payload.get("notes") or {}
        if not isinstance(overrides, dict) or not isinstance(notes, dict):
            raise HTTPException(status_code=400, detail="invalid payload")
        try:
            return plans.migrate_local(overrides, notes, operator=request.state.operator)
        except PlanError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def _add_qa_routes(app: FastAPI, qa: QaService) -> None:
    """Q&A review: list, correct (AI re-answer), draft + confirm archive, archive library, doc fixes."""
    qa_store = qa.store

    def record_or_404(message_id: str) -> dict[str, Any]:
        record = qa_store.get_record(message_id)
        if record is None:
            raise HTTPException(status_code=404, detail="not found")
        record["revisions"] = qa_store.list_revisions(message_id)
        return record

    @app.get("/api/qa")
    async def list_qa(status: str = QA_PENDING, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if status not in QA_LIST_FILTERS:
            raise HTTPException(status_code=400, detail="unknown status")
        page, page_size = _paging(page, page_size)
        items, total = qa_store.list_records(status, limit=page_size, offset=(page - 1) * page_size)
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    @app.post("/api/qa/{message_id}/correct")
    async def correct(message_id: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        correction = payload.get("correction")
        if not isinstance(correction, str) or not correction.strip() or len(correction) > 2000:
            raise HTTPException(status_code=400, detail="纠正说明需为 1-2000 字")
        record = record_or_404(message_id)
        correctable = {QA_PENDING, QA_CORRECTING}
        if record.get("domain") == DOMAIN_TEAM_KB:
            correctable.add(QA_IMPORTED)
        if record["status"] not in correctable:
            raise HTTPException(status_code=409, detail="该问答当前状态不能纠正")
        corrections = [revision["correction"] for revision in record["revisions"]] + [correction.strip()]
        try:
            answer = await qa.reanswer(record, corrections)
        except Exception as exc:  # noqa: BLE001 - surface AI trouble to the reviewer
            logger.warning("qa reanswer failed message_id=%s error=%s", message_id, type(exc).__name__)
            raise HTTPException(status_code=502, detail="AI 重新回答失败：{}".format(type(exc).__name__)) from exc
        round_number = qa_store.add_revision(
            message_id, correction.strip(), answer.text,
            model=answer.model, elapsed_ms=answer.elapsed_ms, operator=request.state.operator,
        )
        logger.info("qa corrected message_id=%s round=%s operator=%s", message_id, round_number, request.state.operator)
        return {"round": round_number, "answer": answer.text, "model": answer.model, "elapsed_ms": answer.elapsed_ms}

    @app.post("/api/qa/{message_id}/draft")
    async def draft(message_id: str) -> dict[str, Any]:
        record = record_or_404(message_id)
        final_answer = record["revisions"][-1]["answer"] if record["revisions"] else record["answer"]
        try:
            return await qa.draft_archive(record, final_answer, corrected=bool(record["revisions"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("qa archive draft failed message_id=%s error=%s", message_id, type(exc).__name__)
            raise HTTPException(status_code=502, detail="AI 生成归档信息失败：{}".format(type(exc).__name__)) from exc

    @app.post("/api/qa/{message_id}/archive")
    async def archive(message_id: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        record = record_or_404(message_id)
        question = str(payload.get("canonical_question", "")).strip()
        answer = str(payload.get("answer", "")).strip()
        category = str(payload.get("category", "通用"))
        if not question or not answer or len(question) > 300 or len(answer) > 8000:
            raise HTTPException(status_code=400, detail="标准问法与答案不能为空")
        if category not in CATEGORIES:
            raise HTTPException(status_code=400, detail="unknown category")
        team_kb = record.get("domain") == DOMAIN_TEAM_KB
        archive_id = qa_store.add_archive(
            source_message_id=message_id,
            canonical_question=question,
            answer=answer,
            category=category,
            keywords=str(payload.get("keywords", ""))[:500],
            scripts=str(payload.get("scripts", ""))[:300],
            catalog_digest="" if team_kb else qa.catalog_digest(),
            operator=request.state.operator,
            domain=DOMAIN_TEAM_KB if team_kb else DOMAIN_SCRIPT,
        )
        cited = set(record.get("sources", {}).get("docs", []))
        fixes = 0
        for fix in payload.get("doc_fixes") or []:
            if not isinstance(fix, dict):
                continue
            path, original = str(fix.get("doc_path", "")), str(fix.get("original_excerpt", ""))
            doc = qa._doc_file(path) if path in cited else None
            if not doc or not original or doc.read_text(encoding="utf-8", errors="replace").count(original) != 1:
                continue
            qa_store.add_doc_fix(archive_id, path, original, str(fix.get("proposed_excerpt", "")),
                                 str(fix.get("reason", ""))[:300])
            fixes += 1
        qa_store.set_record_status(message_id, QA_ARCHIVED)
        logger.info("qa archived message_id=%s archive=%s fixes=%s operator=%s",
                    message_id, archive_id, fixes, request.state.operator)
        return {"archive_id": archive_id, "doc_fixes": fixes}

    @app.post("/api/qa/{message_id}/feedback")
    async def mark_feedback(message_id: str, payload: dict[str, Any], request: Request) -> dict[str, str]:
        """The reviewer marks / clears 「不满意」 on the page (same field as the Feishu 👎 button)."""
        vote = str(payload.get("vote", ""))
        if vote not in {"down", ""}:
            raise HTTPException(status_code=400, detail="vote 只能是 down 或空")
        record_or_404(message_id)
        qa_store.set_feedback(message_id, vote, user_id="admin", user_name=request.state.operator)
        if vote == "down":
            qa_store.promote_team_kb_feedback(message_id, "down", operator=request.state.operator)
        return {"feedback": vote}

    @app.post("/api/qa/{message_id}/dismiss")
    async def dismiss(message_id: str, request: Request, payload: Optional[dict[str, Any]] = None) -> dict[str, str]:
        """不归档; with ``{"correct": true}`` it is 「回答正确，不归档」 and also records a 👍."""
        record_or_404(message_id)
        if (payload or {}).get("correct"):
            qa_store.set_feedback(message_id, "up", user_id="admin", user_name=request.state.operator)
        qa_store.set_record_status(message_id, QA_DISMISSED)
        return {"status": QA_DISMISSED}

    @app.get("/api/qa/export")
    async def export_qa(status: str = QA_UNSATISFIED) -> Response:
        """「不满意」 (or another list) as .xlsx for the askers to fill in 「正确回答」."""
        if status not in QA_LIST_FILTERS:
            raise HTTPException(status_code=400, detail="unknown status")
        items, _ = qa_store.list_records(status, limit=qa_excel.MAX_ROWS, offset=0)
        try:
            data = qa_excel.export_records(items)
        except qa_excel.QaExcelError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        name = "不满意问答-{}.xlsx".format(time.strftime("%Y%m%d"))
        return Response(
            data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=qa.xlsx; filename*=UTF-8''{}".format(quote(name)),
                     "Cache-Control": "no-store"},
        )

    @app.post("/api/qa/import")
    async def import_qa(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        """Filled-in workbook (base64) → each 正确回答 becomes a 「待确认」 revision on its record."""
        try:
            data = base64.b64decode(str(payload.get("content") or ""), validate=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="文件内容读取失败") from exc
        if not data or len(data) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="文件为空或超过 10 MB")
        try:
            filled, problems = qa_excel.parse_import(data)
        except qa_excel.QaExcelError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        imported = 0
        for row in filled:
            record = qa_store.get_record(row["message_id"])
            if record is None:
                problems.append("第 {} 行编号不存在".format(row["row"]))
                continue
            if record["status"] in {QA_ARCHIVED, QA_DISMISSED}:
                problems.append("第 {} 行已处理（{}），跳过".format(row["row"], "已归档" if record["status"] == QA_ARCHIVED else "不归档"))
                continue
            qa_store.import_answer(row["message_id"], row["answer"], filler=row["filler"], operator=request.state.operator)
            imported += 1
        logger.info("qa excel imported=%s problems=%s operator=%s", imported, len(problems), request.state.operator)
        return {"imported": imported, "problems": problems[:50]}

    @app.post("/api/qa/archive-imported")
    async def archive_imported(request: Request) -> dict[str, int]:
        """「全部归档」 for 待确认: archive each filled answer as is (标准问法 = the question; no AI draft)."""
        items, _ = qa_store.list_records(QA_IMPORTED, limit=qa_excel.MAX_ROWS, offset=0)
        archived = 0
        for record in items:
            team_kb = record.get("domain") == DOMAIN_TEAM_KB
            features = ", ".join(s.get("title", "") for s in record.get("sources", {}).get("team_kb", []) if s.get("title"))
            qa_store.add_archive(
                source_message_id=record["message_id"],
                canonical_question=record["question"][:300],
                answer=record["revisions"][-1]["answer"] if record["revisions"] else record["answer"],
                category=TEAM_KB_CATEGORY if team_kb else "通用",
                keywords="",
                scripts=features[:300] if team_kb else "",
                catalog_digest="" if team_kb else qa.catalog_digest(),
                operator=request.state.operator,
                domain=DOMAIN_TEAM_KB if team_kb else DOMAIN_SCRIPT,
            )
            qa_store.set_record_status(record["message_id"], QA_ARCHIVED)
            archived += 1
        logger.info("qa imported answers archived=%s operator=%s", archived, request.state.operator)
        return {"archived": archived}

    @app.post("/api/qa/{message_id}/restore")
    async def restore(message_id: str) -> dict[str, str]:
        record_or_404(message_id)
        qa_store.set_record_status(message_id, QA_PENDING)
        return {"status": QA_PENDING}

    @app.delete("/api/qa/{message_id}")
    async def delete_qa_record(message_id: str, request: Request) -> dict[str, str]:
        if not qa_store.delete_record(message_id):
            raise HTTPException(status_code=404, detail="not found")
        logger.info("qa record deleted message_id=%s operator=%s", message_id, request.state.operator)
        return {"status": "deleted"}

    @app.get("/api/qa-archive")
    async def list_archive(status: str = ARCHIVE_ACTIVE, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if status not in ARCHIVE_STATUSES:
            raise HTTPException(status_code=400, detail="unknown status")
        page, page_size = _paging(page, page_size)
        items, total = qa_store.list_archive(status, limit=page_size, offset=(page - 1) * page_size)
        digest = qa.catalog_digest()
        for item in items:
            item["stale"] = bool(digest and item.get("catalog_digest") and item["catalog_digest"] != digest)
        qa_store.annotate_team_kb_stale(items)  # team-kb: a referenced feature was uploaded again
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    @app.put("/api/qa-archive/{archive_id}")
    async def edit_archive(archive_id: int, payload: dict[str, Any], request: Request) -> dict[str, str]:
        try:
            changed = qa_store.update_archive(archive_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not changed:
            raise HTTPException(status_code=404, detail="not found")
        logger.info("qa archive edited id=%s fields=%s operator=%s", archive_id, sorted(payload), request.state.operator)
        return {"status": "ok"}

    @app.delete("/api/qa-archive/{archive_id}")
    async def delete_archive(archive_id: int, request: Request) -> dict[str, str]:
        if not qa_store.delete_archive(archive_id):
            raise HTTPException(status_code=404, detail="not found")
        logger.info("qa archive deleted id=%s operator=%s", archive_id, request.state.operator)
        return {"status": "deleted"}

    @app.get("/api/doc-fixes")
    async def list_doc_fixes(status: str = FIX_PENDING, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        if status not in FIX_STATUSES:
            raise HTTPException(status_code=400, detail="unknown status")
        page, page_size = _paging(page, page_size)
        items, total = qa_store.list_doc_fixes(status, limit=page_size, offset=(page - 1) * page_size)
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    @app.put("/api/doc-fixes/{suggestion_id}")
    async def edit_doc_fix(suggestion_id: int, payload: dict[str, Any], request: Request) -> dict[str, str]:
        status = payload.get("status")
        proposed = payload.get("proposed_excerpt")
        if status is not None and status not in {FIX_PENDING, FIX_ACCEPTED, FIX_IGNORED}:
            raise HTTPException(status_code=400, detail="已回写状态只能由回写工具设置")
        if proposed is not None and (not isinstance(proposed, str) or len(proposed) > 8000):
            raise HTTPException(status_code=400, detail="invalid proposed_excerpt")
        if not qa_store.update_doc_fix(suggestion_id, status=status, proposed_excerpt=proposed):
            raise HTTPException(status_code=404, detail="not found")
        logger.info("doc fix updated id=%s status=%s operator=%s", suggestion_id, status, request.state.operator)
        return {"status": "ok"}


def _paging(page: int, page_size: int) -> tuple[int, int]:
    return max(1, page), max(1, min(page_size, 100))


def _request_host(request: Request) -> str:
    raw = request.headers.get("host") or ""
    if raw.startswith("["):
        return raw.split("]", 1)[0] + "]"
    return raw.rsplit(":", 1)[0]


class AdminServer:
    """Run the review app on 127.0.0.1 in a daemon thread (no signal handlers)."""

    def __init__(self, app: FastAPI, *, port: int) -> None:
        import uvicorn

        # log_config/log_level=None: never reconfigure the process-wide uvicorn loggers.
        # Doing so once silenced the main server's INFO logs ("Application startup complete").
        self._server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=ADMIN_HOST,
                port=port,
                lifespan="off",
                log_config=None,
                log_level=None,
                access_log=False,
            )
        )
        self._thread: threading.Thread | None = None
        self.port = port

    def start(self) -> None:
        self._thread = threading.Thread(target=self._server.run, name="admin-server", daemon=True)
        self._thread.start()
        logger.info("template review page listening on %s:%s", ADMIN_HOST, self.port)

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)


_INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>执行结果审批台</title>
<style>
  :root {
    --paper: #f3f5f7;
    --panel: #ffffff;
    --ink: #1f2a36;
    --ink-2: #4b5866;
    --ink-3: #7a8693;
    --line: #dfe4e9;
    --accent: #2f5d8a;
    --accent-soft: #e8eff6;
    --ok: #2e7d4f;
    --bad: #b8322a;
    --unknown: #a86a12;
    --verdict: #c2620e;
    --radius: 6px;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  html, body { margin: 0; }
  body {
    background: var(--paper);
    color: var(--ink);
    font: 14px/1.6 "PingFang SC", "Microsoft YaHei", "Hiragino Sans GB", "Noto Sans CJK SC", system-ui, sans-serif;
    font-variant-numeric: tabular-nums;
  }
  button, input, textarea { font: inherit; color: inherit; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

  /* ---------- header ---------- */
  .masthead { background: var(--panel); border-bottom: 1px solid var(--line); }
  .masthead-inner {
    max-width: 1240px; margin: 0 auto; padding: 18px 28px 0;
    display: grid; grid-template-columns: 1fr auto; gap: 8px 32px; align-items: start;
  }
  .masthead h1 { font-size: 20px; font-weight: 650; margin: 0; letter-spacing: .02em; }
  .plan-link { margin-left: 12px; font-size: 13px; font-weight: 500; color: var(--accent); text-decoration: none;
    border: 1px solid var(--line); border-radius: var(--radius); padding: 3px 10px; vertical-align: 3px; }
  .plan-link:hover { border-color: var(--accent); }
  .masthead .lede { margin: 2px 0 0; color: var(--ink-2); font-size: 13px; max-width: 62ch; }
  nav.tabs { grid-column: 1 / -1; display: flex; gap: 4px; margin-top: 10px; }
  nav.tabs a {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 9px 14px 10px; color: var(--ink-2); text-decoration: none;
    border-bottom: 3px solid transparent; font-weight: 500;
  }
  nav.tabs a[aria-current="page"] { color: var(--ink); border-bottom-color: var(--accent); }
  nav.tabs a:hover { color: var(--ink); }
  .count {
    min-width: 22px; padding: 0 7px; border-radius: 11px; font-size: 12px; line-height: 20px; text-align: center;
    background: var(--paper); color: var(--ink-2);
  }
  nav.tabs a[aria-current="page"] .count { background: var(--accent-soft); color: var(--accent); }

  /* mode switch: a setting, so it lives apart from navigation */
  fieldset.mode { border: 0; margin: 0; padding: 0; min-width: 0; }
  fieldset.mode legend { font-size: 12px; color: var(--ink-3); padding: 0; margin-bottom: 6px; }
  .segmented { display: inline-flex; border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
  .segmented label { position: relative; cursor: pointer; }
  .segmented input { position: absolute; opacity: 0; inset: 0; margin: 0; cursor: pointer; }
  .segmented span { display: block; padding: 6px 14px; font-size: 13px; color: var(--ink-2); background: var(--panel); }
  .segmented label + label span { border-left: 1px solid var(--line); }
  .segmented input:checked + span { background: var(--accent); color: #fff; }
  .segmented input:focus-visible + span { outline: 2px solid var(--accent); outline-offset: -2px; }
  .mode-hint { margin: 6px 0 0; font-size: 12px; color: var(--ink-3); max-width: 46ch; }

  /* ---------- main ---------- */
  main { max-width: 1240px; margin: 0 auto; padding: 20px 28px 48px; }
  .toolbar {
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px 16px;
    margin-bottom: 14px;
  }
  .toolbar .summary { font-weight: 600; margin-right: 8px; }
  .toolbar .spacer { flex: 1; }
  .stamp { color: var(--ink-3); font-size: 12px; }
  .btn {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 12px; border-radius: var(--radius); border: 1px solid var(--line);
    background: var(--panel); cursor: pointer; font-size: 13px;
  }
  .btn:hover:not(:disabled) { border-color: var(--ink-3); }
  .btn:disabled { opacity: .45; cursor: not-allowed; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn.danger { color: var(--bad); }
  .btn.danger:hover:not(:disabled) { border-color: var(--bad); }
  .check { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; color: var(--ink-2); font-size: 13px; }

  /* ---------- templates ---------- */
  .tpl {
    background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 16px 18px; margin-bottom: 12px;
  }
  .tpl[data-selected="true"] { border-color: var(--accent); box-shadow: inset 3px 0 0 var(--accent); }
  .tpl-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 18px; }
  .tpl-head .script { font-size: 15px; font-weight: 650; }
  .tag { font-size: 12px; padding: 1px 8px; border-radius: 4px; background: var(--paper); color: var(--ink-2); }
  dl.facts { display: flex; flex-wrap: wrap; gap: 4px 20px; margin: 0; font-size: 12px; color: var(--ink-3); }
  dl.facts div { display: flex; gap: 6px; }
  dl.facts dt { margin: 0; }
  dl.facts dd { margin: 0; color: var(--ink-2); }
  .round-timings { color: var(--ink-3); font-size: 12px; cursor: help; }
  .reason { margin: 10px 0 6px; font-size: 13px; color: var(--ink-2); }
  pre.lines {
    margin: 0 0 12px; padding: 10px 12px; background: #f6f8fa; border-radius: 4px; border-left: 3px solid var(--line);
    font: 12px/1.6 Consolas, "Cascadia Mono", "Sarasa Mono SC", monospace; white-space: pre-wrap; word-break: break-all;
  }
  .field-label { display: flex; justify-content: space-between; font-size: 12px; color: var(--ink-3); margin-bottom: 4px; }
  .dirty { color: var(--verdict); }
  textarea.diagnosis {
    width: 100%; min-height: 96px; resize: vertical; padding: 8px 10px;
    border: 1px solid var(--line); border-radius: 4px; background: #fff; line-height: 1.65;
  }
  textarea.diagnosis[data-dirty="true"] { border-color: var(--verdict); }
  .tpl-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 16px; margin-top: 12px; }
  .verdict { display: flex; align-items: center; gap: 10px; font-size: 13px; color: var(--ink-2); }
  .verdict .segmented span { padding: 4px 12px; font-size: 12px; }
  .verdict .segmented input[value="warning"]:checked + span { background: var(--verdict); }
  .verdict-note { font-size: 12px; color: var(--ink-3); }
  .tpl-foot .actions { margin-left: auto; display: flex; gap: 8px; }
  details.more { margin-top: 12px; border-top: 1px dashed var(--line); padding-top: 10px; }
  details.more summary { cursor: pointer; color: var(--accent); font-size: 13px; }
  details.more h4 { margin: 10px 0 4px; font-size: 12px; color: var(--ink-3); font-weight: 500; }
  .sample { margin-bottom: 10px; }
  .sample .meta { font-size: 12px; color: var(--ink-3); margin-bottom: 4px; }

  /* ---------- executions ---------- */
  .table-wrap { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); overflow-x: auto; }
  table.exec { width: 100%; border-collapse: collapse; min-width: 880px; }
  table.exec th {
    text-align: left; font-weight: 500; font-size: 12px; color: var(--ink-3);
    padding: 10px 12px; border-bottom: 1px solid var(--line); white-space: nowrap;
  }
  table.exec td { padding: 11px 12px; border-bottom: 1px solid var(--line); vertical-align: top; font-size: 13px; }
  table.exec tr.row { cursor: pointer; }
  table.exec tr.row:hover td { background: #fafbfc; }
  /* the one signature element: a thin terminal-state signal bar per run */
  tr.row { --signal: var(--line); }
  tr.row[data-state="done"] { --signal: var(--ok); }
  tr.row[data-state="failed"] { --signal: var(--bad); }
  tr.row[data-state="submitted_result_unknown"] { --signal: var(--unknown); }
  tr.row[data-source="verified_warning"] { --signal: var(--verdict); }
  tr.row td:first-child, table.exec th:first-child { padding-left: 18px; }
  tr.row td:first-child { box-shadow: inset 4px 0 0 var(--signal); }
  tr.detail td { box-shadow: inset 4px 0 0 var(--line); }
  .state { font-weight: 600; white-space: nowrap; }
  .state.done { color: var(--ok); }
  .state.failed { color: var(--bad); }
  .state.submitted_result_unknown { color: var(--unknown); }
  .sub { display: block; color: var(--ink-3); font-size: 12px; }
  .request { max-width: 40ch; }
  .when { white-space: nowrap; color: var(--ink-2); }
  tr.detail td { background: #fafbfc; padding: 0 12px 14px 18px; }
  tr.detail h4 { margin: 12px 0 4px; font-size: 12px; color: var(--ink-3); font-weight: 500; }
  .chev { color: var(--ink-3); font-size: 12px; white-space: nowrap; }

  /* ---------- pager / states ---------- */
  .pager { display: flex; align-items: center; justify-content: center; gap: 14px; margin-top: 16px; color: var(--ink-2); font-size: 13px; }
  .state-box {
    background: var(--panel); border: 1px dashed var(--line); border-radius: var(--radius);
    padding: 40px 24px; text-align: center; color: var(--ink-2);
  }
  .state-box p { margin: 0 0 4px; }
  .state-box .hint { color: var(--ink-3); font-size: 13px; }
  .state-box.error { border-style: solid; border-color: #efc6c2; }
  /* ---------- filters / Q&A / doc fixes ---------- */
  .filters { display: flex; flex-wrap: wrap; gap: 6px; margin: -4px 0 14px; }
  .chip {
    padding: 4px 12px; border-radius: 14px; border: 1px solid var(--line); background: var(--panel);
    color: var(--ink-2); font-size: 13px; cursor: pointer;
  }
  .chip[aria-pressed="true"] { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
  .qa-question { font-size: 15px; font-weight: 600; margin: 8px 0 6px; }
  .label { font-size: 12px; color: var(--ink-3); margin: 10px 0 4px; }
  .prose {
    white-space: pre-wrap; word-break: break-word; line-height: 1.7; font-size: 13px;
    background: #f8fafb; border-radius: 4px; padding: 10px 12px; max-height: 360px; overflow: auto;
  }
  .rev { border-left: 3px solid var(--verdict); padding-left: 12px; margin-top: 12px; }
  .rev blockquote { margin: 0; padding: 6px 10px; background: #fff7ed; border-radius: 4px; font-size: 13px; white-space: pre-wrap; }
  .sources { font-size: 12px; color: var(--ink-3); margin-top: 6px; }
  .badge { font-size: 12px; padding: 1px 8px; border-radius: 4px; }
  .badge.ok { background: #e8f5ee; color: var(--ok); }
  .badge.warn { background: #fff4e5; color: var(--verdict); }
  .form-grid { display: grid; grid-template-columns: 110px 1fr; gap: 8px 12px; align-items: center; margin-top: 10px; }
  .form-grid label { font-size: 12px; color: var(--ink-3); }
  .form-grid input, .form-grid select, .panel-box textarea, .form-grid textarea {
    width: 100%; padding: 6px 8px; border: 1px solid var(--line); border-radius: 4px; background: #fff;
  }
  .form-grid textarea, .panel-box textarea { min-height: 90px; resize: vertical; line-height: 1.6; }
  .panel-box { margin-top: 12px; padding: 12px 14px; border: 1px dashed var(--line); border-radius: var(--radius); background: #fcfcfd; }
  .panel-box .actions { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
  .diff-old { background: #fdecea; border-left: 3px solid var(--bad); }
  .diff-new { background: #e8f5ee; border-left: 3px solid var(--ok); }
  .fix-item { margin-top: 10px; }
  textarea.fix-proposed, textarea.fix-new, textarea.correction {
    width: 100%; min-height: 90px; resize: vertical; padding: 8px 10px; border: 1px solid var(--line); border-radius: 4px; background: #fff; line-height: 1.6;
  }
  .fix-item .fix-head { display: flex; gap: 8px; align-items: center; font-size: 13px; }
  .row-actions { display: flex; gap: 8px; margin-top: 12px; flex-wrap: wrap; }
  .toast {
    position: fixed; right: 24px; bottom: 24px; max-width: 360px;
    background: var(--ink); color: #fff; padding: 10px 14px; border-radius: var(--radius); font-size: 13px;
    opacity: 0; transform: translateY(6px); transition: opacity .18s, transform .18s; pointer-events: none;
  }
  .toast.show { opacity: 1; transform: none; }
  .toast.error { background: var(--bad); }
  @media (prefers-reduced-motion: reduce) { .toast { transition: none; } }
  @media (max-width: 760px) {
    .masthead-inner { grid-template-columns: 1fr; padding: 14px 16px 0; }
    main { padding: 16px; }
    .tpl-foot .actions { margin-left: 0; }
  }
</style>
</head>
<body>
<header class="masthead">
  <div class="masthead-inner">
    <div>
      <h1>执行结果审批台 <a class="plan-link" href="/plan" target="_blank" rel="noopener">项目计划</a><a class="plan-link" href="/thresholds" target="_blank" rel="noopener">热更阈值</a><a class="plan-link" href="/routes" target="_blank" rel="noopener">执行路线</a><!-- OPS_CONFIG_LINK --></h1>
      <p class="lede">失败经 AI 分析后会收进「待审核」。通过的模板会被同类错误直接复用，不再调用 AI；改错了可以退回或删除。</p>
      <div id="routing-control" hidden>
        <p>
          <span id="routing-status" aria-live="polite"></span>
          <button type="button" class="btn" id="routing-toggle" disabled></button>
        </p>
        <details>
          <summary>编辑群线路</summary>
          <p class="mode-hint">Wiki 问答群每行填写 <code>oc_xxx 组名</code>，群 ID 与组名用空格分隔。填写组名时优先查该组，省略组名时全库检索，该群的巡检与点踩归入「未分组」。运维群每行填写一个飞书群 ID。按群分流时，Wiki 群直接查 Wiki，运维群和未配置的群保留原 AI 规划。</p>
          <form id="routing-groups">
            <p><label>Wiki 问答群<br><textarea name="wiki" rows="2" cols="43" spellcheck="false"></textarea></label></p>
            <p><label>服务器运维群<br><textarea name="operations" rows="2" cols="43" spellcheck="false"></textarea></label></p>
            <button type="submit" class="btn">保存群线路</button>
          </form>
        </details>
      </div>
      <div id="audit-notify-control" hidden style="margin-top:8px">
        <details>
          <summary>夜间巡检推送群</summary>
          <p class="mode-hint">每行一个飞书群 ID。每晚 20:00 巡检发现知识库缺失或自动补卡时，向以下群发送日报卡片。</p>
          <form id="audit-notify-form">
            <p><label>日报推送群<br><textarea name="chat_ids" rows="2" cols="43" spellcheck="false"></textarea></label></p>
            <button type="submit" class="btn">保存推送群</button>
          </form>
        </details>
      </div>
      <div id="wiki-models-control" hidden style="margin-top:8px">
        <details>
          <summary>全站模型配置 <span class="hint" id="wiki-models-badge"></span></summary>
          <div style="display:grid;gap:12px;margin-top:10px;border-top:1px solid var(--line);padding-top:10px">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
              <div class="segmented" id="models-scope-tabs" role="tablist">
                <label><input type="radio" name="models-scope" value="wiki" checked><span>Wiki 内网模型</span></label>
                <label><input type="radio" name="models-scope" value="gateway"><span>Gateway 公网入口</span></label>
              </div>
              <span class="hint" id="models-exec-hint"></span>
            </div>

            <div id="models-discover-box" style="padding:10px;background:var(--paper);border:1px solid var(--line);border-radius:var(--radius);display:grid;gap:8px">
              <div style="font-weight:600;font-size:13px">1. 从 API 链接拉取全部模型端点</div>
              <div id="models-channels-row" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12px"></div>
              <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:end;font-size:12px">
                <label style="flex:2 1 220px;display:grid;gap:3px">API 链接 (Base URL)
                  <input id="md-url" type="text" placeholder="https://host/v1" spellcheck="false" style="width:100%;padding:5px 8px;border:1px solid var(--line);border-radius:4px;background:#fff;font-family:monospace;font-size:12px">
                </label>
                <label style="flex:1.5 1 180px;display:grid;gap:3px">API Key（已存渠道留空复用原密钥）
                  <input id="md-key" type="password" placeholder="留空复用，或填新 sk-..." autocomplete="off" style="width:100%;padding:5px 8px;border:1px solid var(--line);border-radius:4px;background:#fff;font-family:monospace;font-size:12px">
                </label>
                <label id="md-concurrency-wrap" style="width:120px;display:grid;gap:3px">渠道并发上限
                  <input id="md-concurrency" type="number" min="1" max="128" placeholder="不限" style="width:100%;padding:5px 8px;border:1px solid var(--line);border-radius:4px;background:#fff;font-size:12px">
                </label>
                <button type="button" id="md-fetch" class="btn primary">拉取模型列表</button>
                <button type="button" id="md-probe" class="btn">测试已选模型</button>
              </div>
              <div id="md-status" class="hint" style="font-size:12px"></div>
              <div id="md-results-wrap" hidden style="border-top:1px dashed var(--line);padding-top:8px;display:grid;gap:8px">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:12px">
                  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                    <strong id="md-count"></strong>
                    <input id="md-filter" type="text" placeholder="筛选模型名…" style="padding:4px 8px;border:1px solid var(--line);border-radius:4px;background:#fff;font-size:12px;width:180px">
                  </div>
                  <div id="md-add-targets" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap"></div>
                </div>
                <div id="md-list" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:6px;max-height:220px;overflow-y:auto;padding-right:2px"></div>
              </div>
            </div>

            <form id="gateway-models-form" hidden style="border-top:1px solid var(--line);padding-top:10px">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
                <div style="font-weight:600;font-size:13px">2. Gateway 入口模型（对话 / AI 规划 / 结果解读）</div>
                <button type="submit" class="btn primary">保存 Gateway 模型</button>
              </div>
              <p class="mode-hint">修改后直接写入 config.json 并实时热生效，无需重启服务；密钥保留在服务端。</p>
              <div id="gateway-models-body" style="display:grid;gap:8px;margin:8px 0"></div>
            </form>

            <form id="wiki-models-form" hidden style="border-top:1px solid var(--line);padding-top:10px">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
                <div style="font-weight:600;font-size:13px">2. Wiki 内网模型（知识库问答 / 查证子代理 / 夜间巡检）</div>
                <button type="submit" class="btn primary">保存 Wiki 模型</button>
              </div>
              <p class="mode-hint">按优先级从高到低调用（子代理按负载轮询），主模型卡顿 25 秒自动顺延。密钥保留在内网，保存后快速同步生效。</p>
              <div id="wiki-channel-limits" style="padding:8px 10px;background:var(--paper);border-radius:6px;display:grid;gap:6px;margin:8px 0"></div>
              <div id="wiki-models-list" style="display:grid;gap:8px;margin:8px 0"></div>
              <div id="wiki-embedding-note" class="hint" hidden></div>
            </form>
          </div>
        </details>
      </div>
    </div>
    <fieldset class="mode" id="mode" disabled>
      <legend>查询类操作成功后</legend>
      <div class="segmented" role="radiogroup">
        <label><input type="radio" name="mode" value="ai"><span>AI 解读日志</span></label>
        <label><input type="radio" name="mode" value="template"><span>只发程序结果</span></label>
      </div>
      <p class="mode-hint" id="mode-hint"></p>
    </fieldset>
    <nav class="tabs" aria-label="页面">
      <a href="#tab=candidate" data-tab="candidate">待审核 <span class="count" id="n-candidate">–</span></a>
      <a href="#tab=verified" data-tab="verified">可用模板 <span class="count" id="n-verified">–</span></a>
      <a href="#tab=executions" data-tab="executions">最近执行</a>
      <a href="#tab=qa" data-tab="qa">问答 <span class="count" id="n-qa">–</span></a>
      <a href="#tab=docfix" data-tab="docfix">文档修正 <span class="count" id="n-docfix">–</span></a>
      <a href="#tab=teamkb" data-tab="teamkb">知识库审核 <span class="count" id="n-teamkb">–</span></a>
      <a href="#tab=audit" data-tab="audit">夜间巡检 <span class="count" id="n-audit">–</span></a>
      <a href="#tab=kbbackup" data-tab="kbbackup">备份还原</a>
    </nav>
  </div>
</header>

<main>
  <div class="toolbar">
    <span class="summary" id="summary"></span>
    <label class="check" id="select-all-wrap"><input type="checkbox" id="select-all"> 全选本页</label>
    <button class="btn primary" id="batch-approve" disabled>通过所选</button>
    <button class="btn" id="batch-revert" disabled>退回所选</button>
    <button class="btn danger" id="batch-delete" disabled>删除所选</button>
    <span class="spacer"></span>
    <span class="stamp" id="stamp"></span>
    <button class="btn" id="refresh" title="重新加载当前列表">刷新</button>
  </div>
  <div class="filters" id="filters" hidden></div>
  <div id="content" aria-live="polite"></div>
  <div class="pager" id="pager" hidden>
    <button class="btn" id="prev">上一页</button>
    <span id="page-info"></span>
    <button class="btn" id="next">下一页</button>
  </div>
</main>
<div class="toast" id="toast" role="status"></div>

<script>
const PAGE_SIZE = 20;
const STATUS = { done: "执行完成", failed: "执行失败", submitted_result_unknown: "结果未核验" };
const SOURCE = {
  template: "程序模板", ai_pending: "AI 分析中", ai_read: "AI 解读", ai_new: "AI 新分析",
  candidate_template: "复用待审核模板", verified_template: "复用可用模板",
  verified_warning: "复用可用模板（判定状态存疑）",
};
const MODE_HINT = {
  ai: "先发程序结果卡，AI 在后台读日志后更新同一张卡片。",
  template: "只发程序结果卡，不调用 AI；查询结论需自己看日志判断。",
};
const EMPTY = {
  candidate: ["没有待审核的模板。", "新的失败经 AI 分析后会自动出现在这里。"],
  verified: ["还没有可用模板。", "在「待审核」里通过的模板会出现在这里。"],
  executions: ["还没有执行记录。", "在飞书群里执行一次操作后，这里会出现记录。"],
  "qa:pending": ["没有待评审的问答。", "组员问脚本、能力相关的问题，或问组内知识库（游戏功能、测试用例）后，回答会出现在这里。"],
  "qa:correcting": ["没有纠正中的问答。", "在「待评审」里标记回答错误后会进入这里。"],
  "qa:archive": ["归档库还是空的。", "评审确认或纠正后的问答会归档到这里，之后类似问题会参考它们回答。"],
  "qa:retired": ["没有已下线的归档。", "下线的归档不再参与回答，可以随时恢复。"],
  "qa:dismissed": ["没有标记为不归档的问答。", ""],
  "qa:reused": ["还没有直接复用归档答案的问答。", "提问与归档的标准问法完全相同时，会直接回复归档答案。"],
  "qa:imported": ["没有待确认的回答。", "在「不满意」导出 Excel，请提问人填写「正确回答」后导入，填好的回答会出现在这里。"],
  "qa:unsatisfied": ["没有不满意的问答。", "在飞书回答卡片上点「👎 没答对」，或在这里点「标记不满意」的问答会出现在这里，纠正并归档后移出。"],
  "docfix:pending": ["没有待处理的文档修正建议。", "纠正过的问答归档时，会为它引用过的资料生成修改建议。"],
  "docfix:accepted": ["没有已采纳、待回写的建议。", "采纳的建议由开发机回写到仓库，见下方说明。"],
  "docfix:applied": ["还没有已回写的建议。", ""],
  "docfix:ignored": ["没有已忽略的建议。", ""],
  "teamkb:pending": ["没有待审核的上传。", "组内知识库所有新上传和更新都会先进入待审核区，通过后才真正放行入库。"],
  "teamkb:approved": ["还没有通过的上传。", ""],
  "teamkb:rejected": ["还没有拒绝的上传。", ""],
  "kbbackup:snapshots": ["还没有快照记录。", "每天凌晨 03:00 会自动创建完整快照，也可点击上方按钮立即备份。"],
  "kbbackup:commits": ["暂无原文库上传提交记录。", ""],
  "audit:open": ["没有待处理的夜间巡检缺口。", "每天 20:00 会自动扫描当日超时失败和 👎 问答；也可点上方「立即巡检」触发。"],
  "audit:reviewing": ["没有待审核的巡检补充文档。", "组员在内网确认页上传补充文档后，条目会暂时停在这里等待放行。"],
  "audit:resolved": ["还没有已处理的巡检项。", ""],
  "audit:dismissed": ["没有已忽略的巡检项。", ""],
};
const QA_FILTERS = [["pending", "待评审"], ["unsatisfied", "不满意"], ["imported", "待确认"], ["correcting", "纠正中"], ["archive", "归档库"], ["retired", "已下线"], ["dismissed", "不归档"], ["reused", "直接复用"]];
const FIX_FILTERS = [["pending", "待处理"], ["accepted", "已采纳"], ["applied", "已回写"], ["ignored", "已忽略"]];
const KB_FILTERS = [["pending", "待审核"], ["approved", "已通过"], ["rejected", "已拒绝"]];
const KB_BACKUP_FILTERS = [["snapshots", "每日与应急快照"], ["commits", "单次上传撤回"]];
const AUDIT_FILTERS = [["open", "待处理"], ["reviewing", "待审核"], ["resolved", "已处理"], ["dismissed", "已忽略"]];
const CATEGORIES = ["开服", "关服", "清档", "合服", "热更", "配置", "查询", "通用", "知识库"];
const TABS = ["candidate", "verified", "executions", "qa", "docfix", "teamkb", "audit", "kbbackup"];
const DEFAULT_FILTER = { qa: "pending", docfix: "pending", teamkb: "pending", audit: "open", kbbackup: "snapshots" };
const filtersFor = (tab) => tab === "qa" ? QA_FILTERS : tab === "docfix" ? FIX_FILTERS : tab === "teamkb" ? KB_FILTERS : tab === "audit" ? AUDIT_FILTERS : tab === "kbbackup" ? KB_BACKUP_FILTERS : null;

const $ = (s) => document.querySelector(s);
const esc = (t) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pad = (n) => String(n).padStart(2, "0");
const fmt = (ts) => {
  if (!ts) return "–";
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const clock = () => { const d = new Date(); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };

let state = { tab: "candidate", filter: "", page: 1 };
let total = 0;
const dirty = new Set();
// Client cache: switching tabs / pages reuses data until 刷新 or a change invalidates it.
const cache = new Map();          // "tab:page" -> { data, at }
let summaryRequest = null;
let loadVersion = 0;
const cacheKey = () => `${state.tab}:${state.filter}:${state.page}`;
function invalidateTemplates() {
  for (const key of [...cache.keys()]) if (key.startsWith("candidate:") || key.startsWith("verified:")) cache.delete(key);
  summaryRequest = null;
}
function invalidateQa() {
  for (const key of [...cache.keys()]) if (key.startsWith("qa:") || key.startsWith("docfix:")) cache.delete(key);
  summaryRequest = null;
}
function invalidateAll() { cache.clear(); summaryRequest = null; }

function readHash() {
  const params = new URLSearchParams(location.hash.slice(1));
  const tab = params.get("tab");
  state.tab = TABS.includes(tab) ? tab : "candidate";
  const filters = filtersFor(state.tab) || [];
  const filter = params.get("filter");
  state.filter = filters.some(([key]) => key === filter) ? filter : (DEFAULT_FILTER[state.tab] || "");
  state.page = Math.max(1, parseInt(params.get("page") || "1", 10) || 1);
}
function writeHash() {
  const hash = `#tab=${state.tab}` + (state.filter ? `&filter=${state.filter}` : "") + (state.page > 1 ? `&page=${state.page}` : "");
  if (location.hash !== hash) history.replaceState(null, "", hash);
}

async function api(method, url, body) {
  const controller = method === "GET" ? new AbortController() : null;
  const timeout = controller && setTimeout(() => controller.abort(), 15000);
  try {
    const res = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json", "X-Admin-Request": "1" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller?.signal,
    });
    if (res.status === 401 || res.status === 403) throw new Error("登录已过期或无访问权限，请刷新页面后重新登录");
    const contentType = res.headers.get("content-type") || "";
    if (!res.ok) {
      const detail = contentType.includes("application/json") ? (await res.json()).detail : res.statusText;
      throw new Error(`${res.status} ${detail || "请求失败"}`);
    }
    if (!contentType.includes("application/json")) throw new Error("服务未返回数据，请刷新页面并检查登录状态");
    return await res.json();
  } catch (err) {
    if (controller?.signal.aborted) throw new Error("请求超时，请重试");
    if (err instanceof TypeError) {
      throw new Error(`${err.message}。可能是登录会话已过期或网络中断，请刷新页面后重试`);
    }
    throw err;
  } finally {
    clearTimeout(timeout);
  }
}

let toastTimer;
function toast(message, isError = false) {
  const t = $("#toast");
  t.textContent = message;
  t.classList.toggle("error", isError);
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), isError ? 4000 : 1800);
}

function confirmDiscard() {
  return dirty.size === 0 || confirm(`有 ${dirty.size} 条诊断改动还没保存，确定放弃？`);
}

function loadSummary() {
  if (summaryRequest) return;
  const request = api("GET", "/api/summary");
  summaryRequest = request;
  request.then((summary) => {
    if (summaryRequest !== request) return;
    $("#n-candidate").textContent = summary.counts.candidate;
    $("#n-verified").textContent = summary.counts.verified;
    $("#n-qa").textContent = summary.qa ? summary.qa.pending : "–";
    $("#n-docfix").textContent = summary.doc_fixes ? summary.doc_fixes.pending : "–";
    $("#n-teamkb").textContent = summary.team_kb_pending ?? "–";
    $("#n-audit").textContent = summary.team_kb_audit_open ?? "–";
    setMode(summary.read_success_mode);
    $("#mode").disabled = false;
    if (summaryRequest === request && !routingSaving) {
      setRoutingMode(summary.message_routing_mode);
      if (!routingGroupsLoaded && summary.message_routing_groups) setRoutingGroups(summary.message_routing_groups, summary.wiki_group_hints || {});
    }
    if (summaryRequest === request && !auditNotifySaving && Array.isArray(summary.team_kb_audit_notify_chats)) {
      $("#audit-notify-control").hidden = false;
      if (!auditNotifyLoaded) setAuditNotifyChats(summary.team_kb_audit_notify_chats);
    }
    if (summaryRequest === request && !wikiModelsSaving && !gatewayModelsSaving && (summary.team_kb_models || summary.gateway_models)) {
      renderAllModels(summary.team_kb_models, summary.gateway_models);
    }
  }).catch(() => { if (summaryRequest === request) summaryRequest = null; });
}

async function load({ force = false } = {}) {
  const version = ++loadVersion;
  const key = cacheKey();
  writeHash();
  document.querySelectorAll("nav.tabs a").forEach((a) => {
    if (a.dataset.tab === state.tab) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  const isTemplates = state.tab === "candidate" || state.tab === "verified";
  ["#select-all-wrap", "#batch-approve", "#batch-delete"].forEach((s) => { $(s).hidden = !isTemplates; });
  renderFilters();
  $("#batch-approve").hidden = state.tab !== "candidate";
  $("#batch-revert").hidden = state.tab !== "verified";
  $("#select-all").checked = false;
  if (force) { cache.delete(key); summaryRequest = null; }
  const cached = cache.get(key);
  if (!cached) {
    $("#content").innerHTML = '<div class="state-box"><p>正在加载…</p></div>';
    $("#pager").hidden = true;
  }
  $("#refresh").disabled = true;
  loadSummary();
  try {
    let entry = cached;
    if (!entry) {
      entry = { data: await api("GET", listUrl()), at: clock() };
      if (version !== loadVersion) return;
      const lastPage = Math.max(1, Math.ceil(entry.data.total / PAGE_SIZE));
      if (state.page > lastPage) { state.page = lastPage; return load(); }
      cache.set(key, entry);
    }
    total = entry.data.total;
    if (isTemplates) {
      dirty.clear();
      renderTemplates(entry.data.patterns);
      $("#summary").textContent = `${state.tab === "candidate" ? "待审核" : "可用模板"} ${total} 条`;
    } else if (state.tab === "executions") {
      renderExecutions(entry.data.executions);
      $("#summary").textContent = `最近执行 ${total} 条`;
    } else if (state.tab === "qa") {
      if (state.filter === "archive" || state.filter === "retired") renderArchive(entry.data.items); else renderQa(entry.data.items);
      $("#summary").textContent = `问答：${QA_FILTERS.find(([k]) => k === state.filter)[1]} ${total} 条`;
    } else if (state.tab === "teamkb") {
      renderTeamKb(entry.data);
      $("#summary").textContent = `知识库审核：${KB_FILTERS.find(([k]) => k === state.filter)[1]} ${total} 条`;
    } else if (state.tab === "kbbackup") {
      renderKbBackup(entry.data);
      const snaps = (entry.data.snapshots || []).length;
      const commits = (entry.data.commits || []).length;
      $("#summary").textContent = state.filter === "commits" ? `上传提交记录 ${commits} 条` : `知识库快照 ${snaps} 份`;
    } else if (state.tab === "audit") {
      renderAudit(entry.data);
      $("#summary").textContent = `夜间巡检：${AUDIT_FILTERS.find(([k]) => k === state.filter)[1]} ${total} 条`;
    } else {
      renderDocFixes(entry.data.items);
      $("#summary").textContent = `文档修正：${FIX_FILTERS.find(([k]) => k === state.filter)[1]} ${total} 条`;
    }
    renderPager();
    $("#stamp").textContent = `数据更新于 ${entry.at}`;
  } catch (err) {
    if (version !== loadVersion) return;
    $("#content").innerHTML = `<div class="state-box error"><p>加载失败：${esc(err.message)}</p>
      <p><button class="btn" id="retry">重试</button></p></div>`;
    $("#retry").onclick = () => load({ force: true });
    $("#pager").hidden = true;
  } finally {
    if (version === loadVersion) {
      $("#refresh").disabled = false;
      if (isTemplates && !document.querySelector(".tpl")) {
        ["#select-all-wrap", "#batch-approve", "#batch-revert", "#batch-delete"].forEach((sel) => { $(sel).hidden = true; });
      }
      updateBatchButtons();
    }
  }
}

function listUrl() {
  const paging = `page=${state.page}&page_size=${PAGE_SIZE}`;
  if (state.tab === "candidate" || state.tab === "verified") return `/api/patterns?status=${state.tab}&${paging}`;
  if (state.tab === "executions") return `/api/executions?${paging}&include_details=false`;
  if (state.tab === "qa") {
    if (state.filter === "archive") return `/api/qa-archive?status=active&${paging}`;
    if (state.filter === "retired") return `/api/qa-archive?status=retired&${paging}`;
    return `/api/qa?status=${state.filter}&${paging}`;
  }
  if (state.tab === "teamkb") return `/api/team-kb/reviews?status=${state.filter}&${paging}`;
  if (state.tab === "kbbackup") return `/api/team-kb/backups`;
  if (state.tab === "audit") return `/api/team-kb/audit/latest?status=${state.filter}&${paging}`;
  return `/api/doc-fixes?status=${state.filter}&${paging}`;
}

function renderFilters() {
  const filters = filtersFor(state.tab);
  const box = $("#filters");
  box.hidden = !filters;
  if (!filters) return;
  box.innerHTML = filters.map(([key, label]) =>
    `<button class="chip" data-filter="${key}" aria-pressed="${key === state.filter}">${label}</button>`).join("");
}

function emptyFor(key) {
  const [title, hint] = EMPTY[key] || ["暂无内容。", ""];
  return `<div class="state-box"><p>${title}</p>${hint ? `<p class="hint">${hint}</p>` : ""}</div>`;
}

const secs = (ms) => ms ? `${(ms / 1000).toFixed(1)} 秒` : "";
function formatRoundTimings(timings) {
  if (!Array.isArray(timings) || !timings.length) return "";
  const agentSteps = timings.filter((t) => t && t.stage !== "judge");
  const hasJudge = timings.some((t) => t && t.stage === "judge");
  const parts = timings.map((t) => {
    const s = ((Number(t.ms) || 0) / 1000).toFixed(1) + "s";
    return t.stage === "judge" ? `核验 ${s}` : s;
  });
  const tip = timings.map((t) => {
    const s = ((Number(t.ms) || 0) / 1000).toFixed(1) + "s";
    const head = t.stage === "judge" ? `第${t.round}步(外部核验)` : `第${t.round}轮`;
    const tools = Array.isArray(t.tools) && t.tools.length ? ` [${t.tools.join(", ")}]` : "";
    const stop = t.stop && t.stop !== "judge" ? ` (${t.stop})` : "";
    return `${head} ${s}${tools}${stop}`;
  }).join("\n");
  const countLabel = agentSteps.length
    ? `共 ${agentSteps.length} 轮${hasJudge ? "+核验" : ""}`
    : "外部核验";
  return ` <span class="round-timings" title="${esc(tip)}">（${countLabel}：${esc(parts.join(" + "))}）</span>`;
}

function qaToolbar(count) {
  const importer = `<label class="btn">导入填好的 Excel<input type="file" class="qa-import" accept=".xlsx" hidden></label>`;
  if (state.filter === "unsatisfied") {
    return `<div class="row-actions qa-tools"><button class="btn primary" data-qa-tool="export" ${count ? "" : "disabled"}>导出 Excel（发给提问人填写正确回答）</button>${importer}</div>`;
  }
  if (state.filter === "imported") {
    return `<div class="row-actions qa-tools"><button class="btn primary" data-qa-tool="archive-all" ${count ? "" : "disabled"}>全部归档（${count} 条）</button>${importer}
      <span class="hint">全部归档直接用填写的回答、标准问法取原问题；想调整的先逐条「确认归档」。</span></div>`;
  }
  return "";
}

function renderQa(items) {
  const tools = qaToolbar(items.length);
  if (!items.length) { $("#content").innerHTML = tools + emptyFor(`qa:${state.filter}`); return; }
  $("#content").innerHTML = tools + items.map((r) => {
    const teamKb = r.domain === "team_kb";
    const sources = [
      ...(r.sources.archives || []).map((id) => `已审核问答 #${id}`),
      ...(r.sources.docs || []).map((path) => path.replace("knowledge/", "")),
      ...(r.sources.team_kb || []).map((f) => `${f.title}（${f.group} · ${f.owner || "—"}）`),
    ];
    const revisions = (r.revisions || []).map((v) => `
      <div class="rev">
        <div class="label">${v.model === "excel-import" ? "Excel 导入" : `第 ${v.round} 轮纠正`}${v.operator ? `（${esc(v.operator)}）` : ""}</div>
        <blockquote>${esc(v.correction)}</blockquote>
        <div class="label">${v.model === "excel-import" ? "填写的正确回答" : `AI 重新回答${v.model ? `：${esc(v.model)}，${secs(v.elapsed_ms)}` : ""}`}</div>
        <div class="prose">${esc(v.answer)}</div>
      </div>`).join("");
    let actions = "";
    if (r.status === "pending") {
      actions = `<button class="btn primary" data-qa="draft">回答正确，去归档</button>
        <button class="btn" data-qa="dismiss-ok">回答正确，不归档</button>
        <button class="btn" data-qa="open-correct">回答错误</button>`;
    } else if (r.status === "imported") {
      actions = `<button class="btn primary" data-qa="draft">确认归档</button>
        <button class="btn" data-qa="open-correct">继续纠正</button>
        <button class="btn" data-qa="dismiss">不归档</button>`;
    } else if (r.status === "correcting") {
      actions = `<button class="btn primary" data-qa="draft">这次对了，去归档</button>
        <button class="btn" data-qa="open-correct">继续纠正</button>
        <button class="btn" data-qa="dismiss">不归档</button>`;
    } else if (r.status === "dismissed") {
      actions = `<button class="btn" data-qa="restore">恢复为待评审</button>`;
    }
    if (r.status !== "archived" && r.status !== "dismissed") {
      actions += r.feedback === "down"
        ? `<button class="btn" data-qa="unmark-bad">取消不满意</button>`
        : `<button class="btn" data-qa="mark-bad">标记不满意</button>`;
    }
    if (r.status !== "archived") {
      actions += `<button class="btn danger" data-qa="delete-record">删除</button>`;
    }
    return `
    <article class="tpl qa" data-mid="${esc(r.message_id)}">
      <div class="tpl-head">
        <span class="script">${esc(r.user_name || r.user_id) || "未知成员"}</span>
        <span class="tag">${teamKb ? "组内知识库" : "脚本资料"}</span>
        ${r.feedback === "down" ? `<span class="badge warn">👎 不满意${r.feedback_name ? `（${esc(r.feedback_name)}）` : ""}</span>` : ""}
        ${r.feedback === "up" ? `<span class="badge ok">👍 有用${r.feedback_name ? `（${esc(r.feedback_name)}）` : ""}</span>` : ""}
        <dl class="facts">
          <div><dt>时间</dt><dd>${fmt(r.created_at)}</dd></div>
          ${r.planning_model ? `<div><dt>需求分析</dt><dd>${esc(r.planning_model)}，${secs(r.planning_ms)}</dd></div>` : ""}
          ${r.answer_model ? `<div><dt>回答</dt><dd>${esc(r.answer_model)}，${secs(r.answer_ms)}${formatRoundTimings(r.round_timings)}</dd></div>` : ""}
        </dl>
      </div>
      <p class="qa-question">${esc(r.question)}</p>
      <div class="label">${r.status === "reused" ? "直接复用的已审核答案" : "机器人回答"}</div>
      <div class="prose">${esc(r.answer)}</div>
      ${sources.length ? `<p class="sources">引用来源：${esc(sources.join("，"))}</p>` : ""}
      ${revisions}
      ${actions ? `<div class="row-actions">${actions}</div>` : ""}
      <div class="panel-box correct-box" hidden>
        <div class="label">哪里错了？写清楚正确的说法即可，AI 会据此重新回答（新答案只在这里显示，不发回群里；归档后同样的问题直接用归档答案）</div>
        <textarea class="correction" maxlength="2000"></textarea>
        <div class="actions"><button class="btn primary" data-qa="correct">让 AI 重新回答</button><button class="btn" data-qa="close-correct">取消</button></div>
      </div>
      <div class="panel-box archive-box" hidden></div>
    </article>`;
  }).join("");
}

function renderArchiveForm(box, d) {
  const fixes = (d.doc_fixes || []).map((f, i) => `
    <div class="fix-item" data-i="${i}">
      <div class="fix-head"><input type="checkbox" class="fix-pick" checked aria-label="采用这条修改建议">
        <strong>${esc(f.doc_path.replace("knowledge/", ""))}</strong><span class="sources">${esc(f.reason)}</span></div>
      <div class="label">原文</div><pre class="lines diff-old">${esc(f.original_excerpt)}</pre>
      <div class="label">建议改为</div><textarea class="fix-new">${esc(f.proposed_excerpt)}</textarea>
      <input type="hidden" class="fix-path" value="${esc(f.doc_path)}"><textarea class="fix-old" hidden>${esc(f.original_excerpt)}</textarea>
    </div>`).join("");
  box.innerHTML = `
    <div class="label">AI 已生成归档信息，确认或修改后归档。之后类似问题会参考这条答案。</div>
    <div class="form-grid">
      <label>标准问法</label><input class="a-question" value="${esc(d.canonical_question)}" maxlength="300">
      <label>类别</label><select class="a-category">${CATEGORIES.map((c) => `<option ${c === d.category ? "selected" : ""}>${c}</option>`).join("")}</select>
      <label>关键词与同义词</label><input class="a-keywords" value="${esc(d.keywords)}" placeholder="用逗号分隔">
      <label>${d.category === "知识库" ? "涉及功能" : "涉及脚本"}</label><input class="a-scripts" value="${esc(d.scripts)}" placeholder="${d.category === "知识库" ? "如 浮桥 用例集" : "如 start, control_is_pub.sh"}">
      <label>答案</label><textarea class="a-answer">${esc(d.answer)}</textarea>
    </div>
    ${fixes ? `<div class="label" style="margin-top:14px">资料修改建议（勾选的会进入「文档修正」等待你采纳）</div>${fixes}` : ""}
    <div class="actions"><button class="btn primary" data-qa="archive">确认归档</button><button class="btn" data-qa="close-archive">取消</button></div>`;
  box.hidden = false;
}

function renderArchive(items) {
  if (!items.length) { $("#content").innerHTML = emptyFor(`qa:${state.filter}`); return; }
  $("#content").innerHTML = items.map((a) => `
    <article class="tpl arch" data-aid="${a.archive_id}">
      <div class="tpl-head">
        <span class="script">问答 #${a.archive_id}</span>
        <span class="tag">${a.domain === "team_kb" ? "组内知识库" : "脚本资料"}</span>
        <span class="tag">${esc(a.category)}</span>
        <dl class="facts">
          <div><dt>被引用</dt><dd>${a.hit_count} 次</dd></div>
          <div><dt>最近引用</dt><dd>${fmt(a.last_hit_at)}</dd></div>
          <div><dt>归档于</dt><dd>${fmt(a.created_at)}</dd></div>
          ${a.operator ? `<div><dt>归档人</dt><dd>${esc(a.operator)}</dd></div>` : ""}
        </dl>
        ${a.written_back ? '<span class="badge ok">资料已回写</span>' : ""}
        ${a.stale && a.domain === "team_kb" ? '<span class="badge warn" title="引用的功能在归档后重新上传过用例，答案可能过时；复核后点「保存修改」即可清除">用例已更新，请复核</span>' : ""}
        ${a.stale && a.domain !== "team_kb" ? '<span class="badge warn" title="执行注册表在归档后有变化，答案可能过时">注册表已变化，请复核</span>' : ""}
      </div>
      <div class="form-grid">
        <label>标准问法</label><input class="a-question" value="${esc(a.canonical_question)}" maxlength="300">
        <label>类别</label><select class="a-category">${CATEGORIES.map((c) => `<option ${c === a.category ? "selected" : ""}>${c}</option>`).join("")}</select>
        <label>关键词与同义词</label><input class="a-keywords" value="${esc(a.keywords)}">
        <label>${a.domain === "team_kb" ? "涉及功能" : "涉及脚本"}</label><input class="a-scripts" value="${esc(a.scripts)}">
        <label>答案</label><textarea class="a-answer">${esc(a.answer)}</textarea>
      </div>
      <div class="row-actions">
        <button class="btn" data-qa="save-archive">保存修改</button>
        ${a.status === "active" ? '<button class="btn" data-qa="retire">下线</button>' : '<button class="btn" data-qa="reactivate">恢复上线</button>'}
        <button class="btn danger" data-qa="delete-archive">删除</button>
      </div>
    </article>`).join("");
}

function renderDocFixes(items) {
  const note = state.filter === "accepted"
    ? `<div class="state-box" style="text-align:left;margin-bottom:12px"><p>回写方式</p>
       <p class="hint">采纳的建议需要在开发机上回写仓库：在 Gateway 执行 <code>.venv/bin/python tools/doc_fixes.py export &gt; fixes.json</code> 导出，
       在本机仓库执行 <code>python tools/doc_fixes.py apply fixes.json</code> 修改资料并提交推送，Gateway <code>git pull</code> 后执行
       <code>.venv/bin/python tools/doc_fixes.py mark-applied &lt;编号…&gt;</code>。也可以直接让 Claude Code 代办。</p></div>` : "";
  if (!items.length) { $("#content").innerHTML = note + emptyFor(`docfix:${state.filter}`); return; }
  $("#content").innerHTML = note + items.map((f) => {
    const editable = f.status === "pending";
    const actions = {
      pending: '<button class="btn primary" data-qa="fix-accept">采纳</button><button class="btn" data-qa="fix-ignore">忽略</button>',
      accepted: '<button class="btn" data-qa="fix-reopen">退回待处理</button>',
      ignored: '<button class="btn" data-qa="fix-reopen">恢复待处理</button>',
    }[f.status] || "";
    return `
    <article class="tpl fix" data-fid="${f.suggestion_id}">
      <div class="tpl-head">
        <span class="script">${esc(f.doc_path.replace("knowledge/", ""))}</span>
        <span class="tag">建议 #${f.suggestion_id}</span>
        <dl class="facts"><div><dt>来自归档</dt><dd>#${f.archive_id} ${esc(f.canonical_question)}</dd></div>
          <div><dt>生成于</dt><dd>${fmt(f.created_at)}</dd></div></dl>
      </div>
      ${f.reason ? `<p class="reason">原因：${esc(f.reason)}</p>` : ""}
      <div class="label">原文</div><pre class="lines diff-old">${esc(f.original_excerpt)}</pre>
      <div class="label">建议改为</div>
      ${editable ? `<textarea class="fix-proposed">${esc(f.proposed_excerpt)}</textarea>` : `<pre class="lines diff-new">${esc(f.proposed_excerpt)}</pre>`}
      ${actions ? `<div class="row-actions">${actions}</div>` : ""}
    </article>`;
  }).join("");
}

function renderTeamKb(data) {
  const items = Array.isArray(data) ? data : (data?.items || []);
  const requireReview = data && typeof data.require_review === "boolean" ? data.require_review : true;
  const banner = `<div class="row-actions qa-tools" style="justify-content:space-between;align-items:center;margin-bottom:12px">
    <span class="hint">
      <strong>常规上传审核开关：</strong>
      <span class="tag" style="${requireReview ? "background:#eefcf4;color:#1e6e46" : "background:#fff3d6;color:#946200"}">${requireReview ? "已开启 · 上传先待审核" : "已关闭 · 常规上传直接入库"}</span>
      （${requireReview ? "所有上传文件先进入待审核队列，管理员点通过后再写入 Git" : "普通 .md 上传直接入库并提交 Git；命中 IP/密码等敏感规则仍会拦截审核"}）
    </span>
    <button class="btn ${requireReview ? "" : "primary"}" data-kb-toggle-review="${requireReview ? "0" : "1"}">${requireReview ? "关闭上传审核" : "开启上传审核"}</button>
  </div>`;
  if (!items.length) { $("#content").innerHTML = banner + emptyFor(`teamkb:${state.filter}`); return; }
  $("#content").innerHTML = banner + items.map((r) => {
    const hasHits = Array.isArray(r.hits) && r.hits.length > 0;
    const hits = hasHits
      ? `<div class="label">命中的规则（命中值已部分打码）</div><ul class="lines">${r.hits.map((h) => `<li><b>${esc(h.kind)}</b> 第 ${h.line} 行：<code>${esc(h.context)}</code></li>`).join("")}</ul>`
      : "";
    const kindBadge = hasHits
      ? '<span class="tag" style="background:#fff0f0;color:#b42318">命中敏感规则</span>'
      : r.review_kind === "import"
        ? '<span class="tag">总文档导入</span>'
        : '<span class="tag">常规上传待审</span>';
    const preview = !hasHits && r.preview
      ? `<div class="label">${r.review_kind === "import" ? "拆分与导入预览" : "内容预览"}</div><pre style="white-space:pre-wrap;max-height:180px;overflow:auto;background:var(--paper);border:1px solid var(--line);border-radius:4px;padding:8px;font-size:12px;margin:4px 0 8px">${esc(r.preview)}</pre>`
      : "";
    const applied = r.status === "pending" ? "" : r.applied_at
      ? `<p class="hint">${r.apply_ok ? "已在内网处理" : "内网处理失败"}（${fmt(r.applied_at)}）${r.apply_message ? "：" + esc(r.apply_message) : ""}</p>`
      : '<p class="hint">已决定，等待内网知识库同步（数秒内自动生效）</p>';
    const decided = r.status === "pending" ? "" :
      `<div><dt>审核</dt><dd>${esc(r.decided_by)} · ${fmt(r.decided_at)}${r.note ? " · " + esc(r.note) : ""}</dd></div>`;
    const actions = r.status !== "pending" ? "" : `
      <input class="kb-note" placeholder="备注（可选）" style="width:40%">
      <button class="btn primary" data-kb="approve">通过并放行入库</button><button class="btn" data-kb="reject">拒绝</button>`;
    return `
    <article class="tpl" data-rid="${esc(r.review_id)}" data-has-hits="${hasHits ? "1" : "0"}">
      <div class="tpl-head">
        <span class="script">${esc(r.target_path || r.file_name)}</span>
        <span class="tag">${esc(r.group_name)}${r.owner ? " · " + esc(r.owner) : ""}</span>
        ${kindBadge}
        <dl class="facts"><div><dt>上传人</dt><dd>${esc(r.uploader)}</dd></div>
          <div><dt>上传于</dt><dd>${fmt(r.uploaded_at || r.received_at)}</dd></div>
          <div><dt>用例</dt><dd>${r.cases} 条</dd></div>${decided}</dl>
      </div>
      ${hits}
      ${preview}
      ${r.view_url ? `<p><a href="${esc(r.view_url)}" target="_blank" rel="noopener noreferrer">内网查看全文 ↗</a>
        <span class="hint">（只有连着公司内网才能打开）</span></p>` : ""}
      ${applied}
      ${actions ? `<div class="row-actions">${actions}</div>` : ""}
    </article>`;
  }).join("");
}

async function teamKbAction(button) {
  if (button.dataset.kbToggleReview !== undefined) {
    const target = button.dataset.kbToggleReview === "1";
    button.disabled = true;
    try {
      const res = await api("PUT", "/api/team-kb/reviews/settings", { require_review: target });
      toast(res.require_review ? "已开启上传审核，正在同步至内网知识库" : "已关闭常规上传审核，普通上传将直接入库");
      invalidateAll(); return load();
    } catch (err) { toast(`切换失败：${err.message}`, true); button.disabled = false; return; }
  }
  const card = button.closest("article");
  const action = button.dataset.kb;
  const hasHits = card.dataset.hasHits === "1";
  const prompt = hasHits
    ? "确认这些敏感命中内容可以入库？入库后组内所有人都能在知识库里看到。"
    : "确认通过审核并将该文档放行入库？";
  if (action === "approve" && !confirm(prompt)) return;
  button.disabled = true;
  try {
    await api("POST", `/api/team-kb/reviews/${encodeURIComponent(card.dataset.rid)}/decision`,
      { action, note: card.querySelector(".kb-note").value.trim() });
    toast(action === "approve" ? "已通过，正在同步内网知识库放行入库" : "已拒绝");
    invalidateAll(); return load();
  } catch (err) { toast(`操作失败：${err.message}`, true); button.disabled = false; }
}

const SNAPSHOT_KIND = { daily: "每日自动", manual: "手动备份", "pre-restore": "还原前应急" };
const formatBytes = (n) => {
  const v = Number(n) || 0;
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(1)} MB`;
};

function renderKbBackup(data) {
  const banner = `<div class="row-actions qa-tools" style="justify-content:space-between;align-items:center;margin-bottom:12px">
    <span class="hint">每天 ${pad(data.daily_hour ?? 3)}:00 自动创建完整快照（各类保留最近 ${data.keep_per_kind ?? 7} 份）；执行还原前会自动打一份应急快照，备份目录：<code>${esc(data.backup_dir || "")}</code></span>
    <button class="btn primary" data-kb-backup="create">立即创建手动快照</button>
  </div>`;
  if (state.filter === "commits") {
    const commits = data.commits || [];
    if (!commits.length) { $("#content").innerHTML = banner + emptyFor("kbbackup:commits"); return; }
    $("#content").innerHTML = banner + commits.map((c) => {
      const files = (c.files || []).slice(0, 8).map((f) =>
        `<li><code>${esc(f.status)}</code> ${esc(f.path)}</li>`
      ).join("") + ((c.files || []).length > 8 ? `<li class="hint">… 另有 ${c.files.length - 8} 个文件</li>` : "");
      return `<article class="tpl" data-mode="commit" data-target="${esc(c.sha)}">
        <div class="tpl-head">
          <span class="script">${esc(c.short_sha)} · ${esc(c.subject)}</span>
          <dl class="facts">
            <div><dt>作者</dt><dd>${esc(c.author || "–")}</dd></div>
            <div><dt>时间</dt><dd>${fmt(c.timestamp)}</dd></div>
            <div><dt>涉及文件</dt><dd>${(c.files || []).length} 个</dd></div>
          </dl>
        </div>
        ${files ? `<ul class="lines">${files}</ul>` : ""}
        <div class="kb-restore-preview" hidden></div>
        <div class="row-actions"><button class="btn" data-kb-backup="preview">预览并撤回此次上传</button></div>
      </article>`;
    }).join("");
    return;
  }
  const snapshots = data.snapshots || [];
  if (!snapshots.length) { $("#content").innerHTML = banner + emptyFor("kbbackup:snapshots"); return; }
  $("#content").innerHTML = banner + snapshots.map((s) => `
    <article class="tpl" data-mode="snapshot" data-target="${esc(s.id)}">
      <div class="tpl-head">
        <span class="script">${esc(s.id)}</span>
        <span class="tag">${esc(SNAPSHOT_KIND[s.kind] || s.kind)}</span>
        <dl class="facts">
          <div><dt>创建时间</dt><dd>${fmt(s.created_at)}</dd></div>
          <div><dt>文档</dt><dd>${s.feature_count ?? 0} 篇 / ${s.case_count ?? 0} 条用例</dd></div>
          <div><dt>大小</dt><dd>${formatBytes(s.size_bytes)}</dd></div>
          <div><dt>Git</dt><dd><code>${esc((s.git_head || "").slice(0, 7) || "–")}</code></dd></div>
        </dl>
      </div>
      ${s.note ? `<p class="hint">${esc(s.note)}</p>` : ""}
      <div class="kb-restore-preview" hidden></div>
      <div class="row-actions"><button class="btn" data-kb-backup="preview">预览差异并还原</button></div>
    </article>`).join("");
}

function renderRestorePreviewBox(box, preview) {
  const listHtml = (label, items, color) => !items.length ? "" :
    `<p style="margin:6px 0 2px;color:${color};font-weight:600">${label}（${items.length}）：</p><ul class="lines">${
      items.slice(0, 20).map((p) => `<li><code>${esc(p)}</code></li>`).join("") +
      (items.length > 20 ? `<li class="hint">… 另有 ${items.length - 20} 个</li>` : "")
    }</ul>`;
  const conflicts = preview.conflicts || [];
  const totalChanges = (preview.restore?.length || 0) + (preview.overwrite?.length || 0) + (preview.delete?.length || 0);
  const conflictHtml = conflicts.length
    ? `<p style="color:#b42318;font-weight:600">存在后续修改冲突（无法安全单独撤回，请改用快照还原）：${conflicts.map(esc).join("、")}</p>` : "";
  const noDiff = totalChanges === 0 && !conflicts.length ? '<p class="hint">当前原文库与目标状态完全一致，无需改动。</p>' : "";
  box.innerHTML = `<div style="padding:10px;margin:8px 0;background:var(--paper);border:1px solid var(--line);border-radius:4px">
    ${conflictHtml}
    ${listHtml("将恢复（当前缺失）", preview.restore || [], "#166534")}
    ${listHtml("将覆盖（回退内容）", preview.overwrite || [], "#9a3412")}
    ${listHtml("将移除（目标之后新增）", preview.delete || [], "#b42318")}
    ${noDiff}
    <div class="row-actions" style="margin-top:8px">
      ${preview.can_apply && totalChanges > 0 ? `<button class="btn danger" data-kb-backup="apply">${preview.mode === "commit" ? "确认撤回此次提交" : "确认还原到此快照"}</button>` : ""}
      <button class="btn" data-kb-backup="cancel">收起</button>
    </div>
  </div>`;
  box.hidden = false;
}

async function kbBackupAction(button) {
  const act = button.dataset.kbBackup;
  if (act === "create") {
    button.disabled = true;
    const orig = button.textContent;
    button.textContent = "正在创建快照…";
    try {
      const res = await api("POST", "/api/team-kb/backups", {});
      toast(`已创建快照 ${res.id}`);
      invalidateAll(); return load({ force: true });
    } catch (err) { toast(`创建失败：${err.message}`, true); button.disabled = false; button.textContent = orig; }
    return;
  }
  const card = button.closest("article");
  if (!card) return;
  const previewBox = card.querySelector(".kb-restore-preview");
  if (act === "cancel") { if (previewBox) { previewBox.hidden = true; previewBox.innerHTML = ""; } return; }
  const mode = card.dataset.mode;
  const target = card.dataset.target;
  if (act === "preview") {
    button.disabled = true;
    try {
      const res = await api("POST", "/api/team-kb/backups/preview", { mode, target });
      renderRestorePreviewBox(previewBox, res);
    } catch (err) { toast(`预览失败：${err.message}`, true); }
    finally { button.disabled = false; }
    return;
  }
  if (act === "apply") {
    const msg = mode === "commit"
      ? "确认撤回此次上传提交？系统会先自动备份当前状态，再恢复涉及文件并重建索引。"
      : `确认将原文库还原到快照 ${target}？系统会先自动创建一个还原前应急快照。`;
    if (!confirm(msg)) return;
    button.disabled = true;
    const orig = button.textContent;
    button.textContent = "正在还原并重建索引…";
    try {
      const res = await api("POST", "/api/team-kb/backups/restore", { mode, target });
      toast(`还原完成（已保存应急点 ${res.pre_restore_id}）`);
      invalidateAll(); return load({ force: true });
    } catch (err) { toast(`还原失败：${err.message}`, true); button.disabled = false; button.textContent = orig; }
  }
}

const AUDIT_CAT = { gap: "缺失资料", retrieved: "已找到 · 已补卡提权", ambiguous: "问法残缺", irrelevant: "无关/问错群" };
function renderAudit(data) {
  const rep = data.report;
  const s = rep?.summary || {};
  const chats = (data.notify_chats || []).join(", ");
  const banner = `<div class="row-actions qa-tools" style="justify-content:space-between;align-items:center;margin-bottom:8px">
    <span class="hint">${rep
      ? `最近巡检：${fmt(rep.run_at)} · 模型 ${esc(rep.model || "–")} · 缺失 ${s.gap || 0} / 补卡 ${s.retrieved || 0} / 残缺 ${s.ambiguous || 0}`
      : "尚未产生巡检报告。"}${data.run_requested ? "（已排队等待内网执行…）" : ""}</span>
    <span style="display:flex;gap:6px;flex-wrap:wrap">
      <a class="btn" href="/api/team-kb/audit/export?status=${encodeURIComponent(state.filter)}&format=csv">导出 CSV</a>
      <a class="btn" href="/api/team-kb/audit/export?status=${encodeURIComponent(state.filter)}&format=md">导出 MD</a>
      <button class="btn primary" data-audit-run="1" ${data.run_requested ? "disabled" : ""}>${data.run_requested ? "已请求巡检…" : "立即执行一次巡检"}</button>
    </span>
  </div>
  <div class="row-actions" style="align-items:center;gap:8px;margin-bottom:12px">
    <span class="hint">日报飞书推送群 ID：</span>
    <input id="audit-notify-chats" type="text" style="flex:1;min-width:220px" placeholder="逗号分隔 oc_...（存在缺失或补卡候选时自动推送）" value="${esc(chats)}">
    <button class="btn" data-audit-save-chats="1">保存推送群</button>
  </div>`;
  const items = data.items || [];
  if (!items.length) { $("#content").innerHTML = banner + emptyFor(`audit:${state.filter}`); return; }
  $("#content").innerHTML = banner + items.map((it) => {
    const paths = (it.matched_paths || []).map((p) => `<code>${esc(p)}</code>`).join("、");
    const draft = it.draft_answer
      ? `<div class="label">AI 整理的候选回答（可编辑后直接入已审核 QA）</div><textarea class="audit-draft">${esc(it.draft_answer)}</textarea>`
      : "";
    const acts = it.status === "open"
      ? `${it.draft_answer ? '<button class="btn primary" data-audit="accept">采纳并入已审核 QA</button>' : ""}
         <button class="btn" data-audit="resolve">标为已补录</button>
         <button class="btn" data-audit="dismiss">忽略</button>`
      : '<button class="btn" data-audit="reopen">恢复待处理</button>';
    return `<article class="tpl" data-audit-id="${it.item_id}">
      <div class="tpl-head">
        <span class="script">${esc(it.question)}</span>
        <span class="tag">${esc(AUDIT_CAT[it.category] || it.category)}${it.card_updated ? " · 卡片已增权" : ""}</span>
        <dl class="facts">
          <div><dt>累计触发</dt><dd>${it.hit_count} 次</dd></div>
          <div><dt>类型</dt><dd>${esc(it.failure_types || "–")}</dd></div>
          ${it.suggested_group ? `<div><dt>建议归属</dt><dd>${esc(it.suggested_group)}${it.suggested_owner ? " · " + esc(it.suggested_owner) : ""}</dd></div>` : ""}
          ${it.submitted_by ? `<div><dt>内网提交</dt><dd>${esc(it.submitted_by)}${it.review_id ? ` · ${esc(it.review_id)}` : ""}</dd></div>` : ""}
        </dl>
      </div>
      ${it.sample_answer ? `<div class="label">上次机器人原回答（原结论）</div><p class="reason">${esc(it.sample_answer)}</p>` : ""}
      ${it.diagnosis ? `<p class="reason"><strong>AI 诊断：</strong>${esc(it.diagnosis)}</p>` : ""}
      ${paths ? `<p class="hint">命中文档：${paths}</p>` : ""}
      ${draft}
      <div class="row-actions">${acts}</div>
    </article>`;
  }).join("");
}

async function auditAction(button) {
  if (button.dataset.auditSaveChats) {
    button.disabled = true;
    const raw = $("#audit-notify-chats")?.value || "";
    try {
      const res = await api("PUT", "/api/team-kb/audit/notify-chats", { chat_ids: raw });
      setAuditNotifyChats(res.notify_chats);
      toast(`已保存 ${res.notify_chats.length} 个夜间巡检推送群`);
      invalidateAll(); return load();
    } catch (err) { toast(`保存失败：${err.message}`, true); button.disabled = false; return; }
  }
  if (button.dataset.auditRun) {
    button.disabled = true;
    try { await api("POST", "/api/team-kb/audit/run-now"); toast("已通知内网知识库立即巡检"); invalidateAll(); return load(); }
    catch (err) { toast(`触发失败：${err.message}`, true); button.disabled = false; }
  }
  const card = button.closest("article");
  const id = card.dataset.auditId;
  const action = button.dataset.audit;
  const area = card.querySelector(".audit-draft");
  const body = area && action === "accept" ? { action, answer: area.value } : { action };
  button.disabled = true;
  try {
    await api("POST", `/api/team-kb/audit/items/${id}/decision`, body);
    toast(action === "accept" ? "已入已审核 QA（约 15 秒同步到内网）" : "状态已更新");
    invalidateAll(); return load();
  } catch (err) { toast(`操作失败：${err.message}`, true); button.disabled = false; }
}

async function qaAction(button) {
  const act = button.dataset.qa;
  const card = button.closest("article");
  const mid = card.dataset.mid, aid = card.dataset.aid, fid = card.dataset.fid;
  const busy = async (label, work) => {
    const original = button.textContent;
    button.disabled = true; button.textContent = label;
    try { return await work(); } finally { button.disabled = false; button.textContent = original; }
  };
  try {
    if (act === "open-correct") { card.querySelector(".correct-box").hidden = false; card.querySelector(".correction").focus(); return; }
    if (act === "close-correct") { card.querySelector(".correct-box").hidden = true; return; }
    if (act === "close-archive") { card.querySelector(".archive-box").hidden = true; return; }
    if (act === "correct") {
      const text = card.querySelector(".correction").value.trim();
      if (!text) { toast("先写下哪里错了", true); return; }
      await busy("AI 正在重新回答…", () => api("POST", `/api/qa/${encodeURIComponent(mid)}/correct`, { correction: text }));
      toast("已生成新答案");
      state.filter = "correcting"; state.page = 1; invalidateQa(); return load();
    }
    if (act === "draft") {
      const draft = await busy("AI 正在整理…", () => api("POST", `/api/qa/${encodeURIComponent(mid)}/draft`));
      renderArchiveForm(card.querySelector(".archive-box"), draft);
      return;
    }
    if (act === "archive") {
      const box = card.querySelector(".archive-box");
      const fixes = [...box.querySelectorAll(".fix-item")].filter((el) => el.querySelector(".fix-pick").checked).map((el) => ({
        doc_path: el.querySelector(".fix-path").value,
        original_excerpt: el.querySelector(".fix-old").value,
        proposed_excerpt: el.querySelector(".fix-new").value,
        reason: el.querySelector(".sources").textContent,
      }));
      const r = await busy("正在归档…", () => api("POST", `/api/qa/${encodeURIComponent(mid)}/archive`, {
        canonical_question: box.querySelector(".a-question").value,
        category: box.querySelector(".a-category").value,
        keywords: box.querySelector(".a-keywords").value,
        scripts: box.querySelector(".a-scripts").value,
        answer: box.querySelector(".a-answer").value,
        doc_fixes: fixes,
      }));
      toast(`已归档为问答 #${r.archive_id}` + (r.doc_fixes ? `，生成 ${r.doc_fixes} 条资料修改建议` : ""));
      invalidateQa(); return load();
    }
    if (act === "dismiss-ok") {
      await api("POST", `/api/qa/${encodeURIComponent(mid)}/dismiss`, { correct: true });
      toast("已确认回答正确（记为 👍，不归档）"); invalidateQa(); return load();
    }
    if (act === "mark-bad" || act === "unmark-bad") {
      await api("POST", `/api/qa/${encodeURIComponent(mid)}/feedback`, { vote: act === "mark-bad" ? "down" : "" });
      toast(act === "mark-bad" ? "已标记为不满意" : "已取消不满意"); invalidateQa(); return load();
    }
    if (act === "dismiss") { await api("POST", `/api/qa/${encodeURIComponent(mid)}/dismiss`); toast("已标记为不归档"); invalidateQa(); return load(); }
    if (act === "restore") { await api("POST", `/api/qa/${encodeURIComponent(mid)}/restore`); toast("已恢复为待评审"); invalidateQa(); return load(); }
    if (act === "delete-record") {
      if (!confirm("删除这条问答记录？仅从问答评审列表中永久移除。")) return;
      await api("DELETE", `/api/qa/${encodeURIComponent(mid)}`); toast("已删除"); invalidateQa(); return load();
    }
    if (act === "save-archive") {
      await api("PUT", `/api/qa-archive/${aid}`, {
        canonical_question: card.querySelector(".a-question").value,
        category: card.querySelector(".a-category").value,
        keywords: card.querySelector(".a-keywords").value,
        scripts: card.querySelector(".a-scripts").value,
        answer: card.querySelector(".a-answer").value,
      });
      toast("已保存"); invalidateQa(); return;
    }
    if (act === "retire" || act === "reactivate") {
      await api("PUT", `/api/qa-archive/${aid}`, { status: act === "retire" ? "retired" : "active" });
      toast(act === "retire" ? "已下线，不再参与回答" : "已恢复上线"); invalidateQa(); return load();
    }
    if (act === "delete-archive") {
      if (!confirm(`删除问答 #${aid}？删除后不再参与回答。`)) return;
      await api("DELETE", `/api/qa-archive/${aid}`); toast("已删除"); invalidateQa(); return load();
    }
    if (act === "fix-accept" || act === "fix-ignore" || act === "fix-reopen") {
      const body = { status: act === "fix-accept" ? "accepted" : act === "fix-ignore" ? "ignored" : "pending" };
      const proposed = card.querySelector(".fix-proposed");
      if (proposed && act === "fix-accept") body.proposed_excerpt = proposed.value;
      await api("PUT", `/api/doc-fixes/${fid}`, body);
      toast({ "fix-accept": "已采纳，等待回写仓库", "fix-ignore": "已忽略", "fix-reopen": "已退回待处理" }[act]);
      invalidateQa(); return load();
    }
  } catch (err) { toast(`操作失败：${err.message}`, true); }
}

async function qaTool(button) {
  if (button.dataset.qaTool === "export") { window.location.href = "/api/qa/export?status=unsatisfied"; return; }
  if (button.dataset.qaTool === "archive-all") {
    if (!confirm("把「待确认」里的回答全部归档？归档后同样的问题会直接用这些回答。")) return;
    button.disabled = true;
    try {
      const r = await api("POST", "/api/qa/archive-imported");
      toast(`已归档 ${r.archived} 条`); invalidateQa(); return load();
    } catch (err) { toast(`归档失败：${err.message}`, true); button.disabled = false; }
  }
}

async function qaImport(input) {
  const file = input.files[0];
  if (!file) return;
  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let bin = "";
    for (let i = 0; i < bytes.length; i += 32768) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 32768));
    const r = await api("POST", "/api/qa/import", { name: file.name, content: btoa(bin) });
    const notes = r.problems.length ? `；${r.problems.length} 条未导入：${r.problems.slice(0, 3).join("；")}${r.problems.length > 3 ? "…" : ""}` : "";
    toast(`已导入 ${r.imported} 条，到「待确认」查看${notes}`, r.problems.length > 0 && !r.imported);
    invalidateQa(); state.filter = "imported"; state.page = 1; return load();
  } catch (err) { toast(`导入失败：${err.message}`, true); }
  finally { input.value = ""; }
}

$("#content").addEventListener("change", (e) => { if (e.target.matches(".qa-import")) qaImport(e.target); });

$("#content").addEventListener("click", (e) => {
  const tool = e.target.closest("[data-qa-tool]");
  if (tool) { qaTool(tool); return; }
  const button = e.target.closest("button[data-qa]");
  if (button) qaAction(button);
  const kb = e.target.closest("button[data-kb], button[data-kb-toggle-review]");
  if (kb) teamKbAction(kb);
  const backupBtn = e.target.closest("button[data-kb-backup]");
  if (backupBtn) kbBackupAction(backupBtn);
  const auditBtn = e.target.closest("button[data-audit], button[data-audit-run], button[data-audit-save-chats]");
  if (auditBtn) auditAction(auditBtn);
});
$("#filters").addEventListener("click", (e) => {
  const chip = e.target.closest("button[data-filter]");
  if (!chip || chip.dataset.filter === state.filter) return;
  state.filter = chip.dataset.filter; state.page = 1; load();
});

let auditNotifyLoaded = false;
let auditNotifySaving = false;
function setAuditNotifyChats(chats) {
  const list = Array.isArray(chats) ? chats : [];
  $("#audit-notify-form").elements.chat_ids.value = list.join("\n");
  const auditInput = $("#audit-notify-chats");
  if (auditInput) auditInput.value = list.join(", ");
  auditNotifyLoaded = true;
}
let wikiModelsLoaded = false;
let wikiModelsSaving = false;
let gatewayModelsLoaded = false;
let gatewayModelsSaving = false;
let lastWikiModelsCfg = null;
let lastGatewayModelsCfg = null;
let newChannelSeq = 0;

const modelUi = {
  scope: "wiki",
  selectedChannel: { wiki: "", gateway: "" },
  draftUrl: { wiki: "", gateway: "" },
  draftKey: { wiki: "", gateway: "" },
  draftConc: "",
  newChannels: { wiki: {}, gateway: {} },
  cache: { wiki: {}, gateway: {} },
  discovered: { wiki: [], gateway: [] },
  checked: { wiki: new Set(), gateway: new Set() },
  filter: { wiki: "", gateway: "" },
  probes: { wiki: {}, gateway: {} },
  statusText: { wiki: "", gateway: "" },
  discovering: false,
  probing: false,
};

function currentChannelsFor(scope) {
  return scope === "wiki" ? (lastWikiModelsCfg?.channels || []) : (lastGatewayModelsCfg?.channels || []);
}

function findCachedDiscovery(scope, cid, endpoint = "") {
  const map = modelUi.cache[scope] || {};
  if (cid && cid !== "__new__" && map[cid]) return map[cid];
  const clean = String(endpoint || "").trim().replace(/\/+$/, "");
  if (!clean) return null;
  return Object.values(map).find((entry) => String(entry.endpoint || "").replace(/\/+$/, "") === clean) || null;
}

function applyCachedSelection(scope) {
  const cid = modelUi.selectedChannel[scope];
  const url = modelUi.draftUrl[scope] || "";
  const entry = findCachedDiscovery(scope, cid, url);
  if (entry && Array.isArray(entry.models) && entry.models.length) {
    modelUi.discovered[scope] = entry.models;
    modelUi.probes[scope] = { ...(entry.probes || {}) };
    modelUi.statusText[scope] = `已加载缓存（${fmt(entry.fetched_at)} 拉取，共 ${entry.models.length} 个模型；需要更新点「拉取模型列表」即可）`;
  } else {
    modelUi.discovered[scope] = [];
    modelUi.probes[scope] = {};
    modelUi.statusText[scope] = "";
  }
}

function protoShort(p) {
  return p === "openai_responses" ? "responses" : p === "claude_messages" ? "claude" : "chat";
}

function renderModelRows(poolKey, models) {
  return (models || []).map((m) => {
    const srcPill = m.source ? `<span class="tag" style="font-size:11px">${esc(m.source)}</span>` : "";
    const protoPill = m.provider && m.provider !== "openai_compatible"
      ? `<span class="tag" style="font-size:11px">${esc(protoShort(m.provider))}</span>` : "";
    return `
      <div class="wiki-model-row" data-pool="${esc(poolKey)}" data-model="${esc(m.model)}"
           data-channel-id="${esc(m.channel_id || "")}" data-source="${esc(m.source || "")}"
           data-provider="${esc(m.provider || "openai_compatible")}"
           style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <label style="display:flex;align-items:center;gap:6px;min-width:190px;font-family:var(--mono, monospace);font-size:12px">
          <input type="checkbox" class="wm-enabled" ${m.enabled !== false ? "checked" : ""}>
          <span>${esc(m.model)}</span>
        </label>
        ${srcPill}${protoPill}
        <label style="font-size:12px;color:var(--ink-3)">优先级
          <input type="number" class="wm-prio" value="${Number(m.priority ?? 0)}" min="-1000" max="10000" style="width:74px">
        </label>
        <button type="button" class="btn wm-top" style="padding:2px 8px;font-size:12px">置顶</button>
        <button type="button" class="btn danger wm-del" style="padding:2px 8px;font-size:12px">移除</button>
      </div>`;
  }).join("");
}

function collectPoolRows(container, selectorPrefix = "") {
  const pools = {};
  container.querySelectorAll(`${selectorPrefix}[data-pool-block]`).forEach((block) => {
    const key = block.dataset.poolBlock;
    const rows = [...block.querySelectorAll(`.wiki-model-row[data-pool="${key}"]`)].map((row) => {
      const item = {
        model: row.dataset.model,
        enabled: row.querySelector(".wm-enabled").checked,
        priority: Number(row.querySelector(".wm-prio").value || 0),
      };
      if (row.dataset.channelId) item.channel_id = row.dataset.channelId;
      if (row.dataset.source) item.source = row.dataset.source;
      if (row.dataset.provider) item.provider = row.dataset.provider;
      return item;
    });
    if (rows.length || block.dataset.keepEmpty === "1") pools[key] = rows;
  });
  return pools;
}

function updateModelsBadge() {
  const parts = [];
  if (lastGatewayModelsCfg?.routing) {
    const r = lastGatewayModelsCfg.routing;
    parts.push(lastGatewayModelsCfg.mode === "pools"
      ? `Gateway: ${r.planning}/${r.chat}/${r.interpretation}`
      : `Gateway: ${(lastGatewayModelsCfg.pools?.default?.models?.find((m) => m.enabled !== false) || {}).model || "single"}`);
  }
  const wikiPools = lastWikiModelsCfg?.pools || (lastWikiModelsCfg?.models ? { main: lastWikiModelsCfg.models } : {});
  const mainActive = (wikiPools.main || []).find((m) => m.enabled !== false);
  const subActive = (wikiPools.subagents || []).filter((m) => m.enabled !== false).length;
  if (mainActive) {
    const pending = Number(lastWikiModelsCfg.desired_version || 0) > Number(lastWikiModelsCfg.applied_version || 0);
    parts.push(`Wiki 主模型: ${mainActive.model}${subActive ? ` · 子代理 ${subActive} 个` : ""}${pending ? " · 同步中…" : ""}`);
  }
  $("#wiki-models-badge").textContent = parts.length ? `（${parts.join(" | ")}）` : "";
}

function renderDiscoverArea() {
  const scope = modelUi.scope;
  const channels = currentChannelsFor(scope);
  if (!modelUi.selectedChannel[scope]) {
    const cacheMap = modelUi.cache[scope] || {};
    const withCache = channels
      .map((ch) => ({ ch, entry: findCachedDiscovery(scope, ch.channel_id, ch.endpoint) }))
      .filter((x) => x.entry && x.entry.models?.length)
      .sort((a, b) => (b.entry.fetched_at || 0) - (a.entry.fetched_at || 0));
    if (withCache.length) {
      modelUi.selectedChannel[scope] = withCache[0].ch.channel_id;
      modelUi.draftUrl[scope] = withCache[0].ch.endpoint || "";
    } else if (Object.keys(cacheMap).length) {
      const latest = Object.values(cacheMap).sort((a, b) => (b.fetched_at || 0) - (a.fetched_at || 0))[0];
      modelUi.selectedChannel[scope] = "__new__";
      modelUi.draftUrl[scope] = latest.endpoint || "";
    } else if (channels.length) {
      const preferred = channels.find((c) => c.label.includes("llmapi")) || channels[0];
      modelUi.selectedChannel[scope] = preferred.channel_id;
      modelUi.draftUrl[scope] = preferred.endpoint || "";
      if (scope === "wiki") modelUi.draftConc = preferred.concurrency ? String(preferred.concurrency) : "";
    } else {
      modelUi.selectedChannel[scope] = "__new__";
      if (scope === "wiki") modelUi.draftConc = "";
    }
    applyCachedSelection(scope);
  }

  const activeCid = modelUi.selectedChannel[scope];
  const cacheMap = modelUi.cache[scope] || {};
  const chips = channels.map((ch) => {
    const cached = findCachedDiscovery(scope, ch.channel_id, ch.endpoint);
    const badge = cached?.models?.length ? ` · ${cached.models.length}` : "";
    const concBadge = scope === "wiki" && ch.concurrency ? ` · 并发${ch.concurrency}` : "";
    return `
      <button type="button" class="chip md-ch-btn" data-cid="${esc(ch.channel_id)}" aria-pressed="${ch.channel_id === activeCid}">
        ${esc(ch.label)} (${esc(ch.key_hint || "***")})${badge}${concBadge}
      </button>`;
  }).join("");
  $("#models-channels-row").innerHTML = `<span class="hint">已存渠道：</span>${chips}
    <button type="button" class="chip md-ch-btn" data-cid="__new__" aria-pressed="${activeCid === "__new__"}">+ 新建 API 链接</button>`;

  $("#md-url").value = modelUi.draftUrl[scope] || "";
  $("#md-key").value = modelUi.draftKey[scope] || "";
  $("#md-concurrency-wrap").style.display = scope === "wiki" ? "grid" : "none";
  if (scope === "wiki") $("#md-concurrency").value = modelUi.draftConc || "";
  $("#md-filter").value = modelUi.filter[scope] || "";
  if (!modelUi.discovering && !modelUi.probing) {
    $("#md-status").textContent = modelUi.statusText[scope] || "";
  }
  $("#models-exec-hint").textContent = scope === "wiki"
    ? "拉取与测速由 JKS 内网执行（可连内网地址与本地反代）"
    : "拉取与测速由 Gateway 公网节点执行";

  const targetsHtml = scope === "wiki"
    ? `<span class="hint">勾选加入：</span>
       <button type="button" class="btn md-add-pool" data-pool="main" style="padding:3px 8px;font-size:12px">+ 主问答 (main)</button>
       <button type="button" class="btn md-add-pool" data-pool="subagents" style="padding:3px 8px;font-size:12px">+ 子代理 (subagents)</button>
       <button type="button" class="btn md-add-pool" data-pool="nightly_audit" style="padding:3px 8px;font-size:12px">+ 夜间巡检</button>`
    : `<span class="hint">勾选加入：</span>` + Object.keys(lastGatewayModelsCfg?.pools || {}).map((pn) =>
       `<button type="button" class="btn md-add-pool" data-pool="${esc(pn)}" style="padding:3px 8px;font-size:12px">+ 池 ${esc(pn)}</button>`).join("");
  $("#md-add-targets").innerHTML = targetsHtml;

  const list = modelUi.discovered[scope] || [];
  const wrap = $("#md-results-wrap");
  wrap.hidden = !list.length;
  if (!list.length) return;
  const q = (modelUi.filter[scope] || "").trim().toLowerCase();
  const filtered = list.filter((m) => !q || m.id.toLowerCase().includes(q));
  $("#md-count").textContent = `可用端点 ${filtered.length}/${list.length} 个`;
  const probes = modelUi.probes[scope] || {};
  const checkedSet = modelUi.checked[scope];
  $("#md-list").innerHTML = filtered.map((m) => {
    const p = probes[m.id];
    const errShort = p && !p.ok && p.error ? String(p.error).replace(/^HTTP\s+/, "").slice(0, 26) : "";
    const probeBadge = p
      ? (p.ok
        ? `<span style="color:var(--ok);font-family:monospace;font-size:11px">${p.rtt_ms}ms · ${esc(protoShort(p.provider))}</span>`
        : `<span style="color:var(--bad);font-size:11px" title="${esc(p.error)}">失败${errShort ? `(${esc(errShort)})` : ""}</span>`)
      : `<span class="hint" style="font-size:11px">${esc(protoShort(m.suggested_provider))}</span>`;
    return `
      <label style="display:flex;align-items:center;justify-content:space-between;gap:6px;padding:5px 8px;background:#fff;border:1px solid var(--line);border-radius:4px;cursor:pointer;font-size:12px">
        <span style="display:flex;align-items:center;gap:6px;min-width:0">
          <input type="checkbox" class="md-item-chk" data-id="${esc(m.id)}" ${checkedSet.has(m.id) ? "checked" : ""}>
          <span style="font-family:monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(m.id)}</span>
        </span>
        <span style="flex-shrink:0">${probeBadge}</span>
      </label>`;
  }).join("");
}

function syncScopeVisibility() {
  const hasGw = Boolean(lastGatewayModelsCfg?.pools && Object.keys(lastGatewayModelsCfg.pools).length);
  const wikiPools = lastWikiModelsCfg?.pools || (lastWikiModelsCfg?.models?.length ? { main: lastWikiModelsCfg.models } : {});
  const hasWiki = Boolean((wikiPools.main || []).length || (wikiPools.subagents || []).length || (wikiPools.nightly_audit || []).length);
  if (modelUi.scope === "wiki" && !hasWiki && hasGw) modelUi.scope = "gateway";
  if (modelUi.scope === "gateway" && !hasGw && hasWiki) modelUi.scope = "wiki";
  document.querySelectorAll("#models-scope-tabs input").forEach((inp) => {
    inp.checked = inp.value === modelUi.scope;
    inp.disabled = inp.value === "wiki" ? !hasWiki : !hasGw;
  });
  $("#gateway-models-form").hidden = modelUi.scope !== "gateway" || !hasGw;
  $("#wiki-models-form").hidden = modelUi.scope !== "wiki" || !hasWiki;
  renderDiscoverArea();
}

function renderAllModels(wikiCfg, gwCfg, { forceWiki = false, forceGw = false } = {}) {
  if (wikiCfg) {
    lastWikiModelsCfg = wikiCfg;
    if (wikiCfg.discovered_cache) modelUi.cache.wiki = wikiCfg.discovered_cache;
  }
  if (gwCfg) {
    lastGatewayModelsCfg = gwCfg;
    if (gwCfg.discovered_cache) modelUi.cache.gateway = gwCfg.discovered_cache;
  }

  const box = $("#wiki-models-control");
  const hasGw = Boolean(lastGatewayModelsCfg?.pools && Object.keys(lastGatewayModelsCfg.pools).length);
  const wikiPools = lastWikiModelsCfg?.pools || (lastWikiModelsCfg?.models?.length ? { main: lastWikiModelsCfg.models } : {});
  const hasWiki = Boolean((wikiPools.main || []).length || (wikiPools.subagents || []).length || (wikiPools.nightly_audit || []).length);
  if (!hasGw && !hasWiki) { box.hidden = true; return; }
  box.hidden = false;
  updateModelsBadge();

  if (hasGw && (!gatewayModelsLoaded || forceGw)) {
    const pools = lastGatewayModelsCfg.pools || {};
    const poolNames = Object.keys(pools);
    const roleMeta = [["planning", "AI 规划 (planning)"], ["chat", "日常对话 (chat)"], ["interpretation", "日志解读 (interpretation)"]];
    const routingHtml = lastGatewayModelsCfg.mode === "pools" ? `
      <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center">
        ${roleMeta.map(([role, label]) => `
          <label style="font-size:12px">${label}
            <select class="gw-route" data-role="${role}" style="margin-left:4px">
              ${poolNames.map((pn) => `<option value="${esc(pn)}" ${lastGatewayModelsCfg.routing?.[role] === pn ? "selected" : ""}>${esc(pn)}</option>`).join("")}
            </select>
          </label>`).join("")}
      </div>` : "";
    const strategies = lastGatewayModelsCfg.strategies || ["random", "fallback"];
    const poolsHtml = poolNames.map((pn) => {
      const p = pools[pn];
      const tmo = p.timeout_seconds ? ` · 超时 ${p.timeout_seconds}s` : "";
      return `
        <div data-pool-block="${esc(pn)}" style="padding:6px 8px;background:var(--paper);border-radius:6px;display:grid;gap:6px">
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px">
            <strong>池: ${esc(pn)}</strong>
            <label>调度策略
              <select class="gw-strategy" data-pool="${esc(pn)}">
                ${strategies.map((s) => `<option value="${esc(s)}" ${p.strategy === s ? "selected" : ""}>${esc(s)}</option>`).join("")}
              </select>
            </label>
            <span class="hint">${esc(tmo)}</span>
          </div>
          <div class="pool-rows" style="display:grid;gap:6px">${renderModelRows(pn, p.models || [])}</div>
        </div>`;
    }).join("");
    $("#gateway-models-body").innerHTML = routingHtml + poolsHtml;
    gatewayModelsLoaded = true;
  }

  if (hasWiki && (!wikiModelsLoaded || forceWiki)) {
    const poolLabels = [
      ["main", "主问答模型 (main)", "按优先级从高到低尝试"],
      ["subagents", "查证子代理 (subagents)", "高优先与启用模型参与并发查证轮询"],
      ["nightly_audit", "夜间巡检 (nightly_audit)", "未单独配置时自动复用「查证子代理」池"],
    ];
    $("#wiki-models-list").innerHTML = poolLabels.map(([key, title, hint]) => {
      const list = wikiPools[key] || [];
      const body = list.length
        ? renderModelRows(key, list)
        : `<div class="hint empty-pool-note" style="font-size:12px">${key === "nightly_audit" ? "当前未单独配置，自动复用「查证子代理 (subagents)」模型池。" : "暂无模型，请从上方拉取后加入。"}</div>`;
      return `
        <div data-pool-block="${key}" data-keep-empty="${key === "nightly_audit" ? "1" : "0"}" style="padding:6px 8px;background:var(--paper);border-radius:6px;display:grid;gap:6px">
          <div style="font-size:12px"><strong>${title}</strong> <span class="hint">${hint}</span></div>
          <div class="pool-rows" style="display:grid;gap:6px">${body}</div>
        </div>`;
    }).join("");
    renderWikiChannelLimits();
    const emb = lastWikiModelsCfg?.embedding_model || "";
    const embNote = $("#wiki-embedding-note");
    embNote.hidden = !emb;
    if (emb) embNote.textContent = `向量检索模型（只读）：${emb}（更换需内网全量重建向量索引）`;
    wikiModelsLoaded = true;
  }
  syncScopeVisibility();
}

function renderWikiChannelLimits() {
  const box = $("#wiki-channel-limits");
  if (!box) return;
  const existingVals = {};
  box.querySelectorAll(".wc-limit").forEach((inp) => { existingVals[inp.dataset.cid] = inp.value; });
  const stored = (lastWikiModelsCfg?.channels || []).map((ch) => ({
    channel_id: ch.channel_id,
    label: ch.label || ch.endpoint || ch.channel_id,
    key_hint: ch.key_hint || "***",
    concurrency: ch.concurrency || "",
  }));
  const staged = Object.entries(modelUi.newChannels.wiki || {}).map(([cid, ch]) => ({
    channel_id: cid,
    label: ch.label || ch.endpoint || cid,
    key_hint: "新渠道",
    concurrency: ch.concurrency || "",
  }));
  const allChannels = [...stored, ...staged];
  if (!allChannels.length) { box.hidden = true; return; }
  box.hidden = false;
  const rowsHtml = allChannels.map((ch) => {
    const val = Object.hasOwn(existingVals, ch.channel_id) ? existingVals[ch.channel_id] : (ch.concurrency ? String(ch.concurrency) : "");
    return `
      <label style="display:flex;align-items:center;gap:6px;font-size:12px;background:#fff;padding:4px 8px;border:1px solid var(--line);border-radius:4px">
        <span>${esc(ch.label)} <span class="hint">(${esc(ch.key_hint)})</span></span>
        <input type="number" class="wc-limit" data-cid="${esc(ch.channel_id)}" value="${esc(val)}" min="1" max="128" placeholder="不限" style="width:68px;padding:3px 6px;border:1px solid var(--line);border-radius:4px">
      </label>`;
  }).join("");
  box.innerHTML = `
    <div style="font-size:12px"><strong>API 渠道并发额度</strong> <span class="hint" id="wiki-conc-summary"></span></div>
    <div style="display:flex;flex-wrap:wrap;gap:6px">${rowsHtml}</div>`;
  updateWikiConcSummary();
}

function updateWikiConcSummary() {
  const el = $("#wiki-conc-summary");
  if (!el) return;
  const workerCap = Number(lastWikiModelsCfg?.worker_concurrency || 12);
  const limits = {};
  $("#wiki-channel-limits")?.querySelectorAll(".wc-limit").forEach((inp) => {
    const n = Number(inp.value);
    if (inp.value.trim() && Number.isInteger(n) && n >= 1) limits[inp.dataset.cid] = Math.min(128, n);
  });
  const mainBlock = $("#wiki-models-form")?.querySelector('[data-pool-block="main"]');
  const enabledCids = new Set(
    [...(mainBlock?.querySelectorAll(".wiki-model-row") || [])]
      .filter((r) => r.querySelector(".wm-enabled")?.checked)
      .map((r) => r.dataset.channelId || "")
  );
  let effectiveCap = workerCap;
  if (enabledCids.size) {
    let sumCap = 0;
    let hasUnlimited = false;
    enabledCids.forEach((cid) => {
      if (limits[cid]) sumCap += limits[cid];
      else hasUnlimited = true;
    });
    if (!hasUnlimited) effectiveCap = Math.min(workerCap, sumCap);
  }
  el.textContent = `Worker 槽位 ${workerCap}；当前主问答最多同时领取 ${effectiveCap} 条（留空=不限，总上限受 ${workerCap} 制约）`;
}
let routingMode = null;
let routingSaving = false;
let routingGroupsLoaded = false;
function setRoutingGroups(groups, hints = {}) {
  $("#routing-groups").elements.wiki.value = Object.keys(groups)
    .filter((id) => groups[id] === "wiki")
    .map((id) => (hints && hints[id] ? `${id} ${hints[id]}` : id))
    .join("\n");
  $("#routing-groups").elements.operations.value = Object.keys(groups)
    .filter((id) => groups[id] === "operations")
    .join("\n");
  routingGroupsLoaded = true;
}
function setRoutingMode(mode) {
  const label = { planner: "原 AI 规划", wiki_group: "按群分流" };
  routingMode = mode === "planner" || mode === "wiki_group" ? mode : null;
  $("#routing-control").hidden = !routingMode;
  $("#routing-toggle").disabled = !routingMode || routingSaving;
  if (!routingMode) return;
  $("#routing-status").textContent = `消息分流：${label[routingMode]}`;
  $("#routing-toggle").textContent = `切换为${label[routingMode === "planner" ? "wiki_group" : "planner"]}`;
}

function setMode(mode) {
  document.querySelectorAll('#mode input').forEach((i) => { i.checked = i.value === mode; });
  $("#mode-hint").textContent = MODE_HINT[mode] || "";
}

function emptyBox(kind) {
  const [title, hint] = EMPTY[kind];
  return `<div class="state-box"><p>${title}</p><p class="hint">${hint}</p></div>`;
}

function renderPager() {
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  $("#pager").hidden = state.tab === "kbbackup" || total <= PAGE_SIZE;
  $("#page-info").textContent = `第 ${state.page} / ${pages} 页，共 ${total} 条`;
  $("#prev").disabled = state.page <= 1;
  $("#next").disabled = state.page >= pages;
}

/* ---------------- templates ---------------- */
function renderTemplates(patterns) {
  if (!patterns.length) { $("#content").innerHTML = emptyBox(state.tab); return; }
  $("#content").innerHTML = patterns.map((p) => {
    const script = p.script_path.split("/").pop() || "（无脚本）";
    const review = state.tab === "candidate"
      ? '<button class="btn primary" data-act="approve">通过</button>'
      : '<button class="btn" data-act="revert">退回待审核</button>';
    return `
    <article class="tpl" data-id="${p.pattern_id}">
      <div class="tpl-head">
        <label class="check" title="选择"><input type="checkbox" class="pick" value="${p.pattern_id}" aria-label="选择 ${esc(script)}"></label>
        <span class="script">${esc(script)}</span>
        <span class="tag">${esc(p.failure_category)}</span>
        <dl class="facts">
          <div><dt>命中</dt><dd>${p.hit_count} 次</dd></div>
          <div><dt>首次出现</dt><dd>${fmt(p.first_seen_at)}</dd></div>
          <div><dt>最近出现</dt><dd>${fmt(p.last_seen_at)}</dd></div>
          ${p.approved_at ? `<div><dt>审批于</dt><dd>${fmt(p.approved_at)}</dd></div>` : ""}
        </dl>
      </div>
      <p class="reason">失败原因：${esc(p.normalized_reason) || "（无）"}</p>
      <pre class="lines">${esc(p.key_error_lines.join("\n")) || "（没有提取到关键错误行）"}</pre>
      <div class="field-label"><span>诊断（卡片上展示给组员）</span><span class="dirty" hidden>未保存</span></div>
      <textarea class="diagnosis" aria-label="诊断">${esc(p.diagnosis)}</textarea>
      <div class="tpl-foot">
        <div class="verdict">
          <span>结果判定</span>
          <div class="segmented" role="radiogroup" aria-label="结果判定">
            <label><input type="radio" name="v-${p.pattern_id}" value="failure" ${p.outcome !== "warning" ? "checked" : ""}><span>执行失败</span></label>
            <label><input type="radio" name="v-${p.pattern_id}" value="warning" ${p.outcome === "warning" ? "checked" : ""}><span>执行成功，状态存疑</span></label>
          </div>
          <span class="verdict-note">仅查询类脚本、模板通过后生效</span>
        </div>
        <div class="actions">
          <button class="btn" data-act="rewrite" title="把你在诊断里补充的原因当作已确认事实，让 AI 重写成统一格式；结果填回编辑框，需你确认后保存">AI 按人工说明重写</button>
          <button class="btn" data-act="save" disabled>保存诊断</button>
          ${review}
          <button class="btn danger" data-act="delete">删除</button>
        </div>
      </div>
      <details class="more">
        <summary>出现范围（${p.seen_scopes.length}）与最近执行</summary>
        <h4>出现过的范围</h4>
        <pre class="lines">${esc(p.seen_scopes.join("\n")) || "–"}</pre>
        <h4>最近执行</h4>
        <div class="samples">点开后加载…</div>
      </details>
    </article>`;
  }).join("");
}

function selectedIds() { return [...document.querySelectorAll(".pick:checked")].map((c) => Number(c.value)); }
function updateBatchButtons() {
  const n = selectedIds().length;
  [["#batch-approve", "通过所选"], ["#batch-revert", "退回所选"], ["#batch-delete", "删除所选"]].forEach(([sel, label]) => {
    $(sel).disabled = n === 0;
    $(sel).textContent = n ? `${label}（${n}）` : label;
  });
  document.querySelectorAll(".tpl").forEach((el) => {
    el.dataset.selected = el.querySelector(".pick")?.checked ? "true" : "false";
  });
}

async function act(ids, action) {
  if (!ids.length) return;
  if (action === "delete" && !confirm(`删除 ${ids.length} 条模板？同类错误下次出现时会重新交给 AI 分析。`)) return;
  try {
    const r = await api("POST", "/api/patterns/batch", { ids, action });
    toast({ approve: "已通过", revert: "已退回待审核", delete: "已删除" }[action] + ` ${r.changed} 条`);
    ids.forEach((id) => dirty.delete(id));
    invalidateTemplates();
    await load();
  } catch (err) { toast(`操作失败：${err.message}`, true); }
}

$("#content").addEventListener("input", (e) => {
  if (!e.target.classList.contains("diagnosis")) return;
  const item = e.target.closest(".tpl");
  const id = Number(item.dataset.id);
  const changed = e.target.value !== e.target.defaultValue;
  if (changed) dirty.add(id); else dirty.delete(id);
  e.target.dataset.dirty = changed ? "true" : "false";
  item.querySelector(".dirty").hidden = !changed;
  item.querySelector('[data-act="save"]').disabled = !changed;
});

$("#content").addEventListener("change", async (e) => {
  if (e.target.classList.contains("pick")) { updateBatchButtons(); return; }
  if (e.target.type === "radio" && e.target.closest(".verdict")) {
    const id = Number(e.target.closest(".tpl").dataset.id);
    try {
      await api("PUT", `/api/patterns/${id}/outcome`, { outcome: e.target.value });
      invalidateTemplates();
      toast(e.target.value === "warning" ? "已改为：执行成功，状态存疑" : "已改为：执行失败");
    } catch (err) { toast(`保存失败：${err.message}`, true); }
  }
});

$("#content").addEventListener("click", async (e) => {
  const button = e.target.closest("button[data-act]");
  if (!button) return;
  const item = button.closest(".tpl");
  const id = Number(item.dataset.id);
  const action = button.dataset.act;
  if (action === "save") {
    const area = item.querySelector(".diagnosis");
    try {
      await api("PUT", `/api/patterns/${id}`, { diagnosis: area.value });
      area.defaultValue = area.value;
      area.dataset.dirty = "false";
      item.querySelector(".dirty").hidden = true;
      button.disabled = true;
      dirty.delete(id);
      invalidateTemplates();
      toast("诊断已保存");
    } catch (err) { toast(`保存失败：${err.message}`, true); }
    return;
  }
  if (action === "rewrite") {
    const area = item.querySelector(".diagnosis");
    const label = button.textContent;
    button.disabled = true; button.textContent = "AI 重写中…";
    try {
      const r = await api("POST", `/api/patterns/${id}/rewrite`, { diagnosis: area.value });
      area.value = r.diagnosis;
      area.dispatchEvent(new Event("input", { bubbles: true }));  // marks unsaved, enables 保存诊断
      toast(`已按你的说明重写（${r.model || "AI"}），确认无误后点「保存诊断」`);
    } catch (err) { toast(`重写失败：${err.message}`, true); }
    finally { button.disabled = false; button.textContent = label; }
    return;
  }
  if (dirty.has(id) && action !== "delete" && !confirm("这条诊断还没保存，确定继续？")) return;
  await act([id], action);
});

$("#content").addEventListener("toggle", async (e) => {
  const d = e.target;
  if (!d.classList || !d.classList.contains("more") || !d.open) return;
  const box = d.querySelector(".samples");
  if (box.dataset.loaded) return;
  try {
    const id = Number(d.closest(".tpl").dataset.id);
    const s = (await api("GET", `/api/patterns/${id}/samples`)).samples;
    box.innerHTML = s.length
      ? s.map((a) => `<div class="sample"><div class="meta">${fmt(a.created_at)}，${esc(SOURCE[a.report_source] || a.report_source)}</div><pre class="lines">${esc(a.summary_text)}</pre></div>`).join("")
      : '<p class="hint">执行记录已过保留期。</p>';
    box.dataset.loaded = "1";
  } catch (err) { box.textContent = `加载失败：${err.message}`; }
}, true);

/* ---------------- executions ---------------- */
function renderExecutions(rows) {
  if (!rows.length) { $("#content").innerHTML = emptyBox("executions"); return; }
  const body = rows.map((r) => {
    const planning = r.planning_model
      ? `${esc(r.planning_model)}<span class="sub">${(r.planning_ms / 1000).toFixed(1)} 秒，${r.planning_calls} 次调用</span>` : "–";
    const reading = r.model_name
      ? `${esc(r.model_name)}<span class="sub">${(r.elapsed_ms / 1000).toFixed(1)} 秒</span>` : "–";
    const readingNote = r.interpretation_status && r.interpretation_status !== "done"
      ? `<span class="sub">研读：${esc(r.interpretation_status)}${r.error_kind ? "，" + esc(r.error_kind) : ""}</span>` : "";
    return `
      <tr class="row" data-message-id="${esc(r.message_id)}" data-state="${esc(r.terminal_status)}" data-source="${esc(r.report_source)}" tabindex="0" aria-expanded="false">
        <td class="when">${fmt(r.created_at)}</td>
        <td class="request">${esc(r.request_text) || "–"}<span class="sub">${esc(r.user_name || r.user_id) || ""}</span></td>
        <td>${planning}</td>
        <td><span class="state ${esc(r.terminal_status)}">${STATUS[r.terminal_status] || esc(r.terminal_status)}</span></td>
        <td>${esc(SOURCE[r.report_source] || r.report_source)}${readingNote}</td>
        <td>${reading}</td>
        <td class="chev">展开</td>
      </tr>
      <tr class="detail" hidden><td colspan="7" aria-live="polite"></td></tr>`;
  }).join("");
  $("#content").innerHTML = `<div class="table-wrap"><table class="exec">
    <thead><tr><th>时间</th><th>请求与发起人</th><th>需求分析</th><th>终态</th><th>说明来源</th><th>结果研读</th><th></th></tr></thead>
    <tbody>${body}</tbody></table></div>`;
}

async function toggleRow(row) {
  const detail = row.nextElementSibling;
  const open = detail.hidden;
  detail.hidden = !open;
  row.setAttribute("aria-expanded", String(open));
  row.querySelector(".chev").textContent = open ? "收起" : "展开";
  if (!open || detail.dataset.status) return;

  const cell = detail.cells[0];
  detail.dataset.status = "loading";
  cell.textContent = "正在加载执行明细…";
  try {
    const data = await api("GET", `/api/executions/${encodeURIComponent(row.dataset.messageId)}`);
    cell.innerHTML = (data.ai_summary ? `<h4>AI 说明</h4><pre class="lines">${esc(data.ai_summary)}</pre>` : "")
      + `<h4>执行明细</h4><pre class="lines">${esc(data.summary_text)}</pre>`;
    detail.dataset.status = "loaded";
  } catch (err) {
    cell.textContent = `加载失败：${err.message}。可收起后重新展开。`;
    delete detail.dataset.status;
  }
}
$("#content").addEventListener("click", (e) => { const row = e.target.closest("tr.row"); if (row) toggleRow(row); });
$("#content").addEventListener("keydown", (e) => {
  const row = e.target.closest && e.target.closest("tr.row");
  if (row && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); toggleRow(row); }
});

/* ---------------- chrome ---------------- */
document.querySelectorAll("nav.tabs a").forEach((a) => a.addEventListener("click", (e) => {
  e.preventDefault();
  if (a.dataset.tab === state.tab || !confirmDiscard()) return;
  state = { tab: a.dataset.tab, filter: DEFAULT_FILTER[a.dataset.tab] || "", page: 1 };
  load();
}));
$("#refresh").onclick = () => { if (confirmDiscard()) load({ force: true }); };
$("#prev").onclick = () => { if (confirmDiscard()) { state.page -= 1; load(); } };
$("#next").onclick = () => { if (confirmDiscard()) { state.page += 1; load(); } };
$("#select-all").onchange = (e) => { document.querySelectorAll(".pick").forEach((c) => { c.checked = e.target.checked; }); updateBatchButtons(); };
$("#batch-approve").onclick = () => act(selectedIds(), "approve");
$("#batch-revert").onclick = () => act(selectedIds(), "revert");
$("#batch-delete").onclick = () => act(selectedIds(), "delete");
$("#routing-toggle").onclick = async () => {
  if (!routingMode || routingSaving) return;
  const next = routingMode === "planner" ? "wiki_group" : "planner";
  routingSaving = true;
  $("#routing-toggle").disabled = true;
  summaryRequest = null;
  try {
    const result = await api("PUT", "/api/settings/message-routing-mode", { mode: next });
    setRoutingMode(result.message_routing_mode);
    toast("消息分流策略已切换，对后续处理的消息生效。");
  } catch (err) {
    toast(`切换失败：${err.message}`, true);
  } finally {
    routingSaving = false;
    setRoutingMode(routingMode);
    summaryRequest = null;
    loadSummary();
  }
};
$("#routing-groups").onsubmit = async (event) => {
  event.preventDefault();
  if (!routingGroupsLoaded || routingSaving) return;
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  const payload = {
    wiki: form.elements.wiki.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
    operations: form.elements.operations.value.split(/\s+/).filter(Boolean),
  };
  routingSaving = true;
  button.disabled = true;
  setRoutingMode(routingMode);
  try {
    const result = await api("PUT", "/api/settings/message-routing-groups", payload);
    setRoutingGroups(result.message_routing_groups, result.wiki_group_hints || {});
    toast(result.recomputed_audit_items > 0
      ? `群线路已保存，已自动重算 ${result.recomputed_audit_items} 条未分组巡检归属。`
      : "群线路已保存。");
  } catch (err) {
    toast(`保存失败：${err.message}`, true);
  } finally {
    routingSaving = false;
    button.disabled = false;
    setRoutingMode(routingMode);
    summaryRequest = null;
    loadSummary();
  }
};
$("#audit-notify-form").onsubmit = async (event) => {
  event.preventDefault();
  if (auditNotifySaving) return;
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  const chatIds = form.elements.chat_ids.value.split(/\s+/).filter(Boolean);
  auditNotifySaving = true;
  button.disabled = true;
  try {
    const res = await api("PUT", "/api/team-kb/audit/notify-chats", { chat_ids: chatIds });
    setAuditNotifyChats(res.notify_chats);
    toast(`已保存 ${res.notify_chats.length} 个夜间巡检推送群。`);
    invalidateAll();
  } catch (err) {
    toast(`保存失败：${err.message}`, true);
  } finally {
    auditNotifySaving = false;
    button.disabled = false;
    summaryRequest = null;
    loadSummary();
  }
};
$("#models-scope-tabs").addEventListener("change", (event) => {
  const inp = event.target.closest("input[name='models-scope']");
  if (!inp) return;
  modelUi.scope = inp.value;
  syncScopeVisibility();
});
$("#md-url").addEventListener("input", (event) => { modelUi.draftUrl[modelUi.scope] = event.target.value; });
$("#md-key").addEventListener("input", (event) => { modelUi.draftKey[modelUi.scope] = event.target.value; });
$("#md-concurrency").addEventListener("input", (event) => {
  modelUi.draftConc = event.target.value;
  const cid = modelUi.selectedChannel.wiki;
  if (cid && cid !== "__new__") {
    const inp = $(`#wiki-channel-limits .wc-limit[data-cid="${CSS.escape(cid)}"]`);
    if (inp) { inp.value = event.target.value; updateWikiConcSummary(); }
  }
});
$("#wiki-models-form").addEventListener("input", (event) => {
  const lim = event.target.closest(".wc-limit");
  if (!lim) return;
  if (lim.dataset.cid === modelUi.selectedChannel.wiki) {
    modelUi.draftConc = lim.value;
    $("#md-concurrency").value = lim.value;
  }
  updateWikiConcSummary();
});
$("#wiki-models-form").addEventListener("change", (event) => {
  if (event.target.closest(".wm-enabled")) updateWikiConcSummary();
});
$("#md-filter").addEventListener("input", (event) => { modelUi.filter[modelUi.scope] = event.target.value; renderDiscoverArea(); });
$("#md-list").addEventListener("change", (event) => {
  const chk = event.target.closest(".md-item-chk");
  if (!chk) return;
  const set = modelUi.checked[modelUi.scope];
  if (chk.checked) set.add(chk.dataset.id); else set.delete(chk.dataset.id);
});
$("#models-discover-box").addEventListener("click", async (event) => {
  const scope = modelUi.scope;
  const chBtn = event.target.closest(".md-ch-btn");
  if (chBtn) {
    const cid = chBtn.dataset.cid;
    modelUi.selectedChannel[scope] = cid;
    modelUi.draftKey[scope] = "";
    if (cid === "__new__") {
      modelUi.draftUrl[scope] = "";
      if (scope === "wiki") modelUi.draftConc = "";
    } else {
      const ch = currentChannelsFor(scope).find((c) => c.channel_id === cid);
      modelUi.draftUrl[scope] = ch?.endpoint || "";
      if (scope === "wiki") {
        const limInp = $(`#wiki-channel-limits .wc-limit[data-cid="${CSS.escape(cid)}"]`);
        modelUi.draftConc = limInp ? limInp.value : (ch?.concurrency ? String(ch.concurrency) : "");
      }
    }
    modelUi.checked[scope].clear();
    applyCachedSelection(scope);
    renderDiscoverArea();
    return;
  }
  const addBtn = event.target.closest(".md-add-pool");
  if (addBtn) {
    const targetPool = addBtn.dataset.pool;
    const selected = [...modelUi.checked[scope]];
    if (!selected.length) { toast("请先勾选要添加的模型", true); return; }
    const form = scope === "wiki" ? $("#wiki-models-form") : $("#gateway-models-form");
    const block = form.querySelector(`[data-pool-block="${targetPool}"]`);
    const rowsWrap = block?.querySelector(".pool-rows");
    if (!block || !rowsWrap) return;

    const cid = modelUi.selectedChannel[scope];
    const urlVal = $("#md-url").value.trim();
    const keyVal = $("#md-key").value.trim();
    const storedCh = cid !== "__new__" ? currentChannelsFor(scope).find((c) => c.channel_id === cid) : null;
    const needNewCh = !storedCh || Boolean(keyVal) || (urlVal && urlVal.replace(/\/+$/, "") !== (storedCh.endpoint || "").replace(/\/+$/, ""));
    let useCid = cid;
    let useSource = storedCh?.label || "";
    if (needNewCh) {
      if (!urlVal || !keyVal) { toast("新建或更换地址时需填写完整 API 链接与 API Key", true); return; }
      useCid = `new_${++newChannelSeq}`;
      try { useSource = new URL(urlVal).host; } catch { useSource = urlVal; }
      const rawConc = Number($("#md-concurrency")?.value || "");
      modelUi.newChannels[scope][useCid] = {
        endpoint: urlVal, api_key: keyVal, label: useSource,
        ...(scope === "wiki" && Number.isInteger(rawConc) && rawConc >= 1 ? { concurrency: Math.min(128, rawConc) } : {}),
      };
    }
    const existingRows = [...rowsWrap.querySelectorAll(".wiki-model-row")];
    const maxPrio = Math.max(95, ...existingRows.map((r) => Number(r.querySelector(".wm-prio").value) || 0));
    const emptyNote = rowsWrap.querySelector(".empty-pool-note");
    if (emptyNote) emptyNote.remove();

    let added = 0;
    const probes = modelUi.probes[scope] || {};
    selected.forEach((mid) => {
      const dup = [...rowsWrap.querySelectorAll(".wiki-model-row")].some(
        (r) => r.dataset.model === mid && (r.dataset.channelId || "") === useCid
      );
      if (dup) return;
      const dMeta = (modelUi.discovered[scope] || []).find((d) => d.id === mid);
      const prov = probes[mid]?.provider || dMeta?.suggested_provider || "openai_compatible";
      const html = renderModelRows(targetPool, [{
        model: mid, enabled: true, priority: maxPrio + 5 + added,
        channel_id: useCid, source: useSource, provider: prov,
      }]);
      rowsWrap.insertAdjacentHTML("afterbegin", html);
      added += 1;
    });
    if (scope === "wiki") renderWikiChannelLimits();
    toast(added ? `已将 ${added} 个模型加入 ${targetPool}，请记得点击保存` : "所选模型已在该池中");
    return;
  }
});
$("#md-fetch").addEventListener("click", async () => {
  if (modelUi.discovering) return;
  const scope = modelUi.scope;
  const cid = modelUi.selectedChannel[scope];
  const urlVal = $("#md-url").value.trim();
  const keyVal = $("#md-key").value.trim();
  const apiPath = scope === "wiki" ? "/api/team-kb/models/discover" : "/api/gateway/models/discover";
  modelUi.discovering = true;
  $("#md-fetch").disabled = true;
  $("#md-status").textContent = scope === "wiki" ? "正在通过 JKS 内网拉取 /v1/models…" : "正在从 Gateway 拉取 /v1/models…";
  try {
    const res = await api("POST", apiPath, {
      channel_id: cid === "__new__" ? "" : cid,
      base_url: urlVal,
      api_key: keyVal,
    });
    modelUi.discovered[scope] = res.models || [];
    modelUi.checked[scope].clear();
    modelUi.probes[scope] = res.probes || {};
    if (res.cache_key) {
      modelUi.cache[scope][res.cache_key] = {
        cache_key: res.cache_key,
        endpoint: res.endpoint,
        fetched_at: res.fetched_at || Math.floor(Date.now() / 1000),
        models: modelUi.discovered[scope],
        probes: modelUi.probes[scope],
      };
    }
    modelUi.statusText[scope] = `已从 ${res.endpoint} 拉取到 ${modelUi.discovered[scope].length} 个模型（已缓存）`;
    $("#md-status").textContent = modelUi.statusText[scope];
    renderDiscoverArea();
  } catch (err) {
    modelUi.statusText[scope] = `拉取失败：${err.message}`;
    $("#md-status").textContent = modelUi.statusText[scope];
    toast(`拉取失败：${err.message}`, true);
  } finally {
    modelUi.discovering = false;
    $("#md-fetch").disabled = false;
  }
});
$("#md-probe").addEventListener("click", async () => {
  if (modelUi.probing) return;
  const scope = modelUi.scope;
  const selected = [...modelUi.checked[scope]].slice(0, 10);
  if (!selected.length) { toast("请先勾选要测试的模型（每次最多 10 个）", true); return; }
  const cid = modelUi.selectedChannel[scope];
  const apiPath = scope === "wiki" ? "/api/team-kb/models/probe" : "/api/gateway/models/probe";
  modelUi.probing = true;
  $("#md-probe").disabled = true;
  $("#md-status").textContent = `正在测试 ${selected.length} 个模型连通性…`;
  try {
    const res = await api("POST", apiPath, {
      channel_id: cid === "__new__" ? "" : cid,
      base_url: $("#md-url").value.trim(),
      api_key: $("#md-key").value.trim(),
      models: selected,
    });
    (res.results || []).forEach((r) => { modelUi.probes[scope][r.model] = r; });
    if (res.cache_key && modelUi.cache[scope][res.cache_key]) {
      modelUi.cache[scope][res.cache_key].probes = res.probes || modelUi.probes[scope];
    }
    const okCount = (res.results || []).filter((r) => r.ok).length;
    modelUi.statusText[scope] = `测速完成：${okCount}/${(res.results || []).length} 个可用（已缓存）`;
    $("#md-status").textContent = modelUi.statusText[scope];
    renderDiscoverArea();
  } catch (err) {
    modelUi.statusText[scope] = `测速失败：${err.message}`;
    $("#md-status").textContent = modelUi.statusText[scope];
    toast(`测速失败：${err.message}`, true);
  } finally {
    modelUi.probing = false;
    $("#md-probe").disabled = false;
  }
});
$("#wiki-models-control").addEventListener("click", (event) => {
  const topBtn = event.target.closest(".wm-top");
  if (topBtn) {
    const row = topBtn.closest(".wiki-model-row");
    const block = row?.closest("[data-pool-block]");
    if (!row || !block) return;
    const rows = [...block.querySelectorAll(".wiki-model-row")];
    const maxPrio = Math.max(0, ...rows.map((r) => Number(r.querySelector(".wm-prio").value) || 0));
    row.querySelector(".wm-enabled").checked = true;
    row.querySelector(".wm-prio").value = String(maxPrio + 5);
    return;
  }
  const delBtn = event.target.closest(".wm-del");
  if (delBtn) {
    const row = delBtn.closest(".wiki-model-row");
    const block = row?.closest("[data-pool-block]");
    if (!row || !block) return;
    const poolKey = block.dataset.poolBlock;
    const remaining = [...block.querySelectorAll(".wiki-model-row")].filter((r) => r !== row);
    if (block.dataset.keepEmpty !== "1" && !remaining.some((r) => r.querySelector(".wm-enabled").checked)) {
      toast("该池至少保留 1 个启用模型，请先添加替补再移除", true);
      return;
    }
    row.remove();
    if (poolKey === "main") updateWikiConcSummary();
    if (!remaining.length) {
      block.querySelector(".pool-rows").innerHTML = `<div class="hint empty-pool-note" style="font-size:12px">${poolKey === "nightly_audit" ? "当前未单独配置，自动复用「查证子代理 (subagents)」模型池。" : "暂无模型"}</div>`;
    }
  }
});
$("#gateway-models-form").onsubmit = async (event) => {
  event.preventDefault();
  if (gatewayModelsSaving) return;
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  const routing = {};
  form.querySelectorAll(".gw-route").forEach((sel) => { routing[sel.dataset.role] = sel.value; });
  const rawPools = collectPoolRows(form);
  const newCh = modelUi.newChannels.gateway;
  const pools = {};
  form.querySelectorAll("[data-pool-block]").forEach((block) => {
    const key = block.dataset.poolBlock;
    const strategySel = block.querySelector(".gw-strategy");
    const items = (rawPools[key] || []).map((item) => {
      const nc = item.channel_id && newCh[item.channel_id];
      return nc ? { ...item, base_url: nc.endpoint, api_key: nc.api_key } : item;
    });
    pools[key] = { strategy: strategySel ? strategySel.value : "fallback", models: items };
  });
  const payload = Object.keys(routing).length ? { routing, pools } : { pools };
  gatewayModelsSaving = true;
  button.disabled = true;
  try {
    const res = await api("PUT", "/api/gateway/models", payload);
    modelUi.newChannels.gateway = {};
    modelUi.selectedChannel.gateway = "";
    renderAllModels(null, res, { forceGw: true });
    toast("Gateway 模型配置已保存并实时热生效。");
  } catch (err) {
    toast(`保存失败：${err.message}`, true);
  } finally {
    gatewayModelsSaving = false;
    button.disabled = false;
    summaryRequest = null;
    loadSummary();
  }
};
$("#wiki-models-form").onsubmit = async (event) => {
  event.preventDefault();
  if (wikiModelsSaving) return;
  const form = event.currentTarget;
  const button = form.querySelector("button[type=submit]");
  const pools = collectPoolRows(form);
  const usedCids = new Set(Object.values(pools).flat().map((m) => m.channel_id).filter(Boolean));
  const newChannels = {};
  for (const [cid, entry] of Object.entries(modelUi.newChannels.wiki)) {
    if (usedCids.has(cid)) newChannels[cid] = { base_url: entry.endpoint, api_key: entry.api_key };
  }
  const body = Object.keys(newChannels).length ? { pools, new_channels: newChannels } : { pools };
  const channelConcurrency = {};
  form.querySelectorAll("#wiki-channel-limits .wc-limit").forEach((inp) => {
    const cid = inp.dataset.cid;
    const raw = inp.value.trim();
    if (!cid || !raw) return;
    const val = Number(raw);
    if (Number.isInteger(val) && val >= 1 && val <= 128) channelConcurrency[cid] = val;
  });
  body.channel_concurrency = channelConcurrency;
  wikiModelsSaving = true;
  button.disabled = true;
  try {
    const res = await api("PUT", "/api/team-kb/models", body);
    modelUi.newChannels.wiki = {};
    modelUi.selectedChannel.wiki = "";
    renderAllModels(res, null, { forceWiki: true });
    toast("Wiki 模型配置已保存，内网正在同步生效。");
  } catch (err) {
    toast(`保存失败：${err.message}`, true);
  } finally {
    wikiModelsSaving = false;
    button.disabled = false;
    summaryRequest = null;
    loadSummary();
  }
};
document.querySelectorAll("#mode input").forEach((input) => input.addEventListener("change", async () => {
  try {
    await api("PUT", "/api/settings/read-success-mode", { mode: input.value });
    summaryRequest = null;
    setMode(input.value);
    toast(input.value === "ai" ? "查询成功后：AI 解读日志" : "查询成功后：只发程序结果");
  } catch (err) { toast(`切换失败：${err.message}`, true); load({ force: true }); }
}));
window.addEventListener("hashchange", () => { readHash(); load(); });
window.addEventListener("beforeunload", (e) => { if (dirty.size) { e.preventDefault(); e.returnValue = ""; } });

readHash();
load();
</script>
</body>
</html>
"""
