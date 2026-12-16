"""Independent draft history and audited environment-only releases."""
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

from .environment_catalog import ENVIRONMENT_BEGIN, ENVIRONMENT_END, HotfixCatalogSyncError, render_environment_catalog
from .environment_snapshot import EnvironmentSnapshot, EnvironmentSource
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
    return (isinstance(value, str) and bool(value.strip()) and value.isprintable()
            and not any(marker in value for marker in ("`", "<", ">", "MULIU_CALL_CONTRACTS")))


def _server_id(value: Any) -> bool:
    return isinstance(value, str) and _SERVER_ID_PATTERN.fullmatch(value) is not None


def validate_environment_fields(environment: Any) -> None:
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
        if not _label(group.get("name")):
            raise OpsConfigError("聚合分组名称必须是非空文本")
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
    validate_environment_fields(environment)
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


def _revision(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise OpsConfigError("无效的版本号")
    return value


def _quick_edit(data: dict[str, Any], payload: dict[str, Any]) -> str:
    region, env = payload.get("region"), payload.get("env")
    if not _identifier(region) or not _identifier(env):
        raise OpsConfigError("请选择区域和环境")
    try:
        members = data["regions"][region]["environments"][env]
    except KeyError as exc:
        raise OpsConfigError("区域或环境不存在") from exc
    ids = payload.get("server_ids")
    if not isinstance(ids, list) or not ids or not all(_server_id(sid) for sid in ids) or len(set(ids)) != len(ids):
        raise OpsConfigError("请输入不重复的 3–8 位数字服号数组")
    if payload.get("action") == "add":
        members.extend(ids)
        action = "新增"
    elif payload.get("action") == "remove":
        removed = set(ids)
        if not removed.issubset(members):
            raise OpsConfigError("要删除的服号不在所选环境中")
        members[:] = [sid for sid in members if sid not in removed]
        action = "删除"
    else:
        raise OpsConfigError("action 必须是 add 或 remove")
    return f"{region}/{env} {action} {','.join(ids)}"


class OpsConfigDraftStore(EnvironmentSource):
    def __init__(self, database: str | Path, environment_text: str | Path, catalog_text: str) -> None:
        super().__init__()
        self._database = database
        self._disk = environment_text
        self._template = catalog_text
        self._controlled = _catalog_from_text(catalog_text)
        self._initialized = False

    def _prepare(self, data: Any, revision: int, timestamp: str, editor: str, *, weekly: bool = False) -> EnvironmentSnapshot:
        validate_environment_fields(data)
        if "schema_version" not in data:
            if revision:
                raise OpsConfigError("发布必须包含 schema_version")
            data = {"schema_version": 1, **data}
        try:
            # Legacy catalogs without a generated section may still serve revision zero.
            template = self._template
            if revision or ENVIRONMENT_BEGIN in template or ENVIRONMENT_END in template:
                template = render_environment_catalog(template, ServerEnvironments.from_data(data))
            catalog = _catalog_from_text(template)
            if _catalog_contracts(catalog) != _catalog_contracts(self._controlled):
                raise OpsConfigError("发布不得修改机器执行合同")
            _snapshot(data, catalog, require_weekly=weekly)
            return EnvironmentSnapshot.build(data, revision, timestamp, catalog=template, editor=editor)
        except (HotfixCatalogSyncError, ValueError) as exc:
            raise OpsConfigError(str(exc)) from exc

    @property
    def _baseline(self) -> dict[str, Any]:
        view = self.current()
        return {"environment": view.data(), "catalog": _catalog_from_text(view.catalog)}

    def read_catalog(self) -> str:
        return self.current().catalog.strip()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._database)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS ops_config_drafts (
                revision INTEGER PRIMARY KEY,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                editor TEXT NOT NULL,
                reason TEXT NOT NULL
            )""")

            conn.execute("""CREATE TABLE IF NOT EXISTS ops_publications (
                revision INTEGER PRIMARY KEY, body TEXT NOT NULL, sha256 TEXT NOT NULL,
                published_at TEXT NOT NULL, published_by TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS ops_published (
                id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL REFERENCES ops_publications(revision)
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS ops_worker_sync (
                worker_id TEXT PRIMARY KEY, env_revision INTEGER, env_sha256 TEXT, reported_at TEXT NOT NULL
            )""")
            row = conn.execute("SELECT revision FROM ops_published WHERE id=1").fetchone()
            if row is not None:
                self._active = self._restore(conn, row[0])
            else:
                text = self._disk.read_text(encoding="utf-8") if isinstance(self._disk, Path) else self._disk
                self._active = self._prepare(decode_json(text), 0, "", "disk")
            self._require_weekly = "gvg_clusters" in self._active.data()
            self._initialized = True

    def _restore(self, conn: sqlite3.Connection, revision: int) -> EnvironmentSnapshot:
        row = conn.execute("SELECT * FROM ops_publications WHERE revision=?", (revision,)).fetchone()
        if not row:
            raise OpsConfigError("发布版本不存在")
        view = self._prepare(decode_json(row["body"]), revision, row["published_at"], row["published_by"])
        if view.sha256 != row["sha256"]:
            raise OpsConfigError("发布版本摘要不匹配")
        return view

    @staticmethod
    def _insert(conn: sqlite3.Connection, view: EnvironmentSnapshot, action: str, reason: str) -> None:
        conn.execute("INSERT INTO ops_publications VALUES (?,?,?,?,?,?,?)", (
            view.revision, view.body, view.sha256, view.updated_at, view.editor, action, reason,
        ))

    @staticmethod
    def _metadata(view: EnvironmentSnapshot) -> dict[str, Any]:
        return {"published_revision": view.revision, "published_sha256": view.sha256,
                "published_at": view.updated_at, "published_by": view.editor}

    def publish(self, payload: Any, *, editor: str, mode: str = "publish") -> dict[str, Any]:
        keys = {"servers": {"region", "env", "action", "server_ids"}, "rollback": {"target_revision"},
                "publish": {"server_environments", "draft_revision"}}[mode]
        _fields(payload, keys | {"expected_published_revision", "reason"}, "发布请求")
        expected = _revision(payload.get("expected_published_revision"))
        reason = payload.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 200 or not reason.isprintable():
            raise OpsConfigError("备注限 200 个可打印字符")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT revision FROM ops_published WHERE id=1").fetchone()
            revision = row[0] if row else 0
            if revision != self._active.revision:
                self._active = self._restore(conn, revision)
            if expected != revision:
                raise DraftConflict("线上版本已更新，请刷新后核对服号再发布")
            current = self._active
            if mode == "servers":
                data = current.data()
                action = _quick_edit(data, payload)
            elif mode == "rollback":
                target = _revision(payload.get("target_revision", revision - 1))
                if target >= revision:
                    raise OpsConfigError("请选择更早的发布版本")
                data = self._restore(conn, target).data()
                action = f"回滚至 v{target}"
            elif "draft_revision" in payload and "server_environments" not in payload:
                number = _revision(payload["draft_revision"])
                draft = conn.execute("SELECT body FROM ops_config_drafts WHERE revision=?", (number,)).fetchone()
                if not draft:
                    raise OpsConfigError("草稿版本不存在")
                body = decode_json(draft[0])
                if _catalog_contracts(body["catalog"]) != _catalog_contracts(self._controlled):
                    raise OpsConfigError("不可发布包含机器执行合同变更的草稿")
                data = body["environment"]
                action = f"发布草稿 v{number} 的环境映射"
            elif "server_environments" in payload and "draft_revision" not in payload:
                data = payload["server_environments"]
                action = "发布完整环境映射"
            else:
                raise OpsConfigError("请提供 server_environments 或 draft_revision 之一")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            view = self._prepare(data, revision + 1, now, editor, weekly=self._require_weekly)
            if revision == 0:
                self._insert(conn, current, "初始基线", "")
            self._insert(conn, view, action, reason.strip())
            conn.execute("INSERT OR REPLACE INTO ops_published VALUES (1, ?)", (view.revision,))
            conn.commit()
            self._active = view
            return self._metadata(view)

    def state(self) -> dict[str, Any]:
        if not self._initialized:
            self.initialize()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            pointer = conn.execute("SELECT revision FROM ops_published WHERE id=1").fetchone()
            if pointer and pointer[0] != self._active.revision:
                self._active = self._restore(conn, pointer[0])
            view = self._active
            publications = conn.execute("""SELECT revision, sha256, published_at, published_by, action, reason
                FROM ops_publications ORDER BY revision DESC LIMIT 30""").fetchall()
            workers = conn.execute("SELECT * FROM ops_worker_sync ORDER BY reported_at DESC LIMIT 100").fetchall()
            baseline = self._baseline
            row = self._latest(conn)
            history = conn.execute(
                "SELECT revision, created_at, editor, reason FROM ops_config_drafts ORDER BY revision DESC LIMIT 30"
            ).fetchall()
        return {
            **self._metadata(view), "current_environments": view.data(),
            "published_history": [dict(entry) for entry in publications],
            "workers": [{**dict(w), "in_sync": w["env_revision"] == view.revision and
                         w["env_sha256"] in (None, view.sha256)} for w in workers],
            "baseline": baseline,
            "draft": self._body(row) if row else {"revision": 0, **deepcopy(baseline)},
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
        baseline = self._baseline
        for title, before, after in (
            ("服务器环境", _json(baseline["environment"], pretty=True), _json(snapshot["environment"], pretty=True)),
            ("规划说明", baseline["catalog"]["guide"], snapshot["catalog"]["guide"]),
            ("调用合同", _catalog_contracts(baseline["catalog"]), _catalog_contracts(snapshot["catalog"])),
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
