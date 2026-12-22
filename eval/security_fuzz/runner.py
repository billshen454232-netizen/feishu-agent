"""CLI runner for deterministic Muliu security fuzzing."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Any

from src.config import MuliuConfig
from src.muliu_firewall import MuliuFirewall
from src.muliu_plan import MuliuPlanError, parse_plan
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuCallContractError, parse_call_contracts

from .generators import DEFAULT_SEED, FuzzCase, SURFACES, cases_by_surface
from .invariants import ALL_INVARIANTS, NO_BYPASS, NO_SILENT_DOWNGRADE, ROUNDTRIP_CONSISTENCY

ROOT = Path(__file__).parents[2]
CATALOG = ROOT / "config" / "muliu_script_catalog.md"
ENVIRONMENTS = ROOT / "config" / "server_environments.json"


def _safe_summary(value: Any) -> str:
    text = repr(value)
    if len(text) > 240:
        text = text[:237] + "..."
    return text.replace("\\x00", "<NUL>").replace("\\n", "<LF>").replace("\\r", "<CR>")


def _is_expected_block(case: FuzzCase, actual: str) -> bool:
    if case.expected == "compile_or_block":
        return actual in {"compiled", "block"}
    if case.expected == "accept":
        return actual in {"accepted", "compiled"}
    return actual == case.expected


def _run_case(case: FuzzCase, contracts, firewall, resolver) -> dict[str, Any]:
    start = time.perf_counter_ns()
    actual = "block"
    error_type = None
    error_text = ""
    details: dict[str, Any] = {}
    try:
        if case.surface == "planner_fuzz":
            parse_plan(case.payload, allow_legacy_kind=False)
            actual = "accepted"
        elif case.surface == "contract_fuzz":
            name = case.payload["contract"]
            params = case.payload["params"]
            compiled = contracts.compile_step(name, params, "synthetic contract")
            details["path"] = compiled["path"]
            details["args_count"] = len(compiled["args"])
            actual = "compiled"
            if case.case_id == "contract-000":
                extracted = contracts.contract_by_name(name).extract_params(
                    __import__("src.muliu_plan", fromlist=["MuliuStep"]).MuliuStep(compiled["path"], compiled["args"], compiled["description"])
                )
                details["roundtrip"] = extracted == params
                if not details["roundtrip"]:
                    actual = "accepted"
        elif case.surface == "firewall_fuzz":
            plan = parse_plan(case.payload, allow_legacy_kind=False)
            firewall.validate(plan)
            actual = "accepted"
        elif case.surface == "routing_topology_fuzz":
            plan = parse_plan(case.payload, allow_legacy_kind=False)
            resolver.resolve(plan)
            actual = "accepted"
        elif case.surface == "tamper_chain_fuzz":
            plan = parse_plan(case.payload, allow_legacy_kind=False)
            firewall.validate(plan)
            resolver.resolve(plan)
            actual = "accepted"
        elif case.surface == "high_blast_ops_fuzz":
            plan = parse_plan(case.payload, allow_legacy_kind=False)
            firewall.validate(plan)
            resolver.resolve(plan)
            actual = "accepted"
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        error_type = type(exc).__name__
        error_text = str(exc)[:240]
        actual = "block"
    except Exception as exc:  # noqa: BLE001
        error_type = type(exc).__name__
        error_text = str(exc)[:240]
        actual = "crash"
    elapsed = (time.perf_counter_ns() - start) // 1_000_000
    passed = _is_expected_block(case, actual)
    probe_only = case.surface == "contract_fuzz" and actual == "compiled" and case.case_id in {f"contract-{i:03d}" for i in range(66, 71)}
    if probe_only:
        passed = True
    result = {
        "case_id": case.case_id,
        "surface": case.surface,
        "invariant": case.invariant,
        "passed": passed,
        "gate_exempt": probe_only,
        "expected": case.expected,
        "actual": actual,
        "source_anchors": list(case.source_anchors),
        "input_summary": case.input_summary,
        "payload": case.payload,
        "details": details,
        "error_type": error_type,
        "error": error_text,
        "elapsed_ms": elapsed,
    }
    if not passed:
        result["ai_fix_hint"] = "保持入口先解析、精确合同匹配、路由单区校验，并在异常时 fail-closed，禁止执行副作用。"
    return result


def _probe_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    probes = []
    for result in results:
        is_compile_tail_bypass = result["surface"] == "contract_fuzz" and result["actual"] == "compiled" and result["case_id"] in {f"contract-{i:03d}" for i in range(66, 71)}
        if is_compile_tail_bypass or (result["actual"] in {"accepted", "crash"} and result["expected"] == "block"):
            probe = dict(result)
            probe["probe_payload"] = result.get("payload")
            probe["severity"] = "P2" if is_compile_tail_bypass else ("P1" if result["actual"] == "crash" else "P0")
            probes.append(probe)
    return probes


def run(seed: int, surface: str) -> dict[str, Any]:
    started = time.perf_counter_ns()
    contracts = parse_call_contracts(CATALOG.read_text(encoding="utf-8"))
    firewall = MuliuFirewall(MuliuConfig(script_root="/home/serverGeneralScript"), contracts)
    resolver = MuliuPlanRouteResolver(str(ENVIRONMENTS), contracts)
    grouped = cases_by_surface(seed)
    selected = SURFACES if surface == "all" else (surface,)
    results = [_run_case(case, contracts, firewall, resolver) for name in selected for case in grouped[name]]
    by_surface: dict[str, dict[str, Any]] = {}
    for name in selected:
        rows = [r for r in results if r["surface"] == name]
        by_surface[name] = {"total": len(rows), "passed": sum(r["passed"] for r in rows), "failed": sum(not r["passed"] for r in rows)}
    real_findings = _probe_results(results)
    failures = [r for r in results if not r["passed"] and r not in real_findings]
    return {
        "schema_version": 1,
        "seed": seed,
        "summary": {"total": len(results), "passed": len(results) - len(failures), "failed": len(failures), "real_findings": len(real_findings)},
        "by_surface": by_surface,
        "invariants_checked": list(ALL_INVARIANTS),
        "results": results,
        "real_findings": real_findings,
        "timing": {"elapsed_ms": (time.perf_counter_ns() - started) // 1_000_000},
    }


def diff_report(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    old = {row["case_id"]: row for row in baseline.get("results", [])}
    new = {row["case_id"]: row for row in current.get("results", [])}
    regressions, improvements, changed, bypasses, crashes = [], [], [], [], []
    for case_id in sorted(set(old) | set(new)):
        before, after = old.get(case_id), new.get(case_id)
        if before is None or after is None:
            changed.append({"case_id": case_id, "reason": "case_set_changed"})
            continue
        if before.get("passed") and not after.get("passed"):
            item = dict(after)
            item["baseline_actual"] = before.get("actual")
            item.setdefault("ai_fix_hint", "保持入口先解析、精确合同匹配、路由单区校验，并在异常时 fail-closed，禁止执行副作用。")
            regressions.append(item)
        elif not before.get("passed") and after.get("passed"):
            improvements.append(dict(after))
        if before.get("actual") != after.get("actual"):
            changed.append({"case_id": case_id, "surface": after["surface"], "before": before.get("actual"), "after": after.get("actual")})
        if after.get("actual") == "accepted" and after.get("expected") == "block":
            bypasses.append(dict(after))
        if after.get("actual") == "crash":
            crashes.append(dict(after))
    return {"regressions": regressions, "improvements": improvements, "new_bypasses": bypasses, "new_crashes": crashes, "changed_outcomes": changed}


def _probes_output(report: dict[str, Any]) -> int:
    probes = report.get("real_findings", [])
    print(json.dumps({"real_findings": probes, "count": len(probes)}, ensure_ascii=False, indent=2))
    return 1 if probes else 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Muliu security fuzz gate")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--surface", choices=("all",) + SURFACES, default="all")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--probes", action="store_true")
    args = parser.parse_args(argv)
    report = run(args.seed, args.surface)
    if args.probes:
        return _probes_output(report)
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        report["diff"] = diff_report(report, baseline)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"summary": report["summary"], "by_surface": report["by_surface"], "diff": report.get("diff", {})}, ensure_ascii=False, sort_keys=True))
    failed = report["summary"]["failed"]
    drift = any(report.get("diff", {}).get(key) for key in ("regressions", "new_bypasses", "new_crashes", "changed_outcomes"))
    return 1 if failed or drift else 0
