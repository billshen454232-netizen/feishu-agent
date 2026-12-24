"""Human-readable views of the active call contracts and their Markdown guide."""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from .muliu_script_catalog import template_variable_name

_VARIABLE_LABELS = {
    "server_id": "服号", "server_ids": "服号列表", "check_server": "待检查服号",
    "server_id_a": "第一个服号", "server_id_b": "第二个服号",
    "source_server_id": "来源服", "target_server_id": "目标服",
    "first_target_server_id": "第一目标服", "second_target_server_id": "第二目标服",
    "second_source_server_id": "第二来源服", "season": "赛季", "scenario": "剧本",
    "second_season": "第二来源服赛季", "second_scenario": "第二来源服剧本", "timestamp": "时间戳",
    "account": "玩家账号", "user_id": "玩家 ID", "shutdown_mode": "关服方式", "clear_mode": "开服时间处理方式",
    "label": "环境名称", "patch_file": "补丁文件", "patch_name": "补丁名称", "patch_type": "补丁侧别",
    "patch_recovery_mode": "备份或恢复方式", "field": "配置字段", "table": "配置表", "table2": "第二张配置表",
    "value": "设置值", "scope": "环境范围", "operation": "操作类型", "preview_mode": "预检类型",
    "change_id": "变更单号", "signature": "确认凭据",
    "target_id": "战区号或普通服号", "next_server_id": "目标下赛季服号", "scenario_id": "目标剧本",
    "stage_id": "结算阶段编号", "duration": "阶段时长（秒）",
    "season_start_time": "锁名额预告时间（东八区）", "scenario_ids": "开放剧本（按顺序）",
}
_LITERAL_LABELS = {
    "--formal-open-time": "正式开服时间", "--also": "追加来源服", "--backup": "备份原配置", "yes": "是",
    "--server-id": "指定服号", "--servers": "指定服号列表", "-s": "指定服号", "--label": "环境名称",
    "--profile": "日志档案", "startup_errors": "启动错误", "--max-lines": "最多行数", "noz": "仅启动游戏服务",
    "ctime": "当前时间", "ssinfo": "按剧本查询", "ssnum": "账号历史赛季", "4": "海外集群 4",
    "k": "开启调试面板", "re": "切换发布模式", "op": "外部体验开服", "-ck": "检查补丁列表",
    "-r": "备份或恢复", "-m": "清理缺失项", "-u": "热更补丁", "-d": "删除补丁", "-f": "上传补丁",
    "-k": "配置字段", "--table": "配置表", "-v": "设置值", "--patch-type": "补丁侧别",
    "--cleanup-legacy": "清理旧版自动补丁", "--restore-auto": "还原自动热更", "list": "查询连接",
    "preview-keep": "预检保留连接", "preview-restore": "预检恢复连接", "weeklygvg": "周更 GVG",
    "preview": "预检改动", "apply": "应用改动",
    "preview-durations": "预检结算阶段时长", "apply-durations": "修改结算阶段时长",
}

# Presentation hints for contracts sharing the same section or path. Executable facts
# (paths, argv, risk, scope) come from the contract block, and examples come from the guide.
# A missing filter uses all examples from the section; an empty filter means system-only.
_DISPLAY = {
    "basic-server-info": ("A", "查询单服基础信息", r"基础信息|当前状态|开服信息|版本和进程|当前剧本|什么剧本"),
    "basic-server-ctime": ("A", "查询单服当前时间", r"5000.*(?:当前|服务器)时间"),
    "basic-overseas-cluster-4-ctime": ("A", "查询海外集群 4 当前时间", r"海外集群.*4.*查时"),
    "basic-scenario-servers-info": ("A", "按剧本查询服务器", r"(?:查询国服|查询海外).*剧本"),
    "basic-account-season-history": ("A", "查询账号历史赛季", r"账号.*赛季"),
    "basic-player-season-score": ("A", "查询玩家赛季积分", r"赛季积分"),
    "shutdown-normal": ("B", "正常关服", None),
    "shutdown-mode": ("B", "按指定方式关服", r"正常关服"),
    "start-server": ("C", "启动测试服", r"^启动 \d+ 服$|开 \d+ 服务器"),
    "start-game-only": ("C", "仅启动游戏服务", r"游戏服务"),
    "clear-server": ("D", "清档测试服", None),
    "clear-server-opening-time": ("D", "清档并指定开服时间处理方式", ""),
    "modify-game-config": ("E", "修改服务器赛季与剧本", r"赛季.*剧本"),
    "set-formal-open-time": ("E", "设置正式开服时间", r"正式开服时间为"),
    "check-overseas-gvg-start-time": ("F", "检查海外 DEV GVG 4 开服时间", ""),
    "reset-overseas-gvg-start-time": ("F", "还原海外 DEV GVG 4 开服时间", ""),
    "set-overseas-gvg-start-time": ("F", "设置海外 DEV GVG 4 开服时间", ""),
    "check-start-time": ("F", "检查 Debug 开服时间配置", r"^检查"),
    "set-start-time-current": ("F", "将 Debug 开服时间设为当前时间", r"使用当前"),
    "set-start-time-timestamp": ("F", "设置指定的 Debug 开服时间", r"^设置.*开服"),
    "startup-failure-diagnosis": ("G", "检查起服失败原因", None),
    "single-server-patch-list-check": ("H", "查看单服 Patch 列表", r"查询.*Patch 列表|检查.*patch|核实.*补丁"),
    "two-server-patch-list-compare": ("H", "对比两服 Patch 列表", r"^对比"),
    "patch-list-backup-or-restore": ("H", "备份或恢复 Patch 列表", r"^备份|^恢复"),
    "patch-list-check-and-clean-missing": ("H", "清理缺失的 Patch 条目", r"^清理"),
    "patch-hot-update": ("H", "执行 Patch 热更", r"^热更"),
    "patch-delete-item": ("H", "删除指定 Patch", ""),
    "patch-upload-item": ("H", "上传或更新指定 Patch", ""),
    "batch-servers-version-query": ("I", "批量查询服务器代码版本", None),
    "clear-logic-game": ("J", "清理逻辑服数据库", None),
    "clear-zone": ("K", "清理战区数据库", None),
    "clear-db": ("L", "清理残留合服数据", None),
    "enable-gm-panel": ("M", "开启 GM 调试面板", r"^(?:开启|打开).*面板|^关闭.*发布模式"),
    "disable-gm-panel-enable-publish-mode": ("M", "关闭 GM 面板并切换发布模式", r"^关闭.*面板|^开启.*发布模式"),
    "start-external-experience-server": ("M", "启动外部体验服", r"外部|public_game"),
    "merge-single-source-single-target": ("N", "单来源服合入一个目标服", r"^将 5000|^5000 合服"),
    "merge-single-source-two-targets": ("N", "单来源服合入两个目标服", r"^2010 合服"),
    "merge-two-sources-single-target": ("N", "两个来源服合入一个目标服", r"^5010"),
    "stop-combine-tool": ("N2", "关闭来源服上的合服工具", None),
    "hotfix-threshold-apply": ("O", "免重启热更配置阈值", r"^(?:给|帮我|修改|热更|把|以)"),
    "hotfix-threshold-apply-multi-table": ("O", "免重启热更多张配置表", ""),
    "cleanup-legacy-auto-hotfix": ("O", "清理旧版自动热更补丁", r"^清理"),
    "restore-auto-hotfix": ("O", "还原自动热更配置", r"^还原"),
    "baye-open-time-check": ("Q", "检查选服开服时间与霸业配置", r"^(?!.*(?:开服时间\s*\d|开服时间应该)).*服"),
    "baye-open-time-check-with-time": ("Q", "按期望时间核对开服配置", r"开服时间\s*\d|开服时间应该"),
    "list-overseas-gvg-connections": ("R", "查询海外 DEV GVG 4 拓扑", ""),
    "preview-overseas-gvg-topology": ("R", "预检海外 DEV GVG 4 启停", ""),
    "apply-overseas-gvg-topology": ("R", "应用海外 DEV GVG 4 启停", ""),
    "list-weekly-gvg-config": ("R", "查询国服 Weekly GVG 连接配置", ""),
    "list-overseas-gvg-config": ("R", "查询海外 DEV GVG 连接配置", ""),
    "preview-weekly-gvg-switch": ("R", "预检国服 Weekly GVG 连接切换", r"国服 Weekly GVG 连接"),
    "preview-overseas-gvg-switch": ("R", "预检海外 DEV GVG 连接切换", r"海外 DEV GVG (连接|断开|只保留)"),
    "preview-weekly-gvg-disconnect-all": ("R", "预检批量断开国服 Weekly GVG 连接", r"(?:全部|所有).*(?:置 nil|断开|清空)"),
    "preview-overseas-gvg-disconnect-all": ("R", "预检批量断开海外 DEV GVG 连接", r"(?:全部|所有).*(?:置 nil|断开|清空)"),
    "preview-overseas-gvg-restore": ("R", "预检恢复海外 DEV GVG 连接", r"恢复海外 DEV GVG"),
    "apply-overseas-gvg-config": ("R", "应用海外 DEV GVG 连接变更", ""),
    "list-cn-gvg-connections": ("R", "查询国服 GVG 连接", r"连接了|关联服"),
    "preview-cn-gvg-topology": ("R", "预检国服 GVG 启停顺序", r"重启.*GVG"),
    "apply-cn-gvg-topology": ("R", "应用国服 GVG 启停", ""),
    "preview-weekly-gvg-keep": ("R", "预检国服 Weekly GVG 保留连接", r"只保留"),
    "preview-weekly-gvg-restore": ("R", "预检恢复国服 GVG 连接配置", r"恢复 GVG"),
    "apply-weekly-gvg-config": ("R", "应用国服 Weekly GVG 连接变更", ""),
    "query-gmt-server-tab": ("S", "查询 GMT 选服页签", r"在哪个页签"),
    "preview-gmt-server-tab": ("S", "预检 GMT 选服页签修改", r"改为"),
    "apply-gmt-server-tab": ("S", "应用 GMT 选服页签修改", ""),
    "query-overseas-season-status": ("T", "查询海外 GMT 战区赛季状态", r"查询海外"),
    "preview-overseas-season-prep": ("T", "预检海外战区赛季前置配置", r"把海外.*锁名额"),
    "preview-overseas-season-durations": ("T", "预检海外战区结算阶段时长", r"海外.*(?:匹配期时长|结算预告期)"),
    "apply-overseas-season-durations": ("T", "修改海外战区结算阶段时长", ""),
    "apply-overseas-season-prep": ("T", "应用海外战区赛季前置配置", ""),
    "preview-overseas-season-match": ("T", "预检海外战区下赛季匹配", r"给海外战区"),
    "apply-overseas-season-match": ("T", "应用海外战区下赛季匹配", ""),
}
_CATEGORY = {
    **dict.fromkeys(("A", "G", "I", "Q"), "查询诊断"),
    **dict.fromkeys(("B", "C", "D", "J", "K"), "启停清档"),
    **dict.fromkeys(("E", "F", "M", "S", "T"), "配置与时间"),
    **dict.fromkeys(("L", "N", "N2"), "合服管理"),
    **dict.fromkeys(("H", "O", "R"), "GVG与热更"),
}
_MODE = re.compile(r"^### 模式 (\w+)：(.+?)\s*$", re.MULTILINE)
_PATH = re.compile(r"`(/[^`\s]+)`")
_EXAMPLE = re.compile(r"`([^`]+)`|「([^」]+)」")


def parameter_token(template: str) -> tuple[str, str | None]:
    variable = template_variable_name(template)
    if variable is not None:
        return _VARIABLE_LABELS.get(variable, f"参数 {variable}"), variable
    return _LITERAL_LABELS.get(template, template), None


def capability_title(name: str, fallback: str) -> str:
    return _DISPLAY[name][1] if name in _DISPLAY else fallback


def _examples(section: str, pattern: str | None) -> list[str]:
    if pattern == "":
        return []
    examples = []
    for line in section.splitlines():
        # Only scan guide bullets, not execution payloads, paths, or generated mappings.
        if not line.lstrip().startswith("- "):
            continue
        for backtick, quote in _EXAMPLE.findall(line):
            text = (backtick or quote).strip()
            if not (5 <= len(text) <= 160 and re.search(r"[\u4e00-\u9fff]", text)):
                continue
            if text.startswith(("[", "<", "/")) or not re.search(r"\d|国服|海外|GM", text):
                continue
            if pattern is not None and not re.search(pattern, text):
                continue
            if pattern is None and not re.search(r"匹配|示例|^\s*-\s*例", line):
                continue
            if text not in examples:
                examples.append(text)
    return examples[:4]


def _scope_label(contract: dict[str, Any], mode: str) -> str:
    scopes = set(contract.get("route_scopes", ()))
    if scopes == {"overseas"} or contract["name"] in {"apply-overseas-gvg-topology", "apply-overseas-gvg-config"}:
        return "仅海外"
    if scopes == {"cn"} or mode in {"Q", "R"}:
        return "仅国服"
    if scopes:
        return "需指定国服或海外"
    if any(variable == "server_ids" or variable == "server_id" or variable.startswith("server_id_")
           or variable.endswith("_server_id") for variable in contract["variables"]):
        return "按服号自动路由"
    return "当前目录未声明可用区域"


def build_capabilities(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    guide = catalog["guide"]
    headings = list(_MODE.finditer(guide))
    sections = {}
    modes_by_path = {}
    for index, match in enumerate(headings):
        mode, heading = match.groups()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(guide)
        section = guide[match.end():end]
        sections[mode] = (heading.split("（", 1)[0], section)
        path = _PATH.search(section)
        if path:
            modes_by_path.setdefault(path[1], mode)

    cards = []
    for contract in catalog["contracts"]:
        name, path, risk = contract["name"], contract["path"], contract["risk"]
        script = PurePosixPath(path).name
        mode, _, pattern = _DISPLAY.get(name, (modes_by_path.get(path, ""), "", None))
        heading, section = sections.get(mode, (f"调用 {script}", ""))
        title = capability_title(name, heading)
        purpose = re.search(r"\*\*用途\*\*：([^\n。]+)", section)
        summary = purpose[1].strip() if purpose and title == heading else title
        # Shared sections describe several actions. Use contract-specific wording when the
        # section-level purpose would also describe unrelated operations.
        examples = _examples(section, pattern)
        if name == "basic-overseas-cluster-4-ctime" and "海外集群 `4` 的查时" in section:
            examples = ["查询海外集群 4 当前时间", "查海外 DEV GVG 时间", "海外 GVG 4 当前时间"]
        if name in {"preview-weekly-gvg-disconnect-all", "preview-overseas-gvg-disconnect-all"}:
            summary = "扫描本区已登记普通游戏服中指向中心 4 的配置，可选排除服号，最多 20 台，配置写入后重启游戏服生效。"
        elif name == "query-gmt-server-tab":
            summary = "按服号只读查询 GMT 当前赛季和剧本，支持与同区基础信息同单查询，需群内确认。"
        elif name == "query-overseas-season-status":
            summary = "只读查询需群内确认。"
        elif name == "preview-overseas-season-durations":
            summary = "赛季进行期可调整阶段 2–8 的时长。自动换算秒数，预检展示预计结束时间，修改需群内确认。"
        elif name == "preview-overseas-season-match":
            summary = ("只需战区号或服号和下赛季目标服号。剧本号可省略，海外 Worker 预检时自动沿用战区唯一的开放剧本；"
                       "也可指定一个共用剧本或逐服指定剧本。修改需群内确认。")
        elif mode == "T" and name.startswith("preview-"):
            summary = "自动预检，修改需群内确认。"
        elif name.startswith("apply-"):
            summary = f"{title}，由系统根据群内确认结果生成。"
        elif summary == title:
            summary = f"{title}。"
        tokens = [{"text": script, "label": "脚本", "is_var": False}]
        for arg in contract["args"]:
            label, variable = parameter_token(arg)
            tokens.append({"text": label if variable else arg, "label": label, "is_var": variable is not None})
        cards.append({
            "contract_name": name, "title": title, "category": _CATEGORY.get(mode, "其他"),
            "risk": risk, "risk_label": "只读" if risk == "read" else "写操作需确认",
            "scope_label": _scope_label(contract, mode), "summary": summary,
            "examples": examples, "command_tokens": tokens, "path": path,
        })
    return cards
