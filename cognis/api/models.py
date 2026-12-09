"""FastAPI request and response models."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    EmailStr,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from cognis.api.datetimes import utc_datetime
from cognis.core.deliverable_icon import DeliverableIcon
from cognis.core.question_sets import normalize_questions, normalize_reply
from cognis.models.config import GenerationPerformanceSnapshot, TokenUsage
from cognis.models.conversation_state import ConversationStateEnvelope
from cognis.models.deliverable import TaskDeliverableFreshness, TaskOutputPresentation
from cognis.models.executor_resources import ExecutorResourceSnapshot
from cognis.models.runtime_capabilities import RuntimeCapabilityReport
from cognis.models.task import TaskDelivery
from cognis.models.workflow import SessionPolicy, WorkflowState
from cognis.providers.llm.monitoring import MonitoringOptions

InteractionModeOverride = Literal["none", "explicit_gates", "step_requests"]


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


DashboardIssueSeverity = Literal["critical", "warning", "info"]
DashboardIssueKind = Literal[
    "executor_unavailable",
    "executor_degraded",
    "executor_config_not_converged",
    "tool_observation_missing",
    "tool_observation_stale",
    "mcp_runtime_fault",
    "mcp_auth_fault",
    "schedule_failed",
    "schedule_auto_disabled",
    "provider_health",
    "provider_quota",
    "provider_auth",
]


class DashboardIssueResource(BaseModel):
    type: Literal["executor", "mcp_server", "schedule", "llm_provider"]
    id: str
    label: str


class DashboardIssue(BaseModel):
    id: str
    severity: DashboardIssueSeverity
    kind: DashboardIssueKind
    title: str
    detail: str
    resource: DashboardIssueResource
    observed_at: datetime | None = None
    action_url: str
    action_label: str = "View"
    dismiss_token: str | None = None
    task_id: str | None = None
    task_retry_available: bool = False


class DashboardIssueDismissRequest(BaseModel):
    incident_token: str


class DashboardIssuesSummary(BaseModel):
    total: int
    critical: int
    warning: int
    info: int
    truncated: bool = False


class DashboardIssuesResponse(BaseModel):
    generated_at: datetime
    issues: list[DashboardIssue]
    summary: DashboardIssuesSummary


class NavigationChatGroup(BaseModel):
    """Count of conversations with identical attention inputs."""

    active_session_status: str | None = None
    active_session_completion_reason: str | None = None
    session_observed: bool = False
    has_unread: bool = False
    is_active: bool = False
    pending_notification_types: list[str] = Field(default_factory=list)
    count: int = Field(ge=0)


class NavigationSummaryResponse(BaseModel):
    """Complete owner-scoped navigation counts, independent of page limits."""

    chat_groups: list[NavigationChatGroup]
    dashboard: DashboardIssuesSummary
    schedules: int = Field(ge=0)
    tasks: int = Field(ge=0)


class CursorPage[T](BaseModel):
    items: list[T]
    cursor: str | None = None
    has_more: bool = False


class StaleDirectTurnResponse(BaseModel):
    request_id: str
    conversation_id: str
    owner_controller_id: str | None
    owner_incarnation_id: str | None
    fencing_token: int | None
    status: str
    phase: str
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    phase_started_at: datetime | None = None
    call_id: str | None = None
    call_ids: list[str] = Field(default_factory=list)
    timeout_seconds: float | None = None


class ResolveAmbiguousDirectTurnRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    client_transaction_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=1, max_length=256)
    status: str = Field(min_length=1, max_length=32)
    phase: Literal["tool_in_flight"]
    owner_controller_id: str = Field(min_length=1, max_length=256)
    owner_incarnation_id: str = Field(min_length=1, max_length=256)
    fencing_token: int = Field(ge=1)
    updated_at: datetime
    phase_started_at: datetime | None = None

    @field_validator("reason", "client_transaction_id")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped


class ResolveAmbiguousDirectTurnResponse(BaseModel):
    request_id: str
    conversation_id: str
    status: Literal["ambiguous"]
    phase: Literal["ambiguous"]
    fencing_token: int | None
    changed: bool


class SetupRequest(BaseModel):
    token: str
    email: EmailStr
    name: str | None = None
    password: str = Field(min_length=8)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    mode: Literal["browser", "native"] = "browser"


class RefreshRequest(BaseModel):
    mode: Literal["browser", "native"] = "browser"
    refresh_token: str | None = None


class LogoutRequest(BaseModel):
    token: str | None = None
    refresh_token: str | None = None


class TokenResponse(BaseModel):
    token: str
    refresh_token: str | None = None
    expires_in: int
    user: dict[str, Any]


class BrowserSessionResponse(BaseModel):
    status: Literal["authenticated"] = "authenticated"
    user: dict[str, Any]
    expires_at: datetime
    recovery_codes: list[str] | None = None


class NativeTokenResponse(BaseModel):
    status: Literal["authenticated"] = "authenticated"
    user: dict[str, Any]
    token: str
    refresh_token: str
    expires_in: int
    recovery_codes: list[str] | None = None


class MfaChallengeResponse(BaseModel):
    status: Literal["mfa_required", "mfa_setup_required"]
    method: Literal["totp"] = "totp"
    challenge_token: str
    expires_in: int


class MfaChallengeRequest(BaseModel):
    challenge_token: str = Field(min_length=20, max_length=200)


class MfaEnrollmentStartRequest(BaseModel):
    current_password: str = Field(min_length=1)


class MfaCodeRequest(MfaChallengeRequest):
    code: str = Field(min_length=6, max_length=32)


class MfaSetupResponse(BaseModel):
    status: Literal["mfa_setup"]
    method: Literal["totp"] = "totp"
    challenge_token: str
    secret: str
    provisioning_uri: str


class MfaStatusResponse(BaseModel):
    method: Literal["totp"] = "totp"
    enabled: bool
    policy: Literal["optional", "required"]
    recovery_codes_remaining: int


class MfaEnabledResponse(BaseModel):
    status: Literal["mfa_enabled"] = "mfa_enabled"
    recovery_codes: list[str]


class MfaManageRequest(BaseModel):
    current_password: str
    code: str = Field(min_length=6, max_length=32)


class MfaRecoveryCodesResponse(BaseModel):
    recovery_codes: list[str]


class ExchangeTokenResponse(BaseModel):
    token: str
    target: str
    expires_in: int
    ui_url: str


class BootstrapStatusResponse(BaseModel):
    setup_available: bool
    setup_complete: bool


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiKeyResponse(BaseModel):
    key_id: str
    name: str
    prefix: str
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    expires_at: datetime | None = None


class ApiKeyCreateResponse(ApiKeyResponse):
    api_key: str


class UserResponse(BaseModel):
    email: str
    name: str | None = None
    role: str
    is_active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_login_at: datetime | None = None
    disabled_at: datetime | None = None
    disabled_by: str | None = None
    avatar_image_id: str | None = None
    avatar_url: str | None = None


class UserDataDeleteResponse(BaseModel):
    """Result of deleting a disabled user's data: removed rows per table."""

    email: str
    deleted: dict[str, int]


class UserCreateRequest(BaseModel):
    email: EmailStr
    name: str | None = None
    password: str = Field(min_length=8)
    role: str = "user"
    # An image the admin uploaded; the user receives their own copy.
    avatar_image_id: str | None = None


class UserUpdateRequest(BaseModel):
    name: str | None = None
    role: str | None = None
    password: str | None = Field(default=None, min_length=8)
    # Explicit null removes the avatar; omit to keep it.
    avatar_image_id: str | None = None


class ProfileUpdateRequest(BaseModel):
    name: str | None = None
    # Explicit null removes the avatar; omit to keep it.
    avatar_image_id: str | None = None


class ProfileResponse(BaseModel):
    email: str
    name: str | None = None
    role: str
    avatar_url: str | None = None


class UserDisplayPreferences(BaseModel):
    model_config = {"extra": "forbid"}

    theme: Literal["system", "dark", "light"] = "system"
    theme_family: Literal["porcelain", "classic", "gruvbox", "paper"] = "classic"
    language: str = "auto"
    dashboard_workspace_windows: bool = True
    pinned_agents_collapsed: bool = True
    pinned_agents_order_by_activity: bool = True
    conversation_sidebar_sections: bool = True
    conversation_project_badge: Literal["name", "icon", "monochrome", "hidden"] = "name"
    conversation_sidebar_dense: bool = False

    @field_validator("language")
    @classmethod
    def _validate_language(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            return "auto"
        if normalized == "auto":
            return normalized
        if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", normalized):
            raise PydanticCustomError(
                "invalid_language",
                "language must be 'auto' or a BCP-47-like language tag",
            )
        return normalized


class UserChatPreferences(BaseModel):
    model_config = {"extra": "forbid"}

    enter_to_send: bool = True
    adapt_tts: bool = False
    show_thinking_blocks: bool = False
    group_tool_calls: bool = True
    keep_assistant_messages_separate: bool = False
    show_internal_tool_calls: bool = False
    auto_recap: bool = True


class UserNotificationPreferences(BaseModel):
    model_config = {"extra": "forbid"}

    include_content: bool = True


class UserPreferencesResponse(BaseModel):
    model_config = {"extra": "forbid"}

    display: UserDisplayPreferences = Field(default_factory=UserDisplayPreferences)
    chat: UserChatPreferences = Field(default_factory=UserChatPreferences)
    notifications: UserNotificationPreferences = Field(default_factory=UserNotificationPreferences)


class UserPreferencesUpdateRequest(UserPreferencesResponse):
    pass


class ProviderTestResultResponse(BaseModel):
    ok: bool
    model_resolved: str | None = None
    model_sent: str | None = None
    latency_ms: int | None = None
    error_type: str | None = None
    error_detail: str | None = None
    tested_at: datetime | None = None
    executor_routed: bool | None = None
    executor_id: str | None = None
    executor_backend: str | None = None


class LLMProviderTestResponse(ProviderTestResultResponse):
    provider_id: str


class HealthResponse(BaseModel):
    status: str
    providers: dict[str, dict[str, Any]]
    usage_analytics_enabled: bool = True
    remember_queue: dict[str, Any] | None = None
    trusted_evidence_policy: dict[str, Any] | None = None


class ClientDiscoveryProduct(BaseModel):
    model_config = {"extra": "forbid"}

    id: Literal["cognis"] = "cognis"
    display_name: Literal["Cognis"] = "Cognis"


class ClientDiscoveryProtocol(BaseModel):
    model_config = {"extra": "forbid"}

    id: Literal["cognis-client"] = "cognis-client"
    version: Literal[1] = 1


class ClientDiscoveryServer(BaseModel):
    model_config = {"extra": "forbid"}

    id: str
    version: str
    build_id: str


class ClientDiscoveryPaths(BaseModel):
    model_config = {"extra": "forbid"}

    api_v1: Literal["/api/v1"] = "/api/v1"
    login: Literal["/api/auth/login"] = "/api/auth/login"
    refresh: Literal["/api/auth/refresh"] = "/api/auth/refresh"
    logout: Literal["/api/auth/logout"] = "/api/auth/logout"
    current_user: Literal["/api/auth/me"] = "/api/auth/me"
    chat_v2: Literal["/api/v1/chat/v2"] = "/api/v1/chat/v2"
    realtime: Literal["/api/ws"] = "/api/ws"
    jwks: Literal["/.well-known/jwks.json"] = "/.well-known/jwks.json"


class ClientDiscoveryCapabilities(BaseModel):
    model_config = {"extra": "forbid"}

    authentication: Literal[1] = 1
    chat: Literal[2] = 2
    realtime: Literal[1] = 1


class ClientDiscoveryResponse(BaseModel):
    model_config = {"extra": "forbid"}

    schema_version: Literal[1] = 1
    product: ClientDiscoveryProduct
    protocol: ClientDiscoveryProtocol
    server: ClientDiscoveryServer
    paths: ClientDiscoveryPaths
    capabilities: ClientDiscoveryCapabilities


class OnboardingStateRequest(BaseModel):
    model_config = {"extra": "forbid"}
    status: Literal["completed", "dismissed"]


class OnboardingStateResponse(BaseModel):
    status: Literal["pending", "completed", "dismissed"] = "pending"


class SystemDiagnosticsResponse(BaseModel):
    readiness: dict[str, bool] = Field(default_factory=dict)
    ui: dict[str, Any] = Field(default_factory=dict)
    database: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    providers: list[dict[str, Any]] = Field(default_factory=list)
    agents: dict[str, Any] = Field(default_factory=dict)
    key_fingerprint: str | None = None
    redis: dict[str, bool] = Field(default_factory=dict)


class WebConfigStatusResponse(BaseModel):
    """Web backend configuration status."""

    # Legacy single-axis backend, retained for back-compat.
    backend: str = "direct"
    # Split axes: search and fetch are independently configurable.
    search_backend: str = "direct"
    fetch_backend: str = "direct"
    fetch_fallback_browser: bool = True
    browser_fetch_session_idle_seconds: int = 60
    browser_fetch_wait_timeout_seconds: int = 30
    browser_fetch_navigation_timeout_seconds: int = 60
    browser_fetch_wait_until: str = "domcontentloaded"
    browser_fetch_network_idle_after_dom_seconds: int = 3
    browser_fetch_headed_fallback_enabled: bool = True
    tavily_configured: bool = False
    tavily_enabled: bool = True
    brave_configured: bool = False
    brave_enabled: bool = True
    searxng_url: str = ""
    searxng_engines: str = ""
    searxng_categories: str = ""
    searxng_language: str = ""
    searxng_configured: bool = False
    searxng_enabled: bool = True
    available_backends: list[str] = Field(default_factory=lambda: ["direct"])
    available_search_backends: list[str] = Field(default_factory=lambda: ["direct"])
    available_fetch_backends: list[str] = Field(default_factory=lambda: ["direct"])


class WebBackendUpdateRequest(BaseModel):
    """Editable configuration for one optional web backend."""

    enabled: bool
    api_key: str | None = None
    remove_configuration: bool = False
    searxng_url: str | None = None
    searxng_engines: str | None = None
    searxng_categories: str | None = None
    searxng_language: str | None = None


class WebDefaultsUpdateRequest(BaseModel):
    """Canonical default web backend selections."""

    search_backend: Literal["direct", "tavily", "brave", "searxng"]
    fetch_backend: Literal["direct", "tavily", "browser"]


class ConversationContextModel(BaseModel):
    type: str = "web"
    ref: str | None = None
    platform_data: dict[str, Any] = Field(default_factory=dict)
    memory_labels: dict[str, str] = Field(default_factory=dict)


class ConversationResolveRequest(BaseModel):
    """Find-or-create a conversation for a given agent and context type."""

    agent_id: str
    agent_profile_id: str | None = None
    agent_profile_mode: Literal["auto", "default"] | None = None
    context_type: str = "web"
    scope: Literal["latest", "agent_direct"] = "latest"


class ConversationOpenCandidate(BaseModel):
    """Timestamped browser-local last-opened candidate."""

    conversation_id: str
    opened_at: datetime | str | None = None
    agent_id: str | None = None
    agent_profile_id: str | None = None
    context_type: str | None = None


class ConversationOpenRequest(BaseModel):
    """Resolve the best conversation to open for the chat landing page."""

    agent_id: str
    agent_profile_id: str | None = None
    agent_profile_mode: Literal["auto", "default"] | None = None
    context_type: str = "web"
    include_state: bool = Field(
        True,
        description=(
            "Include the legacy conversation_state snapshot. Chat v2 callers should "
            "disable this and load canonical state from the chat v2 snapshot endpoint."
        ),
    )
    candidate_conversation_ids: list[str] = Field(default_factory=list)
    candidate_conversations: list[ConversationOpenCandidate] = Field(default_factory=list)


ResourceVisibility = Literal["project", "private"]


class HandoffLinkRequest(BaseModel):
    """References only; handoff content remains owned by Intaris."""

    source_session_id: str
    source_event_seq: int = Field(ge=1)
    recipient_conversation_id: str


class HandoffLinkResponse(BaseModel):
    ok: bool


class ConversationCreateRequest(BaseModel):
    agent_id: str
    agent_profile_id: str | None = None
    agent_profile_mode: Literal["auto", "default"] | None = Field(
        default=None,
        description="Startup profile policy; omission follows the target agent. An explicit profile ID wins.",
    )
    title: str | None = None
    project_id: str | None = Field(
        default=None,
        description=(
            "Explicit project for a topic conversation. When omitted, the agent's default "
            "project applies if the caller may use it."
        ),
    )
    visibility: ResourceVisibility | None = Field(
        default=None,
        description="Visibility inside a shared project. Defaults to `project`.",
    )
    context: ConversationContextModel = Field(default_factory=ConversationContextModel)


class ConversationUpdateRequest(BaseModel):
    title: str | None = None
    project_id: str | None = Field(
        default=None,
        description="Set to a project ID to assign, or explicitly to null to clear.",
    )
    visibility: ResourceVisibility | None = None
    archived: bool | None = None
    starred_at: datetime | None = None
    step_profile_id: str | None = Field(
        default=None,
        max_length=80,
        description="Set to a step profile ID to limit this chat's tools, or explicitly to null to clear.",
    )


AttentionActionKind = Literal[
    "escalation",
    "gate",
    "step_question",
    "credential_request",
    "auth_challenge",
    "oauth_authorization",
    "unsupported",
]
AttentionActionAvailability = Literal[
    "actionable",
    "read_only",
    "resolving",
    "recovery_required",
    "unsupported",
    "expired",
    "resolved",
]


class AttentionActionSource(BaseModel):
    notification_id: str
    conversation_id: str
    managed_origin_conversation_id: str | None = None
    task_id: str | None = None
    step_name: str | None = None
    step_run_id: str | None = None
    session_id: str | None = None


class AttentionActionSummary(BaseModel):
    action_id: str
    kind: AttentionActionKind
    status: str
    availability: AttentionActionAvailability
    title: str
    source: AttentionActionSource
    can_resolve: bool
    has_action_form: bool = False
    expires_at: datetime | None = None
    revision: int
    convergence_id: str


class AttentionActionChoice(BaseModel):
    action: str
    label: str
    intent: Literal["primary", "secondary", "danger"] = "secondary"
    input: Literal["none", "note", "feedback", "structured", "credential", "auth_fields"]


class AttentionQuestionOption(BaseModel):
    id: str
    label: str
    description: str | None = None


class AttentionQuestion(BaseModel):
    id: str
    question: str
    header: str | None = None
    options: list[AttentionQuestionOption] = Field(default_factory=list)
    multiple: bool = False
    allow_custom: bool = True
    required: bool = True


class AttentionActionDisplay(BaseModel):
    message: str | None = None
    tool_name: str | None = None
    arguments_display: dict[str, Any] | None = None
    reasoning: str | None = None
    risk: str | None = None
    questions: list[AttentionQuestion] = Field(default_factory=list)
    required_fields: list[str] = Field(default_factory=list)
    credential_id: str | None = None
    credential_kind: str | None = None
    credential_label: str | None = None
    credential_scope: str | None = None
    authorization_url: str | None = None
    user_code: str | None = None
    callback_mode: str | None = None
    executor_name: str | None = None
    mcp_server_id: str | None = None


class AttentionActionDetail(AttentionActionSummary):
    display: AttentionActionDisplay
    allowed_actions: list[AttentionActionChoice] = Field(default_factory=list)


class ConversationResponse(BaseModel):
    project_icon: str | None = None
    project_name: str | None = None
    project_color: str | None = None
    project_avatar_url: str | None = None
    agent_display_name: str | None = None
    agent_avatar_url: str | None = None
    can_continue: bool = False
    conversation_id: str
    user_email: str
    agent_id: str
    agent_profile_id: str | None = None
    step_profile_id: str | None = None
    project_id: str | None = None
    visibility: str = "private"
    is_readonly_for_caller: bool = False
    project_assignable: bool = True
    title: str | None = None
    title_source: str = "unset"
    context: ConversationContextModel
    active_session_id: str | None = None
    active_executor_id: str | None = None
    active_executor_assigned_at: datetime | None = None
    active_executor_expires_at: datetime | None = None
    active_executor_source: str | None = None
    active_session_status: str | None = None
    active_session_completion_reason: str | None = None
    active_session_updated_at: datetime | None = None
    active_turn_chat_mode: str | None = None
    active_turn_chat_mode_source: str | None = None
    pending_notification_types: list[str] = Field(default_factory=list)
    attention_actions: list[AttentionActionSummary] = Field(default_factory=list)
    starred_at: datetime | None = None
    status: str
    last_message_at: datetime | None = None
    last_read_at: datetime | None = None
    has_unread: bool = False
    has_active_turn: bool = False
    managed_agent: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Additive managed-conversation lifecycle payload. Correlate "
            "last_result_summary with last_result_turn_id; "
            "last_settlement_is_current indicates whether that settlement "
            "belongs to the projected current/terminal turn."
        ),
    )
    root_controller_conversation_id: str | None = Field(
        default=None,
        description="Owner-validated outermost controller for managed target navigation.",
    )
    created_at: datetime | None = None
    updated_at: datetime | None = None
    conversation_state: ConversationStateEnvelope | None = None

    @field_validator(
        "created_at",
        "updated_at",
        "last_message_at",
        "last_read_at",
        "starred_at",
        "active_session_updated_at",
        "active_executor_assigned_at",
        "active_executor_expires_at",
    )
    @classmethod
    def _normalize_timestamps(cls, value: datetime | None) -> datetime | None:
        return utc_datetime(value) if value is not None else None


class ManagedConversationActionRequest(BaseModel):
    message: str | None = None
    reason: str | None = None
    instruction: str | None = None
    wait: bool = False


class ManagedConversationActionResponse(BaseModel):
    status: str
    conversation_id: str
    managed_agent: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Additive managed-conversation lifecycle payload with explicit "
            "active_turn_id and last_result_turn_id correlation."
        ),
    )
    result: dict[str, Any] | None = None


class ConversationTitleSuggestionResponse(BaseModel):
    title: str | None = None
    source: str = "intaris"
    generated_at: str | None = None
    available: bool = False
    reason: str | None = None


class SlashCommandSuggestionResponse(BaseModel):
    kind: Literal["command", "parameter"]
    command: str
    value: str
    label: str
    insert_text: str
    description: str | None = None
    suffix: Literal["space", "none"] = "none"
    badges: list[str] = Field(default_factory=list)


class SlashCommandSuggestionsResponse(BaseModel):
    items: list[SlashCommandSuggestionResponse] = Field(default_factory=list)


class MessageEventResponse(BaseModel):
    seq: int | None = None
    type: str
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: str | None = None


class ActiveStreamSnapshotResponse(BaseModel):
    conversation_id: str
    session_id: str
    message_id: str
    turn_id: str | None = None
    content: str
    chunk_count: int = 0
    content_offset: int = 0
    updated_at: str | None = None


class ActiveToolOutputSnapshotResponse(BaseModel):
    conversation_id: str
    session_id: str
    call_id: str
    tool_name: str
    turn_id: str | None = None
    status: str = "running"
    result: str = ""
    stream: str | None = None
    is_error: bool = False
    chunk_count: int = 0
    content_offset: int = 0
    output_size: int = 0
    truncated: bool = False
    agent_visible_truncated: bool = False
    transport_truncated: bool = False
    has_full_output: bool = False
    recovery_call_id: str | None = None
    tool_output_artifact_id: str | None = None
    anchors_available: bool = False
    anchor_count: int = 0
    managed_conversation: dict[str, Any] | None = None
    updated_at: str | None = None


class ToolOutputChunkResponse(BaseModel):
    index: int
    offset: int
    stream: str | None = None
    text: str


class ToolOutputPageResponse(BaseModel):
    conversation_id: str
    session_id: str | None = None
    call_id: str
    status: str
    source: str
    content: str
    chunks: list[ToolOutputChunkResponse] = Field(default_factory=list)
    offset: int = 0
    limit: int = 200
    next_offset: int | None = None
    prev_offset: int | None = None
    has_more_before: bool = False
    has_more_after: bool = False
    output_size: int = 0
    total_lines: int | None = None
    recoverable: bool = False
    truncated: bool = False
    spool_truncated: bool = False


class ActiveThinkingBlockResponse(BaseModel):
    block_id: str
    title: str
    content: str
    source: str = "summary"
    complete: bool = False
    started_at: str | None = None
    completed_at: str | None = None
    duration_ms: int | None = None
    provider_block_index: int | None = None


class ActiveThinkingSnapshotResponse(BaseModel):
    session_id: str
    message_id: str
    turn_id: str | None = None
    blocks: list[ActiveThinkingBlockResponse] = Field(default_factory=list)
    updated_at: str | None = None


class ProjectSourceCreateRequest(BaseModel):
    name: str
    local_path: str | None = None
    remote_url: str | None = None
    default_branch: str | None = None
    credential_ref: str | None = None
    instructions: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ProjectSourceUpdateRequest(BaseModel):
    name: str | None = None
    local_path: str | None = None
    remote_url: str | None = None
    default_branch: str | None = None
    credential_ref: str | None = None
    instructions: str | None = None
    metadata: dict[str, Any] | None = None


class ProjectSourceResponse(BaseModel):
    source_id: str
    project_id: str
    name: str
    local_path: str | None = None
    remote_url: str | None = None
    default_branch: str | None = None
    credential_ref: str | None = None
    instructions: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None


ProjectRoleValue = Literal["viewer", "member", "manager"]


class ProjectGrantCreateRequest(BaseModel):
    grantee_type: Literal["user", "group"] = "user"
    grantee_user_email: str | None = None
    grantee_group_id: str | None = None
    permission: Literal["viewer", "member", "manager", "use"] = Field(
        default="member",
        description="Project role. `use` is accepted as the legacy name of `member`.",
    )
    note: str | None = None


class ProjectGrantUpdateRequest(BaseModel):
    permission: ProjectRoleValue


class ProjectLeaveRequest(BaseModel):
    make_private: bool = Field(
        default=False,
        description="Make the caller's conversations and tasks in the project private first.",
    )


class ProjectAgentUpsertRequest(BaseModel):
    is_default: bool | None = None
    executor_scope: Literal["owner_executor", "grantee_executor"] | None = None
    shared_with_members: bool | None = None


class ProjectAgentResponse(BaseModel):
    project_id: str
    agent_id: str
    agent_name: str
    agent_display_name: str | None = None
    agent_description: str | None = None
    agent_avatar_url: str | None = None
    agent_owner_email: str
    is_default: bool = False
    executor_scope: str = "owner_executor"
    shared_with_members: bool = False
    added_by: str
    is_owned_by_caller: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AgentProjectAssignmentResponse(BaseModel):
    project_id: str
    project_name: str
    project_avatar_url: str | None = None
    project_status: str = "active"
    is_default: bool = False
    executor_scope: str = "owner_executor"
    caller_role: str | None = None


class AgentSkillUsageResponse(BaseModel):
    """Per-agent skill load counters with an advisory curation suggestion."""

    skill_id: str
    name: str
    assignment: Literal["attached", "unattached", "global", "auto_loaded"]
    load_count: int = 0
    search_load_count: int = 0
    last_loaded_at: datetime | None = None
    suggestion: Literal["consider_removing", "consider_attaching"] | None = None


class ProjectTaskSummaryResponse(BaseModel):
    task_id: str
    title: str | None = None
    status: str
    agent_id: str | None = None
    workflow_id: str | None = None
    created_by: str
    visibility: str = "private"
    is_readonly_for_caller: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    priority: int = 0
    source_type: str = "manual"
    source_ref: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    result_summary: str | None = None


class ProjectDeliverableItem(BaseModel):
    deliverable_id: str
    title: str | None = None
    format: str = "markdown"
    status: str
    conversation_id: str | None = None
    task_id: str | None = None
    step_run_id: str | None = None
    is_readonly_for_caller: bool = True
    content_preview: str | None = None
    created_at: datetime | None = None
    lineage_id: str | None = None
    revision: int = 1
    icon: DeliverableIcon | None = None


class ProjectArtifactItem(BaseModel):
    artifact_id: str
    filename: str
    mime_type: str
    size_bytes: int = 0
    kind: str = "file"
    purpose: str
    conversation_id: str | None = None
    owner_email: str | None = None
    created_at: datetime | None = None
    lineage_id: str | None = None
    revision: int = 1


class ProjectActivityResponse(BaseModel):
    deliverables: list[ProjectDeliverableItem] = Field(default_factory=list)
    artifacts: list[ProjectArtifactItem] = Field(default_factory=list)


class ProjectGrantResponse(BaseModel):
    grant_id: str
    project_id: str
    grantee_type: str = "user"
    grantee_user_email: str | None = None
    grantee_group_id: str | None = None
    permission: str = "member"
    granted_by: str
    granted_at: datetime | None = None
    revoked_at: datetime | None = None
    note: str | None = None
    grantee_disabled: bool = False


class ProjectCreateRequest(BaseModel):
    name: str
    description: str | None = None
    instructions: str | None = None
    default_workflow_id: str | None = None
    avatar_image_id: str | None = None
    avatar_url: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ProjectUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    instructions_mode: Literal["replace", "append"] = Field(
        default="replace",
        description="`append` adds `instructions` as a new paragraph instead of replacing them.",
    )
    default_workflow_id: str | None = None
    avatar_image_id: str | None = None
    avatar_url: str | None = None
    metadata: dict[str, Any] | None = None
    status: str | None = None


class ProjectResponse(BaseModel):
    color: str = "#38bdf8"
    project_id: str
    owner_email: str
    owner_disabled: bool = False
    name: str
    description: str | None = None
    instructions: str | None = None
    default_workflow_id: str | None = None
    avatar_image_id: str | None = None
    avatar_url: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: str = "active"
    sources: list[ProjectSourceResponse] = Field(default_factory=list)
    workflow_ids: list[str] = Field(default_factory=list)
    active_schedule_count: int = 0
    grants: list[ProjectGrantResponse] = Field(default_factory=list)
    agents: list[ProjectAgentResponse] = Field(default_factory=list)
    is_shared_with_me: bool = False
    shared_by_email: str | None = None
    granted_permission: str | None = None
    caller_role: str | None = None
    is_readonly_for_caller: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ProjectAvatarGenerateResponse(BaseModel):
    avatar_image_id: str
    avatar_url: str


class SessionResponse(BaseModel):
    session_id: str
    activity_scope_id: str
    conversation_id: str
    parent_session_id: str | None = None
    previous_session_id: str | None = None
    user_email: str
    agent_id: str
    agent_profile_id: str | None = None
    model_override: str | None = None
    model_override_provider_id: str | None = None
    reasoning_effort_override: str | None = None
    fast_mode_override: bool | None = None
    runtime_override_revision: int = 0
    delegation_mode: str | None = None
    delegation_task: str | None = None
    status: str
    completion_reason: str | None = None
    intaris_session_id: str | None = None
    mnemory_session_id: str | None = None
    started_at: datetime | None = None
    idle_since: datetime | None = None
    completed_at: datetime | None = None
    result_summary: str | None = None
    result_content: str | None = None
    result_anchors: list[dict[str, Any]] | None = None
    result_sections: list[dict[str, Any]] | None = None
    updated_at: datetime | None = None


class RuntimeSelectionResponse(BaseModel):
    """Effective runtime selection for the next admitted turn."""

    revision: int
    profile_id: str
    profile_source: str
    model: str | None = None
    provider_id: str | None = None
    model_source: str
    reasoning_effort: str | None = None
    reasoning_effort_source: str
    fast_mode: bool | None = None
    fast_mode_source: str


class ContextWindowPreviewRequest(BaseModel):
    """Model and output reserve inputs for agent/profile context window choices."""

    provider_id: str | None = None
    model: str | None = None
    max_tokens: int | None = Field(default=None, gt=0)
    include_limits: list[int] = Field(default_factory=list, max_length=8)


class ContextWindowOptionResponse(BaseModel):
    """Budget derived from one context window limit; null limit means the model maximum."""

    context_window_limit: int | None = None
    effective_context_window: int
    available_prompt_tokens: int
    trigger_tokens: int
    cross_turn_target_tokens: int
    within_turn_target_tokens: int


class ContextWindowPreviewResponse(BaseModel):
    """Catalog limits of the resolved model and the derived budget per offered limit."""

    provider_id: str | None = None
    model: str
    catalog_context_window: int
    catalog_max_input_tokens: int | None = None
    minimum_context_window_limit: int
    slider_min_tokens: int
    slider_step_tokens: int
    # Anchor ticks below the catalog window, ascending.
    anchors: list[int]
    # Smallest limit that already yields the model-maximum budget; null when none does.
    no_effect_from_limit: int | None = None
    options: list[ContextWindowOptionResponse]


class IntarisSessionDetailResponse(BaseModel):
    inference_target: dict[str, Any] | None = None
    session_id: str
    intaris_session_id: str
    title: str | None = None
    intention: str | None = None
    summary: str | None = None
    status: str
    analytics_enabled: bool = True
    guardrails_enabled: bool = True
    maximum_outcome: Literal["deny", "escalate", "approve"] | None = None
    total_calls: int
    approved_count: int
    denied_count: int
    escalated_count: int
    context_usage: dict[str, Any] | None = None
    token_usage: TokenUsage | None = None
    last_generation: GenerationPerformanceSnapshot | None = None
    runtime_selection: RuntimeSelectionResponse | None = None


class SessionCancelResponse(BaseModel):
    ok: bool
    session_id: str


class AgentRequestBase(BaseModel):
    agent_id: str | None = None
    name: str
    display_name: str | None = None  # backward compat alias for name
    description: str | None = None
    system_prompt: str | None = None
    personality: dict[str, Any] | None = None
    skills: dict[str, Any] | None = None
    tools: dict[str, Any] | None = None
    permissions: dict[str, Any] | None = None
    llm_config: dict[str, Any] | None = None
    capabilities: dict[str, Any] | None = None
    agent_profiles: dict[str, Any] | None = None
    default_agent_profile_id: str | None = None
    execution: dict[str, Any] | None = None
    avatar_image_id: str | None = None
    status: str | None = None

    @field_validator("execution")
    @classmethod
    def _validate_execution_default_chat_mode(
        cls,
        value: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if value is None:
            return value
        from cognis.models.agent import auto_profile_selection_settings

        auto_profile_selection_settings(value)
        raw_mode = value.get("default_chat_mode")
        if raw_mode is not None and raw_mode not in {"default", "plan", "build"}:
            raise ValueError("execution.default_chat_mode must be one of: default, plan, build")
        return value


class AgentCreateRequest(AgentRequestBase):
    agent_id: str | None = None  # optional: auto-generated from name
    agent_type: str = "primary"  # "primary" | "secondary"
    status: str = "draft"


class AgentUpdateRequest(BaseModel):
    name: str | None = None
    display_name: str | None = None  # backward compat alias for name
    description: str | None = None
    system_prompt: str | None = None
    personality: dict[str, Any] | None = None
    skills: dict[str, Any] | None = None
    tools: dict[str, Any] | None = None
    permissions: dict[str, Any] | None = None
    llm_config: dict[str, Any] | None = None
    capabilities: dict[str, Any] | None = None
    agent_profiles: dict[str, Any] | None = None
    default_agent_profile_id: str | None = None
    execution: dict[str, Any] | None = None
    avatar_image_id: str | None = None
    status: str | None = None

    @field_validator("execution")
    @classmethod
    def _validate_execution_default_chat_mode(
        cls,
        value: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if value is None:
            return value
        from cognis.models.agent import auto_profile_selection_settings

        auto_profile_selection_settings(value)
        raw_mode = value.get("default_chat_mode")
        if raw_mode is not None and raw_mode not in {"default", "plan", "build"}:
            raise ValueError("execution.default_chat_mode must be one of: default, plan, build")
        return value


class AgentResponse(BaseModel):
    agent_id: str
    owner_email: str
    name: str
    display_name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    personality: dict[str, Any] | None = None
    skills: dict[str, Any] | None = None
    tools: dict[str, Any] | None = None
    permissions: dict[str, Any] | None = None
    llm_config: dict[str, Any] | None = None
    capabilities: dict[str, Any] | None = None
    agent_profiles: dict[str, Any] | None = None
    default_agent_profile_id: str | None = None
    execution: dict[str, Any] | None = None
    personality_synced: bool = True
    personality_sync_error: str | None = None
    personality_sync_checked_at: datetime | None = None
    avatar_url: str | None = None  # computed from avatar_image_id (or legacy fallback)
    avatar_image_id: str | None = None
    # Type system
    agent_type: str = "primary"
    is_system: bool = False
    hidden: bool = False
    editable_fields: list[str] = Field(default_factory=list)
    has_overrides: bool = False
    disabled: bool = False
    disableable: bool = False
    is_shared_with_me: bool = False
    shared_by_email: str | None = None
    granted_permission: str | None = None
    executor_scope: str | None = None
    is_readonly_for_caller: bool = False
    shared_via_project_ids: list[str] = Field(
        default_factory=list,
        description="Projects through which the caller may use this agent; usable only there.",
    )
    sync_metadata: dict[str, Any] | None = None
    status: str
    is_contact_only: bool = False
    contact_conversation_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AgentDirectChatResponse(BaseModel):
    agent: AgentResponse
    conversation: ConversationResponse


class BackgroundWorkTodoResponse(BaseModel):
    content: str
    status: str
    priority: str = "normal"


BackgroundWorkKind = Literal[
    "task",
    "managed_conversation",
    "delegated_session",
    "background_command",
    "loop",
    "goal",
]
BackgroundWorkAction = Literal["stop", "run_now"]


class BackgroundWorkItemResponse(BaseModel):
    kind: BackgroundWorkKind
    work_id: str
    # Controls the current user may apply now; the server decides from state.
    actions: list[BackgroundWorkAction] = Field(default_factory=list)
    subtitle: str | None = None
    next_run_at: datetime | None = None
    expires_at: datetime | None = None
    controller_conversation_id: str
    controller_session_id: str | None = None
    target_conversation_id: str | None = None
    task_id: str | None = None
    session_id: str | None = None
    parent_session_id: str | None = None
    executor_id: str | None = None
    title: str
    agent_id: str
    agent_profile_id: str | None = None
    status: str
    started_at: datetime | None = None
    updated_at: datetime | None = None
    todos: list[BackgroundWorkTodoResponse] = Field(default_factory=list)


class BackgroundCommandDetailResponse(BaseModel):
    shell_id: str
    executor_id: str
    session_id: str | None = None
    command: str
    description: str | None = None
    cwd: str | None = None
    pid: int | None = None
    status: str
    done: bool = False
    completion_reason: str | None = None
    runtime_seconds: float = 0
    idle_seconds: float = 0
    exit_code: int | None = None
    output_tail: str = ""
    output_chars: int = 0
    trimmed_chars: int = 0


class BackgroundWorkActionResponse(BaseModel):
    """Outcome of one Ongoing-work control; clients refresh the projection after it."""

    kind: BackgroundWorkKind
    work_id: str
    action: BackgroundWorkAction
    status: str


class BackgroundWorkProjectionResponse(BaseModel):
    items: list[BackgroundWorkItemResponse] = Field(default_factory=list)
    active_count: int = 0
    truncated: bool = False
    generated_at: datetime


class WaitingConversationPage(BaseModel):
    """Fresh Waiting candidates; incomplete activity must not imply idle."""

    conversations: CursorPage[ConversationResponse]
    active_conversation_ids: list[str] = Field(default_factory=list)
    activity_complete: bool = True


class BackgroundWorkReadResponse(BaseModel):
    """Authorized work summaries without conversation-history discovery."""

    background_work: BackgroundWorkProjectionResponse
    background_work_changed: bool = True
    agent_direct_chats: list[AgentDirectChatResponse] = Field(default_factory=list)


class SidebarProjectionResponse(BaseModel):
    agents: list[AgentResponse] = Field(default_factory=list)
    agent_direct_chats: list[AgentDirectChatResponse] = Field(default_factory=list)
    conversations: CursorPage[ConversationResponse]
    context_types: list[str] = Field(default_factory=list)
    removed_conversation_ids: list[str] = Field(default_factory=list)
    full_resync_required: bool = False
    is_delta: bool = False
    sync_timestamp: datetime | None = None
    sidebar_revision: str | None = None
    background_work: BackgroundWorkProjectionResponse | None = None
    background_work_changed: bool = True


class AgentCardResponse(BaseModel):
    name: str
    description: str | None = None
    url: str
    capabilities: dict[str, Any] = Field(default_factory=dict)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    authentication: dict[str, Any] = Field(default_factory=dict)


class AgentGrantCreateRequest(BaseModel):
    grantee_email: str
    executor_scope: Literal["owner_executor", "grantee_executor"] = "owner_executor"
    note: str | None = None


class AgentGrantUpdateRequest(BaseModel):
    executor_scope: Literal["owner_executor", "grantee_executor"] | None = None
    note: str | None = None


class AgentGrantResponse(BaseModel):
    grant_id: str
    agent_id: str
    grantee_type: str
    grantee_user_email: str | None = None
    grantee_group_id: str | None = None
    permission: str
    executor_scope: Literal["owner_executor", "grantee_executor"]
    granted_by: str
    granted_at: datetime | None = None
    revoked_at: datetime | None = None
    note: str | None = None
    grantee_overrides: dict[str, Any] | None = None
    grantee_disabled: bool = False


class AgentGrantOverrideUpdateRequest(BaseModel):
    execution: dict[str, Any] | None = None


class SettingResponse(BaseModel):
    key: str
    value: Any
    category: str
    section: str
    label: str
    description: str
    default_value: Any = None
    value_type: str
    options: list[Any] = Field(default_factory=list)
    minimum: int | float | None = None
    maximum: int | float | None = None
    unit: str | None = None
    is_overridden: bool = False
    apply_scope: str
    updated_by: str | None = None
    updated_at: datetime | None = None


class SettingsCategoryResponse(BaseModel):
    category: str
    items: list[SettingResponse]


class SettingUpdateRequest(BaseModel):
    value: Any


class LLMProviderRequest(BaseModel):
    provider_id: str | None = None  # optional: auto-generated from display_name
    display_name: str
    location: str = "controller"
    backend: str = "litellm"
    config: dict[str, Any] = Field(default_factory=dict)
    status: str = "active"

    @field_validator("config")
    @classmethod
    def validate_monitoring(cls, config: dict[str, Any]) -> dict[str, Any]:
        if "monitoring" in config:
            MonitoringOptions.model_validate(config["monitoring"])
        return config


class LLMProviderUpdateRequest(BaseModel):
    display_name: str | None = None
    location: str | None = None
    backend: str | None = None
    owner_scope: str | None = None
    config: dict[str, Any] | None = None
    status: str | None = None

    @field_validator("config")
    @classmethod
    def validate_monitoring(cls, config: dict[str, Any] | None) -> dict[str, Any] | None:
        if config is not None and "monitoring" in config:
            MonitoringOptions.model_validate(config["monitoring"])
        return config


class LLMProviderResponse(BaseModel):
    provider_id: str
    display_name: str
    location: str
    backend: str
    owner_email: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    is_default: bool = False
    status: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    models: list[dict[str, Any]] = Field(default_factory=list)
    last_test: ProviderTestResultResponse | None = None


class LLMProviderOAuthStatusResponse(BaseModel):
    provider_id: str
    status: str
    verification_url: str | None = None
    authorization_url: str | None = None
    redirect_uri: str | None = None
    user_code: str | None = None
    interval: int | None = None
    expires_at: float | None = None


class LLMProviderOAuthCompleteRequest(BaseModel):
    callback_input: str


class CodexUsageWindowResponse(BaseModel):
    used_percent: float
    window_duration_mins: int | None = None
    resets_at: str | None = None
    reset_after_seconds: int | None = None
    limit: int | None = None
    remaining: int | None = None


class CodexUsageCreditsResponse(BaseModel):
    has_credits: bool | None = None
    unlimited: bool | None = None
    balance: str | int | float | None = None


class CodexUsageAdditionalLimitResponse(BaseModel):
    limit_id: str | None = None
    limit_name: str | None = None
    primary: CodexUsageWindowResponse | None = None
    secondary: CodexUsageWindowResponse | None = None
    allowed: bool | None = None
    limit_reached: bool | None = None


class ProviderUsageResponse(BaseModel):
    """Hosted usage and limit windows for one LLM provider.

    ``source`` identifies the upstream report (``chatgpt_codex_usage``,
    ``anthropic_subscription_usage``, ``anthropic_rate_limit_headers``,
    ``elevenlabs_subscription_usage``, or ``unsupported``). ``ok`` is false
    when the provider reports nothing.
    """

    provider_id: str
    ok: bool = True
    source: str = "chatgpt_codex_usage"
    usage_url: str | None = None
    fetched_at: str | None = None
    observed_at: str | None = None
    plan_type: str | None = None
    primary: CodexUsageWindowResponse | None = None
    secondary: CodexUsageWindowResponse | None = None
    credits: CodexUsageCreditsResponse | None = None
    rate_limit_reached_type: str | None = None
    allowed: bool | None = None
    limit_reached: bool | None = None
    additional_rate_limits: list[CodexUsageAdditionalLimitResponse] = Field(default_factory=list)
    rate_limit_headers: dict[str, str] | None = None
    unavailable_reason: str | None = None


CodexUsageResponse = ProviderUsageResponse


class ProviderMonitorResponse(BaseModel):
    """One shared, freshness-aware provider observation."""

    provider_id: str
    display_name: str
    monitoring: MonitoringOptions
    health_status: str = "unknown"
    health_detail: str = "Not checked"
    health_checked_at: datetime | None = None
    checked_at: datetime | None = None
    next_refresh_at: datetime | None = None
    usage: ProviderUsageResponse | None = None
    error: str | None = None
    alert_severity: Literal["warning", "critical"] | None = None
    stale: bool = True


class ModelRoutingEntry(BaseModel):
    model: str | None = None
    reasoning_effort: str | None = None


class CompanionRoutingEntries(BaseModel):
    companion_lite: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    companion_smart: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    companion_embedding: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    intaris_evaluation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    intaris_judge: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    intaris_analysis: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    intaris_analysis_deep: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    intaris_embedding: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    mnemory_extraction: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    mnemory_retrieval: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    mnemory_consolidation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    mnemory_maintenance: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    mnemory_embedding: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)


class ModelRoutingResponse(CompanionRoutingEntries):
    video_generation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    video_editing: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    video_analysis: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    default: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    classifier: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    auxiliary_generation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    compaction: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    evaluator: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    speech_to_text: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    recording_transcription: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    text_to_speech: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    audio_narrative: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    image_generation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    attachment_analysis: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    embedding: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)


class ModelRoutingUpdateRequest(CompanionRoutingEntries):
    video_generation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    video_editing: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    video_analysis: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    default: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    classifier: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    auxiliary_generation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    compaction: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    evaluator: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    speech_to_text: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    recording_transcription: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    text_to_speech: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    audio_narrative: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    image_generation: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    attachment_analysis: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)
    embedding: ModelRoutingEntry = Field(default_factory=ModelRoutingEntry)


class EnrichModelsRequest(BaseModel):
    """Request body for enriching model IDs with provider metadata."""

    model_ids: list[str] = Field(max_length=50)


class EnrichModelsPreviewRequest(BaseModel):
    """Request body for enriching model IDs without a saved provider."""

    model_ids: list[str] = Field(max_length=50)
    preset: str = ""
    base_url: str = ""
    catalog_provider: str | None = None
    api_key: str | None = None
    secret_name: str | None = None
    env_var: str | None = None


class QuestionSetOption(BaseModel):
    id: str
    label: str
    description: str | None = None


class QuestionSetQuestion(BaseModel):
    id: str
    question: str
    header: str | None = None
    options: list[QuestionSetOption] = Field(default_factory=list)
    multiple: bool = False
    allow_custom: bool = True
    required: bool = True


class QuestionSetAnswer(BaseModel):
    question_id: str
    selected_option_ids: list[str] = Field(default_factory=list)
    custom_answer: str | None = None


class QuestionSetReply(BaseModel):
    answers: list[QuestionSetAnswer] = Field(default_factory=list)
    mode: Literal["structured", "plain_text"] = "structured"

    @model_validator(mode="before")
    @classmethod
    def _normalize_reply(cls, value: Any) -> Any:
        return normalize_reply(value)


class PendingPauseResponse(BaseModel):
    model_config = {"extra": "forbid"}

    pause_id: str
    pause_type: str
    task_id: str | None = None
    step_name: str | None = None
    step_run_id: str | None = None
    session_id: str | None = None
    question: str | None = None
    questions: list[QuestionSetQuestion] | None = None
    options: list[dict[str, Any]] | None = None
    context: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_questions(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("questions") is not None:
            normalized = dict(value)
            normalized["questions"] = normalize_questions(normalized.get("questions"))
            return normalized
        return value

    @model_validator(mode="after")
    def _reject_step_question_legacy_fields(self) -> PendingPauseResponse:
        if self.pause_type in {"step_input", "step_question"} and self.question is not None:
            raise ValueError("step question pauses must use questions")
        return self


class TaskCreateRequest(BaseModel):
    agent_id: str
    agent_profile_id: str | None = None
    title: str
    description: str = ""
    expected_output: str | None = None
    priority: int = 0
    workflow_id: str | None = None
    project_id: str | None = None
    skill_id: str | None = None
    delivery_mode: str = "preferred_channel"
    delivery_target: str | None = None
    completion_mode_family: str | None = None
    allow_silent_completion: bool | None = None
    on_finish_instructions: str | None = Field(default=None, max_length=8000)
    interaction_mode_override: InteractionModeOverride | None = None
    step_profile_id: str | None = Field(default=None, max_length=80)
    escalation_timeout_seconds: int | None = Field(default=None, ge=1, le=86400, strict=True)
    session_policy: SessionPolicy = Field(default_factory=SessionPolicy)
    source_type: str = "api"
    source_ref: str | None = None
    status: str = "draft"
    draft: bool | None = None
    start_immediately: bool | None = None
    workspace_root: str | None = None
    working_directory: str | None = None
    created_by_agent_id: str | None = None

    @field_validator("agent_profile_id", "workflow_id", "project_id", "skill_id", mode="before")
    @classmethod
    def _empty_optional_ids_are_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("status")
    @classmethod
    def _validate_create_status(cls, value: str) -> str:
        status = str(value or "draft").strip().lower()
        if status not in {"draft", "queued", "ready"}:
            raise ValueError("Task create status must be one of: draft, queued, ready")
        return status


class TaskUpdateRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    expected_output: str | None = None
    priority: int | None = None
    agent_id: str | None = None
    agent_profile_id: str | None = None
    workflow_id: str | None = None
    project_id: str | None = None
    skill_id: str | None = None
    delivery_mode: str | None = None
    delivery_target: str | None = None
    completion_mode_family: str | None = None
    allow_silent_completion: bool | None = None
    on_finish_instructions: str | None = Field(default=None, max_length=8000)
    interaction_mode_override: InteractionModeOverride | None = None
    step_profile_id: str | None = Field(default=None, max_length=80)
    escalation_timeout_seconds: int | None = Field(default=None, ge=1, le=86400, strict=True)
    session_policy: SessionPolicy | None = None
    workspace_root: str | None = None
    working_directory: str | None = None

    @field_validator(
        "agent_id", "agent_profile_id", "workflow_id", "project_id", "skill_id", mode="before"
    )
    @classmethod
    def _empty_optional_ids_are_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value


class TaskActionResponse(BaseModel):
    ok: bool
    task_id: str
    status: str


class TaskChatResponse(BaseModel):
    conversation_id: str
    session_id: str


class TaskControlChatResponse(TaskChatResponse):
    task_id: str
    agent_id: str
    agent_profile_id: str | None = None
    task_status: str
    attempt_number: int


class TaskRerunResponse(BaseModel):
    ok: bool
    source_task_id: str
    task_id: str
    status: str
    created_new: bool


class BatchSubmitRequest(BaseModel):
    task_ids: list[str] = Field(default_factory=list)


class BatchSubmitItemResponse(BaseModel):
    task_id: str
    status: str
    error: str | None = None


class BatchSubmitResponse(BaseModel):
    results: list[BatchSubmitItemResponse]
    succeeded: int
    failed: int


class DependencyRequest(BaseModel):
    depends_on: str
    required: bool = True


class DependencyResponse(BaseModel):
    task_id: str
    depends_on: str
    required: bool


class TaskCommentCreateRequest(BaseModel):
    body: str
    intent: str = "record_only"
    noop: bool = True
    target_step: str | None = None
    expected_attempt: int | None = Field(default=None, ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_revision_attempt(self) -> TaskCommentCreateRequest:
        if self.intent == "request_revision" and self.expected_attempt is None:
            raise PydanticCustomError(
                "missing_revision_attempt",
                "expected_attempt is required for request_revision",
            )
        return self


class TaskCommentUpdateRequest(BaseModel):
    body: str | None = None
    intent: str | None = None
    noop: bool | None = None
    target_step: str | None = None
    applied: bool | None = None
    metadata: dict[str, Any] | None = None


class TaskCommentResponse(BaseModel):
    comment_id: str
    task_id: str
    author_email: str
    author_disabled: bool = False
    body: str
    intent: str = "record_only"
    noop: bool = True
    target_step: str | None = None
    confidence: float | None = None
    applied: bool = False
    attempt_number: int = 1
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class PublicWorkflowState(WorkflowState):
    """Bounded public workflow state without the effective definition body."""

    effective_workflow_definition: dict[str, Any] | None = Field(default=None, exclude=True)


class WorkflowStepProjection(BaseModel):
    """Bounded cockpit state for one canonical workflow step."""

    name: str
    type: str
    status: str
    attempt_count: int = 0
    max_attempts: int = 1
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_seconds: float | None = None
    action_required: bool = False
    pause_type: str | None = None
    summary: str | None = None
    error: str | None = None
    has_output: bool = False
    has_logs: bool = False
    has_deliverable: bool = False
    skip_reason: str | None = None
    step_run_id: str | None = None
    output_url: str | None = None
    logs_url: str | None = None
    deliverables_url: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkflowPhaseProjection(BaseModel):
    """Derived cockpit state for one presentation phase."""

    id: str
    title: str
    description: str = ""
    status: str
    steps: list[WorkflowStepProjection]


class TaskWorkflowProjection(BaseModel):
    """Lightweight, backend-owned workflow projection for a task."""

    workflow_id: str
    workflow_version: int | None = None
    workflow_digest: str | None = None
    current_phase_id: str | None = None
    current_step_name: str | None = None
    phases: list[WorkflowPhaseProjection]


class TaskProgressTodo(BaseModel):
    content: str
    status: str


class TaskProgressWorkItem(BaseModel):
    kind: str
    work_id: str
    step_name: str
    step_run_id: str
    title: str | None = None
    agent_id: str
    status: str
    result_summary: str | None = None
    error: str | None = None
    todos: list[TaskProgressTodo] = Field(default_factory=list)
    conversation_id: str | None = None
    session_id: str | None = None
    started_at: datetime | None = None
    updated_at: datetime | None = None


class TaskProgressProjection(BaseModel):
    """Bounded live progress derived from explicit task step-session ownership."""

    todos: list[TaskProgressTodo] = Field(default_factory=list)
    work_items: list[TaskProgressWorkItem] = Field(default_factory=list)
    active_count: int = 0
    completed_count: int = 0
    truncated: bool = False


def _serialize_public_workflow_state(
    state: WorkflowState | None,
) -> dict[str, Any] | None:
    if state is None:
        return None
    return state.model_dump(mode="json", exclude={"effective_workflow_definition"})


class TaskResponse(BaseModel):
    task_id: str
    title: str
    description: str = ""
    expected_output: str | None = None
    status: str
    priority: int = 0
    created_by: str
    agent_id: str
    agent_profile_id: str | None = None
    created_by_agent_id: str | None = None
    source_type: str
    source_ref: str | None = None
    delivery: TaskDelivery = Field(default_factory=TaskDelivery)
    completion_mode_family: str = "auto"
    allow_silent_completion: bool = False
    on_finish_instructions: str | None = None
    interaction_mode_override: InteractionModeOverride | None = None
    step_profile_id: str | None = None
    escalation_timeout_seconds: int | None = None
    session_policy: SessionPolicy = Field(default_factory=SessionPolicy)
    workflow_id: str | None = None
    project_id: str | None = None
    attempt_number: int = 1
    workspace_root: str | None = None
    working_directory: str | None = None
    workflow_state: WorkflowState | None = None
    queue_name: str = "default"
    scheduled_for: datetime | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime | None = None
    result_summary: str | None = None
    result_data: dict[str, Any] | None = None
    applied_completion_mode: str | None = None
    applied_completion_reason: str | None = None
    progress: TaskProgressProjection | None = None

    @field_serializer("workflow_state")
    def _serialize_workflow_state(self, state: WorkflowState | None) -> dict[str, Any] | None:
        return _serialize_public_workflow_state(state)


class TaskBoardProgressSummaryResponse(BaseModel):
    todo_total: int = 0
    todo_completed: int = 0
    todo_in_progress: int = 0
    current_step_name: str | None = None
    current_step_status: str | None = None
    changed_files: int = 0
    additions: int = 0
    deletions: int = 0


class TaskBoardItemResponse(BaseModel):
    task_id: str
    title: str
    status: str
    priority: int = 0
    agent_id: str
    workflow_id: str | None = None
    project_id: str | None = None
    source_type: str
    source_ref: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime | None = None
    result_summary: str | None = None
    attention_type: str | None = None
    attention_actions: list[AttentionActionSummary] = Field(default_factory=list)
    progress_summary: TaskBoardProgressSummaryResponse | None = None


class TaskBoardDoneGroupResponse(BaseModel):
    key: str
    title: str
    latest: TaskBoardItemResponse
    task_count: int = 1
    failed_count: int = 0
    cancelled_count: int = 0


class TaskBoardColumnResponse(BaseModel):
    items: list[TaskBoardItemResponse] = Field(default_factory=list)
    groups: list[TaskBoardDoneGroupResponse] = Field(default_factory=list)
    cursor: str | None = None
    has_more: bool = False
    total_count: int = 0


class TaskBoardResponse(BaseModel):
    columns: dict[str, TaskBoardColumnResponse]


class WorkflowRunResponse(BaseModel):
    task_id: str
    workflow_id: str | None = None
    project_id: str | None = None
    attempt_number: int = 1
    workflow_state: WorkflowState | None = None
    current_step_name: str | None = None
    pending_pause: PendingPauseResponse | None = None

    @field_serializer("workflow_state")
    def _serialize_workflow_state(self, state: WorkflowState | None) -> dict[str, Any] | None:
        return _serialize_public_workflow_state(state)


class DeliverableResponse(BaseModel):
    task_freshness: TaskDeliverableFreshness | None = None
    deliverable_id: str
    author_email: str | None = None
    author_agent_id: str | None = None
    step_run_id: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    version: int
    attempt_number: int = 1
    lineage_id: str | None = None
    revision: int = 1
    supersedes_deliverable_id: str | None = None
    latest_deliverable_id: str | None = None
    latest_revision: int | None = None
    revision_count: int | None = None
    is_latest: bool | None = None
    content: str
    format: str = "markdown"
    title: str | None = None
    target: str | None = None
    outputs: dict[str, Any] = Field(default_factory=dict)
    rich_payload: dict[str, Any] | None = None
    validation_warnings: list[str] = Field(default_factory=list)
    render_metadata: dict[str, Any] = Field(default_factory=dict)
    export_metadata: dict[str, Any] = Field(default_factory=dict)
    icon: DeliverableIcon | None = None
    status: str
    evaluator_feedback: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DeliverableRevisionSummary(BaseModel):
    """One live revision in a deliverable lineage."""

    deliverable_id: str
    author_email: str | None = None
    author_disabled: bool = False
    author_agent_id: str | None = None
    revision: int
    title: str | None = None
    format: str = "markdown"
    status: str
    step_run_id: str | None = None
    task_id: str | None = None
    conversation_id: str | None = None
    created_at: datetime | None = None
    is_latest: bool = False
    icon: DeliverableIcon | None = None


class DeliverableRevisionsResponse(BaseModel):
    """Live revision history for the lineage of one deliverable."""

    lineage_id: str
    latest_deliverable_id: str
    revisions: list[DeliverableRevisionSummary] = Field(default_factory=list)


class ArtifactRevisionSummary(BaseModel):
    """One live revision in an artifact lineage."""

    artifact_id: str
    author_email: str | None = None
    author_disabled: bool = False
    author_agent_id: str | None = None
    revision: int
    filename: str
    mime_type: str
    size_bytes: int = 0
    owner_email: str | None = None
    project_id: str | None = None
    created_at: datetime | None = None
    is_latest: bool = False


class ArtifactRevisionsResponse(BaseModel):
    """Live revision history of the lineage of one artifact, newest first."""

    lineage_id: str
    latest_artifact_id: str
    latest_revision: int
    revisions: list[ArtifactRevisionSummary] = Field(default_factory=list)


class AttachmentUploadLimits(BaseModel):
    """Limits a client checks before uploading chat attachments."""

    max_upload_bytes: int
    max_attachments_per_message: int


class ChannelPairingRequestResponse(BaseModel):
    request_id: str
    owner_email: str
    account_id: str
    account_display_name: str | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    channel_type: str
    sender_id: str
    sender_name: str | None = None
    chat_id: str
    chat_name: str | None = None
    code: str
    status: str
    attempts: int = 0
    expires_at: datetime
    created_at: datetime
    completed_at: datetime | None = None


class StepRunResponse(BaseModel):
    deliverable_freshness: dict[str, TaskDeliverableFreshness] = Field(default_factory=dict)
    step_run_id: str
    task_id: str
    step_name: str
    step_type: str
    status: str
    attempt: int = 1
    attempt_number: int = 1
    superseded_by_step_run_id: str | None = None
    agent_id: str
    workspace_root: str | None = None
    working_directory: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    intaris_session_id: str | None = None
    deliverable_id: str | None = None
    require_deliverable: bool | None = None
    output: dict[str, Any] | None = None
    evaluation: dict[str, Any] | None = None
    runtime_info: dict[str, Any] | None = None
    deliverables: list[DeliverableResponse] = Field(default_factory=list)
    todos: list[dict[str, Any]] = Field(default_factory=list)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime | None = None
    duration_seconds: float | None = None
    accumulated_duration_seconds: float | None = None
    latest_attempt_duration_seconds: float | None = None
    is_projection: bool = False


class TaskDetailResponse(TaskResponse):
    output_presentation: TaskOutputPresentation | None = None
    deliverable_freshness: dict[str, TaskDeliverableFreshness] = Field(default_factory=dict)
    dependencies: list[DependencyResponse] = Field(default_factory=list)
    step_runs: list[StepRunResponse] = Field(default_factory=list)
    final_deliverable: DeliverableResponse | None = None
    workflow_run: WorkflowRunResponse | None = None
    pending_pause: PendingPauseResponse | None = None
    workflow_projection: TaskWorkflowProjection | None = None


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------


class CreateScheduleRequest(BaseModel):
    name: str
    description: str | None = None
    schedule_type: str = "cron"
    cron_expr: str | None = None
    interval_seconds: int | None = None
    one_shot_at: datetime | None = None
    timezone: str = "UTC"
    agent_id: str
    agent_profile_id: str | None = None
    workflow_id: str | None = None
    project_id: str | None = None
    skill_id: str | None = None
    task_template: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    max_concurrent_runs: int = 1
    delete_after_run: bool = False
    retry_failed_tasks: bool = False
    fail_paused_task_on_next_fire: bool = True
    completion_mode_family: str = "auto"
    allow_silent_completion: bool = False
    on_finish_instructions: str | None = Field(default=None, max_length=8000)
    interaction_mode_override: InteractionModeOverride | None = "none"
    step_profile_id: str | None = Field(default=None, max_length=80)
    session_policy: SessionPolicy = Field(default_factory=SessionPolicy)
    precheck: bool = False
    # Artifact or deliverable lineages whose new head revision requests a precheck.
    trigger_lineages: list[str] | None = None

    @field_validator("agent_profile_id", "workflow_id", "project_id", "skill_id", mode="before")
    @classmethod
    def _empty_optional_ids_are_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_schedule_type(self) -> CreateScheduleRequest:
        self.task_template.pop("created_by_agent_id", None)
        _validate_schedule_vars(self.task_template)
        if "session_policy" in self.task_template:
            self.task_template["session_policy"] = SessionPolicy.model_validate(
                self.task_template["session_policy"] or {}
            ).model_dump()
        if self.schedule_type == "cron" and not self.cron_expr:
            raise PydanticCustomError("missing_cron_expr", "cron_expr required for cron schedules")
        if self.schedule_type == "interval" and not self.interval_seconds:
            raise PydanticCustomError(
                "missing_interval", "interval_seconds required for interval schedules"
            )
        if self.schedule_type == "interval" and (self.interval_seconds or 0) < 10:
            raise PydanticCustomError("interval_too_short", "interval_seconds must be at least 10")
        if self.schedule_type == "one_shot" and not self.one_shot_at:
            raise PydanticCustomError(
                "missing_one_shot_at", "one_shot_at required for one_shot schedules"
            )
        return self


def _validate_schedule_vars(task_template: dict[str, Any]) -> None:
    """Template vars, read by workflows as ``vars.<name>``, are one JSON object."""
    if "vars" in task_template and not isinstance(task_template["vars"], dict):
        raise PydanticCustomError("invalid_vars", "task_template.vars must be an object")


class UpdateScheduleRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    schedule_type: str | None = None
    cron_expr: str | None = None
    interval_seconds: int | None = None
    one_shot_at: datetime | None = None
    timezone: str | None = None
    agent_id: str | None = None
    agent_profile_id: str | None = None
    workflow_id: str | None = None
    project_id: str | None = None
    skill_id: str | None = None
    task_template: dict[str, Any] | None = None
    enabled: bool | None = None
    max_concurrent_runs: int | None = None
    delete_after_run: bool | None = None
    retry_failed_tasks: bool | None = None
    fail_paused_task_on_next_fire: bool | None = None
    completion_mode_family: str | None = None
    allow_silent_completion: bool | None = None
    on_finish_instructions: str | None = Field(default=None, max_length=8000)
    interaction_mode_override: InteractionModeOverride | None = None
    step_profile_id: str | None = Field(default=None, max_length=80)
    session_policy: SessionPolicy | None = None
    precheck: bool | None = None
    # An empty list removes the triggers.
    trigger_lineages: list[str] | None = None

    @field_validator("agent_profile_id", "workflow_id", "project_id", "skill_id", mode="before")
    @classmethod
    def _empty_optional_ids_are_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _strip_reserved_task_template_fields(self) -> UpdateScheduleRequest:
        if self.task_template is not None:
            self.task_template.pop("created_by_agent_id", None)
            _validate_schedule_vars(self.task_template)
            if "session_policy" in self.task_template:
                self.task_template["session_policy"] = SessionPolicy.model_validate(
                    self.task_template["session_policy"] or {}
                ).model_dump()
        return self


class ScheduleResponse(BaseModel):
    schedule_id: str
    name: str
    description: str | None = None
    schedule_type: str
    cron_expr: str | None = None
    interval_seconds: int | None = None
    one_shot_at: datetime | None = None
    timezone: str = "UTC"
    agent_id: str
    agent_profile_id: str | None = None
    workflow_id: str | None = None
    project_id: str | None = None
    skill_id: str | None = None
    task_template: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    max_concurrent_runs: int = 1
    delete_after_run: bool = False
    retry_failed_tasks: bool = False
    fail_paused_task_on_next_fire: bool = True
    completion_mode_family: str = "auto"
    allow_silent_completion: bool = False
    on_finish_instructions: str | None = None
    interaction_mode_override: InteractionModeOverride | None = "none"
    step_profile_id: str | None = None
    session_policy: SessionPolicy = Field(default_factory=SessionPolicy)
    last_fired_at: datetime | None = None
    next_fire_at: datetime | None = None
    last_run_status: str | None = None
    consecutive_errors: int = 0
    disabled_reason: str | None = None
    # Runs the workflow's leading deterministic steps before creating a task.
    precheck: bool = False
    last_checked_at: datetime | None = None
    last_check_outcome: Literal["idle", "dispatched", "failed", "bypassed"] | None = None
    last_check_summary: str | None = None
    consecutive_check_errors: int = 0
    # Idle checks since the last fire that created a task.
    idle_checks_since_run: int = 0
    trigger_lineages: list[str] = Field(default_factory=list)
    # A requested check that has not started yet.
    recheck_requested_at: datetime | None = None
    created_by: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # Computed fields
    human_schedule: str | None = None
    is_expired: bool = False
    expiration_grace_until: datetime | None = None


class ScheduleTriggerResponse(ScheduleResponse):
    task_id: str | None = None


class GateResponseRequest(BaseModel):
    pause_id: str | None = None
    expected_revision: int | None = None
    step_name: str | None = None
    action: str
    feedback: str | None = None


class TaskRetryRequest(BaseModel):
    """Optional operator instruction for resuming a failed task."""

    instruction: str | None = Field(default=None, min_length=1)
    from_step: str | None = Field(default=None, min_length=1)


class StepResponseRequest(BaseModel):
    step_name: str | None = None
    answers: list[QuestionSetAnswer]
    mode: Literal["structured", "plain_text"] = "structured"

    @model_validator(mode="before")
    @classmethod
    def _normalize_reply(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        try:
            normalized = normalize_reply(value)
        except ValueError as exc:
            raise PydanticCustomError("invalid_question_reply", str(exc)) from exc
        if value.get("step_name") is not None:
            normalized["step_name"] = value.get("step_name")
        return normalized


class WorkflowRequest(BaseModel):
    workflow_id: str | None = None
    name: str
    description: str = ""
    version: int = 1
    criteria: str = ""
    tags: list[str] = Field(default_factory=list)
    interaction: dict[str, Any] = Field(default_factory=dict)
    defaults: dict[str, Any] = Field(default_factory=dict)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    presentation: dict[str, Any] | None = None
    lifecycle: str = "persistent"
    lineage: dict[str, Any] | None = None


class WorkflowUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    version: int | None = None
    criteria: str | None = None
    tags: list[str] | None = None
    interaction: dict[str, Any] | None = None
    defaults: dict[str, Any] | None = None
    steps: list[dict[str, Any]] | None = None
    presentation: dict[str, Any] | None = None
    lifecycle: str | None = None
    lineage: dict[str, Any] | None = None


class StepProfileResponse(BaseModel):
    profile_id: str
    name: str
    description: str = ""
    mode: str = "soft"
    config: dict[str, Any] = Field(default_factory=dict)
    has_override: bool = False
    is_custom: bool = False
    is_system: bool = False
    revision: int = 1
    # Reference counts by kind (workflows, tasks, schedules, agents, ...); list only.
    usage: dict[str, int] = Field(default_factory=dict)


class StepProfileUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = Field(default=None, max_length=2000)
    mode: str = "soft"
    config: dict[str, Any] = Field(default_factory=dict)


class StepProfileCreateRequest(StepProfileUpdateRequest):
    profile_id: str


class StepProfileDuplicateRequest(BaseModel):
    profile_id: str
    name: str | None = None


class StepProfileReferencesResponse(BaseModel):
    profile_id: str
    # Every use, by kind.
    counts: dict[str, int] = Field(default_factory=dict)
    # IDs of the uses the caller owns, by kind; other owners' resources are counted only.
    references: dict[str, list[str]] = Field(default_factory=dict)
    replaceable: bool = True


class WorkflowResponse(BaseModel):
    workflow_id: str
    name: str
    description: str = ""
    version: int = 1
    criteria: str = ""
    tags: list[str] = Field(default_factory=list)
    interaction: dict[str, Any] = Field(default_factory=dict)
    defaults: dict[str, Any] = Field(default_factory=dict)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    presentation: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    is_system: bool = False
    owner_email: str | None = None
    lifecycle: str = "persistent"
    archived_at: datetime | None = None
    lineage: dict[str, Any] | None = None
    editable_fields: list[str] = Field(default_factory=list)
    has_overrides: bool = False
    disabled: bool = False
    disableable: bool = False
    override_warnings: list[str] = Field(default_factory=list)


class SecretUpsertRequest(BaseModel):
    name: str
    value: str
    scope: str = "user"
    agent_id: str | None = None
    description: str | None = None


class SecretResponse(BaseModel):
    name: str
    scope: str
    agent_id: str | None = None
    description: str | None = None


class CredentialUpsertRequest(BaseModel):
    credential_id: str
    kind: str
    label: str
    payload: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    scope: str = "user"
    agent_id: str | None = None
    description: str | None = None
    expires_at: datetime | None = None


class CredentialResponse(BaseModel):
    credential_id: str
    kind: str
    label: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    field_names: list[str] = Field(default_factory=list)
    scope: str = "user"
    agent_id: str | None = None
    description: str | None = None
    version: int = 1
    status: str = "active"
    last_verified_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ToolResponse(BaseModel):
    tool_id: str | None = None
    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    category: str = "general"
    profile_group: str | None = None
    read_only: bool = False
    capabilities: list[str] = Field(default_factory=list)
    classification_status: str | None = None
    classification_source: str | None = None
    classification_confidence: float | None = None
    source: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: int = 30
    non_bypassable: bool = False
    aliases: list[dict[str, Any]] = Field(default_factory=list)
    canonical_name: str | None = None
    primary_name: str | None = None
    configurable: bool = True
    surfaces: dict[str, str] = Field(default_factory=dict)


class EffectiveToolItemResponse(BaseModel):
    tool_id: str
    name: str
    description: str
    category: str = "general"
    profile_group: str | None = None
    read_only: bool = False
    capabilities: list[str] = Field(default_factory=list)
    classification_status: str | None = None
    classification_source: str | None = None
    classification_confidence: float | None = None
    source: dict[str, Any] = Field(default_factory=dict)
    permission: str = "evaluate"
    enabled: bool = True
    disabled_reason: str | None = None
    timeout_seconds: int = 30
    non_bypassable: bool = False
    aliases: list[dict[str, Any]] = Field(default_factory=list)
    canonical_name: str | None = None
    primary_name: str | None = None
    configurable: bool = True
    surfaces: dict[str, str] = Field(default_factory=dict)
    # Stage 36: list of assigned executor ids that observe this tool. Empty
    # for non-executor tools. Helps UIs render a per-executor matrix.
    available_on: list[str] = Field(default_factory=list)


class EffectiveToolsStateResponse(BaseModel):
    tools: list[EffectiveToolItemResponse] = Field(default_factory=list)
    connected: bool = False
    observed_at: datetime | None = None
    stale_after: datetime | None = None


class EffectiveToolsExecutorResponse(BaseModel):
    executor_id: str | None = None
    executor_type: str | None = None
    selection_source: str = "unresolved"
    # Stage 36 multi-executor agents — these fields are populated when the
    # executor is one of several assigned to the agent. ``is_active`` marks
    # the conversation's currently-active executor; ``state`` carries the
    # ExecutorAvailability value (usable, degraded, offline, blocked,
    # reconfiguring, policy_denied, not_found, unauthorized).
    is_primary: bool | None = None
    is_active: bool | None = None
    state: str | None = None
    description: str | None = None


class EffectiveToolsResponse(BaseModel):
    # Back-compat: ``executor`` is the active (or primary) executor that
    # the existing UI displays. Stage 36 adds ``executors`` for the full
    # assigned pool.
    executor: EffectiveToolsExecutorResponse
    executors: list[EffectiveToolsExecutorResponse] = Field(default_factory=list)
    configured_state: EffectiveToolsStateResponse
    live_state: EffectiveToolsStateResponse
    warnings: list[str] = Field(default_factory=list)


class EffectiveToolsPreviewRequest(BaseModel):
    tools: dict[str, Any] = Field(default_factory=dict)
    permissions: dict[str, Any] = Field(default_factory=dict)
    execution: dict[str, Any] = Field(default_factory=dict)
    skills: dict[str, Any] = Field(default_factory=dict)
    agent_id: str | None = None
    agent_type: Literal["primary", "secondary"] = "primary"


class ToolClassificationRequeueRequest(BaseModel):
    tool_id: str | None = None
    pending_only: bool = False


class ToolClassificationOverrideRequest(BaseModel):
    tool_id: str
    profile_group: str
    capabilities: list[str] = Field(default_factory=list)


class ToolClassificationActionResponse(BaseModel):
    updated: int = 0
    status: str = "ok"


class MCPServerResponse(BaseModel):
    name: str
    type: str
    details: dict[str, Any] = Field(default_factory=dict)


class MCPServerTestItemResponse(BaseModel):
    name: str
    ok: bool
    tools: list[str] = Field(default_factory=list)
    error_type: str | None = None
    error_detail: str | None = None
    duration_ms: int | None = None


class MCPServerTestResponse(BaseModel):
    ok: bool
    items: list[MCPServerTestItemResponse] = Field(default_factory=list)


class SkillAssetResponse(BaseModel):
    filename: str
    asset_id: str
    artifact_namespace: str
    artifact_object_id: str
    content_hash: str
    size_bytes: int
    content_type: str
    url: str | None = None


class SkillAssetInput(BaseModel):
    filename: str
    existing_asset_id: str | None = None
    source_artifact_id: str | None = None
    content: str | None = None
    content_b64: str | None = None
    content_type: str | None = None


class SkillVersionResponse(BaseModel):
    version_id: str
    skill_id: str
    version_number: int
    content_hash: str
    schema_version: int = 1
    instructions: str
    tools: list[dict[str, Any]] | None = None
    linked_tool_ids: list[str] | None = None
    prompt_templates: dict[str, Any] | None = None
    secret_placeholders: list[str] | None = None
    steps: list[dict[str, Any]] | None = None
    decomposition_source_hash: str | None = None
    decomposition_stale: bool = False
    source_url: str | None = None
    resolved_url: str | None = None
    commit_sha: str | None = None
    import_checksum: str | None = None
    imported_at: datetime | None = None
    import_format: str | None = None
    asset_manifest: list[SkillAssetResponse] | None = None
    created_at: datetime | None = None


class SkillResponse(BaseModel):
    skill_id: str
    name: str
    description: str | None = None
    instructions: str
    tools: list[dict[str, Any]] | None = None
    linked_tool_ids: list[str] | None = None
    prompt_templates: dict[str, Any] | None = None
    steps: list[dict[str, Any]] | None = None
    tags: list[str] | None = None
    attach_to_all_agents: bool = False
    auto_load: bool = False  # Deprecated alias
    is_system: bool = False
    source: str = "db"
    current_version_id: str | None = None
    current_version: SkillVersionResponse | None = None
    owner_email: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class SkillCreateRequest(BaseModel):
    name: str
    description: str | None = None
    instructions: str
    tools: list[dict[str, Any]] | None = None
    linked_tool_ids: list[str] | None = None
    prompt_templates: dict[str, Any] | None = None
    steps: list[dict[str, Any]] | None = None
    decomposition_source_hash: str | None = None
    tags: list[str] | None = None
    attach_to_all_agents: bool | None = None
    auto_load: bool | None = None
    secret_placeholders: list[str] | None = None
    assets: list[SkillAssetInput] | None = None
    agent_id: str | None = None


class SkillUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    tools: list[dict[str, Any]] | None = None
    linked_tool_ids: list[str] | None = None
    prompt_templates: dict[str, Any] | None = None
    steps: list[dict[str, Any]] | None = None
    decomposition_source_hash: str | None = None
    tags: list[str] | None = None
    attach_to_all_agents: bool | None = None
    auto_load: bool | None = None
    secret_placeholders: list[str] | None = None
    assets: list[SkillAssetInput] | None = None
    agent_id: str | None = None


class SkillMappingPatch(BaseModel):
    set: dict[str, Any] = Field(default_factory=dict)
    remove: list[str] = Field(default_factory=list)


class SkillNamedListPatch(BaseModel):
    upsert: list[dict[str, Any]] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class SkillAssetListPatch(BaseModel):
    upsert: list[SkillAssetInput] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class SkillPatchRequest(BaseModel):
    """Partial skill update; omitted fields are preserved."""

    expected_current_version_id: str | None = None
    expected_content_hash: str | None = None
    name: str | None = None
    description: str | None = None
    instructions: str | None = None
    tags: list[str] | None = None
    attach_to_all_agents: bool | None = None
    linked_tool_ids: list[str] | None = None
    secret_placeholders: list[str] | None = None
    prompt_templates: SkillMappingPatch | None = None
    tools: SkillNamedListPatch | None = None
    steps: SkillNamedListPatch | None = None
    assets: SkillAssetListPatch | None = None

    @model_validator(mode="after")
    def reject_null_non_clearable_fields(self) -> SkillPatchRequest:
        for field in (
            "name",
            "instructions",
            "tags",
            "attach_to_all_agents",
            "linked_tool_ids",
            "secret_placeholders",
            "prompt_templates",
            "tools",
            "steps",
            "assets",
        ):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class SkillImportRequest(BaseModel):
    url: str | None = None
    content: str | None = None
    content_b64: str | None = None
    filename: str | None = None
    format: str | None = None
    name: str | None = None
    tags: list[str] | None = None
    linked_tool_ids: list[str] | None = None
    attach_to_all_agents: bool | None = None
    auto_load: bool | None = None


class SkillDecompositionPreviewResponse(BaseModel):
    skill_id: str
    source_hash: str
    rationale: str = ""
    steps: list[dict[str, Any]] = Field(default_factory=list)


class SkillExportResponse(BaseModel):
    format: str
    content: str | None = None
    content_b64: str | None = None
    content_type: str | None = None
    filename: str
    warnings: list[str] = Field(default_factory=list)


class ExecutorStatusResponse(BaseModel):
    executor_type: str
    status: str
    active_executors: int = 0
    capabilities: dict[str, Any] = Field(default_factory=dict)
    native_tools: list[str] = Field(default_factory=list)
    available_executor_types: list[str] = Field(default_factory=list)


class IntarisMCPServerResponse(BaseModel):
    name: str
    transport: str | None = None
    enabled: bool = True
    tools_count: int = 0
    agent_pattern: str = "*"


class WebSocketExecutorMonitorUpdate(BaseModel):
    """Bounded runtime-only update for an authorized executor monitor viewer."""

    type: Literal["executor_monitor_update"] = "executor_monitor_update"
    executor_id: str
    details_revision: str | None
    status: str
    runtime_state: str
    desired_config_version: int
    applied_config_version: int
    last_observed_at: datetime | None
    resource_snapshot: ExecutorResourceSnapshot | None


class ExecutorConfigResponse(BaseModel):
    executor_id: str
    name: str
    executor_type: str = "in_process"
    available: bool = True
    unavailable_reason: str | None = None
    labels: dict[str, Any] = Field(default_factory=dict)
    enabled_tools: list[str] = Field(default_factory=list)
    enabled_tool_groups: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    local_inference_enabled: bool = True
    ollama_management_enabled: bool = True
    ollama_port: int = 11434
    ollama_endpoint: str = "http://127.0.0.1:11434"
    local_inference_config_status: Literal["applying", "confirmed", "unconfirmed"] = "unconfirmed"
    status: str = "active"
    runtime_state: str = "offline"
    desired_config_version: int = 0
    applied_config_version: int = 0
    runtime_metadata: dict[str, Any] = Field(default_factory=dict)
    observed_tools: list[dict[str, Any]] = Field(default_factory=list)
    observed_capabilities: RuntimeCapabilityReport | None = None
    resource_snapshot: ExecutorResourceSnapshot | None = None
    last_observed_at: datetime | None = None
    is_default: bool = False
    shared: bool = False
    owner_email: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ExecutorCreateRequest(BaseModel):
    executor_id: str | None = None
    name: str
    executor_type: str = "in_process"
    labels: dict[str, Any] = Field(default_factory=dict)
    # New executors start with every tool enabled; restrict them explicitly.
    enabled_tools: list[str] = Field(default_factory=lambda: ["*"])
    enabled_tool_groups: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    is_default: bool = False
    shared: bool = False


class ExecutorUpdateRequest(BaseModel):
    expected_config_version: int | None = Field(default=None, ge=0)
    # Configuration precondition for every executor type; runtime observations
    # do not move updated_at, unlike desired_config_version for local executors.
    expected_updated_at: str | None = None
    name: str | None = None
    executor_type: str | None = None
    labels: dict[str, Any] | None = None
    enabled_tools: list[str] | None = None
    enabled_tool_groups: list[str] | None = None
    config: dict[str, Any] | None = None
    status: str | None = None
    is_default: bool | None = None
    shared: bool | None = None


class ExecutorTokenResponse(BaseModel):
    executor_id: str
    token: str
    expires_in: int | None = None


# --- MCP Servers ---


class MCPServerConfigResponse(BaseModel):
    server_id: str
    name: str
    transport: str
    command: str | None = None
    url: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    auth_config: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: int = 30
    description: str | None = None
    shared: bool = False
    owner_email: str
    status: str = "active"
    invalid_reason: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class MCPServerCreateRequest(BaseModel):
    server_id: str | None = None
    name: str
    transport: str = "stdio"
    command: str | None = None
    url: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    auth_config: dict[str, Any] | None = None
    timeout_seconds: int = 30
    description: str | None = None
    shared: bool = False

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> MCPServerCreateRequest:
        from cognis.models.tool import MCPServerConfig

        MCPServerConfig(
            name=self.name,
            transport=self.transport,
            command=self.command,
            url=self.url,
            args=self.args,
            env=self.env,
            headers=self.headers,
            auth_config=self.auth_config,
            timeout_seconds=self.timeout_seconds,
        )
        return self


class MCPServerUpdateRequest(BaseModel):
    name: str | None = None
    transport: str | None = None
    command: str | None = None
    url: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    auth_config: dict[str, Any] | None = None
    timeout_seconds: int | None = None
    description: str | None = None
    status: str | None = None
    shared: bool | None = None


class QueuedMessageResponse(BaseModel):
    queue_id: str
    can_edit: bool = False
    client_message_id: str | None = None
    content: str
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None
    position: int


class QueuedMessagesResponse(BaseModel):
    messages: list[QueuedMessageResponse]
    queued_count: int


class UpdateQueuedMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=100_000)

    @model_validator(mode="after")
    def _validate_not_blank(self) -> UpdateQueuedMessageRequest:
        if not self.content.strip():
            raise ValueError("content is required")
        return self


class EscalationResolveRequest(BaseModel):
    decision: str
    note: str | None = None


class EscalationResponse(BaseModel):
    call_id: str
    session_id: str | None = None
    tool_name: str | None = None
    decision: str
    resolved: bool
    reasoning: str | None = None
    risk: str | None = None


class WebSocketAuthenticated(BaseModel):
    type: str = "authenticated"


class WebSocketError(BaseModel):
    type: str = "error"
    code: str
    message: str
    recoverable: bool = False
    error_detail: str | None = None
    detail: dict[str, Any] | None = None


class WebSocketChunkGap(BaseModel):
    type: str = "chunk_gap"
    conversation_id: str
    session_id: str | None = None
    message_id: str
    dropped_count: int
    recoverable: bool = True


class WebSocketPong(BaseModel):
    type: str = "pong"


# ---------------------------------------------------------------------------
# Voice mode (TTS / STT)
# ---------------------------------------------------------------------------


class SttTranscribeResponse(BaseModel):
    text: str
    language: str | None = None
    duration_seconds: float | None = None
    model: str


# ---------------------------------------------------------------------------
# Voice mode WebSocket frames
# ---------------------------------------------------------------------------


class WebSocketEnableTts(BaseModel):
    type: str = "enable_tts"
    voice: str | None = None


class WebSocketDisableTts(BaseModel):
    type: str = "disable_tts"


class WebSocketTtsSentenceReady(BaseModel):
    type: str = "tts_sentence_ready"
    conversation_id: str
    message_id: str
    sentence_index: int
    text: str
