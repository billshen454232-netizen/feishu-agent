"""Long-lived intranet worker that claims gateway-approved Muliu plans."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

from .config import AppConfig, ConfigError, muliu_config_for_route
from .environment_snapshot import EnvironmentSnapshot, EnvironmentSource
from .ops_config_drafts import MAX_DRAFT_BYTES, decode_json, validate_environment_fields
from .message_jobs import WORKER_REGIONS
from .muliu_executor import (
    MuliuExecutionError, MuliuExecutionResult, MuliuExecutor, MuliuStepResult, MuliuSubmittedError, MuliuTransportError,
)
from .muliu_firewall import MuliuFirewall
from .muliu_plan import MuliuPlan, MuliuPlanError, MuliuStep, parse_plan
from .operation_message import mask_sensitive_operation_data
from .muliu_routing import MuliuPlanRouteResolver, MuliuRouteSnapshot, MuliuRoutingError
from .server_manager import ROUTE_API, ROUTES, ServerManagerClient, ServerManagerStepRunner, translate
from .baye_check import BayeCheckCoordinator, BayeCheckError, BayeCheckSubmitUnknown
from .muliu_script_catalog import BACKEND_BAYE_CHECK, BACKEND_GMT_SEASON, BACKEND_GMT_TAB, BACKEND_GVG_CHANGE, BACKEND_GVG_QUERY, BACKEND_MULIU
from .gmt_season import GMT_SEASON_PATH, GmtSeasonClient, SeasonRequest, is_gmt_season_apply
from .gmt_server_tab import GMT_TAB_PATH, GmtClient, GmtError, GmtResultUnknown, PAGE as GMT_PAGE, QUERY as GMT_QUERY
from .gvg_connection import GvgChangeStore, GvgQueryError, WeeklyGvgChange, WeeklyGvgScope, list_weekly_gvg
from .worker_protocol import serialize_execution_result

logger = logging.getLogger(__name__)


class GatewayWorkerClientError(RuntimeError):
    """Raised when the worker cannot safely use the gateway's internal API."""


class WorkerEnvironmentStore(EnvironmentSource):
    """Both regional claim loops share this single-flight poller and last good snapshot."""

    def __init__(self, baseline: Path, cache: Path) -> None:
        super().__init__()
        self._cache = cache
        self._refresh = asyncio.Lock()
        self._next_poll = 0.0
        try:
            self._active = self._decode(cache.read_bytes())
            return
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            logger.warning("invalid environment cache (%s), using local baseline", type(exc).__name__)
        data = decode_json(baseline.read_bytes())
        self._active = self._validate(data, 0, "")

    @staticmethod
    def _validate(data: Any, revision: int, updated_at: str) -> EnvironmentSnapshot:
        validate_environment_fields(data)
        if not data["regions"]:
            raise ValueError("empty regions")
        if "gvg_clusters" in data:
            WeeklyGvgScope.from_data(data)
        return EnvironmentSnapshot.build(data, revision, updated_at)

    @classmethod
    def _decode(cls, content: bytes) -> EnvironmentSnapshot:
        if len(content) > MAX_DRAFT_BYTES + 4096:
            raise ValueError("oversized environment snapshot")
        value = decode_json(content)
        if not isinstance(value, dict) or set(value) != {"revision", "sha256", "updated_at", "environments"}:
            raise ValueError("invalid environment response")
        rev = value["revision"]
        if type(rev) is not int or not 0 <= rev < 2**63 or not isinstance(value["updated_at"], str):
            raise ValueError("invalid environment version")
        data = value["environments"]
        if not isinstance(data, dict) or "schema_version" not in data:
            raise ValueError("missing schema version")
        view = cls._validate(data, rev, value["updated_at"])
        if value["sha256"] != view.sha256:
            raise ValueError("environment digest mismatch")
        return view

    def _install(self, content: bytes) -> None:
        view = self._decode(content)
        with self._lock:
            if view.revision < self._active.revision:
                raise ValueError("outdated environment response")
            self._cache.parent.mkdir(parents=True, exist_ok=True)
            temp = tempfile.NamedTemporaryFile(dir=self._cache.parent, delete=False)
            try:
                with temp:
                    temp.write(content)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp.name, self._cache)
                self._active = view
            finally:
                Path(temp.name).unlink(missing_ok=True)

    async def sync(self, client: GatewayWorkerClient, *, stale: EnvironmentSnapshot | None = None) -> bool:
        async with self._refresh:
            view = self.current()
            if (stale is not None and stale is not view) or (stale is None and time.monotonic() < self._next_poll):
                return True
            try:
                response = await client._request("GET", "/internal/worker/server-environments", None,
                                                 etag=view.etag if stale is None else None)
                if response.status_code == 304 and stale is None:
                    return True
                if response.status_code != 200:
                    raise GatewayWorkerClientError("environment download failed")
                await asyncio.to_thread(self._install, response.content)
                return True
            except (GatewayWorkerClientError, OSError, ValueError) as exc:
                logger.warning("environment refresh failed (%s), retaining v%s", type(exc).__name__, view.revision)
                return False
            finally:
                self._next_poll = time.monotonic() + 30


@dataclass(frozen=True)
class ClaimedWorkerJob:
    message_id: str
    plan_json: str
    route_region: str
    # Gateway's per-step route (muliu / api) from the admin switches; empty = all Muliu.
    step_routes: tuple[str, ...] = field(default_factory=tuple)
    environment: EnvironmentSnapshot | None = field(default=None, compare=False, repr=False)


class GatewayWorkerClient:
    """Authenticated client for the two gateway-only worker endpoints."""

    def __init__(self, config: AppConfig, http_client: httpx.AsyncClient | None = None, *,
                 environments: WorkerEnvironmentStore | None = None) -> None:
        self._config = config
        self.environments = environments
        self._client = http_client or httpx.AsyncClient(timeout=30)
        self._owns_client = http_client is None

    async def close(self) -> None:
        """Close only the HTTP client created by this protocol client."""
        if self._owns_client:
            await self._client.aclose()

    async def claim(self, route_region: str | None = None) -> ClaimedWorkerJob | None:
        """Keep the original no-argument protocol entry point."""
        return await self.claim_next_job(route_region)

    async def claim_next_job(self, route_region: str | None = None) -> ClaimedWorkerJob | None:
        if route_region is not None and route_region not in WORKER_REGIONS:
            raise ValueError("invalid worker route_region")
        payload: dict[str, object] = {} if route_region is None else {"route_region": route_region}
        source = self.environments
        if source:
            await source.sync(self)
        for attempt in range(2):
            view = source.current() if source else None
            if view:
                payload.update(env_revision=view.revision, env_sha256=view.sha256)
            response = await self._request("POST", "/internal/worker/jobs/claim", payload)
            if response.status_code == 204:
                return None
            data = self._response_json(response)
            if data.get("config_stale") is not True:
                break
            if attempt or not source or not await source.sync(self, stale=view):
                return None
        message_id = data.get("message_id")
        plan_json = data.get("plan_json")
        claimed_region = data.get("route_region")
        if (
            not isinstance(message_id, str)
            or not message_id
            or not isinstance(plan_json, str)
            or not plan_json
            or not isinstance(claimed_region, str)
        ):
            raise GatewayWorkerClientError("gateway 返回的领取任务格式无效")
        raw_routes = data.get("step_routes") or []
        if not isinstance(raw_routes, list) or not all(item in ROUTES for item in raw_routes):
            raise GatewayWorkerClientError("gateway 返回的执行路线格式无效")
        return ClaimedWorkerJob(
            message_id=message_id,
            plan_json=plan_json,
            route_region=claimed_region,
            step_routes=tuple(raw_routes), environment=view,
        )

    async def heartbeat(self, message_id: str) -> bool:
        response = await self._request(
            "POST",
            "/internal/worker/jobs/{}/heartbeat".format(message_id),
            {},
        )
        if response.status_code == 404:
            return False
        self._response_json(response)
        return True

    async def submit_result(self, message_id: str, result: MuliuExecutionResult) -> bool:
        response = await self._request(
            "POST",
            "/internal/worker/jobs/{}/result".format(message_id),
            {"result": serialize_execution_result(result)},
        )
        if response.status_code == 404:
            return False
        self._response_json(response)
        return True

    async def submit_followup(self, message_id: str, payload: dict[str, object]) -> bool:
        """Post a later result for an already finished job (e.g. a background 开服配置检查)."""
        response = await self._request(
            "POST",
            "/internal/worker/jobs/{}/followup".format(message_id),
            payload,
        )
        if response.status_code == 404:
            return True  # job unknown to the Gateway: nothing to deliver to, do not retry forever
        self._response_json(response)
        return True

    async def _request(self, method: str, path: str, payload: dict[str, object] | None, *,
                       etag: str | None = None) -> httpx.Response:
        try:
            response = await self._client.request(
                method,
                "{}{}".format(self._config.runtime.gateway_base_url, path),
                headers={
                    "Authorization": "Bearer {}".format(self._config.runtime.worker_token),
                    "X-Feishu-Worker-ID": self._config.runtime.worker_id,
                    **({"If-None-Match": etag} if etag else {}),
                },
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise GatewayWorkerClientError("连接 gateway 失败：{}".format(exc)) from exc
        if response.status_code in {401, 403}:
            raise GatewayWorkerClientError("gateway 拒绝 Worker 身份认证")
        if response.status_code >= 500:
            raise GatewayWorkerClientError("gateway 服务端错误：HTTP {}".format(response.status_code))
        return response

    @staticmethod
    def _response_json(response: httpx.Response) -> dict[str, Any]:
        if not 200 <= response.status_code < 300:
            try:
                detail = str(response.json().get("detail") or "")[:300]
            except (ValueError, AttributeError):
                detail = ""
            raise GatewayWorkerClientError(
                "gateway 返回 HTTP {}{}".format(response.status_code, "：" + detail if detail else "")
            )
        try:
            value = response.json()
        except ValueError as exc:
            raise GatewayWorkerClientError("gateway 返回非 JSON 响应") from exc
        if not isinstance(value, dict):
            raise GatewayWorkerClientError("gateway 返回 JSON 格式无效")
        return value


class MuliuWorker:
    """One sequential polling loop per region, with a shared control plane."""

    def __init__(
        self,
        config: AppConfig,
        firewall: MuliuFirewall,
        gateway_client: GatewayWorkerClient,
        route_resolver: MuliuPlanRouteResolver,
        call_contracts: Any | None = None,
        baye_checks: Optional[BayeCheckCoordinator] = None,
        *, gmt_transport: httpx.BaseTransport | None = None,
    ) -> None:
        if config.runtime.role != "worker":
            raise ValueError("MuliuWorker 只能在 runtime.role=worker 时运行")
        self._config = config
        self._firewall = firewall
        self._gateway_client = gateway_client
        self._route_resolver = route_resolver
        self._call_contracts = call_contracts
        self._baye_checks = baye_checks
        self._stopping = asyncio.Event()
        self._sm_http: dict[str, httpx.Client] = {}
        self._sm_clients: dict[str, ServerManagerClient] = {}
        self._sm_inventory: dict[str, tuple[float, set[str]]] = {}
        self._gmt_clients: dict[str, GmtClient] = {}
        self._gmt_transport = gmt_transport

    async def run_forever(self) -> None:
        logger.warning(
            "worker polling started worker_id=%s gateway=%s",
            self._config.runtime.worker_id,
            self._config.runtime.gateway_base_url,
        )
        lanes = [asyncio.create_task(self._poll(region), name=f"muliu-{region}") for region in WORKER_REGIONS]
        try:
            # Cancelling a to_thread awaiter does not stop its HTTP calls. Keep leases
            # alive and drain accepted jobs before closing any shared resources.
            await asyncio.wait(lanes)
        finally:
            self.stop()
            await asyncio.gather(*lanes, return_exceptions=True)
            await self._close_clients()

    async def _close_clients(self) -> None:
        try:
            if self._baye_checks is not None:
                await self._baye_checks.stop()  # Follow-ups also use the gateway client.
        finally:
            clients = list(self._sm_http.values())
            clients.extend(gmt.http for gmt in self._gmt_clients.values())
            for client in clients:
                try:
                    client.close()
                except Exception:
                    logger.exception("worker regional client close failed")
            self._sm_http.clear()
            self._sm_clients.clear()
            self._sm_inventory.clear()
            self._gmt_clients.clear()
            await self._gateway_client.close()

    def stop(self) -> None:
        self._stopping.set()

    async def _poll(self, region: str) -> None:
        while not self._stopping.is_set():
            try:
                if await self.run_once(region):
                    continue
            except GatewayWorkerClientError:
                logger.exception("gateway worker request failed region=%s", region)
            except Exception:  # noqa: BLE001 - isolate failures to this region
                logger.exception("unexpected Muliu worker loop error region=%s", region)
            try:
                await asyncio.wait_for(self._stopping.wait(), self._config.runtime.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def run_once(self, route_region: str | None = None) -> bool:
        """Claim, execute and report one job. Return False if no work was available."""
        job = await self._gateway_client.claim_next_job(route_region)
        if job is None:
            return False
        if job.environment and self._route_resolver.source:
            with self._route_resolver.source.pin(job.environment):
                await self._execute_claimed_job(job, route_region)
        else:
            await self._execute_claimed_job(job, route_region)
        return True

    async def _execute_claimed_job(self, job: ClaimedWorkerJob, region: str | None = None) -> None:
        lost = threading.Event()
        heartbeat = asyncio.create_task(self._heartbeat_until_done(job.message_id, lost))
        try:
            await self._execute_and_report(job, region, lost)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _execute_and_report(self, job: ClaimedWorkerJob, region: str | None, lost: threading.Event) -> None:
        try:
            if region is not None and job.route_region != region:
                raise MuliuRoutingError("Gateway 返回的执行区与领取通道不一致")
            plan = parse_plan(job.plan_json, max_steps=self._config.muliu.max_steps)
            self._firewall.validate(plan)
            gateway_snapshot = MuliuRouteSnapshot.from_region(job.route_region)
            local_snapshot = self._route_resolver.resolve(plan)
            if local_snapshot != gateway_snapshot:
                raise MuliuRoutingError("Gateway 路由分类与 Worker 本地服号归属不一致")
            backends = [self._call_contracts.backend_for(step) if self._call_contracts is not None else ""
                        for step in plan.steps]
            if any(step.path == GMT_TAB_PATH and backend != BACKEND_GMT_TAB
                   for step, backend in zip(plan.steps, backends)):
                raise MuliuPlanError("GMT 页签缺少受控 Worker 后端")
            if any((step.path == GMT_SEASON_PATH) != (backend == BACKEND_GMT_SEASON)
                   for step, backend in zip(plan.steps, backends)):
                raise MuliuPlanError("GMT 战区赛季缺少受控 Worker 后端")
            # Dedicated backends are independently validated by the resolver.
            routed_config = (muliu_config_for_route(self._config.muliu, local_snapshot.region, local_snapshot.identifier)
                             if "" in backends or BACKEND_BAYE_CHECK in backends or BACKEND_MULIU in backends else None)
        except (ConfigError, MuliuPlanError, MuliuRoutingError, ValueError) as exc:
            if lost.is_set():
                return
            result = MuliuExecutionResult(
                summary=_plan_summary_or_request_text(job.plan_json),
                step_results=[],
                failed_step_number=1,
                failure_reason="Worker 本地重新校验失败：{}".format(exc),
            )
            accepted = await self._gateway_client.submit_result(job.message_id, result)
            if not accepted:
                logger.error("gateway no longer accepts invalid-plan result message_id=%s", job.message_id)
            return

        if lost.is_set():
            return
        if backends == [BACKEND_BAYE_CHECK]:
            await self._submit_baye_check(job, plan)
            return

        try:
            if backends == [BACKEND_GMT_SEASON]:
                result = await asyncio.to_thread(self._execute_gmt_season, plan, local_snapshot.region, lost)
            elif backends in ([BACKEND_GVG_QUERY], [BACKEND_GVG_CHANGE]):
                result = await asyncio.to_thread(self._execute_gvg, plan, job.message_id)
            else:
                api_steps, api_runner = (await self._api_route(plan, job, local_snapshot.region)
                                         if "" in backends else (None, None))
                if lost.is_set():
                    return  # Lease revoked during inventory lookup. Never start a new operation.

                def run_gmt(step: MuliuStep) -> str:
                    return self._execute_gmt_tab(step, local_snapshot.region)

                worker_steps = {index: run_gmt for index, backend in enumerate(backends, 1)
                                if backend == BACKEND_GMT_TAB}
                result = await self._execute_with_read_only_retry(
                    MuliuExecutor(routed_config), plan, job.message_id, api_steps, api_runner,
                    lost=lost, worker_steps=worker_steps,
                )
        except MuliuSubmittedError as exc:
            if exc.submitted:
                result = MuliuExecutionResult(
                    summary=plan.summary,
                    step_results=[],
                    result_unknown_reason=str(exc),
                )
            else:
                result = MuliuExecutionResult(
                    summary=plan.summary,
                    step_results=[],
                    failed_step_number=1,
                    failure_reason=str(exc),
                )
        except MuliuExecutionError as exc:
            result = MuliuExecutionResult(
                summary=plan.summary,
                step_results=[],
                failed_step_number=1,
                failure_reason=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - execution may have reached Muliu
            logger.exception("worker execution crashed message_id=%s", job.message_id)
            result = MuliuExecutionResult(
                summary=plan.summary,
                step_results=[],
                result_unknown_reason="内网 Worker 执行时发生异常：{}；请勿重复确认或重试".format(exc),
            )

        if lost.is_set():
            return
        accepted = await self._gateway_client.submit_result(job.message_id, result)
        if not accepted:
            logger.error("gateway no longer accepts result message_id=%s", job.message_id)

    def _gmt_session(self, region: str) -> tuple[GmtClient, str, str]:
        origin = self._config.gmt_origins.get(region)
        route = self._config.muliu.routes.get(region)
        if not origin or route is None or not route.enabled:
            raise GmtError(f"Worker 尚未配置该服的 GMT，请检查 gmt.origins.{region} 和对应运维账号。")
        if region not in self._gmt_clients:
            self._gmt_clients[region] = GmtClient(httpx.Client(
                base_url=origin, timeout=15, follow_redirects=False, transport=self._gmt_transport,
                headers={"X-Requested-With": "XMLHttpRequest", "Origin": origin, "Referer": origin + GMT_PAGE},
            ))
        return self._gmt_clients[region], route.username, route.password

    def _execute_gmt_season(self, plan: Any, region: str, lost: threading.Event) -> MuliuExecutionResult:
        step = plan.steps[0]
        try:
            if region != "overseas" or plan.route_scope != "overseas" or len(plan.steps) != 1:
                raise GmtError("GMT 战区赛季只允许在海外分区单步执行。")
            request = SeasonRequest.from_args(step.args)
            gmt, username, password = self._gmt_session(region)
            season = GmtSeasonClient(gmt, self._route_resolver.assets(), can_write=lambda: not lost.is_set())
            season.ensure_session(username, password)
            log = season.execute(request)
        except GmtResultUnknown as exc:
            if is_gmt_season_apply(step):
                return MuliuExecutionResult(summary=plan.summary, step_results=[], result_unknown_reason=str(exc))
            return MuliuExecutionResult(summary=plan.summary, step_results=[], failed_step_number=1, failure_reason=str(exc))
        except GmtError as exc:
            return MuliuExecutionResult(summary=plan.summary, step_results=[], failed_step_number=1, failure_reason=str(exc))
        except Exception as exc:
            # Write and readback exceptions are already classified by the protocol client.
            # Keep exception text, URLs, HTTP data and credentials out of logs and replies.
            logger.warning("GMT season preflight failed (%s)", type(exc).__name__)
            return MuliuExecutionResult(summary=plan.summary, step_results=[], failed_step_number=1,
                                        failure_reason="GMT 赛季提交前读取失败，未提交修改。")
        return MuliuExecutionResult(summary=plan.summary, step_results=[MuliuStepResult(
            step_number=1, description=step.description, path=step.path, args=list(step.args), succeeded=True, log=log,
        )])

    def _execute_gmt_tab(self, step: MuliuStep, region: str) -> str:
        mode = step.args[0] if step.args else ""
        if len(step.args) != {"query": 2, "preview": 4, "apply": 5}.get(mode):
            raise MuliuExecutionError("GMT 页签调用参数不符合合同。")
        host = step.args[1]
        try:
            gmt, username, password = self._gmt_session(region)
            gmt.ensure_session(username, password)
            snapshot = gmt.read_tab(int(host))
            if mode == "query":
                name = " ".join(mask_sensitive_operation_data(snapshot.name).split())[:200]
                return (f"服号：{snapshot.host_num}\n服名：{name}\nGMT ServerId：{snapshot.server_id}\n"
                        f"当前赛季：{snapshot.season}\n当前剧本：{snapshot.scenario}")
            new_season, new_scenario = map(int, step.args[2:4])
            if mode == "preview":
                return gmt.preview(snapshot, new_season, new_scenario)
            if gmt.signature(snapshot, new_season, new_scenario) != step.args[4]:
                raise GmtError("预检后的 GMT 记录已变化，请重新发起。")
            updated = gmt.update_tab(snapshot, new_season, new_scenario)
            return f"{host} 服 GMT 回读成功。赛季 {updated.season}，剧本 {updated.scenario}。"
        except GmtResultUnknown as exc:
            raise MuliuSubmittedError(MuliuExecutionError(str(exc)), submitted=True) from exc
        except GmtError as exc:
            raise MuliuExecutionError(str(exc)) from exc
        except httpx.HTTPError as exc:
            request = exc.response.request if isinstance(exc, httpx.HTTPStatusError) else exc.request
            stage = {
                "/login": "读取登录页",
                "/api/login": "提交登录",
                GMT_PAGE: "读取选服列表页",
                GMT_QUERY: "查询单服记录",
            }.get(request.url.path, "预检请求")
            if isinstance(exc, httpx.HTTPStatusError):
                reason = f"GMT {stage}失败（HTTP {exc.response.status_code}）。"
            elif isinstance(exc, httpx.TimeoutException):
                reason = f"GMT {stage}超时。"
            else:
                reason = f"GMT {stage}失败（{type(exc).__name__}）。"
            if mode == "query" and (isinstance(exc, httpx.TransportError)
                                    or isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500):
                raise MuliuTransportError(reason) from exc
            raise MuliuExecutionError(reason) from exc

    def _execute_gvg(self, plan: Any, message_id: str) -> MuliuExecutionResult:
        step = plan.steps[0]
        mode = step.args[0]
        reason, unknown = "", False
        try:
            settings = self._config.server_manager
            scope = self._route_resolver.weekly_scope(step.args[1])
            if not settings.enabled or scope.route_region not in settings.regions:
                raise GvgQueryError(f"Worker 未启用{scope.label} Server Manager。")
            client = self._sm_client(scope.route_region)
            if mode == "list":
                log = list_weekly_gvg(scope, client.read_gvg_config)
            else:
                change = WeeklyGvgChange(scope, GvgChangeStore(self._config.job_queue.database_path), client, message_id)
                if mode == "apply":
                    log, reason, unknown = change.apply(step.args[2], step.args[3].split(","))
                else:
                    log = change.preview(mode, step.args[2])
        except GvgQueryError as exc:
            return MuliuExecutionResult(summary=plan.summary, step_results=[], failed_step_number=1,
                                        failure_reason=str(exc))
        if unknown:
            return MuliuExecutionResult(summary=plan.summary, step_results=[], result_unknown_reason=log)
        return MuliuExecutionResult(summary=plan.summary, step_results=[MuliuStepResult(
            step_number=1, description=step.description, path=step.path, args=list(step.args),
            succeeded=not reason, log=log,
        )], failed_step_number=1 if reason else None, failure_reason=reason)

    async def _submit_baye_check(self, job: ClaimedWorkerJob, plan: Any) -> None:
        """Submit the UI-automation check and report "submitted" at once; the result follows in the same thread."""
        step = plan.steps[0]
        try:
            if self._baye_checks is None:
                raise BayeCheckError("这台 Worker 未启用开服配置检查（config.json 的 baye_check）")
            expected_open_time = int(step.args[1]) if len(step.args) > 1 else 0  # {timestamp}, checked by the contract
            check_id = await self._baye_checks.submit(job.message_id, step.args[0], expected_open_time)
            result = MuliuExecutionResult(
                summary=plan.summary,
                step_results=[MuliuStepResult(
                    step_number=1, description=step.description, path=step.path, args=list(step.args), succeeded=True,
                    log="[开服配置检查] 已提交到真机自动化（任务 {}），通常 3–10 分钟完成；完成后会在本话题追加结果和两张截图。\n"
                        "AI_OP_END status=success".format(check_id),
                )],
            )
        except BayeCheckSubmitUnknown as exc:
            result = MuliuExecutionResult(
                summary=plan.summary, step_results=[],
                result_unknown_reason="{}；是否已开始检查未知。接口没有防重复机制，请勿重复确认，先在执行机控制台查看最近记录".format(exc),
            )
        except BayeCheckError as exc:
            result = MuliuExecutionResult(summary=plan.summary, step_results=[], failed_step_number=1,
                                          failure_reason="开服配置检查未开始：{}".format(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("baye check submit crashed message_id=%s", job.message_id)
            result = MuliuExecutionResult(summary=plan.summary, step_results=[],
                                          result_unknown_reason="提交开服配置检查时发生异常：{}；请勿重复确认".format(type(exc).__name__))
        if not await self._gateway_client.submit_result(job.message_id, result):
            logger.error("gateway no longer accepts result message_id=%s", job.message_id)

    async def _api_route(
        self, plan: Any, job: ClaimedWorkerJob, region: str
    ) -> tuple[Optional[list[Any]], Optional[ServerManagerStepRunner]]:
        """Per-step Server Manager tasks; any doubt keeps the step on Muliu (never an error)."""
        settings = self._config.server_manager
        if ROUTE_API not in job.step_routes:
            return None, None
        if not settings.enabled or region not in settings.regions or self._call_contracts is None:
            logger.warning("api route requested but unavailable on this worker message_id=%s region=%s", job.message_id, region)
            return None, None
        if len(job.step_routes) != len(plan.steps):
            logger.warning("step route count mismatch message_id=%s", job.message_id)
            return None, None
        try:
            client = self._sm_clients.get(region) or await asyncio.to_thread(self._sm_client, region)
            inventory = await self._sm_servers(region, client)
        except Exception:  # noqa: BLE001 - inventory unknown: stay on Muliu
            logger.warning("server manager inventory unavailable region=%s; using muliu", region, exc_info=True)
            return None, None
        api_steps: list[Any] = []
        for step, route in zip(plan.steps, job.step_routes):
            tasks = None
            if route == ROUTE_API:
                matching = [contract for contract in self._call_contracts.contracts if contract.matches(step)]
                tasks = translate(matching[0].name, step) if len(matching) == 1 else None
                if tasks and not all(target in inventory for task in tasks for target in task.targets):
                    logger.warning("api route skipped: target not in inventory message_id=%s step=%s", job.message_id, step.args)
                    tasks = None
            api_steps.append(tasks)
        if not any(api_steps):
            return None, None
        logger.warning("api route message_id=%s steps=%s", job.message_id, [bool(item) for item in api_steps])
        return api_steps, ServerManagerStepRunner(client, job.message_id)

    def _sm_client(self, region: str) -> ServerManagerClient:
        if region not in self._sm_clients:
            settings = self._config.server_manager
            # ServerManagerClient has no close method. Own its transport explicitly.
            if region not in self._sm_http:
                self._sm_http[region] = httpx.Client(timeout=settings.request_timeout_seconds)
            self._sm_clients[region] = ServerManagerClient(
                settings.regions[region],
                settings.env,
                http_client=self._sm_http[region],
                poll_interval_seconds=settings.poll_interval_seconds,
                task_timeout_seconds=settings.task_timeout_seconds,
                request_timeout_seconds=settings.request_timeout_seconds,
            )
        return self._sm_clients[region]

    async def _sm_servers(self, region: str, client: ServerManagerClient) -> set[str]:
        cached = self._sm_inventory.get(region)
        if cached and time.monotonic() - cached[0] < self._config.server_manager.inventory_ttl_seconds:
            return cached[1]
        servers = await asyncio.to_thread(client.server_ids)
        self._sm_inventory[region] = (time.monotonic(), servers)
        return servers

    async def _execute_with_read_only_retry(
        self,
        executor: MuliuExecutor,
        plan: MuliuPlan,
        message_id: str,
        api_steps: Optional[list[Any]] = None,
        api_runner: Optional[ServerManagerStepRunner] = None,
        *,
        lost: threading.Event,
        worker_steps: dict[int, Callable[[MuliuStep], str]],
    ) -> MuliuExecutionResult:
        """Retry transient failures once for read-only plans while the lease is active."""
        options: dict[str, Any] = {"can_start_step": lambda: not lost.is_set()}
        if worker_steps:
            options["worker_steps"] = worker_steps
        if api_steps:
            options.update(api_steps=api_steps, api_runner=api_runner)
        result = await executor.execute_plan(plan, **options)
        next_step = result.step_results[-1].step_number + 1 if result.step_results else 1
        # A mixed read can retry a Worker-handled step without replaying completed API tasks.
        if api_steps and next_step not in worker_steps:
            return result
        if (
            not lost.is_set()
            and not result.succeeded
            and result.transient_error
            and self._call_contracts is not None
            and self._call_contracts.is_read_only(plan)
        ):
            logger.warning(
                "read-only plan failed transiently, retrying once message_id=%s reason=%s",
                message_id,
                result.failure_reason or result.result_unknown_reason,
            )
            if worker_steps and result.step_results:
                options["completed_steps"] = result.step_results
            result = await executor.execute_plan(plan, **options)
        return result

    async def _heartbeat_until_done(self, message_id: str, lost: threading.Event) -> None:
        while True:
            await asyncio.sleep(self._config.runtime.heartbeat_interval_seconds)
            try:
                active = await self._gateway_client.heartbeat(message_id)
            except Exception:
                logger.exception("worker heartbeat request failed message_id=%s", message_id)
                continue
            if not active:
                lost.set()
                logger.error("worker lease is no longer active message_id=%s", message_id)
                return


def _plan_summary_or_request_text(plan_json: str) -> str:
    """Keep an invalid-plan result bindable to its original stored summary."""
    try:
        import json

        value = json.loads(plan_json)
    except json.JSONDecodeError:
        return "已确认计划"
    if isinstance(value, dict) and isinstance(value.get("summary"), str) and value["summary"].strip():
        return value["summary"].strip()[:120]
    return "已确认计划"
