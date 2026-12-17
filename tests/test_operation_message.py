from src.muliu_executor import MuliuExecutionResult, MuliuStepResult
from src.muliu_plan import MuliuPlan, MuliuStep
from src.operation_message import (
    build_execution_status_card,
    build_job_failure_card,
    build_plan_confirmation_card,
    format_execution_result,
    format_plan_for_confirmation,
    mask_sensitive_operation_data,
)


def test_confirmation_hides_script_root_from_script_name():
    plan = MuliuPlan(
        summary="查询服务器信息",
        steps=[
            MuliuStep(
                path="/home/serverGeneralScript/script_helper/get_db_host.sh",
                args=["2003"],
                description="查询数据库地址",
            )
        ],
    )

    message = format_plan_for_confirmation(plan, "确认执行 ABC123")

    assert "脚本：script_helper/get_db_host.sh" in message
    assert "/home/serverGeneralScript" not in message


def test_execution_result_hides_script_root_from_script_name():
    result = MuliuExecutionResult(
        summary="查询服务器信息",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="查询基础信息",
                path="/home/serverGeneralScript/basic_info.sh",
                args=["2003"],
                succeeded=True,
                log="server info",
            )
        ],
    )

    message = format_execution_result(result)

    assert "脚本：basic_info.sh" in message
    assert "/home/serverGeneralScript" not in message


def test_successful_basic_info_result_hides_muliu_wrapper_metadata():
    result = MuliuExecutionResult(
        summary="查询 6000 服当前剧本",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="查询 6000 服当前剧本配置",
                path="/home/serverGeneralScript/basic_info.sh",
                args=["6000"],
                succeeded=True,
                log="""MULIU_RUN_VERSION: opaque-version
WORKSPACE_PATH: ../muliu_ws/workspace
TASK_ID: 89
START
bash ../../code/ok_/muliu_ai_ops.sh omitted
Running
AI_OP_START task_id=89 path=/home/serverGeneralScript/basic_info.sh
NSLG_HOSTNUM = 6000 -- 逻辑服编号
NSLG_SEASON = 3 --赛季
NSLG_SCENARIO = 2003 --剧本
************************
当前代码版本:
hk_noversion_260904
************************
开服时间 /data/app/game-server/server_common/Debug_ServerStartTime.lua 时间戳/时间如下：
1790820000 -> 2026-10-01 10:00:00
************************
开启中的skynet服务器进程组为:game
zone
************************
开服成功
AI_OP_END status=success
END""",
            )
        ],
    )

    message = format_execution_result(result)

    assert "查询结果：" in message
    assert "NSLG_SCENARIO = 2003 --剧本" in message
    assert "当前代码版本:\nhk_noversion_260904" in message
    assert "开服成功" in message
    assert "MULIU_RUN_VERSION" not in message
    assert "WORKSPACE_PATH" not in message
    assert "TASK_ID" not in message
    assert "AI_OP_START" not in message
    assert "AI_OP_END" not in message
    assert "************************" not in message


def test_successful_startup_diagnostic_hides_muliu_wrapper_metadata():
    result = MuliuExecutionResult(
        summary="检查 5000 服起服失败原因",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="读取 5000 服固定启动日志中的近期异常信号",
                path="/home/serverGeneralScript/server_log_query.py",
                args=["--server-id", "5000", "--profile", "startup_errors", "--max-lines", "50"],
                succeeded=True,
                log="""MULIU_RUN_VERSION: opaque-version
WORKSPACE_PATH: ../muliu_ws/workspace
TASK_ID: 89
START
AI_OP_START task_id=89 path=/home/serverGeneralScript/server_log_query.py
LOG_QUERY_PROFILE=startup_errors
===== 近期启动异常信号 =====
startup_log_match: game_6 start fail: scenario bootstrap error
LOG_QUERY_STATUS=OK
AI_OP_END status=success
END""",
            )
        ],
    )

    message = format_execution_result(result)

    assert "诊断结果：" in message
    assert "startup_log_match: game_6 start fail: scenario bootstrap error" in message
    assert "LOG_QUERY_STATUS=OK" in message
    assert "MULIU_RUN_VERSION" not in message
    assert "WORKSPACE_PATH" not in message
    assert "AI_OP_START" not in message
    assert "AI_OP_END" not in message


def test_execution_result_shows_submitted_result_unknown_without_claiming_failure():
    result = MuliuExecutionResult(
        summary="启动 5000 服",
        step_results=[],
        result_unknown_reason="受控 Muliu 任务在 1800 秒内未返回脚本终态；操作可能仍在运行，请勿重复确认或重试",
    )

    message = format_execution_result(result)

    assert message.startswith("⏳ 已提交，结果尚未核验：启动 5000 服")
    assert "请勿重复确认或重试同一操作。" in message
    assert "❌ 执行失败" not in message
    assert "Muliu 尚未开始执行任何步骤。" not in message


def test_execution_result_numbers_post_start_verification_as_second_result():
    result = MuliuExecutionResult(
        summary="启动 5000 服",
        step_results=[
            MuliuStepResult(1, "启动 5000 服", "/home/serverGeneralScript/start", ["5000"], True, "ok"),
            MuliuStepResult(1, "核验 5000 服是否起服成功", "/home/serverGeneralScript/basic_info.sh", ["5000"], True, "开服成功"),
        ],
    )

    message = format_execution_result(result)

    assert "1/2 ✅ 启动 5000 服" in message
    assert "2/2 ✅ 核验 5000 服是否起服成功" in message


def test_confirmation_formats_ordered_plan_with_each_script_and_argument_list():
    plan = MuliuPlan(
        summary="清档 5000 服并改为赛季 10、剧本 5",
        steps=[
            MuliuStep("/home/serverGeneralScript/clear", ["5000"], "清档 5000 服"),
            MuliuStep(
                "/home/serverGeneralScript/modify_game_config.sh",
                ["5000", "10", "5"],
                "将 5000 服改为赛季 10、剧本 5",
            ),
        ],
    )

    message = format_plan_for_confirmation(plan, "确认执行 ABC123")

    assert "1/2 清档 5000 服" in message
    assert "脚本：clear\n参数：5000" in message
    assert "2/2 将 5000 服改为赛季 10、剧本 5" in message
    assert "脚本：modify_game_config.sh\n参数：5000 10 5" in message


def test_confirmation_card_uses_only_pending_plan_identity_in_button_values():
    plan = MuliuPlan(
        summary="关闭 5000 服",
        steps=[MuliuStep("/home/serverGeneralScript/shutdown", ["5000"], "关闭 5000 服")],
    )

    card = build_plan_confirmation_card(
        plan,
        request_message_id="om_request",
        confirmation_token="ABC123",
    )

    actions = card["elements"][-1]["actions"]
    summary_value = actions[0]["value"]
    logs_value = actions[1]["value"]
    cancel_value = actions[2]["value"]
    assert summary_value == {
        "action": "confirm_operation",
        "result_display": "summary",
        "request_message_id": "om_request",
        "confirmation_token": "ABC123",
    }
    assert logs_value == {
        "action": "confirm_operation",
        "result_display": "summary_with_logs",
        "request_message_id": "om_request",
        "confirmation_token": "ABC123",
    }
    assert cancel_value == {
        "action": "cancel_operation",
        "request_message_id": "om_request",
        "confirmation_token": "ABC123",
    }
    assert "/home/serverGeneralScript/shutdown" not in str(summary_value)
    assert "/home/serverGeneralScript/shutdown" not in str(logs_value)
    assert "5000" not in str(summary_value)
    assert "5000" not in str(logs_value)


def test_confirmation_card_displays_derived_route_without_putting_it_in_button_values():
    plan = MuliuPlan(
        summary="查询 2003 服基础信息",
        steps=[MuliuStep("/home/serverGeneralScript/basic_info.sh", ["2003"], "查询基础信息")],
    )

    card = build_plan_confirmation_card(
        plan,
        request_message_id="om_request",
        confirmation_token="ABC123",
        route_label="国服",
        route_identifier="route-cn",
    )

    assert card["elements"][1]["text"]["content"] == "目标环境：国服\n受控路由：route-cn"
    assert "route-cn" not in str(card["elements"][-1]["actions"])


def test_execution_status_card_has_no_action_controls():
    card = build_execution_status_card(
        MuliuExecutionResult(summary="启动 5000 服", step_results=[])
    )

    assert card["header"]["template"] == "green"
    assert "action" not in str(card["elements"])


def test_execution_result_marks_returned_dispatcher_failure_as_failed_step():
    result = MuliuExecutionResult(
        summary="核对日志诊断入口",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="查询 6000 服基础信息",
                path="/home/serverGeneralScript/basic_info.sh",
                args=["6000"],
                succeeded=False,
                log="AI_OP_END status=failed error=脚本执行失败，exit_code=1",
            )
        ],
        failed_step_number=1,
        failure_reason="脚本执行失败，exit_code=1",
    )

    message = format_execution_result(result)

    assert "❌ 执行失败：核对日志诊断入口" in message
    assert "1/1 ❌ 查询 6000 服基础信息" in message
    assert "AI_OP_END status=failed" in message
    assert "失败详情：" in message


def test_failed_log_masks_before_tail_cut_and_success_still_keeps_head():
    result = MuliuExecutionResult(
        "合服",
        [
            MuliuStepResult(1, "清服", "clear", [], True, "清服开头" + "x" * 5100 + "清服末尾"),
            MuliuStepResult(2, "合服", "merge", [], False,
                            "AI_OP_START\n合服开头" + "y" * 5100 + "\npassword=" + "private" * 600
                            + "\n" + "进度" * 1800 + "\nERROR: duplicate key\nAI_OP_END status=failed\nEND"),
        ],
        failed_step_number=2, failure_reason="exit_code=1",
    )
    message = format_execution_result(result)
    assert "清服开头" in message and "清服末尾" not in message
    failure = message.split("失败详情：\n")[1]
    assert len(failure) <= 3500 and "省略前文" in failure
    assert "合服开头" not in failure and "private" not in failure
    assert failure.endswith("ERROR: duplicate key")


def test_failure_excerpt_is_plain_clean_redacted_and_bounded_with_resume():
    log = ("AI_OP_START\n" + "\n".join(f"line-{i}" for i in range(30))
           + "\n\x1b[31mpass\x1b[0mword=test-secret\n10.1.2.3\n\n\x1b[0m\n"
           + "ERROR: <at>all</at>\nAI_OP_END status=failed\nEND")
    result = MuliuExecutionResult(
        "核验", [MuliuStepResult(1, "启动", "start", [], True, "启动成功"),
                 MuliuStepResult(1, "核验", "verify", [], False, log)],
        failed_step_number=1, failure_reason="核验失败",
    )
    resume = {"steps": ["后续"], "from_step": 2, "request_message_id": "om", "confirmation_token": "c"}
    card = build_execution_status_card(result, resume=resume)
    block = card["elements"][4]["text"]
    assert block["tag"] == "plain_text" and card["elements"][-1]["tag"] == "action"
    heading, *lines = block["content"].splitlines()
    assert heading == "失败日志片段（末尾）" and len(lines) == 18
    assert lines[0] == "line-15" and lines[-1] == "ERROR: <at>all</at>"
    assert "password=[已脱敏]" in lines and "[内部主机]" in lines
    assert all(value not in str(card) for value in ("test-secret", "10.1.2.3", "启动成功", "AI_OP_", "\\x1b"))

    long_result = MuliuExecutionResult(
        "合服", [MuliuStepResult(1, "合服", "merge", [], False, "x" * 2000 + "ERROR")], failed_step_number=1,
    )
    excerpt = build_execution_status_card(long_result)["elements"][-1]["text"]["content"].split("\n", 1)[1]
    assert len(excerpt) <= 1000 and excerpt.endswith("ERROR")


def test_failure_excerpt_omitted_for_empty_noise_success_or_unknown():
    for log in ("", "\n  \x1b[31m\x1b[0m\n", "START\nAI_OP_START\n***\nEND"):
        step = MuliuStepResult(1, "清服", "clear", [], False, log)
        card = build_execution_status_card(MuliuExecutionResult("清服", [step], failed_step_number=1))
        assert "失败日志片段" not in str(card) and "无额外输出日志" not in str(card)
    good = MuliuStepResult(1, "清服", "clear", [], True, "成功输出")
    for result in (MuliuExecutionResult("清服", [good]),
                   MuliuExecutionResult("清服", [good], result_unknown_reason="待核验"),
                   MuliuExecutionResult("合服", [good], failed_step_number=2)):
        card = build_execution_status_card(result)
        assert "失败日志片段" not in str(card) and "成功输出" not in str(card)


def test_successful_batch_query_hides_muliu_wrapper_metadata():
    raw_muliu_log = """MULIU_RUN_VERSION: 3d62564e-90cc-47e9-8ac1-8aededab74b7
WORKSPACE_PATH: ../muliu_ws/workspace
CODE_PATH: ../muliu_ws/workspace/code
RUN_SCRIPT: ok_/muliu_ai_ops.sh
TASK_WORKSPACE_PATH: ../muliu_ws/workspace/taskDir/task_89
ARGS_FILE_PATH: args/s_11_0_0_261009_152047_40
OUT_PUT_LOG_FILE: log/step_11_param_0/run_0_261009_152047_39.log
TASK_TO_CODE_PATH: ../../code
TASK_ID: 89
PYTHON_CODE_ROOT: /data/app/muliu_ws/workspace/code
/data/app/muliu_ws/workspace/taskDir/task_89
START
bash ../../code/ok_/muliu_ai_ops.sh
Running
AI_OP_START task_id=89 path=/home/serverGeneralScript/batch_server_query.py
AI_OP_START
============================================================
【批量查询】海外所有DEV环境
目标服务器：5000、5001、6000、6001（共 4 台）
------------------------------------------------------------
汇总状态：全部成功（4/4）｜ 代码版本完全一致：hk_noversion_260928
------------------------------------------------------------
服号     | 状态 | IP主机           | 版本信息 / 错误详情
------------------------------------------------------------
5000     | ✅   | 10.202.28.150    | hk_noversion_260928
5001     | ✅   | 10.202.28.144    | hk_noversion_260928
============================================================
AI_OP_END status=success
END
AI_OP_END status=success
END"""
    result = MuliuExecutionResult(
        summary="批量查询海外所有DEV环境服务器代码版本",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="并发查询 5000、5001、6000、6001 服务器代码版本",
                path="/home/serverGeneralScript/batch_server_query.py",
                args=["--servers", "5000,5001,6000,6001", "--label", "海外所有DEV环境"],
                succeeded=True,
                log=raw_muliu_log,
            )
        ],
    )

    message = format_execution_result(result)

    assert "执行结果：" in message
    assert "【批量查询】海外所有DEV环境" in message
    assert "汇总状态：全部成功（4/4）" in message
    assert "5000     | ✅" in message
    assert "MULIU_RUN_VERSION" not in message
    assert "WORKSPACE_PATH" not in message
    assert "AI_OP_START" not in message
    assert "AI_OP_END" not in message
    assert "bash ../../code/" not in message
    assert "Running" not in message
    assert "10.202.28.150" not in message
    assert "[内部主机]" in message


def test_masks_sensitive_operation_data_before_external_output():
    text = """password=super-secret
Authorization: Bearer bearer-secret
Cookie: session=secret-cookie
mysql://root:db-secret@10.202.28.45:3306/game
DATABASE_URL: postgresql://admin:pg-secret@192.168.1.10:5432/game
loaded /data/app/muliu_ws/workspace/.env
正常业务输出"""

    masked = mask_sensitive_operation_data(text)

    for secret in ("super-secret", "bearer-secret", "secret-cookie", "db-secret", "pg-secret", "10.202.28.45", "192.168.1.10", "/data/app"):
        assert secret not in masked
    assert "[已脱敏]" in masked
    assert "[数据库连接已脱敏]" in masked
    assert "[敏感配置行已脱敏]" in masked
    assert "正常业务输出" in masked


def test_successful_cc_patch_result_hides_muliu_wrapper_metadata():
    raw_muliu_log = """MULIU_RUN_VERSION: 83680c2e-830b-4185-afc5-102446956442
WORKSPACE_PATH: ../muliu_ws/workspace
CODE_PATH: ../muliu_ws/workspace/code
RUN_SCRIPT: ok_/muliu_ai_ops.sh
TASK_WORKSPACE_PATH: ../muliu_ws/workspace/taskDir/task_89
ARGS_FILE_PATH: args/s_11_0_0_261009_190723_47
OUT_PUT_LOG_FILE: log/step_11_param_0/run_0_261009_190724_46.log
TASK_TO_CODE_PATH: ../../code
TASK_ID: 89
PYTHON_CODE_ROOT: /data/app/muliu_ws/workspace/code
/data/app/muliu_ws/workspace/taskDir/task_89
START
bash ../../code/ok_/muliu_ai_ops.sh
Running
AI_OP_START task_id=89 path=/home/serverGeneralScript/cc_patch.py
命令执行成功:
命令执行成功: {
  "version": "hk_noversion_260928",
  "dev_start": 0,
  "publish_start": 1,
  "list": {
    "0": {
      "patch_type": "client_avatar",
      "order": 0,
      "file": "client_avatar_patch_0.lua"
    }
  }
}
类型 client_avatar 所有文件均存在
AI_OP_END status=success
END"""
    result = MuliuExecutionResult(
        summary="查询 5001 服当前 Patch 列表",
        step_results=[
            MuliuStepResult(
                step_number=1,
                description="查询 5001 服当前 Patch 列表并检查缺失文件",
                path="/home/serverGeneralScript/cc_patch.py",
                args=["-s", "5001", "-ck"],
                succeeded=True,
                log=raw_muliu_log,
            )
        ],
    )

    message = format_execution_result(result)

    assert "执行结果：" in message
    assert '"version": "hk_noversion_260928"' in message
    assert "类型 client_avatar 所有文件均存在" in message
    assert "MULIU_RUN_VERSION" not in message
    assert "WORKSPACE_PATH" not in message
    assert "CODE_PATH" not in message
    assert "TASK_ID" not in message
    assert "AI_OP_START" not in message
    assert "AI_OP_END" not in message
    assert "bash ../../code/" not in message
    assert "Running" not in message
    assert "START" not in message
    assert "END" not in message


def test_job_failure_card_is_red_and_actionable():
    card = build_job_failure_card("Server error '520 <none>' for url 'https://cli.example.com/v1/chat/completions'")

    assert card["header"]["template"] == "red"
    assert card["header"]["title"]["content"] == "任务未能执行"
    body = str(card["elements"])
    assert "AI 服务暂时不可用" in body
    assert "请稍后重新发送原消息" in body
    assert "详细错误已记入服务日志" in body


def test_job_failure_card_never_echoes_the_raw_exception():
    raw = "Server error '520 <none>' for url 'https://user:pass@10.0.0.5/v1/chat/completions'"
    body = str(build_job_failure_card(raw)["elements"])

    assert "10.0.0.5" not in body
    assert "user:pass" not in body
    assert "10.0.0.5" not in str(build_job_failure_card(raw))
    assert "https://" not in body


def test_job_failure_card_classifies_common_failures():
    assert "请求超时" in str(build_job_failure_card("The read operation timed out")["elements"])
    assert "鉴权失败" in str(build_job_failure_card("401 Unauthorized")["elements"])
    assert "拒绝了该请求" in str(build_job_failure_card("400 Bad Request")["elements"])
    assert "无法连接" in str(build_job_failure_card("ConnectError: connection refused")["elements"])
    assert "内部错误" in str(build_job_failure_card("ValueError: unexpected shape")["elements"])


def test_job_failure_card_hides_internal_paths_and_credentials():
    body = str(build_job_failure_card("boom")["elements"])

    assert "/home/serverGeneralScript" not in body
    assert "route-cn" not in body




def test_execution_status_card_renders_markdown_but_escapes_tags():
    from src.muliu_executor import MuliuExecutionResult as _Result
    from src.operation_message import build_execution_status_card as _card

    result = _Result("查询", [])
    card = _card(result, detail='**服务器**：2007\n<at user_id="all"></at>')
    text = card["elements"][2]["text"]

    assert text["tag"] == "lark_md"
    assert "**服务器**" in text["content"]
    assert "<at" not in text["content"] and "&lt;at" in text["content"]


def test_masks_cloud_database_hosts_printed_by_scripts():
    from src.operation_message import mask_sensitive_operation_data as _mask

    text = _mask("Database(MongoClient(host=['dds-3ns5abc.mongodb.rds.aliyuncs.com:3717'], document_class=dict), 'nslg_game_500101')\nredis r-abc.redis.rds.aliyuncs.com:6379")

    assert "aliyuncs.com" not in text and "dds-3ns5abc" not in text
    assert "MongoClient(host=[数据库主机]" in text
    assert "nslg_game_500101" in text
