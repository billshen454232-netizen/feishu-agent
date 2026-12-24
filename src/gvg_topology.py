"""The fixed Task 89 interface and sanitized GVG plan preview returned to Gateway."""
from __future__ import annotations

import json
import re

from .muliu_plan import MuliuPlan, MuliuPlanError, MuliuStep
from .server_environments import GVG_SCOPES

GVG_TOPOLOGY_PATH = "/home/serverGeneralScript/gvg_topology.py"
FORCE_SHUTDOWN_PATH = "/home/serverGeneralScript/shutdown"
FORCE_START_PATH = "/home/serverGeneralScript/start"
GVG_TOPOLOGY_MODES = {"preview-stop": "stop", "preview-start": "start", "preview-start-after-stop": "start"}
GVG_TOPOLOGY_LABELS = {key: spec[2] for key, spec in GVG_SCOPES.items()}
_PREVIEW_LINE = "GVG_TOPOLOGY_PREVIEW "
_REQUEST_MODES = {
    "停": "preview-stop", "停服": "preview-stop", "关服": "preview-stop", "关闭": "preview-stop", "停止": "preview-stop",
    "启": "preview-start", "启服": "preview-start", "起服": "preview-start", "启动": "preview-start", "开启": "preview-start",
    "重启": "restart",
}
_FORCE_REQUEST_MODES = {
    "强制停服": "stop", "强制关服": "stop", "强制关闭": "stop", "强制停止": "stop",
    "强制起服": "start", "强制启动": "start", "强制开启": "start",
    "强制重启": "restart",
}
_VERB = "|".join(_REQUEST_MODES)
_FORCE_VERB = "|".join(_FORCE_REQUEST_MODES)
_OVERSEAS_TARGET = (
    r"(?:海外\s*(?:DEV\s*(?:GVG(?:\s*4)?|中心\s*服\s*4)|中心\s*服\s*4|GVG\s*4|_?\s*devgvg)|海外\s*_?\s*devgvg|overseas\s*_?\s*devgvg)"
)
_TARGET = (rf"(?:(?P<overseas>{_OVERSEAS_TARGET})"
           r"|(?:国服\s*)?(?P<domestic>Weekly|DEV|QA)\s*GVG)(?:\s*中心服)?")
_GVG_REQUESTS = (
    re.compile(rf"(?P<verb>{_VERB})\s*{_TARGET}[。！!]?", re.I),
    re.compile(rf"{_TARGET}\s*(?P<verb>{_VERB})[。！!]?", re.I),
)
_FORCE_REQUESTS = (
    re.compile(rf"(?P<verb>{_FORCE_VERB})\s*{_OVERSEAS_TARGET}[。！!]?", re.I),
    re.compile(rf"{_OVERSEAS_TARGET}\s*(?P<verb>{_FORCE_VERB})[。！!]?", re.I),
)
FORCE_GVG_WARNING = "强制直停直启海外 DEV GVG 4，不关关联游戏服，期间关联游戏服会短暂报错断连"


def _scope_from_match(match: re.Match[str]) -> str:
    return "overseas_devgvg" if match["overseas"] else match["domestic"].lower() + "gvg"


def topology_request(text: str) -> tuple[str, str] | None:
    """Recognize a single short command for an explicit GVG scope."""
    text = text.strip()
    for pattern in _GVG_REQUESTS:
        match = pattern.fullmatch(text)
        if match:
            return _REQUEST_MODES[match["verb"]], _scope_from_match(match)
    return None


def forced_topology_request(text: str) -> tuple[str, str] | None:
    """Recognize only an explicitly forced overseas DEV GVG command."""
    text = text.strip()
    for pattern in _FORCE_REQUESTS:
        match = pattern.fullmatch(text)
        if match:
            return _FORCE_REQUEST_MODES[match["verb"]], "overseas_devgvg"
    return None


def build_topology_plan(mode: str, scope: str) -> MuliuPlan:
    """Build the preview plan for a recognized topology request."""
    region, _, label = GVG_SCOPES[scope]
    modes = ("preview-stop", "preview-start-after-stop") if mode == "restart" else (mode,)
    return MuliuPlan(f"{label} GVG 启停预检", [
        MuliuStep(GVG_TOPOLOGY_PATH, [item, scope], "按 GS-1 拓扑生成执行批次") for item in modes
    ], route_scope=region)


def build_forced_topology_plan(mode: str) -> MuliuPlan:
    """Build the confirmation plan for the two fixed overseas emergency calls."""
    if mode not in {"stop", "start", "restart"}:
        raise MuliuPlanError("未知强制海外 GVG 操作")
    steps = []
    if mode in {"stop", "restart"}:
        steps.append(MuliuStep(FORCE_SHUTDOWN_PATH, ["devgvg"], FORCE_GVG_WARNING))
    if mode in {"start", "restart"}:
        steps.append(MuliuStep(FORCE_START_PATH, ["devgvg"], FORCE_GVG_WARNING))
    action = {"stop": "直停", "start": "直启", "restart": "直停直启"}[mode]
    return MuliuPlan(
        f"强制{action}海外 DEV GVG 4｜{FORCE_GVG_WARNING}", steps, route_scope="overseas",
    )


def validate_topology_steps(plan: MuliuPlan) -> bool:
    """Allow either a single topology command or an ordered pair for one GVG."""
    steps = [step for step in plan.steps if step.path == GVG_TOPOLOGY_PATH]
    if not steps:
        return False
    modes = tuple(step.args[0] for step in steps)
    if len(steps) == len(plan.steps) == 1 and modes != ("preview-start-after-stop",):
        return True
    if (len(steps) == len(plan.steps) == 2 and steps[0].args[1] == steps[1].args[1]
            and modes in {("preview-stop", "preview-start"), ("preview-stop", "preview-start-after-stop"), ("stop", "start")}):
        return True
    raise MuliuPlanError("GVG 组合只允许先停服，再启动同一组 GVG。")


def parse_topology_preview_details(
    log: str, scope: str, operation: str,
) -> tuple[str, list[tuple[int, str, str, int]], list[str]]:
    """Parse bounded topology actions and retain groups for safety decisions."""
    try:
        [raw] = [line[len(_PREVIEW_LINE):] for line in log.splitlines() if line.startswith(_PREVIEW_LINE)]
        data = json.loads(raw)
        signature = data["signature"]
        if (data["scope"] != scope or data["operation"] != operation
                or not re.fullmatch(r"[a-f0-9]{64}", signature)):
            raise ValueError("unexpected preview")
        actions = _validated_actions(data["actions"])
        result = _action_lines(actions)
        if scope == "overseas_devgvg" and result:
            roots = [server for _, server, group, _ in actions if group == "gvg_zone"]
            if roots != ["4"] or (operation == "start" and len(result) != 1):
                raise ValueError("unexpected overseas topology")
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("无法核实 GS-1 返回的 GVG 启停预检结果。") from exc
    return signature, actions, result


def parse_topology_preview(log: str, scope: str, operation: str) -> tuple[str, list[str]]:
    """Build card lines from one strictly bounded, non-executable Worker result."""
    signature, _, result = parse_topology_preview_details(log, scope, operation)
    return signature, result


def _validated_actions(actions: object) -> list[tuple[int, str, str, int]]:
    if not isinstance(actions, list) or len(actions) > 20:
        raise ValueError("unexpected actions")
    result = []
    for action in actions:
        if not isinstance(action, (list, tuple)) or len(action) != 4:
            raise ValueError("unexpected action")
        batch, server, group, members = action
        if (type(batch) is not int or not 0 <= batch <= 20 or not re.fullmatch(r"[0-9]{1,8}", server)
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", group) or type(members) is not int
                or not 0 <= members <= 20):
            raise ValueError("unexpected action")
        result.append((batch, server, group, members))
    return result


def _action_lines(actions: object) -> list[str]:
    actions = _validated_actions(actions) if isinstance(actions, list) else actions
    if not isinstance(actions, list) or len(actions) > 20:
        raise ValueError("unexpected actions")
    result = []
    for batch, server, group, members in actions:
        if (type(batch) is not int or not 0 <= batch <= 20 or not re.fullmatch(r"[0-9]{1,8}", server)
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", group) or type(members) is not int or not 0 <= members <= 20):
            raise ValueError("unexpected action")
        suffix = f"（{members} 个部署节点）" if members else ""
        result.append(f"批次 {batch} · {group} {server}{suffix}")
    return result
