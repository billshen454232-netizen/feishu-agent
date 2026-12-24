import json
import re
from pathlib import Path

import pytest

from src.muliu_plan import MuliuPlan, MuliuStep
from src.muliu_routing import MuliuPlanRouteResolver
from src.muliu_script_catalog import (
    MuliuCallContract,
    MuliuCallContractError,
    MuliuCallContracts,
    MuliuScriptCatalog,
    parse_call_contracts,
)


def test_human_catalog_documents_gvg_starttime_backup_and_split_sequence():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    human = MuliuScriptCatalog(catalog_path).read().split("<!-- MULIU_CALL_CONTRACTS", 1)[0]
    mode_f = human.split("### 模式 F：", 1)[1].split("### 模式 ", 1)[0]
    mode_r = human.split("### 模式 R：", 1)[1].split("### 模式 ", 1)[0]
    assert '["<server_id>", "ctime", "--backup", "yes"]' in mode_f
    assert "使用 `ctime` 或指定时间均属写入" in mode_f
    for section in (mode_f, mode_r):
        assert "`weeklygvg`（中心号 4）→ `2022`" in section
        assert "`devgvg`（中心号 260005）→ `2026`" in section
        assert "`qagvg`（中心号 260006）→ `2028`" in section
    assert "替代 `scope` 或动态预检" in mode_r
    assert (
        "「关闭国服 weekly gvg」→「2022 服开服时间设置为当前时间」→"
        "「启动国服 weekly gvg」→ 另发「启动 2016 服」"
    ) in mode_r


CATALOG = """
# Muliu 测试服执行调用合同

<!-- MULIU_CALL_CONTRACTS
{
  "max_plan_steps": 1,
  "contracts": [
    {
      "name": "basic-server-info",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": ["{server_id}"],
      "variables": {"server_id": "[0-9]{3,8}"},
      "runner": "bash",
      "risk": "read"
    },
    {
      "name": "single-server-patch-list-check",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": ["-s", "{server_id}", "-ck"],
      "variables": {"server_id": "[0-9]{3,8}"},
      "runner": "python3.7",
      "risk": "read"
    }
  ]
}
MULIU_CALL_CONTRACTS -->
"""


def make_plan(path, args, *, route_scope=None):
    return MuliuPlan(
        summary="查询测试服信息",
        steps=[MuliuStep(path=path, args=args, description="查询")],
        route_scope=route_scope,
    )


def test_contract_accepts_registered_basic_info_shape():
    contracts = parse_call_contracts(CATALOG)

    contracts.validate(make_plan("/home/serverGeneralScript/basic_info.sh", ["6001"]))


def test_contract_accepts_registered_patch_query_shape():
    contracts = parse_call_contracts(CATALOG)

    contracts.validate(
        make_plan("/home/serverGeneralScript/cc_patch.py", ["-s", "6001", "-ck"])
    )


@pytest.mark.parametrize(
    "args",
    [
        ["6001", "ctime"],
        ["ssinfo", "100"],
        ["ssnum", "account"],
        ["6001", "123456"],
    ],
)
def test_contract_rejects_unregistered_basic_info_branches(args):
    contracts = parse_call_contracts(CATALOG)

    with pytest.raises(MuliuCallContractError, match="不符合任何已登记调用合同"):
        contracts.validate(make_plan("/home/serverGeneralScript/basic_info.sh", args))


@pytest.mark.parametrize(
    "args",
    [
        ["-s", "6001", "6002", "-ck"],
        ["-s", "6001", "-ck", "-m"],
        ["-s", "6001", "-ck", "-r", "bak"],
        ["-s", "6001", "-ck", "-d", "test.lua"],
        ["-s", "6001", "-ck", "-f", "uf_x_p1"],
        ["-s", "6001", "-ck", "-u"],
        ["--server", "6001", "--check"],
    ],
)
def test_contract_rejects_unregistered_patch_forms(args):
    contracts = parse_call_contracts(CATALOG)

    with pytest.raises(MuliuCallContractError, match="不符合任何已登记调用合同"):
        contracts.validate(make_plan("/home/serverGeneralScript/cc_patch.py", args))


@pytest.mark.parametrize("server_id", ["12", "6001a", "6001;whoami", "600100001"])
def test_contract_rejects_invalid_server_id(server_id):
    contracts = parse_call_contracts(CATALOG)

    with pytest.raises(MuliuCallContractError, match="不符合任何已登记调用合同"):
        contracts.validate(make_plan("/home/serverGeneralScript/basic_info.sh", [server_id]))


def test_contract_extracts_only_contract_declared_target_server_ids():
    contracts = parse_call_contracts(CATALOG)
    plan = make_plan("/home/serverGeneralScript/cc_patch.py", ["-s", "6001", "-ck"])

    assert contracts.extract_server_ids(plan) == ("6001",)


def test_contract_validates_the_registered_scenario_range_scope_only():
    contracts = parse_call_contracts(
        """<!-- MULIU_CALL_CONTRACTS
        {
          "max_plan_steps": 2,
          "contracts": [
            {
              "name": "scenario-servers",
              "path": "/home/serverGeneralScript/basic_info.sh",
              "args": ["ssinfo", "{scenario}"],
              "variables": {"scenario": "[0-9]{1,8}"},
              "runner": "bash",
              "risk": "read",
              "route_scopes": ["cn", "overseas"]
            },
            {
              "name": "basic-server-info",
              "path": "/home/serverGeneralScript/basic_info.sh",
              "args": ["{server_id}"],
              "variables": {"server_id": "[0-9]{3,8}"},
              "runner": "bash",
              "risk": "read"
            }
          ]
        }
        MULIU_CALL_CONTRACTS -->"""
    )

    contracts.validate(
        make_plan("/home/serverGeneralScript/basic_info.sh", ["ssinfo", "1000"], route_scope="cn")
    )
    contracts.validate(
        make_plan("/home/serverGeneralScript/basic_info.sh", ["ssinfo", "1000"], route_scope="overseas")
    )
    with pytest.raises(MuliuCallContractError, match="必须声明"):
        contracts.validate(make_plan("/home/serverGeneralScript/basic_info.sh", ["ssinfo", "1000"]))
    with pytest.raises(MuliuCallContractError, match="未由已登记只读调用合同允许"):
        contracts.validate(
            make_plan("/home/serverGeneralScript/basic_info.sh", ["6001"], route_scope="overseas")
        )


def test_contract_extracts_all_merge_source_and_target_server_ids():
    contracts = parse_call_contracts(
        """<!-- MULIU_CALL_CONTRACTS
        {
          "max_plan_steps": 1,
          "contracts": [{
            "name": "merge-single-source-single-target",
            "path": "/home/serverGeneralScript/exc_server_merge.sh",
            "args": ["{source_server_id}", "{target_server_id}", "{season}", "{scenario}"],
            "variables": {
              "source_server_id": "[0-9]{3,8}",
              "target_server_id": "[0-9]{3,8}",
              "season": "[0-9]{1,8}",
              "scenario": "[0-9]{1,8}"
            },
            "runner": "bash",
            "risk": "write"
          }]
        }
        MULIU_CALL_CONTRACTS -->"""
    )
    plan = make_plan("/home/serverGeneralScript/exc_server_merge.sh", ["5000", "5001", "4", "9"])

    assert contracts.extract_server_ids(plan) == ("5000", "5001")


def test_production_catalog_accepts_single_source_two_target_merge_and_extracts_all_servers():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    plan = make_plan(
        "/home/serverGeneralScript/exc_server_merge.sh",
        ["2010", "2018", "2016", "1", "3001"],
    )

    contracts.validate(plan)
    assert contracts.extract_server_ids(plan) == ("2010", "2018", "2016")


def test_production_catalog_rejects_duplicate_servers_in_two_target_merge():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    with pytest.raises(MuliuCallContractError, match="必须互不相同"):
        contracts.validate(
            make_plan("/home/serverGeneralScript/exc_server_merge.sh", ["2010", "2018", "2018", "1", "3001"])
        )


def test_production_catalog_contract_does_not_allow_three_target_merge():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    with pytest.raises(MuliuCallContractError, match="不符合任何已登记调用合同"):
        contracts.validate(
            make_plan("/home/serverGeneralScript/exc_server_merge.sh", ["2010", "2018", "2016", "2017", "1", "3001"])
        )


def test_production_catalog_allows_only_a_target_server_for_stopping_combine_tool():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))

    plan = make_plan("/home/serverGeneralScript/stop_combine_tool.sh", ["2018"])
    contracts.validate(plan)
    assert contracts.extract_server_ids(plan) == ("2018",)

    with pytest.raises(MuliuCallContractError, match="不符合任何已登记调用合同"):
        contracts.validate(
            make_plan("/home/serverGeneralScript/stop_combine_tool.sh", ["2018", "kill"])
        )


def test_contract_rejects_multiple_steps_over_catalog_limit():
    contracts = parse_call_contracts(CATALOG)
    plan = MuliuPlan(
        summary="同时查询两个项目",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/basic_info.sh",
                args=["6001"],
                description="查询基础信息",
            ),
            MuliuStep(
                path="/home/serverGeneralScript/cc_patch.py",
                args=["-s", "6001", "-ck"],
                description="查询 Patch",
            ),
        ],
    )

    with pytest.raises(MuliuCallContractError, match="最多允许 1 个已登记步骤"):
        contracts.validate(plan)


def test_production_catalog_keeps_ordinary_server_digit_contract_narrow():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    normal_shutdown = MuliuStep("/home/serverGeneralScript/shutdown", ["123456789"], "普通服")
    with pytest.raises(MuliuCallContractError):
        contracts.validate(MuliuPlan("普通服", [normal_shutdown]))
    contracts.validate(MuliuPlan("海外固定", [MuliuStep("/home/serverGeneralScript/shutdown", ["devgvg"], "固定")], route_scope="overseas"))


def test_production_catalog_accepts_forced_overseas_devgvg_contracts_and_rejects_mixing():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    shutdown = MuliuStep("/home/serverGeneralScript/shutdown", ["devgvg"], "强制停服")
    start = MuliuStep("/home/serverGeneralScript/start", ["devgvg"], "强制起服")
    contracts.validate(MuliuPlan("强制停服", [shutdown], route_scope="overseas"))
    contracts.validate(MuliuPlan("强制起服", [start], route_scope="overseas"))
    contracts.validate(MuliuPlan("强制重启", [shutdown, start], route_scope="overseas"))
    with pytest.raises(MuliuCallContractError):
        contracts.validate(MuliuPlan("倒序", [start, shutdown], route_scope="overseas"))
    with pytest.raises(MuliuCallContractError):
        contracts.validate(MuliuPlan("混用", [shutdown, MuliuStep("/home/serverGeneralScript/shutdown", ["5000"], "普通服")], route_scope="overseas"))


def test_production_catalog_accepts_ordered_registered_steps():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    plan = MuliuPlan(
        summary="清档 5000 服并改为赛季 10、剧本 5",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/clear",
                args=["5000"],
                description="清档 5000 服",
            ),
            MuliuStep(
                path="/home/serverGeneralScript/modify_game_config.sh",
                args=["5000", "10", "5"],
                description="将 5000 服改为赛季 10、剧本 5",
            ),
        ],
    )

    contracts.validate(plan)


@pytest.mark.parametrize(
    ("path", "args"),
    [
        ("/home/serverGeneralScript/shutdown", ["5000"]),
        ("/home/serverGeneralScript/shutdown", ["5000", "autokill"]),
        ("/home/serverGeneralScript/start", ["5000"]),
        ("/home/serverGeneralScript/start", ["5000", "noz"]),
        ("/home/serverGeneralScript/exc_server_merge.sh", ["5000", "5001", "4", "9"]),
        ("/home/serverGeneralScript/exc_server_merge.sh", ["2010", "2018", "2016", "1", "3001"]),
        ("/home/serverGeneralScript/stop_combine_tool.sh", ["5000"]),
        ("/home/serverGeneralScript/control_is_pub.sh", ["5000", "k"]),
        ("/home/serverGeneralScript/control_is_pub.sh", ["5000", "re"]),
        ("/home/serverGeneralScript/control_is_pub.sh", ["5000", "op"]),
        ("/home/serverGeneralScript/clear", ["5000"]),
        ("/home/serverGeneralScript/clear", ["5000", "by"]),
        ("/home/serverGeneralScript/modify_game_config.sh", ["5000", "3", "2003"]),
        ("/home/serverGeneralScript/modify_game_config.sh", ["2014", "--formal-open-time", "1794016800"]),
        ("/home/serverGeneralScript/starttime", ["5000"]),
        ("/home/serverGeneralScript/starttime", ["5000", "ctime", "--backup", "yes"]),
        ("/home/serverGeneralScript/starttime", ["5000", "1790820000", "--backup", "yes"]),
        (
            "/home/serverGeneralScript/server_log_query.py",
            ["--server-id", "5000", "--profile", "startup_errors", "--max-lines", "50"],
        ),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "5001", "-ck"]),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-r", "bak"]),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-r", "re"]),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-ck", "-m"]),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-u"]),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-d", "avatar_patch_60952.lua"]),
        ("/home/serverGeneralScript/cc_patch.py", ["-s", "5000", "-f", "uf_hotfix"]),
        ("/home/serverGeneralScript/basic_info.sh", ["5000", "ctime"]),
        ("/home/serverGeneralScript/basic_info.sh", ["ssnum", "player_account"]),
        ("/home/serverGeneralScript/basic_info.sh", ["5000", "123456"]),
        ("/home/serverGeneralScript/clear_logic_game.py", ["5000"]),
        ("/home/serverGeneralScript/clear_zone.py", ["5000"]),
        ("/home/serverGeneralScript/cleardb.py", ["5000"]),
        (
            "/home/serverGeneralScript/batch_server_query.py",
            ["--servers", "5000,5001,6000,6001", "--label", "海外所有DEV环境"],
        ),
        (
            "/home/serverGeneralScript/auto_hotfix_tool.py",
            ["-s", "5000", "-k", "capital_city_extra_quota", "--table", "rank_config", "-v", "1",
             "--patch-type", "client_avatar"],
        ),
        (
            "/home/serverGeneralScript/auto_hotfix_tool.py",
            [
                "-s", "5000", "-k", "capital_city_extra_quota", "--table", "rank_config", "-v", "1",
                "--patch-type", "common",
            ],
        ),
        (
            "/home/serverGeneralScript/auto_hotfix_tool.py",
            ["-s", "5000", "--cleanup-legacy", "capital_city_extra_quota"],
        ),
        (
            "/home/serverGeneralScript/auto_hotfix_tool.py",
            ["-s", "5000", "--restore-auto", "capital_city_extra_quota"],
        ),
    ],
)
def test_production_catalog_accepts_every_registered_operation_shape(path, args):
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))

    contracts.validate(make_plan(path, args))


@pytest.mark.parametrize("route_scope", ["cn", "overseas"])
def test_production_catalog_accepts_scenario_lookup_for_the_explicit_range(route_scope):
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))

    contracts.validate(
        make_plan(
            "/home/serverGeneralScript/basic_info.sh",
            ["ssinfo", "2001"],
            route_scope=route_scope,
        )
    )


def test_overseas_cluster_4_time_query_resolves_to_overseas():
    config_dir = Path(__file__).parents[1] / "config"
    contracts = MuliuScriptCatalog(config_dir / "muliu_script_catalog.md").read_call_contracts()
    plan = make_plan("/home/serverGeneralScript/basic_info.sh", ["4", "ctime"], route_scope="overseas")

    assert contracts.is_read_only(plan)
    resolver = MuliuPlanRouteResolver(str(config_dir / "server_environments.json"), contracts)
    assert resolver.resolve(plan).region == "overseas"


@pytest.mark.parametrize(
    ("path", "args", "scope"),
    [
        ("basic_info.sh", ["4", "ctime"], None),
        ("basic_info.sh", ["4", "ctime"], "cn"),
        ("basic_info.sh", ["5", "ctime"], "overseas"),
        ("basic_info.sh", ["4"], "overseas"),
        ("starttime", ["4", "ctime", "--backup", "yes"], "cn"),
        ("starttime", ["4", "ctime", "--backup", "yes"], None),
        ("starttime", ["4", "ctime"], "overseas"),
    ],
)
def test_overseas_cluster_4_rejects_wrong_route_or_shape(path, args, scope):
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = MuliuScriptCatalog(catalog_path).read_call_contracts()
    with pytest.raises(MuliuCallContractError):
        contracts.validate(make_plan(f"/home/serverGeneralScript/{path}", args, route_scope=scope))


def test_production_catalog_extracts_batch_server_ids_without_using_label_numbers():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))
    plan = make_plan(
        "/home/serverGeneralScript/batch_server_query.py",
        ["--servers", "5000,5001,6000,6001", "--label", "2026 年海外 DEV"],
    )

    assert contracts.extract_server_ids(plan) == ("5000", "5001", "6000", "6001")


def test_production_catalog_exposes_database_scripts_as_registered_contracts():
    catalog_path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    contracts = parse_call_contracts(catalog_path.read_text(encoding="utf-8"))

    for path in (
        "/home/serverGeneralScript/clear_logic_game.py",
        "/home/serverGeneralScript/clear_zone.py",
        "/home/serverGeneralScript/cleardb.py",
    ):
        assert contracts.validate(make_plan(path, ["5000"])) is None


def test_runner_manifest_includes_exact_contracts_and_fixed_runners():
    manifest = parse_call_contracts(CATALOG).runner_manifest().as_jsonable()

    assert manifest == {
        "version": 1,
        "contracts": [
            {
                "name": "basic-server-info",
                "path": "/home/serverGeneralScript/basic_info.sh",
                "args": ["{server_id}"],
                "variables": {"server_id": "[0-9]{3,8}"},
                "runner": ["bash"],
                "risk": "read",
            },
            {
                "name": "single-server-patch-list-check",
                "path": "/home/serverGeneralScript/cc_patch.py",
                "args": ["-s", "{server_id}", "-ck"],
                "variables": {"server_id": "[0-9]{3,8}"},
                "runner": ["python3.7"],
                "risk": "read",
            },
        ],
    }


def test_write_runner_manifest_writes_contract_artifact(tmp_path):
    catalog_path = tmp_path / "catalog.md"
    output_path = tmp_path / "deployment" / "muliu_runner_manifest.json"
    catalog_path.write_text(CATALOG, encoding="utf-8")

    written = MuliuScriptCatalog(catalog_path).write_runner_manifest(output_path)

    assert written == output_path
    assert output_path.read_text(encoding="utf-8") == (
        json.dumps(
            parse_call_contracts(CATALOG).runner_manifest().as_jsonable(),
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


def test_contract_rejects_unknown_risk_value():
    invalid_catalog = CATALOG.replace('"risk": "read"', '"risk": "unsafe"', 1)

    with pytest.raises(MuliuCallContractError, match="risk 必须是以下值之一"):
        parse_call_contracts(invalid_catalog)


def test_checked_in_runner_manifest_matches_production_catalog():
    repository_root = Path(__file__).parents[1]
    catalog = MuliuScriptCatalog(repository_root / "config" / "muliu_script_catalog.md")
    checked_in = (repository_root / "deployment" / "gs1" / "muliu_runner_manifest.json").read_text(
        encoding="utf-8"
    )

    assert checked_in == json.dumps(
        catalog.read_runner_manifest().as_jsonable(),
        ensure_ascii=False,
        indent=2,
    ) + "\n"


def test_contract_rejects_missing_contract_block():
    with pytest.raises(MuliuCallContractError, match="MULIU_CALL_CONTRACTS"):
        parse_call_contracts("# 只有说明，没有机器合同")


def test_two_target_merge_then_stop_combine_on_source_then_start_target_is_one_valid_plan():
    """The combine tool runs on the source machine, so it is stopped with the source ID after the two-target merge."""
    from pathlib import Path

    contracts = parse_call_contracts((Path(__file__).parents[1] / "config" / "muliu_script_catalog.md").read_text(encoding="utf-8"))
    plan = MuliuPlan(
        summary="国服 2010 合到 2018、2016，合服后关闭 2010 合服进程并起 2018",
        steps=[
            MuliuStep("/home/serverGeneralScript/shutdown", ["2010"], "关闭 2010 服"),
            MuliuStep("/home/serverGeneralScript/exc_server_merge.sh", ["2010", "2018", "2016", "1", "3001"], "2010 合到 2018、2016"),
            MuliuStep("/home/serverGeneralScript/stop_combine_tool.sh", ["2010"], "关闭 2010 合服工具"),
            MuliuStep("/home/serverGeneralScript/start", ["2018"], "2018 起服"),
        ],
    )

    contracts.validate(plan)
    assert contracts.extract_server_ids(plan) == ("2010", "2010", "2018", "2016", "2010", "2018")


@pytest.fixture(scope="module")
def production_contracts():
    path = Path(__file__).parents[1] / "config" / "muliu_script_catalog.md"
    return MuliuScriptCatalog(path).read_call_contracts()


def test_ordinary_scope_never_grants_static_scoped_write(production_contracts):
    step = MuliuStep(**production_contracts.compile_step('clear-server', {'server_id': '6020'}, '清档'))
    plan = MuliuPlan('清档', [step], route_scope='overseas')
    assert production_contracts.uses_ordinary_server_routing(plan)
    assert not production_contracts.permits_route_scope(plan, 'overseas')
    with pytest.raises(MuliuCallContractError):
        production_contracts.validate(plan)  # No asset proof at this boundary.
    center = MuliuStep(**production_contracts.compile_step('reset-overseas-gvg-start-time', {}, '还原'))
    mixed = MuliuPlan('混合', [step, center], route_scope='overseas')
    assert not production_contracts.uses_ordinary_server_routing(mixed)
    with pytest.raises(MuliuCallContractError):
        production_contracts.validate(mixed)


@pytest.mark.parametrize("name, params, expected, route_scope", [
    ("merge-single-source-single-target",
     {"scenario": "4001", "target_server_id": 7011, "season": 1, "source_server_id": 7010},
     ["7010", "7011", "1", "4001"], None),
    ("merge-single-source-two-targets",
     {"second_target_server_id": "7012", "scenario": 4001, "first_target_server_id": "7011",
      "season": "1", "source_server_id": "7010"},
     ["7010", "7011", "7012", "1", "4001"], None),
    ("merge-two-sources-single-target",
     {"second_scenario": 4002, "source_server_id": 7010, "target_server_id": 7011,
      "scenario": 4001, "season": 1, "second_season": 2, "second_source_server_id": 7012},
     ["7010", "7011", "1", "4001", "--also", "7012", "2", "4002"], None),
    ("basic-overseas-cluster-4-ctime", {}, ["4", "ctime"], "overseas"),
])
def test_compile_and_extract_named_fixed_steps(production_contracts, name, params, expected, route_scope):
    compiled = production_contracts.compile_step(name, params, "执行")
    step = MuliuStep(**compiled)
    assert step.args == expected
    production_contracts.validate(MuliuPlan("执行", [step], route_scope=route_scope))
    named = production_contracts.extract_named_step(step)
    assert named == {"contract": name, "params": {key: str(value) for key, value in params.items()}, "description": "执行"}
    assert production_contracts.compile_step(named["contract"], named["params"], named["description"]) == compiled


@pytest.mark.parametrize("name", ["missing", "Basic-server-info", "basic-server-info ", None, [], 1])
def test_compile_step_requires_exact_contract_name(production_contracts, name):
    with pytest.raises(MuliuCallContractError, match="未知调用合同"):
        production_contracts.compile_step(name, {"server_id": "7010"}, "查询")


@pytest.mark.parametrize("params, error", [
    ({}, "缺少：server_id"),
    ({"server_id": 7010, "unexpected": 2}, "多余：unexpected"),
    ([], "params 必须是 JSON 对象"),
    (None, "params 必须是 JSON 对象"),
])
def test_compile_step_requires_exact_param_keys(production_contracts, params, error):
    with pytest.raises(MuliuCallContractError, match=error):
        production_contracts.compile_step("basic-server-info", params, "查询")
    with pytest.raises(MuliuCallContractError, match="多余：server_id"):
        production_contracts.compile_step("basic-overseas-cluster-4-ctime", {"server_id": 4}, "查询")


@pytest.mark.parametrize("value", [True, False, None, [], {}, "", " \t", float("nan"), float("inf"), -float("inf"), "a" * 1025])
def test_compile_step_rejects_invalid_scalar_values(production_contracts, value):
    with pytest.raises(MuliuCallContractError, match=r"params\.server_id"):
        production_contracts.compile_step("basic-server-info", {"server_id": value}, "查询")


def test_compile_args_stringifies_finite_numbers_and_keeps_string_content(production_contracts):
    contract = production_contracts.contract_by_name("basic-server-info")
    for value in (7010, 1.25):
        assert contract.compile_args({"server_id": value}) == contract.compile_args({"server_id": str(value)})
    assert contract.compile_args({"server_id": " 007010 "}) == [" 007010 "]
    assert contract.compile_args({"server_id": "1" * 1024}) == ["1" * 1024]


@pytest.mark.parametrize("tables", [["B"], ["B", "C"], ["B"] * 11])
def test_compile_and_extract_repeating_hotfix(production_contracts, tables):
    name = "hotfix-threshold-apply-multi-table"
    params = dict(server_id="7010", field="Limit", table="A", table2=tables, value="1", patch_type="scene")
    step = MuliuStep(**production_contracts.compile_step(name, params, "热更"))
    middle = [arg for table in tables for arg in ("--table", table)]
    assert step.args == ["-s", "7010", "-k", "Limit", "--table", "A", *middle, "-v", "1", "--patch-type", "scene"]
    production_contracts.validate(MuliuPlan("热更", [step]))
    assert production_contracts.extract_named_step(step) == {"contract": name, "params": params, "description": "热更"}


@pytest.mark.parametrize("table, table2, error", [
    ("A", [], "table2 必须是非空数组"),
    ("A", "B", "table2 必须是非空数组"),
    ("A", ["B"] * 12, "args 最多允许 32 项"),
    ("A", [True], r"params\.table2\[0\]"),
    (["A"], ["B"], r"params\.table 必须是字符串或数字"),
])
def test_compile_repeat_rejects_invalid_bindings(production_contracts, table, table2, error):
    params = dict(server_id="7010", field="Limit", table=table, table2=table2, value="1", patch_type="scene")
    with pytest.raises(MuliuCallContractError, match=error):
        production_contracts.compile_step("hotfix-threshold-apply-multi-table", params, "热更")


@pytest.mark.parametrize('extra, scenarios', [
    ({}, ['auto', 'auto']), ({'scenario_id': 'auto'}, ['auto', 'auto']),
    ({'scenario_id': [16]}, ['16', '16']), ({'scenario_id': [17, 16]}, ['17', '16']),
])
def test_match_preview_normalizes_only_its_optional_repeat(production_contracts, extra, scenarios):
    name = 'preview-overseas-season-match'
    params = dict(target_id=501201, next_server_id=[5013, 5012], **extra)
    step = MuliuStep(**production_contracts.compile_step(name, params, '预检'))
    assert step.args == ['preview-match', '501201', '5013', scenarios[0], '5012', scenarios[1]]
    production_contracts.validate(MuliuPlan('预检', [step], route_scope='overseas'))
    assert production_contracts.extract_named_step(step)['params']['scenario_id'] == scenarios
    assert params == dict(target_id=501201, next_server_id=[5013, 5012], **extra)


@pytest.mark.parametrize('scenarios', [[], None, [16, 17, 18], ['auto', 16], [0], ['none']])
def test_match_preview_rejects_invalid_bindings(production_contracts, scenarios):
    params = dict(target_id=501201, next_server_id=[5013, 5012], scenario_id=scenarios)
    with pytest.raises(MuliuCallContractError):
        step = MuliuStep(**production_contracts.compile_step('preview-overseas-season-match', params, '预检'))
        production_contracts.validate(MuliuPlan('预检', [step], route_scope='overseas'))


@pytest.mark.parametrize('extra', [{}, {'scenario_id': ['auto', 'auto']}, {'scenario_id': [16]},
                                   {'scenario_id': [16, 16], 'signature': 'short'}])
def test_match_apply_requires_explicit_pairs_and_signature(production_contracts, extra):
    params = dict(target_id=501201, next_server_id=[5013, 5012], signature='a' * 64)
    with pytest.raises(MuliuCallContractError):
        step = MuliuStep(**production_contracts.compile_step('apply-overseas-season-match', params | extra, '提交'))
        production_contracts.validate(MuliuPlan('提交', [step], route_scope='overseas'))


@pytest.mark.parametrize('mode', ['preview', 'apply'])
def test_duration_contract_is_narrow_and_reversible(production_contracts, mode):
    name = f'{mode}-overseas-season-durations'
    contract = production_contracts.contract_by_name(name)
    assert contract.is_overseas_season() and not contract.allows_scoped_write()
    params = dict(target_id='6010', stage_id=['6', '7'], duration=['600', '300'])
    if mode == 'apply':
        params['signature'] = 'a' * 64
    step = MuliuStep(**production_contracts.compile_step(name, params, '时长'))
    assert step.args == [mode + '-durations', '6010', '6', '600', '7', '300'] + (['a' * 64] if mode == 'apply' else [])
    plan = MuliuPlan('时长', [step], route_scope='overseas')
    production_contracts.validate(plan)
    assert production_contracts.is_read_only(plan) == (mode == 'preview')
    assert production_contracts.extract_named_step(step)['params'] == params
    for scope in (None, 'cn'):
        with pytest.raises(MuliuCallContractError):
            production_contracts.validate(MuliuPlan('时长', [step], route_scope=scope))


@pytest.mark.parametrize('stages, seconds', [
    ([], []), ([6, 7], [1]), ([1], [0]), ([9], [0]), (['06'], [0]), ([6, 6], [1, 2]),
    ([6], [-1]), ([6], [100000000]), ([6], ['10分钟']), ([6], ['1.5']), ([6], [True]),
])
def test_duration_contract_rejects_invalid_pairs(production_contracts, stages, seconds):
    params = dict(target_id=601001, stage_id=stages, duration=seconds)
    with pytest.raises(MuliuCallContractError):
        step = MuliuStep(**production_contracts.compile_step('preview-overseas-season-durations', params, '预检'))
        production_contracts.validate(MuliuPlan('预检', [step], route_scope='overseas'))


def test_compile_and_extract_repeat_with_multiple_variables_zips_by_index():
    contract = MuliuCallContract(
        name="pairs", path="/pairs", args=("head", "--item", "{item}", "{count}", "tail"),
        variable_patterns={"item": re.compile(r"[A-Z]"), "count": re.compile(r"\d+")},
        runner="bash", risk="read", repeat=("--item", "{item}", "{count}"),
    )
    args = contract.compile_args({"count": [1, 2], "item": ["B", "A"]})
    assert args == ["head", "--item", "B", "1", "--item", "A", "2", "tail"]
    assert contract.extract_params(MuliuStep("/pairs", args, "执行")) == {"item": ["B", "A"], "count": ["1", "2"]}
    with pytest.raises(MuliuCallContractError, match="必须等长"):
        contract.compile_args({"item": ["A", "B"], "count": [1]})


def test_extract_named_step_requires_unique_match_and_consistent_binding():
    contract = MuliuCallContract(
        name="pair", path="/pair", args=("{x}", "{x}"), variable_patterns={"x": re.compile(r"\d+")},
        runner="bash", risk="read",
    )
    consistent = MuliuStep("/pair", ["1", "1"], "执行")
    with pytest.raises(MuliuCallContractError, match="无法唯一匹配"):
        MuliuCallContracts(1, (contract, contract)).extract_named_step(consistent)
    with pytest.raises(MuliuCallContractError, match="值不一致"):
        contract.extract_params(MuliuStep("/pair", ["1", "2"], "执行"))
    assert contract.extract_params(consistent) == {"x": "1"}
