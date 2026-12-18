"""Pure environment section renderer shared by the Gateway and release tooling."""
from __future__ import annotations

from .server_environments import ServerEnvironments

ENVIRONMENT_BEGIN = "<!-- ENVIRONMENT_MAPPING:BEGIN -->"
ENVIRONMENT_END = "<!-- ENVIRONMENT_MAPPING:END -->"


class HotfixCatalogSyncError(RuntimeError):
    """The controlled template or registry cannot produce a valid mapping."""


def render_environment_mapping_section(environments: ServerEnvironments) -> str:
    mappings = environments.all_mappings()
    lines = [
        "#### 环境服号映射（自动生成）",
        "",
        "> 唯一来源：`config/server_environments.json`。环境成员只在区域的 `environments` 中登记一次；跨区域环境由 `groups` 的选择器派生，禁止在本文件手写或复制服号列表。",
        "",
    ]
    lines.extend(f"- `{mapping.name}`：`{','.join(mapping.server_ids)}`" for mapping in mappings)
    lines.extend(f"- {line}" for line in environments.gvg_context_lines())
    overseas_dev = next((mapping for mapping in mappings if mapping.key == "overseas_dev"), None)
    if overseas_dev is None:
        raise HotfixCatalogSyncError("环境注册表缺少海外所有DEV环境")
    servers = ",".join(overseas_dev.server_ids)
    lines.extend([
        "",
        "**标准计划示例**：",
        "",
        "```json",
        "{",
        '  "kind": "operation",',
        '  "summary": "批量查询海外所有DEV环境服务器代码版本",',
        '  "steps": [',
        "    {",
        '      "path": "/home/serverGeneralScript/batch_server_query.py",',
        f'      "args": ["--servers", "{servers}", "--label", "海外所有DEV环境"],',
        f'      "description": "并发查询 {servers} 服务器代码版本"',
        "    }",
        "  ]",
        "}",
        "```",
    ])
    return "\n".join(lines)


def render_environment_catalog(template: str, environments: ServerEnvironments) -> str:
    begin, end = template.count(ENVIRONMENT_BEGIN), template.count(ENVIRONMENT_END)
    if begin != 1 or end != 1:
        raise HotfixCatalogSyncError(f"调用资料必须且只能包含一个环境映射标记对；当前 BEGIN={begin}，END={end}")
    start = template.index(ENVIRONMENT_BEGIN) + len(ENVIRONMENT_BEGIN)
    stop = template.index(ENVIRONMENT_END)
    if stop < start:
        raise HotfixCatalogSyncError("环境映射结束标记必须位于开始标记之后")
    return template[:start] + "\n" + render_environment_mapping_section(environments) + "\n" + template[stop:]
