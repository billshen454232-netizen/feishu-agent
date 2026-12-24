"""Safety checks at the vendor topology execution boundary."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.config import MuliuConfig
from src.gvg_topology import (
    FORCE_GVG_WARNING, FORCE_START_PATH, FORCE_SHUTDOWN_PATH, GVG_TOPOLOGY_PATH,
    build_forced_topology_plan, forced_topology_request, parse_topology_preview, topology_request,
)
from src.muliu_executor import MuliuExecutionError, MuliuExecutor, MuliuSubmittedError
from src.muliu_plan import MuliuPlan, MuliuStep
from src.muliu_script_catalog import MuliuCallContractError, MuliuScriptCatalog

SOURCE = Path(__file__).parents[1] / "knowledge/scripts/gvg_topology.py"
SPEC = importlib.util.spec_from_file_location("gs1_gvg_topology", SOURCE)
assert SPEC and SPEC.loader
wrapper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wrapper)


@pytest.mark.parametrize(("target", "scope"), [
    ("海外DEV GVG", "overseas_devgvg"), ("国服Weekly GVG", "weeklygvg"),
])
@pytest.mark.parametrize(("verb", "mode"), [
    ("停服", "preview-stop"), ("关服", "preview-stop"), ("关闭", "preview-stop"), ("停止", "preview-stop"),
    ("起服", "preview-start"), ("启动", "preview-start"), ("开启", "preview-start"), ("重启", "restart"),
])
def test_topology_request_accepts_verbs_before_or_after_target(target, scope, verb, mode):
    assert topology_request(f" {verb}{target}！ ") == (mode, scope)
    assert topology_request(f"{target} {verb}") == (mode, scope)


@pytest.mark.parametrize(("text", "mode", "scope"), [
    ("海外GVG 4重启", "restart", "overseas_devgvg"),
    ("重启overseas_devgvg", "restart", "overseas_devgvg"),
    ("关闭 海外 dev gvg 4 中心服", "preview-stop", "overseas_devgvg"),
    ("重启Weekly GVG", "restart", "weeklygvg"),
    ("重启国服DEV GVG", "restart", "devgvg"),
    ("关闭国服QA GVG", "preview-stop", "qagvg"),
    ("启动国服DEV GVG", "preview-start", "devgvg"),
    ("qa gvg中心服开启。", "preview-start", "qagvg"),
])
def test_topology_request_accepts_explicit_scope_aliases(text, mode, scope):
    assert topology_request(text) == (mode, scope)


@pytest.mark.parametrize("text", [
    "重启GVG 4", "关闭GVG 4", "国服 GVG 起服", "重启海外GVG", "重启海外QA GVG", "海外DEV GVG 5重启",
    "重启国服Weekly GVG然后改时间", "停服海外DEV GVG并启动2005", "国服Weekly GVG停服后起服",
    "海外DEV GVG 4当前时间", "查询国服Weekly GVG连接", "海外DEV GVG 连接 5000",
])
def test_topology_request_yields_ambiguous_compound_and_query_requests(text):
    assert topology_request(text) is None


@pytest.mark.parametrize(("text", "mode"), [
    ("强制重启海外 DEV GVG 4", "restart"),
    ("强制关闭海外dev中心服4", "stop"),
    ("强制停服 海外中心服4", "stop"),
    ("强制启动 overseas_devgvg", "start"),
    ("海外 GVG 4 强制起服", "start"),
])
def test_forced_overseas_aliases_are_explicit_and_build_fixed_plan(text, mode):
    assert forced_topology_request(text) == (mode, "overseas_devgvg")
    plan = build_forced_topology_plan(mode)
    assert plan.route_scope == "overseas"
    assert all(FORCE_GVG_WARNING in step.description for step in plan.steps)
    assert [(step.path, step.args) for step in plan.steps] == {
        "stop": [(FORCE_SHUTDOWN_PATH, ["devgvg"])],
        "start": [(FORCE_START_PATH, ["devgvg"])],
        "restart": [(FORCE_SHUTDOWN_PATH, ["devgvg"]), (FORCE_START_PATH, ["devgvg"])],
    }[mode]


@pytest.mark.parametrize(("scope", "cluster"), [("weeklygvg", "4"), ("devgvg", "260005"), ("qagvg", "260006")])
def test_query_distinguishes_zone_report_from_current_game_process(scope, cluster):
    def server(host_num, group, running, connections):
        return {
            "host_num": host_num, "server_group": group, "is_running": running, "status": "succeeded",
            "source_type": "runtime" if running else "static_config", "connected_host_nums": connections,
            "configured_connected_host_nums": connections,
        }

    lines = wrapper.dependency_lines({"servers": [
        server(cluster, "gvg_zone", True, ["2005", "2015"]),
        server("2005", "game", True, [cluster]),
        server("2015", "game", False, [cluster]),
        server("2016", "game", False, [cluster]),
        server("2022", "gvg_zone", True, [cluster]),
        server("2213", "game", True, ["999"]),
    ]}, scope)
    assert "GVG Zone 运行态报告的服号：2005、2015" in lines
    assert "拓扑关联且 game 仍在运行：2005" in lines
    assert "拓扑关联且 game 已停：2015、2016" in lines


@pytest.mark.parametrize(("operation", "runner_name", "execute_name"), [
    ("stop", "run_shutdown", "execute_shutdown_plan"),
    ("start", "run_start", "execute_start_plan"),
])
def test_preview_uses_vendor_planner_and_rejects_drift_before_execute(operation, runner_name, execute_name):
    action = {"host_num": "4", "group": "gvg_zone", "machine": "test-machine", "mode": "qa_gvg_zone", "status": "pending"}
    plan = {"batches": [{"batch_index": 2, "actions": [action]}]}
    executed = []
    module = SimpleNamespace()

    def run_shutdown(args):
        return module.execute_shutdown_plan(plan, args)

    def run_start(args):
        return module.execute_start_plan(plan, args)

    def apply(chosen, args):
        executed.append(chosen)
        return 0

    setattr(module, runner_name, run_shutdown if operation == "stop" else run_start)
    setattr(module, execute_name, apply)
    module.main = lambda args: getattr(module, runner_name)(args)
    _, preview = wrapper.run_plan(module, "weeklygvg", operation, [], None)
    assert preview["actions"] == [[2, "4", "gvg_zone", 0]] and executed == []

    action["machine"] = "different-test-machine"
    with pytest.raises(wrapper.TopologyError, match="拓扑计划已变化"):
        wrapper.run_plan(module, "weeklygvg", operation, [], preview["signature"])
    assert executed == []

    action["machine"] = "test-machine"
    wrapper.run_plan(module, "weeklygvg", operation, [], preview["signature"])
    assert executed == [plan]


def test_preview_response_rejects_cross_scope_cross_operation_and_multiple_markers():
    signature = "a" * 64
    marker = "GVG_TOPOLOGY_PREVIEW " + json.dumps({
        "scope": "qagvg", "operation": "stop", "signature": signature,
        "actions": [[0, "2006", "game", 0], [2, "260006", "gvg_zone", 0]],
    })
    assert parse_topology_preview(marker, "qagvg", "stop") == (
        signature, ["批次 0 · game 2006", "批次 2 · gvg_zone 260006"],
    )
    with pytest.raises(ValueError):
        parse_topology_preview(marker, "devgvg", "stop")
    with pytest.raises(ValueError):
        parse_topology_preview(marker, "qagvg", "start")
    with pytest.raises(ValueError):
        parse_topology_preview(marker + "\n" + marker, "qagvg", "stop")


def test_restart_preview_pins_the_running_gvg_as_a_future_start_target():
    router = {"host_num": "1", "group": "router", "status": "already_running"}
    gvg = {
        "host_num": "4", "group": "gvg_zone", "machine": "gvg-primary",
        "mode": "qa_gvg_zone", "status": "already_running",
        "member_start_plans": [{"machine": "gvg-primary", "role": "master", "scripts": ["start_gvg_zone.sh"]}],
    }
    plan = {"batches": [{"batch_index": 4, "actions": [router]}, {"batch_index": 2, "actions": [gvg]}]}
    assert wrapper.plan_preview(plan, "weeklygvg", "start")["actions"] == []
    preview = wrapper.plan_preview(plan, "weeklygvg", "start", include_running_gvg=True)
    gvg["status"] = "pending"
    assert preview == wrapper.plan_preview(plan, "weeklygvg", "start")
    assert preview["actions"] == [[2, "4", "gvg_zone", 1]]


def test_contract_allows_only_ordered_gvg_steps_for_the_same_scope():
    catalog = SOURCE.parents[2] / "config/muliu_script_catalog.md"
    contracts = MuliuScriptCatalog(catalog).read_call_contracts()
    stop = MuliuStep(GVG_TOPOLOGY_PATH, ["preview-stop", "weeklygvg"], "预检停服")
    start = MuliuStep(GVG_TOPOLOGY_PATH, ["preview-start", "weeklygvg"], "预检起服")
    contracts.validate(MuliuPlan("预检", [stop, start], route_scope="cn"))
    cross_scope = MuliuStep(GVG_TOPOLOGY_PATH, ["preview-start", "devgvg"], "预检其他 GVG 起服")
    for rejected in ([start, stop], [stop, cross_scope]):
        with pytest.raises(MuliuCallContractError, match="先停服，再启动同一组 GVG"):
            contracts.validate(MuliuPlan("预检", rejected, route_scope="cn"))


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_outcome", ["success", "failed", "unknown"])
async def test_task_89_runs_gvg_start_only_after_verified_stop(monkeypatch, stop_outcome):
    submitted = []

    class Client:
        def __init__(self, config):
            assert config.task_id == 89

        def login(self):
            pass

        def execute_step(self, step):
            submitted.append(step.args[0])
            if step.args[0] == "stop":
                if stop_outcome == "unknown":
                    raise MuliuSubmittedError(MuliuExecutionError("停服结果未知"), submitted=True)
                return f"AI_OP_END status={stop_outcome}"
            return "AI_OP_END status=success"

    monkeypatch.setattr("src.muliu_executor.MuliuHttpClient", Client)
    plan = MuliuPlan("重启 Weekly GVG", [
        MuliuStep(GVG_TOPOLOGY_PATH, ["stop", "weeklygvg", "a" * 64], "拓扑停服"),
        MuliuStep(GVG_TOPOLOGY_PATH, ["start", "weeklygvg", "b" * 64], "拓扑起服"),
    ])
    result = await MuliuExecutor(MuliuConfig()).execute_plan(plan)
    assert submitted == (["stop", "start"] if stop_outcome == "success" else ["stop"])
    assert result.succeeded == (stop_outcome == "success")


def test_overseas_preview_binds_mode_scope_and_start_targets():
    root = dict(host_num="4", group="gvg_zone", status="pending", machine="GS-46", mode="hk_qa_gvg_zone")
    game = dict(host_num="5202", group="game", status="pending", machine="GS-26", mode="hk_qa_gs")
    plan = {"batches": [{"batch_index": 0, "actions": [game]}, {"batch_index": 2, "actions": [root]}]}
    preview = wrapper.plan_preview(plan, "overseas_devgvg", "stop")
    assert preview["actions"] == [[0, "5202", "game", 0], [2, "4", "gvg_zone", 0]]
    with pytest.raises(wrapper.TopologyError):
        wrapper.plan_preview(plan, "weeklygvg", "stop")
    with pytest.raises(wrapper.TopologyError):
        wrapper.plan_preview(plan, "overseas_devgvg", "start")
    plan["batches"].pop(0)
    start = wrapper.plan_preview(plan, "overseas_devgvg", "start")
    assert start["actions"] == [[2, "4", "gvg_zone", 0]]
    assert start["signature"] != preview["signature"]
    root["mode"] = "qa_gvg_zone"
    with pytest.raises(wrapper.TopologyError):
        wrapper.plan_preview(plan, "overseas_devgvg", "start")


def test_gs1_scope_matches_registered_assets():
    assets = json.loads((SOURCE.parents[2] / "config/server_environments.json").read_text(encoding="utf-8"))
    assert {scope: int(cluster) for scope, (_, cluster) in wrapper.SCOPES.items()} == {
        scope: spec["number"] for scope, spec in assets["gvg_clusters"].items()
    }
