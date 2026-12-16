from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from .gmt_server_tab import gmt_origin
from .model_discovery import channel_fingerprint, mask_api_key, normalize_base_url, source_host


class ConfigError(ValueError):
    """Raised when the JSON configuration is missing or invalid."""


Provider = Literal["openai_compatible", "openai_responses", "claude_messages"]
AI_PROVIDERS = ("openai_compatible", "openai_responses", "claude_messages")
RuntimeRole = Literal["local", "gateway", "worker"]


def _require_positive_number(value: float, label: str) -> float:
    if value <= 0:
        raise ConfigError("{} 必须大于 0".format(label))
    return value


def _require_positive_integer(value: int, label: str) -> int:
    if type(value) is not int:
        raise ConfigError("{} 必须是正整数".format(label))
    if value <= 0:
        raise ConfigError("{} 必须大于 0".format(label))
    return value


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000


@dataclass(frozen=True)
class FeishuConfig:
    app_id: str
    app_secret: str
    verification_token: str = ""
    encrypt_key: str = ""
    base_url: str = "https://open.feishu.cn"


@dataclass(frozen=True)
class AIConfig:
    provider: Provider
    base_url: str
    api_key: str
    model: str
    system_prompt: str = "你是一个飞书里的 AI 助手，请用简洁、准确的中文回答。"
    temperature: float = 0.2
    max_tokens: int = 2048
    timeout_seconds: float = 60.0


# 一个模型配置即可独立使用，也可作为 AI 池中的一项。
AI_POOL_STRATEGIES = ("random", "round_robin", "fallback")


@dataclass(frozen=True)
class AIPoolConfig:
    """一组可调用的模型及其选路策略。

    每种策略在某个模型失败后都会继续尝试下一个，差别只在首选顺序：
    ``random`` 打乱顺序，``round_robin`` 轮转起点，``fallback`` 恒从第一个
    开始。这样单个模型抖动不会让整条请求失败，同时又能分摊调用负载。
    """

    strategy: str = "random"
    models: tuple[AIConfig, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.models)


# AI 用途：planning = 自然语言 → 受限计划参数；chat = 聊天与知识问答；
# interpretation = 执行结果研读（失败诊断、模板生成、查询解读）。
AI_ROLES = ("planning", "chat", "interpretation")


@dataclass(frozen=True)
class ConversationConfig:
    max_history_messages: int = 12


@dataclass(frozen=True)
class KnowledgeBaseConfig:
    enabled: bool = False
    type: str = "dual_chain_vault"
    vault_path: str = ""
    min_score: int = 3
    max_results: int = 5
    max_context_chars: int = 12000
    fallback_when_miss: str = "answer_with_notice"


@dataclass(frozen=True)
class BotConfig:
    name: str = "AI助手"


@dataclass(frozen=True)
class JobQueueConfig:
    enabled: bool = True
    database_path: str = "data/feishu_bot.sqlite3"
    recovery_window_seconds: int = 600
    max_concurrent: int = 4


@dataclass(frozen=True)
class MuliuRouteConfig:
    """One Worker-local Muliu connection profile.

    This profile is never sent to Gateway or Feishu.  Its identifier is a safe,
    fixed route name; URL, credentials, and task id remain in the Worker
    configuration.
    """

    identifier: str
    task_id: int = 0
    enabled: bool = True
    base_url: str = ""
    username: str = ""
    password: str = ""


@dataclass(frozen=True)
class MuliuConfig:
    enabled: bool = True
    # Legacy local-mode connection fields. Worker mode must use ``routes`` only.
    base_url: str = ""
    username: str = ""
    password: str = ""
    routes: dict[str, MuliuRouteConfig] = field(default_factory=dict)
    task_id: int = 89
    step: int = 11
    script_index: int = 0
    parameter_index: int = 0
    # Interval between selected-task log polls after a confirmed operation is submitted.
    log_wait_seconds: float = 5.0
    # Maximum time to wait for the selected task's AI_OP_END terminal marker.
    log_completion_timeout_seconds: float = 1800.0
    # Delay after start exits before checking whether game processes finished initializing.
    start_verification_wait_seconds: float = 60.0
    request_timeout_seconds: float = 20.0
    script_root: str = "/home/serverGeneralScript"
    script_catalog_path: str = "config/muliu_script_catalog.md"
    max_steps: int = 10
    max_arguments_per_step: int = 32
    max_argument_length: int = 1024
    confirmation_prefix: str = "确认执行"
    confirmation_timeout_seconds: int = 600
    blocked_keywords: tuple[str, ...] = field(default_factory=tuple)
    blocked_patterns: tuple[str, ...] = field(default_factory=tuple)


def muliu_config_for_route(config: MuliuConfig, region: str, identifier: str) -> MuliuConfig:
    """Return one exact Worker-local Muliu profile; never fall back between routes."""
    expected_identifiers = {"cn": "route-cn", "overseas": "route-overseas"}
    if expected_identifiers.get(region) != identifier:
        raise ConfigError("Worker 路由分类与路由标识不匹配")
    profile = config.routes.get(region)
    if profile is None or profile.identifier != identifier:
        raise ConfigError("Worker 本地未配置受控路由 {}".format(identifier))
    if not profile.enabled:
        raise ConfigError("Worker 受控路由 {} 未启用".format(identifier))
    if not profile.base_url or not profile.username or not profile.password:
        raise ConfigError("Worker 受控路由 {} 缺少 URL 或登录凭据".format(identifier))
    if profile.task_id <= 0:
        raise ConfigError("Worker 受控路由 {} 缺少有效任务 ID".format(identifier))
    return replace(
        config,
        base_url=profile.base_url,
        username=profile.username,
        password=profile.password,
        task_id=profile.task_id,
    )


@dataclass(frozen=True)
class RuntimeConfig:
    """Select where confirmed Muliu plans are executed.

    ``local`` keeps planning and execution in one process. ``gateway`` queues a
    confirmed plan for an intranet worker. ``worker`` claims those plans and is
    the only role that connects to Muliu.
    """

    role: RuntimeRole = "local"
    worker_token: str = ""
    worker_id: str = ""
    gateway_base_url: str = ""
    poll_interval_seconds: float = 5.0
    heartbeat_interval_seconds: float = 30.0
    lease_timeout_seconds: float = 180.0


@dataclass(frozen=True)
class ScriptKnowledgeConfig:
    enabled: bool = True
    path: str = "knowledge"
    min_score: int = 2
    max_results: int = 3
    max_context_chars: int = 10000


@dataclass(frozen=True)
class ConversationLogConfig:
    enabled: bool = True
    directory: str = "logs/conversations"
    max_text_chars: int = 12000


@dataclass(frozen=True)
class ExecutionInterpretationConfig:
    """Gateway-side background AI interpretation of trusted execution results.

    Interpretation never blocks result delivery: the trusted card is sent first
    and the AI reading only updates its explanation afterwards.
    """

    enabled: bool = True
    background_timeout_seconds: float = 45.0
    server_environments_path: str = "config/server_environments.json"
    max_execution_data_chars: int = 12000
    max_concurrent: int = 2
    artifact_retention_days: int = 90


DEFAULT_CLEAR_TRIGGER_PATHS = (
    "/home/serverGeneralScript/clear",
    "/home/serverGeneralScript/clear_logic_game.py",
    "/home/serverGeneralScript/clear_zone.py",
    "/home/serverGeneralScript/cleardb.py",
)


@dataclass(frozen=True)
class ClearNotificationConfig:
    """Clear-data notices (prepared / executing) pushed by the Gateway to a WeCom group robot."""

    enabled: bool = False
    # Fallback group: used for servers whose region has no entry in ``region_webhooks``.
    webhook_url: str = ""
    # Region key (``server_environments.json`` regions) -> WeCom group robot URL.
    region_webhooks: dict[str, str] = field(default_factory=dict)
    # Groups copied on every clear notice (all regions, one combined message).
    cc_webhooks: tuple[str, ...] = ()
    mention_all: bool = True
    timeout_seconds: float = 5.0
    trigger_paths: tuple[str, ...] = DEFAULT_CLEAR_TRIGGER_PATHS


@dataclass(frozen=True)
class AdminConfig:
    """Template review page. Always bound to 127.0.0.1.

    Reach it via SSH tunnel, or publicly through nginx + Cloudflare Access; in the
    latter case the page verifies the Access JWT itself (``access_*`` below).
    """

    enabled: bool = False
    port: int = 8901
    # Cloudflare Access: team domain (xxx.cloudflareaccess.com) and the application's AUD tag.
    access_team_domain: str = ""
    access_aud: str = ""
    # Opt-in. The single editor must authenticate through Cloudflare Access.
    ops_config_editor_email: str = ""


@dataclass(frozen=True)
class ServerManagerConfig:
    """Worker-side Server Manager API route (design: docs/superpowers/specs/2026-11-04-server-manager-executor.md).

    Master switch only; which capability uses the API is switched per region on the Gateway admin page.
    """

    enabled: bool = False
    # Environment YAML name; only qa_test exists. Empty = do not send ``env`` (in case the API drops it).
    env: str = "qa_test"
    # Region (cn / overseas) -> instance base URL, e.g. https://example.com (``/server_manager/api`` is appended).
    regions: dict[str, str] = field(default_factory=dict)
    poll_interval_seconds: float = 3.0
    task_timeout_seconds: float = 900.0
    request_timeout_seconds: float = 30.0
    inventory_ttl_seconds: float = 600.0


@dataclass(frozen=True)
class BayeCheckConfig:
    """Worker-side 新服开服配置检查 via the UI-automation API (design: docs/superpowers/specs/2026-11-06-baye-open-time-check.md)."""

    enabled: bool = False
    base_url: str = ""
    default_serial: str = ""
    # 服号 → 完整服务器名 / 账号 / 密码 / 设备；stays on the Worker (gitignored), never sent to the Gateway or AI.
    accounts_path: str = "config/baye_accounts.xlsx"
    state_path: str = "data/baye_checks_pending.json"
    poll_interval_seconds: float = 3.0
    timeout_seconds: float = 3600.0
    request_timeout_seconds: float = 30.0


@dataclass(frozen=True)
class AppConfig:
    server: ServerConfig
    feishu: FeishuConfig
    ai: AIPoolConfig
    conversation: ConversationConfig
    knowledge_base: KnowledgeBaseConfig
    bot: BotConfig
    job_queue: JobQueueConfig
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    muliu: MuliuConfig = field(default_factory=MuliuConfig)
    script_knowledge: ScriptKnowledgeConfig = field(default_factory=ScriptKnowledgeConfig)
    conversation_log: ConversationLogConfig = field(default_factory=ConversationLogConfig)
    execution_interpretation: ExecutionInterpretationConfig = field(default_factory=ExecutionInterpretationConfig)
    admin: AdminConfig = field(default_factory=AdminConfig)
    clear_notification: ClearNotificationConfig = field(default_factory=ClearNotificationConfig)
    server_manager: ServerManagerConfig = field(default_factory=ServerManagerConfig)
    baye_check: BayeCheckConfig = field(default_factory=BayeCheckConfig)
    gmt_origins: dict[str, str] = field(default_factory=dict)
    # 按用途选择的模型池；未配置 ai.pools 时为空，所有用途共用 ``ai``。
    ai_routes: dict[str, AIPoolConfig] = field(default_factory=dict)

    def ai_for(self, role: str) -> AIPoolConfig:
        """Return the model pool serving ``role`` (falls back to ``ai``)."""
        return self.ai_routes.get(role, self.ai)


def _require_str(data: dict[str, Any], key: str, section: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"Missing required {section}.{key}")
    return value


def _load_muliu_routes(raw: Any, *, runtime_role: RuntimeRole) -> dict[str, MuliuRouteConfig]:
    if raw is None:
        if runtime_role == "worker":
            raise ConfigError("Worker 必须配置 muliu.routes.cn 和 muliu.routes.overseas")
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("muliu.routes 必须是对象")
    if set(raw) != {"cn", "overseas"}:
        raise ConfigError("muliu.routes 必须且只能包含 cn 和 overseas")

    expected_identifiers = {"cn": "route-cn", "overseas": "route-overseas"}
    routes: dict[str, MuliuRouteConfig] = {}
    for region, expected_identifier in expected_identifiers.items():
        route_raw = raw.get(region)
        if not isinstance(route_raw, dict):
            raise ConfigError("muliu.routes.{} 必须是对象".format(region))
        identifier = str(route_raw.get("identifier", "")).strip()
        if identifier != expected_identifier:
            raise ConfigError(
                "muliu.routes.{}.identifier 必须为 {}".format(region, expected_identifier)
            )
        enabled = bool(route_raw.get("enabled", True))
        task_id = route_raw.get("task_id", 0)
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise ConfigError("muliu.routes.{}.task_id 必须是正整数".format(region))
        base_url = str(route_raw.get("base_url", "")).rstrip("/")
        username = str(route_raw.get("username", ""))
        password = str(route_raw.get("password", ""))
        if runtime_role == "worker" and (not enabled or not base_url or not username or not password):
            raise ConfigError("Worker 的 muliu.routes.{} 必须启用且包含 URL、账号和密码".format(region))
        routes[region] = MuliuRouteConfig(
            identifier=identifier,
            task_id=task_id,
            enabled=enabled,
            base_url=base_url,
            username=username,
            password=password,
        )
    return routes


def _load_runtime(raw: dict[str, Any]) -> RuntimeConfig:
    role = str(raw.get("role", "local")).strip()
    if role not in ("local", "gateway", "worker"):
        raise ConfigError("runtime.role 必须是 local、gateway 或 worker")

    worker_token = str(raw.get("worker_token", "")).strip()
    worker_id = str(raw.get("worker_id", "")).strip()
    gateway_base_url = str(raw.get("gateway_base_url", "")).rstrip("/")
    poll_interval_seconds = _require_positive_number(
        float(raw.get("poll_interval_seconds", 5)),
        "runtime.poll_interval_seconds",
    )
    heartbeat_interval_seconds = _require_positive_number(
        float(raw.get("heartbeat_interval_seconds", 30)),
        "runtime.heartbeat_interval_seconds",
    )
    lease_timeout_seconds = _require_positive_number(
        float(raw.get("lease_timeout_seconds", 180)),
        "runtime.lease_timeout_seconds",
    )
    if heartbeat_interval_seconds >= lease_timeout_seconds:
        raise ConfigError("runtime.heartbeat_interval_seconds 必须小于 runtime.lease_timeout_seconds")
    if role in ("gateway", "worker") and not worker_token:
        raise ConfigError("runtime.worker_token 不能为空")
    if role == "worker" and not worker_id:
        raise ConfigError("runtime.worker_id 不能为空")
    if role == "worker" and not gateway_base_url.startswith("https://"):
        raise ConfigError("runtime.gateway_base_url 必须是 HTTPS 地址")

    return RuntimeConfig(
        role=role,  # type: ignore[arg-type]
        worker_token=worker_token,
        worker_id=worker_id,
        gateway_base_url=gateway_base_url,
        poll_interval_seconds=poll_interval_seconds,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        lease_timeout_seconds=lease_timeout_seconds,
    )


def _load_ai_model(raw: Any, *, section: str, defaults: AIConfig | None = None) -> AIConfig:
    """Load one model entry, inheriting unset generation fields from ``defaults``."""
    if not isinstance(raw, dict):
        raise ConfigError("{} 必须是 JSON 对象".format(section))
    provider = _require_str(raw, "provider", section)
    if provider not in AI_PROVIDERS:
        raise ConfigError("Unsupported {}.provider: {}".format(section, provider))

    def pick(key, default, cast=str):
        if key in raw:
            return cast(raw[key])
        if defaults is not None:
            return getattr(defaults, key)
        return default

    timeout_value = raw.get("timeout_seconds", defaults.timeout_seconds if defaults else 60)
    return AIConfig(
        provider=provider,  # type: ignore[arg-type]
        base_url=_require_str(raw, "base_url", section).rstrip("/"),
        api_key=_require_str(raw, "api_key", section),
        model=_require_str(raw, "model", section),
        system_prompt=pick("system_prompt", defaults.system_prompt if defaults else "你是一个飞书里的 AI 助手，请用简洁、准确的中文回答。"),
        temperature=float(pick("temperature", defaults.temperature if defaults else 0.2)),
        max_tokens=int(pick("max_tokens", defaults.max_tokens if defaults else 2048)),
        timeout_seconds=_require_positive_number(float(timeout_value), "{}.timeout_seconds".format(section)),
    )


def _load_admin(raw: dict[str, Any]) -> AdminConfig:
    team_domain = str(raw.get("access_team_domain", "")).strip()
    aud = str(raw.get("access_aud", "")).strip()
    if bool(team_domain) != bool(aud):
        raise ConfigError("admin.access_team_domain 与 admin.access_aud 必须同时填写或同时留空")
    if team_domain and not team_domain.removeprefix("https://").endswith(".cloudflareaccess.com"):
        raise ConfigError("admin.access_team_domain 应形如 xxx.cloudflareaccess.com")
    editor = raw.get("ops_config_editor_email", "")
    return AdminConfig(
        enabled=bool(raw.get("enabled", False)),
        port=_require_positive_integer(int(raw.get("port", 8901)), "admin.port"),
        access_team_domain=team_domain,
        access_aud=aud,
        ops_config_editor_email=editor.strip().casefold() if isinstance(editor, str) else "",
    )


def _load_clear_notification(raw: Any) -> ClearNotificationConfig:
    if not isinstance(raw, dict):
        raise ConfigError("clear_notification section must be a JSON object")
    enabled = bool(raw.get("enabled", False))
    webhook_url = str(raw.get("webhook_url", "")).strip()
    region_raw = raw.get("region_webhooks", {})
    if not isinstance(region_raw, dict) or not all(
        isinstance(key, str) and key and isinstance(value, str) for key, value in region_raw.items()
    ):
        raise ConfigError("clear_notification.region_webhooks 必须是 {区服: 企微地址} 对象")
    region_webhooks = {key: value.strip() for key, value in region_raw.items() if value.strip()}
    cc_raw = raw.get("cc_webhooks", [])
    if not isinstance(cc_raw, list) or not all(isinstance(item, str) for item in cc_raw):
        raise ConfigError("clear_notification.cc_webhooks 必须是企微地址数组")
    cc_webhooks = tuple(dict.fromkeys(item.strip() for item in cc_raw if item.strip()))
    if enabled and not webhook_url and not region_webhooks and not cc_webhooks:
        raise ConfigError("clear_notification.enabled 为 true 时必须填写 webhook_url、region_webhooks 或 cc_webhooks")
    if enabled:
        for label, url in (
            [("webhook_url", webhook_url)]
            + [("region_webhooks.{}".format(key), value) for key, value in region_webhooks.items()]
            + [("cc_webhooks[{}]".format(index), value) for index, value in enumerate(cc_webhooks)]
        ):
            if url and not url.startswith(("http://", "https://")):
                raise ConfigError("clear_notification.{} 必须以 http:// 或 https:// 开头".format(label))
    trigger_paths = raw.get("trigger_paths", list(DEFAULT_CLEAR_TRIGGER_PATHS))
    if not isinstance(trigger_paths, list) or not trigger_paths or not all(isinstance(item, str) and item for item in trigger_paths):
        raise ConfigError("clear_notification.trigger_paths 必须是非空字符串数组")
    return ClearNotificationConfig(
        enabled=enabled,
        webhook_url=webhook_url,
        region_webhooks=region_webhooks,
        cc_webhooks=cc_webhooks,
        mention_all=bool(raw.get("mention_all", True)),
        timeout_seconds=_require_positive_number(
            float(raw.get("timeout_seconds", 5)), "clear_notification.timeout_seconds"
        ),
        trigger_paths=tuple(trigger_paths),
    )


def _load_server_manager(raw: Any) -> ServerManagerConfig:
    if not isinstance(raw, dict):
        raise ConfigError("server_manager section must be a JSON object")
    regions_raw = raw.get("regions", {})
    if not isinstance(regions_raw, dict) or not all(
        key in ("cn", "overseas") and isinstance(value, str) for key, value in regions_raw.items()
    ):
        raise ConfigError("server_manager.regions 必须是 {cn|overseas: 地址} 对象")
    regions = {key: value.strip().rstrip("/") for key, value in regions_raw.items() if value.strip()}
    for key, value in regions.items():
        if not value.startswith(("http://", "https://")):
            raise ConfigError("server_manager.regions.{} 必须以 http:// 或 https:// 开头".format(key))
    enabled = bool(raw.get("enabled", False))
    if enabled and not regions:
        raise ConfigError("server_manager.enabled 为 true 时必须填写 regions")
    return ServerManagerConfig(
        enabled=enabled,
        env=str(raw.get("env", "qa_test")).strip(),
        regions=regions,
        poll_interval_seconds=_require_positive_number(float(raw.get("poll_interval_seconds", 3)), "server_manager.poll_interval_seconds"),
        task_timeout_seconds=_require_positive_number(float(raw.get("task_timeout_seconds", 900)), "server_manager.task_timeout_seconds"),
        request_timeout_seconds=_require_positive_number(float(raw.get("request_timeout_seconds", 30)), "server_manager.request_timeout_seconds"),
        inventory_ttl_seconds=_require_positive_number(float(raw.get("inventory_ttl_seconds", 600)), "server_manager.inventory_ttl_seconds"),
    )


def _load_baye_check(raw: Any) -> BayeCheckConfig:
    if not isinstance(raw, dict):
        raise ConfigError("baye_check section must be a JSON object")
    enabled = bool(raw.get("enabled", False))
    base_url = str(raw.get("base_url", "")).strip().rstrip("/")
    if enabled and not base_url.startswith(("http://", "https://")):
        raise ConfigError("baye_check.base_url 必须以 http:// 或 https:// 开头")
    return BayeCheckConfig(
        enabled=enabled,
        base_url=base_url,
        default_serial=str(raw.get("default_serial", "")).strip(),
        accounts_path=str(raw.get("accounts_path", "config/baye_accounts.xlsx")).strip(),
        state_path=str(raw.get("state_path", "data/baye_checks_pending.json")).strip(),
        poll_interval_seconds=_require_positive_number(float(raw.get("poll_interval_seconds", 3)), "baye_check.poll_interval_seconds"),
        timeout_seconds=_require_positive_number(float(raw.get("timeout_seconds", 3600)), "baye_check.timeout_seconds"),
        request_timeout_seconds=_require_positive_number(float(raw.get("request_timeout_seconds", 30)), "baye_check.request_timeout_seconds"),
    )


def _load_ai_pool(raw: Any) -> AIPoolConfig:
    """Load the default model pool from the ``ai`` section.

    Single-pool shapes:

    * pool form — ``ai.models`` is a non-empty array of connection entries.
      Shared generation parameters live in ``ai.defaults`` and apply to every
      model unless the entry overrides them, so the entries stay flat and no
      model looks like the "primary" one. ``strategy`` only decides which
      model is tried first; every strategy falls through to the next on
      failure.
    * legacy single-model form — ``ai`` carries ``provider`` / ``base_url``
      directly, treated as a one-entry pool so existing configs keep working.

    Per-role pools (``ai.pools`` + ``ai.routing``): see :func:`_load_ai_routing`;
    this function then returns the default pool.
    """
    if not isinstance(raw, dict):
        raise ConfigError("ai section must be a JSON object")
    if "pools" in raw:
        return _load_ai_routing(raw)["default"]
    if "models" not in raw:
        return AIPoolConfig(strategy="fallback", models=(_load_ai_model(raw, section="ai"),))
    return _load_pool_entry(raw, section="ai", shared_defaults=raw.get("defaults", {}), own_defaults={})


def _load_pool_entry(
    raw: dict[str, Any],
    *,
    section: str,
    shared_defaults: Any,
    own_defaults: Any,
) -> AIPoolConfig:
    models_raw = raw.get("models")
    if not isinstance(models_raw, list) or not models_raw:
        raise ConfigError("{}.models 必须是非空数组".format(section))
    strategy = str(raw.get("strategy", "random"))
    if strategy not in AI_POOL_STRATEGIES:
        raise ConfigError(
            "{}.strategy 必须是 {} 之一，当前为 {!r}".format(section, " / ".join(AI_POOL_STRATEGIES), strategy)
        )
    if not isinstance(shared_defaults, dict):
        raise ConfigError("ai.defaults 必须是 JSON 对象")
    if not isinstance(own_defaults, dict):
        raise ConfigError("{}.defaults 必须是 JSON 对象".format(section))
    # defaults 本身不是可调用模型：只承载共享的生成参数，连接信息必须由每个
    # model 自己给出。用一个占位连接把共享字段解析成 AIConfig 再被继承。
    merged = dict(shared_defaults)
    merged.update(own_defaults)
    merged.update(provider="openai_compatible", base_url="x", api_key="x", model="x")
    shared = _load_ai_model(merged, section="{}.defaults".format(section))
    ranked_entries: list[tuple[int, int, Any]] = []
    for index, item in enumerate(models_raw):
        if isinstance(item, dict):
            if "enabled" in item and not isinstance(item["enabled"], bool):
                raise ConfigError("{}.models[{}].enabled 必须是布尔值".format(section, index))
            if item.get("enabled", True) is False:
                continue
            raw_prio = item.get("priority", 0)
            if isinstance(raw_prio, bool) or not isinstance(raw_prio, int):
                raise ConfigError("{}.models[{}].priority 必须是整数".format(section, index))
            priority = raw_prio
        else:
            priority = 0
        ranked_entries.append((priority, index, item))
    if not ranked_entries:
        raise ConfigError("{}.models 至少保留一个启用模型".format(section))
    ranked_entries.sort(key=lambda entry: (-entry[0], entry[1]))
    models = tuple(
        _load_ai_model(item, section="{}.models[{}]".format(section, index), defaults=shared)
        for _prio, index, item in ranked_entries
    )
    return AIPoolConfig(strategy=strategy, models=models)


def _load_ai_routing(raw: dict[str, Any]) -> dict[str, AIPoolConfig]:
    """Load named pools and resolve every role (plus ``default``) to one pool.

    ``ai.pools`` maps a pool name to ``{strategy, models, defaults?}``; a pool's
    own ``defaults`` override ``ai.defaults`` (e.g. a shorter timeout for a
    fast pool). ``ai.routing`` maps roles in :data:`AI_ROLES` (or ``default``)
    to pool names. Unrouted roles use ``default`` when given, else the first pool.
    """
    if "models" in raw:
        raise ConfigError("ai.pools 与 ai.models 不能同时配置")
    pools_raw = raw.get("pools")
    if not isinstance(pools_raw, dict) or not pools_raw:
        raise ConfigError("ai.pools 必须是非空 JSON 对象")
    pools: dict[str, AIPoolConfig] = {}
    for name, entry in pools_raw.items():
        section = "ai.pools.{}".format(name)
        if not isinstance(entry, dict):
            raise ConfigError("{} 必须是 JSON 对象".format(section))
        pools[str(name)] = _load_pool_entry(
            entry,
            section=section,
            shared_defaults=raw.get("defaults", {}),
            own_defaults=entry.get("defaults", {}),
        )
    routing_raw = raw.get("routing", {})
    if not isinstance(routing_raw, dict):
        raise ConfigError("ai.routing 必须是 JSON 对象")
    routed: dict[str, AIPoolConfig] = {}
    allowed = (*AI_ROLES, "default")
    for role, pool_name in routing_raw.items():
        if role not in allowed:
            raise ConfigError("ai.routing 不支持的用途 {!r}，可选：{}".format(role, " / ".join(allowed)))
        if pool_name not in pools:
            raise ConfigError("ai.routing.{} 指向不存在的池 {!r}".format(role, pool_name))
        routed[role] = pools[pool_name]
    default_pool = routed.get("default", next(iter(pools.values())))
    resolved = {role: routed.get(role, default_pool) for role in AI_ROLES}
    resolved["default"] = default_pool
    return resolved


def load_config(path: str | Path = "config/config.json") -> AppConfig:
    config_path = Path(path)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON config: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Config root must be a JSON object")

    server_raw = raw.get("server", {})
    feishu_raw = raw.get("feishu", {})
    ai_raw = raw.get("ai", {})
    conversation_raw = raw.get("conversation", {})
    knowledge_base_raw = raw.get("knowledge_base", {})
    bot_raw = raw.get("bot", {})
    job_queue_raw = raw.get("job_queue", {})
    muliu_raw = raw.get("muliu", {})
    runtime_raw = raw.get("runtime", {})
    script_knowledge_raw = raw.get("script_knowledge", {})
    conversation_log_raw = raw.get("conversation_log", {})
    execution_interpretation_raw = raw.get("execution_interpretation", {})
    admin_raw = raw.get("admin", {})
    clear_notification_raw = raw.get("clear_notification", {})

    if not isinstance(server_raw, dict) or not isinstance(feishu_raw, dict) or not isinstance(ai_raw, dict):
        raise ConfigError("server, feishu, and ai sections must be JSON objects")
    if not isinstance(muliu_raw, dict):
        raise ConfigError("muliu section must be a JSON object")
    if not isinstance(runtime_raw, dict):
        raise ConfigError("runtime section must be a JSON object")
    runtime = _load_runtime(runtime_raw)
    configured_gmt_origins = {}
    if runtime.role == "worker":
        gmt = raw.get("gmt", {})
        if not isinstance(gmt, dict):
            raise ConfigError("gmt 必须是对象")
        origins = gmt.get("origins", {})
        if not isinstance(origins, dict) or set(origins) - {"cn", "overseas"}:
            raise ConfigError("gmt.origins 必须按 cn 和 overseas 配置")
        for region, origin in {"overseas": gmt.get("origin", ""), **origins}.items():
            try:
                if not isinstance(origin, str):
                    raise ValueError
                if origin:
                    configured_gmt_origins[region] = gmt_origin(origin)
            except ValueError as exc:
                raise ConfigError(f"gmt.origins.{region} 必须是 HTTPS 站点地址") from exc
    muliu_routes = _load_muliu_routes(muliu_raw.get("routes"), runtime_role=runtime.role)
    if not isinstance(script_knowledge_raw, dict):
        raise ConfigError("script_knowledge section must be a JSON object")
    if not isinstance(conversation_log_raw, dict):
        raise ConfigError("conversation_log section must be a JSON object")
    if not isinstance(execution_interpretation_raw, dict):
        raise ConfigError("execution_interpretation section must be a JSON object")
    if not isinstance(admin_raw, dict):
        raise ConfigError("admin section must be a JSON object")
    clear_notification = _load_clear_notification(clear_notification_raw)

    ai_routes: dict[str, AIPoolConfig] = {}
    if not ai_raw and runtime.role == "worker":
        # Worker 不调用 AI，允许完全不配 ai 段。
        ai_pool = AIPoolConfig()
    elif isinstance(ai_raw, dict) and "pools" in ai_raw:
        resolved = _load_ai_routing(ai_raw)
        ai_pool = resolved["default"]
        ai_routes = {role: resolved[role] for role in AI_ROLES}
    else:
        ai_pool = _load_ai_pool(ai_raw)

    config = AppConfig(
        server=ServerConfig(
            host=str(server_raw.get("host", "127.0.0.1")),
            port=int(server_raw.get("port", 8000)),
        ),
        feishu=FeishuConfig(
            app_id=(
                str(feishu_raw.get("app_id", ""))
                if runtime.role == "worker"
                else _require_str(feishu_raw, "app_id", "feishu")
            ),
            app_secret=(
                str(feishu_raw.get("app_secret", ""))
                if runtime.role == "worker"
                else _require_str(feishu_raw, "app_secret", "feishu")
            ),
            verification_token=str(feishu_raw.get("verification_token", "")),
            encrypt_key=str(feishu_raw.get("encrypt_key", "")),
            base_url=str(feishu_raw.get("base_url", "https://open.feishu.cn")).rstrip("/"),
        ),
        ai=ai_pool,
        conversation=ConversationConfig(
            max_history_messages=int(conversation_raw.get("max_history_messages", 12))
            if isinstance(conversation_raw, dict)
            else 12
        ),
        knowledge_base=KnowledgeBaseConfig(
            enabled=bool(knowledge_base_raw.get("enabled", False)) if isinstance(knowledge_base_raw, dict) else False,
            type=str(knowledge_base_raw.get("type", "dual_chain_vault")) if isinstance(knowledge_base_raw, dict) else "dual_chain_vault",
            vault_path=str(knowledge_base_raw.get("vault_path", "")) if isinstance(knowledge_base_raw, dict) else "",
            min_score=int(knowledge_base_raw.get("min_score", 3)) if isinstance(knowledge_base_raw, dict) else 3,
            max_results=int(knowledge_base_raw.get("max_results", 5)) if isinstance(knowledge_base_raw, dict) else 5,
            max_context_chars=int(knowledge_base_raw.get("max_context_chars", 12000)) if isinstance(knowledge_base_raw, dict) else 12000,
            fallback_when_miss=str(knowledge_base_raw.get("fallback_when_miss", "answer_with_notice")) if isinstance(knowledge_base_raw, dict) else "answer_with_notice",
        ),
        bot=BotConfig(
            name=str(bot_raw.get("name", "AI助手")) if isinstance(bot_raw, dict) else "AI助手"
        ),
        job_queue=JobQueueConfig(
            enabled=bool(job_queue_raw.get("enabled", True)) if isinstance(job_queue_raw, dict) else True,
            database_path=str(job_queue_raw.get("database_path", "data/feishu_bot.sqlite3")) if isinstance(job_queue_raw, dict) else "data/feishu_bot.sqlite3",
            recovery_window_seconds=_require_positive_integer(
                int(job_queue_raw.get("recovery_window_seconds", 600)) if isinstance(job_queue_raw, dict) else 600,
                "job_queue.recovery_window_seconds",
            ),
            max_concurrent=_require_positive_integer(
                job_queue_raw.get("max_concurrent", 4) if isinstance(job_queue_raw, dict) else 4,
                "job_queue.max_concurrent",
            ),
        ),
        runtime=runtime,
        muliu=MuliuConfig(
            enabled=bool(muliu_raw.get("enabled", True)),
            base_url=str(muliu_raw.get("base_url", "")).rstrip("/"),
            username=str(muliu_raw.get("username", "")),
            password=str(muliu_raw.get("password", "")),
            routes=muliu_routes,
            task_id=int(muliu_raw.get("task_id", 89)),
            step=int(muliu_raw.get("step", 11)),
            script_index=int(muliu_raw.get("script_index", 0)),
            parameter_index=int(muliu_raw.get("parameter_index", 0)),
            log_wait_seconds=_require_positive_number(
                float(muliu_raw.get("log_wait_seconds", 5)),
                "muliu.log_wait_seconds",
            ),
            log_completion_timeout_seconds=_require_positive_number(
                float(muliu_raw.get("log_completion_timeout_seconds", 1800)),
                "muliu.log_completion_timeout_seconds",
            ),
            start_verification_wait_seconds=_require_positive_number(
                float(muliu_raw.get("start_verification_wait_seconds", 60)),
                "muliu.start_verification_wait_seconds",
            ),
            request_timeout_seconds=_require_positive_number(
                float(muliu_raw.get("request_timeout_seconds", 20)),
                "muliu.request_timeout_seconds",
            ),
            script_root=str(muliu_raw.get("script_root", "/home/serverGeneralScript")),
            script_catalog_path=str(muliu_raw.get("script_catalog_path", "config/muliu_script_catalog.md")),
            max_steps=int(muliu_raw.get("max_steps", 10)),
            max_arguments_per_step=int(muliu_raw.get("max_arguments_per_step", 32)),
            max_argument_length=int(muliu_raw.get("max_argument_length", 1024)),
            confirmation_prefix=str(muliu_raw.get("confirmation_prefix", "确认执行")),
            confirmation_timeout_seconds=_require_positive_integer(
                int(muliu_raw.get("confirmation_timeout_seconds", 600)),
                "muliu.confirmation_timeout_seconds",
            ),
            blocked_keywords=tuple(str(item) for item in muliu_raw.get("blocked_keywords", [])),
            blocked_patterns=tuple(str(item) for item in muliu_raw.get("blocked_patterns", [])),
        ),
        script_knowledge=ScriptKnowledgeConfig(
            enabled=bool(script_knowledge_raw.get("enabled", True)),
            path=str(script_knowledge_raw.get("path", "knowledge")),
            min_score=int(script_knowledge_raw.get("min_score", 2)),
            max_results=int(script_knowledge_raw.get("max_results", 3)),
            max_context_chars=int(script_knowledge_raw.get("max_context_chars", 10000)),
        ),
        conversation_log=ConversationLogConfig(
            enabled=bool(conversation_log_raw.get("enabled", True)),
            directory=str(conversation_log_raw.get("directory", "logs/conversations")),
            max_text_chars=int(conversation_log_raw.get("max_text_chars", 12000)),
        ),
        execution_interpretation=ExecutionInterpretationConfig(
            enabled=bool(execution_interpretation_raw.get("enabled", True)),
            background_timeout_seconds=_require_positive_number(
                float(execution_interpretation_raw.get("background_timeout_seconds", 45)),
                "execution_interpretation.background_timeout_seconds",
            ),
            server_environments_path=str(
                execution_interpretation_raw.get("server_environments_path", "config/server_environments.json")
            ),
            max_execution_data_chars=_require_positive_integer(
                int(execution_interpretation_raw.get("max_execution_data_chars", 12000)),
                "execution_interpretation.max_execution_data_chars",
            ),
            max_concurrent=_require_positive_integer(
                int(execution_interpretation_raw.get("max_concurrent", 2)),
                "execution_interpretation.max_concurrent",
            ),
            artifact_retention_days=_require_positive_integer(
                int(execution_interpretation_raw.get("artifact_retention_days", 90)),
                "execution_interpretation.artifact_retention_days",
            ),
        ),
        admin=_load_admin(admin_raw),
        ai_routes=ai_routes,
        clear_notification=clear_notification,
        server_manager=_load_server_manager(raw.get("server_manager", {})),
        baye_check=_load_baye_check(raw.get("baye_check", {})),
        gmt_origins=configured_gmt_origins,
    )
    return config


def _collect_gateway_channels(ai: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """Collect sanitized Gateway AI channels plus server-only lookup map."""
    channels_out: list[dict[str, Any]] = []
    secret_map: dict[str, dict[str, str]] = {}
    raw_items: list[dict[str, Any]] = []
    if "pools" in ai and isinstance(ai["pools"], dict):
        for entry in ai["pools"].values():
            if isinstance(entry, dict) and isinstance(entry.get("models"), list):
                raw_items.extend(m for m in entry["models"] if isinstance(m, dict))
    elif "models" in ai and isinstance(ai["models"], list):
        raw_items.extend(m for m in ai["models"] if isinstance(m, dict))
    elif ai.get("base_url") and ai.get("api_key"):
        raw_items.append(ai)

    for item in raw_items:
        url = str(item.get("base_url") or "").strip()
        key = str(item.get("api_key") or "").strip()
        if not url or not key:
            continue
        provider = str(item.get("provider") or "openai_compatible")
        try:
            clean_url = normalize_base_url(url)
            cid = channel_fingerprint(clean_url, key)
        except ValueError:
            clean_url = url.rstrip("/")
            cid = channel_fingerprint("", key)
        if cid not in secret_map:
            secret_map[cid] = {"base_url": clean_url, "api_key": key, "provider": provider}
            channels_out.append({
                "channel_id": cid,
                "label": source_host(clean_url) or clean_url,
                "endpoint": clean_url,
                "key_hint": mask_api_key(key),
                "provider": provider,
            })
    return channels_out, secret_map


def resolve_gateway_channel(
    config_path: str | Path,
    *,
    channel_id: str = "",
    base_url: str = "",
    api_key: str = "",
    provider: str = "",
) -> tuple[str, str, str]:
    """Resolve (base_url, api_key, provider) using a new input or stored Gateway channel."""
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    ai = raw.get("ai") if isinstance(raw, dict) else {}
    _, secret_map = _collect_gateway_channels(ai if isinstance(ai, dict) else {})
    cid = str(channel_id or "").strip()
    clean_url = str(base_url or "").strip()
    clean_key = str(api_key or "").strip()
    if cid and cid in secret_map:
        stored = secret_map[cid]
        final_url = normalize_base_url(clean_url) if clean_url else stored["base_url"]
        final_key = clean_key or stored["api_key"]
        final_provider = provider or stored["provider"]
        return final_url, final_key, final_provider
    if not clean_url:
        raise ConfigError("请输入 API 链接或选择一个已存渠道")
    if not clean_key:
        raise ConfigError("新渠道必须填写 API Key")
    return normalize_base_url(clean_url), clean_key, provider or "openai_compatible"


def _sanitize_gateway_pool_models(models_raw: Any) -> list[dict[str, Any]]:
    if not isinstance(models_raw, list):
        return []
    result: list[dict[str, Any]] = []
    total = len(models_raw)
    for idx, item in enumerate(models_raw):
        if not isinstance(item, dict):
            continue
        name = str(item.get("model") or "").strip()
        if not name:
            continue
        prio = item.get("priority")
        priority = prio if isinstance(prio, int) and not isinstance(prio, bool) else max(10, (total - idx) * 10 + 50)
        url = str(item.get("base_url") or "").strip()
        key = str(item.get("api_key") or "").strip()
        cid = channel_fingerprint(url, key) if (url and key) else ""
        result.append({
            "model": name,
            "enabled": bool(item.get("enabled", True)),
            "priority": priority,
            "channel_id": cid,
            "source": source_host(url) if url else "",
            "provider": str(item.get("provider") or "openai_compatible"),
        })
    result.sort(key=lambda m: (-int(m["priority"]), m["model"]))
    return result


def describe_gateway_ai(config_path: str | Path) -> dict[str, Any]:
    """Return sanitized Gateway AI pool, channel & routing metadata (no secrets)."""
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    ai = raw.get("ai")
    if not isinstance(ai, dict):
        return {"mode": "single", "routing": {}, "pools": {}, "channels": [], "strategies": list(AI_POOL_STRATEGIES)}
    channels, _ = _collect_gateway_channels(ai)
    if "pools" in ai and isinstance(ai["pools"], dict) and ai["pools"]:
        pools_out: dict[str, Any] = {}
        shared_timeout = (ai.get("defaults") or {}).get("timeout_seconds") if isinstance(ai.get("defaults"), dict) else None
        for name, entry in ai["pools"].items():
            if not isinstance(entry, dict):
                continue
            own_timeout = (entry.get("defaults") or {}).get("timeout_seconds") if isinstance(entry.get("defaults"), dict) else None
            pools_out[str(name)] = {
                "strategy": str(entry.get("strategy", "random")),
                "timeout_seconds": own_timeout if own_timeout is not None else shared_timeout,
                "models": _sanitize_gateway_pool_models(entry.get("models") or []),
            }
        first_pool = next(iter(pools_out), "")
        raw_routing = ai.get("routing") if isinstance(ai.get("routing"), dict) else {}
        default_pool = str(raw_routing.get("default") or first_pool)
        routing_out = {role: str(raw_routing.get(role) or default_pool) for role in AI_ROLES}
        return {
            "mode": "pools",
            "routing": routing_out,
            "pools": pools_out,
            "channels": channels,
            "strategies": list(AI_POOL_STRATEGIES),
        }
    if "models" in ai and isinstance(ai["models"], list):
        pools_out = {
            "default": {
                "strategy": str(ai.get("strategy", "fallback")),
                "timeout_seconds": (ai.get("defaults") or {}).get("timeout_seconds") if isinstance(ai.get("defaults"), dict) else None,
                "models": _sanitize_gateway_pool_models(ai["models"]),
            }
        }
        return {
            "mode": "single",
            "routing": {role: "default" for role in AI_ROLES},
            "pools": pools_out,
            "channels": channels,
            "strategies": list(AI_POOL_STRATEGIES),
        }
    return {
        "mode": "single",
        "routing": {role: "default" for role in AI_ROLES},
        "pools": {
            "default": {
                "strategy": "fallback",
                "timeout_seconds": ai.get("timeout_seconds"),
                "models": [
                    {
                        "model": str(ai.get("model") or ""),
                        "enabled": True,
                        "priority": 100,
                        "channel_id": channels[0]["channel_id"] if channels else "",
                        "source": channels[0]["label"] if channels else "",
                        "provider": str(ai.get("provider") or "openai_compatible"),
                    }
                ] if ai.get("model") else [],
            }
        },
        "channels": channels,
        "strategies": list(AI_POOL_STRATEGIES),
    }


def _apply_pool_patch(
    pool_entry: dict[str, Any],
    patch: Any,
    *,
    pool_name: str,
    channel_secrets: dict[str, dict[str, str]],
) -> None:
    if not isinstance(patch, dict):
        raise ConfigError(f"pools.{pool_name} 必须是 JSON 对象")
    if "strategy" in patch:
        strategy = str(patch["strategy"])
        if strategy not in AI_POOL_STRATEGIES:
            raise ConfigError(f"pools.{pool_name}.strategy 必须是 {' / '.join(AI_POOL_STRATEGIES)} 之一")
        pool_entry["strategy"] = strategy
    if "models" in patch:
        updates_raw = patch["models"]
        if not isinstance(updates_raw, list):
            raise ConfigError(f"pools.{pool_name}.models 必须是数组")
        existing = pool_entry.get("models")
        if not isinstance(existing, list):
            raise ConfigError(f"pools.{pool_name} 不支持修改模型列表")
        by_key: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        by_name: dict[str, tuple[int, dict[str, Any]]] = {}
        for idx, item in enumerate(existing):
            if not isinstance(item, dict):
                continue
            mname = str(item.get("model") or "").strip()
            if not mname:
                continue
            url = str(item.get("base_url") or "").strip()
            key = str(item.get("api_key") or "").strip()
            cid = channel_fingerprint(url, key) if (url and key) else ""
            by_key.setdefault((mname, cid), (idx, dict(item)))
            by_name.setdefault(mname, (idx, dict(item)))

        rebuilt: list[tuple[int, dict[str, Any]]] = []
        seen: set[tuple[str, str]] = set()
        for pos, entry in enumerate(updates_raw):
            if not isinstance(entry, dict):
                raise ConfigError(f"pools.{pool_name}.models 每项必须是对象")
            name = str(entry.get("model") or "").strip()
            if not name:
                continue
            req_cid = str(entry.get("channel_id") or "").strip()
            prio = entry.get("priority", 0)
            if isinstance(prio, bool) or not isinstance(prio, int) or not (-1000 <= prio <= 10000):
                raise ConfigError(f"模型 {name} 优先级须在 -1000 到 10000 之间的整数")
            enabled = bool(entry.get("enabled", True))
            req_provider = str(entry.get("provider") or "").strip()
            req_url = str(entry.get("base_url") or entry.get("endpoint") or "").strip()
            req_key = str(entry.get("api_key") or "").strip()

            base_item: dict[str, Any] | None = None
            orig_idx = 10000 + pos
            if req_url and req_key:
                clean_url = normalize_base_url(req_url)
                resolved_cid = channel_fingerprint(clean_url, req_key)
                prov = req_provider or ("claude_messages" if name.lower().startswith("claude") else "openai_compatible")
                if prov not in AI_PROVIDERS:
                    raise ConfigError(f"不支持的 provider {prov!r}")
                base_item = {"provider": prov, "base_url": clean_url, "api_key": req_key, "model": name}
            else:
                pair = by_key.get((name, req_cid)) if req_cid else by_name.get(name)
                if pair is not None:
                    orig_idx, base_item = pair[0], dict(pair[1])
                elif req_cid and req_cid in channel_secrets:
                    ch = channel_secrets[req_cid]
                    prov = req_provider or ch["provider"]
                    if prov not in AI_PROVIDERS:
                        raise ConfigError(f"不支持的 provider {prov!r}")
                    base_item = {
                        "provider": prov,
                        "base_url": ch["base_url"],
                        "api_key": ch["api_key"],
                        "model": name,
                    }
                    resolved_cid = req_cid
                elif name in by_name:
                    orig_idx, base_item = by_name[name][0], dict(by_name[name][1])
                else:
                    raise ConfigError(f"模型 {name} 缺少可用渠道信息，请先从 API 链接拉取并选择渠道")
                if req_provider:
                    if req_provider not in AI_PROVIDERS:
                        raise ConfigError(f"不支持的 provider {req_provider!r}")
                    base_item["provider"] = req_provider
                resolved_cid = req_cid or channel_fingerprint(str(base_item.get("base_url") or ""), str(base_item.get("api_key") or ""))

            dedup_key = (name, resolved_cid)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            base_item["enabled"] = enabled
            base_item["priority"] = prio
            rebuilt.append((orig_idx, base_item))

        merged_list = [pair[1] for pair in sorted(rebuilt, key=lambda pair: (-int(pair[1].get("priority", 0)), pair[0]))]
        if not merged_list or not any(bool(m.get("enabled", True)) for m in merged_list):
            raise ConfigError(f"模型池 {pool_name} 至少保留一个启用模型")
        pool_entry["models"] = merged_list


def update_gateway_ai(config_path: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate, atomically write, and return updated Gateway AI configuration."""
    import copy
    import os
    import tempfile

    path = Path(config_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("ai"), dict):
        raise ConfigError("当前 config.json 缺少 ai 对象配置")
    if not isinstance(payload, dict):
        raise ConfigError("请求体必须是 JSON 对象")

    candidate = copy.deepcopy(raw)
    ai = candidate["ai"]
    _, channel_secrets = _collect_gateway_channels(ai)

    if "pools" in ai and isinstance(ai["pools"], dict):
        if "routing" in payload:
            routing_patch = payload["routing"]
            if not isinstance(routing_patch, dict):
                raise ConfigError("routing 必须是 JSON 对象")
            allowed_roles = (*AI_ROLES, "default")
            routing_target = ai.setdefault("routing", {})
            for role, pool_name in routing_patch.items():
                if role not in allowed_roles:
                    raise ConfigError(f"不支持的用途 {role!r}")
                if not isinstance(pool_name, str) or pool_name not in ai["pools"]:
                    raise ConfigError(f"目标模型池 {pool_name!r} 不存在")
                routing_target[role] = pool_name
        if "pools" in payload:
            pools_patch = payload["pools"]
            if not isinstance(pools_patch, dict):
                raise ConfigError("pools 必须是 JSON 对象")
            for pool_name, patch in pools_patch.items():
                if pool_name not in ai["pools"] or not isinstance(ai["pools"][pool_name], dict):
                    raise ConfigError(f"模型池 {pool_name!r} 不存在")
                _apply_pool_patch(ai["pools"][pool_name], patch, pool_name=pool_name, channel_secrets=channel_secrets)
    elif "models" in ai and isinstance(ai["models"], list):
        if "pools" in payload and isinstance(payload["pools"], dict) and "default" in payload["pools"]:
            _apply_pool_patch(ai, payload["pools"]["default"], pool_name="default", channel_secrets=channel_secrets)
    else:
        raise ConfigError("单模型静态配置暂不支持网页热切换，请升级为 pools 结构")

    fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(candidate, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        load_config(tmp_path)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return describe_gateway_ai(path)
