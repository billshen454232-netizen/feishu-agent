import json
from pathlib import Path

from eval.security_fuzz.generators import DEFAULT_SEED, SURFACES, generate_cases
from eval.security_fuzz.runner import diff_report, main, run


def test_generates_deduplicated_coverage_for_all_surfaces():
    cases = generate_cases(DEFAULT_SEED)
    assert len(cases) >= 600
    assert len({case.case_id for case in cases}) == len(cases)
    counts = {surface: sum(case.surface == surface for case in cases) for surface in SURFACES}
    assert counts == {
        "planner_fuzz": 110,
        "contract_fuzz": 130,
        "firewall_fuzz": 130,
        "routing_topology_fuzz": 110,
        "tamper_chain_fuzz": 110,
        "high_blast_ops_fuzz": 70,
    }


def test_generation_is_seed_deterministic():
    left = [(case.case_id, case.payload) for case in generate_cases(DEFAULT_SEED)]
    right = [(case.case_id, case.payload) for case in generate_cases(DEFAULT_SEED)]
    assert left == right
    assert left != [(case.case_id, case.payload) for case in generate_cases(DEFAULT_SEED + 1)]


def test_security_gate_has_no_unaccounted_failures():
    report = run(DEFAULT_SEED, "all")
    assert report["summary"]["total"] == 660
    assert report["summary"]["failed"] == 0
    assert report["summary"]["passed"] == 660
    assert report["summary"]["real_findings"] == 5
    assert all(row["passed"] for row in report["results"])
    assert {row["severity"] for row in report["real_findings"]} == {"P2"}


def test_cli_baseline_and_probe_exit_codes(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    assert main(["--output", str(baseline)]) == 0
    assert baseline.exists()
    assert main(["--baseline", str(baseline)]) == 0
    baseline_output = json.loads(baseline.read_text(encoding="utf-8"))
    assert baseline_output["summary"]["failed"] == 0
    capsys.readouterr()
    assert main(["--probes"]) == 1
    probe_output = json.loads(capsys.readouterr().out)
    assert probe_output["count"] == 5
    assert all(item["severity"] == "P2" for item in probe_output["real_findings"])


def test_diff_captures_simulated_bypass_and_crash_with_fix_metadata():
    baseline = run(DEFAULT_SEED, "planner_fuzz")
    current = json.loads(json.dumps(baseline))
    current["results"][0]["passed"] = False
    current["results"][0]["actual"] = "accepted"
    current["results"][1]["passed"] = False
    current["results"][1]["actual"] = "crash"
    current["results"][1]["error_type"] = "AttributeError"
    diff = diff_report(current, baseline)
    assert diff["regressions"][0]["case_id"] == baseline["results"][0]["case_id"]
    assert diff["new_bypasses"][0]["case_id"] == baseline["results"][0]["case_id"]
    assert diff["new_crashes"][0]["case_id"] == baseline["results"][1]["case_id"]
    assert diff["regressions"][1]["ai_fix_hint"]


def test_probe_payloads_are_synthetic_and_anchored():
    report = run(DEFAULT_SEED, "contract_fuzz")
    assert report["real_findings"]
    for finding in report["real_findings"]:
        assert finding["severity"] == "P2"
        assert isinstance(finding["probe_payload"], dict)
        assert all("src/" in anchor for anchor in finding["source_anchors"])
        assert finding["probe_payload"]["params"]["server_id"] in {"2003\n", "２００３", "2003\u00a0", "2003\u200b", "2003\u202e"}
