"""Format Muliu operation plans and outcomes for Feishu text replies."""

from __future__ import annotations

import re

from .gmt_season import is_gmt_season_apply
from .muliu_executor import MuliuExecutionResult, MuliuStepResult
from .muliu_plan import MuliuPlan


MAX_LOG_CHARS = 3500
_NO_LOG = "（无额外输出日志）"
_ANSI_ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[@-_]")
SCRIPT_ROOT = "/home/serverGeneralScript"
BASIC_INFO_SCRIPT_PATH = "{}/basic_info.sh".format(SCRIPT_ROOT)
SERVER_LOG_QUERY_SCRIPT_PATH = "{}/server_log_query.py".format(SCRIPT_ROOT)
BATCH_SERVER_QUERY_SCRIPT_PATH = "{}/batch_server_query.py".format(SCRIPT_ROOT)
_INTERNAL_IP_PATTERN = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"
)
_SENSITIVE_VALUE_PATTERN = re.compile(
    r"(?im)([\"']?(?:api[_-]?key|access[_-]?token|auth(?:orization)?|bearer|cookie|csrf(?:[_-]?token)?|"
    r"password|passwd|pwd|secret|username|user(?:name)?|database(?:_url)?|db(?:_url)?|"
    r"connection(?:_string)?|dsn|token|密码|口令|密钥|令牌|凭据|连接串|数据库连接)[\"']?\s*[:=]\s*)"
    r"[^\r\n,;]+"
)
_BEARER_TOKEN_PATTERN = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_COOKIE_HEADER_PATTERN = re.compile(r"(?im)^\s*(?:set-)?cookie\s*:\s*.*$")
_DATABASE_CONNECTION_PATTERN = re.compile(
    r"(?i)\b(?:jdbc:)?(?:mysql|postgres(?:ql)?|mongodb(?:\+srv)?|redis|amqp|mssql|oracle)://[^\s'\"`]+"
)
# Cloud database hosts printed by scripts, e.g. MongoClient(host=['dds-x.mongodb.rds.aliyuncs.com:3717']).
_DATABASE_HOST_LIST_PATTERN = re.compile(r"(?i)\b(MongoClient\(host=)\[[^\]]*\]")
_DATABASE_HOST_PATTERN = re.compile(
    r"(?i)\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?:rds|mongodb|redis|kvstore|polardb|dds)\.aliyuncs\.com(?::\d+)?"
)
# Internal domains and server host names that leak via error pages / script output.
_INTERNAL_DOMAIN_PATTERN = re.compile(r"(?i)\b(?:https?://)?[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.newslg\.com(?::\d+)?(?:/[^\s<>\"']*)?")
_INTERNAL_HOSTNAME_PATTERN = re.compile(r"(?i)\bnslg-ali-[a-z0-9-]+")
_URL_CREDENTIAL_PATTERN = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/@:]+(?::[^\s/@]*)?@", re.IGNORECASE)
_SENSITIVE_CONFIG_LINE_PATTERN = re.compile(
    r"(?im)^.*(?:config\.ini|(?<![A-Za-z0-9_-])\.env(?:\.[A-Za-z0-9_-]+)?|settings\.ini).*$"
)
_RUNTIME_PATH_PATTERN = re.compile(r"(?:[A-Za-z]:)?/(?:data/app|home|var|tmp|opt)/[^\s'\"`]+")
_EXECUTION_WRAPPER_PREFIXES = (
    "MULIU_RUN_VERSION:",
    "WORKSPACE_PATH:",
    "CODE_PATH:",
    "RUN_SCRIPT:",
    "TASK_WORKSPACE_PATH:",
    "ARGS_FILE_PATH:",
    "OUT_PUT_LOG_FILE:",
    "TASK_TO_CODE_PATH:",
    "TASK_ID:",
    "PYTHON_CODE_ROOT:",
    "/data/app/muliu_ws",
    "AI_OP_START",
    "AI_OP_END",
)


def _display_arguments(step) -> str:
    args = [*step.args[:-1], "[已隐藏]"] if is_gmt_season_apply(step) else step.args
    return " ".join(args) if args else "（无）"


def format_plan_for_confirmation(plan: MuliuPlan, confirmation_text: str) -> str:
    """Format the legacy text confirmation instruction.

    New operation plans use :func:`build_plan_confirmation_card`; this remains for
    existing text confirmation messages and local diagnostic tools.
    """
    lines = [
        "⚠️ 待确认的测试服操作：{}".format(plan.summary),
        "",
    ]
    for step_number, step in enumerate(plan.steps, start=1):
        lines.extend([
            "{}/{} {}".format(step_number, len(plan.steps), step.description),
            "脚本：{}".format(_display_script_path(step.path)),
            "参数：{}".format(_display_arguments(step)),
            "",
        ])
    lines.extend([
        "若确认执行，请在本群发送：",
        confirmation_text,
        "未收到正确确认文本时，不会调用 Muliu。",
    ])
    return "\n".join(lines)


def build_plan_confirmation_card(
    plan: MuliuPlan,
    *,
    request_message_id: str,
    confirmation_token: str,
    route_label: str = "",
    route_identifier: str = "",
    detail: str = "",
) -> dict[str, object]:
    """Build a card whose buttons only identify a stored pending plan.

    The card never carries script paths or arguments as executable callback data.
    The server re-loads and validates the persisted plan before any Muliu submission.
    """
    elements: list[dict[str, object]] = [
        {
            "tag": "div",
            "text": {"tag": "plain_text", "content": plan.summary},
        },
    ]
    if route_label or route_identifier:
        elements.append({
            "tag": "div",
            "text": {
                "tag": "plain_text",
                "content": "目标环境：{}\n受控路由：{}".format(
                    route_label or "（未确定）",
                    route_identifier or "（未确定）",
                ),
            },
        })
    if detail:
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": detail}})
    elements.append({"tag": "hr"})
    for step_number, step in enumerate(plan.steps, start=1):
        elements.append({
            "tag": "div",
            "text": {
                "tag": "plain_text",
                "content": "{}/{} {}\n脚本：{}\n参数：{}".format(
                    step_number,
                    len(plan.steps),
                    step.description,
                    _display_script_path(step.path),
                    _display_arguments(step),
                ),
            },
        })
    callback_reference = {
        "request_message_id": request_message_id,
        "confirmation_token": confirmation_token,
    }
    elements.extend([
        {"tag": "hr"},
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": "仅发起该请求的成员可以确认或取消。确认后将提交已展示的完整计划。",
                }
            ],
        },
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "type": "primary",
                    "text": {"tag": "plain_text", "content": "确认执行（仅摘要）"},
                    "value": {
                        "action": "confirm_operation",
                        "result_display": "summary",
                        **callback_reference,
                    },
                    "confirm": {
                        "title": {"tag": "plain_text", "content": "确认执行测试服操作"},
                        "text": {
                            "tag": "plain_text",
                            "content": "确认后会立即提交卡片中展示的操作计划；完成后仅更新卡片摘要。",
                        },
                    },
                },
                {
                    "tag": "button",
                    "type": "default",
                    "text": {"tag": "plain_text", "content": "确认执行并输出日志"},
                    "value": {
                        "action": "confirm_operation",
                        "result_display": "summary_with_logs",
                        **callback_reference,
                    },
                    "confirm": {
                        "title": {"tag": "plain_text", "content": "确认执行并输出日志"},
                        "text": {
                            "tag": "plain_text",
                            "content": "确认后会立即提交卡片中展示的操作计划；完成后会在群内回复执行明细。",
                        },
                    },
                },
                {
                    "tag": "button",
                    "type": "default",
                    "text": {"tag": "plain_text", "content": "取消"},
                    "value": {"action": "cancel_operation", **callback_reference},
                    "confirm": {
                        "title": {"tag": "plain_text", "content": "取消待确认操作"},
                        "text": {"tag": "plain_text", "content": "取消后不能恢复该待确认计划。"},
                    },
                },
            ],
        },
    ])
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "orange",
            "title": {"tag": "plain_text", "content": "待确认的测试服操作"},
        },
        "elements": elements,
    }


def build_operation_status_card(
    title: str,
    summary: str,
    detail: str,
    *,
    template: str,
) -> dict[str, object]:
    """Build a terminal or in-progress card without actionable controls."""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "plain_text", "content": mask_sensitive_operation_data(summary)}},
            {"tag": "hr"},
            # Detail may carry AI Markdown (bold, lists); render it, but neutralize tags.
            {"tag": "div", "text": {"tag": "lark_md", "content": _lark_md_safe(mask_sensitive_operation_data(detail))}},
        ],
    }


QA_FEEDBACK_ACTION = "qa_feedback"


def build_answer_card(title: str, body: str, request_message_id: str) -> dict[str, object]:
    """A knowledge answer with 👍 / 👎 buttons; the vote lands on the ops page 问答 review (no Muliu involved).

    The body is plain text on purpose: masked values such as ``10.***40`` must not turn into Markdown.
    """
    reference = {"action": QA_FEEDBACK_ACTION, "request_message_id": request_message_id}
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "turquoise", "title": {"tag": "plain_text", "content": title}},
        "elements": [
            {"tag": "div", "text": {"tag": "plain_text", "content": mask_sensitive_operation_data(body)[:6000]}},
            {"tag": "hr"},
            {
                "tag": "action",
                "actions": [
                    {"tag": "button", "type": "default", "text": {"tag": "plain_text", "content": "👍 有用"},
                     "value": {**reference, "vote": "up"}},
                    {"tag": "button", "type": "default", "text": {"tag": "plain_text", "content": "👎 没答对"},
                     "value": {**reference, "vote": "down"}},
                ],
            },
            {"tag": "note", "elements": [{"tag": "plain_text",
                                          "content": "没答对的会交给管理员纠正；纠正后，同样的问题会直接用正确答案。"}]},
        ],
    }


def _lark_md_safe(text: str) -> str:
    """Escape angle brackets so script/AI text cannot inject ``<at>``/``<font>`` tags."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def build_execution_warning_card(result: MuliuExecutionResult, *, detail: str) -> dict[str, object]:
    """Reviewed-template verdict: the query ran, but the server state is questionable.

    Used only for verified templates on read-only results; the persisted job
    state stays ``failed`` for audit.
    """
    card = build_operation_status_card(
        "测试服查询完成 · 服务器状态存疑",
        result.summary,
        detail,
        template="orange",
    )
    _append_failure_excerpt(card, result)
    return card


def build_execution_status_card(
    result: MuliuExecutionResult,
    *,
    detail: str = "",
    resume: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a terminal card with a bounded, auditable result summary."""
    if result.succeeded:
        return build_operation_status_card(
            "测试服操作已完成",
            result.summary,
            detail or "操作已完成，但未生成可展示的结果摘要。",
            template="green",
        )
    if result.result_unknown:
        return build_operation_status_card(
            "测试服操作结果尚未核验",
            result.summary,
            detail or "{}\n请勿重复确认或重试同一操作。".format(result.result_unknown_reason),
            template="yellow",
        )
    card = build_operation_status_card(
        "测试服操作执行失败",
        result.summary,
        detail or result.failure_reason,
        template="red",
    )
    _append_failure_excerpt(card, result)
    if resume is not None:
        card["elements"].extend(_resume_elements(resume))  # type: ignore[union-attr]
    return card


def _append_failure_excerpt(card: dict[str, object], result: MuliuExecutionResult) -> None:
    # Verification can share a step number with a successful start command.
    step = next((item for item in result.step_results if not item.succeeded), None)
    if step is None:
        return
    log = _format_step_log(step)
    if log == _NO_LOG:
        return
    excerpt = "\n".join(line.strip() for line in log.splitlines() if line.strip())
    excerpt = "\n".join(excerpt.splitlines()[-18:])[-1000:].strip()
    if excerpt:
        card["elements"].extend([  # type: ignore[union-attr]
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "plain_text", "content": "失败日志片段（末尾）\n" + excerpt}},
        ])


def _resume_elements(resume: dict[str, object]) -> list[dict[str, object]]:
    """Offer to continue steps that were proven never submitted (original requester only)."""
    steps = [str(item) for item in resume.get("steps", [])]  # type: ignore[union-attr]
    from_step = int(resume["from_step"])  # type: ignore[arg-type]
    listing = "\n".join("{}. {}".format(from_step + index, step) for index, step in enumerate(steps))
    return [
        {"tag": "hr"},
        {
            "tag": "note",
            "elements": [{
                "tag": "plain_text",
                "content": mask_sensitive_operation_data(
                    "第 {} 步未提交，前面的步骤已完成。可继续执行剩余步骤（仅原发起人、30 分钟内、限一次）：\n{}".format(
                        from_step, listing
                    )
                ),
            }],
        },
        {
            "tag": "action",
            "actions": [{
                "tag": "button",
                "type": "primary",
                "text": {"tag": "plain_text", "content": "继续执行剩余 {} 步".format(len(steps))},
                "value": {
                    "action": "resume_operation",
                    "request_message_id": str(resume["request_message_id"]),
                    "confirmation_token": str(resume["confirmation_token"]),
                },
                "confirm": {
                    "title": {"tag": "plain_text", "content": "继续执行剩余步骤"},
                    "text": {
                        "tag": "plain_text",
                        "content": "将从第 {} 步开始提交剩余 {} 步，已完成的步骤不会重复执行。".format(from_step, len(steps)),
                    },
                },
            }],
        },
    ]


def _describe_job_failure(error: str) -> str:
    """Map an internal exception to a short, actionable user-facing reason.

    The full exception stays in the service log; the card only carries a
    category the requester can act on, never raw transport or config details.
    """
    text = str(error)
    lowered = text.lower()
    if any(code in text for code in ("520", "521", "522", "524", "502", "503", "504")):
        return "AI 服务暂时不可用（上游网关返回异常）"
    if "timeout" in lowered or "timed out" in lowered:
        return "请求超时"
    if "401" in text or "403" in text:
        return "AI 服务鉴权失败，请联系维护者检查配置"
    if "400" in text:
        return "AI 服务拒绝了该请求"
    if "connect" in lowered:
        return "无法连接 AI 服务"
    return "处理请求时发生内部错误"


def build_job_failure_card(error: str) -> dict[str, object]:
    """Build a terminal failure card so a job can never end silently.

    Used by the request-handling path before any plan reaches Muliu, so the
    requester can safely resend; the exact exception is logged separately.
    """
    return build_operation_status_card(
        "任务未能执行",
        "请求已收到，但在准备执行阶段失败。",
        "原因：{}\n\n详细错误已记入服务日志，请联系维护者排查。\n请稍后重新发送原消息再试；本次未向测试服提交任何操作。".format(
            _describe_job_failure(error)
        ),
        template="red",
    )


def format_execution_result(
    result: MuliuExecutionResult, *, show_muliu_hint: bool = True, for_artifact: bool = False,
) -> str:
    if result.succeeded:
        lines = ["✅ 执行完成：{}".format(result.summary), ""]
    elif result.result_unknown:
        lines = [
            "⏳ 已提交，结果尚未核验：{}".format(result.summary),
            "原因：{}".format(result.result_unknown_reason),
            "请勿重复确认或重试同一操作。",
            "",
        ]
    else:
        lines = [
            "❌ 执行失败：{}".format(result.summary),
            "失败步骤：第 {} 步".format(result.failed_step_number),
            "原因：{}".format(result.failure_reason),
            "",
        ]

    total_steps = len(result.step_results)
    if result.failed_step_number is not None:
        total_steps = max(total_steps, result.failed_step_number)
    if result.result_unknown:
        total_steps = max(total_steps, 1)

    logs = [_format_step_log(step) for step in result.step_results]
    if for_artifact:
        # Titles never compete with logs. Bound free-form metadata separately.
        lines = [_compact_field(line, 640) for line in lines]
        _budget_artifact_logs(result.step_results, logs)

    for result_index, (step, log) in enumerate(zip(result.step_results, logs), start=1):
        status = "✅" if step.succeeded else "❌"
        args = _display_arguments(step)
        lines.extend([
            "{}/{} {} {}".format(result_index, total_steps, status, step.description),
            "脚本：{}".format(_display_script_path(step.path)),
            "参数：{}".format(_compact_field(args, 128) if for_artifact else args),
            _result_label(step),
            log,
            "",
        ])

    if show_muliu_hint and not result.step_results and not result.succeeded and not result.result_unknown:
        lines.append("Muliu 尚未开始执行任何步骤。")

    return mask_sensitive_operation_data("\n".join(lines).rstrip())


def _compact_field(text: str, limit: int) -> str:
    text = mask_sensitive_operation_data(text)
    marker = "…（已省略）"
    return text if len(text) <= limit else text[:limit - len(marker)] + marker


def _budget_artifact_logs(steps: list[MuliuStepResult], logs: list[str]) -> None:
    # The worker protocol allows one failed result, always last. Reserve its
    # entire bounded tail, then share the remainder, keeping short outputs whole.
    remaining = 4000 - sum(len(log) for step, log in zip(steps, logs) if not step.succeeded)
    successes = [index for index, step in enumerate(steps) if step.succeeded]
    marker = "…（成功日志已省略）"
    for count, index in enumerate(sorted(successes, key=lambda i: len(logs[i]))):
        share = remaining // (len(successes) - count)
        if len(logs[index]) > share:
            logs[index] = logs[index][:max(0, share - len(marker))] + marker
        remaining -= len(logs[index])


def format_rejection(reason: str) -> str:
    return mask_sensitive_operation_data("❌ 未执行\n原因：{}".format(reason))


def mask_sensitive_operation_data(text: str) -> str:
    """Redact operational secrets and local runtime details before external output."""
    text = _SENSITIVE_CONFIG_LINE_PATTERN.sub("[敏感配置行已脱敏]", text)
    text = _COOKIE_HEADER_PATTERN.sub("Cookie: [已脱敏]", text)
    text = _BEARER_TOKEN_PATTERN.sub("Bearer [已脱敏]", text)
    text = _DATABASE_CONNECTION_PATTERN.sub("[数据库连接已脱敏]", text)
    text = _DATABASE_HOST_LIST_PATTERN.sub(r"\1[数据库主机]", text)
    text = _DATABASE_HOST_PATTERN.sub("[数据库主机]", text)
    text = _INTERNAL_DOMAIN_PATTERN.sub("[内部域名]", text)
    text = _INTERNAL_HOSTNAME_PATTERN.sub("[内部主机]", text)
    text = _INTERNAL_IP_PATTERN.sub("[内部主机]", text)
    text = _URL_CREDENTIAL_PATTERN.sub(r"\1[已脱敏]@", text)
    text = _SENSITIVE_VALUE_PATTERN.sub(r"\1[已脱敏]", text)
    return _RUNTIME_PATH_PATTERN.sub("[运行目录]", text)


def mask_internal_ips(text: str) -> str:
    """Mask private IPv4 addresses before any external AI or Feishu output."""
    return _INTERNAL_IP_PATTERN.sub("[内部主机]", text)


def _mask_internal_ips(text: str) -> str:
    """Compatibility wrapper for the existing reply-formatting call sites."""
    return mask_internal_ips(text)


def _display_script_path(path: str) -> str:
    prefix = "{}/".format(SCRIPT_ROOT)
    if path.startswith(prefix):
        return path[len(prefix):]
    return path


def _result_label(step: MuliuStepResult) -> str:
    if step.path == BASIC_INFO_SCRIPT_PATH and step.succeeded:
        return "查询结果："
    if step.path == SERVER_LOG_QUERY_SCRIPT_PATH and step.succeeded:
        return "诊断结果："
    if step.succeeded:
        return "执行结果："
    return "失败详情："


def _format_step_log(step: MuliuStepResult) -> str:
    return clean_muliu_execution_log(step.log, failed=not step.succeeded)


def clean_muliu_execution_log(log: str, *, failed: bool = False) -> str:
    """Remove wrapper noise, redacting before a tail cut can split a secret from its key."""
    cleaned = _visible_execution_log(_ANSI_ESCAPE.sub("", log))
    if not failed:
        return _truncate_log(cleaned)
    cleaned = mask_sensitive_operation_data(cleaned)
    if len(cleaned) <= MAX_LOG_CHARS:
        return cleaned
    marker = "…（日志已截断，省略前文，保留末尾）\n"
    return marker + cleaned[-(MAX_LOG_CHARS - len(marker)):]


def _visible_execution_log(log: str) -> str:
    lines = log.splitlines()

    start_idx = 0
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if line.startswith("AI_OP_START"):
            start_idx = idx + 1

    end_idx = len(lines)
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx].strip()
        if line.startswith("AI_OP_END") or line == "END":
            end_idx = idx
        elif line:
            break

    business_lines = lines[start_idx:end_idx] if start_idx < end_idx else lines

    visible_lines: list[str] = []
    for raw_line in business_lines:
        line = raw_line.strip()
        if not line or _is_execution_wrapper_line(line) or _is_visual_separator(line):
            continue
        visible_lines.append(raw_line)

    if not visible_lines:
        for raw_line in lines:
            line = raw_line.strip()
            if "AI_OP_END status=failed" in line:
                return line
        return _NO_LOG
    return "\n".join(visible_lines)


def _format_batch_server_query_result(log: str) -> str:
    visible_lines: list[str] = []
    for raw_line in log.splitlines():
        line = raw_line.strip()
        if not line or _is_execution_wrapper_line(line):
            continue
        visible_lines.append(raw_line)

    if not visible_lines:
        return "未从 Muliu 返回日志中提取到可展示的批量查询结果。"
    return _truncate_log("\n".join(visible_lines))


def _format_basic_info_result(log: str) -> str:
    """Show stable basic-info fields while retaining unrecognized diagnostics.

    The selected Muliu task prepends workspace metadata to every returned log. Basic-info output is
    line-oriented and already contains the fields a group user needs, so remove only
    known wrapper lines and visual separators. Unknown lines remain visible rather
    than being silently discarded if the deployed shell script changes. The complete
    unfiltered Muliu output remains in the local conversation audit log.
    """
    visible_lines: list[str] = []
    for raw_line in log.splitlines():
        line = raw_line.strip()
        if not line or _is_execution_wrapper_line(line) or _is_visual_separator(line):
            continue
        visible_lines.append(line)

    if not visible_lines:
        return "未从 Muliu 返回日志中提取到可展示的基础信息。"
    return _truncate_log("\n".join(visible_lines))


def _format_server_log_query_result(log: str) -> str:
    visible_lines: list[str] = []
    for raw_line in log.splitlines():
        line = raw_line.strip()
        if not line or _is_execution_wrapper_line(line):
            continue
        visible_lines.append(line)

    if not visible_lines:
        return "未从 Muliu 返回日志中提取到可展示的启动诊断信息。"
    return _truncate_log("\n".join(visible_lines))


def _is_execution_wrapper_line(line: str) -> bool:
    return line in {"START", "Running", "END"} or line.startswith("bash ../../code/") or line.startswith(
        _EXECUTION_WRAPPER_PREFIXES
    )


def _is_visual_separator(line: str) -> bool:
    return len(line) >= 3 and set(line) == {"*"}


def _truncate_log(log: str) -> str:
    if len(log) <= MAX_LOG_CHARS:
        return log
    return "{}\n…（日志已截断，共 {} 字符）".format(log[:MAX_LOG_CHARS], len(log))
