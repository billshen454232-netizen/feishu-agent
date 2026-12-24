"""Derive one fail-closed Worker route from a contract-validated Muliu plan."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from .muliu_plan import MuliuPlan
from .gmt_season import SeasonRequest, registered_region
from .muliu_script_catalog import BACKEND_GMT_SEASON, BACKEND_GMT_TAB, BACKEND_GVG_CHANGE, BACKEND_GVG_QUERY, BACKEND_MULIU, MuliuCallContracts
from .environment_snapshot import EnvironmentSource
from .gvg_connection import WeeklyGvgScope
from .gvg_topology import GVG_TOPOLOGY_PATH
from .server_environments import GVG_SCOPES, ServerEnvironments, ServerEnvironmentsError


RouteRegion = Literal["cn", "overseas"]

_ROUTE_DETAILS: dict[str, tuple[str, str]] = {
    "cn": ("国服", "route-cn"),
    "overseas": ("海外服", "route-overseas"),
}


class MuliuRoutingError(ValueError):
    """Raised when a confirmed plan cannot safely select one Worker route."""

    def __init__(self, message: str, *, unknown_ids: tuple[str, ...] = (), cross_region: bool = False):
        super().__init__(message)
        self.unknown_ids = unknown_ids
        self.cross_region = cross_region


@dataclass(frozen=True)
class MuliuRouteSnapshot:
    """Safe route details deterministically derived from a persisted region."""

    region: RouteRegion
    label: str
    identifier: str

    @classmethod
    def from_region(cls, region: str) -> "MuliuRouteSnapshot":
        details = _ROUTE_DETAILS.get(region)
        if details is None:
            raise MuliuRoutingError("未知受控路由分类：{}".format(region or "（空）"))
        label, identifier = details
        return cls(region=region, label=label, identifier=identifier)  # type: ignore[arg-type]


def _server_region(assets: ServerEnvironments, server_ids: tuple[str, ...], scope: str | None = None) -> str:
    try:
        region = assets.route_region_for_server_ids(server_ids)
    except ServerEnvironmentsError as exc:
        unknown = tuple(dict.fromkeys(s for s in server_ids if assets.region_for_server_id(s) is None))
        raise MuliuRoutingError(
            f"无法为已确认计划选择唯一 Worker 路由：{exc}", unknown_ids=unknown,
            cross_region=bool(server_ids) and not unknown,
        ) from exc
    if scope is not None and scope != region:
        raise MuliuRoutingError("指定区域与目标服登记区域不一致，请核对服号和区域。", cross_region=True)
    return region


def normalize_server_scope(plan: MuliuPlan, contracts: MuliuCallContracts, assets: ServerEnvironments) -> MuliuPlan:
    """An ordinary plan's explicit scope is an assertion, never a routing authority."""
    if plan.route_scope is None or not contracts.uses_ordinary_server_routing(plan):
        return plan
    _server_region(assets, contracts.extract_server_ids(plan), plan.route_scope)
    return replace(plan, route_scope=None)


class MuliuPlanRouteResolver:
    """Resolve target servers only through registered call-contract variables."""

    def __init__(self, server_environments_path: str, call_contracts: MuliuCallContracts,
                 source: EnvironmentSource | None = None) -> None:
        self._server_environments_path = server_environments_path
        self._call_contracts = call_contracts
        self.source = source

    def assets(self) -> ServerEnvironments:
        return self.source.current().assets if self.source else ServerEnvironments.load(self._server_environments_path)

    def weekly_scope(self, name: str = "weeklygvg") -> WeeklyGvgScope:
        return WeeklyGvgScope.from_assets(self.assets(), name)

    def resolve(self, plan: MuliuPlan) -> MuliuRouteSnapshot:
        try:
            if not plan.steps:
                raise MuliuRoutingError("计划未包含可路由的目标服号")
            if plan.route_scope is not None and self._call_contracts.uses_ordinary_server_routing(plan):
                # Validate the same unscoped wire plan the planner would persist.
                normalized = replace(plan, route_scope=None)
                self._call_contracts.validate(normalized)
                server_ids = self._call_contracts.extract_server_ids(normalized)
                region = _server_region(self.assets(), server_ids, plan.route_scope)
                return MuliuRouteSnapshot.from_region(region)
            self._call_contracts.validate(plan)
            if any(step.path == GVG_TOPOLOGY_PATH for step in plan.steps):
                name = plan.steps[0].args[1]
                if name not in GVG_SCOPES:
                    raise ValueError("未知 GVG 拓扑范围")
                region = GVG_SCOPES[name][0]
                if region == "overseas" and name not in self.assets().gvg_clusters:
                    raise ValueError("海外 GVG 尚未登记")
                if plan.route_scope not in (None, region):
                    raise ValueError("GVG 拓扑与路由不一致")
                return MuliuRouteSnapshot.from_region(region)
            backends = {self._call_contracts.backend_for(step) for step in plan.steps}
            if BACKEND_GMT_SEASON in backends:
                if plan.route_scope != "overseas" or len(plan.steps) != 1:
                    raise ValueError("GMT 战区赛季操作必须单步指定海外路由")
                request = SeasonRequest.from_args(plan.steps[0].args)
                assets = self.assets()
                if registered_region(assets, request.target) == "cn":
                    raise MuliuRoutingError("目标服登记为国服，拒绝跨区操作。", cross_region=True)
                if any(registered_region(assets, host) != "overseas" for host in request.match_hosts):
                    raise ValueError("匹配目标服必须已在资产表登记为海外")
                return MuliuRouteSnapshot.from_region("overseas")
            if backends & {BACKEND_GVG_QUERY, BACKEND_GVG_CHANGE}:
                if len(plan.steps) != 1:
                    raise ValueError("GVG 配置操作必须单独发起")
                mode, name, *_ = plan.steps[0].args
                scope = self.weekly_scope(name)
                if backends == {BACKEND_GVG_QUERY} and (
                        plan.route_scope != scope.route_region or not self._call_contracts.is_read_only(plan)):
                    raise ValueError("GVG 查询路由或只读合同不匹配")
                if mode not in {"list", "preview-restore", "preview-disconnect-all"}:
                    targets = self._call_contracts.extract_server_ids(plan)
                    if len(set(targets)) != len(targets) or not set(targets).issubset(scope.game_servers):
                        raise ValueError(f"仅允许操作{scope.label} 普通游戏服")
                if mode == "preview-disconnect-all" and plan.steps[0].args[2] != "none":
                    excluded = tuple(plan.steps[0].args[2].split(","))
                    if len(set(excluded)) != len(excluded) or not set(excluded).issubset(scope.game_servers):
                        raise ValueError(f"仅允许排除{scope.label} 普通游戏服")
                return MuliuRouteSnapshot.from_region(scope.route_region)
            if BACKEND_MULIU in backends:
                if plan.route_scope != "overseas" or any(backend != BACKEND_MULIU for backend in backends):
                    raise ValueError("强制海外 DEV GVG 只能使用海外 Muliu 合同")
                return MuliuRouteSnapshot.from_region("overseas")
            if backends - {"", BACKEND_GMT_TAB}:
                if len(plan.steps) != 1:
                    raise ValueError("开服配置检查需要单独发起，不能和其他操作放在同一个计划里")
                # Executed by the intranet Worker itself (UI-automation API), not by a regional Muliu task.
                return MuliuRouteSnapshot.from_region("cn")
            if plan.route_scope is not None:
                return MuliuRouteSnapshot.from_region(plan.route_scope)

            server_ids = self._call_contracts.extract_server_ids(plan)
            region = _server_region(self.assets(), server_ids)
        except MuliuRoutingError:
            raise
        except (ServerEnvironmentsError, ValueError) as exc:
            raise MuliuRoutingError("无法为已确认计划选择唯一 Worker 路由：{}".format(exc)) from exc
        return MuliuRouteSnapshot.from_region(region)
