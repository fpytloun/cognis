"""Typed registry and validation for DB-backed application settings."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal

SettingValueType = Literal["boolean", "integer", "number", "string", "string_list"]
SettingApplicationScope = Literal["hot", "next_operation", "next_runtime", "hidden"]


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """Authoritative metadata and runtime contract for one persisted setting."""

    key: str
    label: str
    description: str
    category: str
    section: str
    default: object
    value_type: SettingValueType
    application_scope: SettingApplicationScope
    exposed: bool = True
    options: tuple[object, ...] = ()
    minimum: int | float | None = None
    maximum: int | float | None = None
    unit: str | None = None
    deprecated: bool = False


_DEFAULT_VALUES: Final[dict[str, tuple[str, object]]] = {
    "usage.enabled": ("usage", True),
    "usage.retention_enabled": ("usage", False),
    "usage.detail_retention_days": ("usage", 30),
    "usage.quota_history_retention_days": ("usage", 365),
    "usage.bookkeeping_retention_days": ("usage", 30),
    "session.compaction_preserve_turns": ("session", 10),
    "session.compaction_max_input_tokens": ("session", 0),
    "session.compaction_llm_max_attempts": ("session", 2),
    "session.compaction_max_recursion": ("session", 2),
    "session.compaction_fallback_enabled": ("session", True),
    "session.step_timeout_seconds": ("session", 14400),
    "session.stale_after_seconds": ("session", 300),
    "session.llm_stream_idle_timeout_seconds": ("session", 300),
    "session.llm_stream_max_retries": ("session", 3),
    "session.route_failback_idle_seconds": ("session", 3600),
    "session.memory_instructions_max_tokens": ("session", 2000),
    "session.core_memories_max_tokens": ("session", 2000),
    "session.immutable_prefix_repair_cooldown_seconds": ("session", 300),
    "session.recall_ttl_seconds": ("session", 86400),
    "session.optional_recall_timeout_seconds": ("session", 0.5),
    "session.max_tool_calls_per_turn": ("session", 500),
    "session.max_llm_cycles_per_turn": ("session", 150),
    "session.idle_timeout_seconds": ("session", 1800),
    "session.long_lived_chat_idle_compaction_seconds": ("session", 21600),
    "session.long_lived_chat_idle_compaction_min_events": ("session", 20),
    "session.max_session_age_seconds": ("session", 86400),
    "session.max_delegation_depth": ("session", 5),
    "session.max_active_turns_per_user": ("session", 20),
    "session.max_queued_messages": ("session", 20),
    "session.escalation_timeout_seconds": ("session", 300),
    "session.step_request_questions_timeout_seconds": ("session", 3600),
    "session.cache_max_entries": ("session", 200),
    "session.prior_thinking_projection_enabled": ("session", True),
    "session.follow_up_context_replay_enabled": ("session", True),
    "work.source_preview_max_lifetime_seconds": ("work", 0),
    "managed_conversations.cleanup_retention_days": ("managed_conversations", 7),
    "goal.default_max_turns": ("goal", 20),
    "loop.default_expiry_days": ("loop", 7),
    "loop.max_expiry_days": ("loop", 30),
    "search.display_min_score": ("search", 0.2),
    "evaluator.timeout_ms": ("evaluator", 180000),
    "decision_engine.inline_max_length": ("decision_engine", 200),
    "security.non_bypassable_tools": (
        "security",
        ["shell", "bash", "write_file", "delete_file"],
    ),
    "security.api_read_requests_per_minute": ("security", 600),
    "security.api_write_requests_per_minute": ("security", 200),
    "security.token_ttl_seconds": ("security", 3600),
    "security.max_connections": ("security", 100),
    "security.ws_auth_timeout_seconds": ("security", 10),
    "security.mfa_policy": ("security", "optional"),
    "mcp.tool_timeout_seconds": ("mcp", 300),
    "mcp.connect_timeout_seconds": ("mcp", 15),
    "web.backend": ("web", "direct"),
    "web.search_backend": ("web", "direct"),
    "web.fetch_backend": ("web", "direct"),
    "web.fetch_fallback_browser": ("web", True),
    "web.tavily_enabled": ("web", True),
    "web.brave_enabled": ("web", True),
    "web.searxng_enabled": ("web", True),
    "web.searxng_url": ("web", ""),
    "web.searxng_engines": ("web", ""),
    "web.searxng_categories": ("web", ""),
    "web.searxng_language": ("web", ""),
    "web.browser_fetch.session_idle_seconds": ("web", 60),
    "web.browser_fetch.wait_timeout_seconds": ("web", 30),
    "web.browser_fetch.navigation_timeout_seconds": ("web", 60),
    "web.browser_fetch.wait_until": ("web", "domcontentloaded"),
    "web.browser_fetch.network_idle_after_dom_seconds": ("web", 3),
    "web.browser_fetch.headed_fallback_enabled": ("web", True),
    "web.concurrency.global_cap": ("web", 32),
    "web.concurrency.per_host_cap": ("web", 4),
    "web.concurrency.direct_cap": ("web", 16),
    "web.concurrency.direct_search_cap": ("web", 2),
    "web.concurrency.tavily_cap": ("web", 8),
    "web.concurrency.brave_cap": ("web", 2),
    "web.concurrency.searxng_cap": ("web", 4),
    "web.concurrency.browser_cap": ("web", 4),
    "web.rate_limit.tavily_qps": ("web", 5.0),
    "web.rate_limit.direct_search_qps": ("web", 1.0),
    "web.rate_limit.brave_qps": ("web", 1.0),
    "web.rate_limit.searxng_qps": ("web", 5.0),
    "executors.allow_in_process": ("executors", True),
    "executors.allow_subprocess": ("executors", True),
    "executors.secondary_assignment_ttl_seconds": ("executors", 3600),
    "executors.secondary_disconnect_retry_seconds": ("executors", 15),
    "executors.secondary_disconnect_retry_interval_seconds": ("executors", 3),
    "tts.enabled": ("tts", True),
    "tts.default_voice": ("tts", "alloy"),
    "tts.cache_ttl_days": ("tts", 30),
    "content.access_tracking_enabled": ("content", True),
    "content.access_tracking_granularity_minutes": ("content", 60),
    "content.trash_retention_days": ("content", 7),
    "content.lifecycle_enabled": ("content", True),
    "content.lifecycle_sweep_minutes": ("content", 60),
    "content.lifecycle_max_trash_per_sweep": ("content", 500),
}

_HIDDEN_KEYS: Final[set[str]] = {
    # Kept in storage/default bootstrapping for compatibility. These have no
    # sound restartless runtime consumer and therefore are not advertised.
    "session.stale_after_seconds",
    "session.idle_timeout_seconds",
    "session.max_session_age_seconds",
    "security.max_connections",
    "web.backend",
}

_HOT_KEYS: Final[set[str]] = {
    "session.step_timeout_seconds",
    "session.llm_stream_idle_timeout_seconds",
    "session.llm_stream_max_retries",
    "session.route_failback_idle_seconds",
    "session.memory_instructions_max_tokens",
    "session.core_memories_max_tokens",
    "session.immutable_prefix_repair_cooldown_seconds",
    "session.recall_ttl_seconds",
    "session.optional_recall_timeout_seconds",
    "session.max_tool_calls_per_turn",
    "session.max_llm_cycles_per_turn",
    "session.max_delegation_depth",
    "session.cache_max_entries",
    "decision_engine.inline_max_length",
    "evaluator.timeout_ms",
    "security.non_bypassable_tools",
    "security.api_read_requests_per_minute",
    "security.api_write_requests_per_minute",
    "security.token_ttl_seconds",
    "security.ws_auth_timeout_seconds",
}

_NEXT_OPERATION_KEYS: Final[set[str]] = {
    "usage.retention_enabled",
    "usage.detail_retention_days",
    "usage.quota_history_retention_days",
    "usage.bookkeeping_retention_days",
    "session.compaction_preserve_turns",
    "session.compaction_max_input_tokens",
    "session.compaction_llm_max_attempts",
    "session.compaction_max_recursion",
    "session.compaction_fallback_enabled",
    "session.long_lived_chat_idle_compaction_seconds",
    "session.long_lived_chat_idle_compaction_min_events",
    "session.max_active_turns_per_user",
    "session.max_queued_messages",
    "session.escalation_timeout_seconds",
    "session.step_request_questions_timeout_seconds",
    "session.prior_thinking_projection_enabled",
    "session.follow_up_context_replay_enabled",
    "managed_conversations.cleanup_retention_days",
    "goal.default_max_turns",
    "loop.default_expiry_days",
    "loop.max_expiry_days",
    "search.display_min_score",
    "security.mfa_policy",
    "executors.secondary_assignment_ttl_seconds",
    "executors.secondary_disconnect_retry_seconds",
    "executors.secondary_disconnect_retry_interval_seconds",
    "tts.enabled",
    "tts.default_voice",
    "tts.cache_ttl_days",
    "content.access_tracking_enabled",
    "content.access_tracking_granularity_minutes",
    "content.trash_retention_days",
    "content.lifecycle_enabled",
    "content.lifecycle_sweep_minutes",
    "content.lifecycle_max_trash_per_sweep",
}

_NEXT_RUNTIME_KEYS: Final[set[str]] = {
    key for key in _DEFAULT_VALUES if key.startswith(("mcp.", "web."))
} | {
    "usage.enabled",
    "executors.allow_in_process",
    "executors.allow_subprocess",
    "work.source_preview_max_lifetime_seconds",
}

_UNCLASSIFIED_KEYS = (
    set(_DEFAULT_VALUES) - _HIDDEN_KEYS - _HOT_KEYS - _NEXT_OPERATION_KEYS - _NEXT_RUNTIME_KEYS
)
if _UNCLASSIFIED_KEYS:
    raise RuntimeError(f"Settings lack runtime semantics: {sorted(_UNCLASSIFIED_KEYS)}")

_ENUM_KEYS: Final[dict[str, tuple[str, ...]]] = {
    "security.mfa_policy": ("optional", "required"),
    "web.backend": ("direct", "tavily", "brave", "searxng"),
    "web.search_backend": ("direct", "tavily", "brave", "searxng"),
    "web.fetch_backend": ("direct", "tavily", "browser"),
    "web.browser_fetch.wait_until": ("commit", "domcontentloaded", "load", "networkidle"),
}

_RANGES: Final[dict[str, tuple[int | float | None, int | float | None]]] = {
    "usage.detail_retention_days": (30, 36500),
    "usage.quota_history_retention_days": (1, 36500),
    "usage.bookkeeping_retention_days": (1, 36500),
    "session.max_llm_cycles_per_turn": (1, 1000),
    "goal.default_max_turns": (1, 200),
    "loop.default_expiry_days": (1, 365),
    "loop.max_expiry_days": (1, 365),
    "content.access_tracking_granularity_minutes": (1, 1440),
    "content.trash_retention_days": (1, 90),
    "content.lifecycle_sweep_minutes": (5, 1440),
    "content.lifecycle_max_trash_per_sweep": (1, 10000),
    "session.optional_recall_timeout_seconds": (0.1, None),
    "search.display_min_score": (0.0, 1.0),
}

_DESCRIPTIONS: Final[dict[str, str]] = {
    "usage.enabled": (
        "Enable usage collection, aggregation, pricing and analytics pages. "
        "Requires a controller restart. Disabling preserves stored history."
    ),
    "usage.retention_enabled": (
        "Enable bounded usage-detail archiving and history cleanup after reviewing the retention preview. "
        "Pending, unprojected or repair-blocked facts are preserved; this is not a hard erasure deadline."
    ),
    "usage.detail_retention_days": (
        "Retain content-free attempt and request detail for at least this many days after observation. "
        "UTC-day accounting and verified Cognis session totals remain available."
    ),
    "usage.quota_history_retention_days": "Days to retain quota and credit gauges; these are not spend counters.",
    "usage.bookkeeping_retention_days": "Days to retain completed projection outboxes and maintenance history.",
    "goal.default_max_turns": (
        "Turns a /goal may run before it stops as not met, unless the command sets --max N. "
        "Applies to goals set after the change."
    ),
    "session.step_timeout_seconds": (
        "Default wall-clock timeout for a workflow step; agent execution overrides take precedence."
    ),
    "session.max_tool_calls_per_turn": (
        "Default counted tool-call ceiling for normal turns; secondary delegated agents are unlimited."
    ),
    "session.max_llm_cycles_per_turn": (
        "Maximum LLM request cycles within one turn before work continues automatically."
    ),
    "session.llm_stream_idle_timeout_seconds": (
        "Maximum idle interval while waiting for meaningful LLM stream activity."
    ),
    "session.llm_stream_max_retries": "Maximum retries after a retryable LLM stream failure.",
    "session.route_failback_idle_seconds": "Idle time before probing a higher-priority route target; capped by the serving model's known cache lifetime.",
    "session.max_delegation_depth": "Maximum permitted primary-agent delegation chain depth.",
    "session.cache_max_entries": "Maximum in-memory session-state entries retained by this worker.",
    "session.prior_thinking_projection_enabled": (
        "Let the first request of a turn leave out earlier turns' thinking when it projects "
        "context. Turn off only while upgrading several replicas from a version without it; "
        "once used, roll back by disabling it, not by downgrading below this version."
    ),
    "session.follow_up_context_replay_enabled": (
        "Keep follow-up guidance in conversation history after its turn so the next turn "
        "does not rewrite the provider prompt cache. Turn off only while upgrading several "
        "replicas from a version without it; once used, roll back by disabling it, not by "
        "downgrading below this version."
    ),
    "session.optional_recall_timeout_seconds": (
        "Total timeout for optional per-turn memory search. Core memory bootstrap uses its "
        "separate reliable loading policy."
    ),
    "work.source_preview_max_lifetime_seconds": (
        "Maximum persisted lifetime for bounded, redacted Work source previews. "
        "Keep this value at or below the authoritative Intaris retention period."
    ),
    "decision_engine.inline_max_length": (
        "Maximum message length eligible for deterministic inline classification."
    ),
    "evaluator.timeout_ms": "Wall-clock timeout for the semantic step evaluator.",
    "loop.default_expiry_days": (
        "Days a new /loop keeps firing when it is started without --for. "
        "Values above loop.max_expiry_days are capped to it."
    ),
    "loop.max_expiry_days": "Longest lifetime a /loop may request with --for.",
    "content.access_tracking_enabled": (
        "Record when documents and files were last opened, for the Library and lifecycle rules. "
        "Turning it off keeps the recorded times."
    ),
    "content.access_tracking_granularity_minutes": (
        "A document's last-opened time is written at most once per this many minutes."
    ),
    "content.trash_retention_days": (
        "Days deleted documents and files stay restorable in Trash before their bytes are "
        "removed. Applies to items deleted after the change."
    ),
    "content.lifecycle_enabled": (
        "Run lifecycle rules: monitor rules record what they would do and active rules move "
        "matching content to Trash. Rules and previews stay available while it is off."
    ),
    "content.lifecycle_sweep_minutes": "Minutes between two lifecycle rule sweeps.",
    "content.lifecycle_max_trash_per_sweep": (
        "Most documents, revisions and uploads one lifecycle sweep removes; the rest wait "
        "for the next sweep."
    ),
    "security.non_bypassable_tools": (
        "Tool-name patterns that must always pass through guardrail evaluation."
    ),
    "security.api_read_requests_per_minute": "Per-client API read request rate limit.",
    "security.api_write_requests_per_minute": "Per-client API mutation request rate limit.",
    "security.token_ttl_seconds": "Lifetime assigned to newly issued access and service tokens.",
    "security.ws_auth_timeout_seconds": (
        "Maximum time a new WebSocket connection may remain unauthenticated."
    ),
    "security.mfa_policy": (
        "Require TOTP enrollment at the next password login, or allow users to opt in."
    ),
    "executors.allow_in_process": "Allow new tool runtimes to use the controller process.",
    "executors.allow_subprocess": "Allow new tool runtimes to use local subprocess executors.",
    "web.search_backend": "Default backend selected for subsequent web search runtimes.",
    "web.fetch_backend": "Default backend selected for subsequent web fetch runtimes.",
}

_NON_NEGATIVE_INT_KEYS: Final[set[str]] = {
    "session.compaction_max_input_tokens",
    "session.immutable_prefix_repair_cooldown_seconds",
    "session.long_lived_chat_idle_compaction_seconds",
    "managed_conversations.cleanup_retention_days",
    "web.browser_fetch.network_idle_after_dom_seconds",
}

_UNITS: Final[dict[str, str]] = {
    key: "seconds"
    for key in _DEFAULT_VALUES
    if key.endswith("_seconds") or key.endswith("_timeout_seconds")
}
_UNITS.update(
    {
        "usage.detail_retention_days": "days",
        "usage.quota_history_retention_days": "days",
        "usage.bookkeeping_retention_days": "days",
        "evaluator.timeout_ms": "milliseconds",
        "managed_conversations.cleanup_retention_days": "days",
        "loop.default_expiry_days": "days",
        "loop.max_expiry_days": "days",
        "tts.cache_ttl_days": "days",
        "content.access_tracking_granularity_minutes": "minutes",
        "content.trash_retention_days": "days",
        "content.lifecycle_sweep_minutes": "minutes",
        "web.rate_limit.tavily_qps": "requests/second",
        "web.rate_limit.brave_qps": "requests/second",
        "web.rate_limit.searxng_qps": "requests/second",
    }
)


def _value_type(value: object) -> SettingValueType:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, list):
        return "string_list"
    return "string"


def _humanize(value: str) -> str:
    return value.replace("_", " ").replace(".", " ").strip().title()


def _build_spec(key: str, category: str, default: object) -> SettingSpec:
    hidden = key in _HIDDEN_KEYS
    if hidden:
        scope: SettingApplicationScope = "hidden"
    elif key in _HOT_KEYS:
        scope = "hot"
    elif key in _NEXT_RUNTIME_KEYS:
        scope = "next_runtime"
    elif key in _NEXT_OPERATION_KEYS:
        scope = "next_operation"
    else:  # guarded by _UNCLASSIFIED_KEYS above
        raise RuntimeError(f"Setting {key} lacks runtime semantics")
    minimum, maximum = _RANGES.get(key, (None, None))
    if isinstance(default, int) and not isinstance(default, bool):
        if key in _NON_NEGATIVE_INT_KEYS:
            minimum = 0
        elif minimum is None:
            minimum = 1
    parts = key.split(".")
    section = parts[1] if len(parts) > 2 else category
    return SettingSpec(
        key=key,
        label="Usage analytics" if key == "usage.enabled" else _humanize(parts[-1]),
        description=_DESCRIPTIONS.get(key, f"Controls {_humanize(key).lower()}."),
        category=category,
        section=section,
        default=default,
        value_type=_value_type(default),
        application_scope=scope,
        exposed=not hidden,
        options=tuple(_ENUM_KEYS.get(key, ())),
        minimum=minimum,
        maximum=maximum,
        unit=_UNITS.get(key),
        deprecated=hidden,
    )


SETTINGS_REGISTRY: Final[MappingProxyType[str, SettingSpec]] = MappingProxyType(
    {
        key: _build_spec(key, category, default)
        for key, (category, default) in _DEFAULT_VALUES.items()
    }
)

# Compatibility for bootstrap and older imports that expect category/default tuples.
DEFAULT_SETTINGS: Final[MappingProxyType[str, tuple[str, object]]] = MappingProxyType(
    {key: (spec.category, spec.default) for key, spec in SETTINGS_REGISTRY.items()}
)


def known_setting_keys() -> set[str]:
    return set(SETTINGS_REGISTRY)


def exposed_setting_keys() -> set[str]:
    return {key for key, spec in SETTINGS_REGISTRY.items() if spec.exposed}


def get_setting_spec(key: str, *, require_exposed: bool = False) -> SettingSpec:
    spec = SETTINGS_REGISTRY.get(key)
    if spec is None or (require_exposed and not spec.exposed):
        raise ValueError(f"Unknown setting key: {key}")
    return spec


def setting_category(key: str) -> str:
    return get_setting_spec(key, require_exposed=True).category


def validate_setting_value(key: str, value: Any) -> None:
    spec = get_setting_spec(key, require_exposed=True)

    if spec.options:
        if value not in spec.options:
            allowed = ", ".join(str(option) for option in spec.options)
            raise ValueError(f"Setting {key} must be one of: {allowed}")
        return

    expected = spec.default
    if isinstance(expected, bool):
        if not isinstance(value, bool):
            raise ValueError(f"Setting {key} must be a boolean")
        return
    if isinstance(expected, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Setting {key} must be an integer")
        if spec.minimum is not None and value < spec.minimum:
            if spec.minimum == 1:
                raise ValueError(f"Setting {key} must be greater than zero")
            if spec.minimum == 0:
                raise ValueError(f"Setting {key} must be zero or greater")
            raise ValueError(f"Setting {key} must be at least {spec.minimum}")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError(f"Setting {key} must be at most {spec.maximum}")
        return
    if isinstance(expected, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Setting {key} must be a number")
        if (
            spec.minimum is not None
            and spec.maximum is not None
            and not spec.minimum <= float(value) <= spec.maximum
        ):
            raise ValueError(f"Setting {key} must be between {spec.minimum} and {spec.maximum}")
        if spec.minimum is not None and float(value) < spec.minimum:
            raise ValueError(f"Setting {key} must be at least {spec.minimum}")
        if spec.maximum is not None and float(value) > spec.maximum:
            raise ValueError(f"Setting {key} must be at most {spec.maximum}")
        return
    if isinstance(expected, str):
        if not isinstance(value, str):
            raise ValueError(f"Setting {key} must be a string")
        return
    if isinstance(expected, list):
        if not isinstance(value, list):
            raise ValueError(f"Setting {key} must be a list")
        if (
            expected
            and all(isinstance(item, str) for item in expected)
            and not all(isinstance(item, str) for item in value)
        ):
            raise ValueError(f"Setting {key} must be a list of strings")
        return
