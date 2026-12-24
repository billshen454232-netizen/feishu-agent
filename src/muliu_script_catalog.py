"""读取并校验提供给 AI 的 Muliu 脚本调用合同。"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from .muliu_plan import MuliuPlan, MuliuPlanError, MuliuStep
from .gmt_season import (
    APPLY_DURATIONS, APPLY_MATCH, APPLY_PREP, GMT_SEASON_PATH, PREVIEW_DURATIONS, PREVIEW_MATCH, PREVIEW_PREP,
    QUERY_STATUS, GmtError, SeasonRequest,
)
from .gvg_topology import GVG_TOPOLOGY_PATH, validate_topology_steps
from .server_environments import GVG_SCOPES


_CONTRACT_BLOCK_PATTERN = re.compile(
    r"<!--\s*MULIU_CALL_CONTRACTS\s*(.*?)\s*MULIU_CALL_CONTRACTS\s*-->",
    re.DOTALL,
)
_VARIABLE_TEMPLATE_PATTERN = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_RUNNER_VALUES = frozenset({"bash", "python3.7"})
_RISK_VALUES = frozenset({"read", "write"})
# Non-Muliu executors on the Worker. Such contracts are never part of the GS-1 runner manifest.
BACKEND_BAYE_CHECK = "baye_check"
BACKEND_GVG_QUERY = "gvg_query"
BACKEND_GVG_CHANGE = "gvg_change"
BACKEND_GMT_TAB = "gmt_tab"
BACKEND_GMT_SEASON = "gmt_season"
BACKEND_MULIU = "muliu"
_BACKEND_VALUES = frozenset({BACKEND_BAYE_CHECK, BACKEND_GVG_QUERY, BACKEND_GVG_CHANGE, BACKEND_GMT_TAB, BACKEND_GMT_SEASON, BACKEND_MULIU})

_SEASON_CONTRACTS = {
    "query-overseas-season-status": ("read", (QUERY_STATUS, "{target_id}"), ()),
    "preview-overseas-season-prep": ("read", (PREVIEW_PREP, "{target_id}", "{season_start_time}", "{scenario_ids}"), ()),
    "apply-overseas-season-prep": ("write", (APPLY_PREP, "{target_id}", "{season_start_time}", "{scenario_ids}", "{signature}"), ()),
    "preview-overseas-season-durations": ("read", (PREVIEW_DURATIONS, "{target_id}", "{stage_id}", "{duration}"),
                                            ("{stage_id}", "{duration}")),
    "apply-overseas-season-durations": ("write", (APPLY_DURATIONS, "{target_id}", "{stage_id}", "{duration}", "{signature}"),
                                          ("{stage_id}", "{duration}")),
    "preview-overseas-season-match": ("read", (PREVIEW_MATCH, "{target_id}", "{next_server_id}", "{scenario_id}"),
                                       ("{next_server_id}", "{scenario_id}")),
    "apply-overseas-season-match": ("write", (APPLY_MATCH, "{target_id}", "{next_server_id}", "{scenario_id}", "{signature}"),
                                     ("{next_server_id}", "{scenario_id}")),
}
_SEASON_VARIABLES = {
    "stage_id": r"[2-8]", "duration": r"[0-9]{1,8}",
    "target_id": r"[1-9][0-9]{2,7}", "next_server_id": r"[1-9][0-9]{2,7}", "scenario_id": r"[1-9][0-9]{0,7}",
    "scenario_ids": r"(?:none|[1-9][0-9]{0,7}(?:,[1-9][0-9]{0,7})*)",
    "season_start_time": r"(?:none|[0-9]{4}(?:-[0-9]{2}){5})", "signature": r"[a-f0-9]{64}",
}


class MuliuScriptCatalogError(RuntimeError):
    """Raised when the human-readable execution catalog is unavailable."""



def template_variable_name(template_argument: str) -> str | None:
    """Return ``name`` for a ``{name}`` argument template, else None."""
    match = _VARIABLE_TEMPLATE_PATTERN.fullmatch(template_argument)
    return match.group(1) if match else None


class MuliuCallContractError(MuliuPlanError):
    """Raised when a plan is outside the catalog's explicitly registered calls."""


@dataclass(frozen=True)
class MuliuCallContract:
    """One exact path-and-arguments template registered for robot execution."""

    name: str
    path: str
    args: tuple[str, ...]
    variable_patterns: dict[str, re.Pattern[str]]
    runner: str
    risk: str
    # Gateway/Worker-only routing metadata. It is intentionally not emitted to
    # the GS-1 argv manifest because it must never become a script argument.
    route_scopes: frozenset[str] = frozenset()
    # Non-empty: executed by a Worker-side backend (e.g. the UI-automation API), not by Muliu / GS-1.
    backend: str = ""
    # 可重复参数对（如 ``["--table", "{table}"]``）：模板中该段可以被匹配 1..N 次，
    # 用于「同一次调用改多张表」。``repeat`` 必须是 ``args`` 中一段连续子序列。
    repeat: tuple[str, ...] = ()

    def allows_scoped_write(self) -> bool:
        """The sole scoped write exception is the fixed overseas center, never a server variable."""
        if (self.path != "/home/serverGeneralScript/starttime" or self.runner != "bash" or self.backend
                or self.repeat or self.risk != "write" or self.route_scopes != {"overseas"}):
            return False
        if self.args in {("4",), ("4", "ctime", "--backup", "yes")}:
            return not self.variable_patterns
        return (self.args == ("4", "{timestamp}", "--backup", "yes")
                and {k: v.pattern for k, v in self.variable_patterns.items()} == {"timestamp": "[0-9]{9,12}"})

    def is_forced_overseas_devgvg(self) -> bool:
        return (
            self.path in {"/home/serverGeneralScript/shutdown", "/home/serverGeneralScript/start"}
            and self.args == ("devgvg",)
            and not self.variable_patterns
            and self.runner == "bash"
            and self.backend == BACKEND_MULIU
            and self.risk == "write"
            and self.route_scopes == {"overseas"}
        )

    def is_overseas_season(self) -> bool:
        if (self.path != GMT_SEASON_PATH or self.backend != BACKEND_GMT_SEASON
                or self.runner != "bash" or self.route_scopes != {"overseas"}
                or _SEASON_CONTRACTS.get(self.name) != (self.risk, self.args, self.repeat)):
            return False
        expected = {name: _SEASON_VARIABLES[name] for name in self._variable_names(self.args)}
        if self.args[0] == PREVIEW_MATCH:
            expected["scenario_id"] = rf"(?:auto|{expected['scenario_id']})"
        return {key: value.pattern for key, value in self.variable_patterns.items()} == expected

    def _repeat_layout(self) -> tuple[tuple[str, ...], tuple[str, ...], int] | None:
        width = len(self.repeat)
        starts = [
            index for index in range(len(self.args) - width + 1)
            if self.args[index:index + width] == self.repeat
        ]
        if not starts:
            return None
        start = starts[0]
        # 保留首段前后的模板。模板中出现的段数也是中间展开段数的下限。
        return self.args[:start], self.args[start + width:], len(starts)

    def compile_args(self, params: object) -> list[str]:
        """Bind exactly the named slots in argv order; regexes are checked after time conversion."""
        if not isinstance(params, dict):
            raise MuliuCallContractError("合同 {} 的 params 必须是 JSON 对象".format(self.name))
        if self.name == "preview-overseas-season-match" and self.is_overseas_season():
            hosts = params.get("next_server_id")
            scenarios = params.get("scenario_id", "auto")
            if scenarios == "auto":
                scenarios = ["auto"]
            if isinstance(hosts, list) and isinstance(scenarios, list) and len(scenarios) == 1:
                params = {**params, "scenario_id": scenarios * len(hosts)}
        head, tail, minimum_repeats = self._named_layout()
        fixed_names = self._variable_names(head + tail)
        repeat_names = self._variable_names(self.repeat)
        names = set(fixed_names) | set(repeat_names)
        missing = names - params.keys()
        extra = params.keys() - names
        if missing or extra:
            raise MuliuCallContractError(
                "合同 {} 的 params 键不匹配（缺少：{}；多余：{}）".format(
                    self.name, ", ".join(sorted(missing)) or "无",
                    ", ".join(sorted(map(str, extra))) or "无",
                )
            )

        repeat_count = 0
        for name in repeat_names:
            values = params[name]
            if not isinstance(values, list) or not values:
                raise MuliuCallContractError("params.{} 必须是非空数组".format(name))
            if repeat_count and len(values) != repeat_count:
                raise MuliuCallContractError("repeat 段的 params 数组必须等长")
            repeat_count = len(values)
        if repeat_count < minimum_repeats:
            raise MuliuCallContractError("合同 {} 的 repeat 段至少需要 {} 组".format(self.name, minimum_repeats))
        if len(head) + repeat_count * len(self.repeat) + len(tail) > 32:
            raise MuliuCallContractError("合同 {} 编译后的 args 最多允许 32 项".format(self.name))

        fixed = {name: self._stringify_param(params[name], name) for name in fixed_names}
        args = self._bind_segment(head, fixed)
        for index in range(repeat_count):
            bindings = {
                name: self._stringify_param(params[name][index], "{}[{}]".format(name, index))
                for name in repeat_names
            }
            args.extend(self._bind_segment(self.repeat, bindings))
        args.extend(self._bind_segment(tail, fixed))
        return args

    def extract_params(self, step: MuliuStep) -> dict[str, str | list[str]]:
        """Recover canonical string bindings only when they reproduce the matched argv exactly."""
        if not self.matches(step):
            raise MuliuCallContractError("步骤与合同 {} 不匹配".format(self.name))
        head, tail, _ = self._named_layout()
        end = len(step.args) - len(tail)
        params: dict[str, str | list[str]] = dict(
            self._extract_segment(head + tail, step.args[:len(head)] + step.args[end:])
        )
        if self.repeat:
            width = len(self.repeat)
            repeated: dict[str, list[str]] = {name: [] for name in self._variable_names(self.repeat)}
            for start in range(len(head), end, width):
                for name, value in self._extract_segment(self.repeat, step.args[start:start + width]).items():
                    repeated[name].append(value)
            params.update(repeated)
        if self.compile_args(params) != step.args:
            raise MuliuCallContractError("合同 {} 的位置参数无法无损还原".format(self.name))
        return params

    def _named_layout(self) -> tuple[tuple[str, ...], tuple[str, ...], int]:
        if not self.repeat:
            return self.args, (), 0
        layout = self._repeat_layout()
        if layout is None:
            raise MuliuCallContractError("合同 {} 没有有效的 repeat 段".format(self.name))
        head, tail, _ = layout
        repeat_names = set(self._variable_names(self.repeat))
        if not repeat_names or repeat_names.intersection(self._variable_names(head + tail)):
            raise MuliuCallContractError("合同 {} 的 repeat 段需要独立的命名变量".format(self.name))
        return layout

    @staticmethod
    def _variable_names(template: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            name for token in template if (name := template_variable_name(token)) is not None
        ))

    @staticmethod
    def _stringify_param(value: object, name: str) -> str:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise MuliuCallContractError("params.{} 必须是字符串或数字".format(name))
        if isinstance(value, float) and not math.isfinite(value):
            raise MuliuCallContractError("params.{} 必须是有限数字".format(name))
        try:
            text = str(value)
        except ValueError as exc:
            raise MuliuCallContractError("params.{} 不能超过 1024 个字符".format(name)) from exc
        if not text.strip():
            raise MuliuCallContractError("params.{} 不能为空或纯空白".format(name))
        if len(text) > 1024:
            raise MuliuCallContractError("params.{} 不能超过 1024 个字符".format(name))
        return text

    @staticmethod
    def _bind_segment(template: tuple[str, ...], bindings: dict[str, str]) -> list[str]:
        return [bindings[name] if (name := template_variable_name(token)) is not None else token for token in template]

    def _extract_segment(self, template: tuple[str, ...], args: list[str]) -> dict[str, str]:
        bindings: dict[str, str] = {}
        for token, value in zip(template, args):
            name = template_variable_name(token)
            if name is not None and bindings.setdefault(name, value) != value:
                raise MuliuCallContractError("合同 {} 的变量 {} 在同一绑定中值不一致".format(self.name, name))
        return bindings

    def _matches_repeating(self, step: MuliuStep) -> bool:
        """Match a template containing a repeatable segment (``--table a --table b``)."""
        layout = self._repeat_layout()
        if layout is None:
            return False
        head, tail, occurrences = layout
        pattern = self.repeat
        width = len(pattern)
        minimum = len(head) + width * occurrences + len(tail)
        if len(step.args) < minimum:
            return False
        if not self._match_segment(step.args[:len(head)], head):
            return False
        remaining = len(step.args) - len(head) - len(tail)
        if remaining < width * occurrences or remaining % width != 0:
            return False
        middle = step.args[len(head):len(head) + remaining]
        for offset in range(0, remaining, width):
            if not self._match_segment(middle[offset:offset + width], pattern):
                return False
        if tail and not self._match_segment(step.args[-len(tail):], tail):
            return False
        return True

    def _match_segment(self, actual: Any, template: Any) -> bool:
        if len(actual) != len(template):
            return False
        for actual_argument, template_argument in zip(actual, template):
            variable_match = _VARIABLE_TEMPLATE_PATTERN.fullmatch(template_argument)
            if variable_match is None:
                if actual_argument != template_argument:
                    return False
                continue
            if self.variable_patterns[variable_match.group(1)].fullmatch(actual_argument) is None:
                return False
        return True

    def matches(self, step: MuliuStep) -> bool:
        if step.path != self.path:
            return False
        if self.repeat:
            return self._matches_repeating(step)
        if len(step.args) != len(self.args):
            return False

        for actual_argument, template_argument in zip(step.args, self.args):
            variable_match = _VARIABLE_TEMPLATE_PATTERN.fullmatch(template_argument)
            if variable_match is None:
                if actual_argument != template_argument:
                    return False
                continue

            variable_name = variable_match.group(1)
            if self.variable_patterns[variable_name].fullmatch(actual_argument) is None:
                return False
        return True


@dataclass(frozen=True)
class MuliuRunnerManifest:
    """A catalog-derived candidate deployment artifact.

    It records the catalog's exact path, argv template, runner, and risk metadata
    without credentials. The repository runtime does not consume this artifact,
    and it is not evidence that a GS-1 dispatcher has deployed or reads it.
    """

    contracts: tuple[MuliuCallContract, ...]

    def runner_for(self, path: str) -> tuple[str, ...]:
        runners = {contract.runner for contract in self.contracts if contract.path == path}
        if not runners:
            raise MuliuCallContractError("脚本路径未在 runner manifest 中登记：{}".format(path))
        if len(runners) != 1:
            raise MuliuCallContractError("同一路径不能登记不同 runner：{}".format(path))
        return (next(iter(runners)),)

    def for_region(self, region: str) -> "MuliuRunnerManifest":
        """Filter before deployment since the dispatcher receives only path and argv."""
        if region not in {"cn", "overseas"}:
            raise MuliuCallContractError("未知 manifest 地区")
        selected = []
        for contract in self.contracts:
            if contract.route_scopes and region not in contract.route_scopes:
                continue
            if contract.path == GVG_TOPOLOGY_PATH:
                pattern = contract.variable_patterns["scope"]
                routes = {spec[0] for name, spec in GVG_SCOPES.items() if pattern.fullmatch(name)}
                if routes != {region}:
                    continue
            selected.append(contract)
        return MuliuRunnerManifest(tuple(selected))

    def as_jsonable(self) -> dict[str, object]:
        return {
            "version": 1,
            "contracts": [
                {
                    "name": contract.name,
                    "path": contract.path,
                    "args": list(contract.args),
                    "variables": {
                        name: pattern.pattern
                        for name, pattern in sorted(contract.variable_patterns.items())
                    },
                    "runner": [contract.runner],
                    "risk": contract.risk,
                }
                for contract in self.contracts
            ],
        }


@dataclass(frozen=True)
class MuliuCallContracts:
    """The machine-checkable part of the human-readable script catalog."""

    max_plan_steps: int
    contracts: tuple[MuliuCallContract, ...]

    def contract_by_name(self, contract_name: object) -> MuliuCallContract:
        if isinstance(contract_name, str):
            for contract in self.contracts:
                if contract.name == contract_name:
                    return contract
        raise MuliuCallContractError("未知调用合同：{!r}".format(contract_name))

    def compile_step(self, contract_name: object, params: object, description: object) -> dict[str, object]:
        """Compile model input to the existing parse_plan wire format."""
        contract = self.contract_by_name(contract_name)
        args = contract.compile_args(params)
        candidate = MuliuStep(contract.path, args, description)
        if not contract.matches(candidate):
            # Natural-language time values are intentionally converted by the
            # planner before the final contract validation. Keep this narrow
            # deferment limited to the three registered time variables.
            deferred_time_names = {"timestamp", "season_start_time", "duration"}
            mismatches = []
            templates = contract.args
            if contract.repeat:
                layout = contract._repeat_layout()
                if layout is not None:
                    head, tail, _ = layout
                    count = (len(args) - len(head) - len(tail)) // len(contract.repeat)
                    templates = head + contract.repeat * count + tail
            for template, actual in zip(templates, args):
                name = template_variable_name(template)
                if name is not None and contract.variable_patterns[name].fullmatch(actual) is None:
                    mismatches.append(name)
            if mismatches and set(mismatches).issubset(deferred_time_names):
                return {"path": contract.path, "args": args, "description": description}
            if any(other is not contract and other.matches(candidate) for other in self.contracts):
                return {"path": contract.path, "args": args, "description": description}
            raise MuliuCallContractError(
                "步骤不符合任何已登记调用合同：合同 {} 的参数不符合已登记正则或固定模板".format(contract.name)
            )
        return {"path": contract.path, "args": args, "description": description}

    def match_contract_name(self, step: MuliuStep, step_number: int = 1) -> str:
        return self._matching_contract(step, step_number).name

    def extract_named_step(self, step: MuliuStep, step_number: int = 1) -> dict[str, object]:
        contract = self._matching_contract(step, step_number)
        return {"contract": contract.name, "params": contract.extract_params(step), "description": step.description}

    def validate(self, plan: MuliuPlan) -> None:
        if not plan.steps:
            return
        if len(plan.steps) > self.max_plan_steps:
            raise MuliuCallContractError(
                "当前执行资料最多允许 {} 个已登记步骤".format(self.max_plan_steps)
            )

        matched_contracts: list[MuliuCallContract] = []
        for step_number, step in enumerate(plan.steps, start=1):
            matching_contracts = [contract for contract in self.contracts if contract.matches(step)]
            if len(matching_contracts) == 1:
                matched_contracts.append(matching_contracts[0])
                continue
            if len(matching_contracts) > 1:
                raise MuliuCallContractError(
                    "步骤 {} 无法唯一匹配调用合同".format(step_number)
                )
            raise MuliuCallContractError(
                "步骤 {} 不符合任何已登记调用合同：脚本路径和参数必须完全匹配执行资料中的模板"
                .format(step_number)
            )

        self._validate_contract_semantics(matched_contracts, plan.steps)
        if any(step.path == GMT_SEASON_PATH or c.backend == BACKEND_GMT_SEASON for step, c in zip(plan.steps, matched_contracts)):
            if len(plan.steps) != 1 or plan.route_scope != "overseas" or not matched_contracts[0].is_overseas_season():
                raise MuliuCallContractError("GMT 战区赛季操作必须单步指定海外路由，并使用专用合同。")
            try:
                SeasonRequest.from_args(plan.steps[0].args)
            except GmtError as exc:
                raise MuliuCallContractError(str(exc)) from exc
        for step, contract in zip(plan.steps, matched_contracts):
            if step.path == "/home/serverGeneralScript/starttime" and step.args[:1] == ["4"]:
                if plan.route_scope != "overseas" or len(plan.steps) != 1 or not contract.allows_scoped_write():
                    raise MuliuCallContractError("starttime 4 必须单步显式指定海外路由，国服 Weekly GVG 使用 2022")
        if any(contract.is_forced_overseas_devgvg() for contract in matched_contracts):
            if plan.route_scope != "overseas" or not all(contract.is_forced_overseas_devgvg() for contract in matched_contracts):
                raise MuliuCallContractError("强制海外 DEV GVG 仅允许海外固定 shutdown/start 合同")
            names = tuple(contract.name for contract in matched_contracts)
            if names not in {
                ("shutdown-overseas-devgvg",), ("start-overseas-devgvg",),
                ("shutdown-overseas-devgvg", "start-overseas-devgvg"),
            }:
                raise MuliuCallContractError("强制海外 DEV GVG 只允许单步或先 shutdown 后 start")
        try:
            is_topology = validate_topology_steps(plan)
        except MuliuPlanError as exc:
            raise MuliuCallContractError(str(exc)) from exc
        if plan.route_scope is None:
            if any(contract.route_scopes for contract in matched_contracts):
                raise MuliuCallContractError("该已登记范围调用必须声明 cn 或 overseas 路由范围")
            return
        if (len(matched_contracts) != 1 and not is_topology
                and not all(contract.is_forced_overseas_devgvg() for contract in matched_contracts)) or not self.permits_route_scope(plan, plan.route_scope):
            raise MuliuCallContractError("计划声明的范围路由未由已登记只读调用合同允许，也不符合海外中心专用合同")

    @staticmethod
    def _validate_contract_semantics(
        matched_contracts: list[MuliuCallContract],
        steps: list[MuliuStep],
    ) -> None:
        """Validate constraints that shape matching cannot express."""
        if len(matched_contracts) > 1 and any(c.backend == BACKEND_GMT_TAB for c in matched_contracts):
            if any(c.backend == BACKEND_GMT_TAB and c.name != "query-gmt-server-tab"
                   for c in matched_contracts):
                raise MuliuCallContractError("GMT 页签修改必须单独发起")
            if any(c.risk != "read" for c in matched_contracts):
                raise MuliuCallContractError("GMT 页签查询仅可与只读查询同单")
        for contract, step in zip(matched_contracts, steps):
            if contract.name != "merge-single-source-two-targets":
                continue
            source, first_target, second_target = step.args[:3]
            if len({source, first_target, second_target}) != 3:
                raise MuliuCallContractError("双目标合服的来源服与两个目标服必须互不相同")

    def is_read_only(self, plan: MuliuPlan) -> bool:
        """True only when every step matches exactly one ``risk=read`` contract."""
        if not plan.steps:
            return False
        for step in plan.steps:
            matching = [contract for contract in self.contracts if contract.matches(step)]
            if len(matching) != 1 or matching[0].risk != "read":
                return False
        return True

    def backend_for(self, step: MuliuStep) -> str:
        """Backend of the single contract matching ``step`` ("" for Muliu / unmatched)."""
        matching = [contract for contract in self.contracts if contract.matches(step)]
        return matching[0].backend if len(matching) == 1 else ""

    def runner_manifest(self) -> MuliuRunnerManifest:
        runners_by_path: dict[str, str] = {}
        for contract in self.contracts:
            existing = runners_by_path.setdefault(contract.path, contract.runner)
            if existing != contract.runner:
                raise MuliuCallContractError(
                    "同一路径不能登记不同 runner：{}".format(contract.path)
                )
        return MuliuRunnerManifest(contracts=tuple(
            contract for contract in self.contracts
            if not contract.backend or contract.is_forced_overseas_devgvg()
        ))

    def extract_server_ids(self, plan: MuliuPlan) -> tuple[str, ...]:
        """Extract only contract-declared target-server values from an exact plan.

        This deliberately ignores free-form descriptions and ordinary numeric
        arguments such as scenario, season, account, user id, or threshold value.
        Any call shape that does not declare a target server is not routable unless
        a matching read-only contract explicitly permits its closed range route.
        """
        server_ids: list[str] = []
        for step_number, step in enumerate(plan.steps, start=1):
            contract = self._matching_contract(step, step_number)
            step_server_ids = self._contract_server_ids(contract, step)
            if not step_server_ids or any(not server_id for server_id in step_server_ids):
                raise MuliuCallContractError(
                    "步骤 {} 的调用合同未声明有效目标服号，不能选择 Worker 路由".format(step_number)
                )
            server_ids.extend(step_server_ids)
        return tuple(server_ids)

    def uses_ordinary_server_routing(self, plan: MuliuPlan) -> bool:
        """Exclude all dedicated backends and range contracts, even in mixed plans."""
        for index, step in enumerate(plan.steps, 1):
            contract = self._matching_contract(step, index)
            if contract.backend not in {"", BACKEND_MULIU} or contract.route_scopes or step.path == GVG_TOPOLOGY_PATH:
                return False
        return bool(plan.steps)

    def permits_route_scope(self, plan: MuliuPlan, route_scope: str) -> bool:
        """Return whether every exact plan step allows this closed range route."""
        if route_scope not in {"cn", "overseas"}:
            return False
        if not plan.steps:
            return False
        return all(
            route_scope in contract.route_scopes and (
                contract.risk == "read" or contract.allows_scoped_write() or contract.is_forced_overseas_devgvg()
                or (len(plan.steps) == 1 and contract.is_overseas_season())
            )
            for step_number, step in enumerate(plan.steps, start=1)
            for contract in (self._matching_contract(step, step_number),)
        )

    def _matching_contract(self, step: MuliuStep, step_number: int) -> MuliuCallContract:
        matching_contracts = [contract for contract in self.contracts if contract.matches(step)]
        if len(matching_contracts) != 1:
            raise MuliuCallContractError(
                "步骤 {} 无法唯一匹配调用合同，不能选择 Worker 路由".format(step_number)
            )
        return matching_contracts[0]

    @staticmethod
    def _contract_server_ids(contract: MuliuCallContract, step: MuliuStep) -> list[str]:
        step_server_ids: list[str] = []
        for actual_argument, template_argument in zip(step.args, contract.args):
            variable_match = _VARIABLE_TEMPLATE_PATTERN.fullmatch(template_argument)
            if variable_match is None:
                continue
            variable_name = variable_match.group(1)
            if (
                variable_name == "server_id"
                or variable_name.startswith("server_id_")
                or variable_name.endswith("_server_id")
            ):
                step_server_ids.append(actual_argument)
            elif variable_name == "server_ids":
                step_server_ids.extend(server_id.strip() for server_id in actual_argument.split(","))
        return step_server_ids


class MuliuScriptCatalog:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._content: str | None = None

    @classmethod
    def from_text(cls, content: str) -> "MuliuScriptCatalog":
        """Construct an in-memory catalog for deterministic artifact generation."""
        catalog = cls("<generated-catalog>")
        catalog._content = _require_catalog_content(content, "内存 Muliu 脚本资料")
        return catalog

    def read(self) -> str:
        if self._content is not None:
            return self._content
        try:
            content = self._path.read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise MuliuScriptCatalogError("找不到 Muliu 脚本资料文件：{}".format(self._path)) from exc
        return _require_catalog_content(content, "Muliu 脚本资料文件：{}".format(self._path))

    def read_call_contracts(self) -> MuliuCallContracts:
        return parse_call_contracts(self.read())

    def read_runner_manifest(self) -> MuliuRunnerManifest:
        return self.read_call_contracts().runner_manifest()

    def write_runner_manifest(self, output_path: str | Path) -> Path:
        """Write a catalog-derived candidate manifest for deployment review."""
        manifest_path = Path(output_path)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(
                self.read_runner_manifest().as_jsonable(),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return manifest_path

    def read_capability_context(self) -> str:
        """Return a small, current registry snapshot safe to show the knowledge AI.

        Script documents explain behavior and risk, but their historical wording is
        not allowed to override this generated snapshot when deciding whether the
        bot currently exposes a call.
        """
        contracts = self.read_call_contracts()
        lines = ["当前机器人可执行能力注册表（唯一权威）："]
        for contract in contracts.contracts:
            args = ", ".join(contract.args) if contract.args else "（无参数）"
            lines.append(
                "- {}：{} args=[{}]；风险={}".format(
                    contract.name,
                    contract.path,
                    args,
                    contract.risk,
                )
            )
        return "\n".join(lines)


def _require_catalog_content(content: str, label: str) -> str:
    normalized = content.strip()
    if not normalized:
        raise MuliuScriptCatalogError("{}为空".format(label))
    return normalized


def parse_call_contracts(catalog_text: str) -> MuliuCallContracts:
    """Extract the compact contract block embedded in the readable Markdown catalog.

    Keeping templates, runner, and risk beside their human explanations prevents
    drift: a newly documented execution mode is not usable until its exact
    machine-checkable shape passes this parser.
    """
    matches = list(_CONTRACT_BLOCK_PATTERN.finditer(catalog_text))
    if len(matches) != 1:
        raise MuliuCallContractError(
            "Muliu 执行资料必须且只能包含一个 MULIU_CALL_CONTRACTS 调用合同块"
        )

    try:
        raw_contract_set = json.loads(matches[0].group(1))
    except json.JSONDecodeError as exc:
        raise MuliuCallContractError("Muliu 调用合同不是合法 JSON") from exc

    if not isinstance(raw_contract_set, dict):
        raise MuliuCallContractError("Muliu 调用合同根对象必须是 JSON 对象")
    _reject_unknown_fields(raw_contract_set, {"max_plan_steps", "contracts"}, "Muliu 调用合同")

    max_plan_steps = raw_contract_set.get("max_plan_steps")
    if isinstance(max_plan_steps, bool) or not isinstance(max_plan_steps, int) or max_plan_steps < 1:
        raise MuliuCallContractError("Muliu 调用合同的 max_plan_steps 必须是正整数")

    raw_contracts = raw_contract_set.get("contracts")
    if not isinstance(raw_contracts, list) or not raw_contracts:
        raise MuliuCallContractError("Muliu 调用合同的 contracts 必须是非空数组")

    contracts = tuple(_parse_contract(raw_contract, index) for index, raw_contract in enumerate(raw_contracts, start=1))
    names = [contract.name for contract in contracts]
    if len(names) != len(set(names)):
        raise MuliuCallContractError("Muliu 调用合同不能有重名模式")
    parsed_contracts = MuliuCallContracts(max_plan_steps=max_plan_steps, contracts=contracts)
    # Force the same-path runner consistency check while reporting catalog errors at load time.
    parsed_contracts.runner_manifest()
    return parsed_contracts


def _parse_contract(raw_contract: object, index: int) -> MuliuCallContract:
    label = "Muliu 调用合同 contracts[{}]".format(index)
    if not isinstance(raw_contract, dict):
        raise MuliuCallContractError("{} 必须是 JSON 对象".format(label))
    _reject_unknown_fields(
        raw_contract,
        {"name", "path", "args", "variables", "runner", "risk", "route_scopes", "backend", "repeat"},
        label,
    )

    name = _require_non_empty_string(raw_contract.get("name"), "{}.name".format(label))
    path = _require_non_empty_string(raw_contract.get("path"), "{}.path".format(label))
    if not path.startswith("/"):
        raise MuliuCallContractError("{}.path 必须是绝对路径".format(label))
    runner = _require_non_empty_string(raw_contract.get("runner"), "{}.runner".format(label))
    if runner not in _RUNNER_VALUES:
        raise MuliuCallContractError(
            "{}.runner 必须是以下值之一：{}".format(label, ", ".join(sorted(_RUNNER_VALUES)))
        )
    risk = _require_non_empty_string(raw_contract.get("risk"), "{}.risk".format(label))
    if risk not in _RISK_VALUES:
        raise MuliuCallContractError(
            "{}.risk 必须是以下值之一：{}".format(label, ", ".join(sorted(_RISK_VALUES)))
        )
    route_scopes = _parse_route_scopes(raw_contract.get("route_scopes"), label)
    backend = raw_contract.get("backend", "")
    if backend and backend not in _BACKEND_VALUES:
        raise MuliuCallContractError("{}.backend 必须是以下值之一：{}".format(label, ", ".join(sorted(_BACKEND_VALUES))))

    raw_args = raw_contract.get("args")
    if not isinstance(raw_args, list):
        raise MuliuCallContractError("{}.args 必须是数组".format(label))
    args = tuple(_require_non_empty_string(value, "{}.args[{}]".format(label, position)) for position, value in enumerate(raw_args, start=1))

    raw_variables = raw_contract.get("variables")
    if not isinstance(raw_variables, dict):
        raise MuliuCallContractError("{}.variables 必须是 JSON 对象".format(label))
    variable_patterns: dict[str, re.Pattern[str]] = {}
    for variable_name, raw_pattern in raw_variables.items():
        if not isinstance(variable_name, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable_name) is None:
            raise MuliuCallContractError("{}.variables 的变量名不合法".format(label))
        pattern = _require_non_empty_string(raw_pattern, "{}.variables.{}".format(label, variable_name))
        try:
            variable_patterns[variable_name] = re.compile(pattern)
        except re.error as exc:
            raise MuliuCallContractError(
                "{}.variables.{} 不是合法正则".format(label, variable_name)
            ) from exc

    raw_repeat = raw_contract.get("repeat") or []
    if not isinstance(raw_repeat, list):
        raise MuliuCallContractError("{}.repeat 必须是数组".format(label))
    repeat = tuple(
        _require_non_empty_string(value, "{}.repeat[{}]".format(label, position))
        for position, value in enumerate(raw_repeat, start=1)
    )
    if repeat:
        if len(repeat) >= len(args):
            raise MuliuCallContractError("{}.repeat 必须比 args 短".format(label))
        if not any(tuple(args[i:i + len(repeat)]) == repeat for i in range(len(args) - len(repeat) + 1)):
            raise MuliuCallContractError("{}.repeat 必须是 args 中的一段连续子序列".format(label))

    for argument in args:
        variable_match = _VARIABLE_TEMPLATE_PATTERN.fullmatch(argument)
        if variable_match is not None and variable_match.group(1) not in variable_patterns:
            raise MuliuCallContractError(
                "{}.args 中的变量 {} 没有对应正则".format(label, argument)
            )
    contract = MuliuCallContract(
        name=name,
        path=path,
        args=args,
        variable_patterns=variable_patterns,
        runner=runner,
        risk=risk,
        route_scopes=route_scopes,
        backend=backend,
        repeat=repeat,
    )
    if backend == BACKEND_GMT_SEASON or path == GMT_SEASON_PATH or name in _SEASON_CONTRACTS:
        if not contract.is_overseas_season():
            raise MuliuCallContractError("{}.backend 必须使用海外 GMT 赛季专用合同".format(label))
    elif route_scopes and risk != "read" and not (
        contract.allows_scoped_write() or contract.is_forced_overseas_devgvg()
    ):
        raise MuliuCallContractError(
            "{}.route_scopes 仅允许用于 read 合同、海外固定 starttime 4 或海外固定 DEV GVG 直启停".format(label)
        )
    return contract


def _parse_route_scopes(raw_route_scopes: object, label: str) -> frozenset[str]:
    if raw_route_scopes is None:
        return frozenset()
    if not isinstance(raw_route_scopes, list) or not raw_route_scopes:
        raise MuliuCallContractError("{}.route_scopes 必须是非空数组".format(label))
    if any(not isinstance(region, str) or region not in {"cn", "overseas"} for region in raw_route_scopes):
        raise MuliuCallContractError("{}.route_scopes 只能包含 cn 或 overseas".format(label))
    if len(raw_route_scopes) != len(set(raw_route_scopes)):
        raise MuliuCallContractError("{}.route_scopes 不能重复".format(label))
    return frozenset(raw_route_scopes)


def _require_non_empty_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise MuliuCallContractError("{} 必须是非空字符串".format(label))
    return value


def _reject_unknown_fields(value: dict[str, object], allowed_fields: set[str], label: str) -> None:
    unexpected_fields = set(value) - allowed_fields
    if unexpected_fields:
        raise MuliuCallContractError(
            "{} 包含不允许的字段：{}".format(label, ", ".join(sorted(unexpected_fields)))
        )
