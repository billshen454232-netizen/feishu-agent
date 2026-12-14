"""Editable operations configuration snapshots; never read by runtime execution."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import Path
from typing import Any

from .gvg_connection import WeeklyGvgScope
from .muliu_script_catalog import MuliuScriptCatalog, _CONTRACT_BLOCK_PATTERN
from .server_environments import ServerEnvironments, _SERVER_ID_PATTERN

MAX_DRAFT_BYTES = 256 * 1024
DRAFT_REASONS = {
    "environment": "调整环境或服号",
    "catalog": "调整调用注册表",
    "both": "同时调整环境和注册表",
    "history": "基于历史版本继续编辑",
    "other": "其他配置调整",
}
_CATALOG_KEYS = {"guide", "max_plan_steps", "contracts"}
_EDIT_KEYS = {"base_revision", "environment", "catalog", "reason"}
_ENVIRONMENT_KEYS = {"schema_version", "regions", "groups", "environment_labels", "gvg_clusters"}
_REGION_KEYS = {"name", "catalog_name", "aliases", "environments"}
_GROUP_KEYS = {"name", "regions", "environments"}
_GVG_KEYS = {"number", "region", "game_environment", "nodes", "primary_node"}
_IDENTIFIER = re.compile(r"[\w-]+")


class OpsConfigError(ValueError):
    """Invalid operations configuration draft."""


class DraftConflict(OpsConfigError):
    """The user's base revision is no longer the latest one."""


def _fields(value: Any, allowed: set[str], label: str) -> None:
    if not isinstance(value, dict) or not value.keys() <= allowed:
        raise OpsConfigError(f"{label}必须是对象，且只能包含受支持的字段")


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _entries(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(_identifier(key) for key in value):
        raise OpsConfigError(f"{label}必须是以文字、数字、下划线或短横线作标识的对象")
    return value


def _label(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _server_id(value: Any) -> bool:
    return isinstance(value, str) and _SERVER_ID_PATTERN.fullmatch(value) is not None


def _validate_environment_fields(environment: Any) -> None:
    # Runtime loaders are permissive about unused fields. Drafts store the original
    # data, so check field names and types before preserving aliases and GVG entries.
    _fields(environment, _ENVIRONMENT_KEYS, "服务器环境")
    schema_version = environment.get("schema_version", 1)
    if type(schema_version) is not int or schema_version != 1:
        raise OpsConfigError("服务器环境 schema_version 必须是 1")
    regions = _entries(environment.get("regions"), "区域列表")
    for region in regions.values():
        _fields(region, _REGION_KEYS, "区域")
        catalog_name = region.get("catalog_name")
        if not _label(region.get("name")) or (catalog_name is not None and not _label(catalog_name)):
            raise OpsConfigError("区域名称必须是非空文本")
        aliases = region.get("aliases", [])
        if not isinstance(aliases, list) or not all(_label(alias) for alias in aliases):
            raise OpsConfigError("区域别名必须是文本数组")
        environments = _entries(region.get("environments"), "环境列表")
        if any(not isinstance(ids, list) or not ids or not all(_server_id(sid) for sid in ids)
               for ids in environments.values()):
            raise OpsConfigError("每个环境必须包含有效的数字服号列表")
    for group in _entries(environment.get("groups", {}), "聚合分组").values():
        _fields(group, _GROUP_KEYS, "聚合分组")
        for key in ("regions", "environments"):
            if not isinstance(group.get(key), list) or not all(_identifier(item) for item in group[key]):
                raise OpsConfigError("聚合分组的区域与环境选择器必须是标识数组")
    if not all(_label(label) for label in _entries(environment.get("environment_labels", {}), "环境显示名").values()):
        raise OpsConfigError("环境显示名必须是非空文本")
    for cluster in _entries(environment.get("gvg_clusters", {}), "GVG 集群").values():
        _fields(cluster, _GVG_KEYS, "GVG 集群")
        number = cluster.get("number")
        if type(number) is not int or not 1 <= number <= 99_999_999:
            raise OpsConfigError("GVG 集群编号必须是有效的正整数")
        region = cluster.get("region")
        if not _identifier(region) or region not in regions:
            raise OpsConfigError("GVG 集群必须引用已登记的区域")
        if "game_environment" in cluster:
            game_environment = cluster["game_environment"]
            if not _identifier(game_environment) or game_environment not in regions[region]["environments"]:
                raise OpsConfigError("GVG 集群必须引用区域中已登记的环境")
        if "primary_node" in cluster and not _server_id(cluster["primary_node"]):
            raise OpsConfigError("GVG 主节点必须是有效的数字服号")
        if "nodes" in cluster:
            nodes = cluster["nodes"]
            if not isinstance(nodes, list) or not nodes or not all(_server_id(node) for node in nodes):
                raise OpsConfigError("GVG 节点必须是非空的数字服号数组")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OpsConfigError("JSON 对象中有重复字段")
        result[key] = value
    return result


def _invalid_number(_value: str) -> Any:
    raise OpsConfigError("JSON 不允许非有限数字")


def decode_json(text: str | bytes) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    except OpsConfigError:
        raise
    except (ValueError, RecursionError) as exc:
        raise OpsConfigError("请求必须是有效的 UTF-8 JSON") from exc


def _json(data: Any, *, pretty: bool = False) -> str:
    try:
        return json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2 if pretty else None)
    except (ValueError, TypeError, RecursionError) as exc:
        raise OpsConfigError("配置不能转换为有效的 JSON") from exc


def _catalog_from_text(text: str) -> dict[str, Any]:
    matches = list(_CONTRACT_BLOCK_PATTERN.finditer(text))
    if len(matches) != 1:
        raise OpsConfigError("初始注册表必须包含一个调用合同块")
    block = matches[0]
    raw = decode_json(block.group(1))
    if not isinstance(raw, dict):
        raise OpsConfigError("初始调用合同必须是 JSON 对象")
    guide = (text[:block.start()].rstrip() + "\n\n" + text[block.end():].lstrip()).strip()
    return {**raw, "guide": guide}


def _catalog_contracts(catalog: Any) -> str:
    if not isinstance(catalog, dict) or set(catalog) != _CATALOG_KEYS:
        raise OpsConfigError("注册表必须包含说明、最大步骤数和合同列表")
    guide = catalog["guide"]
    if not isinstance(guide, str) or "MULIU_CALL_CONTRACTS" in guide:
        raise OpsConfigError("规划说明必须是文本，且不能嵌入调用合同块")
    block = _json({key: catalog[key] for key in ("max_plan_steps", "contracts")}, pretty=True)
    if "MULIU_CALL_CONTRACTS -->" in block:
        raise OpsConfigError("合同数据不能包含合同块结束标记")
    return f"<!-- MULIU_CALL_CONTRACTS\n{block}\nMULIU_CALL_CONTRACTS -->"


def _snapshot(environment: Any, catalog: Any, *, require_weekly: bool) -> dict[str, Any]:
    content = {"environment": environment, "catalog": catalog}
    try:
        size = len(_json(content).encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise OpsConfigError("配置含无效的 Unicode 字符") from exc
    if size > MAX_DRAFT_BYTES:
        raise OpsConfigError("配置超过 256 KiB 上限")
    _validate_environment_fields(environment)
    try:
        assets = ServerEnvironments.from_data(environment)
        if not assets.regions:
            raise OpsConfigError("服务器环境至少保留一个区域")
        if require_weekly or "gvg_clusters" in environment:
            WeeklyGvgScope.from_data(environment)
        block = _catalog_contracts(catalog)
        MuliuScriptCatalog.from_text(f"{catalog['guide']}\n\n{block}").read_call_contracts()
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        if isinstance(exc, (TypeError, OverflowError, RecursionError)):
            raise OpsConfigError("环境或合同字段类型不合法") from exc
        raise OpsConfigError(str(exc)) from exc
    return content


class OpsConfigDraftStore:
    def __init__(self, database: str | Path, environment_text: str, catalog_text: str) -> None:
        self._database = database
        environment = decode_json(environment_text)
        self._baseline = _snapshot(environment, _catalog_from_text(catalog_text), require_weekly=False)
        self._require_weekly = "gvg_clusters" in environment

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._database)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS ops_config_drafts (
                revision INTEGER PRIMARY KEY,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                editor TEXT NOT NULL,
                reason TEXT NOT NULL
            )""")

    def state(self) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            row = self._latest(conn)
            history = conn.execute(
                "SELECT revision, created_at, editor, reason FROM ops_config_drafts ORDER BY revision DESC LIMIT 30"
            ).fetchall()
        return {
            "baseline": deepcopy(self._baseline),
            "draft": self._body(row),
            "history": [{**dict(item), "reason": DRAFT_REASONS.get(item["reason"], "未记录")} for item in history],
            "reason_options": dict(DRAFT_REASONS),
        }

    def revision(self, revision: int) -> dict[str, Any] | None:
        if revision == 0:
            return self._body(None)
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT revision, body FROM ops_config_drafts WHERE revision = ?", (revision,)).fetchone()
        return self._body(row) if row is not None else None

    def preview(self, payload: Any) -> dict[str, list[str]]:
        base_revision, _, snapshot = self._validate_edit(payload)
        with closing(self._connect()) as conn:
            self._check_revision(self._latest(conn), base_revision)
        # Compare against the source of truth; successive saves aren't releases.
        changes: list[str] = []
        for title, before, after in (
            ("服务器环境", _json(self._baseline["environment"], pretty=True), _json(snapshot["environment"], pretty=True)),
            ("规划说明", self._baseline["catalog"]["guide"], snapshot["catalog"]["guide"]),
            ("调用合同", _catalog_contracts(self._baseline["catalog"]), _catalog_contracts(snapshot["catalog"])),
        ):
            changes.extend(unified_diff(before.splitlines(), after.splitlines(), f"现有/{title}", f"草稿/{title}", lineterm=""))
        return {"changes": changes}

    def save(self, payload: Any, *, editor: str) -> int:
        base_revision, reason, snapshot = self._validate_edit(payload)
        if not reason:
            raise OpsConfigError("保存草稿需要选择变更原因")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._latest(conn)
            self._check_revision(row, base_revision)
            revision = base_revision + 1
            conn.execute("INSERT INTO ops_config_drafts VALUES (?, ?, ?, ?, ?)", (
                revision, _json(snapshot), datetime.now(timezone.utc).isoformat(timespec="seconds"), editor, reason,
            ))
        return revision

    def _validate_edit(self, payload: Any) -> tuple[int, str, dict[str, Any]]:
        if not isinstance(payload, dict) or not set(payload) <= _EDIT_KEYS:
            raise OpsConfigError("草稿请求字段不合法")
        revision, reason = payload.get("base_revision"), payload.get("reason", "")
        if type(revision) is not int or not 0 <= revision <= 2**63 - 1:
            raise OpsConfigError("无效的草稿版本")
        if not isinstance(reason, str) or (reason != "" and reason not in DRAFT_REASONS):
            raise OpsConfigError("变更原因必须从预设选项中选择")
        snapshot = _snapshot(payload.get("environment"), payload.get("catalog"), require_weekly=self._require_weekly)
        return revision, reason, snapshot

    @staticmethod
    def _latest(conn: sqlite3.Connection) -> sqlite3.Row | None:
        return conn.execute("SELECT revision, body FROM ops_config_drafts ORDER BY revision DESC LIMIT 1").fetchone()

    def _body(self, row: sqlite3.Row | None) -> dict[str, Any]:
        return {"revision": row["revision"], **json.loads(row["body"])} if row is not None else {"revision": 0, **deepcopy(self._baseline)}

    @staticmethod
    def _check_revision(row: sqlite3.Row | None, base_revision: int) -> None:
        if base_revision != (row["revision"] if row is not None else 0):
            raise DraftConflict("草稿已更新，请重新加载后再编辑")
