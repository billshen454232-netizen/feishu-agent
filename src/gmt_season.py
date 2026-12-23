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
from .utils.time_text import BEIJING

GMT_SEASON_PATH = "/home/serverGeneralScript/_bot/gmt_season"
SEASON_PAGE = "/gm_cross_zone"
TIME_FORMAT = "%Y-%m-%d-%H-%M-%S"
QUERY_STATUS = "query-status"
PREVIEW_PREP, APPLY_PREP = "preview-prep", "apply-prep"
PREVIEW_MATCH, APPLY_MATCH = "preview-match", "apply-match"
PREVIEW_MODES = {PREVIEW_PREP, PREVIEW_MATCH}
APPLY_MODES = {APPLY_PREP, APPLY_MATCH}
PERMISSION_DENIED = "GMT 账号缺少 season 权限或登录会话已失效。"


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


def _number(value: Any, *, minimum: int = 1, maximum: int = 99_999_999) -> int:
    if type(value) is str and re.fullmatch(r"[0-9]{1,12}", value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise GmtError("GMT 赛季接口返回无效数值，或目标参数无效。")
    return value


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise GmtError("GMT 赛季接口返回结构无效。")
    return value


def _array(value: Any) -> list:
    if not isinstance(value, list):
        raise GmtError("GMT 赛季接口缺少有效列表。")
    return value


def _id_list(value: Any) -> tuple[int, ...]:
    return tuple(_number(item) for item in _array(value))


def _server_number(value: Any) -> int:
    return _number(value.removesuffix("_GM") if isinstance(value, str) else value)


def _zone_numbers(row: dict) -> set[int]:
    fields = ("server_str", "zone_id", "zoneId", "hostNum", "HostNum")
    return {_server_number(row[field]) for field in fields if field in row}


def _unique_zone_number(ids: set[int]) -> int:
    if len(ids) != 1:
        raise GmtError("GMT 战区记录缺少唯一战区号。")
    return next(iter(ids))


def _enumerated_zone_ids(rows: list) -> tuple[int, ...]:
    zones: dict[int, None] = {}
    for item in rows:
        row = _object(item)
        ids = _zone_numbers(row)
        if "serverId" in row:
            ids.add(_server_number(row["serverId"]))
        # HashServerKey emits these exact placeholders for missing/null and empty IDs.
        if "key" in row:
            key = row["key"]
            if key in ("None_GM", "_GM"):
                if not ids:
                    continue
            elif isinstance(key, str) and re.fullmatch(r"[0-9]+_GM", key):
                ids.add(_server_number(key))
            else:
                raise GmtError("GMT 战区枚举的 key 格式无效。")
        zones[_unique_zone_number(ids)] = None
    return tuple(zones)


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


def _unix_seconds(value: Any) -> int:
    return _number(value, minimum=0, maximum=253_402_271_999)


def _process_time_seconds(value: Any) -> int:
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
                    return _unix_seconds(int(moment.timestamp()))
                except (OSError, OverflowError):
                    break
            raise GmtError("GMT 赛季阶段时间格式无效。")
    return _unix_seconds(value)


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


@dataclass(frozen=True, order=True)
class MatchRow:
    target: MatchTarget
    # Read only documented numeric settings. Never store serverName or raw payloads.
    limits: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class SeasonRequest:
    mode: str
    target: int
    start_time: str | None = None
    scenarios: tuple[int, ...] | None = None
    matches: tuple[MatchTarget, ...] = ()
    signature: str = ""
    auto_hosts: tuple[int, ...] = ()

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
        if mode == QUERY_STATUS and not values:
            return cls(mode, server)
        raise GmtError("GMT 赛季调用参数不符合合同。")


@dataclass(frozen=True)
class SeasonTiming:
    next_process_time: int
    stage_durations: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class Snapshot:
    zone: Zone
    process: Process
    next_time: int | None = None
    scenarios: tuple[int, ...] = ()
    season: int | None = None
    matches: tuple[MatchRow, ...] = ()

    def status(self) -> str:
        source = f"（来源服 {self.zone.source}）" if self.zone.source is not None else ""
        return (f"战区：{self.zone.zone_id}{source}\n战区子服：{_display_list(self.zone.members)}\n"
                f"当前阶段：{self.process.phase.value} · {PHASE_LABELS[self.process.phase]}\n"
                f"阶段开始：{_time_display(self.process.current)}\n"
                f"下阶段切换：{_time_display(self.process.next)}")


def _display_list(values: tuple[int, ...]) -> str:
    return "、".join(map(str, values)) or "无"


def _display_matches(targets: tuple[MatchTarget, ...]) -> str:
    return "；".join(f"{row.host} 服 / 剧本 {row.scenario}" for row in targets) or "无"


def _requested_changes(snapshot: Snapshot, request: SeasonRequest) -> tuple[bool, bool]:
    return (request.scenarios is not None and request.scenarios != snapshot.scenarios,
            request.start_time is not None and start_time_seconds(request.start_time) != snapshot.next_time)


def _signature(snapshot: Snapshot, request: SeasonRequest) -> str:
    operation = "match" if request.matches else "prep"
    values = ("overseas", operation, asdict(snapshot), request.target, request.start_time,
              request.scenarios, [asdict(target) for target in request.matches])
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def parse_preview(log: str, request: SeasonRequest) -> tuple[str, str, bool]:
    detail, resolved, changed = verified_preview(log, request)
    return detail, resolved.signature, changed


def verified_preview(log: str, request: SeasonRequest) -> tuple[str, SeasonRequest, bool]:
    """Rebuild the signed numeric request using only original hosts and the verified scenario."""
    try:
        receipt = _object(json.loads(log))
        auto = bool(request.auto_hosts)
        if auto:
            request = request.bind_scenario(_number(receipt["auto_scenario"]))
        elif "auto_scenario" in receipt:
            raise ValueError
        state = _object(receipt["snapshot"])
        zone = _object(state["zone"])
        zone_id = _number(zone["zone_id"])
        source = None if zone["source"] is None else _number(zone["source"])
        members = _id_list(zone["members"])
        if not members or (source is None and zone_id != request.target) or (
                source is not None and (source != request.target or source not in members)):
            raise ValueError
        process = _object(state["process"])
        phase = SeasonPhase(_number(process["phase"]))
        if phase != (SeasonPhase.MATCH if request.matches else SeasonPhase.ACTIVE):
            raise ValueError
        matches = tuple(_receipt_match(row) for row in _array(state["matches"]))
        snapshot = Snapshot(
            Zone(zone_id, source, members), Process(phase, _unix_seconds(process["current"]), _unix_seconds(process["next"])),
            None if state["next_time"] is None else _unix_seconds(state["next_time"]), _id_list(state["scenarios"]),
            None if state["season"] is None else _number(state["season"], minimum=0), matches,
        )
        signature = _signature(snapshot, request)
        if not isinstance(receipt["signature"], str) or not compare_digest(signature, receipt["signature"]):
            raise ValueError
    except (TypeError, KeyError, ValueError) as exc:
        raise GmtError("GMT 赛季预检结果与原请求不一致。") from exc

    request = replace(request, signature=signature)
    detail = snapshot.status()
    if request.matches:
        if auto:
            detail += f"\n自动沿用战区已配置的开放剧本：{request.matches[0].scenario}"
        detail += (f"\n当前匹配：{_display_matches(tuple(row.target for row in matches))}"
                   f"\n目标匹配：{_display_matches(request.matches)}")
        return detail, request, True
    change_scenarios, change_time = _requested_changes(snapshot, request)
    if request.scenarios is not None:
        detail += f"\n开放剧本：{_display_list(snapshot.scenarios)} → {_display_list(request.scenarios)}"
    if request.start_time is not None:
        detail += f"\n锁名额预告：{_time_display(snapshot.next_time or 0)} → {_time_display(start_time_seconds(request.start_time))}"
    if change_scenarios and change_time:
        detail += "\n先设置并回读开放剧本，再设置并回读锁名额预告时间。"
    return detail, request, change_scenarios or change_time


def _receipt_match(row: Any) -> MatchRow:
    row = _object(row)
    target = _object(row["target"])
    fields = tuple((key, _number(value, minimum=0)) for key, value in _array(row["limits"])
                   if key in {"playerNumLimit", "lostPlayerPriority"})
    return MatchRow(MatchTarget(_number(target["host"]), _number(target["scenario"])), fields)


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

    def resolve_zone(self, target: int) -> Zone:
        target_region = registered_region(self.assets, target)
        if target_region == "cn":
            raise GmtError("目标服登记为国服，拒绝跨区操作。")
        data = _array(_unwrap(self._request("GET", "/api/season/settle/zone")))
        zone_ids = _enumerated_zone_ids(data)
        if target in zone_ids:
            members = self._zone_batch((target,), strict=True)[target]
            self._check_members(members)
            return Zone(target, None, members)
        if target_region != "overseas":
            raise GmtError("目标未命中海外战区枚举，普通服号必须已登记为海外。")
        matches = []
        skipped = 0
        for offset in range(0, len(zone_ids), 20):
            batch = zone_ids[offset:offset + 20]
            zones = self._zone_batch(batch, strict=False)
            skipped += len(batch) - len(zones)
            for zone_id, members in zones.items():
                if target in members:
                    matches.append(Zone(zone_id, target, members))
        if not matches:
            detail = f"有 {skipped} 个战区未返回或子服列表为空，已跳过。" if skipped else ""
            raise GmtError(f"普通服反查未找到匹配战区。{detail}")
        if len(matches) > 1:
            raise GmtError("普通服反查匹配多个战区，无法确定唯一战区。")
        self._check_members(matches[0].members)
        return matches[0]

    def _zone_batch(self, zone_ids: tuple[int, ...], *, strict: bool) -> dict[int, tuple[int, ...]]:
        rows = _array(_unwrap(self._request("POST", "/api/crossZone/list",
                                          json={"serverList": [f"{zone}_GM" for zone in zone_ids]})))
        requested = set(zone_ids)
        seen = set()
        result = {}
        for row in rows:
            row = _object(row)
            ids = _zone_numbers(row)
            if not ids and "serverId" in row:
                ids.add(_server_number(row["serverId"]))
            zone_id = _unique_zone_number(ids)
            if zone_id in seen or zone_id not in requested:
                raise GmtError("GMT 战区批次返回未请求或重复的战区。")
            seen.add(zone_id)
            _check_read_status(row)
            payload = row if "sub_server_list" in row else _object(_unwrap(row))
            if "sub_server_list" not in payload:
                raise GmtError("GMT 战区批次缺少子服列表。")
            members = tuple(sorted(set(_id_list(payload["sub_server_list"]))))
            if members:
                result[zone_id] = members
        if strict and result.keys() != requested:
            raise GmtError("GMT 未返回请求的战区，或其子服列表为空。")
        return result

    def _check_members(self, members: tuple[int, ...]) -> None:
        if any(registered_region(self.assets, member) == "cn" for member in members):
            raise GmtError("战区子服列表含已登记国服，拒绝操作。")

    def read_process(self, zone: Zone) -> Process:
        body = _unwrap(self._request("GET", "/get_season_process", params={"select_server": zone.server_str}))
        if isinstance(body, list):
            if len(body) != 1:
                raise GmtError("GMT 未返回唯一战区赛季阶段。")
            body = body[0]
        body = _object(body)
        _check_permissions(body)
        _check_read_status(body)
        if "hostNum" in body and _number(body["hostNum"]) != zone.zone_id:
            raise GmtError("GMT 赛季阶段回执的战区与请求不一致。")
        try:
            phase = SeasonPhase(_number(body.get("nowSeasonProcessId")))
        except ValueError:
            raise GmtError("GMT 返回了未知赛季阶段。") from None
        return Process(phase, _process_time_seconds(body.get("nowProcessTime")),
                       _process_time_seconds(body.get("nextProcessTime")))

    def read_time(self, zone: Zone) -> SeasonTiming:
        body = _object(_unwrap(self._request("GET", "/api/season/time", params={"select_server": zone.server_str})))
        durations = sorted((key, _number(value, minimum=0)) for key, value in body.items()
                           if re.fullmatch(r"[a-zA-Z0-9_]{1,48}Duration(?:Seconds)?", key)
                           and type(value) in {int, str})
        phase_durations = body.get("seasonProcessDuration")
        if isinstance(phase_durations, list):
            for index, entry in enumerate(phase_durations):
                value = entry.get("duration") if isinstance(entry, dict) else entry
                durations.append((f"seasonProcessDuration[{index}]", _number(value, minimum=0)))
        return SeasonTiming(_unix_seconds(body.get("nextProcessTime")), tuple(durations))

    def read_scenarios(self, zone: Zone) -> tuple[int, tuple[int, ...]]:
        rows = _array(_unwrap(self._request("POST", "/api/season/scenario", json={"serverList": [zone.server_str]})))
        if len(rows) != 1:
            raise GmtError("GMT 未返回唯一的战区开放剧本配置。")
        row = _object(rows[0])
        payload = _object(_unwrap(row))
        if "server_str" not in row or _server_number(row["server_str"]) != zone.zone_id:
            raise GmtError("GMT 开放剧本回执缺少正确战区号。")
        season = _number(row.get("season"), minimum=0)
        if "scenarioIdList" not in payload:
            raise GmtError("GMT 开放剧本回执缺少 scenarioIdList。")
        scenarios = payload["scenarioIdList"]
        return season, () if scenarios is None else _id_list(scenarios)

    def _validate_scenarios(self, zone: Zone, required: set[int]) -> None:
        body = _unwrap(self._request("GET", "/api/season/scenario/list", params={"select_server": zone.server_str}))
        if isinstance(body, dict):
            body = body.get("scenarioList", body.get("scenarioIdList"))
        allowed = {_number(item.get("scenarioId", item.get("id")) if isinstance(item, dict) else item)
                   for item in _array(body)}
        if not required.issubset(allowed):
            raise GmtError("目标剧本不在 GMT 可选剧本白名单内。")

    def read_matches(self, zone: Zone, scenario: int) -> tuple[MatchRow, ...]:
        body = _unwrap(self._request("GET", "/gm_get_cross_zone_match_next_server_info",
                                     params={"server_str": zone.server_str, "scenarioId": scenario}))
        rows = []
        for item in _match_items(body):
            row = _object(item)
            if _number(row.get("scenarioId", scenario)) != scenario:
                raise GmtError("GMT 匹配回执的剧本与请求不一致。")
            target = MatchTarget(_number(row.get("hostNum")), scenario)
            limits = tuple((key, _number(row[key], minimum=0)) for key in ("playerNumLimit", "lostPlayerPriority")
                           if row.get(key) is not None)
            rows.append(MatchRow(target, limits))
        if len({row.target for row in rows}) != len(rows):
            raise GmtError("GMT 匹配回执包含重复的目标服。")
        return tuple(sorted(rows))

    def _snapshot(self, request: SeasonRequest) -> tuple[Snapshot, SeasonRequest]:
        if any(registered_region(self.assets, host) != "overseas" for host in request.match_hosts):
            raise GmtError("匹配目标服必须已在资产表登记为海外。")
        zone = self.resolve_zone(request.target)
        process = self.read_process(zone)
        if request.match_hosts:
            _require_phase(process, SeasonPhase.MATCH)
            if request.auto_hosts:
                _, opened = self.read_scenarios(zone)
                if not opened:
                    raise GmtError(f"战区 {zone.zone_id} 尚未配置开放剧本，无法自动推导剧本号，请先配置开放剧本或明确指定剧本号。")
                if len(opened) != 1:
                    raise GmtError(f"战区 {zone.zone_id} 配置了多个开放剧本（{_display_list(opened)}），"
                                   "请明确指定每个目标服对应的剧本号。")
                request = request.bind_scenario(opened[0])
            scenarios = {row.scenario for row in request.matches}
            self._validate_scenarios(zone, scenarios)
            matches = tuple(row for scenario in sorted(scenarios) for row in self.read_matches(zone, scenario))
            return Snapshot(zone, process, matches=matches), request
        if request.mode != QUERY_STATUS:
            _require_phase(process, SeasonPhase.ACTIVE)
        next_time = self.read_time(zone).next_process_time
        if request.mode != QUERY_STATUS and next_time != process.next:
            raise GmtError("GMT 两个接口的锁名额预告时间不一致，请重新发起预检。")
        season, scenarios = self.read_scenarios(zone)
        if request.scenarios is not None:
            self._validate_scenarios(zone, set(request.scenarios))
        return Snapshot(zone, process, next_time, scenarios, season), request

    def execute(self, request: SeasonRequest) -> str:
        auto = bool(request.auto_hosts)
        snapshot, request = self._snapshot(request)
        if request.mode == QUERY_STATUS:
            extra_time = (f"\n赛季时间接口：{_time_display(snapshot.next_time)}"
                          if snapshot.next_time is not None and snapshot.next_time != snapshot.process.next else "")
            return f"{snapshot.status()}{extra_time}\n赛季：{snapshot.season}\n开放剧本：{_display_list(snapshot.scenarios)}"
        signature = _signature(snapshot, request)
        if request.mode in PREVIEW_MODES:
            receipt = {"snapshot": asdict(snapshot), "signature": signature}
            if auto:
                receipt["auto_scenario"] = request.matches[0].scenario
            return json.dumps(receipt, separators=(",", ":"))
        if not compare_digest(signature, request.signature):
            raise GmtError("GMT 预检后的战区或赛季状态已变化，请重新发起。")
        # Check phase as close to the first write as possible, after all other reads.
        if self.read_process(snapshot.zone) != snapshot.process:
            raise GmtError("GMT 复验时阶段或时间已变化，请重新发起。")
        if request.matches:
            return self._apply_match(snapshot.zone, request.matches)
        return self._apply_prep(snapshot, request)

    def _apply_prep(self, snapshot: Snapshot, request: SeasonRequest) -> str:
        zone = snapshot.zone
        change_scenarios, change_time = _requested_changes(snapshot, request)
        confirmed = []
        if change_scenarios:
            scenarios = request.scenarios
            _write_and_verify("开放剧本", confirmed, lambda: self._set_scenarios(zone, scenarios),
                              lambda: self.read_scenarios(zone) == (snapshot.season, scenarios))
            confirmed.append(f"开放剧本已生效（回读确认）：{_display_list(scenarios)}。")
        if change_time:
            if confirmed:
                try:
                    timing = self.read_time(zone)
                    if timing.next_process_time != snapshot.next_time or self.read_process(zone) != snapshot.process:
                        raise GmtError("阶段或时间已漂移。")
                except Exception:
                    raise GmtError(f"{confirmed[0]} 锁名额预告时间未提交，提交前复验未通过。") from None
            seconds = start_time_seconds(request.start_time)
            _write_and_verify("锁名额预告时间", confirmed, lambda: self._set_time(zone, request.start_time),
                              lambda: self._verify_time(zone, seconds))
            confirmed.append(f"锁名额预告时间已生效（回读确认）：{_time_display(seconds)}。")
        return f"战区 {zone.zone_id}\n" + ("\n".join(confirmed) if confirmed else "当前配置无需修改。")

    def _verify_time(self, zone: Zone, seconds: int) -> bool:
        next_time = self.read_time(zone).next_process_time
        process = self.read_process(zone)
        return next_time == process.next == seconds

    def _set_scenarios(self, zone: Zone, scenarios: tuple[int, ...]) -> None:
        body = self._request("POST", "/api/season/scenario/set", write=True, files={
            "select_server": (None, zone.server_str), "nextServerScenarioIdList": (None, ",".join(map(str, scenarios))),
        })
        _require_write_success(body)
        inner = body.get("ret")
        if isinstance(inner, dict) and ("code" in inner or "result" in inner):
            _require_write_success(inner)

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
                readback.extend(row.target for row in self.read_matches(zone, scenario))
            return set(readback) == set(matches)

        _write_and_verify("匹配下赛季服务器", [], submit, verify)
        return f"战区 {zone.zone_id}\n匹配已生效（回读确认）：{_display_matches(tuple(readback))}。"


def _match_items(body: Any) -> list:
    if body is None or body == "":
        return []
    if isinstance(body, list):
        return body
    body = _object(body)
    if not body or body == {"msg": "SUCCESS"}:
        return []
    if "hostNum" in body:
        return [body]
    for key in ("nextServerInfoList", "nextServerInfo", "nextServerList", "serverList", "matchNextServerInfo", "list"):
        if key in body:
            return _match_items(body[key])
    # Some GM versions return a mapping keyed by host number.
    if all(re.fullmatch(r"[0-9]{1,8}", key) for key in body):
        return [{"hostNum": key, **_object(value)} for key, value in body.items()]
    raise GmtError("GMT 匹配回读结构无法识别。")


def _require_phase(process: Process, expected: SeasonPhase) -> None:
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
