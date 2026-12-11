"""Tool routing logic for orchestration, Intaris MCP, and local executors."""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import hashlib
import math
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from fnmatch import fnmatchcase
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis import json_codec as json
from cognis.artifacts.store import sanitize_artifact_filename
from cognis.core.admitted_dispatch import dispatch_admitted_tool
from cognis.core.anchored_output import markdown_heading_anchors
from cognis.core.artifact_revisions import ArtifactWriteParticipant, DocumentWriteFence
from cognis.core.attachment_compat import (
    finish_before_cancel,
    is_video_mime_type,
    native_video_slots,
    video_size_error,
)
from cognis.core.chat_modes import (
    is_plan_command_tool,
    is_plan_mutating_tool_call,
    violates_read_only_restriction,
)
from cognis.core.content_access import note_content_access
from cognis.core.content_labels import LabelError, validate_labels
from cognis.core.content_refs import (
    build_deliverable_public_url,
    continuation_scope_task_id,
    get_accessible_deliverable_ref,
    is_deliverable_ref,
    record_deliverable_access,
)
from cognis.core.credential_grants import (
    grant_credential_to_agent,
    grant_credential_to_agent_definition,
)
from cognis.core.feedback.agents import FeedbackAgents
from cognis.core.feedback.authoring import prepare_result_write
from cognis.core.feedback.comment_links import COMMENT_LINK_FIELDS, publication_comment_link
from cognis.core.feedback.primitives import FeedbackError
from cognis.core.feedback.public import PublicFeedback
from cognis.core.lsp_telemetry import record_lsp_tool_result
from cognis.core.mcp_oauth import MCPOAuthError
from cognis.core.memory_aliases import MemoryAliasState
from cognis.core.program_config import PROGRAM_RUNTIME_TOOL_NAMES
from cognis.core.session import executor_home_from_workspace_root
from cognis.core.skill_program_tools import (
    SKILL_PROGRAM_DISPATCH_KEY,
    SkillProgramUnavailable,
    is_skill_program_tool,
    skill_program_dispatch_call,
    skill_program_recipe,
    skill_program_tool_result,
)
from cognis.core.skill_tool_credentials import resolve_skill_tool_credentials
from cognis.core.step_profiles import (
    ResolvedStepProfile,
    channel_grant_admission,
    step_profile_is_hard,
    step_profile_scope_admits,
)
from cognis.core.tool_arguments import validate_tool_arguments
from cognis.core.tool_output_presentation import present_tool_output
from cognis.core.untrusted_content import frame_tool_result
from cognis.core.workflow_step_scope import (
    DeclaredWorkflowCall,
    WorkflowEvaluationBinding,
    WorkflowStepDeclarationError,
    WorkflowStepScope,
    admission_call_id,
    evaluation_binding,
)
from cognis.logging import get_logger
from cognis.mcp_runtime import (
    HTTP_MCP_TRANSPORTS,
    MCPClientError,
    _normalize_call_result,
    build_mcp_client,
)
from cognis.models.agent import AgentDefinition
from cognis.models.artifact import ArtifactKind, AttachmentRef, published_artifact_purpose
from cognis.models.credential import CredentialAccessError, CredentialResolution
from cognis.models.deliverable import DeliverableRevisionError
from cognis.models.program import (
    PROGRAM_APPROVAL_RESULT_GRACE_SECONDS,
    PROGRAM_ENVIRONMENT_PREPARE_SECONDS,
)
from cognis.models.session import SIDE_THREAD_DELEGATION_MODE, SessionModel
from cognis.models.tool import (
    EvaluationResult,
    ExecutorHandle,
    MCPAuthConfig,
    MCPServerConfig,
    Permission,
    ToolCall,
    ToolDefinition,
    ToolResult,
    effective_mcp_auth_config,
    mcp_headers_have_authorization,
    stable_tool_id,
    tool_capabilities,
    tool_input_schema,
)
from cognis.ownership import is_shared_owner_email
from cognis.providers.executor.delivery import DeliveryState, ExecutorDeliveryError
from cognis.providers.guardrails.conflicts import EvaluationConflict
from cognis.providers.guardrails.errors import IntarisDependencyError
from cognis.runtime_context import (
    RuntimeAccessContext,
    current_agent_id,
    current_runtime_access_context,
    current_user_email,
)
from cognis.store.queries import (
    create_artifact_record,
    get_artifact_record,
    get_executor_row,
    get_mcp_server,
    get_setting_value,
)
from cognis.tools.argument_normalization import strip_empty_optional_values
from cognis.tools.builtin.agent_management import (
    handle_agent_management_tool,
    is_agent_management_tool,
)
from cognis.tools.builtin.artifact_tools import (
    ContentTools,
    analyze_attachment_ref,
    artifact_call_evaluated,
    attachment_supports_model,
    handle_artifact_tool,
    is_artifact_tool,
)
from cognis.tools.builtin.image import handle_image_tool, is_image_tool
from cognis.tools.builtin.mcp_management import (
    handle_mcp_management_tool,
    is_mcp_management_tool,
)
from cognis.tools.builtin.memory import handle_memory_tool, is_memory_tool
from cognis.tools.builtin.orchestration import handle_delegate_tool_call, is_orchestration_tool
from cognis.tools.builtin.schedule import handle_schedule_tool, is_schedule_tool
from cognis.tools.builtin.skill_management import (
    handle_skill_management_tool,
    is_skill_management_tool,
)
from cognis.tools.builtin.system_management import SYSTEM_MANAGEMENT_TOOLS
from cognis.tools.builtin.tool_output import (
    CurrentSessionEvents,
    handle_tool_output_tool,
    is_tool_output_tool,
)
from cognis.tools.executor.definitions import PYTHON_EXECUTE_ACTIVE_TIMEOUT_SECONDS
from cognis.tools.introspection import validate_available_tool_call_with_context
from cognis.tools.native_validation import NativeValidationContext
from cognis.tools.registry import RegisteredTool, ToolExecutionContext, ToolRegistry

if TYPE_CHECKING:
    from cognis.core.rich_actions import RichActions

TOOL_ROUTE_DECISIONS = Counter(
    "cognis_tool_route_decisions_total",
    "Tool route decisions",
    labelnames=("route",),
)
TOOL_ROUTE_OUTCOMES = Counter(
    "cognis_tool_route_outcomes_total",
    "Tool route outcomes",
    labelnames=("route", "outcome"),
)


@dataclass(slots=True)
class _ProgramExecutionDeadline:
    """Active-time tool deadline with an independent approval-wait deadline."""

    active_remaining: float
    active_started_at: float = field(default_factory=monotonic)
    pending_approvals: dict[int, float | None] = field(default_factory=dict)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def update(
        self,
        status: str,
        approval_timeout_seconds: Any = None,
        sequence: int = 0,
    ) -> None:
        if status not in {"awaiting_approval", "running"}:
            return
        now = monotonic()
        if status == "awaiting_approval":
            if sequence in self.pending_approvals:
                return
            if not self.pending_approvals:
                self.active_remaining = max(
                    0.0, self.active_remaining - (now - self.active_started_at)
                )
            try:
                timeout = float(approval_timeout_seconds)
            except (TypeError, ValueError):
                approval_deadline = None
            else:
                approval_deadline = (
                    now + max(0.0, timeout) + PROGRAM_APPROVAL_RESULT_GRACE_SECONDS
                    if math.isfinite(timeout)
                    else None
                )
            self.pending_approvals[sequence] = approval_deadline
        elif sequence in self.pending_approvals:
            del self.pending_approvals[sequence]
            if not self.pending_approvals:
                self.active_started_at = now
        else:
            return
        self.changed.set()

    @property
    def status(self) -> str:
        return "awaiting_approval" if self.pending_approvals else "running"

    def remaining_timeout(self) -> float | None:
        if self.pending_approvals:
            deadlines = [
                deadline for deadline in self.pending_approvals.values() if deadline is not None
            ]
            if not deadlines:
                return None
            return max(0.0, min(deadlines) - monotonic())
        return max(0.0, self.active_remaining - (monotonic() - self.active_started_at))


def _mcp_oauth_setup_failed_result(
    *,
    server_id: str,
    server_name: str,
    message: str,
    retryable: bool = False,
) -> ToolResult:
    return ToolResult(
        output=f"MCP OAuth setup failed for {server_name}: {message[:500]}",
        is_error=True,
        metadata={
            "code": "mcp_oauth_setup_failed",
            "server_id": server_id,
            "server_name": server_name,
            "retryable": retryable,
        },
    )


# Result metadata owned by the controller. An executor payload may never supply
# or override these, otherwise a tool could forge its own guardrails verdict.
_CONTROLLER_OWNED_RESULT_METADATA_KEYS = ("evaluation",)


def _effective_content_trust(
    registered_tool: RegisteredTool, result: ToolResult | None = None
) -> str:
    definition = registered_tool.definition
    if definition.content_trust == "untrusted":
        return "untrusted"
    if definition.category == "mcp" or definition.source.type in {"intaris_mcp", "local_mcp"}:
        return "untrusted"
    if (
        isinstance(result, ToolResult)
        and isinstance(result.metadata, dict)
        and result.metadata.get("content_trust") == "untrusted"
    ):
        return "untrusted"
    return definition.content_trust


def _mcp_oauth_authorization_required_result(
    *,
    server_id: str,
    server_name: str,
    reason: str | None,
    transaction_id: str | None,
    authorization_url: str | None,
    authorization_expires_at: datetime | None,
    flow: str | None = None,
    verification_uri: str | None = None,
    verification_uri_complete: str | None = None,
    user_code: str | None = None,
) -> ToolResult:
    if not authorization_url:
        return _mcp_oauth_setup_failed_result(
            server_id=server_id,
            server_name=server_name,
            message=(
                "authorization is required, but Cognis could not generate an OAuth "
                "authorization URL. Check the MCP OAuth server configuration and retry."
            ),
        )
    expires_at = authorization_expires_at.isoformat() if authorization_expires_at else None
    expires_text = f"\nThe authorization link expires at {expires_at}." if expires_at else ""
    if flow == "device_code":
        instruction = (
            "Open the provider verification page and enter the user code:\n"
            f"{authorization_url}\nCode: {user_code or ''}{expires_text}\n"
        )
    else:
        instruction = (
            "Open this controller-generated URL to authorize the MCP server:\n"
            f"{authorization_url}{expires_text}\n"
        )
    return ToolResult(
        output=(
            f"MCP authorization is required for {server_name}.\n"
            f"{instruction}"
            "After completing authorization, retry the tool call."
        ),
        is_error=True,
        metadata={
            "code": "mcp_authorization_required",
            "server_id": server_id,
            "server_name": server_name,
            "transaction_id": transaction_id,
            "authorization_url": authorization_url,
            "authorization_expires_at": expires_at,
            "flow": flow,
            "verification_uri": verification_uri,
            "verification_uri_complete": verification_uri_complete,
            "user_code": user_code,
            "reason": reason,
            "retryable": False,
        },
    )


TOOL_DECISION_CACHE_HITS = Counter(
    "cognis_tool_decision_cache_hits_total",
    "Short-lived local Intaris decision-cache hits",
    labelnames=("decision",),
)
IMAGE_GENERATION_TOTAL = Counter(
    "cognis_image_generation_total",
    "Image generation operations",
    labelnames=("model", "status"),
)

logger = get_logger(__name__)

ToolOutputChunkCallback = Callable[[str, str | None], Coroutine[Any, Any, None]]
_MAX_BROWSER_UPLOAD_BYTES = 50 * 1024 * 1024
_MAX_BROWSER_UPLOAD_FILES = 10
_MAX_ARTIFACT_VALUE_REF_BYTES = 50 * 1024 * 1024
_ARTIFACT_VALUE_REF_PREFIX = "$artifact:"
_SENSITIVE_VALUE_REF_PREFIXES = ("$credential:", "$auth_challenge:")
_ARTIFACT_VALUE_REF_FIELDS = frozenset(
    {
        "content_b64",
        "filename",
        "mime_type",
        "size_bytes",
        "signed_url",
        "public_url",
    }
)
_GUARDRAILS_RUNTIME_CONTEXT_KEYS = (
    "approval_call_id",
    "caller",
    "program",
    "workspace_root",
    "working_directory",
    "chat_mode",
    "chat_mode_source",
    "read_only_required",
    "shell_target",
    "executed_scripts",
    "loaded_skills",
)
_GUARDRAILS_EXECUTOR_ENVIRONMENT_KEYS = (
    "available",
    "executor_id",
    "executor_type",
    "cwd",
    "home",
)
_GUARDRAILS_CONTEXT_STRING_LIMIT = 1200


def _decision_cache_scope(session_id: str, tool_call: ToolCall) -> str:
    """Scope cached approvals to one workflow step run, even when steps share a session.

    Task steps have their own sessions; a schedule precheck runs every step of
    every fire in one daily session, and must not reuse another step's approval.
    """
    step_run_id = (tool_call.runtime_metadata or {}).get("step_run_id")
    return f"{session_id}\0{step_run_id}" if step_run_id else session_id


_AUTH_STATE_KIND_HINT = (
    "Use browser_fill value_ref for raw credential fields; use auth_state_ref only "
    "for browser_storage_state credentials."
)


class ToolRoute(StrEnum):
    """Tool routing categories."""

    ORCHESTRATION = "orchestration"
    MEMORY = "memory"
    TOOL_OUTPUT = "tool_output"
    ARTIFACT = "artifact"
    DATA_SQL = "data_sql"
    IMAGE = "image"
    VIDEO = "video"
    SPEECH = "speech"
    AGENT_MANAGEMENT = "agent_management"
    MCP_MANAGEMENT = "mcp_management"
    SYSTEM_MANAGEMENT = "system_management"
    SKILL_MANAGEMENT = "skill_management"
    SCHEDULE = "schedule"
    INTARIS_MCP = "intaris_mcp"
    LOCAL = "local"
    UNKNOWN = "unknown"


def controller_tool_route(tool_name: str) -> ToolRoute | None:
    """Route of a tool the controller executes by name, whatever the registry holds."""
    if is_orchestration_tool(tool_name):
        return ToolRoute.ORCHESTRATION
    if is_memory_tool(tool_name):
        return ToolRoute.MEMORY
    if is_tool_output_tool(tool_name):
        return ToolRoute.TOOL_OUTPUT
    if is_artifact_tool(tool_name):
        return ToolRoute.ARTIFACT
    if tool_name == "data_sql":
        return ToolRoute.DATA_SQL
    from cognis.tools.builtin.speech import SPEECH_TOOL_NAMES
    from cognis.tools.builtin.video import VIDEO_TOOL_NAMES

    if tool_name in SPEECH_TOOL_NAMES:
        return ToolRoute.SPEECH
    if tool_name in VIDEO_TOOL_NAMES:
        return ToolRoute.VIDEO
    if is_image_tool(tool_name):
        return ToolRoute.IMAGE
    if is_skill_management_tool(tool_name):
        return ToolRoute.SKILL_MANAGEMENT
    if is_schedule_tool(tool_name):
        return ToolRoute.SCHEDULE
    return None


TOOL_NOT_IN_PROFILE = "tool_not_in_profile"


@dataclass(frozen=True, slots=True)
class ToolScope:
    """A turn's hard step-profile limit, checked before any dispatch effect.

    Built from the turn's resolved step profile and never mutated. Inventory
    tools are judged by the turn's classified definitions (``classified``,
    keyed by stable tool ID), the same ones exposure used, so a tool the turn
    exposes is never rejected and an unexposed one never admitted. The scope
    only removes authority: Intaris still evaluates every admitted call.
    """

    profile: ResolvedStepProfile
    classified: Mapping[str, ToolDefinition] = field(default_factory=dict)

    def admits(self, definition: ToolDefinition | None) -> bool:
        """Return whether a tool (registry or controller definition) is in scope."""

        if definition is None:
            return False
        channel = channel_grant_admission(definition.name, self.profile)
        if channel is not None:
            return channel
        judged = self.classified.get(stable_tool_id(definition), definition)
        return step_profile_scope_admits(judged, self.profile)

    def admits_call(self, tool_name: str, registry: ToolRegistry) -> bool:
        """Return whether a call by tool name is in scope.

        Inventory and capability controller tools are judged by the profile.
        Execution-contract controller tools (completion, deliverables,
        questions, todo, discovery, profile and executor switching) have no
        such definition and stay available, except in a managed channel, whose
        creation grant decides them. A name-routed controller tool without a
        definition fails closed.
        """

        channel = channel_grant_admission(tool_name, self.profile)
        if channel is not None:
            return channel
        definition = scoped_tool_definition(tool_name, registry)
        if definition is not None:
            return self.admits(definition)
        return controller_tool_route(tool_name) is None

    def rejection_payload(self, tool_name: str) -> str:
        """Return the model-facing rejection for an out-of-scope tool."""

        profile = self.profile.profile_id or "inline step profile"
        return json.dumps(
            {
                "status": "rejected",
                "reason": TOOL_NOT_IN_PROFILE,
                "action": tool_name,
                "step_profile_id": self.profile.profile_id,
                "message": (
                    f"{tool_name} is not available in this step: the hard tool profile "
                    f"({profile}) allows only its own tools. Use one of the exposed tools."
                ),
            },
            separators=(",", ":"),
        )


def tool_scope_for(
    profile: ResolvedStepProfile | None,
    classified: Mapping[str, ToolDefinition] | None = None,
) -> ToolScope | None:
    """Return the dispatch scope of a resolved profile, or None when nothing is hard."""

    if profile is None or not step_profile_is_hard(profile):
        return None
    return ToolScope(profile, dict(classified or {}))


def scoped_tool_definition(tool_name: str, registry: ToolRegistry) -> ToolDefinition | None:
    """Return the definition a tool scope judges: the registry entry or a controller tool."""

    registered = registry.get(tool_name)
    if registered is not None:
        return registered.definition
    return controller_capability_tool_definitions().get(tool_name)


_CONTROLLER_CAPABILITY_TOOLS: dict[str, ToolDefinition] | None = None


def controller_capability_tool_definitions() -> dict[str, ToolDefinition]:
    """Return controller tools that grant capabilities, subject to hard profiles.

    Orchestration and credential tools act beyond the step itself. The
    execution-contract tools (completion, deliverables, questions, todo,
    discovery, profile and executor switching) belong to the step contract and
    are never profile-limited.
    """

    global _CONTROLLER_CAPABILITY_TOOLS
    if _CONTROLLER_CAPABILITY_TOOLS is None:
        from cognis.tools.builtin.orchestration import (
            MANAGED_CHANNEL_CHILD_CONTROL_TOOLS,
            orchestration_tools,
        )
        from cognis.tools.builtin.workflow import (
            LIST_CREDENTIALS_TOOL,
            REQUEST_AUTH_CHALLENGE_TOOL,
            REQUEST_CREDENTIAL_TOOL,
        )

        _CONTROLLER_CAPABILITY_TOOLS = {
            tool.name: tool
            for tool in (
                *orchestration_tools(),
                *MANAGED_CHANNEL_CHILD_CONTROL_TOOLS,
                REQUEST_CREDENTIAL_TOOL,
                REQUEST_AUTH_CHALLENGE_TOOL,
                LIST_CREDENTIALS_TOOL,
            )
        }
    return _CONTROLLER_CAPABILITY_TOOLS


@dataclass(slots=True)
class PermissionDecision:
    """Resolved permission for a tool call."""

    decision: str
    reasoning: str | None = None
    source: str | None = None
    risk: str | None = None
    path: str | None = None
    latency_ms: int = 0
    call_id: str | None = None  # Intaris evaluation call_id (for escalation tracking)
    session_status: str | None = None
    status_reason: str | None = None
    conflict_code: str | None = None
    process_scope_digest: str | None = None


def _evaluation_metadata(decision: PermissionDecision) -> dict[str, Any]:
    """The ``evaluation`` block of a denied or escalated result; the agent loop reads
    ``session_status`` from it to end a session Intaris terminated."""
    return {
        "decision": decision.decision,
        "conflict_code": decision.conflict_code,
        "reasoning": decision.reasoning,
        "source": decision.source,
        "risk": decision.risk,
        "path": decision.path,
        "latency_ms": decision.latency_ms,
        "call_id": decision.call_id,
        "session_status": decision.session_status,
        "status_reason": decision.status_reason,
    }


def caller_assignable_tools(
    registry: ToolRegistry,
    agent: AgentDefinition,
    *,
    access_context: RuntimeAccessContext | None = None,
) -> list[ToolDefinition]:
    """Return persistable tools inside the caller agent's effective authority."""

    from cognis.api.runtime_support import DEFAULT_OFF_BUILTIN_TOOLS, select_static_tools

    candidates = {stable_tool_id(tool): tool for tool in registry.list_tools()}
    access = access_context or current_runtime_access_context.get()
    # Assignment candidates do not enter the executable registry. Only the
    # owner's root management chat may bootstrap default-off management tools.
    if (
        access is not None
        and access.is_root_owner_primary_chat
        and access.task_id is None
        and access.agent_id == agent.agent_id
        and access.agent_owner_email == agent.owner_email
        and registry.get("manage_agents") is not None
    ):
        candidates.update(
            (stable_tool_id(tool), tool)
            for tool in select_static_tools(
                agent, access_context=access, for_management_assignment=True
            )
            if tool.name in DEFAULT_OFF_BUILTIN_TOOLS
        )
    return [
        tool
        for tool in candidates.values()
        if tool.configurable
        and tool.source.type in {"builtin", "executor", "mcp"}
        and (
            agent.permissions is None
            or agent.permissions.resolve_permission(
                tool.name,
                tool_id=stable_tool_id(tool),
            )
            is not Permission.DENY
        )
    ]


def _guardrails_context_value(value: Any, depth: int = 0) -> Any:
    """Return a bounded JSON-like value for Intaris guardrails context."""

    from cognis.guardrails_redaction import redact_runtime_evidence

    value = redact_runtime_evidence(value)
    if depth > 6:
        return {"truncated": True, "reason": "depth"}
    if isinstance(value, str):
        return (
            value
            if len(value) <= _GUARDRAILS_CONTEXT_STRING_LIMIT
            else (value[:_GUARDRAILS_CONTEXT_STRING_LIMIT] + "[TRUNCATED]")
        )
    if isinstance(value, bool | int | float) or value is None:
        return value
    if isinstance(value, list | tuple):
        return [
            *[_guardrails_context_value(item, depth + 1) for item in value[:20]],
            *([{"omitted": len(value) - 20}] if len(value) > 20 else []),
        ]
    if isinstance(value, dict):
        return {
            str(key)[:120]: _guardrails_context_value(item, depth + 1)
            for key, item in list(value.items())[:30]
        } | ({"_omitted_fields": len(value) - 30} if len(value) > 30 else {})
    return str(value)[:_GUARDRAILS_CONTEXT_STRING_LIMIT]


def _compact_executor_environment(value: Any) -> dict[str, Any] | None:
    """Keep only executor facts that are useful for guardrails decisions."""

    if not isinstance(value, dict):
        return None
    compact = {
        key: _guardrails_context_value(value.get(key))
        for key in _GUARDRAILS_EXECUTOR_ENVIRONMENT_KEYS
        if value.get(key) is not None
    }
    return compact or None


def _tool_parameters_summary(parameters: dict[str, Any]) -> dict[str, Any] | None:
    """Return a small guardrails-oriented summary of a tool JSON schema."""

    if not isinstance(parameters, dict):
        return None
    summary: dict[str, Any] = {}
    required = parameters.get("required")
    if isinstance(required, list):
        summary["required"] = [str(item)[:120] for item in required[:12] if isinstance(item, str)]

    properties = parameters.get("properties")
    if isinstance(properties, dict):
        compact_properties: dict[str, dict[str, str]] = {}
        for name, spec in list(properties.items())[:12]:
            if not isinstance(name, str) or not isinstance(spec, dict):
                continue
            entry: dict[str, str] = {}
            schema_type = spec.get("type")
            if isinstance(schema_type, str):
                entry["type"] = schema_type[:80]
            description = spec.get("description")
            if isinstance(description, str) and description.strip():
                entry["description"] = description.strip()[:240]
            if entry:
                compact_properties[name[:120]] = entry
        if compact_properties:
            summary["properties"] = compact_properties

    return summary or None


class ToolRouter:
    """Classify, evaluate, execute, and sanitize tool calls."""

    def __init__(
        self,
        guardrails: Any,
        non_bypassable_patterns: list[str] | None = None,
        llm: Any | None = None,
        memory: Any | None = None,
        credentials_provider: Any | None = None,
        tool_output_store: Any | None = None,
        image_generation_provider: Any | None = None,
        artifact_store: Any | None = None,
        session_factory: Any | None = None,
        notification_service: Any | None = None,
        pause_waiter: Any | None = None,
        event_bus: Any | None = None,
        task_queue: Any | None = None,
        mcp_oauth_service: Any | None = None,
        session_cache: Any | None = None,
    ) -> None:
        self.guardrails = guardrails
        self.llm = llm
        self.memory = memory
        self.credentials_provider = credentials_provider
        self.tool_output_store = tool_output_store
        self.image_generation_provider = image_generation_provider
        self.artifact_store = artifact_store
        self._session_factory = session_factory
        self.notification_service = notification_service
        self.pause_waiter = pause_waiter
        self.event_bus = event_bus
        self._task_queue = task_queue
        self._mcp_oauth_service = mcp_oauth_service
        self._session_cache = session_cache
        self.system_management: Any | None = None
        self._scheduler: Any | None = None
        self.non_bypassable_patterns = non_bypassable_patterns or []
        self._decision_cache_ttl_seconds = 15.0
        self._decision_cache: dict[tuple[str, str, str], tuple[float, PermissionDecision]] = {}
        self._program_execution_deadlines: dict[str, _ProgramExecutionDeadline] = {}

    def update_program_approval_status(
        self,
        program_id: str,
        status: str,
        approval_timeout_seconds: Any = None,
        sequence: int = 0,
    ) -> None:
        """Pause/resume the active-time budget for one live Python execution."""
        deadline = self._program_execution_deadlines.get(program_id)
        if deadline is not None:
            deadline.update(status, approval_timeout_seconds, sequence)

    async def _wait_for_program_execution(
        self,
        awaitable: Coroutine[Any, Any, Any],
        deadline: _ProgramExecutionDeadline,
    ) -> Any:
        execution = asyncio.create_task(awaitable)
        try:
            while True:
                if execution.done():
                    return await execution
                deadline.changed.clear()
                timeout = deadline.remaining_timeout()
                if timeout == 0:
                    if deadline.status == "awaiting_approval":
                        raise TimeoutError("Program approval deadline expired")
                    raise TimeoutError("Program execution exceeded its active-time deadline")
                status_change = asyncio.create_task(deadline.changed.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {execution, status_change},
                        timeout=timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not status_change.done():
                        status_change.cancel()
                    await asyncio.gather(status_change, return_exceptions=True)
                if execution in done:
                    return await execution
                if not done:
                    if deadline.status == "awaiting_approval":
                        raise TimeoutError("Program approval deadline expired")
                    raise TimeoutError("Program execution exceeded its active-time deadline")
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)

    @classmethod
    async def from_session_factory(
        cls,
        guardrails: Any,
        session_factory: async_sessionmaker[AsyncSession],
        llm: Any | None = None,
        memory: Any | None = None,
        credentials_provider: Any | None = None,
        tool_output_store: Any | None = None,
        image_generation_provider: Any | None = None,
        artifact_store: Any | None = None,
        notification_service: Any | None = None,
        pause_waiter: Any | None = None,
        event_bus: Any | None = None,
        task_queue: Any | None = None,
        mcp_oauth_service: Any | None = None,
        session_cache: Any | None = None,
    ) -> ToolRouter:
        """Create a router with cached non-bypassable patterns from settings."""

        async with session_factory() as session:
            patterns = await get_setting_value(session, "security.non_bypassable_tools", [])
        return cls(
            guardrails=guardrails,
            llm=llm,
            non_bypassable_patterns=_coerce_patterns(patterns),
            memory=memory,
            credentials_provider=credentials_provider,
            tool_output_store=tool_output_store,
            image_generation_provider=image_generation_provider,
            artifact_store=artifact_store,
            session_factory=session_factory,
            notification_service=notification_service,
            pause_waiter=pause_waiter,
            event_bus=event_bus,
            task_queue=task_queue,
            mcp_oauth_service=mcp_oauth_service,
            session_cache=session_cache,
        )

    def classify(self, tool_name: str, registry: ToolRegistry) -> ToolRoute:
        """Classify a tool call by route category."""

        # Name routes and the registry-checked management names are disjoint.
        route = controller_tool_route(tool_name)
        if route is not None:
            return route
        if is_agent_management_tool(tool_name):
            registered_tool = registry.get(tool_name)
            if registered_tool is not None and registered_tool.definition.source.type == "builtin":
                return ToolRoute.AGENT_MANAGEMENT
            return ToolRoute.UNKNOWN
        if is_mcp_management_tool(tool_name):
            registered_tool = registry.get(tool_name)
            if registered_tool is not None and registered_tool.definition.source.type == "builtin":
                return ToolRoute.MCP_MANAGEMENT
            return ToolRoute.UNKNOWN
        if tool_name in SYSTEM_MANAGEMENT_TOOLS:
            registered_tool = registry.get(tool_name)
            if registered_tool is not None and registered_tool.definition.source.type == "builtin":
                return ToolRoute.SYSTEM_MANAGEMENT
            return ToolRoute.UNKNOWN
        registered_tool = registry.get(tool_name)
        if registered_tool is None:
            return ToolRoute.UNKNOWN
        if registered_tool.definition.source.type == "intaris_mcp":
            return ToolRoute.INTARIS_MCP
        return ToolRoute.LOCAL

    async def evaluate_tool_call(
        self,
        tool_call: ToolCall,
        agent: AgentDefinition,
        session: SessionModel,
        registry: ToolRegistry,
        *,
        admission_attempt: int | None = None,
    ) -> PermissionDecision:
        """Resolve authorization, containing admission conflicts at this boundary.

        ``admission_attempt`` names the Intaris admission of an undeclared task
        call (``admission_call_id``); ``None`` evaluates without a logical call.
        """
        try:
            return await self._evaluate_tool_call(
                tool_call, agent, session, registry, admission_attempt=admission_attempt
            )
        except EvaluationConflict as conflict:
            return await self._conflict_decision(conflict, tool_call, agent, session, registry)

    async def _evaluate_guardrails(
        self,
        *,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        context: dict[str, Any],
        workflow_binding: WorkflowEvaluationBinding | None = None,
        process_binding: Any = None,
        logical_call_id: str | None = None,
    ) -> EvaluationResult:
        """Retry a transient admission race once with identical request inputs."""
        # Retry state lasts for this admission only. No execution side effects
        # occur here; cancellation remains owned by the calling turn.
        for attempt in range(2):
            try:
                return cast(
                    EvaluationResult,
                    await self.guardrails.evaluate(
                        session_id=session_id,
                        tool_name=tool_name,
                        arguments=arguments,
                        context=context,
                        **(
                            {"process_binding": process_binding}
                            if process_binding is not None
                            else {}
                        ),
                        **(
                            {"workflow_binding": workflow_binding}
                            if workflow_binding is not None
                            else {}
                        ),
                        **(
                            {"logical_call_id": logical_call_id}
                            if logical_call_id is not None
                            else {}
                        ),
                    ),
                )
            except IntarisDependencyError as exc:
                exc.admission_failure = True
                raise
            except EvaluationConflict as conflict:
                if attempt == 0 and conflict.code in {
                    "stale_admission",
                    "stale_task_context",
                    "expired_admission",
                }:
                    continue
                raise
        raise AssertionError("evaluation did not return")

    async def _conflict_decision(
        self,
        conflict: EvaluationConflict,
        tool_call: ToolCall,
        agent: AgentDefinition,
        session: SessionModel,
        registry: ToolRegistry,
    ) -> PermissionDecision:
        reason = f"Tool not executed: {conflict.message} ({conflict.code})."
        if conflict.code == "stale_approval":
            reason = (
                "The approval no longer matches this action or its authorization "
                "state (stale_approval). Please approve the current exact action again."
            )
            registered = registry.get(tool_call.name)
            if registered is not None:
                context = await self._evaluation_context(tool_call, registered.definition)
                context.pop("approval_call_id", None)
                context["minimum_outcome"] = (
                    "deny" if agent.capabilities.minimum_outcome == "deny" else "escalate"
                )
                try:
                    # This creates a new escalation, not a retry of the stale receipt.
                    evaluation = await self._evaluate_guardrails(
                        session_id=_guardrails_session_id(session),
                        tool_name=tool_call.name,
                        arguments=tool_call.arguments,
                        context=context,
                        workflow_binding=evaluation_binding(tool_call),
                    )
                except EvaluationConflict as fresh_conflict:
                    return PermissionDecision(
                        decision="deny",
                        reasoning=f"{reason} New admission failed ({fresh_conflict.code}).",
                        source="guardrails",
                        conflict_code=fresh_conflict.code,
                    )
                if evaluation.decision == "escalate":
                    return PermissionDecision(
                        decision="escalate",
                        reasoning=reason,
                        source="guardrails",
                        call_id=evaluation.call_id,
                        conflict_code=conflict.code,
                    )
        # All conflicts fail closed, including unknown codes and unexpected
        # approval of the fresh escalation request. Conflict decisions are not cached.
        return PermissionDecision(
            decision="deny",
            reasoning=reason,
            source="guardrails",
            conflict_code=conflict.code,
        )

    async def _evaluate_tool_call(
        self,
        tool_call: ToolCall,
        agent: AgentDefinition,
        session: SessionModel,
        registry: ToolRegistry,
        *,
        workflow_step: bool = False,
        admission_attempt: int | None = None,
    ) -> PermissionDecision:
        """Resolve whether a local tool call may execute.

        An undeclared task call presents ``admission_call_id`` as its Intaris
        logical call, so Intaris admits it once; it never uses the decision cache.
        A reserved replay (attempt > 0) takes the call's normal authorization path
        under its own identity.
        """

        workflow_step = workflow_step or isinstance(tool_call, DeclaredWorkflowCall)
        logical_call_id = (
            admission_call_id(tool_call.call_id, admission_attempt)
            if admission_attempt is not None
            else None
        )
        registered_tool = registry.get(tool_call.name)
        if registered_tool is None:
            return PermissionDecision(decision="deny", reasoning="Unknown tool", source="registry")
        evaluation_context = await self._evaluation_context(tool_call, registered_tool.definition)
        from cognis.providers.guardrails.process_scope import ProcessEvaluationBinding

        candidate = (tool_call.runtime_metadata or {}).get("_process_binding")
        process_binding = candidate if isinstance(candidate, ProcessEvaluationBinding) else None
        minimum_outcome = agent.capabilities.minimum_outcome
        if minimum_outcome is not None:
            evaluation_context["minimum_outcome"] = minimum_outcome
        plan_command = evaluation_context.get(
            "read_only_required"
        ) is True and is_plan_command_tool(registered_tool.definition)
        if evaluation_context.get("read_only_required") is True and violates_read_only_restriction(
            registered_tool.definition, tool_call.arguments
        ):
            return PermissionDecision(
                decision="deny",
                reasoning=(
                    "An explicit read-only restriction is active. "
                    "This tool call would make changes."
                ),
                source="chat_mode",
            )
        if plan_command and not agent.capabilities.guardrails_enabled:
            return PermissionDecision(
                decision="deny",
                reasoning=(
                    "This call requires contextual assessment of its effects, "
                    "but guardrails are disabled for this agent."
                ),
                source="chat_mode",
            )

        self_mutation = False
        if stable_tool_id(
            registered_tool.definition
        ) == "builtin:manage_agents" and is_plan_mutating_tool_call(
            registered_tool.definition, tool_call.arguments
        ):
            caller_id = current_agent_id.get() or agent.agent_id
            self_mutation = str(tool_call.arguments.get("agent_id") or "").strip() == caller_id
            if tool_call.arguments.get("action") in {"hooks_update", "hooks_delete"}:
                from cognis.core.hooks import hook_affects_agent

                if self._session_factory is None:
                    return PermissionDecision(
                        decision="deny",
                        source="guardrails",
                        reasoning="Hook mutation requires the management database.",
                    )
                async with self._session_factory() as db:
                    self_mutation = self_mutation or await hook_affects_agent(
                        db, str(tool_call.arguments.get("hook_id") or ""), caller_id
                    )
        if self_mutation:
            if (
                agent.permissions is not None
                and agent.permissions.resolve_permission(
                    tool_call.name, tool_id=stable_tool_id(registered_tool.definition)
                )
                is Permission.DENY
            ):
                return PermissionDecision(
                    decision="deny", reasoning="Tool denied by agent policy", source="agent"
                )
            if minimum_outcome != "deny":
                evaluation_context["minimum_outcome"] = "escalate"
            evaluation_context["approval_call_id"] = (tool_call.runtime_metadata or {}).get(
                "approval_call_id"
            )
            evaluation = await self._evaluate_guardrails(
                session_id=_guardrails_session_id(session),
                tool_name=tool_call.name,
                arguments=tool_call.arguments,
                context=evaluation_context,
                workflow_binding=evaluation_binding(tool_call),
                logical_call_id=logical_call_id,
            )
            return PermissionDecision(
                decision=evaluation.decision,
                reasoning=evaluation.reasoning,
                source="guardrails",
                risk=evaluation.risk,
                path=evaluation.path,
                latency_ms=evaluation.latency_ms,
                call_id=evaluation.call_id,
            )

        # When guardrails are disabled for this agent, auto-approve all tools
        # (including non-bypassable ones — guardrails=none means no guardrails).
        capabilities = getattr(agent, "capabilities", None)
        if not workflow_step and capabilities is not None and not capabilities.guardrails_enabled:
            return PermissionDecision(
                decision="approve",
                reasoning="Guardrails disabled for this agent (capability-disabled).",
                source="capability-disabled",
            )

        if (
            (workflow_step or plan_command)
            and agent.permissions is not None
            and agent.permissions.resolve_permission(
                tool_call.name, tool_id=stable_tool_id(registered_tool.definition)
            )
            is Permission.DENY
        ):
            return PermissionDecision(
                decision="deny", reasoning="Tool denied by agent policy", source="agent"
            )
        # Explicit read-only commands require assessment rather than borrowing
        # allow rules or cached approvals.
        if (
            workflow_step
            or plan_command
            or process_binding is not None
            or self._is_non_bypassable(
                registered_tool.definition.name, registered_tool.definition.non_bypassable
            )
        ):
            evaluation = await self._evaluate_guardrails(
                session_id=_guardrails_session_id(session),
                tool_name=tool_call.name,
                arguments=tool_call.arguments,
                context=evaluation_context,
                workflow_binding=evaluation_binding(tool_call),
                process_binding=process_binding,
                logical_call_id=logical_call_id,
            )
            return PermissionDecision(
                decision=evaluation.decision,
                reasoning=evaluation.reasoning,
                source="guardrails",
                risk=evaluation.risk,
                path=evaluation.path,
                latency_ms=evaluation.latency_ms,
                call_id=evaluation.call_id,
                session_status=getattr(evaluation, "session_status", None),
                status_reason=getattr(evaluation, "status_reason", None),
                process_scope_digest=getattr(evaluation, "process_scope_digest", None),
            )

        permission = Permission.EVALUATE
        if agent.permissions is not None:
            permission = agent.permissions.resolve_permission(
                tool_call.name,
                tool_id=stable_tool_id(registered_tool.definition),
            )
        if permission is Permission.DENY:
            return PermissionDecision(
                decision="deny", reasoning="Tool denied by agent policy", source="agent"
            )
        if permission is Permission.ALLOW:
            return PermissionDecision(decision="approve", source="agent")

        # An identified call is admitted once, so a re-entry must reach Intaris:
        # it neither borrows nor lends a cached approval.
        cached = (
            self._get_cached_decision(
                _decision_cache_scope(session.session_id, tool_call),
                tool_call.name,
                tool_call.arguments,
                registered_tool.definition.read_only,
                context=evaluation_context,
            )
            if logical_call_id is None
            else None
        )
        if cached is not None:
            TOOL_DECISION_CACHE_HITS.labels(decision=cached.decision).inc()
            return cached

        evaluation = await self._evaluate_guardrails(
            session_id=_guardrails_session_id(session),
            tool_name=tool_call.name,
            arguments=tool_call.arguments,
            context=evaluation_context,
            logical_call_id=logical_call_id,
        )
        decision_result = PermissionDecision(
            decision=evaluation.decision,
            reasoning=evaluation.reasoning,
            source="guardrails",
            risk=evaluation.risk,
            path=evaluation.path,
            latency_ms=evaluation.latency_ms,
            call_id=evaluation.call_id,
            session_status=getattr(evaluation, "session_status", None),
            status_reason=getattr(evaluation, "status_reason", None),
        )
        if logical_call_id is None:
            self._cache_decision(
                _decision_cache_scope(session.session_id, tool_call),
                tool_call.name,
                tool_call.arguments,
                registered_tool.definition.read_only,
                decision_result,
                context=evaluation_context,
            )
        return decision_result

    async def _evaluation_context(
        self,
        tool_call: ToolCall,
        tool_definition: ToolDefinition | None = None,
    ) -> dict[str, Any]:
        """Build non-content runtime context for Intaris tool evaluation."""

        runtime = tool_call.runtime_metadata or {}
        context: dict[str, Any] = {}
        context["tool_call_id"] = tool_call.call_id
        for key in _GUARDRAILS_RUNTIME_CONTEXT_KEYS:
            value = runtime.get(key)
            if value is not None:
                context[key] = _guardrails_context_value(value)
        executor_env = _compact_executor_environment(runtime.get("executor_environment"))
        if executor_env is not None:
            context["executor_environment"] = executor_env
        runtime_access = current_runtime_access_context.get()
        if runtime_access and runtime_access.interaction_mode:
            context["interaction_mode"] = _guardrails_context_value(runtime_access.interaction_mode)
        executor_env = context.get("executor_environment")
        if isinstance(executor_env, dict) and not executor_env.get("home"):
            inferred_home = executor_home_from_workspace_root(context.get("workspace_root"))
            if inferred_home:
                context["executor_environment"] = {**executor_env, "home": inferred_home}
        if tool_definition is not None:
            source = getattr(tool_definition, "source", None)
            classification = {
                key: value
                for key, value in {
                    "status": getattr(tool_definition, "classification_status", None),
                    "source": getattr(tool_definition, "classification_source", None),
                    "confidence": getattr(tool_definition, "classification_confidence", None),
                }.items()
                if value is not None
            }
            tool_context = {
                "id": stable_tool_id(tool_definition),
                "name": getattr(tool_definition, "name", tool_call.name),
                "description": getattr(tool_definition, "description", None),
                "read_only": getattr(tool_definition, "read_only", None),
                "capabilities": [
                    str(capability) for capability in tool_capabilities(tool_definition)
                ],
                "category": getattr(tool_definition, "category", None),
                "profile_group": getattr(tool_definition, "profile_group", None),
                "risk_level": getattr(tool_definition, "risk_level", None),
                "non_bypassable": getattr(tool_definition, "non_bypassable", None),
                "classification": classification or None,
                "parameters_summary": _tool_parameters_summary(
                    getattr(tool_definition, "parameters", {})
                ),
                "source": {
                    key: value
                    for key, value in {
                        "type": getattr(source, "type", None),
                        "server_name": getattr(source, "server_name", None),
                        "raw_tool_name": getattr(source, "raw_tool_name", None),
                    }.items()
                    if value is not None
                }
                if source is not None
                else None,
            }
            program_recipe = skill_program_recipe(tool_definition)
            if program_recipe is not None and program_recipe.program is not None:
                # A program tool's own declarations: what its code may reach.
                program = program_recipe.program
                tool_context["program"] = {
                    "side_effects": program.side_effects,
                    "nested_tools": [
                        item if isinstance(item, str) else f"mcp:{item.server}:{item.mcp_tool}"
                        for item in program.tools
                    ],
                    "network": program.network,
                    "credentials": [item.id for item in program.credentials],
                    "dependencies": program.dependencies,
                }
            context["tool"] = {
                k: _guardrails_context_value(v) for k, v in tool_context.items() if v is not None
            }
            from cognis.core.guardrails_context import operation_context

            context["tool"].update(
                {
                    key: _guardrails_context_value(value)
                    for key, value in operation_context(
                        tool_definition, tool_call.arguments
                    ).items()
                }
            )
        # This envelope describes this call. Skills and prior outcomes have
        # separate intention/event owners; replaying them can exceed 8 KB.
        if tool_call.name == "bash":
            description = tool_call.arguments.get("description")
            if isinstance(description, str) and description.strip():
                context["intent"] = {
                    "description": _guardrails_context_value(description.strip()),
                    "source": "bash.description",
                }
        skill_context = await self._skill_evaluation_context(tool_call)
        if skill_context:
            context["skill"] = skill_context
        return context

    async def _skill_evaluation_context(self, tool_call: ToolCall) -> dict[str, Any] | None:
        if tool_call.name != "skill_load":
            return None
        skill_id = tool_call.arguments.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id:
            return None
        try:
            from cognis.store.queries import get_skill_scoped

            if self._session_factory is None:
                return {"skill_id": skill_id}
            async with self._session_factory() as db:
                skill = await get_skill_scoped(db, skill_id, owner_email=None)
        except Exception:
            logger.debug("Failed to resolve skill metadata for evaluation", exc_info=True)
            return {"skill_id": skill_id}
        if skill is None:
            return {"skill_id": skill_id}
        return {
            key: value
            for key, value in {
                "skill_id": getattr(skill, "skill_id", skill_id),
                "name": getattr(skill, "name", None),
                "description": getattr(skill, "description", None),
                "tags": getattr(skill, "tags", None),
            }.items()
            if value is not None
        }

    def _get_cached_decision(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        read_only: bool,
        *,
        context: dict[str, Any] | None = None,
    ) -> PermissionDecision | None:
        if not read_only or (context or {}).get("approval_call_id"):
            return None
        self._purge_stale_decision_cache()
        entry = self._decision_cache.get(
            self._decision_cache_key(
                session_id,
                tool_name,
                arguments,
                read_only=read_only,
                context=context,
            )
        )
        if entry is None:
            return None
        expires_at, decision = entry
        if expires_at <= monotonic():
            return None
        return PermissionDecision(
            decision=decision.decision,
            reasoning=decision.reasoning,
            source="guardrails_cache",
            risk=decision.risk,
            path=decision.path,
            latency_ms=0,
            call_id=None,
        )

    def _cache_decision(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        read_only: bool,
        decision: PermissionDecision,
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        # A human receipt authorizes an exact action, not the read-tool bucket.
        if (
            not read_only
            or decision.decision != "approve"
            or (context or {}).get("approval_call_id")
        ):
            return
        self._decision_cache[
            self._decision_cache_key(
                session_id,
                tool_name,
                arguments,
                read_only=read_only,
                context=context,
            )
        ] = (
            monotonic() + self._decision_cache_ttl_seconds,
            decision,
        )

    def _purge_stale_decision_cache(self) -> None:
        now = monotonic()
        stale_keys = [
            key
            for key, (expires_at, _decision) in self._decision_cache.items()
            if expires_at <= now
        ]
        for key in stale_keys:
            self._decision_cache.pop(key, None)

    @staticmethod
    def _decision_cache_key(
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        read_only: bool = False,
        context: dict[str, Any] | None = None,
    ) -> tuple[str, str, str]:
        # Read-only tool decisions are independent of arguments — Intaris
        # classifies a read regardless of the file path. Bucketing by tool
        # name lets a session's first read warm the cache for every
        # subsequent read of the same tool. Non-read-only callers retain
        # the per-argument key so write/destructive paths cannot share
        # cached approvals across distinct payloads.
        if read_only:
            payload = json.dumps(
                {
                    "executor_environment": (context or {}).get("executor_environment"),
                    "chat_mode": (context or {}).get("chat_mode"),
                    "chat_mode_source": (context or {}).get("chat_mode_source"),
                    "read_only_required": (context or {}).get("read_only_required"),
                    "working_directory": (context or {}).get("working_directory"),
                    "workspace_root": (context or {}).get("workspace_root"),
                },
                sort_keys=True,
                default=str,
                separators=(",", ":"),
            )
            digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]  # noqa: S324
            return session_id, tool_name, digest
        payload = json.dumps(arguments, sort_keys=True, default=str, separators=(",", ":"))
        digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]  # noqa: S324
        return session_id, tool_name, digest

    _feedback_agents: FeedbackAgents | None = None
    _comment_sharing: PublicFeedback | None = None
    _content_tools: ContentTools | None = None
    _rich_actions: RichActions | None = None

    def configure_content_tools(self, tools: ContentTools) -> None:
        """Bind the Trash and storage services behind the content lifecycle tools."""
        if self._content_tools is not None:
            raise RuntimeError("Content tools already configured")
        self._content_tools = tools

    def configure_rich_actions(self, actions: RichActions) -> None:
        """Bind the action admission behind deliverable_action_run/get."""
        if self._rich_actions is not None:
            raise RuntimeError("Rich actions already configured")
        self._rich_actions = actions

    def configure_feedback_tools(
        self, agents: FeedbackAgents, *, sharing: PublicFeedback | None = None
    ) -> None:
        """Bind the document-write policy before accepting tool execution."""
        if self._feedback_agents is not None:
            raise RuntimeError("Feedback tools already configured")
        self._feedback_agents = agents
        self._comment_sharing = sharing

    async def _prepare_feedback_document_write(
        self,
        tool_call: ToolCall,
        session: SessionModel,
        definition: ToolDefinition | None,
        turn_id: str | None,
        transaction_fence: DocumentWriteFence | None = None,
    ) -> ArtifactWriteParticipant | None:
        """Bind native document writes to this execution, never remote tool names."""
        if definition is None:
            return None
        owns_write = (
            definition.source.type == "builtin" and definition.name == "artifact_write"
        ) or (definition.source.type == "executor" and definition.name == "artifact_publish")
        if not owns_write:
            return None
        draft_ref = str(tool_call.arguments.get("supersedes") or "")
        private_edit = tool_call.arguments.get("draft") or (
            draft_ref.startswith("drf_") and not tool_call.arguments.get("publish")
        )
        feedback_write = None
        if self._feedback_agents is not None and not private_edit:
            scope = await self._feedback_agents.scope(session.session_id, turn_id)
            supersedes = tool_call.arguments.get("supersedes")
            if draft_ref.startswith("drf_"):
                if self._session_factory is None:
                    raise ValueError("Draft storage is unavailable.")
                from cognis.core.artifact_revisions import ContentActor
                from cognis.core.content_refs import get_private_draft_ref
                from cognis.core.document_drafts import publication_anchor

                async with self._session_factory() as db:
                    from sqlalchemy import select

                    from cognis.store.models import ArtifactRecordRow

                    replay = await db.scalar(
                        select(ArtifactRecordRow).where(
                            ArtifactRecordRow.source_anchor == publication_anchor(draft_ref),
                            ArtifactRecordRow.author_email == session.user_email,
                            ArtifactRecordRow.author_agent_id == session.agent_id,
                            ArtifactRecordRow.conversation_id == session.conversation_id,
                        )
                    )
                    if replay is not None:
                        return transaction_fence and (
                            lambda db, _ref, _fresh: transaction_fence(db)
                        )
                    draft = await get_private_draft_ref(
                        db,
                        draft_ref,
                        ContentActor(
                            session.user_email,
                            session.agent_id,
                            session.conversation_id,
                            session.session_id,
                        ),
                    )
                    supersedes = draft.base_revision_id
            await self._feedback_agents.before_write(
                scope, supersedes if isinstance(supersedes, str) else None
            )
            feedback_write = await prepare_result_write(self._feedback_agents, scope)
        if transaction_fence is None:
            return feedback_write

        async def bind(db: AsyncSession, content_ref: str, created: bool) -> None:
            await transaction_fence(db)
            if feedback_write is not None:
                await feedback_write(db, content_ref, created)

        return bind

    async def execute(
        self,
        tool_call: ToolCall,
        session: SessionModel,
        agent: AgentDefinition,
        registry: ToolRegistry,
        executor: Any,
        output_chunk_callback: ToolOutputChunkCallback | None = None,
        before_executor_send: Callable[[str, str | None], Coroutine[Any, Any, None]] | None = None,
        after_executor_send: Callable[[str, str | None], Coroutine[Any, Any, None]] | None = None,
        workflow_step_scope: WorkflowStepScope | None = None,
        workflow_executor_id: str | None = None,
        admission_attempt: int = 0,
        task_admission: bool = False,
        turn_id: str | None = None,
        transaction_fence: DocumentWriteFence | None = None,
        program_policy: Callable[[Any], Awaitable[bool]] | None = None,
        orchestration_handler: Callable[[ToolCall], Awaitable[ToolResult]] | None = None,
        tool_scope: ToolScope | None = None,
    ) -> ToolResult:
        """Execute a tool call using the appropriate route.

        ``orchestration_handler`` runs an authorized orchestration call that a
        Python program made; the agent loop owns those session operations.
        ``admission_attempt`` names the Intaris admission of a declared workflow
        call, or of an undeclared ``task_admission`` call (a task run step);
        only a reconciled replay reserves a non-zero attempt.
        ``tool_scope`` is the turn's hard step-profile limit: a call outside it
        is rejected here, before evidence collection, Intaris or any route.
        """

        cid = tool_call.call_id
        # A declaration carries the identity of a declared call.
        undeclared_attempt = (
            admission_attempt if task_admission and workflow_step_scope is None else None
        )
        route = self.classify(tool_call.name, registry)
        registered_tool = registry.get(tool_call.name)
        if tool_scope is not None and not tool_scope.admits_call(tool_call.name, registry):
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
            logger.info(
                "tool call rejected by hard step profile",
                extra={
                    "extra_data": {
                        "call_id": cid,
                        "tool_name": tool_call.name,
                        "step_profile_id": tool_scope.profile.profile_id,
                        "profile_level": tool_scope.profile.level,
                    }
                },
            )
            return ToolResult(
                call_id=cid,
                output=tool_scope.rejection_payload(tool_call.name),
                is_error=True,
                metadata={"code": TOOL_NOT_IN_PROFILE, "execution_state": "not_dispatched"},
            )
        if (
            tool_call.name in PROGRAM_RUNTIME_TOOL_NAMES
            and registered_tool is not None
            and (program_policy is None or not await program_policy(executor))
        ):
            return ToolResult(
                call_id=cid,
                output="Program runtime is disabled for the selected executor.",
                is_error=True,
                metadata={"code": "program_runtime_disabled"},
            )
        try:
            feedback_write = await self._prepare_feedback_document_write(
                tool_call,
                session,
                registered_tool.definition if registered_tool else None,
                turn_id,
                transaction_fence,
            )
        except FeedbackError as exc:
            return ToolResult(
                call_id=cid,
                is_error=True,
                output=json.dumps({"code": exc.code, "message": str(exc)}),
            )
        # Resolve before every admission path, including workflow and approval
        # retries. Never accept a model-supplied snapshot for this dispatch.
        runtime = dict(tool_call.runtime_metadata or {})
        runtime.pop("shell_target", None)
        runtime.pop("executed_scripts", None)
        runtime.pop("_process_binding", None)
        runtime.pop("_program_evaluation", None)
        runtime.pop("mcp_binding_revision", None)
        program_caller = runtime.pop("_program_caller", None)
        if (
            registered_tool is not None
            and registered_tool.definition.source.type == "executor"
            and registered_tool.definition.name == "bash"
            and tool_call.name == "bash"
        ):
            from cognis.core.executed_script_evidence import executed_script_evidence

            # Resolved on the selected executor for this dispatch only. A
            # model-supplied value was discarded above; a failed read is
            # unknown, never permission.
            scripts = await executed_script_evidence(
                executor,
                command=tool_call.arguments.get("command"),
                user_id=session.user_email,
                session_id=_guardrails_session_id(session),
            )
            if scripts is not None:
                runtime["executed_scripts"] = scripts
        if (
            registered_tool is not None
            and registered_tool.definition.source.type == "executor"
            and registered_tool.definition.name == "bash_kill"
            and tool_call.name == "bash_kill"
        ):
            from cognis.core.shell_target_evidence import shell_target_evidence

            runtime["shell_target"] = await shell_target_evidence(
                executor,
                shell_id=tool_call.arguments.get("shell_id"),
                user_id=session.user_email,
                session_id=_guardrails_session_id(session),
                conversation_id=session.conversation_id,
            )
        process_binding = None
        if (
            registered_tool is not None
            and registered_tool.definition.source.type == "executor"
            and tool_call.name in {"bash", "bash_kill"}
            and registered_tool.definition.name == tool_call.name
        ):
            from cognis.core.task_execution import current_task_execution_fence
            from cognis.providers.guardrails.process_scope import build_binding

            fence = current_task_execution_fence()
            execution_scope = (
                f"task:{fence.claim.task_id}:attempt:{fence.claim.attempt_number}"
                if fence is not None
                else f"conversation:{session.conversation_id}"
            )
            selected_executor = getattr(executor, "executor_id", None)
            if isinstance(selected_executor, str):
                process_binding = build_binding(
                    user_email=session.user_email,
                    agent_id=agent.agent_id,
                    session_id=_guardrails_session_id(session),
                    conversation_id=session.conversation_id or "",
                    execution_scope=execution_scope,
                    logical_call_id=tool_call.call_id,
                    executor_id=selected_executor,
                    tool=tool_call.name,
                    arguments=tool_call.arguments,
                    target=runtime.get("shell_target"),
                )
                if process_binding is not None:
                    runtime["_process_binding"] = process_binding
        tool_call = tool_call.model_copy(update={"runtime_metadata": runtime})
        tool_id = (
            stable_tool_id(registered_tool.definition) if registered_tool is not None else None
        )
        logger.debug(
            "Tool route selected",
            extra={
                "extra_data": {
                    "call_id": cid,
                    "tool_name": tool_call.name,
                    "tool_id": tool_id,
                    "route": str(route),
                    "source_type": (
                        registered_tool.definition.source.type
                        if registered_tool is not None
                        else None
                    ),
                }
            },
        )
        TOOL_ROUTE_DECISIONS.labels(route=str(route)).inc()
        plan_denial = self._plan_mode_denial_result(tool_call, registry)
        if plan_denial is not None:
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
            return plan_denial
        if route is ToolRoute.UNKNOWN:
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="unknown").inc()
            return self._sanitize_result(
                tool_call.name,
                ToolResult(output="Unknown tool.", is_error=True),
                50_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        workflow_decision: PermissionDecision | None = None
        program_decision: PermissionDecision | None = None
        program_evaluation: dict[str, Any] | None = None
        prepared_workflow_call: ToolCall | None = None
        # Keep policy arguments separate; approved executor preparation must still
        # resolve references from the original tool call.
        guardrails_tool_call = tool_call
        if workflow_step_scope is not None:
            # Scope lasts for this dispatch only. Declare after the same projection
            # used by evaluation, before any route can perform external effects.
            prepared_workflow_call = (
                await self._prepare_guardrails_tool_call(tool_call, session, agent)
                if route is ToolRoute.LOCAL
                else tool_call
            )
            try:
                declaration = workflow_step_scope.declaration(
                    session_id=_guardrails_session_id(session),
                    call_id=tool_call.call_id,
                    tool=prepared_workflow_call.name,
                    args=prepared_workflow_call.arguments,
                    # Without an executor connection the controller executes the call.
                    executor_id=workflow_executor_id
                    or getattr(executor, "executor_id", None)
                    or "controller",
                    admission_attempt=admission_attempt,
                )
                try:
                    await self.guardrails.declare_workflow_step(
                        declaration, user_email=session.user_email, agent_id=agent.agent_id
                    )
                except IntarisDependencyError as exc:
                    exc.admission_failure = True
                    raise
                except WorkflowStepDeclarationError as exc:
                    if exc.code == "workflow_step_conflict":
                        raise
                    # Compatibility with Intaris releases that cannot accept
                    # declarations (removable once every deployment supports
                    # them): evaluating undeclared only forfeits the
                    # configured-scope grant and can never widen authority.
                    logger.warning(
                        "workflow step declaration unavailable; evaluating undeclared",
                        extra={"extra_data": {"code": exc.code, "tool": tool_call.name}},
                    )
                else:
                    prepared_workflow_call = DeclaredWorkflowCall(
                        **prepared_workflow_call.model_dump(),
                        workflow_binding=WorkflowEvaluationBinding(
                            declaration=declaration,
                            user_email=session.user_email,
                            agent_id=agent.agent_id,
                        ),
                    )
                try:
                    workflow_decision = await self._evaluate_tool_call(
                        prepared_workflow_call, agent, session, registry, workflow_step=True
                    )
                except EvaluationConflict as conflict:
                    workflow_decision = await self._conflict_decision(
                        conflict, prepared_workflow_call, agent, session, registry
                    )
            except WorkflowStepDeclarationError as exc:
                return ToolResult(
                    output=str(exc),
                    is_error=True,
                    metadata={"code": exc.code, "execution_state": "not_dispatched"},
                )
            if workflow_decision.decision != "approve":
                return ToolResult(
                    output=workflow_decision.reasoning or "Workflow step requires approval.",
                    is_error=True,
                    metadata={
                        "evaluation": {
                            "decision": workflow_decision.decision,
                            "call_id": workflow_decision.call_id,
                            "source": workflow_decision.source,
                            "reasoning": workflow_decision.reasoning,
                            "conflict_code": workflow_decision.conflict_code,
                            "risk": workflow_decision.risk,
                            "path": workflow_decision.path,
                            "latency_ms": workflow_decision.latency_ms,
                            "session_status": workflow_decision.session_status,
                            "status_reason": workflow_decision.status_reason,
                        }
                    },
                )
        if prepared_workflow_call is not None:
            guardrails_tool_call = prepared_workflow_call
        elif route is ToolRoute.LOCAL:
            try:
                guardrails_tool_call = await self._prepare_guardrails_tool_call(
                    tool_call, session, agent
                )
            except CredentialAccessError as exc:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="failure").inc()
                return self._sanitize_result(
                    tool_call.name,
                    self._credential_error_result(exc),
                    _tool_max_size(registry, tool_call.name),
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            except ValueError as exc:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="failure").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(output=str(exc), is_error=True),
                    _tool_max_size(registry, tool_call.name),
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
        # Program children, and controller orchestration reads the caller runs
        # directly (deterministic steps, prechecks), are evaluated here; an
        # approved step declaration already counts.
        if isinstance(program_caller, dict) or (
            route is ToolRoute.ORCHESTRATION and orchestration_handler is not None
        ):
            program_decision = workflow_decision or await self.evaluate_tool_call(
                guardrails_tool_call,
                agent,
                session,
                registry,
                admission_attempt=undeclared_attempt,
            )
            program_evaluation = {
                "decision": program_decision.decision,
                "conflict_code": program_decision.conflict_code,
                "reasoning": program_decision.reasoning,
                "source": program_decision.source,
                "risk": program_decision.risk,
                "path": program_decision.path,
                "latency_ms": program_decision.latency_ms,
                "call_id": program_decision.call_id,
                "session_status": program_decision.session_status,
                "status_reason": program_decision.status_reason,
            }
            if program_decision.decision != "approve":
                outcome = "denied" if program_decision.decision == "deny" else "escalated"
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=program_decision.reasoning
                        or (
                            "Tool execution denied."
                            if program_decision.decision == "deny"
                            else "Tool requires user approval."
                        ),
                        is_error=True,
                        metadata={"evaluation": program_evaluation},
                    ),
                    _tool_max_size(registry, tool_call.name),
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
        if route is ToolRoute.ORCHESTRATION:
            if orchestration_handler is not None and program_evaluation is not None:
                result = await orchestration_handler(tool_call)
                result = result.model_copy(
                    update={
                        "metadata": {**(result.metadata or {}), "evaluation": program_evaluation}
                    }
                )
            else:
                result, _child = await handle_delegate_tool_call(tool_call)
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="success").inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                50_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.MEMORY:
            capabilities = getattr(agent, "capabilities", None)
            policy_enabled = tool_call.runtime_metadata.get("memory_policy_enabled")
            if capabilities is not None and not capabilities.memory_enabled:
                result = ToolResult(
                    output="Memory backend is disabled for this agent.",
                    is_error=True,
                )
            elif policy_enabled is not True:
                result = ToolResult(
                    output="Memory tools are disabled by the effective turn policy.",
                    is_error=True,
                )
            elif self.memory is None:
                result = ToolResult(output="Memory provider not available.", is_error=True)
            else:
                result = await handle_memory_tool(
                    tool_name=tool_call.name,
                    arguments=dict(tool_call.arguments),
                    memory_provider=self.memory,
                    agent_id=agent.agent_id if agent else None,
                    user_email=current_user_email.get() or session.user_email,
                    aliases=(
                        self._session_cache.get_memory_aliases(session.session_id)
                        or MemoryAliasState()
                        if self._session_cache is not None
                        else None
                    ),
                )
            if program_evaluation is not None:
                result = result.model_copy(
                    update={
                        "metadata": {
                            **(result.metadata or {}),
                            "evaluation": program_evaluation,
                        }
                    }
                )
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                50_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.TOOL_OUTPUT:
            registered_tool = registry.get(tool_call.name)
            validation_error = validate_tool_arguments(
                tool_call.name,
                tool_call.arguments,
                schema=tool_input_schema(registered_tool.definition) if registered_tool else None,
            )
            if validation_error is not None:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            current_session = self._current_session_tool_events(session, tool_call)
            if (
                self.tool_output_store is None
                and current_session is None
                and not (
                    tool_call.name == "read_tool_output" and "reference" in tool_call.arguments
                )
            ):
                result = ToolResult(output="Tool output store not available.", is_error=True)
            else:
                result = await handle_tool_output_tool(
                    tool_name=tool_call.name,
                    arguments=dict(tool_call.arguments),
                    store=self.tool_output_store,
                    session_factory=self._session_factory,
                    intaris=self.guardrails,
                    user_email=current_user_email.get() or session.user_email,
                    current_session=current_session,
                    conversation_id=session.conversation_id,
                )
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                50_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        intaris_decided = False
        if route is ToolRoute.ARTIFACT and artifact_call_evaluated(
            tool_call.name, tool_call.arguments
        ):
            # Trash, restore and lifecycle rule writes change what people keep:
            # Intaris decides first.
            registered_tool = registry.get(tool_call.name)
            validation_error = validate_tool_arguments(
                tool_call.name,
                tool_call.arguments,
                schema=tool_input_schema(registered_tool.definition) if registered_tool else None,
            )
            if validation_error is not None:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            decision = (
                workflow_decision
                or program_decision
                or await self.evaluate_tool_call(
                    tool_call, agent, session, registry, admission_attempt=undeclared_attempt
                )
            )
            if decision.decision in {"deny", "escalate"}:
                outcome = "denied" if decision.decision == "deny" else "escalated"
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=decision.reasoning or "This change requires approval.",
                        is_error=True,
                        metadata={"evaluation": _evaluation_metadata(decision)},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            # An agent without guardrails is approved without Intaris
            # (capability-disabled); instance-wide rule writes refuse that
            # (lifecycle_rule_tool). The flag is set here, never from the call.
            intaris_decided = decision.source == "guardrails"
        if route is ToolRoute.ARTIFACT:
            artifact_runtime_metadata = dict(tool_call.runtime_metadata)
            artifact_runtime_metadata["conversation_id"] = session.conversation_id
            artifact_runtime_metadata["agent_id"] = session.agent_id
            artifact_runtime_metadata["session_id"] = session.session_id
            # Lifecycle rule writes need a preview of the same draft in this turn.
            artifact_runtime_metadata["turn_id"] = turn_id
            artifact_runtime_metadata["intaris_decided"] = intaris_decided
            if self.tool_output_store is not None:
                artifact_runtime_metadata["tool_output_store"] = self.tool_output_store
            result = await handle_artifact_tool(
                tool_name=tool_call.name,
                arguments=dict(tool_call.arguments),
                comment_sharing=self._comment_sharing,
                comment_actor_email=current_user_email.get() or session.user_email,
                content_tools=self._content_tools,
                rich_actions=self._rich_actions,
                write_participant=feedback_write,
                source_tool_call_id=cid,
                llm=self.llm,
                artifact_store=self.artifact_store,
                session_factory=self._session_factory,
                user_email=current_user_email.get() or session.user_email,
                current_model=(
                    str(artifact_runtime_metadata.get("resolved_model"))
                    if isinstance(artifact_runtime_metadata.get("resolved_model"), str)
                    else None
                ),
                current_provider_id=(
                    str(artifact_runtime_metadata.get("resolved_provider_id"))
                    if isinstance(artifact_runtime_metadata.get("resolved_provider_id"), str)
                    else None
                ),
                runtime_metadata=artifact_runtime_metadata,
            )
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                100_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.SPEECH:
            from cognis.core.artifact_revisions import ContentActor
            from cognis.core.speech import SpeechService
            from cognis.tools.builtin.speech import handle_speech_tool

            result = await handle_speech_tool(
                tool_call.name,
                dict(tool_call.arguments),
                service=SpeechService(
                    session_factory=self._session_factory,
                    artifacts=self.artifact_store,
                    llm=self.llm,
                ),
                actor=ContentActor(
                    session.user_email,
                    session.agent_id,
                    session.conversation_id,
                    session.session_id,
                ),
            )
            return self._sanitize_result(
                tool_call.name,
                result,
                100_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.VIDEO:
            from cognis.core.video import VideoService
            from cognis.tools.builtin.video import handle_video_tool

            result = await handle_video_tool(
                tool_call.name,
                dict(tool_call.arguments),
                service=VideoService(
                    session_factory=self._session_factory,
                    artifacts=self.artifact_store,
                    llm=self.llm,
                ),
                owner=session.user_email,
                conversation_id=session.conversation_id,
            )
            return self._sanitize_result(
                tool_call.name,
                result,
                100_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.IMAGE:
            if self.image_generation_provider is None:
                result = ToolResult(
                    output="Image generation not available. No image generation model configured.",
                    is_error=True,
                )
            else:
                image_runtime_metadata = dict(tool_call.runtime_metadata)
                image_runtime_metadata.update(
                    conversation_id=session.conversation_id,
                    agent_id=session.agent_id,
                    session_id=session.session_id,
                )
                if self.tool_output_store is not None:
                    image_runtime_metadata["tool_output_store"] = self.tool_output_store
                result = await handle_image_tool(
                    tool_name=tool_call.name,
                    arguments=dict(tool_call.arguments),
                    image_generation_provider=self.image_generation_provider,
                    artifact_store=self.artifact_store,
                    session_factory=self._session_factory,
                    user_email=session.user_email,
                    runtime_metadata=image_runtime_metadata,
                )
                if result.attachments:
                    result = result.model_copy(
                        update={
                            "output": self._enrich_attachment_output(
                                result.output,
                                result.attachments,
                            )
                        }
                    )
            outcome = "success" if not result.is_error else "failure"
            IMAGE_GENERATION_TOTAL.labels(
                model=tool_call.arguments.get("model", "default"),
                status=outcome,
            ).inc()
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                100_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.AGENT_MANAGEMENT:
            agent_tools = agent.tools if isinstance(agent.tools, dict) else {}
            opt_in_tools = agent_tools.get("opt_in_builtin_tools")
            if not isinstance(opt_in_tools, list) or tool_call.name not in opt_in_tools:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output="Agent management is not explicitly enabled for this agent.",
                        is_error=True,
                        metadata={"code": "agent_management_not_enabled"},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            registered_tool = registry.get(tool_call.name)
            validation_error = validate_tool_arguments(
                tool_call.name,
                tool_call.arguments,
                schema=tool_input_schema(registered_tool.definition) if registered_tool else None,
            )
            if validation_error is not None:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            decision = (
                workflow_decision
                or program_decision
                or await self.evaluate_tool_call(
                    tool_call, agent, session, registry, admission_attempt=undeclared_attempt
                )
            )
            eval_meta = {
                "decision": decision.decision,
                "conflict_code": decision.conflict_code,
                "reasoning": decision.reasoning,
                "source": decision.source,
                "risk": decision.risk,
                "path": decision.path,
                "latency_ms": decision.latency_ms,
                "call_id": decision.call_id,
            }
            if decision.decision in {"deny", "escalate"}:
                outcome = "denied" if decision.decision == "deny" else "escalated"
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=decision.reasoning or "Agent management requires explicit approval.",
                        is_error=True,
                        metadata={"evaluation": eval_meta},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            from cognis.core.agent_management import AgentManagementDependencies

            if self._session_factory is None:
                result = ToolResult(output="Agent management not available.", is_error=True)
            else:
                actor_email = current_user_email.get() or session.user_email
                current_id = current_agent_id.get() or agent.agent_id
                deps = AgentManagementDependencies(
                    session_factory=self._session_factory,
                    memory=self.memory,
                    event_bus=getattr(self, "event_bus", None),
                    artifact_store=self.artifact_store,
                    image_generation_provider=self.image_generation_provider,
                    llm=self.llm,
                    task_queue=getattr(self, "_task_queue", None),
                    guardrails=self.guardrails,
                    assignable_tools=caller_assignable_tools(
                        registry,
                        agent,
                        access_context=self._runtime_access_from_tool_call(tool_call),
                    ),
                    caller_agent_id=current_id,
                    credentials=self.credentials_provider,
                )
                assert registered_tool is not None
                domain_validation = await validate_available_tool_call_with_context(
                    [registered_tool.definition],
                    tool_call.name,
                    dict(tool_call.arguments),
                    NativeValidationContext(
                        actor_email=actor_email,
                        current_agent_id=current_id,
                        agent_management_deps=deps,
                    ),
                )
                if not domain_validation["valid"]:
                    result = ToolResult(
                        output=json.dumps(domain_validation),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    )
                else:
                    result = await handle_agent_management_tool(
                        tool_name=tool_call.name,
                        arguments=dict(tool_call.arguments),
                        deps=deps,
                        user_email=actor_email,
                        current_agent_id=current_id,
                        runtime_access=self._runtime_access_from_tool_call(tool_call),
                        self_mutation_approved=(
                            decision.source == "guardrails"
                            and decision.decision == "approve"
                            and bool((tool_call.runtime_metadata or {}).get("approval_call_id"))
                        ),
                    )
            combined_meta: dict[str, Any] = {"evaluation": eval_meta}
            if result.metadata is not None:
                combined_meta.update(result.metadata)
            result = result.model_copy(update={"metadata": combined_meta})
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                100_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route in {ToolRoute.MCP_MANAGEMENT, ToolRoute.SYSTEM_MANAGEMENT}:
            agent_tools = agent.tools if isinstance(agent.tools, dict) else {}
            opted_in = agent_tools.get("opt_in_builtin_tools")
            explicit_allow = agent_tools.get("allow_tools")
            enabled = (isinstance(opted_in, list) and tool_call.name in opted_in) or (
                isinstance(explicit_allow, list)
                and (
                    tool_call.name in explicit_allow
                    or f"builtin:{tool_call.name}" in explicit_allow
                )
            )
            if not enabled:
                result = ToolResult(
                    output="Configuration management is not explicitly enabled for this agent.",
                    is_error=True,
                    metadata={"code": "mcp_management_not_enabled"},
                )
            else:
                registered_tool = registry.get(tool_call.name)
                validation_error = validate_tool_arguments(
                    tool_call.name,
                    tool_call.arguments,
                    schema=tool_input_schema(registered_tool.definition)
                    if registered_tool
                    else None,
                )
                if validation_error is not None:
                    result = ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    )
                else:
                    decision = await self.evaluate_tool_call(
                        tool_call, agent, session, registry, admission_attempt=undeclared_attempt
                    )
                    if decision.decision in {"deny", "escalate"}:
                        result = ToolResult(
                            output=decision.reasoning
                            or "MCP management requires explicit approval.",
                            is_error=True,
                            metadata={
                                "evaluation": {
                                    "decision": decision.decision,
                                    "reasoning": decision.reasoning,
                                    "call_id": decision.call_id,
                                    "conflict_code": decision.conflict_code,
                                }
                            },
                        )
                    elif self._session_factory is None:
                        result = ToolResult(
                            output="MCP management is not available.", is_error=True
                        )
                    elif route is ToolRoute.SYSTEM_MANAGEMENT:
                        from cognis.core.system_management import handle_system_management_tool

                        if self.system_management is None:
                            result = ToolResult(
                                output="System management is not available.", is_error=True
                            )
                        else:
                            result = await handle_system_management_tool(
                                name=tool_call.name,
                                arguments=dict(tool_call.arguments),
                                deps=self.system_management,
                                access=self._runtime_access_from_tool_call(tool_call),
                            )
                    else:
                        from cognis.core.mcp_management import MCPManagementDependencies

                        result = await handle_mcp_management_tool(
                            arguments=dict(tool_call.arguments),
                            deps=MCPManagementDependencies(
                                session_factory=self._session_factory,
                                credentials=self.credentials_provider,
                                caller_agent_id=agent.agent_id,
                                oauth_service=self._mcp_oauth_service,
                                reconfigure_server=getattr(self, "_mcp_reconfigure_server", None),
                                reconfigure_executor=getattr(
                                    self, "_mcp_reconfigure_executor", None
                                ),
                                oauth_status=getattr(self, "_mcp_oauth_status", None),
                                oauth_disconnect=getattr(self, "_mcp_oauth_disconnect", None),
                            ),
                            user_email=current_user_email.get() or session.user_email,
                            runtime_access=self._runtime_access_from_tool_call(tool_call),
                        )
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                100_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.SKILL_MANAGEMENT:
            validation_error = validate_tool_arguments(
                tool_call.name,
                tool_call.arguments,
                schema=tool_input_schema(registered_tool.definition) if registered_tool else None,
            )
            if validation_error is not None:
                return ToolResult(
                    output=json.dumps(validation_error.as_tool_result()),
                    is_error=True,
                    metadata={"code": "invalid_tool_arguments"},
                )
            # Skill management mutations go through guardrails evaluation
            # (non-bypassable tools are always evaluated).
            decision = workflow_decision or await self.evaluate_tool_call(
                tool_call, agent, session, registry, admission_attempt=undeclared_attempt
            )
            eval_meta = {
                "decision": decision.decision,
                "conflict_code": decision.conflict_code,
                "reasoning": decision.reasoning,
                "source": decision.source,
                "risk": decision.risk,
                "path": decision.path,
                "latency_ms": decision.latency_ms,
                "call_id": decision.call_id,
            }
            if decision.decision == "deny":
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=decision.reasoning or "Skill operation denied.",
                        is_error=True,
                        metadata={"evaluation": eval_meta},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            if decision.decision == "escalate":
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="escalated").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=decision.reasoning or "Skill operation requires user approval.",
                        is_error=True,
                        metadata={"evaluation": eval_meta},
                    ),
                    50_000,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            if self._session_factory is None:
                result = ToolResult(output="Skill management not available.", is_error=True)
            else:
                result = await handle_skill_management_tool(
                    tool_name=tool_call.name,
                    arguments=dict(tool_call.arguments),
                    session_factory=self._session_factory,
                    user_email=current_user_email.get() or session.user_email,
                    llm=self.llm,
                    artifact_store=self.artifact_store,
                    current_agent_id=current_agent_id.get() or agent.agent_id,
                    executor=executor,
                    expected_version_id=tool_call.runtime_metadata.get(
                        "skill_preparation_version_id"
                    ),
                    before_asset_prepare=before_executor_send,
                    session_id=session.session_id,
                )
            # Signal same-turn refresh for mutation tools so the agent loop
            # can re-resolve skills before the next model call.
            _SKILL_MUTATION_TOOLS = {
                "skill_write",
                "skill_patch",
                "skill_delete",
                "skill_import_url",
                "skill_restore_version",
                "skill_asset_write",
                "skill_asset_delete",
            }
            needs_refresh = tool_call.name in _SKILL_MUTATION_TOOLS and not result.is_error
            combined_meta = {"evaluation": eval_meta}
            if needs_refresh:
                combined_meta["skill_epoch_stale"] = True
            if result.metadata is not None:
                combined_meta.update(result.metadata)
            result = result.model_copy(update={"metadata": combined_meta})
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                50_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.SCHEDULE:
            if self._session_factory is None:
                result = ToolResult(output="Schedule management not available.", is_error=True)
            else:
                assert registered_tool is not None
                domain_validation = await validate_available_tool_call_with_context(
                    [registered_tool.definition],
                    tool_call.name,
                    dict(tool_call.arguments),
                    NativeValidationContext(
                        actor_email=current_user_email.get() or session.user_email,
                        current_agent_id=agent.agent_id if agent else None,
                        session_factory=self._session_factory,
                    ),
                )
                if not domain_validation["valid"]:
                    result = ToolResult(
                        output=json.dumps(domain_validation),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    )
                else:
                    result = await handle_schedule_tool(
                        tool_name=tool_call.name,
                        arguments=dict(tool_call.arguments),
                        session_factory=self._session_factory,
                        scheduler=self._scheduler,
                        user_email=current_user_email.get() or session.user_email,
                        agent_id=agent.agent_id if agent else None,
                        creation_origin=tool_call.runtime_metadata.get("agent_creation_origin"),
                    )
            outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                50_000,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.INTARIS_MCP:
            try:
                tool_call = await self._prepare_intaris_mcp_tool_call(tool_call, session)
            except ValueError as exc:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="failure").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(output=str(exc), is_error=True),
                    _tool_max_size(registry, tool_call.name),
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            result = await self._call_intaris_mcp(tool_call, session, registry)
            result = await self._materialize_inline_attachments(
                result,
                session,
                tool_call.name,
                arguments=tool_call.arguments,
                call_id=tool_call.call_id,
                write_participant=feedback_write,
            )
            if (
                result.is_error
                and result.metadata is not None
                and result.metadata.get("decision") == "escalate"
                and result.metadata.get("call_id")
            ):
                eval_meta = {
                    "decision": "escalate",
                    "reasoning": result.metadata.get("reasoning"),
                    "source": "guardrails",
                    "risk": result.metadata.get("risk"),
                    "path": result.metadata.get("path"),
                    "latency_ms": result.metadata.get("latency_ms", 0),
                    "call_id": result.metadata["call_id"],
                }
                result = result.model_copy(
                    update={"metadata": {**result.metadata, "evaluation": eval_meta}}
                )
                outcome = "escalated"
            else:
                outcome = "success" if not result.is_error else "failure"
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome=outcome).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                _tool_max_size(registry, tool_call.name),
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )

        if route in {ToolRoute.LOCAL, ToolRoute.DATA_SQL} and registered_tool is not None:
            validation_error = validate_tool_arguments(
                guardrails_tool_call.name,
                guardrails_tool_call.arguments,
                schema=tool_input_schema(registered_tool.definition),
            )
            if validation_error is not None:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    ),
                    _tool_max_size(registry, tool_call.name),
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )

        decision = (
            workflow_decision
            or program_decision
            or await self.evaluate_tool_call(
                guardrails_tool_call,
                agent,
                session,
                registry,
                admission_attempt=undeclared_attempt,
            )
        )
        eval_meta = _evaluation_metadata(decision)
        if decision.decision == "deny":
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
            denied_result = ToolResult(
                output=decision.reasoning or "Tool execution denied.",
                is_error=True,
                metadata={"evaluation": eval_meta},
            )
            return self._sanitize_result(
                tool_call.name,
                denied_result,
                _tool_max_size(registry, tool_call.name),
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if decision.decision == "escalate":
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="escalated").inc()
            escalated_result = ToolResult(
                output=decision.reasoning or "Tool requires user approval.",
                is_error=True,
                metadata={"evaluation": eval_meta},
            )
            return self._sanitize_result(
                tool_call.name,
                escalated_result,
                _tool_max_size(registry, tool_call.name),
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )

        try:
            if route is ToolRoute.LOCAL:
                tool_call = await self._prepare_local_tool_call(
                    tool_call,
                    session,
                    agent,
                    binary_transfers=self._supports_binary_transfer(executor),
                )
        except CredentialAccessError as exc:
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="failure").inc()
            return self._sanitize_result(
                tool_call.name,
                self._credential_error_result(exc),
                _tool_max_size(registry, tool_call.name),
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        except ValueError as exc:
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="failure").inc()
            return self._sanitize_result(
                tool_call.name,
                ToolResult(output=str(exc), is_error=True),
                _tool_max_size(registry, tool_call.name),
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        if route is ToolRoute.LOCAL and registered_tool is not None:
            validation_error = validate_tool_arguments(
                tool_call.name,
                tool_call.arguments,
                schema=tool_input_schema(registered_tool.definition),
            )
            if validation_error is not None:
                TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="denied").inc()
                return self._sanitize_result(
                    tool_call.name,
                    ToolResult(
                        output=json.dumps(validation_error.as_tool_result()),
                        is_error=True,
                        metadata={"code": "invalid_tool_arguments"},
                    ),
                    _tool_max_size(registry, tool_call.name),
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )

        registered_tool = registry.get(tool_call.name)
        if registered_tool is None:
            return self._sanitize_result(
                tool_call.name,
                ToolResult(output="Unknown tool.", is_error=True),
                50_000,
                runtime_metadata=tool_call.runtime_metadata,
            )
        scoped_tool_call = tool_call.model_copy(
            update={
                "execution_scope_id": (
                    workflow_step_scope.step_run_id
                    if tool_call.name == "python_execute" and workflow_step_scope is not None
                    else session.session_id
                ),
                "runtime_metadata": {
                    **{
                        key: value
                        for key, value in tool_call.runtime_metadata.items()
                        if key != "_process_binding"
                    },
                    "expected_process": (
                        process_binding.declaration
                        if process_binding is not None
                        and process_binding.declaration["operation"] == "terminate"
                        and decision.process_scope_digest == process_binding.digest
                        else None
                    ),
                    "tool_contract_hash": registered_tool.definition.descriptor.schema_hash
                    if registered_tool.definition.descriptor
                    else None,
                    # Provenance only, not lifecycle permission.
                    "executor_admission": (
                        {
                            "call_id": decision.call_id,
                            "session_id": _guardrails_session_id(session),
                            "execution_scope": (
                                process_binding.declaration["execution_scope"]
                                if process_binding is not None
                                and decision.process_scope_digest == process_binding.digest
                                else None
                            ),
                        }
                        if decision.decision == "approve" and decision.call_id
                        else None
                    ),
                },
            }
        )
        program_tool = is_skill_program_tool(registered_tool.definition)
        program_secrets: list[str] = []
        if program_tool:
            # The approved skill tool call runs as a governed program: the
            # executor receives python_execute with the pinned code.
            dispatch = tool_call.runtime_metadata.get(SKILL_PROGRAM_DISPATCH_KEY)
            if not isinstance(dispatch, dict) or not isinstance(
                tool_call.runtime_metadata.get("program_runtime"), dict
            ):
                return self._sanitize_result(
                    tool_call.name,
                    SkillProgramUnavailable(
                        "program_runtime_unavailable",
                        "This program tool runs only from a chat or task turn that binds "
                        "the program runtime.",
                    ).result(),
                    registered_tool.definition.max_result_size,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            try:
                secret_env = await resolve_skill_tool_credentials(
                    session_factory=self._session_factory,
                    credentials=self.credentials_provider,
                    user_email=session.user_email,
                    agent_id=agent.agent_id,
                    declarations=dispatch["credentials"],
                )
            except CredentialAccessError as exc:
                failure = self._credential_error_result(exc)
                return self._sanitize_result(
                    tool_call.name,
                    failure.model_copy(
                        update={
                            "metadata": {
                                **(failure.metadata or {}),
                                "outcome_certainty": "known",
                                "execution_state": "not_dispatched",
                                "evaluation": eval_meta,
                            }
                        }
                    ),
                    registered_tool.definition.max_result_size,
                    call_id=cid,
                    runtime_metadata=tool_call.runtime_metadata,
                )
            program_secrets = list(secret_env.values())
            scoped_tool_call = skill_program_dispatch_call(scoped_tool_call, dispatch, secret_env)
        if route is ToolRoute.DATA_SQL:
            from cognis.core.artifact_revisions import ContentActor
            from cognis.core.data_sql import controller_sql, sql_error
            from cognis.data_sql import executor_sql_required

            sql_args = dict(tool_call.arguments)
            sql_initiated_by = (
                workflow_step_scope.initiated_by if workflow_step_scope is not None else None
            )
            if self._session_factory is None or self.artifact_store is None:
                result = sql_error("evaluation_unavailable")
            elif executor_sql_required(sql_args):
                result = await self._execute_sql_on_executor(
                    scoped_tool_call,
                    session,
                    executor,
                    initiated_by=sql_initiated_by,
                    transaction_fence=transaction_fence,
                    before_send=before_executor_send,
                    on_sent=after_executor_send,
                )
            else:
                result = await controller_sql(
                    sql_args,
                    factory=self._session_factory,
                    store=self.artifact_store,
                    actor=ContentActor(
                        session.user_email,
                        session.agent_id,
                        session.conversation_id,
                        session.session_id,
                    ),
                    call_id=cid,
                    fence=transaction_fence,
                    initiated_by=sql_initiated_by,
                )
            return self._sanitize_result(
                tool_call.name,
                result.model_copy(
                    update={"metadata": {**(result.metadata or {}), "evaluation": eval_meta}}
                ),
                registered_tool.definition.max_result_size,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
            )
        provider_owned_program_tool = scoped_tool_call.name in PROGRAM_RUNTIME_TOOL_NAMES
        if registered_tool.handler is not None and not provider_owned_program_tool:
            try:
                result = await self._execute_binary_capable_tool(
                    scoped_tool_call,
                    registered_tool=registered_tool,
                    executor=executor,
                    session=session,
                    local_handler=True,
                    output_chunk_callback=output_chunk_callback,
                )
                result = await self._persist_browser_auth_state_if_needed(result, session, agent)
            except CredentialAccessError as exc:
                result = self._credential_error_result(exc)
            result = await self._materialize_inline_attachments(
                result,
                session,
                tool_call.name,
                arguments=tool_call.arguments,
                call_id=tool_call.call_id,
                write_participant=feedback_write,
            )
            result = await self._postprocess_tool_result(result, scoped_tool_call, session)
            if result.metadata is None:
                result = result.model_copy(update={"metadata": {"evaluation": eval_meta}})
            else:
                result = result.model_copy(
                    update={"metadata": {**result.metadata, "evaluation": eval_meta}}
                )
            TOOL_ROUTE_OUTCOMES.labels(
                route=str(route), outcome="success" if not result.is_error else "failure"
            ).inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                registered_tool.definition.max_result_size,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
                content_trust=_effective_content_trust(registered_tool, result),
            )
        try:
            controller_result = await self._prepare_http_mcp_dispatch(
                scoped_tool_call,
                registered_tool=registered_tool,
                session=session,
                agent=agent,
                executor_id=getattr(executor, "executor_id", None),
                executor_capabilities=getattr(executor, "capabilities", None),
            )
            if controller_result is not None:
                result = controller_result
            else:
                inner_timeout = registered_tool.definition.timeout_seconds
                if scoped_tool_call.name == "python_execute":
                    # ProgramRuntime and the approval-aware outer deadline own
                    # PTC timing; transport-level fixed timeouts must be disabled.
                    inner_timeout = 0
                remote_execution = self._execute_binary_capable_tool(
                    scoped_tool_call,
                    executor=executor,
                    registered_tool=registered_tool,
                    session=session,
                    timeout_seconds=inner_timeout,
                    output_chunk_callback=output_chunk_callback,
                    before_send=before_executor_send,
                    on_sent=after_executor_send,
                )
                if scoped_tool_call.name == "python_execute":
                    # PTC's active budget covers the largest wall_seconds; a normal
                    # approval suspends that clock and has its own deadline.
                    # A program tool may first wait for its dependency environment.
                    outer_timeout = PYTHON_EXECUTE_ACTIVE_TIMEOUT_SECONDS + 20
                    if program_tool:
                        outer_timeout += PROGRAM_ENVIRONMENT_PREPARE_SECONDS
                    deadline = _ProgramExecutionDeadline(float(outer_timeout))
                    self._program_execution_deadlines[cid] = deadline
                    try:
                        result = await self._wait_for_program_execution(remote_execution, deadline)
                    finally:
                        self._program_execution_deadlines.pop(cid, None)
                else:
                    # Leave room for executor-side timeout cleanup and result delivery.
                    outer_timeout = inner_timeout + 20 if inner_timeout > 0 else inner_timeout
                    result = await asyncio.wait_for(remote_execution, timeout=outer_timeout)
                result = await self._recover_remote_mcp_oauth_once(
                    result=result,
                    allow_replay=workflow_step_scope is None,
                    tool_call=scoped_tool_call,
                    registered_tool=registered_tool,
                    session=session,
                    executor=executor,
                    timeout_seconds=inner_timeout,
                    outer_timeout=outer_timeout,
                    output_chunk_callback=output_chunk_callback,
                )
                result = await self._persist_browser_auth_state_if_needed(result, session, agent)
            result = await self._materialize_inline_attachments(
                result,
                session,
                tool_call.name,
                arguments=tool_call.arguments,
                call_id=tool_call.call_id,
                write_participant=feedback_write,
            )
            result = await self._postprocess_tool_result(result, scoped_tool_call, session)
            if program_tool:
                result = skill_program_tool_result(result, program_secrets)
        except CredentialAccessError as exc:
            result = self._credential_error_result(exc)
        except ExecutorDeliveryError as exc:
            metadata = exc.metadata()
            metadata["code"] = metadata["error_code"]
            metadata["executor_id"] = metadata.get("executor_id") or getattr(
                executor, "executor_id", None
            )
            metadata["epoch"] = metadata.get("epoch") or getattr(executor, "epoch", None)
            # Parity with the physical transport: only a terminal delivery is
            # definitively not retryable.
            metadata["retryable"] = exc.delivery_state != DeliveryState.TERMINAL
            capacity_exhausted = (
                exc.code == "executor_bridge_capacity"
                and exc.delivery_state == DeliveryState.NOT_SENT
            )
            if capacity_exhausted:
                metadata.update(
                    retryable=False,
                    capacity_retry_exhausted=True,
                    auto_retried=True,
                    dispatch_attempts=3,
                )
            if hasattr(executor, "owner_id"):
                metadata["transport"] = {
                    "route": "forwarded_bridge",
                    "delivery_state": exc.delivery_state.value,
                    # Present only when the owner controller could attribute the
                    # failure to a physical executor process. Bridge-local
                    # failures stay unattributed and therefore unreconcilable.
                    "executor_instance_id": exc.executor_instance_id,
                }
                logger.warning(
                    "tool_router: forwarded executor delivery failed",
                    extra={
                        "extra_data": {
                            "tool_name": tool_call.name,
                            "call_id": cid,
                            "executor_id": metadata.get("executor_id"),
                            "owner_id": metadata.get("owner_id"),
                            "epoch": metadata.get("epoch"),
                            "delivery_state": exc.delivery_state.value,
                            "code": exc.code,
                            "executor_instance_id": exc.executor_instance_id,
                        }
                    },
                )
            result = ToolResult(
                output=(
                    "Executor bridge capacity exhausted after 3 dispatch attempts; "
                    "the command was not sent."
                    if capacity_exhausted
                    else "Executor delivery failed; recovery is restricted to the same executor."
                ),
                is_error=True,
                metadata=metadata,
            )
        except TimeoutError:
            await executor.cancel_call(tool_call.call_id)
            result = ToolResult(
                output=(
                    "Tool execution timed out. If this was a write/edit operation, "
                    "the write may have succeeded on the executor; read the target file "
                    "before retrying."
                ),
                is_error=True,
                metadata={"code": "tool_execution_timeout", "retryable": False},
            )
            TOOL_ROUTE_OUTCOMES.labels(route=str(route), outcome="timeout").inc()
            return self._sanitize_result(
                tool_call.name,
                result,
                registered_tool.definition.max_result_size,
                call_id=cid,
                runtime_metadata=tool_call.runtime_metadata,
                content_trust=_effective_content_trust(registered_tool, result),
            )
        # Attach evaluation metadata to the result
        if result.metadata is None:
            result = result.model_copy(update={"metadata": {"evaluation": eval_meta}})
        else:
            result = result.model_copy(
                update={"metadata": {**result.metadata, "evaluation": eval_meta}}
            )
        TOOL_ROUTE_OUTCOMES.labels(
            route=str(route), outcome="success" if not result.is_error else "failure"
        ).inc()
        return self._sanitize_result(
            tool_call.name,
            result,
            registered_tool.definition.max_result_size,
            call_id=cid,
            runtime_metadata=tool_call.runtime_metadata,
            content_trust=_effective_content_trust(registered_tool, result),
        )

    async def finalize_recovered_executor_result(
        self,
        *,
        result: ToolResult,
        tool_call: ToolCall,
        registered_tool: Any,
        session: SessionModel,
        agent: AgentDefinition,
        turn_id: str | None = None,
        transaction_fence: DocumentWriteFence | None = None,
    ) -> ToolResult:
        """Run the normal post-execution pipeline over a recovered tool result.

        A result recovered from the executor after a transport reconnect must
        cross exactly the same boundary as a directly returned one: browser
        credential state encrypted rather than left in metadata, attachments
        materialized, producer post-processing applied, and output sanitized and
        bounded according to the tool's trust level.
        """

        # Controller-owned audit metadata survives any failure below, matching
        # ordinary execution where evaluation is attached after error handling.
        controller_metadata = {
            key: value
            for key, value in (result.metadata or {}).items()
            if key in _CONTROLLER_OWNED_RESULT_METADATA_KEYS
        }
        try:
            if tool_call.name == "data_sql":
                from cognis.core.data_sql import recover_sql_result

                result = await recover_sql_result(
                    self._session_factory, tool_call, session, transaction_fence
                )
            else:
                feedback_write = await self._prepare_feedback_document_write(
                    tool_call, session, registered_tool.definition, turn_id, transaction_fence
                )
                result = await self._persist_browser_auth_state_if_needed(result, session, agent)
                result = await self._materialize_inline_attachments(
                    result,
                    session,
                    tool_call.name,
                    arguments=tool_call.arguments,
                    call_id=tool_call.call_id,
                    write_participant=feedback_write,
                )
                result = await self._postprocess_tool_result(result, tool_call, session)
                if is_skill_program_tool(registered_tool.definition):
                    # The executor reports the program runtime's result.
                    result = skill_program_tool_result(result)
        except CredentialAccessError as exc:
            # Match ordinary execution: the credential error still flows through
            # sanitization so bounds and trust wrapping are applied uniformly.
            result = self._credential_error_result(exc)
        if controller_metadata:
            result = result.model_copy(
                update={"metadata": {**(result.metadata or {}), **controller_metadata}}
            )
        return self._sanitize_result(
            tool_call.name,
            result,
            registered_tool.definition.max_result_size,
            call_id=tool_call.call_id,
            runtime_metadata=tool_call.runtime_metadata,
            content_trust=_effective_content_trust(registered_tool, result),
        )

    async def _recover_remote_mcp_oauth_once(
        self,
        *,
        result: ToolResult,
        tool_call: ToolCall,
        registered_tool: Any,
        session: SessionModel,
        executor: Any,
        timeout_seconds: int,
        outer_timeout: int,
        output_chunk_callback: Any | None,
        allow_replay: bool = True,
    ) -> ToolResult:
        if not allow_replay:
            return result
        metadata = result.metadata if isinstance(result.metadata, dict) else {}
        source = registered_tool.definition.source
        server_id = source.server_id
        auth_failed = bool(
            result.is_error
            and server_id
            and (
                metadata.get("status_code") == 401
                or metadata.get("auth_error") in {"invalid_token", "insufficient_scope"}
            )
        )
        if not auth_failed or self._mcp_oauth_service is None:
            return result
        raw_challenge = metadata.get("authorization_challenge")
        challenge = (
            {str(key): str(value) for key, value in raw_challenge.items()}
            if isinstance(raw_challenge, dict)
            else None
        )
        insufficient_scope = metadata.get("auth_error") == "insufficient_scope"
        if insufficient_scope:
            authorization = await self._mcp_oauth_service.require_reauthorization_for_server(
                user_email=session.user_email,
                server_id=server_id,
                reason="insufficient_scope",
                authorization_challenge=challenge,
                conversation_id=getattr(session, "conversation_id", None),
                session_id=getattr(session, "session_id", None),
            )
            return result.model_copy(
                update={
                    "metadata": {
                        **metadata,
                        "code": "mcp_authorization_required",
                        "reason": "insufficient_scope",
                        "authorization_required": True,
                        "authorization_url": getattr(authorization, "authorization_url", None),
                        "transaction_id": getattr(authorization, "transaction_id", None),
                    }
                }
            )
        try:
            await self._mcp_oauth_service.refresh_token_for_server_id(
                user_email=session.user_email,
                server_id=server_id,
                force=True,
                reason="mcp_tool_401",
            )
        except MCPOAuthError as exc:
            return result.model_copy(
                update={
                    "metadata": {
                        **metadata,
                        "code": "mcp_authorization_required"
                        if exc.authorization_required
                        else "mcp_oauth_refresh_failed",
                        "reason": exc.reason or "refresh_failed",
                        "retryable": exc.retryable,
                        "outcome_unknown": exc.outcome_unknown,
                        "authorization_required": exc.authorization_required,
                    }
                }
            )
        executor_id = str(getattr(executor, "executor_id", "") or "")
        credential_revision = await self._mcp_oauth_service.credential_revision_for_server_id(
            user_email=session.user_email,
            server_id=server_id,
        )
        if executor_id and (
            credential_revision is None
            or not await self._wait_for_mcp_credential_revision(
                executor_id,
                server_id,
                credential_revision,
            )
        ):
            return result.model_copy(
                update={
                    "metadata": {
                        **metadata,
                        "code": "mcp_oauth_credential_reload_pending",
                        "retryable": True,
                    }
                }
            )
        if not registered_tool.definition.read_only:
            return result.model_copy(
                update={
                    "metadata": {
                        **metadata,
                        "code": "mcp_oauth_refreshed_retry_required",
                        "reason": "automatic_replay_not_safe",
                        "retryable": True,
                        "mcp_oauth_refresh_succeeded": True,
                    }
                }
            )
        retried = cast(
            ToolResult,
            await asyncio.wait_for(
                executor.tool_execute(
                    tool_call,
                    timeout_seconds=timeout_seconds,
                    output_chunk_callback=output_chunk_callback,
                ),
                timeout=outer_timeout,
            ),
        )
        retry_metadata = retried.metadata if isinstance(retried.metadata, dict) else {}
        second_auth_failure = bool(
            retried.is_error
            and (
                retry_metadata.get("mcp_auth_error") is True
                or retry_metadata.get("authorization_required") is True
                or retry_metadata.get("status_code") == 401
                or retry_metadata.get("auth_error") == "invalid_token"
            )
        )
        if second_auth_failure:
            retry_challenge_raw = retry_metadata.get("authorization_challenge")
            retry_challenge = (
                {str(key): str(value) for key, value in retry_challenge_raw.items()}
                if isinstance(retry_challenge_raw, dict)
                else challenge
            )
            await self._mcp_oauth_service.require_reauthorization_for_server(
                user_email=session.user_email,
                server_id=server_id,
                reason="mcp_resource_authorization_failed_after_refresh",
                authorization_challenge=retry_challenge,
                conversation_id=getattr(session, "conversation_id", None),
                session_id=getattr(session, "session_id", None),
            )
        return retried.model_copy(
            update={
                "metadata": {
                    **retry_metadata,
                    "mcp_oauth_retry_attempted": True,
                    "authorization_required": second_auth_failure,
                }
            }
        )

    async def _wait_for_mcp_credential_revision(
        self,
        executor_id: str,
        server_id: str,
        credential_revision: dict[str, str | int],
        *,
        timeout_seconds: float = 30.0,
    ) -> bool:
        if self._session_factory is None:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while loop.time() < deadline:
            async with self._session_factory() as store_session:
                row = await get_executor_row(store_session, executor_id, defer_observed_tools=True)
            if row is None:
                return False
            runtime_metadata = getattr(row, "runtime_metadata", None) or {}
            revisions = runtime_metadata.get("mcp_credential_revisions")
            applied = revisions.get(server_id) if isinstance(revisions, dict) else None
            if applied == credential_revision and getattr(row, "runtime_state", None) in {
                "active",
                "degraded",
            }:
                return True
            await asyncio.sleep(0.1)
        return False

    async def _prepare_http_mcp_dispatch(
        self,
        tool_call: ToolCall,
        *,
        registered_tool: Any,
        session: SessionModel,
        agent: AgentDefinition,
        executor_id: str | None,
        executor_capabilities: Any = None,
    ) -> ToolResult | None:
        """Authorize credential bindings or execute the existing controller OAuth path."""

        source = registered_tool.definition.source
        if source.type != "local_mcp" or not source.server_id:
            return None
        if self._session_factory is None:
            return None

        async with self._session_factory() as store_session:
            mcp_row = await get_mcp_server(
                store_session,
                source.server_id,
                owner_email=agent.owner_email,
                include_shared=True,
            )
        if mcp_row is None or mcp_row.status != "active":
            return None
        if mcp_row.transport not in HTTP_MCP_TRANSPORTS:
            return None

        base_headers = mcp_row.headers or {}
        auth_config = effective_mcp_auth_config(mcp_row.auth_config, base_headers)
        if auth_config.type == "credential_bearer":
            from cognis.core.mcp_credentials import (
                authorize_mcp_dispatch,
                executor_supports_mcp_credentials,
            )

            if not executor_supports_mcp_credentials(executor_capabilities):
                raise CredentialAccessError(
                    "mcp_credential_executor_upgrade_required",
                    "Executor must be upgraded before using this MCP credential binding.",
                )
            revision = await authorize_mcp_dispatch(
                session_factory=self._session_factory,
                credentials=self.credentials_provider,
                executor_id=executor_id or "",
                server_id=source.server_id,
                agent_id=agent.agent_id,
            )
            tool_call.runtime_metadata["mcp_binding_revision"] = revision
            return None
        if auth_config.type != "oauth2":
            return None
        if self._mcp_oauth_service is None:
            return None
        if getattr(
            mcp_row, "owner_email", session.user_email
        ) != session.user_email and not is_shared_owner_email(
            getattr(mcp_row, "owner_email", None)
        ):
            return None
        if mcp_headers_have_authorization(base_headers):
            return None
        async with self._session_factory() as store_session:
            tool_timeout_raw = await get_setting_value(
                store_session, "mcp.tool_timeout_seconds", 300
            )
            connect_timeout_raw = await get_setting_value(
                store_session, "mcp.connect_timeout_seconds", 15
            )

        try:
            token_result = await self._mcp_oauth_service.inject_authorization_header(
                user_email=session.user_email,
                server=mcp_row,
                headers={k: v for k, v in base_headers.items() if k.lower() != "authorization"},
                conversation_id=session.conversation_id,
                session_id=session.session_id,
                task_id=tool_call.runtime_metadata.get("task_id"),
                step_name=tool_call.runtime_metadata.get("step_name"),
                step_run_id=tool_call.runtime_metadata.get("step_run_id"),
                delivery_mode="same_conversation",
            )
        except MCPOAuthError as exc:
            return _mcp_oauth_setup_failed_result(
                server_id=source.server_id or mcp_row.server_id,
                server_name=mcp_row.name,
                message=str(exc),
                retryable=bool(getattr(exc, "retryable", False)),
            )

        if token_result.authorization_required:
            return _mcp_oauth_authorization_required_result(
                server_id=source.server_id or mcp_row.server_id,
                server_name=mcp_row.name,
                reason=token_result.reason,
                transaction_id=token_result.transaction_id,
                authorization_url=token_result.authorization_url,
                authorization_expires_at=getattr(token_result, "authorization_expires_at", None),
                flow=getattr(token_result, "flow", None),
                verification_uri=getattr(token_result, "verification_uri", None),
                verification_uri_complete=getattr(token_result, "verification_uri_complete", None),
                user_code=getattr(token_result, "user_code", None),
            )

        if isinstance(tool_timeout_raw, int | float | str):
            try:
                tool_timeout = int(tool_timeout_raw)
            except (TypeError, ValueError):
                tool_timeout = 300
        else:
            tool_timeout = 300
        if isinstance(connect_timeout_raw, int | float | str):
            try:
                connect_timeout = int(connect_timeout_raw)
            except (TypeError, ValueError):
                connect_timeout = 15
        else:
            connect_timeout = 15
        timeout_seconds = max(int(mcp_row.timeout_seconds or 0), tool_timeout, 1)
        connect_timeout_seconds = max(connect_timeout, 1)

        config = MCPServerConfig(
            name=mcp_row.name,
            transport=mcp_row.transport,
            command=mcp_row.command,
            url=mcp_row.url,
            args=mcp_row.args or [],
            env={},
            headers=token_result.headers,
            auth_config=MCPAuthConfig(type="static_headers"),
            timeout_seconds=timeout_seconds,
            connect_timeout_seconds=connect_timeout_seconds,
            server_id=mcp_row.server_id,
        )
        client = build_mcp_client(config, secrets={})
        try:
            await client.connect()
            raw = await client.call_tool(
                source.raw_tool_name or tool_call.name, tool_call.arguments
            )
            result = raw if isinstance(raw, ToolResult) else _normalize_call_result(raw)
            metadata = dict(result.metadata or {})
            metadata.update(
                {
                    "executed_by": "controller_oauth_mcp",
                    "server_id": source.server_id,
                    "server_name": mcp_row.name,
                    "raw_tool_name": source.raw_tool_name or tool_call.name,
                    "timeout_seconds": timeout_seconds,
                    "connect_timeout_seconds": connect_timeout_seconds,
                }
            )
            return result.model_copy(update={"metadata": metadata})
        except MCPClientError as exc:
            if exc.authorization_required:
                challenge = (
                    {str(key): str(value) for key, value in exc.authorization_challenge.items()}
                    if isinstance(exc.authorization_challenge, dict)
                    else None
                )
                if exc.auth_error == "insufficient_scope":
                    authorization = (
                        await self._mcp_oauth_service.require_reauthorization_for_server(
                            user_email=session.user_email,
                            server_id=mcp_row.server_id,
                            reason="insufficient_scope",
                            authorization_challenge=challenge,
                            conversation_id=session.conversation_id,
                            session_id=session.session_id,
                        )
                    )
                    return ToolResult(
                        output="MCP authorization has insufficient scope; reauthorization is required.",
                        is_error=True,
                        metadata={
                            "code": "mcp_authorization_required",
                            "server_id": source.server_id,
                            "server_name": mcp_row.name,
                            "reason": "insufficient_scope",
                            "authorization_required": True,
                            "authorization_url": getattr(authorization, "authorization_url", None),
                            "transaction_id": getattr(authorization, "transaction_id", None),
                        },
                    )
                if exc.status_code != 401 and exc.auth_error != "invalid_token":
                    return ToolResult(
                        output=f"MCP tool call failed: {str(exc)[:500]}",
                        is_error=True,
                        metadata={
                            "code": "mcp_tool_call_failed",
                            "server_id": source.server_id,
                            "server_name": exc.server_name,
                            "phase": exc.phase,
                            "error_class": exc.error_class,
                            "status_code": exc.status_code,
                            "auth_error": exc.auth_error,
                            "authorization_required": False,
                            "www_authenticate": exc.www_authenticate,
                            "authorization_challenge": exc.authorization_challenge,
                            "retryable": False,
                        },
                    )
                try:
                    await self._mcp_oauth_service.refresh_token_for_server_id(
                        user_email=session.user_email,
                        server_id=mcp_row.server_id,
                        force=True,
                        reason="mcp_tool_401",
                    )
                    if not registered_tool.definition.read_only:
                        return ToolResult(
                            output=(
                                "MCP authorization was refreshed. Retry the tool explicitly; "
                                "automatic replay is disabled for mutating tools."
                            ),
                            is_error=True,
                            metadata={
                                "code": "mcp_oauth_refreshed_retry_required",
                                "server_id": source.server_id,
                                "server_name": mcp_row.name,
                                "reason": "automatic_replay_not_safe",
                                "retryable": True,
                                "mcp_oauth_refresh_succeeded": True,
                            },
                        )
                    retry_token = await self._mcp_oauth_service.inject_authorization_header(
                        user_email=session.user_email,
                        server=mcp_row,
                        headers={
                            key: value
                            for key, value in base_headers.items()
                            if key.lower() != "authorization"
                        },
                        conversation_id=session.conversation_id,
                        session_id=session.session_id,
                        delivery_mode="same_conversation",
                    )
                    if not retry_token.authorization_required:
                        retry_config = config.model_copy(update={"headers": retry_token.headers})
                        retry_client = build_mcp_client(retry_config, secrets={})
                        try:
                            await retry_client.connect()
                            retried_raw = await retry_client.call_tool(
                                source.raw_tool_name or tool_call.name,
                                tool_call.arguments,
                            )
                            retried = (
                                retried_raw
                                if isinstance(retried_raw, ToolResult)
                                else _normalize_call_result(retried_raw)
                            )
                            retry_metadata = dict(retried.metadata or {})
                            retry_metadata.update(
                                {
                                    "executed_by": "controller_oauth_mcp",
                                    "server_id": source.server_id,
                                    "server_name": mcp_row.name,
                                    "raw_tool_name": source.raw_tool_name or tool_call.name,
                                    "mcp_oauth_retry_attempted": True,
                                }
                            )
                            return retried.model_copy(update={"metadata": retry_metadata})
                        except MCPClientError as retry_exc:
                            if retry_exc.authorization_required:
                                retry_challenge = (
                                    {
                                        str(key): str(value)
                                        for key, value in retry_exc.authorization_challenge.items()
                                    }
                                    if isinstance(retry_exc.authorization_challenge, dict)
                                    else challenge
                                )
                                await self._mcp_oauth_service.require_reauthorization_for_server(
                                    user_email=session.user_email,
                                    server_id=mcp_row.server_id,
                                    reason="mcp_resource_authorization_failed_after_refresh",
                                    authorization_challenge=retry_challenge,
                                    conversation_id=session.conversation_id,
                                    session_id=session.session_id,
                                )
                        finally:
                            await retry_client.close(suppress_cancelled=True)
                except MCPOAuthError as refresh_exc:
                    return ToolResult(
                        output=(
                            "MCP authorization recovery failed"
                            f" ({refresh_exc.reason or 'refresh_failed'})."
                        ),
                        is_error=True,
                        metadata={
                            "code": "mcp_authorization_required"
                            if refresh_exc.authorization_required
                            else "mcp_oauth_refresh_failed",
                            "server_id": source.server_id,
                            "server_name": mcp_row.name,
                            "reason": refresh_exc.reason,
                            "retryable": refresh_exc.retryable,
                            "outcome_unknown": refresh_exc.outcome_unknown,
                            "authorization_required": refresh_exc.authorization_required,
                        },
                    )
            return ToolResult(
                output=f"MCP tool call failed: {str(exc)[:500]}",
                is_error=True,
                metadata={
                    "code": "mcp_tool_call_failed",
                    "server_id": source.server_id,
                    "server_name": exc.server_name,
                    "phase": exc.phase,
                    "error_class": exc.error_class,
                    "timed_out": exc.timed_out,
                    "status_code": exc.status_code,
                    "auth_error": exc.auth_error,
                    "authorization_required": exc.authorization_required,
                    "www_authenticate": exc.www_authenticate,
                    "authorization_challenge": exc.authorization_challenge,
                    "retryable": exc.timed_out,
                    # A call that timed out may still have run on the server.
                    **(
                        {"outcome_certainty": "unknown"}
                        if exc.timed_out and exc.phase == "call_tool"
                        else {}
                    ),
                },
            )
        finally:
            await client.close(suppress_cancelled=True)

    async def _postprocess_tool_result(
        self,
        result: ToolResult,
        tool_call: ToolCall,
        session: SessionModel,
    ) -> ToolResult:
        metadata = result.metadata if isinstance(result.metadata, dict) else None
        # Executor LSP facts are counted here, before presentation rewrites
        # ``truncated`` and other metadata for the model-facing result.
        record_lsp_tool_result(tool_call.name, metadata, result.duration_ms)
        if (
            result.is_error
            and metadata is not None
            and metadata.get("code") == "tool_contract_mismatch"
        ):
            # The executor rejects before argument validation and execution.
            # The caller refreshes its definition; it must not be replayed here.
            return result.model_copy(
                update={
                    "output": (
                        f"The executor rejected this {tool_call.name} call because its tool "
                        "contract differs from the definition this session used. The call "
                        "was not executed. The controller reloads the tool definition for "
                        "the next step; issue the call again against the current schema if "
                        "it is still needed. If the same rejection repeats, the executor "
                        "catalog is not current yet."
                    ),
                    "metadata": {**metadata, "outcome_certainty": "known", "executed": False},
                }
            )
        if (
            tool_call.name == "python_execute"
            and metadata is not None
            and metadata.get("code") == "tool_manifest_mismatch"
        ):
            # Executors before the on-demand program tool plan (32db15c12) hash an
            # inline tool list the controller no longer sends and reject every cell
            # before running code; current executors never emit this code. Remove
            # once no executor older than 32db15c12 is supported.
            return ToolResult(
                output=(
                    "The executor runs an older program runtime that is incompatible with "
                    "this controller, so python_execute did not run any code. Update the "
                    "executor to the controller's version and restart it."
                ),
                is_error=True,
                metadata={
                    "code": "executor_program_protocol_outdated",
                    "outcome_certainty": "known",
                    "executed": False,
                    "retryable": False,
                },
            )
        if tool_call.name != "read" or metadata is None:
            return result
        request = metadata.get("attachment_analysis_request")
        if not isinstance(request, dict):
            return result
        attachments = result.attachments or []
        if not attachments:
            return ToolResult(
                output="Binary file was prepared for analysis, but no attachment was persisted.",
                is_error=True,
                metadata={k: v for k, v in metadata.items() if k != "attachment_analysis_request"},
            )
        first = attachments[0]
        try:
            mime_type = str(first.get("mime_type") or "application/octet-stream")
            attachment = AttachmentRef(
                artifact_id=str(first.get("artifact_id") or ""),
                kind=(
                    ArtifactKind.VIDEO
                    if is_video_mime_type(mime_type)
                    else ArtifactKind(str(first.get("kind") or ArtifactKind.FILE.value))
                ),
                mime_type=mime_type,
                filename=str(first.get("filename") or "attachment"),
                size_bytes=int(first.get("size_bytes") or 0),
                url=str(first.get("url")) if isinstance(first.get("url"), str) else None,
            )
        except Exception as exc:
            return ToolResult(
                output=f"Binary file analysis setup failed: {exc}",
                is_error=True,
                metadata={k: v for k, v in metadata.items() if k != "attachment_analysis_request"},
            )
        next_metadata = {k: v for k, v in metadata.items() if k != "attachment_analysis_request"}
        resolved_model = (
            str(tool_call.runtime_metadata.get("resolved_model"))
            if isinstance(tool_call.runtime_metadata.get("resolved_model"), str)
            else None
        )
        resolved_provider_id = (
            str(tool_call.runtime_metadata.get("resolved_provider_id"))
            if isinstance(tool_call.runtime_metadata.get("resolved_provider_id"), str)
            else None
        )
        if resolved_model and self.llm is not None:
            try:
                model_info = await self.llm.get_model_info(
                    resolved_model,
                    provider_id=resolved_provider_id,
                    acting_user_email=session.user_email,
                )
            except TypeError:
                model_info = await self.llm.get_model_info(
                    resolved_model,
                    resolved_provider_id,
                )
            # Video is analyzed once inline; chat history never carries it natively.
            if attachment.kind != ArtifactKind.VIDEO and attachment_supports_model(
                attachment, model_info
            ):
                next_metadata.update(
                    {
                        "artifact_id": attachment.artifact_id,
                        "filename": attachment.filename,
                        "mime_type": attachment.mime_type,
                        "kind": attachment.kind.value,
                        "url": attachment.url,
                        "native_attachment": True,
                        "analysis_model": resolved_model,
                        "analysis_provider_id": resolved_provider_id,
                    }
                )
                return result.model_copy(
                    update={
                        "output": (
                            f"Prepared binary file '{attachment.filename}' for native model "
                            "inspection. The next model cycle receives it as an attachment; "
                            "use the attachment content directly to answer the user's request."
                        ),
                        "metadata": next_metadata,
                    }
                )
        is_video = attachment.kind == ArtifactKind.VIDEO
        if is_video and (error := video_size_error(attachment.size_bytes)) is not None:
            return ToolResult(output=error, is_error=True, metadata=next_metadata)
        async with native_video_slots if is_video else contextlib.nullcontext():
            try:
                load = self._load_binary_artifact(
                    attachment.artifact_id,
                    session.user_email,
                    conversation_id=session.conversation_id,
                    agent_id=session.agent_id,
                    session_id=session.session_id,
                )
                content, _content_type, _filename = await (
                    finish_before_cancel(load) if is_video else load
                )
            except Exception as exc:
                return ToolResult(
                    output=f"Failed to load binary artifact for analysis: {exc}",
                    is_error=True,
                    metadata=next_metadata,
                )
            analysis = await analyze_attachment_ref(
                attachment=attachment,
                content=content,
                prompt=(
                    str(request.get("prompt")) if isinstance(request.get("prompt"), str) else None
                ),
                llm=self.llm,
                artifact_store=self.artifact_store,
                session_factory=self._session_factory,
                current_model=resolved_model,
                current_provider_id=resolved_provider_id,
                owner_email=session.user_email,
            )
        if analysis.metadata:
            next_metadata.update(analysis.metadata)
        return analysis.model_copy(
            update={"metadata": next_metadata, "attachments": analysis.attachments}
        )

    @staticmethod
    def _supports_binary_transfer(executor: Any) -> bool:
        capabilities = getattr(executor, "capabilities", None)
        if capabilities is None:
            capabilities = getattr(getattr(executor, "handle", None), "capabilities", None)
        return getattr(capabilities, "binary_transfers", False) is True

    async def _execute_sql_on_executor(
        self,
        call: ToolCall,
        session: SessionModel,
        executor: Any,
        *,
        initiated_by: str | None,
        transaction_fence: DocumentWriteFence | None,
        before_send: Any,
        on_sent: Any,
    ) -> ToolResult:
        from cognis.core.artifact_revisions import ContentActor
        from cognis.core.data_sql import executor_sql, sql_error
        from cognis.data_sql import INTERNAL_DATA_SQL_TOOL

        if executor is None or not self._supports_binary_transfer(executor):
            return sql_error("executor_sql_unavailable")
        assert self._session_factory is not None and self.artifact_store is not None

        async def execute(
            args: dict[str, Any], request: dict[str, Any], attempt: str = ""
        ) -> ToolResult:
            remote = call.model_copy(
                update={
                    "name": INTERNAL_DATA_SQL_TOOL,
                    "call_id": call.call_id + attempt,
                    "arguments": args,
                    "runtime_metadata": {
                        **call.runtime_metadata,
                        "data_sql": request,
                        "tool_contract_hash": None,
                    },
                }
            )
            try:
                return await self._execute_binary_capable_tool(
                    remote,
                    session=session,
                    executor=executor,
                    registered_tool=None,
                    timeout_seconds=120,
                    before_send=before_send if attempt in {"", ".sql-rebase"} else None,
                    on_sent=on_sent if not attempt else None,
                )
            except ExecutorDeliveryError as exc:
                return ToolResult(
                    output=json.dumps({"code": exc.code}),
                    is_error=True,
                    metadata={**exc.metadata(), "code": exc.code},
                )

        return await executor_sql(
            dict(call.arguments),
            factory=self._session_factory,
            store=self.artifact_store,
            actor=ContentActor(
                session.user_email, session.agent_id, session.conversation_id, session.session_id
            ),
            call_id=call.call_id,
            fence=transaction_fence,
            execute=execute,
            executor_id=executor.executor_id,
            initiated_by=initiated_by,
        )

    async def _execute_binary_capable_tool(
        self,
        tool_call: ToolCall,
        *,
        executor: Any,
        registered_tool: Any,
        session: SessionModel,
        local_handler: bool = False,
        timeout_seconds: int | None = None,
        output_chunk_callback: ToolOutputChunkCallback | None = None,
        before_send: Any = None,
        on_sent: Any = None,
    ) -> ToolResult:
        """Bind upload authority to this dispatch without changing delivery certainty."""
        from cognis.core.binary_transfers import BinaryTransferService

        capabilities = getattr(executor, "capabilities", None)
        if capabilities is None:
            capabilities = getattr(getattr(executor, "handle", None), "capabilities", None)
        service = (
            BinaryTransferService(self._session_factory, self.artifact_store)
            if self._session_factory is not None
            and self.artifact_store is not None
            and self._supports_binary_transfer(executor)
            else None
        )
        scope_id = None
        if service is not None:
            scope_id, grant = await service.issue(
                owner_email=session.user_email,
                agent_id=session.agent_id,
                conversation_id=session.conversation_id,
                session_id=session.session_id,
                call_id=tool_call.call_id,
                tool_name=tool_call.name,
                executor_id=str(
                    getattr(executor, "executor_id", None)
                    or getattr(getattr(executor, "handle", None), "executor_id", "")
                ),
            )
            tool_call = tool_call.model_copy(
                update={
                    "runtime_metadata": {
                        **tool_call.runtime_metadata,
                        "binary_transfer_grant": grant.model_dump(),
                    }
                }
            )
        try:
            if local_handler:
                result = await self._execute_local_handler(
                    tool_call,
                    registered_tool=registered_tool,
                    executor=executor,
                    output_chunk_callback=output_chunk_callback,
                )
            else:
                result = await dispatch_admitted_tool(
                    executor,
                    tool_call,
                    timeout_seconds=timeout_seconds,
                    output_chunk_callback=output_chunk_callback,
                    **({"before_send": before_send} if before_send is not None else {}),
                    **({"on_sent": on_sent} if on_sent is not None else {}),
                )
        except ExecutorDeliveryError as exc:
            if (
                service is not None
                and scope_id is not None
                and exc.delivery_state == DeliveryState.NOT_SENT
            ):
                await service.close_scope(scope_id, cancelled=True)
            # Accepted-unknown calls may still finish and require normal reconciliation.
            raise
        except BaseException:
            if service is not None and scope_id is not None:
                await service.close_scope(scope_id, cancelled=True)
            raise
        if service is not None and scope_id is not None:
            await service.close_scope(scope_id, cancelled=result.is_error)
        return result

    async def _execute_local_handler(
        self,
        tool_call: ToolCall,
        *,
        registered_tool: Any,
        executor: Any,
        output_chunk_callback: ToolOutputChunkCallback | None = None,
    ) -> ToolResult:
        handler = registered_tool.handler
        if handler is None:
            return ToolResult(output="Unknown tool handler.", is_error=True)
        start = perf_counter()
        executor_handle = self._executor_handle_for_local_tool(executor)
        from cognis.runtime_context import (
            current_effective_working_directory,
            current_workspace_root,
        )

        executor_metadata = getattr(executor, "runtime_metadata", None)
        runtime_metadata: dict[str, Any] = (
            dict(executor_metadata) if isinstance(executor_metadata, dict) else {}
        )
        runtime_metadata.update(tool_call.runtime_metadata)
        workspace_root = current_workspace_root.get()
        working_directory = current_effective_working_directory.get()
        if workspace_root:
            runtime_metadata["workspace_root"] = workspace_root
        if working_directory:
            runtime_metadata["working_directory"] = working_directory
        context = ToolExecutionContext(
            executor_handle=executor_handle,
            runtime_metadata=runtime_metadata,
            shared_runtime_metadata=(
                executor_metadata if isinstance(executor_metadata, dict) else None
            ),
            execution_scope_id=tool_call.execution_scope_id,
            output_chunk_callback=output_chunk_callback,
        )
        normalized_arguments = strip_empty_optional_values(
            tool_call.arguments,
            tool_input_schema(registered_tool.definition),
        )
        raw = await handler(normalized_arguments, context)
        if isinstance(raw, ToolResult):
            raw = raw.model_copy(
                update={
                    "attachments": await context.binary_transfers.prepare_attachments(
                        raw.attachments
                    )
                }
            )
        duration_ms = int((perf_counter() - start) * 1000)
        return self._normalize_local_tool_result(raw, duration_ms)

    def _executor_handle_for_local_tool(self, executor: Any) -> ExecutorHandle:
        handle = getattr(executor, "handle", None)
        if isinstance(handle, ExecutorHandle):
            return handle
        executor_id = getattr(executor, "executor_id", "controller")
        executor_type = getattr(executor, "executor_type", "controller")
        return ExecutorHandle(executor_id=executor_id, executor_type=executor_type)

    def _normalize_local_tool_result(self, result: Any, duration_ms: int) -> ToolResult:
        if isinstance(result, ToolResult):
            return result.model_copy(update={"duration_ms": result.duration_ms or duration_ms})
        if isinstance(result, (dict, list)):
            output = json.dumps(result, sort_keys=True, default=str)
        elif isinstance(result, str):
            output = result
        else:
            output = str(result)
        return ToolResult(output=output, duration_ms=duration_ms)

    async def _prepare_guardrails_tool_call(
        self, tool_call: ToolCall, session: SessionModel, agent: AgentDefinition
    ) -> ToolCall:
        arguments = dict(tool_call.arguments)
        if tool_call.name == "artifact_save":
            arguments.pop("source_artifact_content_b64", None)
            if artifact_id := arguments.get("source_artifact_id"):
                metadata = await self._get_accessible_content_ref_metadata(
                    str(artifact_id),
                    session.user_email,
                    scope_task_id=self._content_ref_scope_task_id(tool_call),
                    accessor_conversation_id=session.conversation_id,
                    accessor_agent_id=session.agent_id,
                    accessor_session_id=session.session_id,
                )
                arguments.setdefault("source_artifact_filename", metadata["filename"])
                arguments.setdefault("source_artifact_mime_type", metadata["mime_type"])
                arguments.setdefault("source_artifact_size_bytes", metadata["size_bytes"])
        if tool_call.name.startswith("office_"):
            arguments.pop("source_artifact_content_b64", None)
            if artifact_id := arguments.get("source_artifact_id"):
                metadata = await self._get_accessible_content_ref_metadata(
                    str(artifact_id),
                    session.user_email,
                    scope_task_id=self._content_ref_scope_task_id(tool_call),
                    accessor_conversation_id=session.conversation_id,
                    accessor_agent_id=session.agent_id,
                    accessor_session_id=session.session_id,
                )
                arguments.setdefault("source_artifact_filename", metadata["filename"])
                arguments.setdefault("source_artifact_mime_type", metadata["mime_type"])
                arguments.setdefault("source_artifact_size_bytes", metadata["size_bytes"])
        if tool_call.name == "browser_upload":
            arguments.pop("source_artifacts", None)
            artifact_ids = arguments.get("source_artifact_ids")
            if isinstance(artifact_ids, list):
                if len(artifact_ids) > _MAX_BROWSER_UPLOAD_FILES:
                    raise ValueError(
                        f"browser_upload supports at most {_MAX_BROWSER_UPLOAD_FILES} files per call"
                    )
                source_artifacts: list[dict[str, Any]] = []
                for artifact_id in artifact_ids:
                    if not isinstance(artifact_id, str) or not artifact_id.strip():
                        continue
                    metadata = await self._get_accessible_content_ref_metadata(
                        artifact_id,
                        session.user_email,
                        scope_task_id=self._content_ref_scope_task_id(tool_call),
                        accessor_conversation_id=session.conversation_id,
                        accessor_agent_id=session.agent_id,
                        accessor_session_id=session.session_id,
                    )
                    source_artifacts.append(
                        {
                            "artifact_id": artifact_id,
                            "filename": metadata["filename"],
                            "mime_type": metadata["mime_type"],
                            "size_bytes": metadata["size_bytes"],
                        }
                    )
                arguments["source_artifacts"] = source_artifacts
        assets = arguments.get("assets") if tool_call.name == "document_generate" else None
        if isinstance(assets, list):
            sanitized_assets: list[dict[str, Any]] = []
            for raw in assets:
                if not isinstance(raw, dict):
                    continue
                item = dict(raw)
                item.pop("content_b64", None)
                if artifact_id := item.get("artifact_id"):
                    metadata = await self._get_accessible_content_ref_metadata(
                        str(artifact_id),
                        session.user_email,
                        scope_task_id=self._content_ref_scope_task_id(tool_call),
                        accessor_conversation_id=session.conversation_id,
                        accessor_agent_id=session.agent_id,
                        accessor_session_id=session.session_id,
                    )
                    item.setdefault("filename", metadata["filename"])
                    item.setdefault("mime_type", metadata["mime_type"])
                    item.setdefault("size_bytes", metadata["size_bytes"])
                sanitized_assets.append(item)
            arguments["assets"] = sanitized_assets
        arguments = await self._sanitize_artifact_value_refs_for_guardrails(
            arguments, session, tool_call
        )
        arguments = self._sanitize_sensitive_refs_for_guardrails(arguments, root=True)
        return tool_call.model_copy(update={"arguments": arguments})

    async def _prepare_local_tool_call(
        self,
        tool_call: ToolCall,
        session: SessionModel,
        agent: AgentDefinition,
        *,
        binary_transfers: bool = False,
    ) -> ToolCall:
        arguments = dict(tool_call.arguments)
        if tool_call.name == "artifact_publish":
            # Reject before the executor reads or uploads the file.
            published_artifact_purpose(arguments.get("purpose"))
            if "labels" in arguments:
                try:
                    validate_labels(arguments["labels"])
                except LabelError as exc:
                    raise ValueError(exc.message) from exc
                if arguments.get("draft") or str(arguments.get("supersedes") or "").startswith(
                    "drf_"
                ):
                    raise ValueError("labels apply to published documents, not drafts.")
        if tool_call.name == "artifact_publish" and str(
            arguments.get("supersedes") or ""
        ).startswith("art_"):
            from cognis.core.artifact_revisions import (
                ContentActor,
                inherit_artifact_revision_metadata,
            )

            if self._session_factory is None:
                raise ValueError("Artifact support not available")
            async with self._session_factory() as db:
                filename, mime_type, _ = await inherit_artifact_revision_metadata(
                    db,
                    ContentActor(
                        session.user_email,
                        session.agent_id,
                        session.conversation_id,
                        session.session_id,
                    ),
                    arguments["supersedes"],
                    filename=arguments.get("filename"),
                    mime_type=arguments.get("mime_type"),
                )
            arguments.update(filename=filename, mime_type=mime_type)
        if tool_call.name == "artifact_save" and (
            artifact_id := arguments.get("source_artifact_id")
        ):
            if binary_transfers and not str(artifact_id).startswith("drf_"):
                arguments["source_artifact_download"] = await self._binary_download_descriptor(
                    str(artifact_id), session, tool_call
                )
            else:
                content, mime_type, filename = await self._load_binary_content_ref(
                    str(artifact_id),
                    session.user_email,
                    scope_task_id=self._content_ref_scope_task_id(tool_call),
                    accessor_conversation_id=session.conversation_id,
                    accessor_agent_id=session.agent_id,
                    accessor_session_id=session.session_id,
                )
                arguments["source_artifact_content_b64"] = base64.b64encode(content).decode("ascii")
                arguments.setdefault("source_artifact_filename", filename)
                arguments.setdefault("source_artifact_mime_type", mime_type)
        if tool_call.name.startswith("office_") and (
            artifact_id := arguments.get("source_artifact_id")
        ):
            if binary_transfers:
                arguments["source_artifact_download"] = await self._binary_download_descriptor(
                    str(artifact_id), session, tool_call
                )
            else:
                content, mime_type, filename = await self._load_binary_content_ref(
                    str(artifact_id),
                    session.user_email,
                    scope_task_id=self._content_ref_scope_task_id(tool_call),
                    accessor_conversation_id=session.conversation_id,
                    accessor_agent_id=session.agent_id,
                    accessor_session_id=session.session_id,
                )
                arguments["source_artifact_content_b64"] = base64.b64encode(content).decode("ascii")
                arguments.setdefault("source_artifact_filename", filename)
                arguments.setdefault("source_artifact_mime_type", mime_type)
                arguments.setdefault("source_artifact_size_bytes", len(content))
        if tool_call.name == "document_generate" and (
            artifact_id := arguments.get("source_artifact_id")
        ):
            if binary_transfers:
                arguments["source_artifact_download"] = await self._binary_download_descriptor(
                    str(artifact_id), session, tool_call
                )
            else:
                arguments["source_artifact_content"] = await self._load_text_content_ref(
                    str(artifact_id),
                    session.user_email,
                    scope_task_id=self._content_ref_scope_task_id(tool_call),
                    accessor_conversation_id=session.conversation_id,
                    accessor_agent_id=session.agent_id,
                    accessor_session_id=session.session_id,
                )
        if tool_call.name == "browser_upload":
            arguments.pop("source_artifacts", None)
            artifact_ids = arguments.get("source_artifact_ids")
            if isinstance(artifact_ids, list):
                if len(artifact_ids) > _MAX_BROWSER_UPLOAD_FILES:
                    raise ValueError(
                        f"browser_upload supports at most {_MAX_BROWSER_UPLOAD_FILES} files per call"
                    )
                source_artifacts: list[dict[str, Any]] = []
                total_bytes = 0
                for artifact_id in artifact_ids:
                    if not isinstance(artifact_id, str) or not artifact_id.strip():
                        continue
                    if binary_transfers:
                        source_artifacts.append(
                            await self._binary_download_descriptor(artifact_id, session, tool_call)
                        )
                        continue
                    content, mime_type, filename = await self._load_binary_content_ref(
                        artifact_id,
                        session.user_email,
                        scope_task_id=self._content_ref_scope_task_id(tool_call),
                        accessor_conversation_id=session.conversation_id,
                        accessor_agent_id=session.agent_id,
                        accessor_session_id=session.session_id,
                    )
                    total_bytes += len(content)
                    if total_bytes > _MAX_BROWSER_UPLOAD_BYTES:
                        raise ValueError(
                            "browser_upload artifact payload is too large: "
                            f"{total_bytes} bytes exceeds {_MAX_BROWSER_UPLOAD_BYTES} bytes"
                        )
                    source_artifacts.append(
                        {
                            "artifact_id": artifact_id,
                            "filename": filename,
                            "mime_type": mime_type,
                            "content_b64": base64.b64encode(content).decode("ascii"),
                        }
                    )
                arguments[
                    "source_artifact_downloads" if binary_transfers else "source_artifacts"
                ] = source_artifacts
        assets = arguments.get("assets") if tool_call.name == "document_generate" else None
        if isinstance(assets, list):
            resolved_assets: list[dict[str, Any]] = []
            for raw in assets:
                if not isinstance(raw, dict):
                    continue
                item = dict(raw)
                if artifact_id := item.get("artifact_id"):
                    if binary_transfers:
                        descriptor = await self._binary_download_descriptor(
                            str(artifact_id), session, tool_call
                        )
                        item["artifact_download"] = descriptor
                        item.setdefault("mime_type", descriptor["mime_type"])
                        item.setdefault("filename", descriptor["filename"])
                        resolved_assets.append(item)
                        continue
                    content, mime_type, filename = await self._load_binary_content_ref(
                        str(artifact_id),
                        session.user_email,
                        scope_task_id=self._content_ref_scope_task_id(tool_call),
                        accessor_conversation_id=session.conversation_id,
                        accessor_agent_id=session.agent_id,
                        accessor_session_id=session.session_id,
                    )
                    item.setdefault("content_b64", base64.b64encode(content).decode("ascii"))
                    item.setdefault("mime_type", mime_type)
                    item.setdefault("filename", filename)
                resolved_assets.append(item)
            arguments["assets"] = resolved_assets
        arguments = await self._resolve_artifact_value_refs(arguments, session, tool_call)
        arguments = await self._resolve_sensitive_refs(arguments, session, agent, tool_call)
        return tool_call.model_copy(update={"arguments": arguments})

    def _content_ref_scope_task_id(self, tool_call: ToolCall) -> str | None:
        return continuation_scope_task_id(tool_call.runtime_metadata)

    def _sanitize_sensitive_refs_for_guardrails(self, value: Any, *, root: bool = False) -> Any:
        if isinstance(value, dict):
            if (
                not root
                and isinstance(value.get("value_ref"), str)
                and self._is_sensitive_value_ref(value["value_ref"])
            ):
                return "<resolved-at-execution>"
            sanitized: dict[str, Any] = {}
            for key, item in value.items():
                if key in {"auth_state", "value"} and (
                    isinstance(value.get("value_ref"), str)
                    and self._is_sensitive_value_ref(value["value_ref"])
                    or isinstance(value.get("auth_state_ref"), str)
                ):
                    sanitized[key] = "<resolved-at-execution>"
                elif key == "env" and isinstance(item, dict):
                    sanitized[key] = {
                        str(env_key): "<resolved-at-execution>"
                        if isinstance(env_value, str)
                        and (
                            env_value.startswith("$credential:")
                            or env_value.startswith("$auth_challenge:")
                        )
                        else self._sanitize_sensitive_refs_for_guardrails(env_value)
                        for env_key, env_value in item.items()
                    }
                else:
                    sanitized[key] = self._sanitize_sensitive_refs_for_guardrails(item)
            return sanitized
        if isinstance(value, list):
            return [self._sanitize_sensitive_refs_for_guardrails(item) for item in value]
        if isinstance(value, str) and (
            value.startswith("$credential:") or value.startswith("$auth_challenge:")
        ):
            return "<resolved-at-execution>"
        return value

    async def _sanitize_artifact_value_refs_for_guardrails(
        self,
        value: Any,
        session: SessionModel,
        tool_call: ToolCall,
    ) -> Any:
        """Resolve artifact value refs to bounded guardrails-safe metadata."""

        if isinstance(value, dict):
            return {
                str(key): await self._sanitize_artifact_value_refs_for_guardrails(
                    item, session, tool_call
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                await self._sanitize_artifact_value_refs_for_guardrails(item, session, tool_call)
                for item in value
            ]
        if not isinstance(value, str) or not value.startswith(_ARTIFACT_VALUE_REF_PREFIX):
            return value
        content_ref, field = self._parse_artifact_value_ref(value)
        metadata = await self._get_accessible_content_ref_metadata(
            content_ref,
            session.user_email,
            scope_task_id=self._content_ref_scope_task_id(tool_call),
            accessor_conversation_id=session.conversation_id,
            accessor_agent_id=session.agent_id,
            accessor_session_id=session.session_id,
        )
        if field == "filename":
            return metadata["filename"]
        if field == "mime_type":
            return metadata["mime_type"]
        if field == "size_bytes":
            return metadata["size_bytes"]
        if field in {"content_b64", "signed_url", "public_url"}:
            size = int(metadata.get("size_bytes") or 0)
            label = "artifact-content-b64" if field == "content_b64" else "artifact-public-url"
            return (
                f"<{label} resolved at execution: artifact_id={content_ref} "
                f"filename={metadata['filename']} mime_type={metadata['mime_type']} "
                f"size_bytes={size}>"
            )
        raise ValueError(f"Unsupported artifact value ref field: {field}")

    async def _resolve_artifact_value_refs(
        self,
        value: Any,
        session: SessionModel,
        tool_call: ToolCall,
    ) -> Any:
        """Resolve exact-string artifact value refs in arbitrary tool arguments."""

        if isinstance(value, dict):
            return {
                str(key): await self._resolve_artifact_value_refs(item, session, tool_call)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                await self._resolve_artifact_value_refs(item, session, tool_call) for item in value
            ]
        if not isinstance(value, str) or not value.startswith(_ARTIFACT_VALUE_REF_PREFIX):
            return value
        content_ref, field = self._parse_artifact_value_ref(value)
        scope_task_id = self._content_ref_scope_task_id(tool_call)
        if field == "content_b64":
            content, _mime_type, _filename = await self._load_binary_content_ref(
                content_ref,
                session.user_email,
                scope_task_id=scope_task_id,
                accessor_conversation_id=session.conversation_id,
                accessor_agent_id=session.agent_id,
                accessor_session_id=session.session_id,
            )
            if len(content) > _MAX_ARTIFACT_VALUE_REF_BYTES:
                raise ValueError(
                    "Artifact value ref payload is too large: "
                    f"{len(content)} bytes exceeds {_MAX_ARTIFACT_VALUE_REF_BYTES} bytes"
                )
            return base64.b64encode(content).decode("ascii")
        if field in {"filename", "mime_type", "size_bytes"}:
            metadata = await self._get_accessible_content_ref_metadata(
                content_ref,
                session.user_email,
                scope_task_id=scope_task_id,
                accessor_conversation_id=session.conversation_id,
                accessor_agent_id=session.agent_id,
                accessor_session_id=session.session_id,
            )
            return metadata[field]
        if field in {"signed_url", "public_url"}:
            return await self._get_content_ref_public_url(
                content_ref,
                session.user_email,
                scope_task_id=scope_task_id,
                accessor_conversation_id=session.conversation_id,
                accessor_agent_id=session.agent_id,
                accessor_session_id=session.session_id,
            )
        raise ValueError(f"Unsupported artifact value ref field: {field}")

    async def _prepare_intaris_mcp_tool_call(
        self,
        tool_call: ToolCall,
        session: SessionModel,
    ) -> ToolCall:
        arguments = await self._resolve_artifact_value_refs(tool_call.arguments, session, tool_call)
        return tool_call.model_copy(update={"arguments": arguments})

    @staticmethod
    def _parse_artifact_value_ref(ref: str) -> tuple[str, str]:
        raw = ref[len(_ARTIFACT_VALUE_REF_PREFIX) :].strip()
        if "." not in raw:
            raise ValueError("Artifact value ref must use $artifact:<artifact_id>.<field> syntax")
        content_ref, field = raw.rsplit(".", 1)
        content_ref = content_ref.strip()
        field = field.strip()
        if not content_ref:
            raise ValueError("Artifact value ref is missing artifact_id")
        if field not in _ARTIFACT_VALUE_REF_FIELDS:
            supported = ", ".join(sorted(_ARTIFACT_VALUE_REF_FIELDS))
            raise ValueError(
                f"Unsupported artifact value ref field: {field} (expected {supported})"
            )
        return content_ref, field

    async def _resolve_sensitive_refs(
        self,
        arguments: dict[str, Any],
        session: SessionModel,
        agent: AgentDefinition,
        tool_call: ToolCall,
    ) -> dict[str, Any]:
        resolved = dict(arguments)
        value_ref = resolved.get("value_ref")
        if isinstance(value_ref, str) and self._is_sensitive_value_ref(value_ref):
            value = await self._resolve_value_ref(
                value_ref.strip(),
                session=session,
                agent=agent,
                tool_call=tool_call,
                challenge_payload=resolved.get("auth_challenge")
                if isinstance(resolved.get("auth_challenge"), dict)
                else None,
            )
            resolved["value"] = str(value)
        elif isinstance(value_ref, str) and not value_ref.strip():
            resolved.pop("value_ref", None)
        args = resolved.get("args")
        if tool_call.name == "browser_eval" and isinstance(args, list):
            resolved["args"] = [
                await self._resolve_nested_sensitive_refs(
                    item, session=session, agent=agent, tool_call=tool_call
                )
                for item in args
            ]
        auth_state_ref_raw = resolved.get("auth_state_ref")
        if isinstance(auth_state_ref_raw, str) and auth_state_ref_raw.strip():
            if self.credentials_provider is None:
                raise CredentialAccessError(
                    "credentials_unavailable",
                    "Credential resolution not available for auth_state_ref.",
                    hint=_AUTH_STATE_KIND_HINT,
                )
            auth_state_ref = auth_state_ref_raw.strip()
            cred = await self._resolve_credential_value(auth_state_ref, session, agent)
            credential_id = auth_state_ref[len("$credential:") :].split(".", 1)[0]
            record = await self.credentials_provider.get_credential(
                credential_id, session.user_email
            )
            if record is None or record.kind != "browser_storage_state":
                raise CredentialAccessError(
                    "credential_wrong_kind",
                    "auth_state_ref must reference a browser_storage_state credential",
                    credential_id=credential_id,
                    hint=_AUTH_STATE_KIND_HINT,
                )
            target_url = str(resolved.get("url", ""))
            origin = str((record.metadata or {}).get("origin") or "")
            if not origin:
                raise CredentialAccessError(
                    "credential_origin_missing",
                    "auth_state_ref is missing a bound origin",
                    credential_id=credential_id,
                )
            origin_parts = urlparse(origin)
            target_parts = urlparse(target_url)
            if (
                not target_url
                or origin_parts.scheme != target_parts.scheme
                or (origin_parts.hostname or "") != (target_parts.hostname or "")
                or (origin_parts.port or _default_port(origin_parts.scheme))
                != (target_parts.port or _default_port(target_parts.scheme))
            ):
                raise CredentialAccessError(
                    "credential_origin_mismatch",
                    "auth_state_ref origin does not match target URL",
                    credential_id=credential_id,
                )
            if isinstance(cred.value, dict):
                if isinstance(cred.value.get("storage_state"), dict):
                    resolved["auth_state"] = cred.value["storage_state"]
                else:
                    resolved["auth_state"] = cred.value
        elif isinstance(auth_state_ref_raw, str):
            resolved.pop("auth_state_ref", None)
        env = resolved.get("env")
        if isinstance(env, dict):
            new_env: dict[str, Any] = {}
            for key, value in env.items():
                if isinstance(value, str) and value.startswith("$credential:"):
                    cred = await self._resolve_credential_value(value, session, agent)
                    new_env[str(key)] = str(cred.value)
                elif isinstance(value, str) and value.startswith("$auth_challenge:"):
                    new_env[str(key)] = str(
                        await self._resolve_auth_challenge_value_ref(
                            value,
                            session=session,
                            agent=agent,
                            tool_call=tool_call,
                            challenge_payload=None,
                        )
                    )
                else:
                    new_env[str(key)] = value
            resolved["env"] = new_env
        return resolved

    async def _resolve_nested_sensitive_refs(
        self,
        value: Any,
        *,
        session: SessionModel,
        agent: AgentDefinition,
        tool_call: ToolCall,
    ) -> Any:
        if isinstance(value, dict):
            value_ref = value.get("value_ref")
            if isinstance(value_ref, str) and self._is_sensitive_value_ref(value_ref):
                return await self._resolve_value_ref(
                    value_ref.strip(),
                    session=session,
                    agent=agent,
                    tool_call=tool_call,
                    challenge_payload=value.get("auth_challenge")
                    if isinstance(value.get("auth_challenge"), dict)
                    else None,
                )
            return {
                str(key): await self._resolve_nested_sensitive_refs(
                    item, session=session, agent=agent, tool_call=tool_call
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                await self._resolve_nested_sensitive_refs(
                    item, session=session, agent=agent, tool_call=tool_call
                )
                for item in value
            ]
        return value

    @staticmethod
    def _is_sensitive_value_ref(ref: str) -> bool:
        return ref.strip().startswith(_SENSITIVE_VALUE_REF_PREFIXES)

    async def _resolve_value_ref(
        self,
        ref: str,
        *,
        session: SessionModel,
        agent: AgentDefinition,
        tool_call: ToolCall,
        challenge_payload: dict[str, Any] | None = None,
    ) -> Any:
        if ref.startswith("$auth_challenge:"):
            return await self._resolve_auth_challenge_value_ref(
                ref,
                session=session,
                agent=agent,
                tool_call=tool_call,
                challenge_payload=challenge_payload,
            )
        cred = await self._resolve_credential_value(ref, session, agent)
        return cred.value

    async def _resolve_auth_challenge_value_ref(
        self,
        ref: str,
        *,
        session: SessionModel,
        agent: AgentDefinition,  # noqa: ARG002
        tool_call: ToolCall,
        challenge_payload: dict[str, Any] | None,
    ) -> Any:
        if self.notification_service is None or self.pause_waiter is None:
            raise CredentialAccessError(
                "auth_challenge_unavailable",
                "Auth challenge resolution is not available for this tool call.",
            )
        if session.delegation_mode == SIDE_THREAD_DELEGATION_MODE:
            # A side thread is an unattended private aside: it never opens an
            # interactive sign-in, whose notification would reach the parent chat.
            raise CredentialAccessError(
                "auth_challenge_unavailable",
                "This tool needs interactive authorization, which side threads cannot "
                "request. Authorize it in the main chat first.",
            )
        raw = ref[len("$auth_challenge:") :]
        challenge_id, field = raw, "response"
        if "." in raw:
            challenge_id, field = raw.split(".", 1)
        challenge_id = challenge_id.strip() or "auth_challenge"
        field = field.strip() or "response"
        payload = dict(challenge_payload or {})
        try:
            timeout_seconds = int(payload.get("timeout_seconds") or 180)
        except (TypeError, ValueError) as exc:
            raise CredentialAccessError(
                "auth_challenge_invalid",
                "Auth challenge timeout_seconds must be an integer.",
            ) from exc
        timeout_seconds = max(1, min(timeout_seconds, 600))
        payload.setdefault("kind", "otp_code" if field == "code" else "manual_continue")
        payload.setdefault("label", challenge_id.replace("_", " ").strip().title())
        payload.setdefault("message", "Authentication is required to continue.")
        payload.setdefault(
            "required_fields", [field] if field not in {"response", "completed"} else []
        )
        payload["expires_at"] = (datetime.now(UTC) + timedelta(seconds=timeout_seconds)).isoformat()
        pause_id = f"auth_{uuid.uuid4().hex[:12]}"
        metadata = dict(tool_call.runtime_metadata or {})
        await self.notification_service.create(
            notification_type="auth_challenge",
            user_email=session.user_email,
            conversation_id=session.conversation_id,
            task_id=metadata.get("task_id") if isinstance(metadata.get("task_id"), str) else None,
            step_name=metadata.get("step_name")
            if isinstance(metadata.get("step_name"), str)
            else None,
            step_run_id=metadata.get("step_run_id")
            if isinstance(metadata.get("step_run_id"), str)
            else None,
            session_id=session.session_id,
            notification_id=pause_id,
            payload=payload,
        )
        try:
            resolution = await self.notification_service.wait_for_resolution(
                pause_id, timeout=float(timeout_seconds)
            )
        except TimeoutError as exc:
            if self.notification_service is not None:
                await self.notification_service.mark_orphaned(pause_id, reason="timeout")
            raise CredentialAccessError(
                "auth_challenge_timeout",
                "Authentication challenge timed out.",
            ) from exc
        except asyncio.CancelledError:
            # This tool owns the wait; cancelling it must retire the challenge.
            await asyncio.shield(
                self.notification_service.mark_orphaned(
                    pause_id, reason="cancelled", include_resolving=True
                )
            )
            raise
        if resolution.decision in {"cancel", "deny"}:
            raise CredentialAccessError(
                "auth_challenge_cancelled",
                "Authentication challenge was cancelled.",
            )
        response_payload = resolution.data.get("response_payload")
        if isinstance(response_payload, dict) and response_payload.get(field) is not None:
            return response_payload[field]
        if resolution.data.get(field) is not None:
            return resolution.data[field]
        if resolution.data.get("response") is not None:
            return resolution.data["response"]
        response_ref = resolution.data.get("response_ref")
        if isinstance(response_ref, str) and response_ref.startswith("$credential:"):
            cred = await self._resolve_credential_value(response_ref, session, agent)
            return cred.value
        if resolution.data.get("challenge_completed") is True:
            return ""
        raise CredentialAccessError(
            "auth_challenge_missing_response",
            "Authentication challenge did not provide the requested response.",
        )

    async def _resolve_credential_value(
        self, ref: str, session: SessionModel, agent: AgentDefinition
    ) -> CredentialResolution:
        if self.credentials_provider is None:
            raise ValueError("Credential resolution not available")
        resolution = await self.credentials_provider.resolve_ref(
            ref, agent=agent, user_email=session.user_email
        )
        return cast(CredentialResolution, resolution)

    async def _persist_browser_auth_state_if_needed(
        self, result: ToolResult, session: SessionModel, agent: AgentDefinition
    ) -> ToolResult:
        if self.credentials_provider is None or not isinstance(result.metadata, dict):
            return result
        auth_state = result.metadata.get("browser_auth_state")
        if not isinstance(auth_state, dict):
            return result
        credential_id = str(auth_state.get("credential_id", "")).strip()
        label = str(auth_state.get("label", "")).strip()
        payload = auth_state.get("payload")
        if not credential_id or not label or not isinstance(payload, dict):
            return result.model_copy(
                update={
                    "metadata": {
                        k: v for k, v in result.metadata.items() if k != "browser_auth_state"
                    }
                }
            )
        allowed = set(agent.permissions.allowed_credentials if agent.permissions else [])
        existing = None
        get_credential = getattr(self.credentials_provider, "get_credential", None)
        if callable(get_credential):
            existing = await get_credential(credential_id, session.user_email)
        if existing is not None and credential_id not in allowed:
            raise CredentialAccessError(
                "credential_not_allowed",
                f"Credential not allowed for agent: {credential_id}",
                credential_id=credential_id,
            )
        created = await self.credentials_provider.upsert_credential(
            credential_id=credential_id,
            user_email=session.user_email,
            kind=str(auth_state.get("kind", "browser_storage_state")),
            label=label,
            payload=payload,
            metadata=auth_state.get("metadata")
            if isinstance(auth_state.get("metadata"), dict)
            else {},
            description="Saved browser authentication state",
        )
        grant_credential_to_agent_definition(agent, created.credential_id)
        granted = False
        if self._session_factory is not None:
            async with self._session_factory() as db:
                granted = await grant_credential_to_agent(
                    db,
                    agent_id=agent.agent_id,
                    credential_id=created.credential_id,
                    owner_email=session.user_email,
                )
                if granted:
                    await db.commit()
        next_metadata = {k: v for k, v in result.metadata.items() if k != "browser_auth_state"}
        next_metadata["saved_credential_id"] = created.credential_id
        next_metadata["credential_granted_to_agent"] = True
        if granted:
            next_metadata["agent_permissions_updated"] = True
        return result.model_copy(
            update={
                "metadata": next_metadata,
                "output": f"Saved browser auth state as credential '{created.credential_id}'.",
            }
        )

    def _credential_error_result(self, exc: CredentialAccessError) -> ToolResult:
        metadata: dict[str, Any] = {"code": exc.code, "recoverable": True}
        if exc.credential_id:
            metadata["credential_id"] = exc.credential_id
        if exc.field:
            metadata["field"] = exc.field
        if exc.hint:
            metadata["hint"] = exc.hint
        output = exc.message if not exc.hint else f"{exc.message} Hint: {exc.hint}"
        return ToolResult(output=output, is_error=True, metadata=metadata)

    @staticmethod
    def _runtime_access_from_tool_call(tool_call: ToolCall) -> RuntimeAccessContext | None:
        raw = tool_call.runtime_metadata.get("runtime_access")
        if not isinstance(raw, dict):
            return None
        return RuntimeAccessContext(
            user_email=raw.get("user_email") if isinstance(raw.get("user_email"), str) else None,
            agent_id=raw.get("agent_id") if isinstance(raw.get("agent_id"), str) else None,
            agent_owner_email=raw.get("agent_owner_email")
            if isinstance(raw.get("agent_owner_email"), str)
            else None,
            agent_type=str(raw.get("agent_type") or "primary"),
            session_id=raw.get("session_id") if isinstance(raw.get("session_id"), str) else None,
            conversation_id=raw.get("conversation_id")
            if isinstance(raw.get("conversation_id"), str)
            else None,
            task_id=raw.get("task_id") if isinstance(raw.get("task_id"), str) else None,
            step_name=raw.get("step_name") if isinstance(raw.get("step_name"), str) else None,
            step_run_id=raw.get("step_run_id") if isinstance(raw.get("step_run_id"), str) else None,
            parent_session_id=raw.get("parent_session_id")
            if isinstance(raw.get("parent_session_id"), str)
            else None,
            delegation_mode=raw.get("delegation_mode")
            if isinstance(raw.get("delegation_mode"), str)
            else None,
            workflow_step=bool(raw.get("workflow_step")),
            interaction_mode=raw.get("interaction_mode")
            if isinstance(raw.get("interaction_mode"), str)
            else None,
            session_policy=raw.get("session_policy")
            if isinstance(raw.get("session_policy"), dict)
            else None,
            control_surface=raw.get("control_surface")
            if isinstance(raw.get("control_surface"), str)
            else None,
        )

    async def _load_text_content_ref(
        self,
        artifact_id: str,
        user_email: str,
        *,
        scope_task_id: str | None = None,
        accessor_conversation_id: str | None = None,
        accessor_agent_id: str | None = None,
        accessor_session_id: str | None = None,
    ) -> str:
        if is_deliverable_ref(artifact_id):
            if self._session_factory is None or self.artifact_store is None:
                raise ValueError("Artifact support not available")
            async with self._session_factory() as db_session:
                ref = await get_accessible_deliverable_ref(
                    db_session,
                    self.artifact_store,
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            if ref is None:
                raise await self._unavailable_content_error(
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            await record_deliverable_access(self._session_factory, ref)
            note_content_access("deliverable", ref.artifact_id, "agent")
            from cognis.core.content_refs import deliverable_authoring_source

            return deliverable_authoring_source(ref).content_bytes.decode("utf-8")
        row = await self._get_accessible_artifact_record(
            artifact_id,
            user_email,
            conversation_id=accessor_conversation_id,
            agent_id=accessor_agent_id,
            session_id=accessor_session_id,
        )
        if self.artifact_store is None:
            raise ValueError("Artifact support not available")
        content, _ = await self.artifact_store.async_load(
            row.namespace, row.object_id, row.filename
        )
        note_content_access("artifact", row.artifact_id, "agent")
        return str(content.decode("utf-8", errors="replace"))

    async def _binary_download_descriptor(
        self, artifact_id: str, session: SessionModel, tool_call: ToolCall
    ) -> dict[str, Any]:
        """Authorize before exposing a streaming read capability to an executor."""
        from cognis.transfers.models import DownloadDescriptor

        scope = {
            "scope_task_id": self._content_ref_scope_task_id(tool_call),
            "accessor_conversation_id": session.conversation_id,
            "accessor_agent_id": session.agent_id,
            "accessor_session_id": session.session_id,
        }
        if is_deliverable_ref(artifact_id):
            from cognis.core.content_refs import deliverable_authoring_source

            assert self._session_factory is not None
            async with self._session_factory() as db_session:
                ref = await get_accessible_deliverable_ref(
                    db_session, self.artifact_store, artifact_id, session.user_email, **scope
                )
            if ref is None:
                raise await self._unavailable_content_error(
                    artifact_id, session.user_email, **scope
                )
            await record_deliverable_access(self._session_factory, ref)
            note_content_access("deliverable", ref.artifact_id, "agent")
            source = deliverable_authoring_source(ref)
            return DownloadDescriptor(
                url=build_deliverable_public_url(self.artifact_store, source, ttl_seconds=1800),
                filename=source.filename,
                mime_type=source.mime_type,
                size_bytes=source.size_bytes,
                sha256=hashlib.sha256(source.content_bytes).hexdigest(),
            ).model_dump()
        metadata = await self._get_accessible_content_ref_metadata(
            artifact_id, session.user_email, **scope
        )
        url = await self._get_content_ref_public_url(
            artifact_id, session.user_email, ttl_seconds=1800, **scope
        )
        content_hash = None
        if not is_deliverable_ref(artifact_id):
            row = await self._get_accessible_artifact_record(
                artifact_id,
                session.user_email,
                conversation_id=session.conversation_id,
                agent_id=session.agent_id,
                session_id=session.session_id,
            )
            content_hash = row.content_hash
        return DownloadDescriptor(
            url=url,
            filename=metadata["filename"],
            mime_type=metadata["mime_type"],
            size_bytes=metadata["size_bytes"],
            sha256=content_hash,
        ).model_dump()

    async def _load_binary_content_ref(
        self,
        artifact_id: str,
        user_email: str,
        *,
        scope_task_id: str | None = None,
        accessor_conversation_id: str | None = None,
        accessor_agent_id: str | None = None,
        accessor_session_id: str | None = None,
    ) -> tuple[bytes, str, str]:
        if artifact_id.startswith("drf_"):
            if self._session_factory is None:
                raise ValueError("Draft storage is unavailable.")
            from cognis.core.artifact_revisions import ContentActor
            from cognis.core.content_refs import get_private_draft_ref

            async with self._session_factory() as db:
                draft = await get_private_draft_ref(
                    db,
                    artifact_id,
                    ContentActor(
                        user_email, accessor_agent_id, accessor_conversation_id, accessor_session_id
                    ),
                )
            return draft.content, draft.mime_type, draft.filename
        if is_deliverable_ref(artifact_id):
            if self._session_factory is None or self.artifact_store is None:
                raise ValueError("Artifact support not available")
            async with self._session_factory() as db_session:
                ref = await get_accessible_deliverable_ref(
                    db_session,
                    self.artifact_store,
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            if ref is None:
                raise await self._unavailable_content_error(
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            await record_deliverable_access(self._session_factory, ref)
            note_content_access("deliverable", ref.artifact_id, "agent")
            return ref.content_bytes, ref.mime_type, ref.filename
        row = await self._get_accessible_artifact_record(
            artifact_id,
            user_email,
            conversation_id=accessor_conversation_id,
            agent_id=accessor_agent_id,
            session_id=accessor_session_id,
        )
        if self.artifact_store is None:
            raise ValueError("Artifact support not available")
        content, mime_type = await self.artifact_store.async_load(
            row.namespace, row.object_id, row.filename
        )
        note_content_access("artifact", row.artifact_id, "agent")
        return content, mime_type, row.filename

    async def _get_accessible_content_ref_metadata(
        self,
        artifact_id: str,
        user_email: str,
        *,
        scope_task_id: str | None = None,
        accessor_conversation_id: str | None = None,
        accessor_agent_id: str | None = None,
        accessor_session_id: str | None = None,
    ) -> dict[str, Any]:
        if artifact_id.startswith("drf_"):
            if self._session_factory is None:
                raise ValueError("Draft storage is unavailable.")
            from cognis.core.artifact_revisions import ContentActor
            from cognis.core.content_refs import get_private_draft_ref
            from cognis.core.document_drafts import draft_facts

            async with self._session_factory() as db:
                draft = await get_private_draft_ref(
                    db,
                    artifact_id,
                    ContentActor(
                        user_email, accessor_agent_id, accessor_conversation_id, accessor_session_id
                    ),
                )
                return await draft_facts(db, draft)
        if is_deliverable_ref(artifact_id):
            if self._session_factory is None or self.artifact_store is None:
                raise ValueError("Artifact support not available")
            async with self._session_factory() as db_session:
                ref = await get_accessible_deliverable_ref(
                    db_session,
                    self.artifact_store,
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            if ref is None:
                raise await self._unavailable_content_error(
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            await record_deliverable_access(self._session_factory, ref)
            return {
                "filename": ref.filename,
                "mime_type": ref.mime_type,
                "size_bytes": ref.size_bytes,
            }
        row = await self._get_accessible_artifact_record(
            artifact_id,
            user_email,
            conversation_id=accessor_conversation_id,
            agent_id=accessor_agent_id,
            session_id=accessor_session_id,
        )
        return {
            "filename": row.filename,
            "mime_type": row.mime_type,
            "size_bytes": row.size_bytes,
        }

    async def _get_content_ref_public_url(
        self,
        artifact_id: str,
        user_email: str,
        *,
        scope_task_id: str | None = None,
        accessor_conversation_id: str | None = None,
        accessor_agent_id: str | None = None,
        accessor_session_id: str | None = None,
        ttl_seconds: int = 3600,
    ) -> str:
        if self.artifact_store is None:
            raise ValueError("Artifact support not available")
        ttl_seconds = max(60, min(int(ttl_seconds), 604800))
        if is_deliverable_ref(artifact_id):
            if self._session_factory is None:
                raise ValueError("Artifact support not available")
            async with self._session_factory() as db_session:
                ref = await get_accessible_deliverable_ref(
                    db_session,
                    self.artifact_store,
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            if ref is None:
                raise await self._unavailable_content_error(
                    artifact_id,
                    user_email,
                    scope_task_id=scope_task_id,
                    accessor_conversation_id=accessor_conversation_id,
                    accessor_agent_id=accessor_agent_id,
                    accessor_session_id=accessor_session_id,
                )
            await record_deliverable_access(self._session_factory, ref)
            note_content_access("deliverable", ref.artifact_id, "agent")
            return build_deliverable_public_url(
                self.artifact_store,
                ref,
                ttl_seconds=ttl_seconds,
            )
        row = await self._get_accessible_artifact_record(
            artifact_id,
            user_email,
            conversation_id=accessor_conversation_id,
            agent_id=accessor_agent_id,
            session_id=accessor_session_id,
        )
        url = await self.artifact_store.async_get_public_url(
            row.namespace,
            row.object_id,
            row.filename,
            ttl_seconds=ttl_seconds,
        )
        note_content_access("artifact", row.artifact_id, "agent")
        return str(url)

    async def _load_text_artifact(self, artifact_id: str, user_email: str) -> str:
        if self.artifact_store is None:
            raise ValueError("Artifact support not available")
        row = await self._get_accessible_artifact_record(artifact_id, user_email)
        content, _content_type = await self.artifact_store.async_load(
            row.namespace, row.object_id, row.filename
        )
        return str(content.decode("utf-8", errors="replace"))

    async def _load_binary_artifact(
        self,
        artifact_id: str,
        user_email: str,
        *,
        conversation_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
    ) -> tuple[bytes, str, str]:
        if self.artifact_store is None:
            raise ValueError("Artifact support not available")
        row = await self._get_accessible_artifact_record(
            artifact_id,
            user_email,
            conversation_id=conversation_id,
            agent_id=agent_id,
            session_id=session_id,
        )
        content, content_type = await self.artifact_store.async_load(
            row.namespace, row.object_id, row.filename
        )
        note_content_access("artifact", row.artifact_id, "agent")
        return content, content_type, row.filename

    async def _get_accessible_artifact_record(
        self,
        artifact_id: str,
        user_email: str,
        *,
        conversation_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
    ) -> Any:
        if self._session_factory is None:
            raise ValueError("Artifact support not available")
        async with self._session_factory() as db_session:
            row = await get_artifact_record(db_session, artifact_id)
            from cognis.core.artifact_access import artifact_authorized_for_conversation

            authorized = await artifact_authorized_for_conversation(
                db_session,
                artifact=row,
                owner_email=user_email,
                conversation_id=conversation_id,
                agent_id=agent_id,
                session_id=session_id,
            )
        if not authorized:
            raise await self._unavailable_content_error(
                artifact_id,
                user_email,
                accessor_conversation_id=conversation_id,
                accessor_agent_id=agent_id,
                accessor_session_id=session_id,
            )
        return row

    async def _unavailable_content_error(
        self,
        artifact_id: str,
        user_email: str,
        *,
        scope_task_id: str | None = None,
        accessor_conversation_id: str | None = None,
        accessor_agent_id: str | None = None,
        accessor_session_id: str | None = None,
    ) -> ValueError:
        from cognis.core.artifact_access import unavailable_content_message

        return ValueError(
            await unavailable_content_message(
                self._session_factory,
                artifact_id,
                user_email=user_email,
                agent_id=accessor_agent_id,
                conversation_id=accessor_conversation_id,
                session_id=accessor_session_id,
                scope_task_id=scope_task_id,
            )
        )

    @staticmethod
    def _artifact_row_expired(row: Any) -> bool:
        expires_at = getattr(row, "expires_at", None)
        if expires_at is None:
            return False
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return bool(expires_at <= datetime.now(UTC))

    async def _materialize_inline_attachments(
        self,
        result: ToolResult,
        session: SessionModel,
        tool_name: str,
        *,
        arguments: dict[str, Any] | None = None,
        call_id: str | None = None,
        write_participant: ArtifactWriteParticipant | None = None,
    ) -> ToolResult:
        if tool_name == "artifact_publish" and result.metadata:
            # Result-scoped identity follows the existing publication transaction;
            # this adds no I/O, retry, lock, or cancellation owner.
            metadata = dict(result.metadata)
            metadata.pop("artifact_id", None)
            result = result.model_copy(update={"metadata": metadata})
        if not result.attachments or self.artifact_store is None or self._session_factory is None:
            return result
        if tool_name == "artifact_publish" and (
            (arguments or {}).get("draft")
            or str((arguments or {}).get("supersedes") or "").startswith("drf_")
        ):
            from cognis.core.artifact_revisions import ContentActor
            from cognis.core.binary_transfers import BinaryTransferService
            from cognis.core.document_drafts import edit_draft
            from cognis.transfers.models import TransferReceipt

            if (arguments or {}).get("allow_comments"):
                return ToolResult(output="Drafts cannot have comment links.", is_error=True)
            raw = result.attachments[0]
            staged = None
            content = None
            if "transfer_receipt" in raw:
                if call_id is None:
                    raise ValueError("A binary receipt requires its originating call")
                staged = await BinaryTransferService(
                    self._session_factory, self.artifact_store
                ).claim(
                    TransferReceipt.model_validate(raw["transfer_receipt"]),
                    owner_email=session.user_email,
                    session_id=session.session_id,
                    call_id=call_id,
                )
            else:
                content = base64.b64decode(raw["content_b64"])
            try:
                payload = await edit_draft(
                    session_factory=self._session_factory,
                    artifact_store=self.artifact_store,
                    actor=ContentActor(
                        session.user_email,
                        session.agent_id,
                        session.conversation_id,
                        session.session_id,
                    ),
                    arguments={
                        **(arguments or {}),
                        "filename": raw.get("filename"),
                        "mime_type": raw.get("mime_type"),
                    },
                    content=content,
                    staged=staged,
                    transaction_participant=write_participant,
                    source_tool_call_id=call_id,
                )
            except DeliverableRevisionError as exc:
                payload = exc.to_tool_result()
                return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)
            return ToolResult(output=json.dumps(payload), metadata=payload)
        changed = False
        published_artifact_id: str | None = None
        materialized: list[dict[str, Any]] = []
        for raw in result.attachments:
            if isinstance(raw, dict) and "transfer_receipt" in raw:
                from cognis.core.binary_transfers import BinaryTransferService
                from cognis.transfers.models import TransferReceipt

                if call_id is None:
                    raise ValueError("A binary receipt requires its originating call")
                staged = await BinaryTransferService(
                    self._session_factory, self.artifact_store
                ).claim(
                    TransferReceipt.model_validate(raw["transfer_receipt"]),
                    owner_email=session.user_email,
                    session_id=session.session_id,
                    call_id=call_id,
                )
                try:
                    materialized.append(
                        await self._publish_artifact_document(
                            raw,
                            session,
                            arguments or {},
                            staged=staged,
                            source_tool_call_id=call_id,
                            write_participant=write_participant,
                        )
                        if tool_name == "artifact_publish"
                        else await self._persist_inline_attachment(
                            raw, session, tool_name, staged=staged
                        )
                    )
                except DeliverableRevisionError as exc:
                    payload = exc.to_tool_result()
                    return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)
                if (
                    tool_name == "artifact_publish"
                    and not result.is_error
                    and published_artifact_id is None
                ):
                    published_artifact_id = materialized[-1]["artifact_id"]
                changed = True
                continue
            if (
                not isinstance(raw, dict)
                or "content_b64" not in raw
                or (raw.get("artifact_id") and tool_name != "artifact_publish")
            ):
                materialized.append(raw)
                continue
            changed = True
            if tool_name == "artifact_publish":
                try:
                    materialized.append(
                        await self._publish_artifact_document(
                            raw,
                            session,
                            arguments or {},
                            source_tool_call_id=call_id,
                            write_participant=write_participant,
                        )
                    )
                except DeliverableRevisionError as exc:
                    # Rejected publish: nothing was stored (see artifact_revisions).
                    payload = exc.to_tool_result()
                    return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)
                if not result.is_error and published_artifact_id is None:
                    published_artifact_id = materialized[-1]["artifact_id"]
                continue
            materialized.append(await self._persist_inline_attachment(raw, session, tool_name))
        enriched_output = self._enrich_attachment_output(result.output, materialized)
        attachment_anchors = self._attachment_output_anchors(enriched_output, materialized)
        next_metadata = dict(result.metadata or {})
        if published_artifact_id is not None:
            next_metadata["artifact_id"] = published_artifact_id
        if attachment_anchors:
            existing_anchors = next_metadata.get("output_anchors")
            merged_anchors = list(existing_anchors) if isinstance(existing_anchors, list) else []
            seen_anchor_names = {
                item.get("anchor")
                for item in merged_anchors
                if isinstance(item, dict) and isinstance(item.get("anchor"), str)
            }
            for anchor in attachment_anchors:
                if anchor["anchor"] not in seen_anchor_names:
                    merged_anchors.append(anchor)
                    seen_anchor_names.add(anchor["anchor"])
            next_metadata["output_anchors"] = merged_anchors
        metadata_changed = next_metadata != (result.metadata or {})
        if not changed and enriched_output == result.output and not metadata_changed:
            return result
        return result.model_copy(
            update={
                "attachments": materialized,
                "output": enriched_output,
                "metadata": next_metadata,
            }
        )

    async def _publish_artifact_document(
        self,
        raw: dict[str, Any],
        session: SessionModel,
        arguments: dict[str, Any],
        *,
        staged: Any = None,
        source_tool_call_id: str | None = None,
        write_participant: ArtifactWriteParticipant | None = None,
    ) -> dict[str, Any]:
        """Persist an executor-published file as a (revisioned) artifact document."""

        from cognis.core.artifact_revisions import ContentActor, write_artifact_document

        if self.artifact_store is None or self._session_factory is None:
            raise ValueError("Artifact support not available")
        content_b64 = raw.get("content_b64")
        content = None
        if staged is None:
            if not isinstance(content_b64, str):
                raise ValueError("Inline attachment missing content_b64")
            content = base64.b64decode(content_b64)
        mime_type = (
            staged.mime_type
            if staged is not None
            else str(raw.get("mime_type") or "application/octet-stream")
        )
        filename = (
            staged.filename
            if staged is not None
            else sanitize_artifact_filename(str(raw.get("filename") or "attachment"))
        )
        kind = _kind_for_mime_type(mime_type)

        def _optional(name: str) -> str | None:
            value = arguments.get(name)
            return value.strip() if isinstance(value, str) and value.strip() else None

        if "labels" in arguments:
            from cognis.tools.builtin.artifact_tools import labels_write_participant

            # Validated before the executor read the file (_prepare_local_tool_call).
            write_participant = labels_write_participant(
                validate_labels(arguments["labels"]),
                user_email=session.user_email,
                agent_id=session.agent_id,
                inner=write_participant,
            )
        row, view = await write_artifact_document(
            session_factory=self._session_factory,
            artifact_store=self.artifact_store,
            actor=ContentActor(
                user_email=session.user_email,
                agent_id=session.agent_id,
                conversation_id=session.conversation_id,
                session_id=session.session_id,
            ),
            content=content,
            filename=filename,
            mime_type=mime_type,
            kind=None if _optional("supersedes") else kind.value,
            purpose=published_artifact_purpose(arguments.get("purpose")),
            supersedes=_optional("supersedes"),
            project_id=_optional("project_id"),
            staged=staged,
            source_tool_call_id=source_tool_call_id,
            transaction_participant=write_participant,
        )
        if is_deliverable_ref(row.artifact_id):
            from cognis.core.content_refs import get_deliverable_ref_unscoped

            async with self._session_factory() as db_session:
                ref = await get_deliverable_ref_unscoped(
                    db_session, self.artifact_store, row.artifact_id
                )
            if ref is None:
                raise ValueError("Published deliverable is unavailable.")
            url = build_deliverable_public_url(self.artifact_store, ref, ttl_seconds=1800)
            filename, mime_type = row.filename, row.mime_type
        else:
            url = await self.artifact_store.async_get_public_url(
                row.namespace, row.artifact_id, filename
            )
        comment_link = await publication_comment_link(
            self._comment_sharing,
            requested=arguments.get("allow_comments") is True,
            content_ref=row.artifact_id,
            user_email=current_user_email.get() or session.user_email,
            agent_id=session.agent_id,
        )
        return {
            "artifact_id": row.artifact_id,
            "url": url,
            "mime_type": mime_type,
            "filename": filename,
            "size_bytes": row.size_bytes,
            "kind": kind.value,
            **({"content_b64": content_b64} if staged is None else {}),
            "lineage_id": view.lineage_id,
            "revision": view.revision,
            "project_id": view.project_id,
            **view.as_dict(),
            **comment_link,
        }

    async def _persist_inline_attachment(
        self,
        raw: dict[str, Any],
        session: SessionModel,
        tool_name: str,
        *,
        staged: Any = None,
    ) -> dict[str, Any]:
        if self.artifact_store is None or self._session_factory is None:
            raise ValueError("Artifact support not available")
        content_b64 = raw.get("content_b64")
        if staged is None and not isinstance(content_b64, str):
            raise ValueError("Inline attachment missing content_b64")
        content = base64.b64decode(content_b64) if isinstance(content_b64, str) else b""
        mime_type = str(raw.get("mime_type") or "application/octet-stream")
        filename = sanitize_artifact_filename(str(raw.get("filename") or "attachment"))
        kind = _kind_for_mime_type(mime_type)
        published = tool_name == "artifact_publish"
        artifact_id = self.artifact_store.generate_id(
            "art" if published else ("doc" if kind is ArtifactKind.PDF else "att")
        )
        namespace = (
            "artifacts"
            if published
            else ("documents" if kind is ArtifactKind.PDF else "attachments")
        )
        size_bytes = len(content)
        content_hash = hashlib.sha256(content).hexdigest()
        if staged is not None:
            artifact_id, namespace, filename = staged.artifact_id, staged.namespace, staged.filename
            mime_type, size_bytes, content_hash = staged.mime_type, staged.size_bytes, staged.sha256
            kind = _kind_for_mime_type(mime_type)
            stored_bytes: int | None = None
        else:
            stored_bytes = await self.artifact_store.async_save(
                namespace, artifact_id, filename, content, mime_type, owner_email=session.user_email
            )
        async with self._session_factory() as db_session:
            already_published = False
            if staged is not None:
                from cognis.core.binary_transfers import lock_transfer_publication
                from cognis.core.content_projects import lock_document_scope

                await lock_document_scope(db_session, session.conversation_id)
                upload = await lock_transfer_publication(
                    db_session,
                    staged,
                    owner_email=session.user_email,
                    session_id=session.session_id,
                )
                already_published = upload.state == "consumed"
                if not already_published:
                    upload.state = "consumed"
            if not already_published:
                await create_artifact_record(
                    db_session,
                    artifact_id=artifact_id,
                    namespace=namespace,
                    object_id=artifact_id,
                    filename=filename,
                    owner_email=session.user_email,
                    purpose=tool_name if published else str(raw.get("purpose") or tool_name),
                    kind=kind.value,
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    stored_bytes=stored_bytes,
                    status="attached",
                    expires_at=None,
                    content_hash=content_hash,
                    conversation_id=session.conversation_id,
                    session_id=session.session_id,
                    owner_agent_id=session.agent_id,
                    message_role="assistant",
                )
                await db_session.commit()
        url = await self.artifact_store.async_get_public_url(namespace, artifact_id, filename)
        return {
            "artifact_id": artifact_id,
            "url": url,
            "mime_type": mime_type,
            "filename": filename,
            "size_bytes": size_bytes,
            "kind": kind.value,
            **({"content_b64": content_b64} if staged is None else {}),
        }

    def _enrich_attachment_output(self, output: str, attachments: list[dict[str, Any]]) -> str:
        if not attachments:
            return output
        materialized = [item for item in attachments if isinstance(item, dict)]
        primary = next(iter(materialized), None)
        if primary is None:
            return output
        enriched = {
            "artifact_id": primary.get("artifact_id"),
            "url": primary.get("url"),
            "mime_type": primary.get("mime_type"),
            "size_bytes": primary.get("size_bytes"),
        }
        for revision_key in (
            "lineage_id",
            "revision",
            "project_id",
            "composition_hints",
            *COMMENT_LINK_FIELDS,
        ):
            if primary.get(revision_key) is not None:
                enriched[revision_key] = primary[revision_key]
        output = self._replace_generic_attachment_guidance(output, primary)
        try:
            parsed = json.loads(output)
            if isinstance(parsed, dict):
                parsed.update({k: v for k, v in enriched.items() if v is not None})
                return json.dumps(parsed, sort_keys=True, default=str)
        except Exception:
            pass
        try:
            parsed = ast.literal_eval(output)
            if isinstance(parsed, dict):
                parsed.update({k: v for k, v in enriched.items() if v is not None})
                return str(parsed)
        except Exception:
            pass
        summary = json.dumps({k: v for k, v in enriched.items() if v is not None}, sort_keys=True)
        guidance = self._attachment_guidance_block(materialized)
        if primary.get("composition_hints") is not None:
            feedback = "Composition hints: " + json.dumps(
                primary["composition_hints"], sort_keys=True
            )
            guidance = "\n\n".join(part for part in (guidance, feedback) if part)
        if not output.strip():
            return guidance or summary
        return "\n\n".join([output, guidance or f"Attachment metadata: {summary}"])

    @staticmethod
    def _replace_generic_attachment_guidance(output: str, attachment: dict[str, Any]) -> str:
        artifact_id = attachment.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id:
            return output
        updated = output.replace(
            "Binary content: attached as artifact",
            f'Binary content: attached as artifact (artifact_id="{artifact_id}")',
            1,
        )
        updated = updated.replace(
            "Use artifact_read to analyze this image with a vision-capable model.",
            f'Use artifact_read with artifact_id="{artifact_id}" to analyze this image with a vision-capable model.',
            1,
        )
        return updated

    @staticmethod
    def _attachment_output_anchors(
        output: str,
        attachments: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        lines = output.splitlines() or [""]
        start_line = 1
        for index, line in enumerate(lines, start=1):
            if (
                line.strip() in {"Attachment references:", "[[attachments]]", "[[metadata]]"}
                or "Binary content:" in line
            ):
                start_line = index
                break
        end_line = max(start_line, len(lines))

        anchors: list[dict[str, Any]] = []
        for index, item in enumerate(attachments, start=1):
            artifact_id = item.get("artifact_id")
            if not isinstance(artifact_id, str) or not artifact_id:
                continue
            # Persisted attachment IDs are already valid inputs for artifact
            # tools. Anchoring their metadata supports recovery/navigation,
            # but adding an artifact candidate manufactures a redundant
            # tool_artifact:* alias for the exact same content.
            if index == 1:
                anchors.append(
                    {
                        "anchor": "binary",
                        "kind": str(item.get("kind") or "attachment"),
                        "label": str(item.get("filename") or artifact_id),
                        "start_line": start_line,
                        "end_line": end_line,
                    }
                )
            anchors.append(
                {
                    "anchor": f"attachment:{index}",
                    "kind": str(item.get("kind") or "attachment"),
                    "label": str(item.get("filename") or artifact_id),
                    "start_line": start_line,
                    "end_line": end_line,
                }
            )
        return anchors

    def _attachment_guidance_block(self, attachments: list[dict[str, Any]]) -> str:
        lines: list[str] = ["Attachment references:"]
        count = 0
        for item in attachments:
            artifact_id = item.get("artifact_id")
            if not artifact_id:
                continue
            count += 1
            if count > 1:
                lines.append("")
            lines.append(f"Artifact ID: {artifact_id}")
            filename = item.get("filename")
            if filename:
                lines.append(f"Filename: {filename}")
            mime_type = item.get("mime_type")
            if mime_type:
                lines.append(f"MIME type: {mime_type}")
            kind = item.get("kind")
            if kind:
                lines.append(f"Kind: {kind}")
            size_bytes = item.get("size_bytes")
            if size_bytes is not None:
                lines.append(f"Size bytes: {size_bytes}")
            url = item.get("url")
            if url:
                lines.append(f"URL: {url}")
        if count == 0:
            return ""
        first_id = next(
            str(item["artifact_id"])
            for item in attachments
            if isinstance(item.get("artifact_id"), str) and item.get("artifact_id")
        )
        lines.extend(
            [
                "",
                f'Use artifact_read with artifact_id="{first_id}" to inspect or analyze the attachment.',
                f'Use artifact_get_url with artifact_id="{first_id}" to view or download it.',
            ]
        )
        return "\n".join(lines)

    def _is_non_bypassable(self, tool_name: str, explicit_flag: bool) -> bool:
        if explicit_flag:
            return True
        return any(fnmatchcase(tool_name, pattern) for pattern in self.non_bypassable_patterns)

    def _plan_mode_denial_result(
        self, tool_call: ToolCall, registry: ToolRegistry
    ) -> ToolResult | None:
        registered_tool = registry.get(tool_call.name)
        if registered_tool is None:
            return None
        if tool_call.runtime_metadata.get("read_only_required") is not True:
            return None
        if not violates_read_only_restriction(registered_tool.definition, tool_call.arguments):
            return None
        return self._sanitize_result(
            tool_call.name,
            ToolResult(
                output=(
                    "An explicit read-only restriction is active. "
                    "This tool call would make changes."
                ),
                is_error=True,
                metadata={"code": "plan_mode_mutation_denied"},
            ),
            _tool_max_size(registry, tool_call.name),
            call_id=tool_call.call_id,
            runtime_metadata=tool_call.runtime_metadata,
        )

    async def _call_intaris_mcp(
        self,
        tool_call: ToolCall,
        session: SessionModel,
        registry: ToolRegistry,
    ) -> ToolResult:
        registered_tool = registry.get(tool_call.name)
        source = registered_tool.definition.source if registered_tool is not None else None
        if registered_tool is None or source is None or source.server_name is None:
            return ToolResult(output="Unknown Intaris MCP tool.", is_error=True)
        raw_tool_name = source.raw_tool_name or tool_call.name
        result = await self.guardrails.call_mcp_tool(
            session_id=_guardrails_session_id(session),
            server_name=source.server_name,
            tool_name=raw_tool_name,
            arguments=tool_call.arguments,
            context=await self._evaluation_context(tool_call, registered_tool.definition),
        )
        if isinstance(result, ToolResult):
            return result
        return ToolResult.model_validate(result)

    def finalize_skill_result(
        self,
        tool_call: ToolCall,
        result: ToolResult,
        messages: list[dict[str, Any]],
    ) -> ToolResult:
        """Deduplicate a skill payload before rendering its settled tool result."""
        from cognis.core.skill_context import deduplicate_skill_instructions

        if result.is_error:
            return result
        assert result.metadata is not None
        raw_result = result.model_copy(update={"output": result.metadata["_raw_output"]})
        updated = deduplicate_skill_instructions(raw_result, messages)
        return self._sanitize_result(
            tool_call.name,
            updated,
            50_000,
            call_id=tool_call.call_id,
            runtime_metadata=tool_call.runtime_metadata,
        )

    def _current_session_tool_events(
        self, session: Any, tool_call: ToolCall
    ) -> CurrentSessionEvents | None:
        """Locate a read_tool_output target among the current session's cached events."""

        arguments = tool_call.arguments
        call_id = arguments.get("call_id")
        if (
            tool_call.name != "read_tool_output"
            or "reference" in arguments
            or self._session_cache is None
            or not isinstance(call_id, str)
            or not call_id
            or not isinstance(getattr(session, "conversation_id", None), str)
        ):
            return None
        kind = "tool_call" if arguments.get("part") == "arguments" else "tool_result"
        seqs = self._session_cache.find_tool_event_seqs(session.session_id, call_id, kind)
        if not seqs:
            return None
        return CurrentSessionEvents(
            conversation_id=session.conversation_id,
            session_id=session.session_id,
            seqs=seqs,
        )

    def _sanitize_result(
        self,
        tool_name: str,
        result: ToolResult,
        max_size: int,
        *,
        call_id: str | None = None,
        runtime_metadata: dict[str, Any] | None = None,
        content_trust: str = "untrusted",
    ) -> ToolResult:
        raw_output = result.output
        token_counter = None
        max_tokens = None
        model = None
        if runtime_metadata is not None:
            resolved_model = runtime_metadata.get("resolved_model")
            if isinstance(resolved_model, str) and resolved_model.strip():
                model = resolved_model
        if self.llm is not None and model is not None:
            model_id = model
            llm = self.llm

            def token_counter(text: str) -> int:
                return int(llm.count_tokens(text, model_id))

            max_tokens = max(256, max_size // 4)
        if call_id and _has_artifact_candidate_anchor(result.metadata):
            raw_output = raw_output.replace("tool_artifact:<call_id>:", f"tool_artifact:{call_id}:")
            raw_output = raw_output.replace(
                "tool_artifact:<tool_call_id>:", f"tool_artifact:{call_id}:"
            )
            if isinstance(result.metadata, dict) and isinstance(
                result.metadata.get("stored_output"), str
            ):
                stored_output = result.metadata["stored_output"]
                result = result.model_copy(
                    update={
                        "metadata": {
                            **result.metadata,
                            "stored_output": stored_output.replace(
                                "tool_artifact:<call_id>:", f"tool_artifact:{call_id}:"
                            ).replace("tool_artifact:<tool_call_id>:", f"tool_artifact:{call_id}:"),
                        }
                    }
                )
        anchor_names = _extract_output_anchor_names(result.metadata, raw_output)
        presentation = present_tool_output(
            raw_output,
            max_size,
            recovery_call_id=call_id,
            has_full_output=True,
            token_counter=token_counter,
            max_tokens=max_tokens,
            anchors=anchor_names,
        )
        rendered_output = presentation.result
        metadata = dict(result.metadata or {})
        if content_trust == "untrusted":
            frame = frame_tool_result(rendered_output, tool_name=tool_name, call_id=call_id)
            rendered_output = frame.text
            if frame.signals:
                metadata["injection_signals"] = list(frame.signals)
        metadata["wrapped"] = content_trust == "untrusted"
        metadata["content_trust"] = content_trust
        metadata["truncated"] = presentation.truncated
        metadata["original_size"] = len(raw_output)
        producer_truncated = metadata.get("producer_truncated") is True
        metadata.update(presentation.event_fields())
        # The presentation knows only its own truncation. Keep the producer's
        # declaration that its output is a preview of a larger result.
        metadata["producer_truncated"] = producer_truncated
        if max_tokens is not None:
            metadata["token_budget"] = max_tokens
        # Preserve raw output for the ToolOutputStore (before wrapping/truncation).
        # The agent loop reads this to save the full output to disk.
        metadata["_raw_output"] = raw_output
        return result.model_copy(update={"output": rendered_output, "metadata": metadata})


def _extract_output_anchor_names(
    metadata: dict[str, Any] | None,
    raw_output: str,
) -> list[str]:
    """Return anchor names available for a tool result, if any.

    The router prefers anchors a tool emitted explicitly via
    ``metadata.output_anchors``. As a fallback it parses inline
    ``[[anchor]]`` markers out of the raw output (the same convention the
    tool output store uses on save) so models still get real anchor names
    in the truncation marker even when the producing tool didn't surface
    them in metadata.
    """

    names: list[str] = []
    seen: set[str] = set()

    def _add(candidate: object) -> None:
        if isinstance(candidate, str):
            stripped = candidate.strip()
            if stripped and stripped not in seen:
                names.append(stripped)
                seen.add(stripped)

    if metadata is not None:
        raw_anchors = metadata.get("output_anchors")
        if isinstance(raw_anchors, list):
            for entry in raw_anchors:
                if isinstance(entry, dict):
                    _add(entry.get("anchor") or entry.get("name"))
                else:
                    _add(entry)

    if not names and raw_output:
        # Cheap inline scan; mirrors tool_output_store._parse_inline_anchors
        # without importing it (avoids a cycle).
        for line in raw_output.splitlines():
            stripped = line.strip()
            if stripped.startswith("[[") and stripped.endswith("]]") and len(stripped) > 4:
                _add(stripped[2:-2])

    if raw_output:
        existing_anchor_refs: list[dict[str, Any]] = []
        if metadata is not None and isinstance(metadata.get("output_anchors"), list):
            for entry in metadata["output_anchors"]:
                if isinstance(entry, dict):
                    existing_anchor_refs.append(entry)
                elif isinstance(entry, str):
                    existing_anchor_refs.append({"anchor": entry})
        else:
            existing_anchor_refs = [{"anchor": name} for name in names]
        for entry in markdown_heading_anchors(
            raw_output,
            existing_anchors=existing_anchor_refs,
        ):
            _add(entry.get("anchor"))

    return names


def _has_artifact_candidate_anchor(metadata: dict[str, Any] | None) -> bool:
    if metadata is None:
        return False
    raw_anchors = metadata.get("output_anchors")
    if not isinstance(raw_anchors, list):
        return False
    return any(
        isinstance(entry, dict) and isinstance(entry.get("artifact_candidate"), dict)
        for entry in raw_anchors
    )


def _guardrails_session_id(session: SessionModel) -> str:
    return session.intaris_session_id or session.session_id


def _coerce_patterns(value: object) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return []


def _tool_max_size(registry: ToolRegistry, tool_name: str) -> int:
    registered_tool = registry.get(tool_name)
    if registered_tool is None:
        return 50_000
    return registered_tool.definition.max_result_size


def _default_port(scheme: str) -> int | None:
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _kind_for_mime_type(mime_type: str) -> ArtifactKind:
    if mime_type.startswith("image/"):
        return ArtifactKind.IMAGE
    if mime_type.startswith("audio/"):
        return ArtifactKind.AUDIO
    if mime_type.startswith("video/"):
        return ArtifactKind.VIDEO
    if mime_type == "application/pdf":
        return ArtifactKind.PDF
    return ArtifactKind.FILE
