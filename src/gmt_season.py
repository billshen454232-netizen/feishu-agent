"""Overseas GMT season protocol. Only normalized business fields leave the client."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import IntEnum
from hmac import compare_digest
from typing import Any, Callable

import httpx

from .gmt_server_tab import (
    GmtClient, GmtCsrfMissingError, GmtError, GmtPermissionError, GmtResultUnknown, gmt_permission_text,
)
from .muliu_plan import MuliuPlan, MuliuStep
from .server_environments import ServerEnvironments
from .utils.time_text import BEIJING, duration_parts, format_duration

GMT_SEASON_PATH = "/home/serverGeneralScript/_bot/gmt_season"
SEASON_PAGE = "/gm_cross_zone"
TIME_FORMAT = "%Y-%m-%d-%H-%M-%S"
QUERY_STATUS = "query-status"
PREVIEW_PREP, APPLY_PREP = "preview-prep", "apply-prep"
PREVIEW_MATCH, APPLY_MATCH = "preview-match", "apply-match"
PREVIEW_DURATIONS, APPLY_DURATIONS = "preview-durations", "apply-durations"
PREVIEW_MODES = {PREVIEW_PREP, PREVIEW_MATCH, PREVIEW_DURATIONS}
APPLY_MODES = {APPLY_PREP, APPLY_MATCH, APPLY_DURATIONS}
PERMISSION_DENIED = "GMT 账号缺少 season 权限或登录会话已失效。"

_ZONE_LIST = ("GET", "/api/season/settle/zone")
_ZONE_DETAIL = ("POST", "/api/crossZone/list")
_PROCESS = ("GET", "/get_season_process")
_TIME = ("GET", "/api/season/time")
_SCENARIO = ("POST", "/api/season/scenario")
_SCENARIO_LIST = ("GET", "/api/season/scenario/list")
_MATCHES = ("GET", "/gm_get_cross_zone_match_next_server_info")


class SeasonPhase(IntEnum):
    ACTIVE = 1
    SLOT_NOTICE = 2
    SETTLE_NOTICE = 3
    LOCAL_TEAM = 4
    CROSS_TEAM = 5
    MATCH = 6
    PUBLIC_NOTICE = 7
    CLOSED = 8


PHASE_LABELS = dict(zip(SeasonPhase, (
    "赛季进行期", "锁名额预告期", "结算预告期", "本服组队期", "跨服组队期", "匹配期", "公示期", "关服期",
)))


def is_gmt_season_preview(plan: MuliuPlan) -> bool:
    return (len(plan.steps) == 1 and plan.steps[0].path == GMT_SEASON_PATH
            and bool(plan.steps[0].args) and plan.steps[0].args[0] in PREVIEW_MODES)


def is_gmt_season_apply(step: MuliuStep) -> bool:
    return step.path == GMT_SEASON_PATH and bool(step.args) and step.args[0] in APPLY_MODES


def _field(endpoint: tuple[str, str], field: str, zone_id: int | None = None) -> str:
    # Only protocol constants and normalized zone IDs belong in diagnostics.
    method, path = endpoint
    zone = f" 战区 {zone_id}" if zone_id is not None else ""
    return f"{method} {path}{zone} 字段 {field}"


def _type_error(message: str, value: Any, context: str) -> GmtError:
    if context:
        message += f"（{context}，实际类型：{type(value).__name__}）"
    return GmtError(message + "。")


def _number(value: Any, *, minimum: int = 1, maximum: int = 99_999_999, context: str = "") -> int:
    number = int(value) if type(value) is str and re.fullmatch(r"[0-9]{1,12}", value) else value
    if type(number) is not int or not minimum <= number <= maximum:
        raise _type_error("GMT 赛季接口返回无效数值，或目标参数无效", value, context)
    return number


def _object(value: Any, context: str = "") -> dict:
    if not isinstance(value, dict):
        raise _type_error("GMT 赛季接口返回结构无效", value, context)
    return value


def _array(value: Any, context: str = "") -> list:
    if not isinstance(value, list):
        raise _type_error("GMT 赛季接口缺少有效列表", value, context)
    return value


def _id_list(value: Any, context: str = "") -> tuple[int, ...]:
    item_context = f"{context}[]" if context else ""
    return tuple(_number(item, context=item_context) for item in _array(value, context))


def _server_number(value: Any, context: str = "") -> int:
    return _number(value.removesuffix("_GM") if isinstance(value, str) else value, context=context)


def _zone_number(row: dict) -> int:
    fields = ("server_str", "zone_id", "zoneId", "hostNum", "HostNum", "serverId")
    ids = {_server_number(row[field]) for field in fields if field in row}
    if len(ids) != 1:
        raise GmtError("GMT 战区记录缺少唯一战区号。")
    return ids.pop()


def _enumerated_zone_ids(rows: list) -> tuple[tuple[int, ...], int]:
    zones: dict[int, None] = {}
    skipped = 0
    for item in rows:
        try:
            row = _object(item)
            if "key" in row:
                key = row["key"]
                if not isinstance(key, str) or not re.fullmatch(r"[0-9]+_GM", key):
                    skipped += 1
                    continue
                zone_id = _server_number(key)
            else:
                zone_id = _zone_number(row)
            zones[zone_id] = None
        except GmtError:
            skipped += 1
    return tuple(zones), skipped


def registered_region(assets: ServerEnvironments, server_id: int | str) -> str | None:
    number = str(server_id)
    if any(number == host.lstrip("0") for hosts in assets.regions.get("cn", {}).get("environments", {}).values()
           for host in hosts):
        return "cn"
    owner = assets.region_for_server_id(number)
    return "overseas" if owner is not None else None


def _is_permission_error(response: httpx.Response) -> bool:
    if response.status_code in {401, 403} or response.is_redirect:
        return True
    return gmt_permission_text(response.text) if not response.text.lstrip().startswith(("{", "[")) else False


def _check_permissions(body: Any) -> None:
    if isinstance(body, dict):
        if any(gmt_permission_text(body.get(key)) for key in ("message", "msg", "error", "ret")):
            raise GmtError(PERMISSION_DENIED)
        if isinstance(body.get("ret"), dict):
            _check_permissions(body["ret"])
    elif gmt_permission_text(body):
        raise GmtError(PERMISSION_DENIED)


def _check_read_status(body: dict) -> None:
    if "code" in body and (type(body["code"]) is not int or body["code"] != 0):
        raise GmtError("GMT 拒绝了赛季查询。")
    if "result" in body and body["result"] != "SUCCESS":
        raise GmtError("游戏服未返回赛季查询成功。")


def _unwrap(body: Any) -> Any:
    """Unwrap the GMT code/data envelope or a game-server result/ret envelope."""
    if not isinstance(body, dict):
        return body
    _check_read_status(body)
    for key in ("ret", "data"):
        if key in body:
            value = body[key]
            if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                try:
                    value = json.loads(value)
                except ValueError:
                    raise GmtError("GMT 赛季接口的内层响应无法解析。") from None
                _check_permissions(value)
            return _unwrap(value)
    return body


def _unix_seconds(value: Any, context: str = "") -> int:
    return _number(value, minimum=0, maximum=253_402_271_999, context=context)


def _process_time_seconds(value: Any, context: str) -> int:
    if isinstance(value, str):
        if not value:
            return 0
        if not value.isdecimal():
            for fmt in ("%Y-%m-%d/%H:%M:%S", "%Y-%m-%d %H:%M:%S", TIME_FORMAT):
                try:
                    moment = datetime.strptime(value, fmt).replace(tzinfo=BEIJING)
                except ValueError:
                    continue
                try:
                    return _unix_seconds(int(moment.timestamp()), context)
                except (OSError, OverflowError):
                    break
            raise _type_error("GMT 赛季阶段时间格式无效", value, context)
    return _unix_seconds(value, context)


def _time_display(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, BEIJING).strftime("%Y-%m-%d %H:%M:%S 北京时间") if seconds else "未设置"


def start_time_seconds(text: str) -> int:
    try:
        moment = datetime.strptime(text, TIME_FORMAT).replace(tzinfo=BEIJING)
        return _unix_seconds(int(moment.timestamp()))
    except (ValueError, OSError, OverflowError) as exc:
        raise GmtError("锁名额预告时间无效，请提供东八区的完整日期和时刻。") from exc


@dataclass(frozen=True)
class Zone:
    zone_id: int
    source: int | None
    members: tuple[int, ...]

    @property
    def server_str(self) -> str:
        return f"{self.zone_id}_GM"

    def status(self, phase: SeasonPhase) -> str:
        source = f"（来源服 {self.source}）" if self.source is not None else ""
        members = f"\n战区子服：{_display_list(self.members)}" if self.members else ""
        return f"战区：{self.zone_id}{source}{members}\n当前阶段：{phase.value} · {PHASE_LABELS[phase]}"


@dataclass(frozen=True)
class Process:
    phase: SeasonPhase
    current: int
    next: int


@dataclass(frozen=True, order=True)
class MatchTarget:
    host: int
    scenario: int

    def wire(self) -> dict:
        return {"hostNum": self.host, "scenarioId": self.scenario, "serverName": str(self.host)}


@dataclass(frozen=True)
class SeasonRequest:
    mode: str
    target: int
    start_time: str | None = None
    scenarios: tuple[int, ...] | None = None
    matches: tuple[MatchTarget, ...] = ()
    signature: str = ""
    auto_hosts: tuple[int, ...] = ()
    durations: tuple[tuple[int, int], ...] = ()

    @property
    def required_phase(self) -> SeasonPhase:
        return SeasonPhase.MATCH if self.mode in {PREVIEW_MATCH, APPLY_MATCH} else SeasonPhase.ACTIVE

    @property
    def match_hosts(self) -> tuple[int, ...]:
        return self.auto_hosts or tuple(row.host for row in self.matches)

    def bind_scenario(self, scenario: int) -> SeasonRequest:
        if self.mode != PREVIEW_MATCH or not self.auto_hosts:
            raise GmtError("仅匹配预检可自动推导剧本号。")
        return replace(self, matches=tuple(MatchTarget(host, scenario) for host in self.auto_hosts), auto_hosts=())

    @classmethod
    def from_args(cls, args: list[str]) -> SeasonRequest:
        if len(args) < 2:
            raise GmtError("GMT 赛季调用参数不符合合同。")
        mode, target, *values = args
        server = _number(target)
        signature = ""
        if mode in APPLY_MODES:
            signature = values.pop() if values else ""
            if not re.fullmatch(r"[a-f0-9]{64}", signature):
                raise GmtError("缺少有效的 GMT 赛季预检签名。")
        if mode in {PREVIEW_PREP, APPLY_PREP} and len(values) == 2:
            start, scenarios = values
            start_time = None if start == "none" else start
            if start_time is not None:
                start_time_seconds(start_time)
            ids = None if scenarios == "none" else tuple(_number(item) for item in scenarios.split(","))
            if (start_time is None and ids is None) or (ids is not None and len(set(ids)) != len(ids)):
                raise GmtError("至少指定一项赛季配置，开放剧本不得重复。")
            return cls(mode, server, start_time, ids, signature=signature)
        if mode in {PREVIEW_MATCH, APPLY_MATCH} and values and len(values) % 2 == 0:
            hosts = tuple(_number(host) for host in values[::2])
            if len(hosts) > 14:  # Confirmed argv must also fit the 32-argument wire limit.
                raise GmtError("一次最多匹配 14 组目标服和剧本。")
            scenarios = values[1::2]
            if "auto" in scenarios:
                if mode != PREVIEW_MATCH or any(value != "auto" for value in scenarios):
                    raise GmtError("仅匹配预检可使用 auto，且不得与数字剧本号混用。")
                if len(set(hosts)) != len(hosts):
                    raise GmtError("自动匹配的目标服号不得重复。")
                return cls(mode, server, auto_hosts=hosts)
            matches = tuple(MatchTarget(host, _number(scenario)) for host, scenario in zip(hosts, scenarios))
            if len(set(matches)) != len(matches):
                raise GmtError("目标服号与剧本的组合不得重复。")
            return cls(mode, server, matches=matches, signature=signature)
        if mode in {PREVIEW_DURATIONS, APPLY_DURATIONS}:
            if not 2 <= len(values) <= 14 or len(values) % 2:
                raise GmtError("一次需指定 1 至 7 组结算阶段和时长。")
            durations = {}
            for stage, seconds in zip(values[::2], values[1::2]):
                if not re.fullmatch(r"[2-8]", stage) or not re.fullmatch(r"[0-9]{1,8}", seconds):
                    raise GmtError("仅可修改阶段 2–8，时长必须为非负整数秒（最多 8 位）。")
                if int(stage) in durations:
                    raise GmtError("结算阶段不得重复。")
                durations[int(stage)] = int(seconds)
            return cls(mode, server, signature=signature, durations=tuple(durations.items()))
        if mode == QUERY_STATUS and not values:
            return cls(mode, server)
        raise GmtError("GMT 赛季调用参数不符合合同。")


def _display_list(values: tuple[int, ...]) -> str:
    return "、".join(map(str, values)) or "无"


def _display_matches(targets: tuple[MatchTarget, ...]) -> str:
    return "；".join(f"{row.host} 服 / 剧本 {row.scenario}" for row in targets) or "无"


def _signature(request: SeasonRequest) -> str:
    # Both ends sign the concrete zone and numeric arguments, never live display state.
    values = (request.target, request.required_phase, request.mode.split("-", 1)[1])
    if request.durations:
        values += (request.durations,)
    else:
        values += (request.start_time, request.scenarios, [asdict(target) for target in request.matches])
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class TimeDurations:
    phase: SeasonPhase
    next_time: int
    current: dict[int, int]

    def merge(self, request: SeasonRequest) -> dict[int, int]:
        limit = self.current.get(SeasonPhase.ACTIVE)
        if limit is not None and any(seconds > limit for _, seconds in request.durations):
            raise GmtError("结算阶段时长不能超过阶段 1（赛季进行期）时长。")
        target = {stage: seconds for stage, seconds in self.current.items() if stage != SeasonPhase.ACTIVE}
        target.update(request.durations)
        return target

    def matches(self, request: SeasonRequest) -> bool:
        return all(self.current.get(stage) == seconds for stage, seconds in request.durations)


def _duration_rows(next_time: int, target: dict[int, int]) -> list[dict]:
    rows = []
    for stage, seconds in sorted(target.items()):
        next_time = _unix_seconds(next_time + seconds)
        day, hour, minute, second = duration_parts(seconds)
        label = "关服时长" if stage == SeasonPhase.CLOSED else PHASE_LABELS[stage] + "时长"
        rows.append(dict(seasonProcessId=stage, duration=seconds, label=label, time=next_time,
                         day=day, hour=hour, minute=minute, second=second))
    return rows


def _duration_preview(receipt: dict, request: SeasonRequest, detail: str) -> tuple[str, SeasonRequest, bool]:
    raw = _object(receipt["current_durations"])
    if not raw or any(not re.fullmatch(r"[1-8]", stage) for stage in raw):
        raise ValueError
    current = {int(stage): _number(seconds, minimum=0) for stage, seconds in raw.items()}
    times = TimeDurations(request.required_phase, _unix_seconds(receipt["next_time"]), current)
    target = times.merge(request)
    if receipt["target_durations"] != {str(stage): value for stage, value in target.items()}:
        raise ValueError
    lines = [detail]
    for stage, seconds in request.durations:
        old = format_duration(current[stage]) if stage in current else "未配置"
        lines.append(f"{stage} · {PHASE_LABELS[stage]}：{old} → {format_duration(seconds)}")
    lines.append("阶段时间配置预览 · 预计结束时间（UTC+8）")
    for row in _duration_rows(times.next_time, target):
        stage = row["seasonProcessId"]
        end = datetime.fromtimestamp(row["time"], BEIJING)
        lines.append(f"{stage} · {PHASE_LABELS[stage]}：{end:%Y-%m-%d %H:%M:%S}")
    return "\n".join(lines), request, not times.matches(request)


def parse_preview(log: str, request: SeasonRequest) -> tuple[str, str, bool]:
    detail, resolved, changed = verified_preview(log, request)
    return detail, resolved.signature, changed


def verified_preview(log: str, request: SeasonRequest) -> tuple[str, SeasonRequest, bool]:
    """Lock the resolved zone and optional auto scenario; keep the original requested changes."""
    try:
        receipt = _object(json.loads(log))
        zone_id = _number(receipt["zone_id"])
        source = None if receipt["source"] is None else _number(receipt["source"])
        phase = SeasonPhase(_number(receipt["phase"]))
        if request.mode not in PREVIEW_MODES or (source or zone_id) != request.target or phase != request.required_phase:
            raise ValueError
        auto = bool(request.auto_hosts)
        if auto:
            request = request.bind_scenario(_number(receipt["auto_scenario"]))
        elif "auto_scenario" in receipt:
            raise ValueError
        request = replace(request, target=zone_id)
        signature = _signature(request)
        if not compare_digest(signature, receipt["signature"]):
            raise ValueError
        request = replace(request, signature=signature)
        detail = Zone(zone_id, source, ()).status(phase)
        if request.mode == PREVIEW_DURATIONS:
            return _duration_preview(receipt, request, detail)
        next_time = _unix_seconds(receipt["current_next_time"])
        scenarios = _id_list(receipt["current_scenarios"])
        matches = tuple(MatchTarget(_number(row["host"]), _number(row["scenario"]))
                        for row in _array(receipt["current_matches"]))
    except (TypeError, KeyError, ValueError) as exc:
        raise GmtError("GMT 赛季预检结果与原请求不一致。") from exc

    if request.matches:
        if auto:
            detail += f"\n自动沿用战区已配置的开放剧本：{request.matches[0].scenario}"
        detail += f"\n当前匹配：{_display_matches(matches)}\n目标匹配：{_display_matches(request.matches)}"
        return detail, request, True
    change_scenarios = request.scenarios is not None and request.scenarios != scenarios
    change_time = False
    if request.scenarios is not None:
        detail += f"\n开放剧本：{_display_list(scenarios)} → {_display_list(request.scenarios)}"
    if request.start_time is not None:
        seconds = start_time_seconds(request.start_time)
        change_time = seconds != next_time
        detail += f"\n锁名额预告：{_time_display(next_time)} → {_time_display(seconds)}"
    if change_scenarios and change_time:
        detail += "\n先设置并回读开放剧本，再设置并回读锁名额预告时间。"
    return detail, request, change_scenarios or change_time


class GmtSeasonClient:
    def __init__(self, gmt: GmtClient, assets: ServerEnvironments, *,
                 can_write: Callable[[], bool] | None = None) -> None:
        self.gmt = gmt
        self.assets = assets
        self.can_write = can_write

    def ensure_session(self, username: str, password: str) -> None:
        try:
            try:
                self.gmt.ensure_session(username, password, page_path=SEASON_PAGE)
            except GmtCsrfMissingError:
                # Flask-WTF uses the same session token across both pages.
                self.gmt.load_csrf()
        except httpx.HTTPStatusError as exc:
            if _is_permission_error(exc.response):
                raise GmtError(PERMISSION_DENIED) from None
            raise GmtError("GMT 赛季会话初始化失败。") from None
        except GmtPermissionError:
            raise GmtError(PERMISSION_DENIED) from None
        except GmtError:
            raise GmtError(f"GMT 赛季会话初始化失败。{PERMISSION_DENIED}") from None

    def _request(self, method: str, path: str, *, write: bool = False, **kwargs: Any) -> Any:
        if write and self.can_write is not None and not self.can_write():
            raise GmtError("Worker 租约已失效，未提交修改。")
        headers = {**self.gmt.csrf_headers(), "Referer": str(self.gmt.http.base_url.join(SEASON_PAGE))}
        response = self.gmt.http.request(method, path, headers=headers, follow_redirects=False, **kwargs)
        if _is_permission_error(response):
            raise GmtError(PERMISSION_DENIED)
        response.raise_for_status()
        # Several GMT routes send JSON under text/html.
        try:
            body = response.json()
        except ValueError:
            error = GmtResultUnknown if write else GmtError
            raise error("GMT 赛季接口响应无法解析。") from None
        _check_permissions(body)
        return body

    def resolve_zone(self, target: int, *, apply: bool = False) -> Zone:
        region = registered_region(self.assets, target)
        if region == "cn":
            raise GmtError("目标服登记为国服，拒绝跨区操作。")
        if apply or region is None:
            return Zone(target, None, ())

        data = _array(_unwrap(self._request(*_ZONE_LIST)), _field(_ZONE_LIST, "data"))
        zone_ids, skipped = _enumerated_zone_ids(data)
        matches = []
        for offset in range(0, len(zone_ids), 20):
            zones, invalid = self._zone_batch(zone_ids[offset:offset + 20])
            skipped += invalid
            for zone_id, members in zones.items():
                if target in members:
                    matches.append(Zone(zone_id, target, tuple(sorted(members))))
        if not matches:
            detail = f"已忽略 {skipped} 条异常记录。" if skipped else ""
            reason = "未取得有效战区列表。" if not zone_ids else ""
            raise GmtError(f"未在海外 GMT 战区中找到目标服 {target}。{reason}{detail}建议直接指定 6 位战区号。")
        if len(matches) > 1:
            raise GmtError(f"普通服 {target} 匹配多个战区，请直接指定战区号。")
        zone = matches[0]
        if registered_region(self.assets, zone.zone_id) == "cn":
            raise GmtError("目标战区登记为国服，拒绝跨区操作。")
        self._check_members(zone.members)
        return zone

    def _zone_batch(self, zone_ids: tuple[int, ...]) -> tuple[dict[int, set[int]], int]:
        body = self._request(*_ZONE_DETAIL, json={"serverList": [f"{zone}_GM" for zone in zone_ids]})
        single_zone = zone_ids[0] if len(zone_ids) == 1 else None
        rows = _array(_unwrap(body), _field(_ZONE_DETAIL, "data", single_zone))
        result: dict[int, set[int]] = {}
        skipped = 0
        for item in rows:
            try:
                row = _object(item)
                zone_id = _zone_number(row)
                if zone_id not in zone_ids:
                    skipped += 1
                    continue
                _check_read_status(row)
                payload = row if "sub_server_list" in row else _object(_unwrap(row))
                members = _id_list(payload.get("sub_server_list"))
            except GmtError:
                skipped += 1
                continue
            # Merge repeated rows so a later record cannot hide a registered CN member.
            result.setdefault(zone_id, set()).update(members)
        return result, skipped

    def _check_members(self, members: tuple[int, ...]) -> None:
        if any(registered_region(self.assets, member) == "cn" for member in members):
            raise GmtError("战区子服列表含已登记国服，拒绝操作。")

    def read_process(self, zone: Zone) -> Process:
        def context(field: str) -> str:
            return _field(_PROCESS, field, zone.zone_id)

        try:
            body = _unwrap(self._request(*_PROCESS, params={"select_server": zone.server_str}))
            field = "ret"
            if isinstance(body, list):
                if len(body) != 1:
                    raise GmtError("GMT 未返回唯一战区赛季阶段。")
                body = body[0]
                field = "ret[]"
            body = _object(body, context(field))
            _check_permissions(body)
            _check_read_status(body)
            if (("hostNum" in body and _number(body["hostNum"], context=context("hostNum")) != zone.zone_id)
                    or ("server_str" in body and _server_number(body["server_str"], context("server_str")) != zone.zone_id)):
                raise GmtError("GMT 赛季阶段回执的战区与请求不一致。")
            phase_id = _number(body.get("nowSeasonProcessId"), context=context("nowSeasonProcessId"))
        except (GmtError, httpx.HTTPError) as exc:
            reason = str(exc) if isinstance(exc, GmtError) else "GMT 阶段查询失败。"
            raise GmtError(f"未找到海外战区 {zone.zone_id} 或战区未在线。{reason}") from None
        try:
            phase = SeasonPhase(phase_id)
        except ValueError:
            raise GmtError("GMT 返回了未知赛季阶段。") from None
        return Process(phase, _process_time_seconds(body.get("nowProcessTime"), context("nowProcessTime")),
                       _process_time_seconds(body.get("nextProcessTime"), context("nextProcessTime")))

    def read_time_durations(self, zone: Zone) -> TimeDurations:
        def context(field: str) -> str:
            return _field(_TIME, field, zone.zone_id)

        body = _object(self._request(*_TIME, params={"select_server": zone.server_str}))
        _check_read_status(body)
        if body.get("result") != "SUCCESS":
            raise GmtError("GMT 未确认阶段时长查询成功。")
        ret = _object(body.get("ret"), context("ret"))
        _check_read_status(ret)
        if "hostNum" in ret and _number(ret["hostNum"], context=context("hostNum")) != zone.zone_id:
            raise GmtError("GMT 阶段时长回执的战区与请求不一致。")
        phase = SeasonPhase(_number(ret.get("nowSeasonProcessId"), maximum=8, context=context("nowSeasonProcessId")))
        next_time = _unix_seconds(ret.get("nextProcessTime"), context("nextProcessTime"))
        current = {}
        for item in _array(ret.get("seasonProcessDuration"), context("seasonProcessDuration")):
            row = _object(item, context("seasonProcessDuration[]"))
            stage = _number(row.get("seasonProcessId"), maximum=8, context=context("seasonProcessId"))
            if stage in current:
                raise GmtError("GMT 返回了重复的赛季阶段。")
            current[stage] = _number(row.get("duration"), minimum=0, context=context("duration"))
        if not current:
            raise GmtError("GMT 未返回赛季阶段时长配置。")
        return TimeDurations(phase, next_time, current)

    def read_scenarios(self, zone: Zone) -> tuple[int, tuple[int, ...]]:
        body = _unwrap(self._request(*_SCENARIO, json={"serverList": [zone.server_str]}))
        rows = _array(body, _field(_SCENARIO, "data", zone.zone_id))
        if len(rows) != 1:
            raise GmtError("GMT 未返回唯一的战区开放剧本配置。")
        row = _object(rows[0], _field(_SCENARIO, "data[]", zone.zone_id))
        field = "ret" if "ret" in row else "data"
        payload = _object(_unwrap(row), _field(_SCENARIO, field, zone.zone_id))
        server_field = _field(_SCENARIO, "server_str", zone.zone_id)
        if "server_str" not in row or _server_number(row["server_str"], server_field) != zone.zone_id:
            raise GmtError("GMT 开放剧本回执缺少正确战区号。")
        season = _number(row.get("season"), minimum=0, context=_field(_SCENARIO, "season", zone.zone_id))
        if "scenarioIdList" not in payload:
            raise GmtError("GMT 开放剧本回执缺少 scenarioIdList。")
        scenarios = payload["scenarioIdList"]
        context = _field(_SCENARIO, "scenarioIdList", zone.zone_id)
        return season, () if scenarios is None else _id_list(scenarios, context)

    def _validate_scenarios(self, zone: Zone, required: set[int]) -> None:
        body = _unwrap(self._request(*_SCENARIO_LIST, params={"select_server": zone.server_str}))
        field = "data"
        if isinstance(body, dict):
            field = "scenarioList" if "scenarioList" in body else "scenarioIdList"
            body = body.get(field)
        context = _field(_SCENARIO_LIST, field, zone.zone_id)
        allowed = {_number(item.get("scenarioId", item.get("id")) if isinstance(item, dict) else item,
                           context=context + "[]") for item in _array(body, context)}
        if not required.issubset(allowed):
            raise GmtError("目标剧本不在 GMT 可选剧本白名单内。")

    def read_matches(self, zone: Zone, scenario: int) -> tuple[MatchTarget, ...]:
        body = _unwrap(self._request(*_MATCHES, params={"server_str": zone.server_str, "scenarioId": scenario}))
        rows = []
        for item in _match_items(body, zone.zone_id):
            row = _object(item, _field(_MATCHES, "ret[]", zone.zone_id))
            if _number(row.get("scenarioId", scenario), context=_field(_MATCHES, "scenarioId", zone.zone_id)) != scenario:
                raise GmtError("GMT 匹配回执的剧本与请求不一致。")
            host = _number(row.get("hostNum"), context=_field(_MATCHES, "hostNum", zone.zone_id))
            rows.append(MatchTarget(host, scenario))
        if len(set(rows)) != len(rows):
            raise GmtError("GMT 匹配回执包含重复的目标服。")
        return tuple(sorted(rows))

    def execute(self, request: SeasonRequest) -> str:
        if any(registered_region(self.assets, host) != "overseas" for host in request.match_hosts):
            raise GmtError("匹配目标服必须已在资产表登记为海外。")
        zone = self.resolve_zone(request.target, apply=request.mode in APPLY_MODES)
        if request.mode in {PREVIEW_DURATIONS, APPLY_DURATIONS}:
            return self._durations(zone, replace(request, target=zone.zone_id))
        process = self.read_process(zone)
        if request.mode == QUERY_STATUS:
            season, scenarios = self.read_scenarios(zone)
            return (f"{zone.status(process.phase)}\n阶段开始：{_time_display(process.current)}"
                    f"\n下阶段切换：{_time_display(process.next)}\n赛季：{season}\n开放剧本：{_display_list(scenarios)}")

        _require_phase(process, request.required_phase)
        if request.mode in PREVIEW_MODES:
            return self._preview(zone, process, replace(request, target=zone.zone_id))
        if not compare_digest(_signature(request), request.signature):
            raise GmtError("GMT 预检签名不一致，战区或目标参数已变化，请重新发起。")
        if request.mode == APPLY_MATCH:
            return self._apply_match(zone, request.matches)
        return self._apply_prep(zone, process, request)

    def _durations(self, zone: Zone, request: SeasonRequest) -> str:
        times = self.read_time_durations(zone)
        _require_phase(times, SeasonPhase.ACTIVE)
        signature = _signature(request)
        if request.mode == APPLY_DURATIONS and not compare_digest(signature, request.signature):
            raise GmtError("GMT 预检签名不一致，战区或目标参数已变化，请重新发起。")
        target = times.merge(request)
        if request.mode == PREVIEW_DURATIONS:
            return json.dumps(dict(zone_id=zone.zone_id, source=zone.source, phase=times.phase,
                                   next_time=times.next_time, current_durations=times.current,
                                   target_durations=target, signature=signature), separators=(",", ":"))
        if times.matches(request):
            return f"战区 {zone.zone_id}\n当前配置无需修改。"
        payload = {"select_server": zone.server_str, "list": _duration_rows(times.next_time, target)}

        def submit() -> None:
            body = self._request("POST", "/api/season/time/set", json=payload, write=True)
            _require_write_success(body)
            _require_write_success(body.get("ret"), require_code=True)

        _write_and_verify("结算阶段时长", [], submit, lambda: self.read_time_durations(zone).matches(request))
        return f"战区 {zone.zone_id}\n结算阶段时长已生效（回读确认）。"

    def _preview(self, zone: Zone, process: Process, request: SeasonRequest) -> str:
        receipt = {"zone_id": zone.zone_id, "source": zone.source, "phase": process.phase,
                   "current_next_time": process.next, "current_scenarios": (), "current_matches": ()}
        if request.scenarios is not None or request.auto_hosts:
            _, opened = self.read_scenarios(zone)
            receipt["current_scenarios"] = opened
            if request.auto_hosts:
                if not opened:
                    raise GmtError(f"战区 {zone.zone_id} 尚未配置开放剧本，无法自动推导剧本号，请先配置开放剧本或明确指定剧本号。")
                if len(opened) != 1:
                    raise GmtError(f"战区 {zone.zone_id} 配置了多个开放剧本（{_display_list(opened)}），"
                                   "请明确指定每个目标服对应的剧本号。")
                request = request.bind_scenario(opened[0])
                receipt["auto_scenario"] = opened[0]
        scenarios = set(request.scenarios) if request.scenarios else {row.scenario for row in request.matches}
        if scenarios:
            self._validate_scenarios(zone, scenarios)
        if request.matches:
            receipt["current_matches"] = [asdict(row) for scenario in sorted(scenarios)
                                          for row in self.read_matches(zone, scenario)]
        receipt["signature"] = _signature(request)
        return json.dumps(receipt, separators=(",", ":"))

    def _apply_prep(self, zone: Zone, process: Process, request: SeasonRequest) -> str:
        confirmed = []
        scenarios = request.scenarios
        if scenarios is not None:
            _write_and_verify("开放剧本", confirmed, lambda: self._set_scenarios(zone, scenarios),
                              lambda: self.read_scenarios(zone)[1] == scenarios)
            confirmed.append(f"开放剧本已生效（回读确认）：{_display_list(scenarios)}。")
        seconds = start_time_seconds(request.start_time) if request.start_time is not None else None
        if seconds is not None and seconds != process.next:
            _write_and_verify("锁名额预告时间", confirmed, lambda: self._set_time(zone, request.start_time),
                              lambda: self.read_process(zone).next == seconds)
            confirmed.append(f"锁名额预告时间已生效（回读确认）：{_time_display(seconds)}。")
        return f"战区 {zone.zone_id}\n" + ("\n".join(confirmed) if confirmed else "当前配置无需修改。")

    def _set_scenarios(self, zone: Zone, scenarios: tuple[int, ...]) -> None:
        body = self._request("POST", "/api/season/scenario/set", write=True, files={
            "select_server": (None, zone.server_str), "nextServerScenarioIdList": (None, ",".join(map(str, scenarios))),
        })
        _require_write_success(body)
        if "ret" in body:
            _require_write_success(body["ret"])

    def _set_time(self, zone: Zone, start_time: str) -> None:
        body = self._request("GET", "/set_season_settle_start", write=True, params={"select_server": zone.server_str, "startTime": start_time})
        _require_write_success(body, require_code=True)
        try:
            inner = json.loads(body["ret"])
        except (KeyError, TypeError, ValueError):
            raise GmtResultUnknown("GMT 缺少游戏服的时间修改结果。") from None
        _check_permissions(inner)
        receipt = inner.get("ret") if isinstance(inner, dict) else None
        nested = isinstance(receipt, dict)
        _require_write_success(inner, require_code=not nested, require_result=True)
        if nested:
            _require_write_success(receipt, require_code=True)

    def _apply_match(self, zone: Zone, matches: tuple[MatchTarget, ...]) -> str:
        def submit() -> None:
            body = self._request("POST", "/gm_set_cross_zone_next_server", write=True, files={
                "server_str": (None, zone.server_str),
                "set_next_server_info": (None, json.dumps([row.wire() for row in matches], separators=(",", ":"))),
            })
            _require_write_success(body, require_result=True)
            result = body.get("ret")
            if not isinstance(result, dict) or result.get("msg") != "SUCCESS":
                raise GmtResultUnknown("GMT 缺少游戏服的匹配成功回执。")

        readback = []

        def verify() -> bool:
            for scenario in sorted({row.scenario for row in matches}):
                readback.extend(self.read_matches(zone, scenario))
            return set(readback) == set(matches)

        _write_and_verify("匹配下赛季服务器", [], submit, verify)
        return f"战区 {zone.zone_id}\n匹配已生效（回读确认）：{_display_matches(tuple(readback))}。"


def _match_items(body: Any, zone_id: int, field: str = "ret") -> list:
    if body is None or body == "":
        return []
    if isinstance(body, list):
        return body
    body = _object(body, _field(_MATCHES, field, zone_id))
    if not body or body == {"msg": "SUCCESS"}:
        return []
    if "hostNum" in body:
        return [body]
    for key in ("nextServerInfoList", "nextServerInfo", "nextServerList", "serverList", "matchNextServerInfo", "list"):
        if key in body:
            return _match_items(body[key], zone_id, key)
    # Some GM versions return a mapping keyed by host number.
    if all(re.fullmatch(r"[0-9]{1,8}", key) for key in body):
        return [{"hostNum": key, **_object(value, _field(_MATCHES, field, zone_id))} for key, value in body.items()]
    raise GmtError("GMT 匹配回读结构无法识别。")


def _require_phase(process: Process | TimeDurations, expected: SeasonPhase) -> None:
    if process.phase != expected:
        raise GmtError(f"当前阶段 {process.phase.value}（{PHASE_LABELS[process.phase]}），仅允许在{PHASE_LABELS[expected]}执行。")


def _require_write_success(body: Any, *, require_code: bool = False, require_result: bool = False) -> None:
    if not isinstance(body, dict):
        raise GmtResultUnknown("GMT 未返回可核验的写入回执。")
    code, result = body.get("code"), body.get("result")
    if (type(code) is int and code != 0) or result in ("FAIL", "FAILED", "ERROR"):
        raise GmtError("GMT 或游戏服明确拒绝了修改。")
    code_ok, result_ok = type(code) is int and code == 0, result == "SUCCESS"
    if ((require_code and not code_ok) or (require_result and not result_ok)
            or ("result" in body and not result_ok) or ("code" in body and not code_ok)
            or not (code_ok or result_ok)):
        raise GmtResultUnknown("GMT 未返回可核验的写入回执。")


def _write_and_verify(label: str, confirmed: list[str], submit: Callable[[], None], verify: Callable[[], bool]) -> None:
    prefix = " ".join(confirmed + [label])
    try:
        submit()
    except (httpx.HTTPError, GmtResultUnknown):
        raise GmtResultUnknown(f"{prefix}提交结果未知，请先核对回读，勿重试。") from None
    except GmtError as exc:
        raise GmtError(f"{prefix}失败：{exc}") from None
    except Exception:
        raise GmtResultUnknown(f"{prefix}提交后发生异常，结果未知，请勿重试。") from None
    try:
        if verify():
            return
    except Exception:
        raise GmtResultUnknown(f"{prefix}已提交但回读失败，结果未知，请勿重试。") from None
    raise GmtResultUnknown(f"{prefix}已提交但回读与目标不一致，结果未知，请勿重试。")
