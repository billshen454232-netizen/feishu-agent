"""Run the Gateway's planning and validation pipeline without an execution path."""
from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx
from pathlib import PurePosixPath
from typing import Any

from .gmt_season import PHASE_LABELS, is_gmt_season_apply, is_gmt_season_preview
from .gmt_server_tab import GMT_TAB_PATH, is_gmt_preview
from .gvg_connection import GVG_QUERY_PATH, change_request
from .gvg_topology import (
    GVG_TOPOLOGY_PATH, build_forced_topology_plan, build_topology_plan,
    forced_topology_request, topology_request,
)
from .muliu_firewall import MuliuFirewall, MuliuFirewallError
from .muliu_plan import MuliuPlanError, MuliuPlanKind, MuliuStep
from .muliu_planner import MuliuPlanGeneration, MuliuPlanGenerationError, MuliuPlanner, MuliuPlanningProgress
from .muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from .muliu_script_catalog import MuliuCallContract, MuliuCallContractError, MuliuCallContracts
from .ops_config_catalog import capability_title, parameter_token
from .utils.time_text import TimeTextError, format_duration, parse_time_text

_CHECKS = ("规划生成", "合同校验", "防火墙", "路由解析", "执行模式")
_LABELS = {
    "operation": "已解析为运维操作", "clarify": "需要补充信息", "knowledge": "能力说明",
    "team_kb": "团队知识问答", "reject": "请求已拒绝", "error": "模拟解析失败",
}
_REGIONS = {"cn": "国服", "overseas": "海外"}
logger = logging.getLogger(__name__)

_STAGES = {"lookup", "initial", "initial_repair", "semantic_review", "semantic_review_repair", "semantic_review_overridden",
           "gvg_connection_fast_path", "forced_topology_fast_path"}
_STAGES |= {"full_fallback_" + stage for stage in _STAGES}
_TOPOLOGY_STAGE = "topology_fast_path"
_STAGES.add(_TOPOLOGY_STAGE)


class _PipelineTimeout(Exception):
    """A downstream timeout, distinguished from the wait_for deadline."""


# Only emit recognized diagnostics. Upstream exception strings can contain model output,
# local paths, connection data, or fragments of the input.
_VALIDATION_REASONS = (
    ("不符合任何已登记调用合同", "脚本或参数不符合已登记调用合同"),
    ("无法唯一匹配调用合同", "步骤无法唯一匹配调用合同"),
    ("双目标合服", "双目标合服的来源服与目标服必须互不相同"),
    ("范围路由", "计划指定的区域超出合同允许的范围"),
    ("必须声明 cn 或 overseas", "范围查询需要明确国服或海外"),
    ("时长无法确定性换算", "请填写非负整数秒或明确的时长，如 1天10小时"),
    ("时间无法确定性换算", "时间无法换算，请填写具体日期与时刻"),
    ("不在允许目录", "脚本不在允许目录内"),
    ("命中拦截", "步骤命中防火墙拦截规则"),
    ("Shell 控制符", "参数包含被拦截的 Shell 控制符"),
    ("超过长度上限", "参数超过长度上限"),
    ("指定区域与目标服登记区域不一致", "指定区域与目标服登记区域不一致，请核对服号和区域。"),
    ("同一计划不能同时包含国服和海外服", "同一计划不能同时包含国服和海外服"),
    ("未在受控环境资产中登记", "目标服号未在当前环境资产中登记"),
    ("必须单独发起", "该操作必须单独发起"),
)
_DEFAULT_FAILURES = (
    "未能生成有效决策，请稍后重试或缩小请求范围。",
    "脚本、参数或范围未通过当前生效的调用合同校验。",
    "步骤未通过运维防火墙检查。",
    "无法选择唯一目标区域，请核对服号与区域。",
    "无法确定计划的执行模式。",
)
# The tested decision has a public summary, description and argv. Do not serialize
# other model fields, and mask credential-shaped values even in these public fields.
_SENSITIVE_TEXT = re.compile(
    r"(?:https?://\S+|\b[\w.-]+@[\w.-]+\.\w+\b|\b(?:sk|ghp|gho|xox[baprs])[-_][\w-]{8,}"
    r"|\bBearer\s+[^\s,，；;]+|(?:api[-_ ]?key|access[-_ ]?token|secret|password|凭据|密钥|令牌|密码)"
    r"\s*[:=：]\s*[^\s,，；;]+)", re.IGNORECASE,
)


def _public_text(value: str) -> str:
    return _SENSITIVE_TEXT.sub("[已隐藏]", value).encode("utf-8", errors="replace").decode("utf-8")


def _validation_reason(message: str, fallback: str) -> str:
    return next((label for match, label in _VALIDATION_REASONS if match in message), fallback)


def _trace(generation: MuliuPlanGeneration | MuliuPlanGenerationError | MuliuPlanningProgress | None) -> dict[str, Any]:
    return {
        "stages": [stage if stage in _STAGES else "unknown" for stage in getattr(generation, "response_stages", ())],
        "repair_attempts": getattr(generation, "repair_attempts", 0),
        "loaded_modes": list(getattr(getattr(generation, "trace", None), "loaded_modes", ())),
        "validation_errors": [
            None if error is None else _validation_reason(error, "模型返回的决策格式或参数未通过校验")
            for error in getattr(generation, "validation_errors", ())
        ],
        "ai_calls": [
            {"model": _public_text(model) if re.fullmatch(r"[A-Za-z0-9_.:/-]{1,96}", model) else "未公开",
             "elapsed_ms": elapsed}
            for model, elapsed in getattr(generation, "ai_calls", ())
        ],
    }


def _argument_templates(contract: MuliuCallContract, count: int) -> tuple[str, ...]:
    if not contract.repeat or count == len(contract.args):
        return contract.args
    width = len(contract.repeat)
    start = next(index for index in range(len(contract.args) - width + 1)
                 if contract.args[index:index + width] == contract.repeat)
    extra = (count - len(contract.args)) // width
    return contract.args[:start] + contract.repeat * extra + contract.args[start:]


def _step_view(index: int, step: MuliuStep, contract: MuliuCallContract) -> dict[str, Any]:
    script_name = PurePosixPath(contract.path).name
    parameters = []
    for value, template in zip(step.args, _argument_templates(contract, len(step.args))):
        label, variable = parameter_token(template)
        public_value = "[已隐藏]" if variable == "signature" else _public_text(value)
        note = None
        if variable == "scenario_id" and value == "auto":
            note = "海外 Worker 预检时自动沿用战区唯一的开放剧本"
        if variable == "stage_id":
            note = PHASE_LABELS[int(value)]
        if variable == "duration":
            note = f"{value} 秒 = {format_duration(int(value))}"
        if variable == "timestamp":
            try:
                note = parse_time_text(value).display
            except TimeTextError:
                note = "无法显示北京时间"
        parameters.append({"label": label, "value": public_value, "variable": variable, "note": note})
    return {
        "index": index, "contract_name": contract.name, "title": capability_title(contract.name, f"调用 {script_name}"),
        "description": _public_text(step.description), "path": contract.path, "script_name": script_name,
        "args": [item["value"] for item in parameters], "parameters": parameters,
    }


class OpsConfigSimulator:
    def __init__(
        self, planner: MuliuPlanner, call_contracts: MuliuCallContracts, firewall: MuliuFirewall,
        route_resolver: MuliuPlanRouteResolver, *, timeout_seconds: float = 180.0,
    ) -> None:
        self._planner = planner
        self._contracts = call_contracts
        self._firewall = firewall
        self._routes = route_resolver
        self._timeout = timeout_seconds

    async def simulate(self, text: str) -> dict[str, Any]:
        checks = [{"name": name, "status": "skip", "detail": "未进入此关"} for name in _CHECKS]
        result = {
            "kind": "error", "kind_label": _LABELS["error"], "summary": "", "route_scope": None,
            "read_only": None, "execution_mode_label": "无需执行", "checks": checks, "steps": [],
            "route": None, "trace": _trace(None),
        }
        phase = 0
        started = time.perf_counter()
        progress = MuliuPlanningProgress()

        def mark(index: int, status: str, detail: str) -> None:
            checks[index].update(status=status, detail=detail)

        def fail(index: int, reason: str) -> None:
            mark(index, "fail", reason)
            result["summary"] = reason

        async def pipeline() -> None:
            nonlocal phase
            forced_topology = forced_topology_request(text)
            topology = topology_request(text)
            shortcut_change = change_request(text)
            if forced_topology is not None:
                generation = MuliuPlanGeneration(
                    plan=build_forced_topology_plan(forced_topology[0]), raw_responses=(),
                    response_stages=("forced_topology_fast_path",),
                )
                mark(0, "pass", "已通过强制海外 GVG 快捷路径生成确认计划")
            elif topology is None and shortcut_change is not None:
                mode, scope, argument = shortcut_change
                region = "cn" if scope == "weeklygvg" else "overseas"
                generation = MuliuPlanGeneration(
                    plan=MuliuPlan("GVG 连接配置批量预检", [MuliuStep(
                        GVG_QUERY_PATH, [mode, scope, argument], "只读预检 GVG 连接配置，写入后重启游戏服生效",
                    )], route_scope=region), raw_responses=(), response_stages=("gvg_connection_fast_path",),
                )
                mark(0, "pass", "已通过 GVG 连接配置快捷路径生成预检计划")
            elif topology is None:
                generation = await self._planner.create_plan_with_trace(text)
                mark(0, "pass", "已生成有效决策")
            else:
                generation = MuliuPlanGeneration(
                    plan=build_topology_plan(*topology), raw_responses=(), response_stages=(_TOPOLOGY_STAGE,),
                )
                mark(0, "pass", "已通过 GVG 拓扑快捷路径生成预检计划")
            plan = generation.plan
            result["trace"] = _trace(generation)
            if plan.kind is not MuliuPlanKind.OPERATION:
                result.update(kind=plan.kind.value, kind_label=_LABELS[plan.kind.value], summary=_public_text(plan.summary))
                mark(4, "skip", "该类请求无需执行命令")
                return

            result["route_scope"] = plan.route_scope if plan.route_scope in _REGIONS else None
            # The Gateway firewall checks the executable contracts before checking path
            # and argv safety. Its chained contract error identifies the correct gate.
            phase = 2
            self._firewall.validate(plan)
            mark(1, "pass", "步骤符合当前生效的调用合同")
            mark(2, "pass", "已通过路径和参数安全检查")
            for index, step in enumerate(plan.steps, start=1):
                contract = next(contract for contract in self._contracts.contracts if contract.matches(step))
                result["steps"].append(_step_view(index, step, contract))

            phase = 3
            region = self._routes.resolve(plan).region
            if region not in _REGIONS:
                raise MuliuRoutingError("未知路由区域")
            result["route"] = {"region": region, "label": _REGIONS[region]}
            mark(3, "pass", f"目标区域为{_REGIONS[region]}")

            phase = 4
            if any(step.path == GMT_TAB_PATH and step.args[:1] == ["apply"] for step in plan.steps):
                fail(phase, "GMT 页签修改必须由系统预检后确认。")
                return
            read_only = self._contracts.is_read_only(plan)
            if any(is_gmt_season_apply(step) for step in plan.steps):
                fail(phase, "GMT 战区赛季修改必须由系统预检后确认。")
                return
            if is_gmt_preview(plan) or is_gmt_season_preview(plan):
                mode = "自动预检，修改需群内确认"
            elif all(step.path == GVG_TOPOLOGY_PATH for step in plan.steps):
                mode = "只读自动执行" if plan.steps[0].args[0] == "list" else "自动预检，启停需群内确认"
            elif len(plan.steps) == 1 and plan.steps[0].path == GVG_QUERY_PATH and plan.steps[0].args[0] == "list":
                mode = "只读自动执行"
            else:
                mode = "只读查询需群内确认" if read_only else "写操作需群内确认"
            mark(4, "pass", mode)
            result.update(kind="operation", kind_label=_LABELS["operation"], summary=_public_text(plan.summary),
                          read_only=read_only, execution_mode_label=mode)

        async def tracked_pipeline() -> None:
            with progress.collect():
                try:
                    await pipeline()
                except (TimeoutError, httpx.TimeoutException) as exc:
                    raise _PipelineTimeout from exc

        try:
            await asyncio.wait_for(tracked_pipeline(), timeout=self._timeout)
        except (TimeoutError, _PipelineTimeout) as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            trace = _trace(progress) if phase == 0 else result["trace"]
            source = "downstream" if isinstance(exc, _PipelineTimeout) else "sandbox"
            trace.update(elapsed_ms=elapsed_ms, timed_out=True, timeout_source=source)
            result["trace"] = trace
            stages = ", ".join(dict.fromkeys(trace["stages"]))
            logger.warning(
                "ops config simulation timeout source=%s elapsed_ms=%d timeout_seconds=%s stages=%s ai_calls=%d",
                source, elapsed_ms, self._timeout, stages or "-", len(trace["ai_calls"]),
            )
            fail(phase, f"{_CHECKS[phase]}超时，请稍后重试。")
            if stages:
                checks[phase]["detail"] += f" 已完成阶段：{stages}。"
        except MuliuPlanGenerationError as exc:
            result["trace"] = _trace(exc)
            cause = exc.__cause__
            if isinstance(cause, MuliuCallContractError):
                mark(0, "pass", "已生成候选决策")
                fail(1, _validation_reason(str(cause), _DEFAULT_FAILURES[1]))
            else:
                fail(0, _validation_reason(str(exc), _DEFAULT_FAILURES[0]))
        except MuliuCallContractError as exc:
            if phase <= 2:
                mark(0, "pass", "已生成候选决策")
                fail(1, _validation_reason(str(exc), _DEFAULT_FAILURES[1]))
            else:
                fail(phase, _DEFAULT_FAILURES[phase])
        except MuliuFirewallError as exc:
            if isinstance(exc.__cause__, MuliuCallContractError):
                fail(1, _validation_reason(str(exc.__cause__), _DEFAULT_FAILURES[1]))
            else:
                # Early firewall limits can reject a plan before contract checking.
                if not (str(exc).startswith("执行步骤超过") or str(exc).startswith("执行计划至少")):
                    mark(1, "pass", "步骤符合当前生效的调用合同")
                fail(2, _validation_reason(str(exc), _DEFAULT_FAILURES[2]))
        except (MuliuPlanError, MuliuRoutingError) as exc:
            fail(phase, _validation_reason(str(exc), _DEFAULT_FAILURES[phase]))
        except Exception:
            fail(phase, _DEFAULT_FAILURES[phase])
        return result
