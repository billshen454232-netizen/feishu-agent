"""Split the season/feature/owner export into reviewable, searchable Wiki documents."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

SECTION = re.compile(r"(?m)^##(?:#)?[ \t]+(.+)$")
RECORD = re.compile(r"^- \*\*(.+?)\*\*[ \t　]+(.+)$")
SEASON = re.compile(r"通用|S\d{1,3}(?:/W\d{1,3})?")
SEASON_FILENAMES = {"S6/W3": "S6", "S7/W4": "S7", "S8/W5": "S8"}
FIELD = re.compile(r"(?:^|；)([^；：\s]{1,20})：")
COLUMNS = ("模块", "二级模块", "分级", "测试项", "前置条件", "执行步骤", "预期结果", "实际结果", "原始记录")


@dataclass(frozen=True)
class Section:
    title: str
    owner: str
    filename: str
    markdown: str
    rows: int


def split(text: str) -> Optional[List[Section]]:
    """Return None for regular uploads. Reject malformed exports before any split is published."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not all(re.search(r"(?m)^##[ \t]+" + title + r"[ \t]*$", text) for title in ("赛季导航", "来源编号")):
        return None
    sections = list(SECTION.finditer(text))
    result = []
    filenames = set()
    for i, heading in enumerate(sections):
        if not heading[0].startswith("### ") and not heading[0].startswith("###\t"):
            continue
        title = heading[1].strip()
        if title == "功能与分工":
            continue
        parts = [part.strip() for part in title.split("｜")]
        if not parts[0] or not SEASON.fullmatch(parts[0].split()[0]) or len(parts) != 4 or not all(parts):
            raise ValueError("总文档的功能标题须包含赛季、功能、负责人及记录类型。")
        scope, feature, owner, _ = parts
        season = scope.split()[0]
        label = SEASON_FILENAMES.get(season, season.replace("/", "-"))
        filename = f"{label}-{feature}-{owner}.md"
        if not re.fullmatch(r'[^/\\:*?"<>|\x00-\x1f]{1,80}\.md', filename) or filename.casefold() in filenames:
            raise ValueError("总文档生成了不合法或重复的文件名。")
        filenames.add(filename.casefold())
        end = sections[i + 1].start() if i + 1 < len(sections) else len(text)
        lines = [line for line in text[heading.end():end].splitlines() if line.strip()]
        count = re.search(r"本组\s*(\d+)\s*条", lines[0]) if lines and lines[0].startswith("来源：") else None
        if not count or int(count[1]) != len(lines) - 1 or len(lines) < 2:
            raise ValueError(f"{filename} 的来源或记录数与正文不一致。")
        rows = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
        for line in lines[1:]:
            match = RECORD.fullmatch(line)
            if not match:
                raise ValueError(f"{filename} 中有无法识别的记录。")
            values = {}
            fields = list(FIELD.finditer(match[2]))
            for n, field in enumerate(fields):
                boundary = fields[n + 1].start() if n + 1 < len(fields) else len(match[2])
                values.setdefault(field[1], match[2][field.end():boundary])
            cells = [
                values.get("模块", ""), values.get("二级模块") or values.get("分类", ""),
                values.get("用例分级") or values.get("分级", ""),
                next((values[key] for key in ("测试项", "二级测试项", "名称", "开放问题") if values.get(key)), ""),
                values.get("前置条件", ""),
                next((values[key] for key in ("执行步骤", "操作步骤", "测试要点") if values.get(key)), ""),
                values.get("预期结果", ""), values.get("实际结果") or values.get("测试结果", ""),
                line[2:],
            ]
            # Escape table separators without changing the raw upload kept in the inbox.
            rows.append("| " + " | ".join(re.sub(r"(?<!\\)\|", r"\\|", cell) for cell in cells) + " |")
        markdown = "\n".join([f"# {feature}", "", f"> {title}", "", lines[0], "", *rows, ""])
        result.append(Section(feature, owner, filename, markdown, int(count[1])))
    if not result:
        raise ValueError("总文档中没有可入库的功能小节。")
    return result
