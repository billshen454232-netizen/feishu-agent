from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response

from .ai_client import SwitchableAIClient, create_ai_client
from .config import ConfigError, describe_gateway_ai, load_config, resolve_gateway_channel, update_gateway_ai
from .model_discovery import ModelDiscoveryError, discover_models, probe_models_batch
from .conversation import ConversationStore
from .conversation_log import ConversationLog
from .access_auth import CloudflareAccessVerifier
from .admin_app import AdminServer, create_admin_app
from .ops_config_drafts import OpsConfigDraftStore
from .ops_config_simulator import OpsConfigSimulator
from .clear_notifier import ClearNotifier
from .plan_board import PlanStore
from .hotfix_thresholds import HotfixPlannerCatalog, ThresholdStore
from .execution_routes import ExecutionRouteStore
from .team_kb_reviews import ReviewError, TeamKbReviewStore, parse_review_item
from .team_kb_audit import AuditError, TeamKbAuditStore, build_nightly_report_card, parse_chat_ids
from .team_kb_questions import (
    ANSWER_TIMEOUT_SECONDS, CLAIM_TIMEOUT_SECONDS, CLAIMED_TIMEOUT_REPLY, MAX_ANSWER_CHARS,
    TABLE_QUESTION_SOURCE, TABLE_UNAVAILABLE, TEAM_KB_TIMEOUT_SECONDS, UNAVAILABLE_REPLY,
    QuestionError, TeamKbQuestionStore, format_reply, parse_answer,
)
from .baye_check import (
    BayeCheckCoordinator,
    build_followup_card,
    build_judge_prompt,
    parse_followup,
    parse_judgement,
    should_judge,
)
from . import qa_excel
from .qa_library import (
    ARCHIVE_STATUSES, CATEGORIES, DOMAIN_TEAM_KB, QA_CORRECTING, QA_DISMISSED,
    QA_IMPORTED, QA_PENDING, QA_STATUSES, TEAM_KB_CATEGORY, QaService, QaStateConflict, QaStore,
)
from .duty_queries import DutyQueries
from .event_handler import FeishuEventHandler
from .gmt_season import is_gmt_season_preview
from .gmt_server_tab import GMT_TAB_PATH
from .gvg_connection import GVG_QUERY_PATH, is_gvg_change_preview
from .gvg_topology import GVG_TOPOLOGY_MODES, GVG_TOPOLOGY_PATH
from .execution_report import ExecutionReportStore
from .feishu_client import FeishuClient
from .message_jobs import WORKER_REGIONS, ConfigStale, MessageJob, MessageJobStore
from .message_worker import MessageJobProcessor, MessageJobQueue, result_card_detail
from .muliu_executor import MuliuExecutor
from .muliu_firewall import MuliuFirewall
from .muliu_intent import MuliuIntentRouter
from .muliu_plan import MuliuPlanError, parse_plan
from .muliu_routing import MuliuPlanRouteResolver
from .muliu_catalog_index import CatalogRecallHintStore
from .muliu_planner import MuliuPlanner
from .muliu_script_catalog import BACKEND_BAYE_CHECK, MuliuScriptCatalog
from .muliu_worker import GatewayWorkerClient, MuliuWorker, WorkerEnvironmentStore
from .operation_message import build_execution_status_card, format_execution_result, mask_sensitive_operation_data
from .script_knowledge_base import ScriptKnowledgeBase
from .utils.diagnostics import install_stack_dump_signals
from .worker_protocol import (
    WorkerProtocolError,
    parse_execution_result,
    validate_execution_result_matches_plan,
)

logger = logging.getLogger(__name__)


def create_app(config_path: str | Path = "config/config.json") -> FastAPI:
    config = load_config(config_path)
    if config.runtime.role == "worker":
        return _create_worker_app(config)

    job_store = MessageJobStore(config.job_queue.database_path)
    job_store.initialize()
    report_store = ExecutionReportStore(config.job_queue.database_path)
    report_store.initialize()
    qa_store = QaStore(config.job_queue.database_path)
    qa_store.initialize()
    conversations = ConversationStore(config.conversation.max_history_messages)
    raw_chat_client, raw_planning_client, raw_interp_client = _create_role_ai_clients(config)
    ai_client = SwitchableAIClient(raw_chat_client)
    planning_ai_client = SwitchableAIClient(raw_planning_client)
    interpretation_ai_client = SwitchableAIClient(raw_interp_client)
    ai_targets: dict[str, list[SwitchableAIClient]] = {
        "chat": [ai_client],
        "planning": [planning_ai_client],
        "interpretation": [interpretation_ai_client],
    }
    feishu_client = FeishuClient(config.feishu)
    job_queue = MessageJobQueue()

    threshold_store = ThresholdStore(config.job_queue.database_path)
    threshold_store.initialize()
    # The Planner sees hotfix keys from the live registry; executed plans use the static executable contracts.
    ops_config_drafts = None
    controlled = MuliuScriptCatalog(config.muliu.script_catalog_path)
    if config.runtime.role == "gateway":
        template = controlled.read()
        controlled = MuliuScriptCatalog.from_text(template)
        ops_config_drafts = OpsConfigDraftStore(
            config.job_queue.database_path, Path(config.execution_interpretation.server_environments_path), template,
        )
        ops_config_drafts.initialize()
    catalog_reader = ops_config_drafts.read_catalog if ops_config_drafts else None
    script_catalog = HotfixPlannerCatalog(config.muliu.script_catalog_path, threshold_store, catalog_reader)
    executable_contracts = controlled.read_call_contracts()

    def capability_context() -> str:
        if ops_config_drafts is None:
            return script_catalog.read_capability_context()
        with ops_config_drafts.pin() as view:
            lines = [script_catalog.read_capability_context(), "当前环境服号映射："]
            lines.extend(f"{m.name}：{','.join(m.server_ids)}" for m in view.assets.all_mappings())
            return "\n".join(lines)

    route_store = ExecutionRouteStore(config.job_queue.database_path)
    route_store.initialize()
    team_kb_reviews = TeamKbReviewStore(config.job_queue.database_path)
    team_kb_reviews.initialize()
    team_kb_questions = TeamKbQuestionStore(config.job_queue.database_path)
    team_kb_questions.initialize()
    team_kb_audit = TeamKbAuditStore(config.job_queue.database_path)
    # Ownership backfill reads the job, QA, question and group-mapping tables initialized above.
    team_kb_audit.initialize()
    team_kb_model_broker = _TeamKbModelBroker() if config.runtime.role == "gateway" else None
    hint_path = Path(config.job_queue.database_path).with_name('catalog_recall_hints.db')
    try:
        recall_hints = CatalogRecallHintStore(':memory:' if str(config.job_queue.database_path) == ':memory:' else hint_path)
    except (OSError, sqlite3.Error) as exc:
        logger.warning('muliu recall hints disabled (%s)', type(exc).__name__)
        recall_hints = None
    route_resolver = MuliuPlanRouteResolver(
        config.execution_interpretation.server_environments_path,
        executable_contracts, ops_config_drafts,
    )
    operation_planner = MuliuPlanner(
        environment_source=route_resolver.assets,
        ai_client=planning_ai_client,
        script_catalog=script_catalog,
        max_steps=config.muliu.max_steps,
        plan_expander=threshold_store.expand_plan,
        enable_catalog_folding=True,
        recall_hint_store=recall_hints,
    )
    muliu_firewall = MuliuFirewall(
        config.muliu,
        call_contracts=executable_contracts,
    )
    muliu_executor = MuliuExecutor(config.muliu) if config.runtime.role == "local" else None
    script_knowledge_base = None
    if config.script_knowledge.enabled:
        script_knowledge_base = ScriptKnowledgeBase(
            config.script_knowledge.path,
            min_score=config.script_knowledge.min_score,
            max_results=config.script_knowledge.max_results,
            max_context_chars=config.script_knowledge.max_context_chars,
        )
    conversation_log = None
    if config.conversation_log.enabled:
        conversation_log = ConversationLog(
            config.conversation_log.directory,
            max_text_chars=config.conversation_log.max_text_chars,
        )
    qa_service = QaService(
        answer_client=ai_client,
        curation_client=interpretation_ai_client,
        knowledge_base=script_knowledge_base,
        capability_context=capability_context,
        catalog_text=script_catalog.read,
        store=qa_store,
        knowledge_root=config.script_knowledge.path,
    )
    job_processor = MessageJobProcessor(
        config=config,
        store=job_store,
        conversations=conversations,
        ai_client=ai_client,
        feishu_client=feishu_client,
        queue=job_queue,
        max_concurrent=config.job_queue.max_concurrent,
        operation_planner=operation_planner,
        muliu_firewall=muliu_firewall,
        muliu_executor=muliu_executor,
        route_resolver=route_resolver,
        environments=ops_config_drafts,
        script_knowledge_base=script_knowledge_base,
        script_catalog=script_catalog,
        intent_router=MuliuIntentRouter(),
        conversation_log=conversation_log,
        report_store=report_store,
        interpretation_ai_client=interpretation_ai_client,
        clear_notifier=ClearNotifier(config.clear_notification) if config.clear_notification.enabled else None,
        qa_service=qa_service,
        # Only a Gateway has the intranet team-kb service pulling questions.
        team_kb_questions=team_kb_questions if config.runtime.role == "gateway" else None,
    )
    duty_queries = (
        DutyQueries.from_env(team_kb_questions, feishu_client, event_token=config.feishu.verification_token)
        if config.runtime.role == "gateway" else None
    )
    event_handler = FeishuEventHandler(
        config, job_store, job_queue, job_processor=job_processor, duty_queries=duty_queries,
        table_questions=team_kb_questions if config.runtime.role == "gateway" else None,
        is_wiki_only_chat=job_processor.is_wiki_only_chat,
    )

    leases = (
        _WorkerLeaseMonitor(job_store, job_processor, config.runtime.lease_timeout_seconds)
        if config.runtime.role == "gateway" else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        install_stack_dump_signals()
        expired = job_store.expire_stale_unfinished(None, config.job_queue.recovery_window_seconds)
        for job in expired:
            logger.warning("job expired message_id=%s", job.message_id)
        lease_task: asyncio.Task[None] | None = None
        team_kb_task: asyncio.Task[None] | None = None
        recoverable = job_store.list_recoverable_unfinished(None, config.job_queue.recovery_window_seconds)
        for job in recoverable:
            await job_queue.enqueue(job.message_id)
        job_processor.start()
        admin_server: AdminServer | None = None
        if config.admin.enabled:
            verifier = (
                CloudflareAccessVerifier(config.admin.access_team_domain, config.admin.access_aud)
                if config.admin.access_team_domain
                else None
            )
            admin_chat_client = SwitchableAIClient(create_ai_client(config.ai_for("chat")))
            admin_curation_client = SwitchableAIClient(create_ai_client(config.ai_for("interpretation")))
            admin_review_client = SwitchableAIClient(create_ai_client(config.ai_for("interpretation")))
            ai_targets["chat"].append(admin_chat_client)
            ai_targets["interpretation"].extend([admin_curation_client, admin_review_client])
            admin_qa = QaService(
                # Separate clients: the review page runs its own event loop in another thread.
                answer_client=admin_chat_client,
                curation_client=admin_curation_client,
                knowledge_base=script_knowledge_base,
                capability_context=capability_context,
                catalog_text=script_catalog.read,
                store=qa_store,
                knowledge_root=config.script_knowledge.path,
            )
            plan_store = PlanStore(config.job_queue.database_path)
            plan_store.initialize()
            ops_config_simulator = None
            if ops_config_drafts is not None:
                # Admin requests run on a separate event loop and need their own HTTP connections.
                admin_planning_client = SwitchableAIClient(create_ai_client(config.ai_for("planning")))
                ai_targets["planning"].append(admin_planning_client)
                sandbox_thresholds = ThresholdStore(config.job_queue.database_path, read_only=True)
                admin_planner = MuliuPlanner(
                    environment_source=route_resolver.assets,
                    ai_client=admin_planning_client,
                    script_catalog=HotfixPlannerCatalog(config.muliu.script_catalog_path, sandbox_thresholds, catalog_reader),
                    max_steps=config.muliu.max_steps,
                    plan_expander=sandbox_thresholds.expand_plan,
                    enable_catalog_folding=True,
                    stateless_catalog_folding=True,
                    # The main recall store learns on fallback. The sandbox must not use it.
                )
                ops_config_simulator = OpsConfigSimulator(
                    admin_planner, executable_contracts, muliu_firewall, route_resolver,
                )
            gateway_ai_ctrl = (
                _GatewayAIController(config_path, ai_targets)
                if config.runtime.role == "gateway" and Path(config_path).is_file()
                else None
            )
            admin_server = AdminServer(
                create_admin_app(
                    report_store,
                    access_verifier=verifier,
                    qa_service=admin_qa,
                    plan_store=plan_store,
                    threshold_store=threshold_store,
                    review_client=admin_review_client,
                    route_store=route_store,
                    route_contracts=executable_contracts,
                    team_kb_reviews=team_kb_reviews,
                    team_kb_audit=team_kb_audit,
                    wiki_chat_routing_available=config.runtime.role == "gateway",
                    gateway_ai=gateway_ai_ctrl,
                    team_kb_model_broker=team_kb_model_broker,
                    ops_config_drafts=ops_config_drafts,
                    ops_config_simulator=ops_config_simulator,
                ),
                port=config.admin.port,
            )
            admin_server.start()
        try:
            if leases is not None:
                leases.scan()
                lease_task = asyncio.create_task(leases.watch())
                team_kb_task = asyncio.create_task(
                    _watch_team_kb_questions(team_kb_questions, job_processor, duty_queries, feishu_client=feishu_client)
                )
            yield
        finally:
            for task in (lease_task, team_kb_task):
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if leases is not None:
                await leases.drain()
            if admin_server is not None:
                admin_server.stop()
            await job_processor.stop()

    app = FastAPI(title="Feishu Muliu Server Operations Bot", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/feishu/events")
    async def feishu_events(payload: dict[str, Any]) -> dict[str, Any]:
        return await event_handler.handle(payload)

    if leases is not None:
        _add_gateway_worker_routes(
            app, config, job_store, job_processor, route_store, executable_contracts, leases=leases,
            environments=ops_config_drafts,
            feishu_client=feishu_client, judge_ai_client=interpretation_ai_client, team_kb_reviews=team_kb_reviews,
            team_kb_questions=team_kb_questions, qa_store=qa_store, qa_service=qa_service, team_kb_audit=team_kb_audit,
            team_kb_model_broker=team_kb_model_broker, report_store=report_store,
        )
        if duty_queries is not None:
            _add_duty_routes(app, duty_queries)

    return app


class _GatewayAIController:
    """Validate/persist Gateway AI config, probe endpoints, and hot-swap live role clients."""

    def __init__(self, config_path: str | Path, targets: dict[str, list[SwitchableAIClient]]) -> None:
        self._config_path = Path(config_path)
        self._targets = targets
        self._lock = threading.Lock()

    def get(self) -> dict[str, Any]:
        return describe_gateway_ai(self._config_path)

    async def discover(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            url, key, _ = resolve_gateway_channel(
                self._config_path,
                channel_id=str(payload.get("channel_id") or ""),
                base_url=str(payload.get("base_url") or payload.get("endpoint") or ""),
                api_key=str(payload.get("api_key") or ""),
            )
            return await discover_models(url, key)
        except ModelDiscoveryError as exc:
            raise ConfigError(str(exc)) from exc

    async def probe(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            url, key, provider = resolve_gateway_channel(
                self._config_path,
                channel_id=str(payload.get("channel_id") or ""),
                base_url=str(payload.get("base_url") or payload.get("endpoint") or ""),
                api_key=str(payload.get("api_key") or ""),
                provider=str(payload.get("provider") or ""),
            )
            raw_models = payload.get("models")
            if not isinstance(raw_models, list) or not raw_models:
                raise ConfigError("请选择至少一个待测模型")
            results = await probe_models_batch(url, key, [str(m) for m in raw_models], preferred_provider=provider or None)
            return {"results": results}
        except ModelDiscoveryError as exc:
            raise ConfigError(str(exc)) from exc

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            result = update_gateway_ai(self._config_path, payload)
            new_cfg = load_config(self._config_path)
            for role, wrappers in self._targets.items():
                pool = new_cfg.ai_for(role)
                for wrapper in wrappers:
                    wrapper.set_client(create_ai_client(pool))
            logger.warning("gateway ai config reloaded routing=%s", result.get("routing"))
            return result


class _TeamKbModelBroker:
    """In-memory cross-thread bridge for JKS intranet model discovery, probing & transient secrets."""

    SECRET_TTL_SECONDS = 600.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: deque[dict[str, Any]] = deque()
        self._waiters: dict[str, dict[str, Any]] = {}
        self._transient_channels: dict[int, tuple[float, dict[str, dict[str, str]]]] = {}

    def remember_channels(self, version: int, channels: dict[str, Any]) -> None:
        if not channels:
            return
        clean: dict[str, dict[str, str]] = {}
        for cid, entry in channels.items():
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("base_url") or entry.get("endpoint") or "").strip()
            key = str(entry.get("api_key") or "").strip()
            if url and key:
                clean[str(cid)] = {"base_url": url, "api_key": key}
        if not clean:
            return
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            self._transient_channels[int(version)] = (now + self.SECRET_TTL_SECONDS, clean)

    def _purge_expired_locked(self, now: float) -> None:
        for ver in [k for k, (exp, _) in self._transient_channels.items() if exp <= now]:
            self._transient_channels.pop(ver, None)

    def channels_for(self, desired_version: int, *, applied_version: int) -> dict[str, dict[str, str]]:
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            for ver in [k for k in self._transient_channels if k <= applied_version]:
                self._transient_channels.pop(ver, None)
            entry = self._transient_channels.get(int(desired_version))
            return dict(entry[1]) if entry else {}

    def wake_sync(self) -> None:
        task_id = uuid.uuid4().hex
        with self._cond:
            self._queue.append({"task_id": task_id, "kind": "sync_models", "payload": {}})
            self._cond.notify_all()

    def _wait_next_sync(self, wait_seconds: int) -> dict[str, Any]:
        deadline = time.monotonic() + max(0, min(wait_seconds, 25))
        with self._cond:
            while not self._queue:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {}
                self._cond.wait(timeout=rem)
            return self._queue.popleft()

    async def wait_next(self, wait_seconds: int = 15) -> dict[str, Any]:
        return await asyncio.to_thread(self._wait_next_sync, wait_seconds)

    def submit_result(self, task_id: str, result: dict[str, Any]) -> bool:
        with self._lock:
            waiter = self._waiters.get(task_id)
            if waiter is None:
                return False
            waiter["result"] = result
            waiter["event"].set()
            return True

    def _run_task_sync(self, kind: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        task_id = uuid.uuid4().hex
        event = threading.Event()
        waiter = {"event": event, "result": None}
        with self._cond:
            self._waiters[task_id] = waiter
            self._queue.append({"task_id": task_id, "kind": kind, "payload": payload})
            self._cond.notify_all()
        try:
            if not event.wait(timeout=timeout):
                raise ConfigError("内网 Wiki 服务响应超时，请确认内网 team-kb 服务在线（约 15 秒内会重连）")
            result = waiter["result"] or {}
        finally:
            with self._lock:
                self._waiters.pop(task_id, None)
        if not result.get("ok"):
            raise ConfigError(str(result.get("error") or "内网拉取失败"))
        return dict(result.get("data") or {})

    async def run_task(self, kind: str, payload: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
        return await asyncio.to_thread(self._run_task_sync, kind, payload, timeout)


def _create_role_ai_clients(config: Any) -> tuple[Any, Any, Any]:
    """Build (chat, planning, interpretation) clients; roles sharing a pool share a client."""
    clients: dict[int, Any] = {}

    def client_for(role: str) -> Any:
        pool = config.ai_for(role)
        if id(pool) not in clients:
            clients[id(pool)] = create_ai_client(pool)
        return clients[id(pool)]

    return client_for("chat"), client_for("planning"), client_for("interpretation")


def _create_worker_app(config: Any) -> FastAPI:
    """Run a worker as a process without exposing inbound operational endpoints."""
    script_catalog = MuliuScriptCatalog(config.muliu.script_catalog_path)
    call_contracts = script_catalog.read_call_contracts()
    firewall = MuliuFirewall(config.muliu, call_contracts=call_contracts)
    environments = WorkerEnvironmentStore(
        Path(config.execution_interpretation.server_environments_path),
        Path(config.job_queue.database_path).with_name(f"server-environments.{config.runtime.worker_id}.cache.json"),
    )
    gateway_client = GatewayWorkerClient(config, environments=environments)
    baye_checks = (
        BayeCheckCoordinator(config.baye_check, gateway_client.submit_followup) if config.baye_check.enabled else None
    )
    worker = MuliuWorker(
        config=config,
        firewall=firewall,
        gateway_client=gateway_client,
        route_resolver=MuliuPlanRouteResolver(
            config.execution_interpretation.server_environments_path,
            call_contracts, environments,
        ),
        call_contracts=call_contracts,
        baye_checks=baye_checks,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if install_stack_dump_signals():
            logger.warning("stack dumps enabled: kill -USR1 (threads) / -USR2 (asyncio tasks) pid")
        task = asyncio.create_task(worker.run_forever())
        try:
            if baye_checks is not None:
                resumed = baye_checks.resume()
                if resumed:
                    logger.warning("baye checks resumed after restart: %s", resumed)
            yield
        finally:
            worker.stop()
            await task

    app = FastAPI(title="Feishu Muliu Intranet Worker", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "role": "worker"}

    return app


def _add_workbench_qa_routes(
    app: FastAPI,
    require_worker: Callable[[str | None, str | None], Any],
    store: QaStore | None,
    qa: QaService | None,
    audit: TeamKbAuditStore | None,
) -> None:
    prefix = "/internal/team-kb/workbench"
    domain = DOMAIN_TEAM_KB
    correctable = (QA_PENDING, QA_CORRECTING, QA_IMPORTED)
    xlsx_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    max_xlsx_bytes = 10 * 1024 * 1024

    def require_qa(authorization: Optional[str] = Header(default=None),
                   x_feishu_worker_id: Optional[str] = Header(default=None)) -> None:
        require_worker(authorization, x_feishu_worker_id)
        if store is None or qa is None or qa.store is None:
            raise HTTPException(503, "问答服务不可用")

    # Ownership and the QA tables share the Gateway SQLite database.
    query = audit if audit is not None else TeamKbAuditStore(store.database_path) if store is not None else None
    route = {"dependencies": [Depends(require_qa)], "include_in_schema": False}

    def not_found() -> HTTPException:
        return HTTPException(404, "问答不存在")

    def record_for(message_id: str) -> dict[str, Any]:
        record = store.get_record(message_id, domain=domain)
        if record is None:
            raise not_found()
        record["revisions"] = store.list_revisions(message_id, domain=domain)
        return record

    def final_answer(record: dict[str, Any]) -> str:
        return record["revisions"][-1]["answer"] if record["revisions"] else record["answer"]

    def operator_for(payload: dict[str, Any]) -> str:
        return str(payload.get("operator") or "").strip()[:100]

    def verify_changed(changed: bool) -> None:
        if not changed:
            raise not_found()

    def archive_fields(payload: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
        fields = {} if partial else {"category": TEAM_KB_CATEGORY, "keywords": "", "scripts": ""}
        for key, limit in (("canonical_question", 300), ("answer", 8000), ("keywords", 500), ("scripts", 300)):
            if partial and key not in payload:
                continue
            value = payload.get(key, "")
            if not isinstance(value, str) or len(value.strip()) > limit:
                raise HTTPException(400, f"{key} 须为不超过 {limit} 字的文本")
            if key in ("canonical_question", "answer") and not value.strip():
                raise HTTPException(400, "标准问法与答案不能为空")
            fields[key] = value.strip()
        if "category" in payload:
            if payload["category"] not in CATEGORIES:
                raise HTTPException(400, "未知问答分类")
            fields["category"] = payload["category"]
        if partial and "status" in payload:
            if payload["status"] not in ARCHIVE_STATUSES:
                raise HTTPException(400, "未知归档状态")
            fields["status"] = payload["status"]
        return fields

    @app.get(prefix + "/qa", **route)
    def list_qa(status: str = "all", group: str = "all", q: str = "", page: int = 1,
                page_size: int = 15) -> dict[str, Any]:
        try:
            return query.workbench_qa_page(status=status, group=group, q=q, page=page, page_size=page_size)
        except ValueError as exc:
            raise HTTPException(400, "未知问答状态") from exc

    @app.get(prefix + "/qa/export", **route)
    def export_qa(status: str = "all", group: str = "all", q: str = "") -> Response:
        try:
            data = query.workbench_qa_export_items(status=status, group=group, q=q, limit=qa_excel.MAX_ROWS)
        except ValueError as exc:
            raise HTTPException(400, "未知问答状态") from exc
        try:
            content = (qa_excel.export_archives(data["items"]) if data["mode"] == "archive"
                       else qa_excel.export_records(data["items"], sheet_title="组内知识库问答"))
        except qa_excel.QaExcelUnavailable as exc:
            raise HTTPException(503, "Gateway 未安装 openpyxl") from exc
        return Response(content, media_type=xlsx_type, headers={
            "Content-Disposition": 'attachment; filename="team-kb-qa.xlsx"', "Cache-Control": "no-store",
        })

    @app.post(prefix + "/qa/import", **route)
    def import_qa(payload: dict[str, Any]) -> dict[str, Any]:
        content = payload.get("content")
        if not isinstance(content, str) or not content or len(content) > 4 * ((max_xlsx_bytes + 2) // 3):
            raise HTTPException(400, "文件为空、格式有误或超过 10 MB")
        try:
            data = base64.b64decode(content, validate=True)
        except ValueError as exc:
            raise HTTPException(400, "文件内容读取失败") from exc
        if not data or len(data) > max_xlsx_bytes:
            raise HTTPException(400, "文件为空或超过 10 MB")
        try:
            filled, problems = qa_excel.parse_import(data)
        except qa_excel.QaExcelUnavailable as exc:
            raise HTTPException(503, "Gateway 未安装 openpyxl") from exc
        except qa_excel.QaExcelError as exc:
            raise HTTPException(400, str(exc)) from exc
        imported = 0
        operator = operator_for(payload)
        for row in filled:
            try:
                store.import_answer(row["message_id"], row["answer"], filler=row["filler"], operator=operator, domain=domain)
            except LookupError:
                problems.append(f"第 {row['row']} 行编号不存在")
            except QaStateConflict:
                problems.append(f"第 {row['row']} 行已处理，跳过")
            else:
                imported += 1
        return {"imported": imported, "problems": problems}

    @app.post(prefix + "/qa/archive-imported", **route)
    def archive_imported(payload: dict[str, Any]) -> dict[str, int]:
        archived = 0
        operator = operator_for(payload)
        while True:
            records, _ = store.list_records(QA_IMPORTED, domain=domain, limit=qa_excel.MAX_ROWS, offset=0)
            if not records:
                return {"archived": archived}
            for record in records:
                features = ", ".join(str(ref["title"]) for ref in record["sources"].get("team_kb", []) if ref.get("title"))
                try:
                    store.add_archive(source_message_id=record["message_id"], canonical_question=record["question"][:300],
                                      answer=final_answer(record), category=TEAM_KB_CATEGORY, keywords="", scripts=features[:300],
                                      catalog_digest="", operator=operator, domain=domain, archive_source=True,
                                      allowed_statuses=(QA_IMPORTED,))
                except (LookupError, QaStateConflict):
                    continue
                archived += 1

    @app.post(prefix + "/qa/{message_id}/correct", **route)
    async def correct(message_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        record = record_for(message_id)
        correction = payload.get("correction")
        if not isinstance(correction, str) or not correction.strip() or len(correction) > 2000:
            raise HTTPException(400, "纠正说明需为 1–2000 字")
        if record["status"] not in correctable:
            raise HTTPException(409, "该问答当前状态不能纠正")
        corrections = [revision["correction"] for revision in record["revisions"]] + [correction.strip()]
        try:
            answer = await qa.reanswer(record, corrections)
        except Exception as exc:  # noqa: BLE001 - return a clean upstream failure
            logger.warning("workbench QA reanswer failed: %s", type(exc).__name__)
            raise HTTPException(502, "AI 重新回答失败") from exc
        try:
            number = store.add_revision(message_id, correction.strip(), answer.text, model=answer.model,
                                        elapsed_ms=answer.elapsed_ms, operator=operator_for(payload), domain=domain,
                                        allowed_statuses=correctable)
        except LookupError as exc:
            raise not_found() from exc
        except QaStateConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"round": number, "answer": answer.text, "model": answer.model, "elapsed_ms": answer.elapsed_ms}

    @app.post(prefix + "/qa/{message_id}/draft", **route)
    async def draft(message_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        record = record_for(message_id)
        try:
            return await qa.draft_archive(record, final_answer(record), corrected=bool(record["revisions"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("workbench QA archive draft failed: %s", type(exc).__name__)
            raise HTTPException(502, "AI 生成归档信息失败") from exc

    @app.post(prefix + "/qa/{message_id}/archive", **route)
    def archive(message_id: str, payload: dict[str, Any]) -> dict[str, int]:
        record = record_for(message_id)
        fields = archive_fields(payload)
        fixes = payload.get("doc_fixes") or []
        if not isinstance(fixes, list):
            raise HTTPException(400, "文档修订格式有误")
        cited = set(record["sources"].get("docs", []))
        suggestions = []
        for fix in fixes:
            if not isinstance(fix, dict):
                continue
            path, original = str(fix.get("doc_path", "")), str(fix.get("original_excerpt", ""))
            document = qa._doc_file(path) if path in cited and original else None
            if document is not None and document.read_text(encoding="utf-8", errors="replace").count(original) == 1:
                suggestions.append((path, original, str(fix.get("proposed_excerpt", "")), str(fix.get("reason", ""))[:300]))
        try:
            archive_id = store.add_archive(source_message_id=message_id, **fields, catalog_digest="",
                                           operator=operator_for(payload), domain=domain, archive_source=True)
        except LookupError as exc:
            raise not_found() from exc
        for suggestion in suggestions:
            store.add_doc_fix(archive_id, *suggestion)
        logger.info("workbench QA archived id=%s archive=%s operator=%s", message_id, archive_id, operator_for(payload))
        return {"archive_id": archive_id, "doc_fixes": len(suggestions)}

    @app.post(prefix + "/qa/{message_id}/feedback", **route)
    def feedback(message_id: str, payload: dict[str, Any]) -> dict[str, str]:
        record_for(message_id)
        vote = payload.get("vote", "")
        if vote not in ("down", ""):
            raise HTTPException(400, "vote 只能是 down 或空")
        operator = operator_for(payload)
        verify_changed(store.set_feedback(message_id, vote, user_id="admin", user_name=operator, domain=domain))
        if vote == "down":
            store.promote_team_kb_feedback(message_id, vote, operator=operator)
        return {"feedback": vote}

    @app.post(prefix + "/qa/{message_id}/dismiss", **route)
    def dismiss(message_id: str, payload: dict[str, Any]) -> dict[str, str]:
        record_for(message_id)
        correct = payload.get("correct", False)
        if not isinstance(correct, bool):
            raise HTTPException(400, "correct 须为布尔值")
        verify_changed(store.set_record_status(message_id, QA_DISMISSED, domain=domain))
        if correct:
            verify_changed(store.set_feedback(message_id, "up", user_id="admin", user_name=operator_for(payload), domain=domain))
        return {"status": QA_DISMISSED}

    @app.post(prefix + "/qa/{message_id}/restore", **route)
    def restore(message_id: str, payload: dict[str, Any]) -> dict[str, str]:
        verify_changed(store.set_record_status(message_id, QA_PENDING, domain=domain))
        logger.info("workbench QA restored id=%s operator=%s", message_id, operator_for(payload))
        return {"status": QA_PENDING}

    @app.delete(prefix + "/qa/{message_id}", **route)
    def delete_record(message_id: str, operator: str = "") -> dict[str, str]:
        verify_changed(store.delete_record(message_id, domain=domain))
        logger.info("workbench QA deleted id=%s operator=%s", message_id, operator[:100])
        return {"status": "deleted"}

    @app.put(prefix + "/qa-archive/{archive_id}", **route)
    def edit_archive(archive_id: int, payload: dict[str, Any]) -> dict[str, str]:
        if store.get_archive(archive_id, domain=domain) is None:
            raise not_found()
        fields = archive_fields(payload, partial=True)
        if not fields:
            raise HTTPException(400, "没有要保存的归档字段")
        verify_changed(store.update_archive(archive_id, fields, domain=domain))
        logger.info("workbench QA archive edited id=%s operator=%s", archive_id, operator_for(payload))
        return {"status": "ok"}

    @app.delete(prefix + "/qa-archive/{archive_id}", **route)
    def delete_archive(archive_id: int, operator: str = "") -> dict[str, str]:
        verify_changed(store.delete_archive(archive_id, domain=domain))
        logger.info("workbench QA archive deleted id=%s operator=%s", archive_id, operator[:100])
        return {"status": "deleted"}


def _add_gateway_worker_routes(
    app: FastAPI,
    config: Any,
    job_store: MessageJobStore,
    job_processor: MessageJobProcessor,
    route_store: Optional[ExecutionRouteStore] = None,
    executable_contracts: Any = None,
    *,
    leases: _WorkerLeaseMonitor,
    environments: OpsConfigDraftStore | None = None,
    feishu_client: Any = None,
    judge_ai_client: Any = None,
    team_kb_reviews: Optional[TeamKbReviewStore] = None,
    team_kb_questions: Optional[TeamKbQuestionStore] = None,
    qa_store: Optional[QaStore] = None,
    qa_service: Optional[QaService] = None,
    team_kb_audit: Optional[TeamKbAuditStore] = None,
    team_kb_model_broker: Optional[_TeamKbModelBroker] = None,
    report_store: Optional[ExecutionReportStore] = None,
) -> None:
    """Expose a minimal authenticated pull protocol for the intranet worker."""
    delivered_followups: set[str] = set()
    judge_tasks: set[asyncio.Task[None]] = set()

    def require_worker(
        authorization: str | None,
        worker_id: str | None,
    ) -> str:
        expected = "Bearer {}".format(config.runtime.worker_token)
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="invalid worker authorization")
        if not worker_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", worker_id):
            raise HTTPException(status_code=400, detail="invalid worker id")
        return worker_id

    @app.get("/internal/worker/server-environments", include_in_schema=False)
    async def worker_environments(
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
        if_none_match: Optional[str] = Header(default=None),
        current_revision: Optional[int] = None,
    ) -> Response:
        require_worker(authorization, x_feishu_worker_id)
        if environments is None:
            raise HTTPException(503, "environment registry unavailable")
        view = environments.current()
        headers = {"ETag": view.etag, "Cache-Control": "private, no-cache"}
        if if_none_match == view.etag or (if_none_match is None and current_revision == view.revision):
            return Response(status_code=304, headers=headers)
        return Response(json.dumps(view.public(), ensure_ascii=False), media_type="application/json", headers=headers)

    @app.post("/api/worker/jobs/claim", include_in_schema=False)
    @app.post("/internal/worker/jobs/claim", include_in_schema=False)
    async def claim_worker_job(
        request: Request,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> Any:
        worker_id = require_worker(authorization, x_feishu_worker_id)
        body = await request.body()
        try:
            payload = json.loads(body) if body else {}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid claim body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="invalid claim body")
        region = payload.get("route_region")
        if region is not None and region not in WORKER_REGIONS:
            raise HTTPException(status_code=400, detail="invalid route_region")
        revision, digest = payload.get("env_revision"), payload.get("env_sha256")
        if "env_revision" in payload and (type(revision) is not int or not 0 <= revision < 2**63):
            raise HTTPException(400, "invalid env_revision")
        if "env_sha256" in payload and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise HTTPException(400, "invalid env_sha256")
        leases.scan()
        job = job_store.claim_next_worker_job(
            worker_id, route_region=region, env_revision=revision, env_sha256=digest,
            baseline_sha256=environments.current().sha256 if environments else None,
        )
        if isinstance(job, ConfigStale):
            return {"config_stale": True, "env_revision": job.revision, "env_sha256": job.sha256}
        if job is None:
            return Response(status_code=204)
        step_routes: list[str] = []
        try:
            # Per-step Muliu / Server Manager route from the admin switches at claim time; the Worker re-checks.
            if route_store is not None and executable_contracts is not None:
                step_routes = route_store.step_routes(
                    parse_plan(job.plan_json, max_steps=config.muliu.max_steps), job.route_region, executable_contracts
                )
        except Exception:  # noqa: BLE001 - an unreadable plan is rejected by the Worker's own validation
            logger.warning("step routes unavailable message_id=%s", job.message_id, exc_info=True)
            step_routes = []
        return {
            "message_id": job.message_id,
            "plan_json": job.plan_json,
            "route_region": job.route_region,
            "step_routes": step_routes,
        }

    @app.post("/internal/worker/jobs/{message_id}/heartbeat", include_in_schema=False)
    async def heartbeat_worker_job(
        message_id: str,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, str]:
        worker_id = require_worker(authorization, x_feishu_worker_id)
        if not job_store.renew_worker_lease(message_id, worker_id):
            raise HTTPException(status_code=404, detail="worker lease not found")
        return {"status": "ok"}

    @app.post("/internal/worker/jobs/{message_id}/result", include_in_schema=False)
    async def finish_worker_job(
        message_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, str]:
        worker_id = require_worker(authorization, x_feishu_worker_id)
        leased_job = job_store.get(message_id)
        if (
            leased_job is None
            or leased_job.status != "leased"
            or leased_job.worker_id != worker_id
        ):
            raise HTTPException(status_code=404, detail="worker lease not found")
        try:
            result = parse_execution_result(payload.get("result"), max_steps=config.muliu.max_steps)
            plan = parse_plan(leased_job.plan_json, max_steps=config.muliu.max_steps)
            validate_execution_result_matches_plan(result, plan)
        except (MuliuPlanError, WorkerProtocolError) as exc:
            logger.warning("worker result rejected message_id=%s worker_id=%s reason=%s", message_id, worker_id, exc)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if result.succeeded:
            status = "done"
            error = ""
        elif result.result_unknown:
            status = "submitted_result_unknown"
            error = result.result_unknown_reason
        else:
            status = "failed"
            error = result.failure_reason
        pending_job = job_store.complete_worker_job(
            message_id,
            worker_id,
            status=status,
            error=error,
        )
        if pending_job is None:
            raise HTTPException(status_code=404, detail="worker lease not found")
        if result.succeeded and is_gmt_season_preview(plan):
            await job_processor.present_gmt_season_preview(pending_job, plan, result.step_results[0].log)
            return {"status": "accepted"}
        if (result.succeeded and len(plan.steps) == 1 and plan.steps[0].path == GMT_TAB_PATH
                and plan.steps[0].args[0] == "preview"):
            await job_processor.present_gmt_preview(pending_job, plan, result.step_results[0].log)
            return {"status": "accepted"}
        if (result.succeeded and len(plan.steps) == 1 and plan.steps[0].path == GVG_QUERY_PATH
                and is_gvg_change_preview(plan.steps[0].args[0])):
            await job_processor.present_gvg_preview(pending_job, plan, result.step_results[0].log)
            return {"status": "accepted"}
        if result.succeeded and plan.steps and all(
            step.path == GVG_TOPOLOGY_PATH and step.args[0] in GVG_TOPOLOGY_MODES for step in plan.steps
        ):
            await job_processor.present_topology_preview(pending_job, plan, [step.log for step in result.step_results])
            return {"status": "accepted"}
        await job_processor.present_execution_result(
            pending_job,
            result,
            pending_job.confirmation_message_id or pending_job.message_id,
        )
        return {"status": "accepted"}

    async def judge_and_reply(message_id: str, followup: dict[str, Any], image_keys: list[tuple[str, str]]) -> None:
        judgement = None
        judge_error = ""
        try:
            text = await asyncio.wait_for(
                judge_ai_client.generate([], build_judge_prompt(followup)),
                timeout=config.execution_interpretation.background_timeout_seconds,
            )
            judgement = parse_judgement(text)
        except asyncio.TimeoutError:
            judge_error = "AI 超时"
        except Exception as exc:  # noqa: BLE001 - the screenshots still go out
            logger.warning("baye judge failed message_id=%s", message_id, exc_info=True)
            judge_error = "AI 读取失败：{}".format(type(exc).__name__)
        try:
            card = build_followup_card(followup, image_keys, judgement=judgement, judge_error=judge_error)
            await feishu_client.reply_card(message_id, card)
            logger.warning(
                "baye follow-up delivered message_id=%s check_id=%s status=%s judged=%s",
                message_id, followup["check_id"], followup["status"], judgement is not None,
            )
        except Exception:  # noqa: BLE001
            logger.exception("baye follow-up reply failed message_id=%s check_id=%s", message_id, followup["check_id"])

    # Team knowledge base (intranet team-kb service): held uploads go to the admin page, decisions come back.
    def require_team_kb(authorization: str | None, worker_id: str | None) -> TeamKbReviewStore:
        require_worker(authorization, worker_id)
        if team_kb_reviews is None:
            raise HTTPException(status_code=503, detail="team kb reviews unavailable")
        return team_kb_reviews

    @app.post("/internal/team-kb/reviews", include_in_schema=False)
    async def report_team_kb_reviews(
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, int]:
        store = require_team_kb(authorization, x_feishu_worker_id)
        raw_items = payload.get("items")
        if not isinstance(raw_items, list) or len(raw_items) > 100:
            raise HTTPException(status_code=422, detail="items must be a list of at most 100")
        try:
            items = [parse_review_item(raw) for raw in raw_items]
        except ReviewError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        inserted = store.report(items)
        if inserted:
            logger.warning("team kb reviews reported inserted=%s", inserted)
        return {"accepted": len(items), "inserted": inserted}

    @app.get("/internal/team-kb/decisions", include_in_schema=False)
    async def team_kb_decisions(
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        store = require_team_kb(authorization, x_feishu_worker_id)
        return {
            "items": store.decisions_to_apply(),
            "require_review": store.get_require_review(),
        }

    @app.post("/internal/team-kb/reviews/{review_id}/applied", include_in_schema=False)
    async def team_kb_applied(
        review_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, str]:
        store = require_team_kb(authorization, x_feishu_worker_id)
        ok = bool(payload.get("ok"))
        status_before = store.review_status(review_id)
        if not store.mark_applied(review_id, ok=ok, message=str(payload.get("message") or "")):
            raise HTTPException(status_code=404, detail="review not found or not decided")
        if team_kb_audit is not None and status_before in ("approved", "rejected"):
            action = "approve" if status_before == "approved" else "reject"
            team_kb_audit.on_review_applied(review_id, action=action, ok=ok)
        logger.warning("team kb review applied id=%s ok=%s", review_id, ok)
        return {"status": "ok"}

    # Feishu questions for the team knowledge base: the team-kb service long-polls and answers (design §5).
    def require_team_kb_questions(authorization: str | None, worker_id: str | None) -> TeamKbQuestionStore:
        require_worker(authorization, worker_id)
        if team_kb_questions is None:
            raise HTTPException(status_code=503, detail="team kb questions unavailable")
        return team_kb_questions

    @app.get("/internal/team-kb/questions", include_in_schema=False)
    async def claim_team_kb_questions(
        wait: float = 0,
        limit: int = 5,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        store = require_team_kb_questions(authorization, x_feishu_worker_id)
        claim_limit = max(1, min(int(limit), 20))
        deadline = time.monotonic() + max(0.0, min(wait, TEAM_KB_MAX_WAIT_SECONDS))
        while True:
            items = store.claim(limit=claim_limit, max_age=TEAM_KB_TIMEOUT_SECONDS)
            if items:
                logger.warning("team kb questions claimed ids=%s", [item["id"] for item in items])
                return {"items": items}
            if time.monotonic() >= deadline:
                return {"items": []}
            await asyncio.sleep(TEAM_KB_POLL_SECONDS)

    # This queue version delegates table enablement to the Worker’s private reader.
    @app.get("/internal/team-kb/table-questions-v2", include_in_schema=False)
    async def claim_table_questions(
        wait: float = 0,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        store = require_team_kb_questions(authorization, x_feishu_worker_id)
        deadline = time.monotonic() + max(0.0, min(wait, TEAM_KB_MAX_WAIT_SECONDS))
        while True:
            items = store.claim(limit=1, source=TABLE_QUESTION_SOURCE, max_age=CLAIM_TIMEOUT_SECONDS)
            if items or time.monotonic() >= deadline:
                return {"items": items}
            await asyncio.sleep(TEAM_KB_POLL_SECONDS)

    @app.post("/internal/team-kb/table-questions-v2/{question_id}/answer", include_in_schema=False)
    async def answer_table_question(
        question_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, str]:
        store = require_team_kb_questions(authorization, x_feishu_worker_id)
        reason = payload.get("reason")
        ok = payload.get("ok") is True
        if ok:
            table_id, text = payload.get("table_id"), payload.get("text")
            if not isinstance(table_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", table_id):
                raise HTTPException(status_code=422, detail="invalid table source ID")
            if not isinstance(text, str) or not text.strip():
                raise HTTPException(status_code=422, detail="table answer required")
            text = mask_sensitive_operation_data(re.sub(r"https?://[^\s<>]+", "[链接已脱敏]", text[:MAX_ANSWER_CHARS], flags=re.I))
        else:
            text = {
                "model_not_configured": "企微查表模型尚未启用，请联系维护人员配置公司模型。",
                "table_not_configured": "请先启用要在飞书查询的企微表格。",
                "no_match": "请提供登记的表格名称，或把问题问得更具体一些。",
                "no_evidence": "在本次读取的表格范围内没有找到足够的资料。",
            }.get(reason if isinstance(reason, str) else "", TABLE_UNAVAILABLE)
        question = store.finish(
            question_id, {"ok": ok, "text": "", "sources": [], "model": "", "error": ""},
            source=TABLE_QUESTION_SOURCE, max_age=ANSWER_TIMEOUT_SECONDS,
        )
        if question is None:
            raise HTTPException(status_code=404, detail="table claim not active")
        await _reply_table_question(feishu_client, question["question_id"], text)
        return {"status": "ok"}

    @app.post("/internal/team-kb/features", include_in_schema=False)
    async def report_team_kb_features(
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, int]:
        """Feature list with last upload times; an archive built on a re-uploaded feature is flagged for review."""
        store = require_team_kb_questions(authorization, x_feishu_worker_id)
        items = payload.get("items")
        if not isinstance(items, list) or len(items) > 5000:
            raise HTTPException(status_code=422, detail="items must be a list of at most 5000")
        stored = store.replace_features([item for item in items if isinstance(item, dict)])
        logger.warning("team kb features reported count=%s", stored)
        return {"stored": stored}

    @app.get("/internal/team-kb/qa-sync", include_in_schema=False)
    async def sync_team_kb_qa_archives(
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, list[dict[str, Any]]]:
        """Active reviewed team-kb archives so the intranet team-kb service can vector-sync and purge conflicts."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        return {"items": qa_store.team_kb_sync_items() if qa_store is not None else []}

    @app.post("/internal/team-kb/models", include_in_schema=False)
    async def sync_team_kb_models(
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Receive sanitized Wiki model roster from JKS and return pending admin overrides."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            return {"desired_version": 0, "overrides": []}
        try:
            applied = int(payload.get("applied_version") or 0)
            resp = team_kb_audit.save_reported_models(
                payload.get("items") or [],
                applied_version=applied,
                pools=payload.get("pools"),
                channels=payload.get("channels"),
                embedding_model=str(payload.get("embedding_model") or ""),
                worker_concurrency=payload.get("worker_concurrency"),
            )
            if team_kb_model_broker is not None:
                extra = team_kb_model_broker.channels_for(int(resp.get("desired_version") or 0), applied_version=applied)
                if extra:
                    resp["new_channels"] = extra
            return resp
        except AuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/internal/team-kb/model-tasks/next", include_in_schema=False)
    async def next_team_kb_model_task(
        wait: int = 15,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Long-poll for intranet model discovery / probing / immediate sync tasks."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_model_broker is None:
            return {}
        return await team_kb_model_broker.wait_next(wait)

    @app.post("/internal/team-kb/model-tasks/{task_id}/result", include_in_schema=False)
    async def post_team_kb_model_task_result(
        task_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, bool]:
        """Deliver result for an intranet model discovery / probing task."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_model_broker is None:
            return {"accepted": False}
        return {"accepted": team_kb_model_broker.submit_result(task_id, payload)}

    @app.get("/internal/team-kb/nightly-queue", include_in_schema=False)
    async def get_team_kb_nightly_queue(
        since: Optional[int] = None,
        lookback: int = 86400,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Failed / thumbs-down team-kb questions for nightly full-scan triage on the intranet worker."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            return {"window_start": 0, "window_end": int(time.time()), "run_requested": False, "items": []}
        return team_kb_audit.collect_nightly_queue(since_ts=since, lookback_seconds=max(60, min(lookback, 7 * 86400)))

    @app.post("/internal/team-kb/nightly-report", include_in_schema=False)
    async def post_team_kb_nightly_report(
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Store the nightly triage report and drafted answers produced by the intranet worker."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        try:
            saved = team_kb_audit.save_report(payload)
        except AuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        logger.warning("team kb nightly report saved id=%s summary=%s", saved["report_id"], saved["summary"])
        summary = saved.get("summary") or {}
        public_url = str(payload.get("public_url") or "").strip().rstrip("/")
        if public_url and not public_url.startswith(("http://", "https://")):
            public_url = ""
        base_confirm = f"{public_url}/audit-confirm.html" if public_url else ""
        send_card = getattr(feishu_client, "send_card", None)
        if send_card is not None and (int(summary.get("gap") or 0) > 0 or int(summary.get("retrieved") or 0) > 0):
            report_items = team_kb_audit.report_items(saved["report_id"], limit=200)
            chat_ids = list(team_kb_audit.get_notify_chats())
            env_raw = os.getenv("FEISHU_TEAM_KB_AUDIT_CHAT_IDS", "").strip()
            if env_raw:
                try:
                    for cid in parse_chat_ids(env_raw):
                        if cid not in chat_ids:
                            chat_ids.append(cid)
                except AuditError as exc:
                    logger.warning("invalid FEISHU_TEAM_KB_AUDIT_CHAT_IDS: %s", exc)
            notified: list[str] = []
            # 1) Send group-targeted cards with deep links to configured wiki_group_hints chats.
            rstore = report_store if report_store is not None else getattr(job_processor, "_report_store", None)
            group_hints = rstore.wiki_group_hints() if rstore is not None else {}
            chats_by_group: dict[str, list[str]] = {}
            for cid, grp in group_hints.items():
                if grp:
                    chats_by_group.setdefault(grp, []).append(cid)
            for grp, grp_cids in chats_by_group.items():
                grp_items = [
                    it for it in report_items
                    if it.get("category") in ("gap", "retrieved") and str(it.get("suggested_group") or "") == grp
                ]
                if not grp_items:
                    continue
                grp_url = f"{base_confirm}#group={quote(grp)}" if base_confirm else ""
                grp_card = build_nightly_report_card(saved, report_items, group_name=grp, confirm_url=grp_url)
                for cid in grp_cids:
                    try:
                        await send_card(cid, grp_card)
                        if cid not in notified:
                            notified.append(cid)
                    except Exception as exc:
                        logger.warning("failed to push group audit card to chat=%s group=%s: %s", cid, grp, exc)
            # 2) Send overall summary card to configured notify_chats.
            if chat_ids:
                card = build_nightly_report_card(saved, report_items, confirm_url=base_confirm)
                for cid in chat_ids:
                    try:
                        await send_card(cid, card)
                        if cid not in notified:
                            notified.append(cid)
                    except Exception as exc:
                        logger.warning("failed to push nightly audit card to chat=%s: %s", cid, exc)
            if notified:
                saved["notified_chats"] = notified
        return saved

    @app.get("/internal/team-kb/audit/items", include_in_schema=False)
    async def get_internal_audit_items(
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Allow the intranet JKS confirmation page to display current audit items."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            return {"report": None, "items": []}
        return team_kb_audit.list_for_confirm()

    @app.post("/internal/team-kb/audit/items/{item_id}/confirm", include_in_schema=False)
    async def confirm_internal_audit_item(
        item_id: int,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Record an intranet text answer (qa_archive) or pending review upload for one audit item."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        try:
            item = team_kb_audit.confirm_item(
                item_id,
                mode=str(payload.get("mode") or ""),
                qa_store=qa_store,
                answer=str(payload.get("answer") or ""),
                canonical_question=str(payload.get("canonical_question") or ""),
                review_id=str(payload.get("review_id") or ""),
                doc_path=str(payload.get("doc_path") or ""),
                operator=str(payload.get("operator") or ""),
            )
        except AuditError as exc:
            detail = str(exc)
            raise HTTPException(status_code=404 if detail == "audit item not found" else 400, detail=detail) from exc
        return {"ok": True, "item": item}

    @app.get("/internal/team-kb/audit/export", include_in_schema=False)
    async def internal_export_audit(
        status: Optional[str] = None,
        format: str = "csv",
        group: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Export latest nightly audit report (including original bot answer) for intranet JKS."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        fmt = "md" if format == "md" else "csv"
        return team_kb_audit.export_report(status=status, fmt=fmt, group=group, include_counts=True)

    @app.get("/internal/team-kb/workbench", include_in_schema=False)
    async def get_internal_workbench(
        days: int = 0,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Aggregated read-only + actionable data for the intranet Team KB member workbench."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        audit_data = team_kb_audit.list_for_confirm() if team_kb_audit is not None else {"report": None, "items": []}
        norm_days = 0 if int(days or 0) <= 0 else min(int(days), 30)
        feedback_items = team_kb_audit.recent_feedback_and_failures(days=norm_days, limit=200) if team_kb_audit is not None else []
        pending_reviews: list[dict[str, Any]] = []
        rejected_reviews: list[dict[str, Any]] = []
        if team_kb_reviews is not None:
            p_rows, _ = team_kb_reviews.list_reviews("pending", limit=100, offset=0)
            r_rows, _ = team_kb_reviews.list_reviews("rejected", limit=30, offset=0)
            keep_keys = (
                "review_id", "uploader", "group_name", "owner", "file_name", "target_path", "title",
                "cases", "review_kind", "hits", "uploaded_at", "received_at", "status", "note",
                "decided_by", "decided_at", "apply_ok", "apply_message",
            )
            pending_reviews = [{k: row.get(k) for k in keep_keys} for row in p_rows]
            rejected_reviews = [{k: row.get(k) for k in keep_keys} for row in r_rows]
        return {
            "ok": True,
            "days": norm_days,
            "feedback_items": feedback_items,
            "audit": audit_data,
            "reviews": {
                "pending": pending_reviews,
                "rejected": rejected_reviews,
            },
        }

    def require_gap_store(authorization: str | None, worker_id: str | None) -> TeamKbAuditStore:
        require_team_kb_questions(authorization, worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=503, detail="team kb audit unavailable")
        return team_kb_audit

    @app.get("/internal/team-kb/workbench/open-gaps", include_in_schema=False)
    def open_gaps(limit: int = 200, authorization: Optional[str] = Header(default=None),
                  x_feishu_worker_id: Optional[str] = Header(default=None)) -> dict[str, Any]:
        store = require_gap_store(authorization, x_feishu_worker_id)
        return {"ok": True, "items": store.list_open_gaps(limit)}

    @app.post("/internal/team-kb/workbench/coverage/mark", include_in_schema=False)
    def mark_coverage(payload: dict[str, Any], authorization: Optional[str] = Header(default=None),
                      x_feishu_worker_id: Optional[str] = Header(default=None)) -> dict[str, Any]:
        store = require_gap_store(authorization, x_feishu_worker_id)
        try:
            return {"ok": True, "marked": store.mark_items_covered(payload.get("entries", []))}
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail="invalid coverage batch") from exc

    @app.post("/internal/team-kb/workbench/coverage/reopen", include_in_schema=False)
    def reopen_coverage(payload: dict[str, Any], authorization: Optional[str] = Header(default=None),
                        x_feishu_worker_id: Optional[str] = Header(default=None)) -> dict[str, Any]:
        store = require_gap_store(authorization, x_feishu_worker_id)
        try:
            item = store.reopen_covered_item(str(payload.get("item_type") or ""), str(payload.get("item_id") or ""),
                                             operator=str(payload.get("operator") or ""))
        except AuditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "item": item}

    _add_workbench_qa_routes(app, require_worker, qa_store, qa_service, team_kb_audit)

    @app.get("/internal/team-kb/workbench/summary", include_in_schema=False)
    async def get_internal_workbench_summary(
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Lightweight badge counts for the intranet member workbench."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        counts = team_kb_audit.workbench_badge_counts() if team_kb_audit is not None else {"feedback_open": 0, "audit_open": 0}
        counts["reviews_pending"] = team_kb_reviews.count_pending() if team_kb_reviews is not None else 0
        qa_counts = qa_store.count_records(domain=DOMAIN_TEAM_KB) if qa_store is not None else {}
        counts["qa_pending_count"] = qa_counts.get(QA_PENDING, 0)
        counts["qa_total_count"] = sum(qa_counts.get(status, 0) for status in QA_STATUSES)
        return {"ok": True, "counts": counts}

    @app.get("/internal/team-kb/workbench/feedback", include_in_schema=False)
    async def get_internal_workbench_feedback(
        days: int = 0,
        status: str = "open",
        group: str = "all",
        page: int = 1,
        page_size: int = 15,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            return {"ok": True, "items": [], "total": 0, "total_status": 0, "open_count": 0, "covered_count": 0, "group_counts": {}, "page": 1, "page_size": 15}
        data = team_kb_audit.workbench_feedback_page(days=days, status=status, group=group, page=page, page_size=page_size)
        return {"ok": True, **data}

    @app.get("/internal/team-kb/workbench/feedback/export", include_in_schema=False)
    async def internal_export_workbench_feedback(
        format: str = "csv",
        days: int = 0,
        status: str = "open",
        group: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        return team_kb_audit.export_workbench_feedback(fmt=format, days=days, status=status, group=group)

    @app.get("/internal/team-kb/workbench/audit", include_in_schema=False)
    async def get_internal_workbench_audit(
        status: str = "open",
        group: str = "all",
        page: int = 1,
        page_size: int = 15,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            return {"ok": True, "report": None, "open_count": 0, "covered_count": 0, "valid_total": 0, "summary_counts": {"active": 0, "open": 0, "reviewing": 0, "covered": 0, "resolved": 0, "dismissed": 0}, "items": [], "total": 0, "total_status": 0, "group_counts": {}, "page": 1, "page_size": 15}
        data = team_kb_audit.workbench_audit_page(status=status, group=group, page=page, page_size=page_size)
        return {"ok": True, **data}

    @app.get("/internal/team-kb/workbench/reviews", include_in_schema=False)
    async def get_internal_workbench_reviews(
        status: str = "pending",
        group: str = "all",
        page: int = 1,
        page_size: int = 15,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_reviews is None:
            return {"ok": True, "items": [], "total": 0, "total_status": 0, "group_counts": {}, "page": 1, "page_size": 15}
        data = team_kb_reviews.list_reviews_paged(status=status, group=group, page=page, page_size=page_size)
        return {"ok": True, **data}

    @app.get("/internal/team-kb/workbench/resolved", include_in_schema=False)
    async def get_internal_workbench_resolved(
        days: int = 0,
        group: str = "all",
        submitter: str = "",
        page: int = 1,
        page_size: int = 15,
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            return {"ok": True, "items": [], "total": 0, "total_status": 0, "group_counts": {}, "submitters": [], "page": 1, "page_size": 15}
        data = team_kb_audit.workbench_resolved_page(days=days, group=group, submitter=submitter, page=page, page_size=page_size)
        return {"ok": True, **data}

    @app.get("/internal/team-kb/workbench/resolved/export", include_in_schema=False)
    async def internal_export_resolved(
        days: int = 0,
        group: str = "all",
        submitter: str = "",
        format: str = "csv",
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        fmt = "md" if format == "md" else "csv"
        content, media_type, filename = team_kb_audit.export_resolved(days=days, group=group, submitter=submitter, fmt=fmt)
        return {"ok": True, "content": content, "media_type": media_type, "filename": filename}

    @app.post("/internal/team-kb/feedback/{message_id}/confirm", include_in_schema=False)
    async def confirm_internal_feedback_item(
        message_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Resolve a recent thumbs-down/failed question via text answer (qa_archive) or pending review upload."""
        require_team_kb_questions(authorization, x_feishu_worker_id)
        if team_kb_audit is None:
            raise HTTPException(status_code=404, detail="team kb audit unavailable")
        try:
            res = team_kb_audit.resolve_feedback_item(
                message_id,
                mode=str(payload.get("mode") or ""),
                qa_store=qa_store,
                answer=str(payload.get("answer") or ""),
                canonical_question=str(payload.get("canonical_question") or ""),
                review_id=str(payload.get("review_id") or ""),
                doc_path=str(payload.get("doc_path") or ""),
                operator=str(payload.get("operator") or ""),
            )
        except AuditError as exc:
            detail = str(exc)
            raise HTTPException(status_code=404 if detail == "feedback item not found" else 400, detail=detail) from exc
        return {"ok": True, "item": res}

    @app.post("/internal/team-kb/questions/{question_id}/answer", include_in_schema=False)
    async def answer_team_kb_question(
        question_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, str]:
        store = require_team_kb_questions(authorization, x_feishu_worker_id)
        try:
            answer = parse_answer(payload)
        except QuestionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        question = store.finish(question_id, answer, max_age=TEAM_KB_TIMEOUT_SECONDS)
        if question is None:
            raise HTTPException(status_code=404, detail="question not found, already answered or timed out")
        logger.warning("team kb answer received id=%s ok=%s model=%s sources=%s error=%s", question_id, answer["ok"],
                       answer["model"], [s["title"] for s in answer["sources"]], answer["error"])
        try:
            await job_processor.deliver_team_kb_answer(question, format_reply(answer), answer=answer)
        except Exception:  # noqa: BLE001 - the answer is stored; only the Feishu reply failed
            logger.exception("team kb answer reply failed id=%s", question_id)
        return {"status": "ok"}

    @app.post("/internal/worker/jobs/{message_id}/followup", include_in_schema=False)
    async def worker_job_followup(
        message_id: str,
        payload: dict[str, Any],
        authorization: Optional[str] = Header(default=None),
        x_feishu_worker_id: Optional[str] = Header(default=None),
    ) -> dict[str, str]:
        """A background result (开服配置检查 screenshots) for a job the same Worker already finished."""
        worker_id = require_worker(authorization, x_feishu_worker_id)
        job = job_store.get(message_id)
        if job is None or job.worker_id != worker_id:
            raise HTTPException(status_code=404, detail="worker job not found")
        try:
            plan = parse_plan(job.plan_json, max_steps=config.muliu.max_steps)
            followup = parse_followup(payload)
        except (MuliuPlanError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if executable_contracts is None or executable_contracts.backend_for(plan.steps[0]) != BACKEND_BAYE_CHECK:
            raise HTTPException(status_code=422, detail="job does not accept follow-ups")
        if followup["check_id"] in delivered_followups:
            return {"status": "duplicate"}
        if feishu_client is None:
            raise HTTPException(status_code=503, detail="feishu client unavailable")
        image_keys: list[tuple[str, str]] = []
        for image in followup["images"]:
            try:
                key = await feishu_client.upload_image(image["data"], "{}.png".format(image["name"] or "screenshot"))
                image_keys.append((image["label"], key))
            except Exception:  # noqa: BLE001 - still deliver the text result
                logger.warning("baye follow-up image upload failed message_id=%s", message_id, exc_info=True)
        delivered_followups.add(followup["check_id"])
        if judge_ai_client is not None and should_judge(followup):
            # AI may outlast the Worker's 30 s request timeout: accept now, judge and reply in the background.
            task = asyncio.create_task(judge_and_reply(message_id, followup, image_keys))
            judge_tasks.add(task)
            task.add_done_callback(judge_tasks.discard)
            return {"status": "accepted"}
        try:
            await feishu_client.reply_card(message_id, build_followup_card(followup, image_keys))
        except Exception:
            delivered_followups.discard(followup["check_id"])  # let the Worker retry
            raise
        logger.warning(
            "baye follow-up delivered message_id=%s check_id=%s status=%s images=%s",
            message_id, followup["check_id"], followup["status"], len(image_keys),
        )
        return {"status": "accepted"}


TEAM_KB_MAX_WAIT_SECONDS = 25.0
TEAM_KB_POLL_SECONDS = 0.5
TEAM_KB_SWEEP_SECONDS = 10.0


def _add_duty_routes(app: FastAPI, queries: DutyQueries) -> None:
    def authorize(authorization: Optional[str]) -> None:
        if not queries.worker_authorized(authorization):
            raise HTTPException(status_code=401, detail="invalid duty worker authorization")

    @app.post("/internal/worker/duty/claim", include_in_schema=False)
    async def claim_duty(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        return {"items": queries.claim()}

    @app.post("/internal/worker/duty/{question_id}/answer", include_in_schema=False)
    async def answer_duty(question_id: str, payload: dict[str, Any],
                          authorization: Optional[str] = Header(default=None)) -> dict[str, str]:
        authorize(authorization)
        try:
            finished = await queries.finish(question_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not finished:
            raise HTTPException(status_code=404, detail="duty claim not active")
        return {"status": "ok"}


async def _reply_table_question(feishu_client: Any, message_id: str, text: str) -> None:
    if feishu_client is not None:
        try:
            await feishu_client.reply_text(message_id, text)
        except Exception:
            logger.warning("table reply failed")


async def _watch_team_kb_questions(store: TeamKbQuestionStore, job_processor: MessageJobProcessor,
                                  duty_queries: Optional[DutyQueries] = None, *, feishu_client: Any = None) -> None:
    while True:
        await asyncio.sleep(TEAM_KB_SWEEP_SECONDS)
        await _deliver_expired_team_kb_questions(store, job_processor)
        try:
            for item in store.expire(source=TABLE_QUESTION_SOURCE):
                await _reply_table_question(feishu_client, item["question_id"], TABLE_UNAVAILABLE)
        except Exception:
            logger.warning("table queue expiry failed")
        if duty_queries is not None and duty_queries.token:
            try:
                await duty_queries.expire()
            except Exception:
                logger.warning("duty queue expiry failed")


async def _deliver_expired_team_kb_questions(store: TeamKbQuestionStore, job_processor: MessageJobProcessor) -> None:
    """Tell askers when the intranet team-kb service did not pick up or answer their question in time."""
    try:
        expired = store.expire()
    except Exception:  # noqa: BLE001 - keep the watcher alive
        logger.exception("team kb question expiry failed")
        return
    for question in expired:
        logger.warning("team kb question expired id=%s error=%s", question["question_id"], question["error"])
        try:
            claimed = question["claimed_at"] > 0
            reply = CLAIMED_TIMEOUT_REPLY if claimed else UNAVAILABLE_REPLY
            kind = "team_kb_timeout" if claimed else "team_kb_unavailable"
            await job_processor.deliver_team_kb_answer(question, reply, kind=kind)
        except Exception:  # noqa: BLE001
            logger.exception("team kb timeout reply failed id=%s", question["question_id"])


class _WorkerLeaseMonitor:
    """Commit expirations before claiming. Own slow Feishu deliveries until shutdown."""

    def __init__(self, store: MessageJobStore, processor: MessageJobProcessor, timeout: float) -> None:
        self._store = store
        self._processor = processor
        self._timeout = timeout
        self._notifications: set[asyncio.Task[None]] = set()

    def scan(self) -> None:
        for job in self._store.expire_worker_leases(self._timeout):
            logger.warning("worker lease expired message_id=%s worker_id=%s", job.message_id, job.worker_id)
            task = asyncio.create_task(self._notify(job))
            self._notifications.add(task)
            task.add_done_callback(self._notifications.discard)

    async def watch(self) -> None:
        interval = min(max(1.0, self._timeout / 3), 30.0)
        while True:
            await asyncio.sleep(interval)
            try:
                self.scan()
            except sqlite3.Error:
                logger.exception("worker lease scan failed")

    async def _notify(self, job: MessageJob) -> None:
        try:
            result = _worker_lease_unknown_result(job)
            reply = format_execution_result(result)
            await self._processor.deliver_execution_result(
                job,
                job.confirmation_message_id or job.message_id,
                reply,
                status_card=build_execution_status_card(result, detail=result_card_detail(reply, result)),
            )
        except Exception:
            logger.exception("worker lease notification failed message_id=%s", job.message_id)

    async def drain(self) -> None:
        tasks = tuple(self._notifications)
        if not tasks:
            return
        try:
            await asyncio.wait(tasks, timeout=2)
        finally:
            for task in tasks:
                if not task.done():
                    logger.warning("cancelling slow worker lease notification at shutdown")
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _worker_lease_unknown_result(job: Any):
    from .muliu_executor import MuliuExecutionResult

    try:
        summary = parse_plan(job.plan_json).summary
    except MuliuPlanError:
        summary = job.text
    return MuliuExecutionResult(
        summary=summary,
        step_results=[],
        result_unknown_reason=job.last_error,
    )


def _create_default_app() -> FastAPI:
    try:
        return create_app()
    except ConfigError as exc:
        detail = str(exc)
        # Loud on purpose: the fallback app starts "successfully" but serves no Feishu / Worker traffic.
        logger.error("CONFIG ERROR — service is NOT running (only /health is served): %s", detail)
        fallback = FastAPI(title="Feishu Muliu Server Operations Bot")

        @fallback.get("/health")
        async def health() -> dict[str, str]:
            return {"status": "missing_config", "detail": detail}

        return fallback


app = _create_default_app()
