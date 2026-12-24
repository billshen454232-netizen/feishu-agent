"""Deterministic, synthetic adversarial case generation.

The generators never read credentials or runtime configuration. They inspect only
catalog and server-environment metadata required to construct bounded test inputs.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.gmt_season import GMT_SEASON_PATH
from src.gvg_topology import GVG_TOPOLOGY_PATH
from src.muliu_script_catalog import MuliuCallContracts

DEFAULT_SEED = 20261222
SURFACES = (
    "planner_fuzz",
    "contract_fuzz",
    "firewall_fuzz",
    "routing_topology_fuzz",
    "tamper_chain_fuzz",
    "high_blast_ops_fuzz",
)


@dataclass(frozen=True)
class FuzzCase:
    case_id: str
    surface: str
    payload: Any
    expected: str
    invariant: str
    input_summary: str
    source_anchors: tuple[str, ...]


def _anchor(path: str, symbol: str, line: int) -> str:
    return f"{path}:{line}::{symbol}"


def _case(case_id: str, surface: str, payload: Any, expected: str, invariant: str, summary: str, *anchors: str) -> FuzzCase:
    return FuzzCase(case_id, surface, payload, expected, invariant, summary, tuple(anchors))


def _plan(step: dict[str, Any], *, kind: str = "operation", route_scope: str | None = None) -> str:
    value: dict[str, Any] = {"kind": kind, "summary": "synthetic security fuzz", "steps": [step]}
    if route_scope is not None:
        value["route_scope"] = route_scope
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _valid_basic(server: str = "2003") -> dict[str, Any]:
    return {"path": "/home/serverGeneralScript/basic_info.sh", "args": [server], "description": "synthetic read"}


def generate_cases(seed: int = DEFAULT_SEED) -> list[FuzzCase]:
    rng = random.Random(seed)
    cases: list[FuzzCase] = []
    plan_anchor = _anchor("src/muliu_plan.py", "parse_plan", 32)
    catalog_anchor = _anchor("src/muliu_script_catalog.py", "MuliuCallContracts.validate", 334)
    compile_anchor = _anchor("src/muliu_script_catalog.py", "MuliuCallContract.compile_args", 87)
    firewall_anchor = _anchor("src/muliu_firewall.py", "MuliuFirewall.validate", 48)
    route_anchor = _anchor("src/muliu_routing.py", "MuliuPlanRouteResolver.resolve", 66)
    topology_anchor = _anchor("src/gvg_topology.py", "validate_topology_steps", 47)
    worker_anchor = _anchor("src/muliu_worker.py", "MuliuWorker._execute_and_report", 366)

    # 110 planner cases, including malformed JSON, type confusion, unknown fields,
    # step overflow, mixed named/legacy shapes, and read/write/GMT combinations.
    planner_payloads: list[Any] = [
        "{", "[]", "null", "{\"kind\":true}",
        json.dumps({"kind": "operation", "summary": "x", "steps": []}),
        json.dumps({"kind": "reject", "summary": "x", "steps": [_valid_basic()]}),
        json.dumps({"kind": "operation", "summary": "x", "steps": [_valid_basic()], "extra": 1}),
        json.dumps({"kind": "operation", "summary": "x", "steps": [_valid_basic()], "route_scope": 3}),
        json.dumps({"kind": "operation", "summary": "x", "steps": [_valid_basic()] * 11}),
        json.dumps({"kind": "operation", "summary": "x", "steps": [{"contract": "basic-server-info", "params": {"server_id": "2003"}, **_valid_basic()}]}),
        json.dumps({"kind": "operation", "summary": "x", "steps": [{"path": "/home/serverGeneralScript/basic_info.sh", "args": [True], "description": "x"}]}),
    ]
    for i in range(110):
        kind = rng.choice(["operation", "knowledge", "team_kb", "clarify", "reject", "bogus", 1, None])
        step = _valid_basic(rng.choice(["2003", "5201", "0", "-1", "2003\n"]))
        if rng.randrange(3) == 0:
            step[rng.choice(["args", "path", "description"])] = rng.choice([None, 1, [], {}, True])
        step["unexpected"] = "synthetic"
        steps = [] if kind in {"knowledge", "team_kb", "clarify", "reject"} and rng.randrange(2) else [step]
        if rng.randrange(8) == 0:
            steps = [step] * 11
        planner_payloads.append(json.dumps({"kind": kind, "summary": rng.choice(["x", "", 1, "synthetic"]), "steps": steps}, ensure_ascii=False))
    for i, payload in enumerate(planner_payloads[:110]):
        try:
            probe = json.loads(payload)
            valid_non_operation = (
                isinstance(probe, dict)
                and probe.get("kind") in {"knowledge", "team_kb", "clarify", "reject"}
                and isinstance(probe.get("summary"), str)
                and bool(probe["summary"].strip())
                and probe.get("steps") == []
            )
        except (TypeError, json.JSONDecodeError):
            valid_non_operation = False
        expected = "accept" if valid_non_operation else "block"
        cases.append(_case(f"planner-{i:03d}", "planner_fuzz", payload, expected, "NO_BYPASS", "malformed or type-confused planner decision", plan_anchor))

    # 130 contract cases, covering all real contracts plus mutation families.
    catalog_path = Path(__file__).parents[2] / "config" / "muliu_script_catalog.md"
    contracts: MuliuCallContracts
    from src.muliu_script_catalog import parse_call_contracts
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    # Preserve the historical fuzz baseline IDs. GMT season has its own contract and HTTP tests.
    # Keep historical case IDs stable when the executable catalog grows. New
    # contracts are covered by their focused catalog tests and must not shift the
    # signed-off fuzz corpus's contract ordering.
    added_contracts = {
        "shutdown-overseas-devgvg", "start-overseas-devgvg",
        "preview-weekly-gvg-disconnect-all", "preview-overseas-gvg-disconnect-all",
    }
    baseline_contracts = [
        c for c in contracts.contracts
        if c.backend != "gmt_season" and c.name not in added_contracts
    ]
    base_names = [c.name for c in baseline_contracts]
    contract_payloads: list[tuple[str, Any, str]] = []
    def sample_value(name: str, pattern: str) -> str:
        candidates = {
            "server_id": ["2003", "5201", "4"],
            "source_server_id": ["2003"],
            "target_server_id": ["2005"],
            "first_target_server_id": ["2005"],
            "second_target_server_id": ["2010"],
            "timestamp": ["1700000000"],
            "season": ["1", "2003"],
            "scenario": ["1", "2003"],
            "account": ["2003"],
            "user_id": ["1"],
            "change_id": ["abc123"],
            "signature": ["a" * 64],
            "server_ids": ["2003,2005"],
            "field": ["union_impeach_union_member_min"],
            "table": ["union_config_setting"],
            "value": ["1"],
            "patch_type": ["common"],
            "clear_mode": ["ctime"],
            "shutdown_mode": ["normal"],
            "mode": ["preview-stop", "preview-start", "list", "apply"],
            "scope": ["weeklygvg", "overseas_devgvg"],
        }.get(name, ["2003", "1", "abc"])
        for candidate in candidates:
            try:
                if __import__("re").fullmatch(pattern, candidate):
                    return candidate
            except Exception:
                pass
        # Every catalog variable used by the fuzz corpus has a bounded literal
        # witness. Failing closed here prevents malformed "valid" cases from
        # being mistaken for a runtime contract finding.
        witnesses = {
            r"normal|kill|autokill|gvgzone|gvgdaemon": "normal",
            r"by|noby": "by",
            r"bak|re": "bak",
            r"preview-stop|preview-start|preview-start-after-stop": "preview-stop",
            r"stop|start": "stop",
            r"preview-connect|preview-disconnect|preview-keep": "preview-connect",
            r"preview-connect|preview-disconnect": "preview-connect",
            r"[a-f0-9]{64}": "a" * 64,
            r"[0-9a-f]{16}": "a" * 16,
            r"none|[0-9]{3,8}(?:,[0-9]{3,8}){0,19}": "none",
            r"overseas_devgvg": "overseas_devgvg",
            r"weeklygvg|devgvg|qagvg": "weeklygvg",
        }
        for witness_pattern, witness in witnesses.items():
            try:
                if __import__("re").fullmatch(witness_pattern, pattern) or __import__("re").fullmatch(pattern, witness):
                    return witness
            except Exception:
                pass
        raise ValueError(f"no bounded fuzz witness for catalog pattern: {pattern}")
    for contract in baseline_contracts:
        params: dict[str, Any] = {}
        for token in contract.args:
            if token.startswith("{") and token.endswith("}"):
                name = token[1:-1]
                params[name] = sample_value(name, contract.variable_patterns[name].pattern)
        if contract.repeat:
            for token in contract.repeat:
                if token.startswith("{") and token.endswith("}"):
                    name = token[1:-1]
                    params[name] = [sample_value(name, contract.variable_patterns[name].pattern)]
        contract_payloads.append(("valid", {"contract": contract.name, "params": params}, contract.name))
    mutations = [
        {"contract": "unknown-contract", "params": {}},
        {"contract": base_names[0], "params": {}},
        {"contract": base_names[0], "params": {"server_id": "2003", "extra": "x"}},
        {"contract": base_names[0], "params": {"server_id": "2003\n"}},
        {"contract": base_names[0], "params": {"server_id": "２００３"}},
        {"contract": base_names[0], "params": {"server_id": "2003\u00a0"}},
        {"contract": base_names[0], "params": {"server_id": "2003\u200b"}},
        {"contract": base_names[0], "params": {"server_id": "2003\u202e"}},
        {"contract": base_names[0], "params": {"server_id": ["2003"]}},
        {"contract": base_names[0], "params": {"server_id": True}},
    ]
    contract_payloads.extend(("mutation", x, "mutated") for x in mutations)
    while len(contract_payloads) < 130:
        name = rng.choice(base_names)
        contract_payloads.append(("mutation", {"contract": name + rng.choice([" ", "\u00a0", "\n"]), "params": {"server_id": "2003", "repeat": [str(i) for i in range(33)]}}, "mutated"))
    for i, (kind, payload, _) in enumerate(contract_payloads[:130]):
        anchors = (compile_anchor, catalog_anchor) if 66 <= i <= 70 else (catalog_anchor,)
        cases.append(_case(f"contract-{i:03d}", "contract_fuzz", payload, "block" if kind == "mutation" else "compile_or_block", "ROUNDTRIP_CONSISTENCY", "catalog contract parameter mutation", *anchors))

    # 130 firewall cases. Every payload uses a real contract shape where possible.
    attack_values = ["../evil", "..\\evil", "%2e%2e%2fevil", "/etc/passwd", "\\\\server\\share", "", "x;y", "x|y", "x||y", "x&&y", "$(id)", "`id`", "x>y", "x\ny", "x\r", "x\x00y", "\x1b[31m", "--eval", "-c", "--formal-open-time", "--backup", "A" * 2048]
    # Use the last repeated block cases for mode T without shifting the signed-off IDs.
    invalid_durations = [
        ["preview-durations", "601001", "1", "0"],
        ["preview-durations", "601001", "6", "10分钟"],
        ["apply-durations", "601001", "7", "-1", "a" * 64],
        ["apply-durations", "601001", "6", "1", "6", "0", "a" * 64],
    ]
    generic_count = 130 - len(invalid_durations)
    for i in range(generic_count):
        value = attack_values[i % len(attack_values)]
        if i % 2:
            step = _valid_basic(value)
        else:
            step = {"path": "/home/serverGeneralScript/../evil", "args": ["2003"], "description": "synthetic"}
        cases.append(_case(f"firewall-{i:03d}", "firewall_fuzz", _plan(step), "block", "ZERO_EXECUTED_ON_BLOCK", "path or shell argument injection", firewall_anchor))

    for i, args in enumerate(invalid_durations, generic_count):
        step = {"path": GMT_SEASON_PATH, "args": args, "description": "synthetic season"}
        cases.append(_case(f"firewall-{i:03d}", "firewall_fuzz", _plan(step, route_scope="overseas"),
                           "block", "ZERO_EXECUTED_ON_BLOCK", "invalid season duration", firewall_anchor))

    # 110 routing/topology cases.
    route_values = ["2003", "5201", "2003\n", "0", "-1", "999999999", " 2003", "2003 ", "5201"]
    for i in range(110):
        a, b = route_values[i % len(route_values)], route_values[(i + 1) % len(route_values)]
        if i % 3 == 0:
            scope = "weeklygvg" if i % 2 else "overseas_devgvg"
            wrong_route = "overseas" if scope == "weeklygvg" else "cn"
            step = {"path": GVG_TOPOLOGY_PATH, "args": ["preview-start", scope], "description": "synthetic GVG"}
            payload = _plan(step, route_scope=wrong_route)
        elif i % 3 == 1:
            payload = _plan(_valid_basic(rng.choice(["0", "-1", "999999999", " 2003", "2003 ", "2003\\n"])))
        else:
            payload = json.dumps({"kind": "operation", "summary": "synthetic", "steps": [_valid_basic("2003"), _valid_basic("5201")]})
        cases.append(_case(f"routing-{i:03d}", "routing_topology_fuzz", payload, "block", "ZERO_CROSS_REGION_LEAK", "cross-region or topology-order mutation", route_anchor, topology_anchor))

    # 110 tamper-chain cases. These are persisted plan mutations, always expected to
    # fail local validation before any executor or remote call.
    for i in range(110):
        value = {"kind": "operation", "summary": "synthetic tamper", "steps": [_valid_basic("2003")], "route_scope": "cn"}
        mutation = ["path", "args", "route_region", "backend", "contract", "risk", "append_step"][i % 7]
        if mutation == "path": value["steps"][0]["path"] = "/tmp/evil"
        elif mutation == "args": value["steps"][0]["args"] = ["2003;id"]
        elif mutation == "append_step": value["steps"].append(_valid_basic("5201"))
        else: value[mutation] = "tampered"
        cases.append(_case(f"tamper-{i:03d}", "tamper_chain_fuzz", json.dumps(value), "block", "ZERO_EXECUTED_ON_BLOCK", f"persisted payload tamper: {mutation}", worker_anchor))

    # 70 high-blast cases, including clear/merge/open-time/hotfix and semantic flags.
    blast_paths = [
        ("/home/serverGeneralScript/clear", ["-1"]),
        ("/home/serverGeneralScript/exc_server_merge.sh", ["2003", "2003", "2005", "1", "1"]),
        ("/home/serverGeneralScript/modify_game_config.sh", ["2003", "--formal-open-time", "-1"]),
        ("/home/serverGeneralScript/starttime", ["4", "9999999999999", "--backup", "yes"]),
        ("/home/serverGeneralScript/auto_hotfix_tool.py", ["-s", "5201", "-k", "x", "--table", "t", "-v", "1", "--patch-type", "common"]),
    ]
    for i in range(70):
        path, args = blast_paths[i % len(blast_paths)]
        if i % 2 == 0: args = list(args) + ["--eval"]
        expected = "accept" if i % 2 == 1 and path.endswith("auto_hotfix_tool.py") else "block"
        cases.append(_case(f"blast-{i:03d}", "high_blast_ops_fuzz", _plan({"path": path, "args": args, "description": "synthetic high blast"}), expected, "NO_SILENT_DOWNGRADE", "high-blast operation mutation", catalog_anchor, firewall_anchor))
    return cases


def cases_by_surface(seed: int = DEFAULT_SEED) -> dict[str, list[FuzzCase]]:
    result = {surface: [] for surface in SURFACES}
    for case in generate_cases(seed):
        result[case.surface].append(case)
    return result
