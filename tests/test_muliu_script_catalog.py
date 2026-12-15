import json
from pathlib import Path

import pytest

from src.muliu_plan import MuliuPlan, MuliuStep
from src.muliu_routing import MuliuPlanRouteResolver
from src.muliu_script_catalog import MuliuCallContractError, MuliuScriptCatalog, parse_call_contracts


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
        ("starttime", ["4", "ctime", "--backup", "yes"], "overseas"),
    ],
)
def test_overseas_cluster_4_registration_is_only_for_explicit_read_only_time_query(path, args, scope):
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
