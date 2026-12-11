"""Workflow engine — orchestrates direct turns and workflow steps.

Manages the between-step layer: step sequencing, gates, review loops,
evaluation, and pause/resume. Uses the AgentLoop for within-step
execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import math
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal, cast

from jsonschema import Draft202012Validator, FormatChecker
from prometheus_client import Counter, Histogram
from referencing import Registry
from referencing.exceptions import Unresolvable
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis import json_codec as json
from cognis.core import action_sessions
from cognis.core.agent_loop import (
    CHAT_POLICY,
    SECONDARY_POLICY,
    WORKFLOW_POLICY,
    AgentLoop,
    PauseWaiter,
    PendingPause,
    StepContext,
    StepInterrupted,
    TokenCallback,
    ToolCallCallback,
    ToolOutputChunkCallback,
    ToolResultCallback,
)
from cognis.core.agent_profiles import resolve_agent_profile
from cognis.core.canonical_history import CanonicalHistoryUnavailable, read_complete_history
from cognis.core.chat_modes import ResolvedChatMode, call_is_read_only
from cognis.core.events import Event, EventBus, EventType
from cognis.core.executor_recovery import ExecutorRecoveryTimeout
from cognis.core.followups import FollowUpMetadata, FollowUpPolicy
from cognis.core.gate_conditions import evaluate_gate_conditions_detailed
from cognis.core.harness_guards import SameTurnToolCallLedger
from cognis.core.immutable_prefix import PREFIX_EVENT_TYPES, PREFIX_SOURCE_ORDER
from cognis.core.program_guidance import PYTHON_EXECUTE_TOOL_NAME
from cognis.core.project_runtime import build_project_context_message
from cognis.core.runtime import ResolvedStepRuntime, TransientExecutorUnavailable
from cognis.core.schedule_precheck import (
    PrecheckError,
    PrecheckIdle,
    PrecheckOutcome,
    PrecheckWork,
)
from cognis.core.session_fork import fork_session_events
from cognis.core.step_evaluator import StepEvaluator, is_evaluator_malfunction
from cognis.core.step_profiles import STEP_PROFILE_UNAVAILABLE, StepProfileUnavailableError
from cognis.core.task_execution import (
    StaleTaskExecutionOwner,
    assert_task_execution_fence,
    current_task_execution_fence,
    dispatch_written_to_executor,
)
from cognis.core.task_recovery_errors import TaskRecoveryBlocked
from cognis.core.task_tool_recovery import RecoveredTaskTools
from cognis.core.tool_result_settlement import raw_output_digest
from cognis.core.turn_timing import turn_stage
from cognis.core.untrusted_content import strip_tool_result_framing
from cognis.core.workflow_attachments import project_workflow_attachments
from cognis.core.workflow_prompt import render_context_comment
from cognis.core.workflow_registry import WorkflowRegistry, validate_gate_action
from cognis.core.workflow_rendering import (
    MAX_CONTEXT_STRING_BYTES,
    MAX_DETERMINISTIC_JUMPS,
    TruncatedStepOutputs,
    TruncatedToolOutputError,
    TruncatedToolResultValue,
    WorkflowRenderer,
    WorkflowRenderError,
    build_render_audit_record,
    has_template_syntax,
    normalize_deterministic_output,
)
from cognis.data_sql import SQL_USER_ERROR, user_error_text
from cognis.logging import get_logger
from cognis.models.agent import AgentDefinition
from cognis.models.artifact import AttachmentRef
from cognis.models.deliverable import Deliverable, DeliverableStatus
from cognis.models.session import SessionEvent, with_session_events_turn_id
from cognis.models.task import TaskModel, TaskStatus, task_input_result_data
from cognis.models.tool import ToolCall, ToolResult, is_wrapped_text_output, stable_tool_id
from cognis.models.workflow import (
    CompletionConfig,
    CompletionDeliveryPolicy,
    DeterministicOutputConfig,
    ProgramStepConfig,
    StepCompletionNotification,
    StepDefinition,
    StepEvaluation,
    StepOutput,
    Workflow,
    WorkflowState,
    effective_gate_options,
    merge_session_policies,
    pin_effective_workflow,
    resolve_effective_input,
    resolve_source_names,
)
from cognis.providers.guardrails.errors import IntarisDependencyError
from cognis.runtime_context import (
    RuntimeAccessContext,
    current_effective_working_directory,
    current_workspace_root,
    scoped_runtime_context,
)
from cognis.store.content_liveness import deliverable_row_is_readable
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.queries import (
    create_step_run,
    defer_running_task,
    fail_running_step_runs_for_task,
    get_conversation,
    get_deliverable,
    get_latest_active_conversation_for_agent,
    get_latest_approved_deliverable_for_step_run,
    get_latest_approved_step_run_for_task_step,
    get_latest_rejected_deliverable_for_step_run,
    get_latest_step_run_for_task_step,
    get_project,
    get_step_run,
    list_pending_context_task_comments,
    list_project_sources,
    list_project_workflow_ids,
    list_step_runs_for_task,
    mark_context_task_comment_applied,
    mark_conversation_unread,
    update_deliverable_status,
    update_step_run,
    update_task_status,
    update_task_workflow_state,
)
from cognis.tools.builtin.orchestration import OrchestrationMode

logger = get_logger(__name__)

# Intaris captures at most this many characters per user source; a longer
# message is stored truncated and is no longer citable as a complete statement.
_INTARIS_SOURCE_MAX_CHARS = 16_000
_TRANSIENT_INTARIS_DEFERRAL_KEY = "transient_intaris_unavailable"
_INFRASTRUCTURE_DEFERRAL_WINDOW_SECONDS = 12 * 60 * 60
_TRANSIENT_INTARIS_BASE_DELAY_SECONDS = 30


def _infrastructure_wait(
    state: WorkflowState,
    step: str,
    *,
    task: TaskModel,
    interaction_mode: str,
    result_data: dict[str, Any] | None,
    failure_reason: str,
) -> tuple[int, bool]:
    if result_data is not None:
        _apply_tool_progress(state, step, result_data)
    now = datetime.now(UTC).timestamp()
    key = f"infrastructure_since:{step}"
    if key not in state.loop_iterations:
        state.loop_iterations[key] = int(now)
        state.loop_iterations[f"infrastructure_started_us:{step}"] = int(now * 1_000_000)
    waited = max(0, int(now) - state.loop_iterations[key])
    expired = waited >= _INFRASTRUCTURE_DEFERRAL_WINDOW_SECONDS
    if expired and interaction_mode == "none":
        if result_data is None:
            raise StaleTaskExecutionOwner(task.task_id)
        batches = result_data.get("execution_recovery") or {}
        if any(
            batch.get("attempt_number") == task.attempt_number and batch.get("tool_calls")
            for batch in batches.values()
        ):
            raise TaskRecoveryBlocked(
                f"{failure_reason} Unsettled tool calls require reconciliation."
            )
    return waited, expired


def _apply_tool_progress(state: WorkflowState, step: str, result_data: dict[str, Any]) -> None:
    key = f"infrastructure_since:{step}"
    started = state.loop_iterations.get(key)
    stamp = result_data.get("last_tool_progress_at")
    if started is None or not isinstance(stamp, str):
        return
    progress = datetime.fromisoformat(stamp)
    progress_us = int(progress.timestamp() * 1_000_000)
    progress_key = f"infrastructure_progress:{step}"
    started_key = f"infrastructure_started_us:{step}"
    if progress_us > state.loop_iterations.get(
        started_key, started * 1_000_000
    ) and progress_us > state.loop_iterations.get(progress_key, 0):
        now = datetime.now(UTC).timestamp()
        state.loop_iterations[key] = int(now)
        state.loop_iterations[started_key] = int(now * 1_000_000)
        state.loop_iterations[progress_key] = progress_us


def _clear_infrastructure_waits(state: WorkflowState, step: str) -> None:
    state.loop_iterations.pop(f"infrastructure_since:{step}", None)
    state.loop_iterations.pop(f"infrastructure_started_us:{step}", None)
    state.loop_iterations.pop(f"infrastructure_progress:{step}", None)
    state.loop_iterations.pop(f"transient_executor_unavailable:{step}", None)
    state.loop_iterations.pop(_TRANSIENT_INTARIS_DEFERRAL_KEY, None)


def reset_infrastructure_waits(state: WorkflowState) -> None:
    """Start a fresh outage window for every step after an owner decision."""
    state.loop_iterations = {
        key: value
        for key, value in state.loop_iterations.items()
        if key != _TRANSIENT_INTARIS_DEFERRAL_KEY
        and not key.startswith(
            (
                "infrastructure_since:",
                "infrastructure_started_us:",
                "infrastructure_progress:",
                "transient_executor_unavailable:",
            )
        )
    }


def _waiting_sentence(seconds: int) -> str:
    hours, minutes = divmod(seconds // 60, 60)
    return (
        f"Waiting for {hours} hour{'s' if hours != 1 else ''} "
        f"{minutes} minute{'s' if minutes != 1 else ''}."
    )


def _infrastructure_delay(retry_after: object, attempts: int, base: int) -> float:
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and math.isfinite(retry_after)
        and retry_after > 0
    ):
        return float(retry_after)
    return min(600.0, float(base * 2 ** min(attempts - 1, 10)))


def _infrastructure_retry_at(state: WorkflowState, step: str, delay: float) -> datetime:
    start = state.loop_iterations[f"infrastructure_since:{step}"]
    deadline = datetime.fromtimestamp(start + _INFRASTRUCTURE_DEFERRAL_WINDOW_SECONDS, UTC)
    return min(datetime.now(UTC) + timedelta(seconds=delay), deadline)


def _normalize_executor_path(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return os.path.realpath(os.path.expandvars(os.path.expanduser(value.strip())))
    except OSError:
        return value.strip()


def _resolve_execution_paths(
    *,
    workspace_root: str | None,
    working_directory: str | None,
    executor_home: str | None = None,
    executor_cwd: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve execution paths using the same default as executor tools: cwd, then home."""

    resolved_workspace_root = _normalize_executor_path(workspace_root)
    resolved_working_directory = _normalize_executor_path(working_directory)
    if resolved_working_directory is None:
        resolved_working_directory = resolved_workspace_root or _normalize_executor_path(
            executor_cwd
        )
    if resolved_working_directory is None:
        resolved_working_directory = _normalize_executor_path(executor_home)
    if resolved_workspace_root is None:
        resolved_workspace_root = resolved_working_directory
    return resolved_workspace_root, resolved_working_directory


def _resolve_task_execution_paths(
    task: TaskModel,
    *,
    executor_home: str | None = None,
    executor_cwd: str | None = None,
) -> tuple[str | None, str | None]:
    return _resolve_execution_paths(
        workspace_root=task.workspace_root,
        working_directory=task.working_directory,
        executor_home=executor_home,
        executor_cwd=executor_cwd,
    )


def _effective_task_session_policy(task: TaskModel, workflow: Workflow | None) -> dict[str, Any]:
    """Return the merged workflow-default and task session policy."""

    return merge_session_policies(
        getattr(getattr(workflow, "defaults", None), "session_policy", None),
        getattr(task, "session_policy", None),
    )


def _short_evidence_text(value: Any, *, limit: int = 500) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > limit:
        return f"{text[:limit]}..."
    return text


def _bounded_utf8(value: str, limit: int) -> str:
    encoded = value.encode()
    if len(encoded) <= limit:
        return value
    return encoded[: max(0, limit - 3)].decode(errors="ignore") + "..."


def _validate_program_json_value(
    schema: dict[str, Any],
    value: dict[str, Any],
    *,
    label: str,
) -> None:
    validator = Draft202012Validator(
        schema,
        format_checker=FormatChecker(),
        registry=Registry(),
    )
    try:
        error = next(iter(validator.iter_errors(value)), None)
    except Unresolvable as exc:
        raise ValueError(f"{label} failed JSON Schema validation at $ ($ref)") from exc
    if error is None:
        return
    location = ".".join(str(part) for part in error.absolute_path) or "$"
    raise ValueError(f"{label} failed JSON Schema validation at {location} ({error.validator})")


def _program_digest(config: ProgramStepConfig) -> str:
    from cognis.core.workflow_step_scope import canonical_digest

    return canonical_digest(config.model_dump(mode="json", exclude_none=True))


def _validate_program_tool_allowlist(
    tool_ids: list[str], registry: Any, *, allow_side_effects: bool = False
) -> None:
    from cognis.core.program_plan import program_tool_exclusion_reason

    items = registry.items() if callable(getattr(registry, "items", None)) else None
    if not isinstance(items, list):
        raise PermissionError("program tools could not be verified against the active registry")
    for tool_id in tool_ids:
        matches = [
            registered for registered in items if stable_tool_id(registered.definition) == tool_id
        ]
        if len(matches) != 1:
            raise PermissionError(f"program tool {tool_id!r} is not in the active tool registry")
        definition = matches[0].definition
        reason = program_tool_exclusion_reason(
            definition,
            read_only_required=not allow_side_effects,
            exclude_model_invoking=True,
            workflow=True,
        )
        if reason:
            if "model-backed" in reason:
                raise PermissionError(
                    f"model-backed tool {tool_id!r} is not available to workflow programs"
                )
            if "read-only" in reason:
                raise PermissionError(
                    f"program tool {tool_id!r} is not marked read-only; set "
                    "program.allow_side_effects=true only for an intentionally authorized "
                    "write step"
                )
            raise PermissionError(f"program tool {tool_id!r} is unavailable: {reason}")


def _validate_program_tool_wrapper(registered: Any) -> None:
    if registered.definition.read_only is True:
        raise PermissionError(
            "python_execute must remain read_only=false so interrupted programs are never replayed"
        )


def _program_result_metadata(envelope: dict[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    # A program may catch a failed nested call and still emit; the counts keep
    # that failure visible on the step.
    for key in (
        "status",
        "kernel_generation",
        "child_call_references",
        "nested_admitted",
        "nested_completed",
        "nested_failed",
    ):
        value = envelope.get(key)
        if value is not None:
            metadata[f"program_{key}"] = value
    stdout_preview = envelope.get("stdout_preview")
    if isinstance(stdout_preview, str):
        metadata["program_stdout_preview"] = _bounded_utf8(stdout_preview, 8 * 1024)
    return metadata


# Prometheus metrics
WORKFLOWS_TOTAL = Counter(
    "cognis_workflows_total",
    "Workflow executions",
    labelnames=("workflow_name", "status"),
)

DEFAULT_MAX_WORKFLOW_SECONDS = 14400.0
TRANSIENT_EXECUTOR_BACKOFF_SECONDS = 5
WORKFLOW_DURATION = Histogram(
    "cognis_workflow_duration_seconds",
    "Workflow duration",
    labelnames=("workflow_name",),
)
GATES_TOTAL = Counter(
    "cognis_workflow_gates_total",
    "Gate events",
    labelnames=("action",),
)
REVIEW_LOOPS = Counter(
    "cognis_workflow_review_loops_total",
    "Review loop iterations",
    labelnames=("step_name",),
)
DETERMINISTIC_STEPS_TOTAL = Counter(
    "cognis_workflow_deterministic_steps_total",
    "Controller-owned deterministic workflow step executions.",
    labelnames=("step_type", "status"),
)
DETERMINISTIC_STEP_DURATION = Histogram(
    "cognis_workflow_deterministic_step_duration_seconds",
    "Controller-owned deterministic workflow step duration.",
    labelnames=("step_type",),
)

# Callback type for progress notifications
ProgressCallback = TokenCallback

# A run waits this many times (about a second each) for another run of its
# deliverable action key, then continues in a session of its own.
SHARED_ACTION_SESSION_MAX_WAITS = 60
_SHARED_ACTION_SESSION_INTENTION = (
    "Run the deterministic workflow steps of published deliverable actions "
    "triggered by one user on one deliverable"
)


class _SharedActionSessionBusy(Exception):
    """Another live run of the same deliverable action key holds its session."""


@dataclass(slots=True)
class _DeterministicStepResult:
    output: StepOutput
    step_run_id: str
    step_run_status: str
    next_step_index: int | None = None
    workflow_status: str | None = None
    delivery_mode_override: str | None = None
    error_action: str | None = None
    route_loop_key: str | None = None
    route_loop_iterations: int | None = None
    revision_context: str | None = None


_DETERMINISTIC_STEP_TYPES = frozenset({"tool_call", "program", "condition", "complete"})
# Bounds a whole schedule precheck, including an executor program and its calls.
SCHEDULE_PRECHECK_TIMEOUT_SECONDS = 15 * 60
_SCHEDULE_PRECHECK_INTENTION = "Run the deterministic checks of a schedule before it starts a task"
# A data_sql call without these arguments reads only; nothing it does persists.
_DATA_SQL_WRITE_ARGUMENTS = frozenset({"commit", "save_as", "session", "open", "close"})


@dataclass(slots=True)
class _PrecheckRun:
    """One schedule fire's precheck: deterministic steps of a task that does not exist yet.

    While set, deterministic steps run through the task path but write no step
    runs, task events or receipts, use the schedule's daily precheck session,
    and await ``before_write`` before a call that may write.
    """

    fire_id: str
    attempt: int
    trigger_context: dict[str, str]
    before_write: Callable[[], Awaitable[None]]
    session: tuple[Any, Any] | None = None

    def step_run_id(self, step_name: str) -> str:
        digest = hashlib.sha256(
            f"{self.fire_id}\0{self.attempt}\0{step_name}".encode()
        ).hexdigest()[:32]
        return f"pck_{digest}"


_CURRENT_PRECHECK: ContextVar[_PrecheckRun | None] = ContextVar(
    "cognis_schedule_precheck", default=None
)


def task_runtime_context(
    task: TaskModel, agent: AgentDefinition | None
) -> contextlib.AbstractContextManager[None]:
    """Bind the identity and paths that a run of ``task`` executes under.

    Intaris, memory and tool calls that carry no explicit identity take it from
    here instead of the controller's default identity, so a task's run and its
    schedule's precheck both run inside it.
    """
    return scoped_runtime_context(
        user_email=task.created_by,
        agent_id=task.agent_id,
        agent_owner_email=agent.owner_email if agent is not None else task.created_by,
        workspace_root=task.workspace_root,
        effective_working_directory=task.working_directory or task.workspace_root,
    )


def _precheck_wake_time(step_name: str, value: Any) -> datetime | None:
    """Parse a step's ``outputs.next_wake_at``: a date and time, naive meaning UTC, or empty."""
    if value is None or value == "":
        return None
    try:
        wake = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise PrecheckError(
            "invalid_wake_time",
            f"Step '{step_name}' returned a next_wake_at that is not a date and time.",
        ) from exc
    # Stored as UTC: SQLite keeps no offset.
    return wake.astimezone(UTC) if wake.tzinfo is not None else wake.replace(tzinfo=UTC)


def _precheck_call_may_write(
    tool_name: str,
    rendered_args: dict[str, Any],
    *,
    tool_read_only: bool,
    program_config: ProgramStepConfig | None,
) -> bool:
    if program_config is not None:
        return program_config.allow_side_effects
    if tool_read_only:
        return False
    return tool_name != "data_sql" or bool(_DATA_SQL_WRITE_ARGUMENTS & rendered_args.keys())


class WorkflowEngine:
    """Orchestrates step execution for a task."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        providers: Any,
        agent_loop: AgentLoop,
        step_evaluator: StepEvaluator,
        workflow_registry: WorkflowRegistry,
        session_manager: Any,
        event_bus: EventBus,
        pause_waiter: PauseWaiter,
        step_runtime_factory: Any = None,
        shared_tool_registry: Any = None,
        shared_executor_connection: Any = None,
        session_cache: Any = None,
        notification_service: Any = None,
        channel_delivery: Any = None,
    ) -> None:
        self._session_factory = session_factory
        self._providers = providers
        self._agent_loop = agent_loop
        self._step_evaluator = step_evaluator
        self._workflow_registry = workflow_registry
        self._session_manager = session_manager
        self._event_bus = event_bus
        self._pause_waiter = pause_waiter
        self._step_runtime_factory = step_runtime_factory
        self._shared_tool_registry = shared_tool_registry
        self._session_cache = session_cache
        self._shared_executor_connection = shared_executor_connection
        self._notification_service = notification_service
        self._channel_delivery = channel_delivery
        self._follow_up_policy = FollowUpPolicy()

    async def run_direct_turn(
        self,
        *,
        conversation: Any,
        session: Any,
        agent: AgentDefinition,
        user_message: str,
        intention_eligible: bool = True,
        user_message_metadata: dict[str, Any] | None = None,
        contextual_messages: list[dict[str, Any]] | None = None,
        user_attachments: list[AttachmentRef] | None = None,
        attachment_notice: str | None = None,
        attachment_context: str | None = None,
        system_initiated: bool = False,
        follow_up: FollowUpMetadata | None = None,
        on_progress: ProgressCallback | None = None,
        on_thinking: Any | None = None,
        on_tool_call: ToolCallCallback | None = None,
        on_tool_result: ToolResultCallback | None = None,
        on_tool_progress: Any | None = None,
        on_tool_output_chunk: ToolOutputChunkCallback | None = None,
        on_context_usage: Any | None = None,
        cancel_event: asyncio.Event | None = None,
        bootstrap_wait_for_intention: bool = False,
        turn_id: str | None = None,
        client_message_id: str | None = None,
        chat_mode: ResolvedChatMode | None = None,
        is_retry: bool = False,
        user_message_already_recorded: bool = False,
        user_message_event_seq: int | None = None,
        remember_evidence_event_hash: str | None = None,
        user_origin: Any | None = None,
        trusted_evidence_admission: Any | None = None,
        consume_boundary_batch: Callable[[str], Any] | None = None,
        wait_for_boundary_input: Callable[[int | None], Any] | None = None,
        get_boundary_action_generation: Callable[[], int] | None = None,
        signal_actionable_boundary_event: Callable[[], None] | None = None,
        get_current_assistant_phase: Callable[[], int] | None = None,
        get_assistant_phase_for_tool: Callable[[str], int | None] | None = None,
        same_turn_tool_call_ledger: SameTurnToolCallLedger | None = None,
        execution_fence: Any | None = None,
        recovery_context: str | None = None,
        on_absorbed_append_start: Callable[[str, str, list[str]], Any] | None = None,
        on_absorbed_persisted: Callable[[str], Any] | None = None,
        on_boundary_committed: Callable[[dict[str, Any]], Any] | None = None,
        advance_boundary_phase: Callable[[], int] | None = None,
    ) -> StepOutput | None:
        """Run the hot-path direct workflow through a workflow-engine entrypoint.

        Direct turns stay single-step and do not create Task or StepRun rows,
        but the engine remains the owner of the orchestration entrypoint so
        metrics, runtime resolution, and future hooks stay centralized.
        """
        platform_data = conversation.context.platform_data or {}
        control_task_id = (
            str(platform_data.get("task_id"))
            if platform_data.get("kind") == "task_control" and platform_data.get("task_id")
            else None
        )
        live_task_session_policy: dict[str, Any] | None = None
        control_interaction_mode_override: str | None = None
        if control_task_id is not None:
            from cognis.store.queries import get_task

            async with self._session_factory() as db_session:
                control_task = await get_task(db_session, control_task_id)
            if (
                control_task is None
                or control_task.created_by != session.user_email
                or control_task.control_conversation_id != conversation.conversation_id
            ):
                raise PermissionError("Task control conversation is no longer authorized")
            if isinstance(control_task.session_policy, dict):
                live_task_session_policy = dict(control_task.session_policy)
            control_interaction_mode_override = control_task.interaction_mode_override
        from cognis.core.agent_loop import (
            direct_chat_access_context,
            direct_chat_inference_contract,
        )

        access_context = direct_chat_access_context(
            session=session,
            conversation=conversation,
            agent=agent,
            control_task_id=control_task_id,
            interaction_mode_override=control_interaction_mode_override,
            session_policy=(
                live_task_session_policy
                if control_task_id is not None
                else (
                    platform_data.get("managed_session_policy")
                    if isinstance(platform_data.get("managed_session_policy"), dict)
                    else None
                )
            ),
        )
        with turn_stage("runtime.resolve", session_id=session.session_id):
            runtime = await self._resolve_step_runtime(
                agent=agent,
                user_email=session.user_email,
                access_context=access_context,
                conversation_id=conversation.conversation_id,
                cancel_event=cancel_event,
                execution_fence=execution_fence,
            )

        direct_step, controller_surface = direct_chat_inference_contract(
            platform_data, user_message
        )
        from cognis.core.workflow_step_scope import continues_owner_chain

        owner_chain = bool(
            system_initiated
            and follow_up is not None
            and turn_id
            and access_context.is_root_owner_primary_chat
            and await continues_owner_chain(
                self._session_factory,
                owner_email=access_context.user_email or "",
                conversation_id=conversation.conversation_id,
                conversation_type=conversation.context.type,
                turn_id=turn_id,
                follow_up=follow_up,
            )
        )
        ctx = StepContext(
            step_definition=direct_step,
            session=session,
            conversation=conversation,
            agent=agent,
            executor_agent=agent,
            policy=CHAT_POLICY,
            is_retry=is_retry,
            user_message_already_recorded=user_message_already_recorded,
            remember_user_event_seq=user_message_event_seq,
            remember_evidence_event_hash=remember_evidence_event_hash,
            user_origin=user_origin,
            owner_chain=owner_chain,
            trusted_evidence_admission=trusted_evidence_admission,
            user_message=user_message,
            intention_eligible=intention_eligible,
            user_message_metadata=user_message_metadata,
            contextual_messages=contextual_messages or [],
            client_message_id=client_message_id,
            user_attachments=user_attachments or [],
            attachment_notice=attachment_notice,
            attachment_context=attachment_context,
            prior_context=(
                [
                    {
                        "role": "system",
                        "content": recovery_context,
                        "_prior_context": True,
                    }
                ]
                if recovery_context
                else None
            ),
            system_initiated=system_initiated,
            follow_up=follow_up,
            interaction_mode="step_requests",
            tool_registry=runtime.tool_registry,
            rebuild_tool_registry=runtime.rebuild_tool_registry,
            program_policy=getattr(runtime, "program_policy", None),
            executor_connection=runtime.executor_connection,
            executor_environment=runtime.executor_environment,
            executor_pool=getattr(runtime, "executor_pool", None),
            refresh_executor_pool=runtime.refresh_executor_pool,
            active_executor_id=getattr(runtime, "active_executor_id", None),
            runtime_info=runtime.runtime_info or {},
            workspace_root=current_workspace_root.get(),
            working_directory=current_effective_working_directory.get(),
            cancel_event=cancel_event,
            bootstrap_wait_for_intention=bootstrap_wait_for_intention,
            orchestration_mode=OrchestrationMode.FULL,
            turn_id=turn_id,
            chat_mode=chat_mode,
            controller_tool_surface=controller_surface,
            consume_boundary_batch=consume_boundary_batch,
            wait_for_boundary_input=wait_for_boundary_input,
            get_boundary_action_generation=get_boundary_action_generation,
            signal_actionable_boundary_event=signal_actionable_boundary_event,
            get_current_assistant_phase=get_current_assistant_phase,
            get_assistant_phase_for_tool=get_assistant_phase_for_tool,
            same_turn_tool_call_ledger=same_turn_tool_call_ledger or SameTurnToolCallLedger(),
            execution_fence=execution_fence,
            on_absorbed_append_start=on_absorbed_append_start,
            on_absorbed_persisted=on_absorbed_persisted,
            on_boundary_committed=on_boundary_committed,
            advance_boundary_phase=advance_boundary_phase,
        )
        ctx.workspace_root, ctx.working_directory = _resolve_execution_paths(
            workspace_root=ctx.workspace_root,
            working_directory=ctx.working_directory,
            executor_home=getattr(runtime.executor_environment, "home", None),
            executor_cwd=getattr(runtime.executor_environment, "cwd", None),
        )

        try:
            with scoped_runtime_context(
                user_email=session.user_email,
                agent_id=agent.agent_id,
                agent_owner_email=agent.owner_email,
                workspace_root=ctx.workspace_root,
                effective_working_directory=ctx.working_directory,
                executor_environment=runtime.executor_environment,
                access_context=access_context,
            ):
                await self._session_manager.refresh_intaris_session_policy(session)
                output = await self._agent_loop.run_step(
                    ctx,
                    on_token=on_progress,
                    on_thinking=on_thinking,
                    on_tool_call=on_tool_call,
                    on_tool_result=on_tool_result,
                    on_tool_progress=on_tool_progress,
                    on_tool_output_chunk=on_tool_output_chunk,
                    on_context_usage=on_context_usage,
                )
                assert output is None or isinstance(output, StepOutput)
                return output
        finally:
            await runtime.cleanup()

    async def execute_workflow(
        self,
        task: TaskModel,
        workflow: Workflow,
        *,
        on_progress: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> TaskModel:
        """Execute a full workflow for a task.

        Iterates through workflow steps in sequence, running each via the
        agent loop, evaluating results, handling gates and review loops.

        Returns the updated TaskModel.
        """
        start_time = datetime.now(UTC)
        max_workflow_seconds = DEFAULT_MAX_WORKFLOW_SECONDS
        loop_time = asyncio.get_running_loop()
        active_elapsed_seconds = 0.0
        persist_failure = False
        state = task.workflow_state or WorkflowState()
        task.workflow_state = state

        async def _await_with_workflow_budget(awaitable: Any) -> Any:
            nonlocal active_elapsed_seconds
            remaining = max_workflow_seconds - active_elapsed_seconds
            if remaining <= 0:
                raise TimeoutError
            started = loop_time.time()
            try:
                return await asyncio.wait_for(awaitable, timeout=remaining)
            finally:
                active_elapsed_seconds += loop_time.time() - started

        logger.info(
            "Starting workflow execution",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "workflow": workflow.name,
                    "step_count": len(workflow.steps),
                }
            },
        )

        try:
            while state.current_step_index < len(workflow.steps):
                # Check overall workflow timeout
                if active_elapsed_seconds > max_workflow_seconds:
                    logger.error(
                        "Workflow execution timed out",
                        extra={
                            "extra_data": {
                                "task_id": task.task_id,
                                "elapsed_seconds": active_elapsed_seconds,
                                "max_seconds": max_workflow_seconds,
                            }
                        },
                    )
                    state.status = "failed"
                    break

                step_def = workflow.steps[state.current_step_index]
                # A saved gate is a continuation boundary, not permission to execute
                # its originating step again. Consume it before touching StepRun rows.
                if state.pending_pause_type == "gate" and step_def.type != "gate":
                    if not await self._resume_derived_gate(task, step_def, state, workflow):
                        state.status = "paused"
                        task.status = TaskStatus.PAUSED
                        await self._persist_workflow_state(task, sync_status=True)
                        return task
                    if state.status in {"failed", "cancelled"}:
                        break
                    continue
                state.current_step_status = "running"
                state.routing_skips.pop(step_def.name, None)

                if step_def.type in {"tool_call", "program", "condition", "complete"}:
                    try:
                        deterministic_result = await _await_with_workflow_budget(
                            self._execute_deterministic_step(
                                task,
                                step_def,
                                state,
                                workflow,
                                cancel_event=cancel_event,
                            )
                        )
                    except (TransientExecutorUnavailable, ExecutorRecoveryTimeout) as exc:
                        deferred = await self._handle_transient_executor_unavailable(
                            task,
                            step_def,
                            state,
                            workflow,
                            exc,
                        )
                        if deferred:
                            return task
                        if (task.interaction_mode_override or workflow.interaction.mode) != "none":
                            raise TaskRecoveryBlocked(str(exc)) from exc
                        raise
                    except _SharedActionSessionBusy:
                        await self._defer_for_shared_action_session(task, step_def, state)
                        return task
                    state.resume_failed_step = False
                    state.step_outputs[step_def.name] = deterministic_result.output.model_dump(
                        mode="json"
                    )

                    if deterministic_result.delivery_mode_override is not None:
                        task.delivery = task.delivery.model_copy(
                            update={"mode": deterministic_result.delivery_mode_override}
                        )

                    if deterministic_result.workflow_status is not None:
                        _clear_infrastructure_waits(state, step_def.name)
                        state.status = cast(Any, deterministic_result.workflow_status)
                        state.current_step_index = len(workflow.steps)
                        await self._persist_workflow_state(task)
                        break

                    if deterministic_result.step_run_status == "paused":
                        state.status = "paused"
                        state.current_step_status = "paused"
                        task.status = TaskStatus.PAUSED
                        await self._persist_workflow_state(task, sync_status=True)
                        return task

                    if deterministic_result.step_run_status == "failed":
                        action = deterministic_result.error_action or "fail"
                        if action == "fail":
                            state.status = "failed"
                            await self._persist_workflow_state(task)
                            break
                        if action == "gate":
                            gate_action = await self._pause_for_deterministic_error(
                                task,
                                step_def,
                                state,
                                workflow,
                                deterministic_result.output.error
                                or deterministic_result.output.summary,
                            )
                            if gate_action == "paused":
                                return task
                            if gate_action == "cancel":
                                state.status = "cancelled"
                                break
                            if gate_action == "fail":
                                state.status = "failed"
                                break

                    _clear_infrastructure_waits(state, step_def.name)
                    self._advance_after_deterministic_step(
                        state, workflow, step_def, deterministic_result
                    )
                    await self._persist_workflow_state(task)
                    continue

                if step_def.type == "gate":
                    gate_result = await self._handle_gate_step(task, step_def, state, workflow)
                    if gate_result == "cancel":
                        state.status = "cancelled"
                        state.last_operator_instruction = None
                        break
                    if gate_result == "fail":
                        state.status = "failed"
                        state.last_operator_instruction = None
                        break
                    revise_target = _parse_revise_action(gate_result)
                    if revise_target is not None:
                        target_idx = self._find_step_index(workflow, revise_target)
                        if target_idx is None:
                            logger.error(
                                "Gate revise target step not found, failing workflow",
                                extra={
                                    "extra_data": {
                                        "task_id": task.task_id,
                                        "revise_target": revise_target,
                                    }
                                },
                            )
                            state.status = "failed"
                            break
                        if not state.last_revision_context:
                            gate_payload = state.pending_pause_payload or {}
                            context = str(gate_payload.get("context") or "").strip()
                            message = str(gate_payload.get("message") or "").strip()
                            revision_parts = [
                                (
                                    f"Gate '{step_def.name}' requested revision of "
                                    f"step '{revise_target}'."
                                )
                            ]
                            if message:
                                revision_parts.append(f"Gate message: {message}")
                            if context:
                                revision_parts.append(f"Gate context:\n{context}")
                            state.last_revision_context = "\n\n".join(revision_parts)
                        state.current_step_index = target_idx
                        # Reset attempt counter so the step gets fresh attempts
                        state.loop_iterations.pop(f"attempts:{revise_target}", None)
                        await self._persist_workflow_state(task)
                        continue
                    # "continue" → advance
                    state.current_step_index += 1
                    await self._persist_workflow_state(task)
                    continue

                # Skip this step if any of its input sources were skipped —
                # running without required input would produce garbage.
                if state.skipped_steps:
                    source_names = resolve_source_names(
                        step_def, state.current_step_index, workflow.steps
                    )
                    missing = [s for s in source_names if s in state.skipped_steps]
                    if missing:
                        logger.warning(
                            "Skipping step — input source was skipped",
                            extra={
                                "extra_data": {
                                    "task_id": task.task_id,
                                    "step": step_def.name,
                                    "missing_sources": missing,
                                }
                            },
                        )
                        state.skipped_steps.append(step_def.name)
                        _clear_infrastructure_waits(state, step_def.name)
                        state.current_step_index += 1
                        await self._persist_workflow_state(task)
                        continue

                # Run step
                try:
                    step_execution = await _await_with_workflow_budget(
                        self._execute_run_step(
                            task,
                            step_def,
                            state,
                            workflow,
                            on_progress=on_progress,
                            cancel_event=cancel_event,
                        )
                    )
                except (TransientExecutorUnavailable, ExecutorRecoveryTimeout) as exc:
                    deferred = await self._handle_transient_executor_unavailable(
                        task,
                        step_def,
                        state,
                        workflow,
                        exc,
                    )
                    if deferred:
                        return task
                    if (task.interaction_mode_override or workflow.interaction.mode) != "none":
                        raise TaskRecoveryBlocked(str(exc)) from exc
                    raise
                if isinstance(step_execution, tuple):
                    step_result, step_run_id = step_execution
                else:
                    step_result, step_run_id = step_execution, ""

                if step_result is None or step_result.error is not None:
                    # Step execution failed (e.g. mid-stream LLM error after
                    # internal retries).  Route through _handle_step_retry so
                    # the attempt counter is checked — the step may still have
                    # remaining attempts before exhaustion.
                    logger.warning(
                        "Step execution failed",
                        extra={
                            "extra_data": {
                                "task_id": task.task_id,
                                "step": step_def.name,
                            }
                        },
                    )
                    handled = await self._handle_step_retry(
                        task, step_def, state, workflow, evaluation=None, failure=step_result
                    )
                    if not handled:
                        state.status = "failed"
                        break
                    if task.status == TaskStatus.READY:
                        return task
                    continue

                # Store step output temporarily — will be committed to
                # state.step_outputs only after evaluation approves (or
                # if no evaluation is configured).  This prevents rejected
                # output from being visible to downstream steps.
                state.loop_iterations.pop(f"recovery:{step_def.name}", None)
                state.resume_failed_step = False
                pending_output = step_result.model_dump(mode="json")

                # Evaluate if configured
                completion = self._resolve_completion(step_def, workflow)
                if completion and completion.evaluate:
                    evaluation = await _await_with_workflow_budget(
                        self._evaluate_step(
                            step_def,
                            step_result,
                            state,
                            task,
                            workflow,
                        )
                    )

                    # Persist evaluation and update step_run status based
                    # on the evaluation decision.
                    eval_status = {
                        "approved": "approved",
                        "revise": "rejected",
                        "failed": "failed",
                    }.get(evaluation.decision, "rejected")
                    async with self._session_factory() as db_session:
                        await assert_task_execution_fence(db_session)
                        await update_step_run(
                            db_session,
                            step_run_id,
                            evaluation=evaluation.model_dump(mode="json"),
                            status=eval_status,
                            deliverable_id=(
                                None
                                if evaluation.decision == "revise"
                                else step_result.deliverable_id
                            ),
                        )
                        if step_result.deliverable_id is not None:
                            if evaluation.decision == "approved":
                                await update_deliverable_status(
                                    db_session,
                                    step_result.deliverable_id,
                                    status=DeliverableStatus.APPROVED,
                                    evaluator_feedback=None,
                                )
                            elif evaluation.decision == "revise":
                                await update_deliverable_status(
                                    db_session,
                                    step_result.deliverable_id,
                                    status=DeliverableStatus.REJECTED,
                                    evaluator_feedback=evaluation.feedback or evaluation.reasoning,
                                )
                        await db_session.commit()

                    logger.info(
                        "Step evaluation result",
                        extra={
                            "extra_data": {
                                "task_id": task.task_id,
                                "step": step_def.name,
                                "decision": evaluation.decision,
                            }
                        },
                    )

                    if evaluation.decision == "revise":
                        # Store feedback for retry
                        state.last_evaluation_feedback = evaluation.feedback or evaluation.reasoning

                        # Check on_reject config for review loops
                        if step_def.on_reject:
                            loop_handled = await self._handle_review_loop(
                                task, step_def, state, workflow
                            )
                            if loop_handled:
                                continue

                        # No review loop or loop exhausted — re-attempt this step
                        handled = await self._handle_step_retry(
                            task, step_def, state, workflow, evaluation
                        )
                        if not handled:
                            state.status = "failed"
                            break
                        continue

                    elif evaluation.decision == "failed":
                        if is_evaluator_malfunction(evaluation):
                            logger.error(
                                "Evaluator malfunction failed workflow",
                                extra={
                                    "extra_data": {
                                        "task_id": task.task_id,
                                        "step": step_def.name,
                                        "reasoning": evaluation.reasoning,
                                    }
                                },
                            )
                            state.status = "failed"
                            break
                        exhausted_action = self._get_on_exhausted(step_def, workflow)
                        handled = await self._handle_exhausted(
                            task, step_def, state, workflow, exhausted_action
                        )
                        if not handled:
                            state.status = "failed"
                            break
                        continue

                # Step approved or no evaluation — commit the output and advance.
                _clear_infrastructure_waits(state, step_def.name)
                if step_result.deliverable_id is not None and not (
                    completion and completion.evaluate
                ):
                    async with self._session_factory() as db_session:
                        await assert_task_execution_fence(db_session)
                        await update_deliverable_status(
                            db_session,
                            step_result.deliverable_id,
                            status=DeliverableStatus.APPROVED,
                            evaluator_feedback=None,
                        )
                        await update_step_run(
                            db_session,
                            step_run_id,
                            deliverable_id=step_result.deliverable_id,
                        )
                        await db_session.commit()

                state.step_outputs[step_def.name] = pending_output

                # Keep a continued session idle while a reachable future step
                # still references it. Otherwise close the approved step session.
                if step_result and step_result.session_id:
                    try:
                        if self._session_needed_by_future_reuse(
                            workflow,
                            state,
                            current_step_index=state.current_step_index,
                            current_step_name=step_def.name,
                            session_id=step_result.session_id,
                        ):
                            await self._session_manager.mark_idle(step_result.session_id)
                        else:
                            await self._session_manager.mark_completed(
                                step_result.session_id,
                                completion_reason="step_approved",
                            )
                    except Exception:
                        logger.warning(
                            "workflow: failed to mark step session completed",
                            extra={
                                "extra_data": {
                                    "session_id": step_result.session_id,
                                }
                            },
                        )

                await self._event_bus.publish(
                    Event(
                        type=EventType.STEP_COMPLETED,
                        data={
                            "task_id": task.task_id,
                            "step_name": step_def.name,
                            "step_index": state.current_step_index,
                        },
                    )
                )
                cluster_signals = getattr(self, "cluster_signals", None)
                if cluster_signals is not None:
                    await cluster_signals.publish_task_change(task.task_id)

                routed = await self._handle_step_outcome(
                    task, step_def, step_result, state, workflow
                )
                if routed == "failed":
                    state.status = "failed"
                    break
                if routed == "cancelled":
                    state.status = "cancelled"
                    break
                if routed == "routed":
                    if step_result.session_id and not self._session_needed_by_reuse_from_index(
                        workflow,
                        state,
                        start_step_index=state.current_step_index,
                        session_id=step_result.session_id,
                    ):
                        try:
                            await self._session_manager.mark_completed(
                                step_result.session_id,
                                completion_reason="reuse_route_exhausted",
                            )
                        except Exception:
                            logger.warning(
                                "workflow: failed to close routed reuse session",
                                extra={
                                    "extra_data": {
                                        "task_id": task.task_id,
                                        "step_name": step_def.name,
                                        "session_id": step_result.session_id,
                                    }
                                },
                                exc_info=True,
                            )
                    continue

                logger.info(
                    "Step approved, advancing",
                    extra={
                        "extra_data": {
                            "task_id": task.task_id,
                            "step": step_def.name,
                            "next_step_index": state.current_step_index + 1,
                        }
                    },
                )
                state.current_step_status = None
                state.pending_pause_type = None
                state.pending_pause_payload = None
                state.last_evaluation_feedback = None
                state.last_retry_reason = None
                state.last_revision_context = None
                state.last_operator_instruction = None
                state.current_step_index += 1
                await self._persist_workflow_state(task)

            # Workflow completed — determine final status.
            # If any steps were skipped due to exhaustion, the task failed.
            state.current_step_status = None
            state.pending_pause_type = None
            state.pending_pause_payload = None
            persisted_delivery_override = self._deterministic_completion_delivery_override(state)
            if persisted_delivery_override is not None:
                task.delivery = task.delivery.model_copy(
                    update={"mode": persisted_delivery_override}
                )

            if state.status == "cancelled":
                task.status = TaskStatus.CANCELLED
                task.result_summary = (
                    self._build_result_summary(state, workflow) or "Workflow cancelled"
                )
                task.completed_at = datetime.now(UTC)
            elif state.status == "failed" or state.skipped_steps:
                state.status = "failed"
                task.status = TaskStatus.FAILED
                failure_summary = self._build_failure_result_summary(state, workflow)
                if state.skipped_steps:
                    skipped = ", ".join(state.skipped_steps)
                    task.result_summary = (
                        f"Workflow failed: steps skipped after exhausting retries ({skipped})"
                    )
                else:
                    task.result_summary = failure_summary or "Workflow failed"
                task.completed_at = datetime.now(UTC)
            else:
                state.status = "completed"
                task.status = TaskStatus.COMPLETED
                task.result_summary = self._build_result_summary(state, workflow)
                task.completed_at = datetime.now(UTC)

            task.result_data = await self._build_result_data(task, state, workflow)
            task.applied_completion_mode, task.applied_completion_reason = (
                self._resolve_applied_completion(task, state)
            )

            await self._persist_task_final(task)

            WORKFLOWS_TOTAL.labels(
                workflow_name=workflow.name,
                status=task.status,
            ).inc()

        except StepInterrupted:
            current_status = await self._read_task_status(task.task_id)
            if current_status == TaskStatus.CANCELLED:
                state.status = "cancelled"
                state.current_step_status = None
                state.pending_pause_type = None
                state.pending_pause_payload = None
                task.status = TaskStatus.CANCELLED
                task.completed_at = datetime.now(UTC)
                WORKFLOWS_TOTAL.labels(workflow_name=workflow.name, status=task.status).inc()
            else:
                state.status = "paused"
                task.status = TaskStatus.PAUSED
                await self._persist_workflow_state(task)
                WORKFLOWS_TOTAL.labels(workflow_name=workflow.name, status=task.status).inc()
        except TimeoutError:
            logger.error(
                "Workflow execution timed out during active work",
                extra={"extra_data": {"task_id": task.task_id}},
            )
            state.status = "failed"
            state.current_step_status = None
            state.pending_pause_type = None
            state.pending_pause_payload = None
            task.status = TaskStatus.FAILED
            task.completed_at = datetime.now(UTC)
            task.result_summary = (
                f"Workflow timed out after {int(active_elapsed_seconds)}s of active execution"
            )
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await fail_running_step_runs_for_task(
                    db_session,
                    task.task_id,
                    datetime.now(UTC),
                    final_status="failed",
                )
                await db_session.commit()
            await self._persist_task_final(task)
            WORKFLOWS_TOTAL.labels(workflow_name=workflow.name, status="failed").inc()
        except (TaskRecoveryBlocked, IntarisDependencyError, StepProfileUnavailableError) as exc:
            # An unresolved effect, a permanent dependency denial, or pending
            # calls whose step profile is gone (settlement cannot judge them)
            # is neither a completed step nor permission to replay it. Preserve
            # its source; the reason is shown and the owner resumes after fixing it.
            from cognis.store.models import Task as TaskRow
            from cognis.store.queries import pause_running_task_for_infrastructure

            unsettled_expiry = False
            if isinstance(exc, IntarisDependencyError) and exc.transient:
                try:
                    if await self._defer_for_transient_intaris_failure(task, state, workflow, exc):
                        return task
                except TaskRecoveryBlocked:
                    unsettled_expiry = True
            terminal_failure = False
            if (
                isinstance(exc, IntarisDependencyError)
                and exc.transient
                and (task.interaction_mode_override or workflow.interaction.mode) == "none"
                and not unsettled_expiry
            ):
                async with self._session_factory() as db_session:
                    await assert_task_execution_fence(db_session)
                    row = await db_session.get(TaskRow, task.task_id)
                    if row is None:
                        raise StaleTaskExecutionOwner(task.task_id) from exc
                    result_data = dict(row.result_data or {})
                terminal_failure = True
                state.loop_iterations.pop(_TRANSIENT_INTARIS_DEFERRAL_KEY, None)
                task.status = TaskStatus.FAILED
                task.completed_at = datetime.now(UTC)
                task.result_summary = (
                    "Intaris stayed unavailable after automatic retries; "
                    "nothing is waiting for reconciliation."
                )
                result_data.pop("recovery_blocked", None)
                task.result_data = result_data
                task.workflow_state = state
                persist_failure = True
            if not terminal_failure:
                state.loop_iterations.pop(_TRANSIENT_INTARIS_DEFERRAL_KEY, None)
                state.status = "paused"
                state.current_step_status = "paused"
                state.resume_failed_step = True
                task.status = TaskStatus.PAUSED
                task.result_summary = str(exc)
                task.workflow_state = state
                async with self._session_factory() as db_session:
                    await assert_task_execution_fence(db_session)
                    row = await db_session.get(TaskRow, task.task_id)
                    if row is not None:
                        row.result_data = {
                            **(row.result_data or {}),
                            "recovery_blocked": {
                                "error_type": type(exc).__name__,
                                "reason": str(exc),
                            },
                        }
                    paused = await pause_running_task_for_infrastructure(
                        db_session,
                        task.task_id,
                        workflow_state=state.model_dump(mode="json"),
                        result_summary=str(exc),
                    )
                    if not paused:
                        await db_session.rollback()
                        raise StaleTaskExecutionOwner(task.task_id) from exc
                    await db_session.commit()
                await self._event_bus.publish(
                    Event(
                        type=EventType.TASK_PAUSED,
                        data={
                            "task_id": task.task_id,
                            "task_title": task.title,
                            "conversation_id": task.source_ref,
                            "reason": str(exc),
                        },
                    )
                )
                return task
        except StaleTaskExecutionOwner:
            raise
        except Exception as exc:
            logger.exception(
                "Workflow execution failed",
                extra={"extra_data": {"task_id": task.task_id}},
            )
            state.status = "failed"
            task.status = TaskStatus.FAILED
            task.completed_at = datetime.now(UTC)
            task.result_summary = f"Workflow failed ({type(exc).__name__})."
            if isinstance(exc, ExecutorRecoveryTimeout):
                task.result_summary = str(exc)
                task.result_data = task_input_result_data(task.result_data) | dict(exc.detail)
            elif isinstance(exc, TransientExecutorUnavailable):
                task.result_summary = str(exc)
            persist_failure = True

        if persist_failure:
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await fail_running_step_runs_for_task(
                    db_session,
                    task.task_id,
                    datetime.now(UTC),
                    final_status="failed",
                )
                await db_session.commit()
            await self._persist_task_final(task)
            WORKFLOWS_TOTAL.labels(workflow_name=workflow.name, status="failed").inc()

        # Clean up step sessions — only when the task has truly reached a
        # terminal state. Pausing a task (StepInterrupted) leaves
        # ``task.status == running`` and keeps the in-flight step session
        # in place so it can resume. Running cleanup on pause would mark
        # the session ``completed``, forcing a fresh session on resume
        # and losing the pending tool call context.
        is_terminal = task.status in {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
        if self._notification_service is not None and is_terminal:
            await self._notification_service.mark_task_notifications_terminal(
                task.task_id,
                reason=f"task_{task.status}",
            )
        if is_terminal:
            await self._cleanup_step_sessions(task)

        duration = (datetime.now(UTC) - start_time).total_seconds()
        WORKFLOW_DURATION.labels(workflow_name=workflow.name).observe(duration)

        # Deliver result
        if is_terminal:
            await self._deliver_task_result(task)

        return task

    def _advance_after_deterministic_step(
        self,
        state: WorkflowState,
        workflow: Workflow,
        step_def: StepDefinition,
        result: _DeterministicStepResult,
    ) -> None:
        """Route to the next step after a deterministic step that did not end the workflow."""
        next_index = result.next_step_index
        if next_index is None:
            next_index = state.current_step_index + 1
        if result.route_loop_key is not None and result.route_loop_iterations is not None:
            state.loop_iterations[result.route_loop_key] = result.route_loop_iterations
        if result.revision_context is not None:
            state.last_revision_context = result.revision_context
        self._apply_deterministic_route(
            state,
            workflow,
            source_index=state.current_step_index,
            target_index=next_index,
            reason=self._deterministic_route_reason(step_def, result.output),
        )
        state.current_step_status = None
        state.pending_pause_type = None
        state.pending_pause_payload = None
        state.current_step_index = next_index

    async def run_schedule_precheck(
        self,
        *,
        task: TaskModel,
        workflow: Workflow,
        trigger_context: dict[str, str],
        fire_id: str,
        attempt: int,
        before_write: Callable[[], Awaitable[None]],
    ) -> PrecheckOutcome:
        """Run a schedule fire's leading deterministic steps before its task exists.

        Steps run through the task path (``_execute_deterministic_step``) and
        change only the in-memory state. The precheck stops at the first step a
        task has to run: an agent or gate step, a ``complete`` step that would
        notify, a backward route, or the end of the workflow. A ``complete``
        step that finishes silently makes the fire idle. Approvals cannot be
        awaited: every call runs unattended, so an escalation is a denial.
        """
        for index, step in enumerate(workflow.steps):
            reuse_source = resolve_effective_input(step, index, workflow.steps).reuse_session_from
            if reuse_source is not None and any(
                candidate.name == reuse_source and candidate.type in _DETERMINISTIC_STEP_TYPES
                for candidate in workflow.steps
            ):
                raise PrecheckError(
                    "unsupported_workflow",
                    f"Step '{step.name}' continues the session of a deterministic step.",
                )
        state = pin_effective_workflow(WorkflowState(), workflow)
        task = task.model_copy(
            update={"workflow_state": state, "interaction_mode_override": "none"}
        )
        precheck = _PrecheckRun(
            fire_id=fire_id,
            attempt=attempt,
            trigger_context=trigger_context,
            before_write=before_write,
        )
        from cognis.core.agent_registry import AgentRegistry

        token = _CURRENT_PRECHECK.set(precheck)
        try:
            async with asyncio.timeout(SCHEDULE_PRECHECK_TIMEOUT_SECONDS):
                agent = await AgentRegistry(self._session_factory).get(
                    task.agent_id, owner_email=task.created_by
                )
                # The scheduler is not a task run: bind the identity the task's
                # own run of these steps would have.
                with task_runtime_context(task, agent):
                    return await self._run_precheck_steps(task, workflow, state)
        except TimeoutError as exc:
            raise PrecheckError(
                "timeout",
                f"The precheck did not finish within {SCHEDULE_PRECHECK_TIMEOUT_SECONDS} seconds.",
            ) from exc
        except (TransientExecutorUnavailable, ExecutorRecoveryTimeout) as exc:
            raise PrecheckError("executor_unavailable", "No executor was available.") from exc
        finally:
            _CURRENT_PRECHECK.reset(token)

    async def _run_precheck_steps(
        self, task: TaskModel, workflow: Workflow, state: WorkflowState
    ) -> PrecheckOutcome:
        # Routes only move forward here (a backward route ends the precheck),
        # so every step runs at most once.
        wake: datetime | None = None
        while state.current_step_index < len(workflow.steps):
            index = state.current_step_index
            step_def = workflow.steps[index]
            if step_def.type not in _DETERMINISTIC_STEP_TYPES:
                return PrecheckWork(state, f"Work for step '{step_def.name}'.", wake)
            state.current_step_status = "running"
            state.routing_skips.pop(step_def.name, None)
            result = await self._execute_deterministic_step(
                task, step_def, state, workflow, cancel_event=None
            )
            tool_error = bool(result.output.metadata.get("tool_error"))
            if result.step_run_status == "failed" or result.error_action is not None or tool_error:
                # Whatever its on_error or fail_on_error, a failed check must never
                # read as nothing to do. A tool's error text is tool output; report
                # only the step's summary then.
                detail = (
                    result.output.summary
                    if tool_error or not result.output.error
                    else result.output.error
                )
                raise PrecheckError(
                    "step_failed",
                    f"Step '{step_def.name}' failed: {' '.join(str(detail).split())[:200]}",
                )
            if result.step_run_status not in {"approved", "skipped"}:
                raise PrecheckError("step_failed", f"Step '{step_def.name}' did not finish.")
            if result.step_run_status == "approved" and "next_wake_at" in result.output.outputs:
                wake = _precheck_wake_time(step_def.name, result.output.outputs["next_wake_at"])
            if result.workflow_status is not None:
                completed = state.model_copy(deep=True)
                completed.step_outputs[step_def.name] = result.output.model_dump(mode="json")
                mode, _ = self._resolve_applied_completion(
                    task.model_copy(update={"status": TaskStatus.COMPLETED}), completed
                )
                if result.workflow_status == "completed" and mode == "silent":
                    return PrecheckIdle(result.output.summary, wake)
                # The task runs this step itself and delivers its result.
                return PrecheckWork(state, f"Work for step '{step_def.name}'.", wake)
            state.resume_failed_step = False
            state.step_outputs[step_def.name] = result.output.model_dump(mode="json")
            self._advance_after_deterministic_step(state, workflow, step_def, result)
            if state.current_step_index <= index:
                return PrecheckWork(state, f"Work for step '{step_def.name}'.", wake)
        return PrecheckWork(state, "The workflow ended without a completion step.", wake)

    async def _precheck_session(
        self,
        precheck: _PrecheckRun,
        task: TaskModel,
        agent: AgentDefinition,
        *,
        agent_profile_id: str | None,
        session_policy: dict[str, Any],
    ) -> tuple[Any, Any]:
        """Return the schedule's precheck session for the current UTC day.

        Each schedule has one hidden task-type conversation (context ref = the
        schedule ID, never a task ID) with one root session per UTC day, owner,
        agent, profile and project; ``_continue_shared_session`` continues or
        rotates it, as for deliverable action keys. The scheduler holds the
        schedule's fire lease, so one precheck uses it at a time.
        """
        if precheck.session is not None:
            conversation, session = precheck.session
            if session.agent_id == agent.agent_id and session.agent_profile_id == agent_profile_id:
                return conversation, session
        from sqlalchemy import select as sa_select

        from cognis.core.session import _to_conversation_model, _to_session_model
        from cognis.models.session import ConversationContext
        from cognis.store.models import Conversation
        from cognis.store.queries import get_session_row

        schedule_id = task.source_ref
        if not schedule_id:
            raise PrecheckError("unsupported_workflow", "The precheck has no schedule.")
        async with self._session_factory() as db_session:
            conversation_row = (
                await db_session.execute(
                    sa_select(Conversation)
                    .where(
                        Conversation.context_type == "task",
                        Conversation.context_ref == schedule_id,
                        Conversation.user_email == task.created_by,
                        Conversation.agent_id == agent.agent_id,
                        Conversation.status != "deleted",
                    )
                    .order_by(Conversation.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            session_row = (
                await get_session_row(db_session, conversation_row.active_session_id)
                if conversation_row is not None and conversation_row.active_session_id
                else None
            )
        continued = None
        session = _to_session_model(session_row) if session_row is not None else None
        if conversation_row is not None and session is not None:
            continued = await self._continue_shared_session(
                _to_conversation_model(conversation_row),
                session,
                task,
                agent,
                agent_profile_id=agent_profile_id,
                session_policy=session_policy,
                rotate=session.started_at is None
                or session.started_at.astimezone(UTC).date() != datetime.now(UTC).date(),
                intention=_SCHEDULE_PRECHECK_INTENTION,
                runtime_task_id=None,
                step_name=None,
            )
        if continued is None:
            # Intaris derives project policy from the conversation's project, so
            # a schedule moved to another project starts a new conversation; the
            # schedule's previous session ends.
            if session is not None and self._is_reusable_step_session_status(session.status):
                await self._session_manager.mark_completed(
                    session.session_id, completion_reason="rotated"
                )
            with scoped_runtime_context(
                access_context=RuntimeAccessContext(
                    user_email=task.created_by,
                    agent_id=agent.agent_id,
                    agent_owner_email=agent.owner_email,
                    agent_type=agent.agent_type,
                    session_id=None,
                    conversation_id=None,
                    workflow_step=True,
                    interaction_mode_override="none",
                    session_policy=session_policy,
                )
            ):
                continued = await self._session_manager.create_conversation_with_root_session(
                    user_email=task.created_by,
                    agent_id=agent.agent_id,
                    agent_profile_id=agent_profile_id,
                    context=ConversationContext(type="task", ref=schedule_id),
                    title=f"Schedule checks: {task.title}",
                    title_source="manual",
                    intention=_SCHEDULE_PRECHECK_INTENTION,
                    project_id=task.project_id,
                )
        precheck.session = continued
        return continued

    async def _open_deterministic_step_run(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        generation: int,
    ) -> tuple[str, dict[str, Any], Any]:
        """Return the step run of this generation, creating it when absent.

        The third value is the existing step run to recover, or None for a new run.
        """
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            latest = await get_latest_step_run_for_task_step(
                db_session,
                task.task_id,
                step_def.name,
                attempt_number=task.attempt_number,
                current_revision_only=True,
            )
            latest_runtime = (
                dict(latest.runtime_info)
                if latest is not None and isinstance(latest.runtime_info, dict)
                else {}
            )
            if latest is not None and latest_runtime.get("deterministic_generation") == generation:
                return latest.step_run_id, latest_runtime, latest
            step_run_id = f"sr_{uuid.uuid4().hex}"
            runtime_info: dict[str, Any] = {
                "deterministic_step": True,
                "deterministic_substate": "rendering",
                "deterministic_generation": generation,
                "dispatch_started": False,
            }
            await create_step_run(
                db_session,
                task_id=task.task_id,
                step_name=step_def.name,
                step_type=step_def.type,
                agent_id=task.agent_id,
                attempt=generation + 1,
                attempt_number=task.attempt_number,
                step_run_id=step_run_id,
                workspace_root=task.workspace_root,
                working_directory=task.working_directory,
                runtime_info=runtime_info,
                status="pending",
                started_at=datetime.now(UTC),
            )
            await update_step_run(
                db_session,
                step_run_id,
                status="running",
                runtime_info=runtime_info,
            )
            await db_session.commit()
            return step_run_id, runtime_info, None

    async def _execute_deterministic_step(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        *,
        cancel_event: asyncio.Event | None,
    ) -> _DeterministicStepResult:
        """Execute or recover one controller-owned deterministic step."""

        started = asyncio.get_running_loop().time()
        replay_refused = state.resume_failed_step and await self._resume_deterministic_generation(
            task, step_def, state
        )
        generation = state.loop_iterations.get(f"deterministic_generation:{step_def.name}", 0)
        precheck = _CURRENT_PRECHECK.get()
        if precheck is not None:
            step_run_id = precheck.step_run_id(step_def.name)
            runtime_info: dict[str, Any] = {
                "deterministic_step": True,
                "deterministic_substate": "rendering",
                "deterministic_generation": generation,
                "dispatch_started": False,
            }
            latest = None
        else:
            step_run_id, runtime_info, latest = await self._open_deterministic_step_run(
                task, step_def, generation
            )

        try:
            if latest is not None:
                recovered = await self._recover_deterministic_step(
                    latest,
                    step_def=step_def,
                    workflow=workflow,
                )
                if recovered is not None:
                    if replay_refused:
                        recovered.output = recovered.output.model_copy(
                            update={
                                "summary": (
                                    f"Retry did not run step '{step_def.name}' again: its "
                                    "side-effecting call ran or may have run, or is not "
                                    "reconciled. Reconcile its external effects, then start "
                                    "a new run of the task."
                                )
                            }
                        )
                    DETERMINISTIC_STEPS_TOTAL.labels(
                        step_type=step_def.type,
                        status=f"recovered_{recovered.step_run_status}",
                    ).inc()
                    await self._complete_deterministic_receipts(runtime_info)
                    return recovered

            if precheck is None:
                await self._event_bus.publish(
                    Event(
                        type=EventType.STEP_STARTED,
                        data={
                            "task_id": task.task_id,
                            "step_name": step_def.name,
                            "step_run_id": step_run_id,
                            "deterministic_step": True,
                        },
                    )
                )

            renderer = WorkflowRenderer()
            context = self._deterministic_render_context(
                task,
                state,
                workflow,
                step_def,
                trigger_context=await self._task_trigger_context(task),
            )
            if step_def.when is not None:
                when_result = renderer.render_expression(step_def.when, context)
                runtime_info["when"] = build_render_audit_record(
                    template=step_def.when,
                    rendered=when_result,
                )
                await self._persist_deterministic_checkpoint(
                    step_run_id,
                    runtime_info=runtime_info,
                )
                if not when_result:
                    output_config = step_def.on_skip or DeterministicOutputConfig(
                        summary=f"Skipped deterministic step '{step_def.name}'.",
                        metadata={"skipped": True, "skip_reason": "when_false"},
                    )
                    output = normalize_deterministic_output(
                        output_config,
                        renderer,
                        context,
                        step_type=step_def.type,
                    )
                    output.metadata.update({"skipped": True, "skip_reason": "when_false"})
                    return await self._finalize_deterministic_step(
                        task,
                        step_def,
                        step_run_id,
                        runtime_info,
                        output,
                        status="skipped",
                        next_step_index=self._explicit_next_index(
                            workflow,
                            step_def.next,
                            state.current_step_index + 1,
                        ),
                    )

            if step_def.type == "condition":
                return await self._execute_condition_step(
                    task,
                    step_def,
                    state,
                    workflow,
                    step_run_id,
                    runtime_info,
                    renderer,
                    context,
                )
            if step_def.type == "complete":
                return await self._execute_complete_step(
                    task,
                    step_def,
                    step_run_id,
                    runtime_info,
                    renderer,
                    context,
                )
            return await self._execute_tool_call_step(
                task,
                step_def,
                state,
                workflow,
                step_run_id,
                runtime_info,
                renderer,
                context,
                cancel_event=cancel_event,
            )
        except (
            StaleTaskExecutionOwner,
            StepInterrupted,
            TransientExecutorUnavailable,
            ExecutorRecoveryTimeout,
            _SharedActionSessionBusy,
        ):
            raise
        except TruncatedToolOutputError as exc:
            return await self._fail_deterministic_step(
                task, step_def, step_run_id, runtime_info, str(exc)
            )
        except IntarisDependencyError as exc:
            if exc.transient and not (
                step_def.type == "program" and runtime_info.get("dispatch_started") is True
            ):
                raise
            return await self._fail_deterministic_step(
                task, step_def, step_run_id, runtime_info, str(exc)
            )
        except StepProfileUnavailableError as exc:
            if runtime_info.get("dispatch_started") is True:
                # An interrupted dispatch keeps its pending receipt: the task
                # pauses (recovery blocked) and resumes it once the profile exists.
                raise
            # Never dispatched. on_error cannot continue or skip past it: an
            # interactive task asks for attention, an unattended one fails.
            return await self._fail_deterministic_step(
                task,
                step_def,
                step_run_id,
                runtime_info,
                exc.message,
                output=StepOutput(
                    summary=exc.message,
                    outputs={},
                    metadata={
                        "deterministic_step": True,
                        "step_type": step_def.type,
                        "error_code": exc.code,
                        **exc.details(),
                    },
                    error=exc.message,
                ),
                action_override="gate",
            )
        except Exception as exc:
            logger.exception(
                "workflow: deterministic step failed",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step": step_def.name,
                        "step_type": step_def.type,
                    }
                },
            )
            return await self._fail_deterministic_step(
                task,
                step_def,
                step_run_id,
                runtime_info,
                str(exc) or exc.__class__.__name__,
            )
        finally:
            DETERMINISTIC_STEP_DURATION.labels(step_type=step_def.type).observe(
                asyncio.get_running_loop().time() - started
            )

    async def _resume_deterministic_generation(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
    ) -> bool:
        """Choose what an explicit resume of this deterministic step runs.

        A settled failure runs as a new generation with a new call identity when
        the call is read-only or its dispatch never started. Any other failure is
        kept: its call ran or may have run, or its durable dispatch is still
        unsettled, and only explicit reconciliation may run it again. Returns
        whether such a failure was kept. The decision is persisted before anything
        runs, so a restart continues it instead of deciding again.
        """
        key = f"deterministic_generation:{step_def.name}"
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            latest = await get_latest_step_run_for_task_step(
                db_session,
                task.task_id,
                step_def.name,
                attempt_number=task.attempt_number,
                current_revision_only=True,
            )
        runtime = (
            dict(latest.runtime_info)
            if latest is not None and isinstance(latest.runtime_info, dict)
            else {}
        )
        generation = runtime.get("deterministic_generation")
        if (
            latest is None
            or not isinstance(generation, int)
            or generation < state.loop_iterations.get(key, 0)
        ):
            return False
        state.loop_iterations[key] = generation
        if latest.status != "failed":
            return False
        call_identity = runtime.get("call_identity")
        fence = current_task_execution_fence()
        unsettled = (
            fence is not None
            and isinstance(call_identity, str)
            and any(
                d["call_id"] == call_identity
                for batch in (await fence.recovery_batches()).values()
                for d in batch.get("tool_calls", [])
            )
        )
        if unsettled or not (
            runtime.get("dispatch_started") is False
            or (runtime.get("tool_read_only") is True and not runtime.get("program_execution"))
        ):
            return True
        state.loop_iterations[key] = generation + 1
        state.resume_failed_step = False
        await self._persist_workflow_state(task)
        return False

    async def _recover_deterministic_step(
        self,
        latest: Any,
        *,
        step_def: StepDefinition,
        workflow: Workflow,
    ) -> _DeterministicStepResult | None:
        runtime_info = dict(latest.runtime_info or {})
        substate = runtime_info.get("deterministic_substate")
        terminal_statuses = {"approved", "skipped", "failed", "paused"}
        if latest.status in terminal_statuses and isinstance(latest.output, dict):
            return self._deterministic_result_from_persisted(
                latest.step_run_id,
                latest.status,
                latest.output,
                runtime_info,
                workflow,
            )
        if substate == "persisted" and isinstance(latest.output, dict):
            terminal_status = str(runtime_info.get("terminal_status") or "approved")
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    latest.step_run_id,
                    status=terminal_status,
                    completed_at=datetime.now(UTC),
                )
                await db_session.commit()
            return self._deterministic_result_from_persisted(
                latest.step_run_id,
                terminal_status,
                latest.output,
                runtime_info,
                workflow,
            )
        if substate == "executing" and runtime_info.get("durable_tool_dispatch") is True:
            return None
        if substate == "executing" and runtime_info.get("tool_read_only") is not True:
            runtime_info["ambiguous_side_effect"] = True
            message = (
                "Program execution outcome is ambiguous after restart; the program was not replayed."
                if runtime_info.get("program_execution") is True
                else (
                    "Deterministic tool dispatch outcome is ambiguous after restart; "
                    "the side-effecting or unknown tool was not replayed."
                )
            )
            return await self._fail_deterministic_step(
                SimpleNamespace(task_id=latest.task_id),
                step_def,
                latest.step_run_id,
                runtime_info,
                message,
            )
        return None

    def _deterministic_result_from_persisted(
        self,
        step_run_id: str,
        status: str,
        raw_output: dict[str, Any],
        runtime_info: dict[str, Any],
        workflow: Workflow,
    ) -> _DeterministicStepResult:
        exhausted = runtime_info.get("condition_exhausted") is True
        target_name = runtime_info.get("selected_target")
        next_index = runtime_info.get("next_step_index")
        if not exhausted and isinstance(target_name, str):
            next_index = self._find_step_index(workflow, target_name)
        return _DeterministicStepResult(
            output=StepOutput.model_validate(
                {
                    **raw_output,
                    "attachments": project_workflow_attachments(raw_output.get("attachments")),
                }
            ),
            step_run_id=step_run_id,
            step_run_status=status,
            next_step_index=next_index if isinstance(next_index, int) else None,
            workflow_status=(
                str(runtime_info["workflow_status"])
                if runtime_info.get("workflow_status") in {"completed", "failed"}
                else None
            ),
            delivery_mode_override=(
                str(runtime_info["delivery_mode_override"])
                if isinstance(runtime_info.get("delivery_mode_override"), str)
                else None
            ),
            error_action=(
                str(runtime_info["error_action"])
                if isinstance(runtime_info.get("error_action"), str)
                else None
            ),
            route_loop_key=(
                str(runtime_info["route_loop_key"])
                if isinstance(runtime_info.get("route_loop_key"), str)
                else None
            ),
            route_loop_iterations=(
                int(runtime_info["route_loop_iterations"])
                if isinstance(runtime_info.get("route_loop_iterations"), int)
                else None
            ),
            revision_context=(
                str(runtime_info["revision_context"])
                if isinstance(runtime_info.get("revision_context"), str)
                else None
            ),
        )

    async def _execute_condition_step(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        step_run_id: str,
        runtime_info: dict[str, Any],
        renderer: WorkflowRenderer,
        context: dict[str, Any],
    ) -> _DeterministicStepResult:
        assert step_def.condition is not None
        selected = renderer.render_expression(step_def.condition.if_, context)
        target_name = step_def.condition.then if selected else step_def.condition.else_
        next_index = self._explicit_next_index(
            workflow,
            target_name,
            state.current_step_index + 1,
        )
        if (
            target_name is not None
            and next_index <= state.current_step_index
            and step_def.condition.max_loop_iterations is not None
        ):
            loop_key = f"condition:{step_def.name}->{target_name}"
            current_iterations = state.loop_iterations.get(loop_key, 0)
            if current_iterations >= step_def.condition.max_loop_iterations:
                runtime_info.update(
                    {
                        "selected_branch": "exhausted",
                        "selected_target": target_name,
                        "condition_exhausted": True,
                        "next_step_index": state.current_step_index + 1,
                        "loop_key": loop_key,
                        "loop_iterations": current_iterations,
                        "max_loop_iterations": step_def.condition.max_loop_iterations,
                    }
                )
                return await self._fail_deterministic_step(
                    task,
                    step_def,
                    step_run_id,
                    runtime_info,
                    (
                        f"Condition route '{step_def.name}' exhausted after "
                        f"{current_iterations} backward iterations."
                    ),
                    action_override=step_def.condition.on_exhausted,
                )
            runtime_info.update(
                {
                    "route_loop_key": loop_key,
                    "route_loop_iterations": current_iterations + 1,
                }
            )
        if (
            target_name is not None
            and next_index <= state.current_step_index
            and step_def.condition.revision_source is not None
        ):
            revision_source = step_def.condition.revision_source
            source_index = self._find_step_index(workflow, revision_source)
            source_payload = state.step_outputs.get(revision_source)
            if source_index is None or not isinstance(source_payload, dict):
                raise ValueError(
                    f"condition revision_source {revision_source!r} has no completed output"
                )
            source_output = StepOutput.model_validate(source_payload)
            runtime_info["revision_context"] = self._build_revision_context(
                workflow.steps[source_index],
                source_output,
            )
        branch = "then" if selected else "else"
        output_config = step_def.condition.output or DeterministicOutputConfig(
            summary=f"Condition '{step_def.name}' selected the {branch} branch.",
        )
        output = normalize_deterministic_output(
            output_config,
            renderer,
            context,
            step_type=step_def.type,
        )
        output.metadata.update(
            {
                "condition_result": selected,
                "selected_branch": branch,
                "selected_target": target_name,
            }
        )
        runtime_info.update(
            {
                "condition": build_render_audit_record(
                    template=step_def.condition.if_,
                    rendered=selected,
                ),
                "condition_expression": step_def.condition.if_,
                "selected_branch": branch,
                "selected_target": target_name,
                "next_step_index": next_index,
            }
        )
        return await self._finalize_deterministic_step(
            task,
            step_def,
            step_run_id,
            runtime_info,
            output,
            status="approved",
            next_step_index=next_index,
        )

    async def _execute_complete_step(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        step_run_id: str,
        runtime_info: dict[str, Any],
        renderer: WorkflowRenderer,
        context: dict[str, Any],
    ) -> _DeterministicStepResult:
        assert step_def.complete is not None
        complete = step_def.complete
        notification = complete.notification
        if complete.delivery_mode_override == "silent" and notification is None:
            notification = StepCompletionNotification(
                mode="silent",
                reason=renderer.render_text(complete.summary, context),
            )
        output = StepOutput(
            summary=renderer.render_text(complete.summary, context),
            content=renderer.render_text(complete.content, context) if complete.content else "",
            outputs=renderer.render_native(complete.outputs, context),
            metadata={
                "deterministic_step": True,
                "step_type": step_def.type,
                "completion_status": complete.status,
                "delivery_mode_override": complete.delivery_mode_override,
            },
            notification=notification,
        )
        runtime_info.update(
            {
                "workflow_status": complete.status,
                "delivery_mode_override": complete.delivery_mode_override,
            }
        )
        return await self._finalize_deterministic_step(
            task,
            step_def,
            step_run_id,
            runtime_info,
            output,
            status="approved",
            workflow_status=complete.status,
            delivery_mode_override=complete.delivery_mode_override,
        )

    async def _execute_tool_call_step(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        step_run_id: str,
        runtime_info: dict[str, Any],
        renderer: WorkflowRenderer,
        context: dict[str, Any],
        *,
        cancel_event: asyncio.Event | None,
    ) -> _DeterministicStepResult:
        is_program = step_def.type == "program"
        recovering_dispatch = (
            not is_program
            and runtime_info.get("durable_tool_dispatch") is True
            and runtime_info.get("deterministic_substate") == "executing"
        )
        # The interrupted dispatch's arguments; the audit below is re-rendered.
        dispatched_args_digest = (runtime_info.get("render") or {}).get("rendered_args_digest")
        program_config: ProgramStepConfig | None = None
        tool_config = None
        tool_name: str
        rendered_args: dict[str, Any]
        audit_template: Any
        audit_rendered: Any
        dispatch_timeout: int | None
        if is_program:
            assert step_def.program is not None
            program_config = step_def.program
            tool_name = PYTHON_EXECUTE_TOOL_NAME
            rendered_inputs = renderer.render_native(program_config.inputs, context)
            if not isinstance(rendered_inputs, dict):
                raise ValueError("program inputs must render to an object")
            _validate_program_json_value(
                program_config.input_schema,
                rendered_inputs,
                label="program inputs",
            )
            rendered_args = {
                "code": program_config.code,
                "description": program_config.description,
                "inputs": rendered_inputs,
                "expected_generation": None,
                "output_schema": program_config.output_schema,
            }
            if program_config.limits is not None:
                rendered_args["limits"] = program_config.limits.model_dump(
                    mode="json",
                    exclude_none=True,
                )
            audit_template = {"inputs": program_config.inputs}
            audit_rendered = {"inputs": rendered_inputs}
            dispatch_timeout = None
        else:
            assert step_def.tool_call is not None
            tool_config = step_def.tool_call
            tool_name = tool_config.tool
            rendered_args = renderer.render_native(tool_config.args, context)
            if not isinstance(rendered_args, dict):
                raise ValueError("deterministic tool_call args must render to an object")
            audit_template = tool_config.args
            audit_rendered = rendered_args
            dispatch_timeout = tool_config.timeout_seconds

        call_identity = self._deterministic_call_identity(
            task,
            step_def,
            step_run_id,
        )
        render_audit = build_render_audit_record(
            template=audit_template,
            rendered=audit_rendered,
            redact_keys=(set(tool_config.redact_args) if tool_config is not None else set()),
        )
        if recovering_dispatch and dispatched_args_digest != render_audit["rendered_args_digest"]:
            # Checked before runtime_info changes: the step run keeps the binding
            # of the interrupted dispatch for explicit reconciliation.
            raise RuntimeError(
                "Deterministic step arguments changed after the interrupted dispatch; "
                "the call was not replayed."
            )
        runtime_info.update(
            {
                "call_identity": call_identity,
                "tool_name": tool_name,
                "render": render_audit,
            }
        )
        pinned_program_digest: str | None = None
        if is_program:
            assert program_config is not None
            pinned_program_digest = _program_digest(program_config)
            runtime_info.update(
                {
                    "program_digest": pinned_program_digest,
                    "program_tool_ids": list(program_config.tools),
                    "program_execution": True,
                }
            )
        # The render audit is persisted with the resolved step identity below. A
        # crash before that re-renders the same deterministic call identity.
        phase_seconds: dict[str, float] = {}
        phase_started = time.perf_counter()

        def end_phase(name: str) -> None:
            nonlocal phase_started
            now = time.perf_counter()
            phase_seconds[name] = round(now - phase_started, 4)
            phase_started = now

        primary_agent, agent = await self._resolve_step_agents(task, step_def)
        if primary_agent is None or agent is None:
            raise RuntimeError("could not resolve task agent for deterministic tool_call")
        profile = resolve_agent_profile(
            agent,
            task.agent_profile_id,
            source="task",
        )
        session_policy = _effective_task_session_policy(task, workflow)
        step_index = self._find_step_index(workflow, step_def.name) or 0
        reuse_source = resolve_effective_input(
            step_def, step_index, workflow.steps
        ).reuse_session_from
        precheck = _CURRENT_PRECHECK.get()
        if precheck is not None:
            # run_schedule_precheck rejects workflows whose steps continue sessions.
            assert not reuse_source
            conversation, session = await self._precheck_session(
                precheck,
                task,
                agent,
                agent_profile_id=profile.profile_id,
                session_policy=session_policy,
            )
        elif reuse_source and not await self._has_prior_step_session(task, step_def):
            conversation, session, source_run, recovery = await self._reuse_source_step_session(
                task,
                step_def,
                agent,
                source_name=reuse_source,
                agent_profile_id=profile.profile_id,
                session_policy=session_policy,
            )
            runtime_info.update(
                {
                    "reuse_session_from": reuse_source,
                    "reuse_source_step_run_id": source_run.step_run_id,
                    "reuse_recovery": recovery,
                }
            )
        else:
            conversation, session, _ = await self._reuse_or_create_step_session(
                task,
                step_def,
                agent,
                agent_profile_id=profile.profile_id,
                session_policy=session_policy,
                require_same_conversation=bool(reuse_source),
                continue_deterministic=not is_program and not reuse_source,
                wait_for_shared_session=(
                    state.loop_iterations.get("shared_action_session_waits", 0)
                    < SHARED_ACTION_SESSION_MAX_WAITS
                ),
            )
        if reuse_source:
            if self._session_cache is None:
                raise RuntimeError(
                    f"Cannot establish an evidence boundary for reused step {step_def.name!r}"
                )
            await self._refresh_reused_session_authoritatively(session, step_def.name)
            reset_tool_state = getattr(self._session_cache, "reset_step_tool_state", None)
            if callable(reset_tool_state):
                await reset_tool_state(session.session_id)
            if session.status == "idle":
                if not await self._session_manager.mark_active(session.session_id):
                    raise RuntimeError("The reused step session is no longer available")
                session.status = "active"
        from cognis.core.workflow_step_scope import WorkflowStepScope, refresh_scope_origin

        scope_origin = await refresh_scope_origin(
            task, self._session_factory, schedule_precheck=precheck is not None
        )
        scope_task = scope_origin.task
        # Local audit only: never extend the frozen declaration or Intaris evidence.
        runtime_info["scope_origin_reason"] = scope_origin.reason
        runtime_info["scope_authority"] = scope_task.creation_origin
        runtime_info["scope_authorizing_agent_id"] = scope_origin.authorizing_agent_id
        # Persist resolved identity before dispatch. Continuation never broadens the
        # frozen step scope, and retries retain the target's conversation and receipts.
        await self._persist_deterministic_checkpoint(
            step_run_id,
            runtime_info=runtime_info,
            agent_profile_id=profile.profile_id,
            conversation_id=conversation.conversation_id,
            session_id=session.session_id,
            intaris_session_id=session.intaris_session_id,
        )
        end_phase("session")
        workflow_step_scope = WorkflowStepScope.build(
            task=scope_task,
            workflow=workflow,
            state=state,
            step=step_def,
            session_id=session.intaris_session_id or session.session_id,
            step_run_id=step_run_id,
            logical_call_id=call_identity,
            rendered_args=rendered_args,
        )
        executor_agent = self._executor_agent_for_step(primary_agent, agent)
        # A precheck's calls belong to its step session; the task does not exist yet.
        runtime_task_id = None if precheck is not None else task.task_id
        from cognis.core.artifact_sharing import grant_referenced_inputs

        async with self._session_factory() as db_session:
            await grant_referenced_inputs(
                db_session,
                owner_email=task.created_by,
                source_agent_id=task.agent_id,
                target_session_id=session.session_id,
                text=json.dumps(
                    {"inputs": rendered_args["inputs"]} if is_program else rendered_args
                ),
            )
            await db_session.commit()
        access_context = RuntimeAccessContext(
            user_email=task.created_by,
            agent_id=executor_agent.agent_id,
            agent_owner_email=executor_agent.owner_email,
            agent_type=executor_agent.agent_type,
            session_id=session.session_id,
            conversation_id=conversation.conversation_id,
            task_id=runtime_task_id,
            step_name=step_def.name,
            step_run_id=step_run_id,
            parent_session_id=session.parent_session_id,
            delegation_mode=session.delegation_mode,
            workflow_step=True,
            interaction_mode=task.interaction_mode_override or workflow.interaction.mode,
            interaction_mode_override=task.interaction_mode_override,
            session_policy=session_policy,
        )
        from cognis.data_sql import executor_sql_required

        sql_uses_executor = tool_name == "data_sql" and executor_sql_required(rendered_args)
        runtime = await self._resolve_step_runtime(
            agent=agent,
            executor_agent=executor_agent,
            user_email=task.created_by,
            access_context=access_context,
            conversation_id=conversation.conversation_id,
            task_id=runtime_task_id,
            cancel_event=cancel_event,
            execution_fence=current_task_execution_fence(),
            only_tool=None if is_program or sql_uses_executor else tool_name,
        )
        dispatch_timer: asyncio.Timeout | None = None
        try:
            end_phase("runtime")
            registry = runtime.tool_registry
            registered = registry.get(tool_name) if registry is not None else None
            if registered is None:
                raise ValueError(f"deterministic step references unknown tool {tool_name!r}")
            if is_program:
                _validate_program_tool_wrapper(registered)
            allow_side_effects = (
                tool_config.allow_side_effects
                if tool_config is not None
                else program_config.allow_side_effects
                if program_config is not None
                else False
            )
            if is_program and workflow_step_scope.authorized_by != "owner_configured":
                raise PermissionError(
                    "program execution requires a pinned workflow configured by the owner "
                    "or the owner's own primary agent"
                )
            if is_program:
                # Executor metadata is untrusted with respect to the workflow source pin.
                runtime_info["program_digest"] = pinned_program_digest
            trigger_context = await self._task_trigger_context(task)
            ctx = StepContext(
                step_definition=step_def,
                session=session,
                conversation=conversation,
                agent=agent,
                executor_agent=executor_agent,
                task_step_profile_id=task.step_profile_id,
                task_id=runtime_task_id,
                task_title=task.title,
                task_description=task.description,
                task_expected_output=task.expected_output,
                task_source_type=task.source_type,
                task_source_ref=task.source_ref,
                intention_eligible=task.source_type != "deliverable_action",
                task_trigger_context=trigger_context,
                completion_delivery=task.completion_delivery,
                step_run_id=step_run_id,
                policy=WORKFLOW_POLICY,
                interaction_mode=task.interaction_mode_override or workflow.interaction.mode,
                session_policy=session_policy,
                tool_registry=registry,
                program_policy=getattr(runtime, "program_policy", None),
                executor_connection=runtime.executor_connection,
                executor_environment=runtime.executor_environment,
                executor_pool=getattr(runtime, "executor_pool", None),
                refresh_executor_pool=runtime.refresh_executor_pool,
                active_executor_id=getattr(runtime, "active_executor_id", None),
                runtime_info={
                    **(runtime.runtime_info or {}),
                    **({"program_digest": pinned_program_digest} if is_program else {}),
                },
                workflow_state=state,
                workflow_steps=workflow.steps,
                step_index=state.current_step_index,
                cancel_event=cancel_event,
                system_initiated=task.source_type in {"scheduler", "webhook"},
                orchestration_mode=OrchestrationMode.NONE,
                turn_id=call_identity,
                workflow_step_scope=workflow_step_scope,
                execution_fence=current_task_execution_fence(),
            )
            ctx.workspace_root, ctx.working_directory = _resolve_execution_paths(
                workspace_root=task.workspace_root,
                working_directory=task.working_directory,
                executor_home=getattr(runtime.executor_environment, "home", None),
                executor_cwd=getattr(runtime.executor_environment, "cwd", None),
            )
            # Before dispatch_started: a step whose profile is gone fails here,
            # never dispatched, so a retry after the fix can run it again.
            await self._agent_loop.prepare_dispatch_authority(ctx)
            classified_registry = registry.with_definition_overrides(
                ctx.classified_tool_definitions
            )
            classified_tool = classified_registry.get(tool_name)
            assert classified_tool is not None
            if (
                classified_tool.definition.source.type in {"local_mcp", "intaris_mcp"}
                and classified_tool.definition.classification_status != "ready"
            ):
                classified_tool = registered
            # Operation-sensitive tools are judged by the rendered call.
            read_only = (
                classified_tool.definition.read_only is True
                if is_program
                else call_is_read_only(classified_tool.definition, rendered_args)
            )
            runtime_info.update(
                {
                    **(runtime.runtime_info or {}),
                    **profile.audit_metadata(),
                    "tool_read_only": read_only,
                    "durable_tool_dispatch": (
                        not is_program and current_task_execution_fence() is not None
                    ),
                    "allow_side_effects": allow_side_effects,
                    "deterministic_substate": "executing",
                    "session_id": session.session_id,
                    "intaris_session_id": session.intaris_session_id,
                }
            )
            if (
                not recovering_dispatch
                and not is_program
                and not read_only
                and not allow_side_effects
            ):
                raise PermissionError(
                    "deterministic tool_call blocked because the call is write-capable "
                    "or lacks explicit read-only metadata (a tool with operations must "
                    "select a read operation); set allow_side_effects=true "
                    "only for an intentionally authorized workflow"
                )
            if is_program:
                assert program_config is not None
                # Judge nested tools by the classified inventory the program plan
                # admits at runtime; raw MCP definitions are never read-only.
                _validate_program_tool_allowlist(
                    program_config.tools,
                    classified_registry,
                    allow_side_effects=program_config.allow_side_effects,
                )
            tool_call = ToolCall(
                call_id=call_identity,
                name=tool_name,
                arguments=rendered_args,
                execution_scope_id=step_run_id,
            )
            if is_program:
                audit_rendered_arguments = runtime_info["render"].get("rendered")
                event_arguments = {
                    **rendered_args,
                    "inputs": (
                        audit_rendered_arguments.get("inputs", "[redacted]")
                        if isinstance(audit_rendered_arguments, dict)
                        else "[redacted]"
                    ),
                }
            else:
                event_arguments = runtime_info["render"].get("rendered", {})
            if workflow_step_scope.authorized_by == "owner_configured" and not runtime_info.get(
                "step_input_reported"
            ):
                # Idempotent per call identity; a crash before the checkpoint below
                # reports the same input again under the same append key.
                await self._report_deterministic_step_input(
                    ctx,
                    call_identity,
                    step_run_id,
                    runtime_info,
                    workflow_id=workflow.workflow_id,
                )
            if precheck is not None and _precheck_call_may_write(
                tool_name,
                rendered_args,
                tool_read_only=read_only,
                program_config=program_config,
            ):
                # Once this returns, the scheduler never runs this precheck again.
                await precheck.before_write()
            # One checkpoint records both the reported input and the executing
            # substate; it must precede the durable dispatch descriptor. From
            # here on the call may have run, which retry must respect.
            runtime_info["dispatch_started"] = True
            await self._persist_deterministic_checkpoint(
                step_run_id,
                runtime_info=runtime_info,
                session_id=session.session_id,
                intaris_session_id=session.intaris_session_id,
            )
            await self._record_deterministic_tool_event(
                ctx,
                call_identity,
                SessionEvent(
                    type="tool_call",
                    data={
                        "call_id": call_identity,
                        "name": tool_name,
                        "arguments": event_arguments,
                    },
                ),
            )
            with scoped_runtime_context(
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_owner_email=agent.owner_email,
                workspace_root=ctx.workspace_root,
                effective_working_directory=ctx.working_directory,
                executor_environment=runtime.executor_environment,
                access_context=access_context,
            ):
                end_phase("input")
                refreshed_policy = await self._session_manager.refresh_intaris_session_policy(
                    session
                )
                end_phase("policy")
                # Legacy evaluation has no configured-scope grant. Use the
                # acknowledged policy, not a separate capability guess.
                if (
                    not isinstance(refreshed_policy, dict)
                    or refreshed_policy.get("evaluation_policy_version") != "hybrid_v1"
                ):
                    ctx.workflow_step_scope = None
                canonical_result_exists = False
                result = None
                dispatch_call = tool_call
                if recovering_dispatch:
                    from cognis.core.task_tool_recovery import recover_task_tools

                    fence = current_task_execution_fence()
                    assert fence is not None
                    batches = await fence.recovery_batches()
                    selected = {
                        key: batch
                        for key, batch in batches.items()
                        if any(
                            entry["call_id"] == call_identity
                            for entry in batch.get("tool_calls", [])
                        )
                    }
                    if selected:
                        # Canonical events hold a redacted preview of these
                        # arguments; a replay uses the exact rendering, which
                        # matches the interrupted dispatch (checked above).
                        recovered = await recover_task_tools(
                            self._agent_loop,
                            ctx,
                            selected,
                            collect_results=True,
                            complete_descriptors=False,
                            record_results=False,
                            exact_calls={call_identity: tool_call},
                        )
                        if call_identity not in recovered.results:
                            raise RuntimeError("Deterministic execution receipt is not recoverable")
                        result = recovered.results[call_identity]
                        canonical_result_exists = call_identity in recovered.canonical_calls
                        # A missing result here is proof of non-delivery. The earlier
                        # dispatch may still hold the call's admission.
                        dispatch_call = tool_call.model_copy(
                            update={
                                "runtime_metadata": {
                                    **tool_call.runtime_metadata,
                                    "admission_replay": True,
                                }
                            }
                        )
                if result is None:
                    if recovering_dispatch and not read_only and not allow_side_effects:
                        raise PermissionError(
                            "deterministic tool_call blocked because the call is write-capable "
                            "or lacks explicit read-only metadata (a tool with operations must "
                            "select a read operation); set allow_side_effects=true "
                            "only for an intentionally authorized workflow"
                        )
                    dispatch = self._agent_loop.execute_controller_tool(ctx, dispatch_call)
                    if dispatch_timeout is not None:
                        dispatch_timer = asyncio.timeout(dispatch_timeout)
                        async with dispatch_timer:
                            result = await dispatch
                    else:
                        result = await dispatch
                raw_output = (
                    result.metadata.get("_raw_output")
                    if isinstance(result.metadata, dict)
                    else None
                )
                if canonical_result_exists:
                    # Stored when it was recorded; saving it again would replace the
                    # producer's anchors and add another output artifact.
                    result = result.model_copy(
                        update={
                            "metadata": {
                                key: value
                                for key, value in (result.metadata or {}).items()
                                if key != "_raw_output"
                            }
                        }
                    )
                else:
                    result = await self._agent_loop.persist_controller_tool_output(
                        ctx,
                        tool_call,
                        result,
                    )
                    await self._record_deterministic_tool_event(
                        ctx,
                        call_identity,
                        SessionEvent(
                            type="tool_result",
                            data={
                                "call_id": call_identity,
                                "name": tool_name,
                                "result": result.output,
                                "is_error": result.is_error,
                                "has_full_output": (result.metadata or {}).get(
                                    "has_full_output", False
                                ),
                                "recovery_call_id": (result.metadata or {}).get("recovery_call_id"),
                                "tool_output_artifact_id": (result.metadata or {}).get(
                                    "tool_output_artifact_id"
                                ),
                                # Recovery uses the stored copy only if it is this text.
                                "raw_output_sha256": (
                                    raw_output_digest(raw_output)
                                    if isinstance(raw_output, str)
                                    else None
                                ),
                            },
                        ),
                    )
                runtime_info["durable_tool_result_recorded"] = True
                end_phase("dispatch")
                runtime_info["phase_seconds"] = phase_seconds

            result_context = self._deterministic_tool_result_context(
                result,
                raw_output=raw_output,
                output_schema=registered.definition.output_schema,
            )
            # Preserve controller provenance before workflow output templates and mappings.
            # Read it from the tool's own JSON payload, which the tool output store keeps,
            # not from in-memory metadata: a step recovered from its canonical result
            # after a controller restart then reaches the same outcome.
            runtime_info.pop("revision_conflict_head", None)
            runtime_info.pop("sql_user_error", None)
            payload = result_context["value"] if result.is_error else None
            if not isinstance(payload, dict):
                payload = {}
            if (
                tool_name in {"artifact_write", "write_deliverable"}
                and payload.get("reason") == "supersedes_not_latest"
            ):
                runtime_info["revision_conflict_head"] = payload.get(
                    "latest_artifact_id"
                ) or payload.get("latest_deliverable_id")
            user_message = payload.get("message")
            if (
                tool_name == "data_sql"
                and payload.get("code") == SQL_USER_ERROR
                and isinstance(user_message, str)
            ):
                # The document's own error() text, re-bounded here because an
                # executor-run batch reports it from outside the controller.
                runtime_info["sql_user_error"] = user_error_text(user_message)
            if (
                result.is_error
                and not is_program
                and tool_name == "skill_load"
                and rendered_args.get("require_assets_ready") is True
            ):
                # Required runtime failures cannot render successful-path outputs.
                # Keep the original structured error, not a Jinja undefined. Only a
                # preparation failure means the assets are not ready; an
                # authorization refusal or a missing skill keeps its own cause.
                failure_code = (result.metadata or {}).get("code")
                assets_not_ready = (result.metadata or {}).get("phase") == (
                    "skill_assets_prepare"
                ) or (isinstance(failure_code, str) and failure_code.startswith("skill_assets_"))
                return await self._fail_deterministic_step(
                    task,
                    step_def,
                    step_run_id,
                    runtime_info,
                    result.output,
                    output=StepOutput(
                        summary=(
                            "Required skill assets are not ready."
                            if assets_not_ready
                            else f"Tool '{tool_name}' failed: "
                            + " ".join(str(result.output).split())[:300]
                        ),
                        error=result.output,
                        metadata={
                            "deterministic_step": True,
                            "step_type": step_def.type,
                            "tool_name": tool_name,
                            "tool_error": True,
                            **(
                                {"dependency_error": result_context["metadata"]}
                                if assets_not_ready
                                else {}
                            ),
                        },
                    ),
                )
            rendered_result_context = {**context, "result": result_context}
            original_bytes = result_context["value_truncated_bytes"]
            program_envelope: dict[str, Any] | None = None
            if is_program:
                assert program_config is not None
                if result.is_error:
                    outputs = {}
                    summary = f"Program failed: {program_config.description}"
                    # The cause, not only the step's purpose, must reach the task and
                    # schedule status. It goes first: a precheck shows only the start
                    # of the summary.
                    failure = result_context["value"]
                    failure = failure.get("error") if isinstance(failure, dict) else None
                    cause = failure.get("bounded_message") if isinstance(failure, dict) else None
                    if isinstance(cause, str) and cause.strip():
                        summary = (
                            f"Program failed: {' '.join(cause.split())[:300]} "
                            f"(program: {program_config.description})"
                        )
                else:
                    value = result_context["value"]
                    if original_bytes is not None:
                        raise ValueError(
                            "python_execute result exceeds the workflow context limit "
                            f"({original_bytes} > "
                            f"{MAX_CONTEXT_STRING_BYTES} bytes); return smaller values "
                            "or artifact references"
                        )
                    if not isinstance(value, dict):
                        raise ValueError("python_execute returned no JSON result object")
                    program_envelope = value
                    emitted = value.get("result")
                    if not isinstance(emitted, dict):
                        raise ValueError("python_execute must return exactly one emitted object")
                    _validate_program_json_value(
                        program_config.output_schema,
                        emitted,
                        label="program output",
                    )
                    outputs = emitted
                    summary = program_config.description
            else:
                assert tool_config is not None
                if original_bytes is not None:
                    rendered_result_context["result"] = {
                        **result_context,
                        "value": TruncatedToolResultValue(
                            result_context["value"], step_def.name, original_bytes
                        ),
                    }
                outputs = (
                    renderer.render_native(tool_config.outputs, rendered_result_context)
                    if tool_config.outputs
                    else self._default_deterministic_tool_outputs(result_context, result)
                )
                summary_template = tool_config.summary or (
                    f"Tool '{tool_name}' failed."
                    if result.is_error
                    else f"Tool '{tool_name}' completed."
                )
                summary = renderer.render_text(summary_template, rendered_result_context)

            output_metadata = {
                "deterministic_step": True,
                "step_type": step_def.type,
                "tool_name": tool_name,
                "call_identity": call_identity,
                "tool_error": result.is_error,
                "output_ref": (result.metadata or {}).get("recovery_call_id"),
                "tool_output_artifact_id": (result.metadata or {}).get("tool_output_artifact_id"),
                "target_executor_id": (
                    rendered_args.get("target_executor")
                    if isinstance(rendered_args.get("target_executor"), str)
                    else None
                ),
            }
            if is_program and program_envelope is not None:
                output_metadata.update(_program_result_metadata(program_envelope))
            elif tool_config is not None and not tool_config.outputs and original_bytes is not None:
                output_metadata["tool_result_truncated_bytes"] = original_bytes
            output = StepOutput(
                summary=summary,
                outputs=outputs,
                metadata=output_metadata,
                error=result.output if result.is_error else None,
                attachments=result_context["attachments"],
            )
            runtime_info.update(
                {
                    "tool_error": result.is_error,
                    "output_ref": (result.metadata or {}).get("recovery_call_id"),
                    "tool_output_artifact_id": (result.metadata or {}).get(
                        "tool_output_artifact_id"
                    ),
                    "selected_executor_id": (result.metadata or {}).get("executor_id"),
                    "next_step_index": self._explicit_next_index(
                        workflow,
                        step_def.next,
                        state.current_step_index + 1,
                    ),
                }
            )
            if result.is_error and (is_program or (tool_config and tool_config.fail_on_error)):
                return await self._fail_deterministic_step(
                    task,
                    step_def,
                    step_run_id,
                    runtime_info,
                    result.output,
                    output=output,
                )
            return await self._finalize_deterministic_step(
                task,
                step_def,
                step_run_id,
                runtime_info,
                output,
                status="approved",
                next_step_index=int(runtime_info["next_step_index"]),
            )
        except TimeoutError:
            fence = current_task_execution_fence()
            if (
                dispatch_timer is not None
                and dispatch_timer.expired()
                and fence is not None
                and runtime_info.get("durable_tool_dispatch") is True
            ):
                written = [
                    descriptor
                    for batch in (await fence.recovery_batches()).values()
                    for descriptor in batch.get("tool_calls", [])
                    if descriptor["call_id"] == call_identity
                    and dispatch_written_to_executor(descriptor)
                ]
                if written:
                    # The call was written to the executor, so its result is the
                    # real outcome even when it arrives after the step timeout. The
                    # re-entry settles the step from the receipt through recovery.
                    raise TransientExecutorUnavailable(
                        "Waiting for the result of a call that outlived its step timeout.",
                        executor_id=written[0]["executor_id"],
                    ) from None
            runtime_info["dispatch_timeout"] = True
            runtime_info["ambiguous_side_effect"] = runtime_info.get("tool_read_only") is not True
            return await self._fail_deterministic_step(
                task,
                step_def,
                step_run_id,
                runtime_info,
                "Deterministic tool execution timed out.",
            )
        finally:
            await runtime.cleanup()

    async def _report_deterministic_step_input(
        self,
        ctx: StepContext,
        call_identity: str,
        step_run_id: str,
        runtime_info: dict[str, Any],
        *,
        workflow_id: str,
    ) -> None:
        """Report an owner-configured deterministic step as the session user message.

        Deterministic steps have no agent input, so their reviewed step intent
        and rendered data are the input. Program source remains in the outer
        tool-call event and is not duplicated into this user-message projection.
        The append is idempotent per call identity.
        """
        step_def = ctx.step_definition
        rendered = (runtime_info.get("render") or {}).get("rendered")
        args_summary = (
            json.dumps(rendered, ensure_ascii=False, sort_keys=True)
            if rendered is not None
            else "arguments too large to summarize"
        )
        if step_def.type == "program":
            assert step_def.program is not None
            content = (
                f"Workflow step {step_def.name}: {step_def.program.description}\n"
                f"Rendered inputs: {args_summary}"
            )
        else:
            assert step_def.tool_call is not None
            content = (
                f"Workflow step {step_def.name}: run {step_def.tool_call.tool} with {args_summary}"
            )
        content = content[:_INTARIS_SOURCE_MAX_CHARS]
        await self._record_deterministic_tool_event(
            ctx,
            call_identity,
            SessionEvent(
                type="user_message",
                data={
                    "role": "user",
                    "content": content,
                    "content_type": "text",
                    "source": "user_input",
                    "prompt_visibility": "model_only",
                    "user_visible_content": None,
                    "prompt_provenance": {
                        "kind": "internal_workflow_prompt",
                        "task_id": ctx.task_id,
                        "step_run_id": step_run_id,
                        "workflow_id": workflow_id,
                    },
                    "intention_eligible": ctx.task_source_type != "deliverable_action",
                    "hash": hashlib.sha256(
                        json.dumps(
                            {"role": "user", "content": content, "source": "user_input"},
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest(),
                },
            ),
        )
        await self._providers.guardrails.report_reasoning(
            session_id=ctx.session.intaris_session_id or ctx.session.session_id,
            from_events=True,
        )
        # The caller persists this flag with its executing checkpoint.
        runtime_info["step_input_reported"] = True

    async def _record_deterministic_tool_event(
        self, ctx: StepContext, call_identity: str, event: SessionEvent
    ) -> None:
        """Record the step-owned audit event without redispatching the tool on retry."""
        appended = await self._providers.guardrails.record_events(
            session_id=ctx.session.intaris_session_id,
            events=with_session_events_turn_id([event], call_identity),
            source="cognis",
            idempotency_key=f"{ctx.session.intaris_session_id}:{call_identity}:{event.type}",
            user_email=ctx.conversation.user_email,
            agent_id=ctx.agent.agent_id,
            agent_owner_email=ctx.agent.owner_email,
        )
        if not appended.ok:
            raise RuntimeError("Deterministic tool event could not be durably recorded.")
        if self._session_cache is not None:
            await self._session_cache.invalidate_canonical(ctx.session.session_id)

    async def _fail_deterministic_step(
        self,
        task: Any,
        step_def: StepDefinition,
        step_run_id: str,
        runtime_info: dict[str, Any],
        error: str,
        *,
        output: StepOutput | None = None,
        action_override: str | None = None,
    ) -> _DeterministicStepResult:
        bounded_error = " ".join(str(error).split())[:1000] or "Deterministic step failed."
        action = action_override or step_def.on_error or "fail"
        output = output or StepOutput(
            summary=f"Deterministic step '{step_def.name}' failed.",
            outputs={},
            metadata={
                "deterministic_step": True,
                "step_type": step_def.type,
                "error_action": action,
            },
            error=bounded_error,
        )
        output.metadata.update(
            {
                "error_action": action,
                "skipped": action == "skip",
                "skip_reason": "on_error" if action == "skip" else None,
            }
        )
        runtime_info.update({"error": bounded_error, "error_action": action})
        status = "skipped" if action == "skip" else "failed"
        return await self._finalize_deterministic_step(
            task,
            step_def,
            step_run_id,
            runtime_info,
            output,
            status=status,
            error_action=action,
        )

    async def _complete_deterministic_receipts(self, runtime_info: dict[str, Any]) -> None:
        if not runtime_info.get("durable_tool_result_recorded"):
            return
        fence = current_task_execution_fence()
        if fence is None:
            return
        session_id = runtime_info.get("intaris_session_id") or runtime_info.get("session_id")
        turn_id = runtime_info.get("call_identity")
        if not session_id or not turn_id:
            return
        completed = await fence.complete_tool_dispatch(
            session_id=session_id, turn_id=turn_id, call_ids=[turn_id]
        )
        from cognis.core.task_tool_recovery import acknowledge_task_receipts

        await acknowledge_task_receipts(self._agent_loop, completed)

    async def _finalize_deterministic_step(
        self,
        task: Any,
        step_def: StepDefinition,
        step_run_id: str,
        runtime_info: dict[str, Any],
        output: StepOutput,
        *,
        status: str,
        next_step_index: int | None = None,
        workflow_status: str | None = None,
        delivery_mode_override: str | None = None,
        error_action: str | None = None,
    ) -> _DeterministicStepResult:
        effective_next_step_index = (
            next_step_index
            if next_step_index is not None
            else (
                int(runtime_info["next_step_index"])
                if isinstance(runtime_info.get("next_step_index"), int)
                else None
            )
        )
        runtime_info.update(
            {
                "deterministic_substate": "persisted",
                "terminal_status": status,
                "next_step_index": effective_next_step_index,
                "workflow_status": workflow_status,
                "delivery_mode_override": delivery_mode_override,
                "error_action": error_action,
                "output_refs": {
                    "step_output": step_def.name,
                    "tool_call_id": output.metadata.get("call_identity"),
                    "tool_output_ref": output.metadata.get("output_ref"),
                    "artifact_id": output.metadata.get("tool_output_artifact_id"),
                },
            }
        )
        precheck = _CURRENT_PRECHECK.get()
        if precheck is not None:
            output.metadata["precheck_fire_id"] = precheck.fire_id
        else:
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    output=output.model_dump(mode="json"),
                    runtime_info=runtime_info,
                )
                await db_session.commit()
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    status=status,
                    completed_at=datetime.now(UTC),
                )
                await db_session.commit()

            await self._complete_deterministic_receipts(runtime_info)
            await self._event_bus.publish(
                Event(
                    type=EventType.STEP_COMPLETED,
                    data={
                        "task_id": task.task_id,
                        "step_name": step_def.name,
                        "step_run_id": step_run_id,
                        "status": status,
                        "deterministic_step": True,
                    },
                )
            )
        DETERMINISTIC_STEPS_TOTAL.labels(step_type=step_def.type, status=status).inc()
        logger.info(
            "workflow: deterministic step completed",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "precheck_fire_id": precheck.fire_id if precheck is not None else None,
                    "step": step_def.name,
                    "step_type": step_def.type,
                    "status": status,
                    "selected_branch": runtime_info.get("selected_branch"),
                    "selected_target": runtime_info.get("selected_target"),
                    "output_ref": runtime_info.get("output_ref"),
                    "error_action": error_action,
                    "phase_seconds": runtime_info.get("phase_seconds"),
                }
            },
        )
        return _DeterministicStepResult(
            output=output,
            step_run_id=step_run_id,
            step_run_status=status,
            next_step_index=effective_next_step_index,
            workflow_status=workflow_status,
            delivery_mode_override=delivery_mode_override,
            error_action=error_action,
            route_loop_key=(
                str(runtime_info["route_loop_key"])
                if isinstance(runtime_info.get("route_loop_key"), str)
                else None
            ),
            route_loop_iterations=(
                int(runtime_info["route_loop_iterations"])
                if isinstance(runtime_info.get("route_loop_iterations"), int)
                else None
            ),
            revision_context=(
                str(runtime_info["revision_context"])
                if isinstance(runtime_info.get("revision_context"), str)
                else None
            ),
        )

    async def _persist_deterministic_checkpoint(
        self,
        step_run_id: str,
        *,
        runtime_info: dict[str, Any],
        agent_profile_id: str | None = None,
        conversation_id: str | None = None,
        session_id: str | None = None,
        intaris_session_id: str | None = None,
    ) -> None:
        if _CURRENT_PRECHECK.get() is not None:
            # A precheck has no step run; the scheduler owns its fire's state.
            return
        kwargs: dict[str, Any] = {"runtime_info": runtime_info}
        if conversation_id is not None:
            kwargs["conversation_id"] = conversation_id
            kwargs["agent_profile_id"] = agent_profile_id
        if session_id is not None:
            kwargs["session_id"] = session_id
        if intaris_session_id is not None:
            kwargs["intaris_session_id"] = intaris_session_id
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            await update_step_run(db_session, step_run_id, **kwargs)
            await db_session.commit()

    def _render_run_step_prompt(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        *,
        trigger_context: dict[str, str] | None,
    ) -> str | None:
        """Render a run step's Jinja prompt with the deterministic step context.

        Returns ``None`` for a prompt without template syntax. The rendered text
        carries values from earlier steps, so it reaches the model only as
        untrusted step input; the owner's template stays the step instruction
        and intention.
        """
        prompt = step_def.prompt or ""
        if not has_template_syntax(prompt):
            return None
        context = self._deterministic_render_context(
            task, state, workflow, step_def, trigger_context=trigger_context
        )
        try:
            return WorkflowRenderer().render_text(prompt, context)
        except WorkflowRenderError as exc:
            cause = f": {exc.__cause__}" if exc.__cause__ is not None else ""
            raise WorkflowRenderError(
                f"Step '{step_def.name}' prompt could not be rendered ({exc}{cause}). "
                "Earlier steps are available as steps.<name>.outputs; wrap literal braces "
                "in {% raw %}...{% endraw %}."
            ) from exc

    def _deterministic_render_context(
        self,
        task: TaskModel,
        state: WorkflowState,
        workflow: Workflow,
        step_def: StepDefinition,
        *,
        trigger_context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        steps: dict[str, Any] = {}
        default_tool_steps = {
            step.name for step in workflow.steps if step.tool_call and not step.tool_call.outputs
        }
        for name, raw in state.step_outputs.items():
            if not isinstance(raw, dict):
                continue
            outputs = raw.get("outputs", {})
            metadata = raw.get("metadata", {})
            original_bytes = metadata.get("tool_result_truncated_bytes")
            if (
                name in default_tool_steps
                and metadata.get("skip_reason") != "when_false"
                and isinstance(outputs, dict)
                and type(original_bytes) is int
            ):
                outputs = TruncatedStepOutputs(outputs, name, original_bytes)
            steps[name] = {
                "summary": raw.get("summary", ""),
                "content": raw.get("content", ""),
                "outputs": outputs,
                "metadata": metadata,
                "outcome": raw.get("outcome", {}),
                "status": "skipped" if metadata.get("skipped") else "completed",
                "error": raw.get("error"),
                "deliverable_id": raw.get("deliverable_id"),
                "attachments": project_workflow_attachments(raw.get("attachments", [])),
            }
        task_vars = task_input_result_data(task.result_data).get("vars", {})
        return {
            "task": {
                "id": task.task_id,
                "agent_id": task.agent_id,
                "title": task.title,
                "description": task.description,
                "expected_output": task.expected_output,
                "source_type": task.source_type,
                "source_ref": task.source_ref,
                "attempt_number": task.attempt_number,
                "trigger": trigger_context,
            },
            "workflow": {
                "id": workflow.workflow_id,
                "name": workflow.name,
                "version": workflow.version,
                "step": step_def.name,
            },
            "vars": task_vars,
            "thresholds": {},
            "steps": steps,
            **(
                state.action_context.model_dump(
                    mode="json", include={"inputs", "params", "sources"}
                )
                if state.action_context
                else {}
            ),
        }

    @staticmethod
    def _deterministic_call_identity(
        task: TaskModel,
        step_def: StepDefinition,
        step_run_id: str,
    ) -> str:
        value = f"{task.task_id}:{step_def.name}:{task.attempt_number}:{step_run_id}".encode()
        return f"det_{hashlib.sha256(value).hexdigest()[:32]}"

    @staticmethod
    def _deterministic_tool_result_context(
        result: ToolResult,
        *,
        raw_output: Any,
        output_schema: Any,
    ) -> dict[str, Any]:
        """Project tool data for templates without model-only instructions or activation state."""
        raw_text = raw_output if isinstance(raw_output, str) else result.output
        # MCP structured content is the typed result; its text may only preview it.
        structured = (
            result.structured_content
            if not result.is_error and not is_wrapped_text_output(output_schema)
            else None
        )
        value_bytes = (
            len(json.encode(structured)) if structured is not None else len(raw_text.encode())
        )
        value: Any
        if value_bytes > MAX_CONTEXT_STRING_BYTES:
            value = _bounded_utf8(raw_text, MAX_CONTEXT_STRING_BYTES)
        elif structured is not None:
            value = structured
        else:
            try:
                value = json.loads(raw_text)
            except (TypeError, ValueError):
                value = raw_text
        metadata = {
            key: item
            for key, item in (result.metadata or {}).items()
            if key
            not in {
                "_raw_output",
                "stored_output",
                "evaluation",
                "protected_context",
                "skill_activation",
            }
        }
        return {
            # Templates get the sanitized text without the model-facing frame.
            "output": _bounded_utf8(
                strip_tool_result_framing(result.output), MAX_CONTEXT_STRING_BYTES
            ),
            "value": value,
            # Oversized output is never parsed as JSON; templates and the run
            # inspector need to see why structured keys are absent.
            "value_truncated_bytes": (
                value_bytes if value_bytes > MAX_CONTEXT_STRING_BYTES else None
            ),
            "is_error": result.is_error,
            "metadata": metadata,
            "attachments": project_workflow_attachments(result.attachments),
        }

    @staticmethod
    def _default_deterministic_tool_outputs(
        result_context: dict[str, Any],
        result: ToolResult,
    ) -> dict[str, Any]:
        value = result_context["value"]
        outputs = dict(value) if isinstance(value, dict) else {"result": value}
        if result_context["value_truncated_bytes"] is not None:
            outputs["result_truncated_bytes"] = result_context["value_truncated_bytes"]
        recovery_call_id = (result.metadata or {}).get("recovery_call_id")
        if isinstance(recovery_call_id, str):
            outputs["tool_output_ref"] = recovery_call_id
        artifact_id = (result.metadata or {}).get("tool_output_artifact_id")
        if isinstance(artifact_id, str):
            outputs["tool_output_artifact_id"] = artifact_id
        return outputs

    def _explicit_next_index(
        self,
        workflow: Workflow,
        target_name: str | None,
        fallback: int,
    ) -> int:
        if target_name is None:
            return fallback
        target = self._find_step_index(workflow, target_name)
        if target is None:
            raise ValueError(f"unknown deterministic routing target {target_name!r}")
        return target

    def _apply_deterministic_route(
        self,
        state: WorkflowState,
        workflow: Workflow,
        *,
        source_index: int,
        target_index: int,
        reason: str,
    ) -> None:
        if target_index == source_index + 1:
            return
        jumps = state.loop_iterations.get("deterministic_jumps", 0) + 1
        state.loop_iterations["deterministic_jumps"] = jumps
        if jumps > MAX_DETERMINISTIC_JUMPS:
            raise RuntimeError("deterministic workflow jump limit exceeded")
        if target_index > source_index:
            for step in workflow.steps[source_index + 1 : target_index]:
                state.routing_skips[step.name] = reason[:500]
                state.step_outputs.pop(step.name, None)
            return
        target_name = workflow.steps[target_index].name
        state.last_retry_reason = "routed_revision"
        attempt_key = f"attempts:{target_name}"
        state.loop_iterations[attempt_key] = max(state.loop_iterations.get(attempt_key, 1), 1) + 1
        reset_steps_for_reentry(
            state, workflow, target_index=target_index, source_index=source_index
        )

    @staticmethod
    def _deterministic_route_reason(
        step_def: StepDefinition,
        output: StepOutput,
    ) -> str:
        branch = output.metadata.get("selected_branch")
        if isinstance(branch, str):
            return f"condition:{step_def.name}:{branch}"[:500]
        if output.metadata.get("skipped"):
            return f"when:{step_def.name}:false"[:500]
        return f"next:{step_def.name}"[:500]

    async def _pause_for_deterministic_error(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        error: str,
    ) -> str:
        from cognis.models.workflow import GateConfig, GateOption

        if (
            state.pending_pause_type != "gate"
            and (task.interaction_mode_override or workflow.interaction.mode) == "none"
        ):
            return "fail"
        gate = StepDefinition(
            name=f"{step_def.name}:error",
            type="gate",
            gate=GateConfig(
                message=(
                    f"Deterministic step '{step_def.name}' requires operator review.\n\n"
                    f"{' '.join(error.split())[:500]}"
                ),
                options=[
                    GateOption(label="Continue", action="continue"),
                    GateOption(label="Cancel task", action="cancel"),
                ],
            ),
        )
        result = await self._handle_gate_step(task, gate, state, workflow, derived=True)
        return result if result in {"continue", "cancel", "fail"} else "paused"

    async def _defer_for_shared_action_session(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
    ) -> None:
        """Requeue a run while another run of its action key uses the shared session.

        The step run, its rendered call identity and all earlier steps are kept;
        the queue claims the task again after the delay.
        """
        waits = state.loop_iterations.get("shared_action_session_waits", 0) + 1
        state.loop_iterations["shared_action_session_waits"] = waits
        state.current_step_status = None
        scheduled_for = datetime.now(UTC) + timedelta(seconds=1)
        task.status = TaskStatus.READY
        task.scheduled_for = scheduled_for
        task.result_summary = "Waiting for an earlier run of this action to finish."
        state.status = "running"
        state.version += 1
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            if not await defer_running_task(
                db_session,
                task.task_id,
                scheduled_for=scheduled_for,
                workflow_state=state.model_dump(mode="json"),
                result_summary=task.result_summary,
            ):
                raise StepInterrupted(task.task_id)
            await db_session.commit()
        logger.info(
            "Deferred deliverable action run behind an earlier run of its key",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "step": step_def.name,
                    "waits": waits,
                }
            },
        )

    async def _handle_transient_executor_unavailable(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        exc: TransientExecutorUnavailable | ExecutorRecoveryTimeout,
    ) -> bool:
        """Defer a task when its selected executor is temporarily unavailable.

        Returns True when durable work was requeued without consuming capacity
        or quality attempts. Executor pins and incomplete tool calls are kept.
        """

        from cognis.store.models import Task as TaskRow

        attempt_key = f"transient_executor_unavailable:{step_def.name}"
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            row = await db_session.get(TaskRow, task.task_id, with_for_update=True)
            waited, expired = _infrastructure_wait(
                state,
                step_def.name,
                task=task,
                interaction_mode=task.interaction_mode_override or workflow.interaction.mode,
                result_data=dict(row.result_data or {}) if row else None,
                failure_reason=str(exc),
            )
            if expired:
                return False
            deferrals = state.loop_iterations.get(attempt_key, 0) + 1
            state.loop_iterations[attempt_key] = deferrals
            state.loop_iterations[f"recovery:{step_def.name}"] = 1
            state.current_step_status = None
            state.last_retry_reason = None
            state.last_evaluation_feedback = None
            retry_after_seconds = _infrastructure_delay(
                getattr(exc, "retry_after_seconds", None), deferrals, 5
            )
            scheduled_for = _infrastructure_retry_at(state, step_def.name, retry_after_seconds)
            task.status = TaskStatus.READY
            task.scheduled_for = scheduled_for
            task.result_summary = (
                "Workflow is waiting for the selected executor to become ready. "
                + _waiting_sentence(waited)
            )
            state.status = "running"
            state.pending_pause_type = None
            state.pending_pause_payload = None
            state.version += 1
            ok = await defer_running_task(
                db_session,
                task.task_id,
                scheduled_for=scheduled_for,
                workflow_state=state.model_dump(mode="json"),
                result_summary=task.result_summary,
            )
            if not ok:
                raise StepInterrupted(task.task_id)
            await db_session.commit()

        logger.info(
            "Deferred workflow while selected executor reconnects",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "step": step_def.name,
                    "executor_id": (
                        exc.executor_id
                        if isinstance(exc, TransientExecutorUnavailable)
                        else exc.window.executor_id
                    ),
                    "deferrals": deferrals,
                    "scheduled_for": scheduled_for.isoformat(),
                }
            },
        )
        return True

    async def _defer_for_transient_intaris_failure(
        self,
        task: TaskModel,
        state: WorkflowState,
        workflow: Workflow,
        exc: IntarisDependencyError,
    ) -> bool:
        """Requeue the interrupted step with backoff while Intaris is unavailable.

        The task re-enters the step exactly as an owner resume would, so pending
        calls go through normal recovery. Returns False once the bounded retries
        are spent; the caller then pauses or fails the task.
        """

        step = (
            workflow.steps[state.current_step_index].name
            if state.current_step_index < len(workflow.steps)
            else "workflow"
        )
        from cognis.store.models import Task as TaskRow

        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            row = await db_session.get(TaskRow, task.task_id, with_for_update=True)
            waited, expired = _infrastructure_wait(
                state,
                step,
                task=task,
                interaction_mode=task.interaction_mode_override or workflow.interaction.mode,
                result_data=dict(row.result_data or {}) if row else None,
                failure_reason=str(exc),
            )
            deferrals = state.loop_iterations.get(_TRANSIENT_INTARIS_DEFERRAL_KEY, 0) + 1
            if expired:
                return False
            delay = _infrastructure_delay(
                getattr(exc, "retry_after_seconds", None),
                deferrals,
                _TRANSIENT_INTARIS_BASE_DELAY_SECONDS,
            )
            scheduled_for = _infrastructure_retry_at(state, step, delay)
            state.loop_iterations[_TRANSIENT_INTARIS_DEFERRAL_KEY] = deferrals
            state.status = "running"
            state.current_step_status = None
            state.resume_failed_step = True
            state.pending_pause_type = None
            state.pending_pause_payload = None
            state.version += 1
            task.status = TaskStatus.READY
            task.scheduled_for = scheduled_for
            task.result_summary = f"{exc} Retrying automatically. {_waiting_sentence(waited)}"
            task.workflow_state = state
            if not await defer_running_task(
                db_session,
                task.task_id,
                scheduled_for=scheduled_for,
                workflow_state=state.model_dump(mode="json"),
                result_summary=task.result_summary,
            ):
                await db_session.rollback()
                raise StaleTaskExecutionOwner(task.task_id) from exc
            await db_session.commit()
        logger.warning(
            "Deferred workflow after transient Intaris failure",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "operation": exc.operation,
                    "status_code": exc.status_code,
                    "deferrals": deferrals,
                    "scheduled_for": scheduled_for.isoformat(),
                }
            },
        )
        return True

    async def _execute_run_step(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        *,
        on_progress: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[StepOutput | None, str]:
        """Execute a single run step via the agent loop."""

        # Resolve the step agent for prompt/tools and the primary agent whose
        # executor secondary/system steps inherit. Runtime selection stays
        # separate so a system step can never accidentally run on controller
        # fallback or a system-owned executor.
        primary_agent, agent = await self._resolve_step_agents(task, step_def)
        trigger_context = await self._task_trigger_context(task)
        try:
            rendered_step_prompt = self._render_run_step_prompt(
                task, step_def, state, workflow, trigger_context=trigger_context
            )
        except WorkflowRenderError as exc:
            # Fails like any step error: retries, then the gate or task failure.
            return StepOutput(summary="Step prompt could not be rendered", error=str(exc)), ""
        if primary_agent is None or agent is None:
            logger.warning(
                "Could not resolve agent for step",
                extra={"extra_data": {"task_id": task.task_id, "step": step_def.name}},
            )
            return None, ""
        # The task profile belongs to the task's owner agent. A step that runs on
        # another agent through agent_override uses its own explicit profile or
        # that agent's default resolution.
        requested_profile_id: str | None
        if step_def.agent_profile_id:
            requested_profile_id, profile_source = step_def.agent_profile_id, "workflow_step"
        elif agent.agent_id == primary_agent.agent_id:
            requested_profile_id, profile_source = task.agent_profile_id, "task"
        else:
            requested_profile_id, profile_source = None, "agent_default"
        resolved_step_agent_profile = resolve_agent_profile(
            agent,
            requested_profile_id,
            source=profile_source,
        )
        step_agent_profile_id = resolved_step_agent_profile.profile_id

        # Determine if this is a retry (re-attempt of a previously-run step)
        attempt = state.loop_iterations.get(f"attempts:{step_def.name}", 1)
        recovering = (
            state.resume_failed_step
            or state.loop_iterations.get(f"recovery:{step_def.name}", 0) > 0
        )
        is_retry = attempt > 1 or recovering
        if is_retry and step_def.name not in state.step_outputs:
            # A step without a run in this task attempt has nothing to continue:
            # it was suspended before its session existed, or skipped and then
            # routed back to. It starts like a first attempt. Any run of this
            # attempt, including one that session reuse filters out, means it
            # started.
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                is_retry = (
                    await get_latest_step_run_for_task_step(
                        db_session,
                        task.task_id,
                        step_def.name,
                        attempt_number=task.attempt_number,
                    )
                    is not None
                )
            recovering = recovering and is_retry

        # Determine step index
        step_index = self._find_step_index(workflow, step_def.name) or 0
        effective_input = resolve_effective_input(step_def, step_index, workflow.steps)
        reuse_source_name = effective_input.reuse_session_from

        # Session handling: reuse only when the latest prior session is still
        # reusable (active/idle). Re-entering an already approved step must
        # create a fresh session instead of reopening a completed one.
        has_prior_run = False
        if not is_retry:
            has_prior_run = await self._has_prior_step_session(task, step_def)

        seeded_from_prior = False
        session_policy = _effective_task_session_policy(task, workflow)
        reuse_source_run = None
        reuse_recovery: dict[str, Any] | None = None
        if reuse_source_name and not (is_retry or has_prior_run):
            (
                conversation,
                session,
                reuse_source_run,
                reuse_recovery,
            ) = await self._reuse_source_step_session(
                task,
                step_def,
                agent,
                source_name=reuse_source_name,
                agent_profile_id=step_agent_profile_id,
                session_policy=session_policy,
            )
        elif is_retry or has_prior_run:
            conversation, session, seeded_from_prior = await self._reuse_or_create_step_session(
                task,
                step_def,
                agent,
                agent_profile_id=step_agent_profile_id,
                session_policy=session_policy,
                require_same_conversation=bool(reuse_source_name) or recovering,
            )
        else:
            conversation, session = await self._create_step_session(
                task,
                step_def,
                agent,
                agent_profile_id=step_agent_profile_id,
                session_policy=session_policy,
            )

        # For type="full" input, fork the source step's events into the new
        # session so the conversation appears as natural history.  Skipped on
        # retry (the session already has events from the prior attempt).
        if (
            not reuse_source_name
            and not is_retry
            and not seeded_from_prior
            and effective_input.type == "full"
        ):
            await self._fork_source_events(
                source_name=effective_input.single_source(),
                target_session=session,
                state=state,
                copy_prefix=not (agent.is_system or agent.agent_type == "secondary"),
            )

        if reuse_source_name:
            if self._session_cache is None:
                raise RuntimeError(
                    f"Cannot establish an evidence boundary for reused step {step_def.name!r}"
                )
            await self._refresh_reused_session_authoritatively(session, step_def.name)
            reset_tool_state = getattr(self._session_cache, "reset_step_tool_state", None)
            if callable(reset_tool_state):
                await reset_tool_state(session.session_id)

        step_event_start_seq = self._session_last_event_seq(session.session_id) + 1
        persisted_todos: list[dict[str, Any]] = []
        latest_step_run = None
        previous_runtime_info: dict[str, Any] = {}
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            latest_step_run = await get_latest_step_run_for_task_step(
                db_session,
                task.task_id,
                step_def.name,
                attempt_number=task.attempt_number,
                current_revision_only=True,
            )
            raw_todos = latest_step_run.todos if latest_step_run is not None else None
            if latest_step_run is not None and isinstance(latest_step_run.runtime_info, dict):
                previous_runtime_info = dict(latest_step_run.runtime_info)
            # A running StepRun may only have allocated its session, without
            # admitting an instruction, whatever its attempt counter says (a route
            # back counts as a retry). Canonical events distinguish the two.
            # A closed session is reused only to settle tool receipts, which
            # admits nothing.
            recovering_in_session = (
                (recovering or is_retry)
                and latest_step_run is not None
                and latest_step_run.session_id == session.session_id
                and self._is_reusable_step_session_status(session.status)
            )
            unknown_start_seq = (
                recovering_in_session
                and type(previous_runtime_info.get("step_event_start_seq")) is not int
            )
            # A resume copies the prior session; the copy holds the step
            # instruction only if the prior run admitted it.
            resumed_into_copy = (
                is_retry
                and seeded_from_prior
                and latest_step_run is not None
                and latest_step_run.session_id is not None
                and latest_step_run.session_id != session.session_id
            )
            if reuse_source_name and reuse_recovery is None and latest_step_run is not None:
                reuse_recovery = {
                    "reason": (
                        "reattached_target_session"
                        if latest_step_run.session_id == session.session_id
                        else "rotated_target_session"
                    ),
                    "source_session_id": latest_step_run.session_id,
                    "selected_session_id": session.session_id,
                }
            if isinstance(raw_todos, list):
                persisted_todos = [item for item in raw_todos if isinstance(item, dict)]
            if is_retry and state.last_retry_reason in {
                "evaluation_rejected",
                "routed_revision",
            }:
                persisted_todos = self._todos_for_evaluation_retry(state, persisted_todos)

            if latest_step_run is None:
                step_run_id = f"sr_{uuid.uuid4().hex}"
                await create_step_run(
                    db_session,
                    task_id=task.task_id,
                    step_name=step_def.name,
                    step_type=step_def.type,
                    agent_id=agent.agent_id,
                    agent_profile_id=step_agent_profile_id,
                    attempt=attempt,
                    attempt_number=task.attempt_number,
                    step_run_id=step_run_id,
                    conversation_id=conversation.conversation_id,
                    workspace_root=task.workspace_root,
                    working_directory=task.working_directory,
                    require_deliverable=step_def.require_deliverable,
                )
            else:
                step_run_id = latest_step_run.step_run_id
                previous_start_seq = previous_runtime_info.get("step_event_start_seq")
                if isinstance(previous_start_seq, int):
                    step_event_start_seq = previous_start_seq
            update_kwargs: dict[str, Any] = {
                "status": (
                    None
                    if latest_step_run is not None and latest_step_run.status == "running"
                    else "running"
                ),
                "attempt": attempt,
                "conversation_id": conversation.conversation_id,
                "session_id": session.session_id,
                "intaris_session_id": session.intaris_session_id,
                "workspace_root": task.workspace_root,
                "working_directory": task.working_directory,
                "require_deliverable": step_def.require_deliverable,
                "agent_profile_id": step_agent_profile_id,
                "output": None,
                "evaluation": None,
                "todos": persisted_todos,
                "started_at": datetime.now(UTC),
                "completed_at": None,
                "runtime_info": {
                    **previous_runtime_info,
                    # Recovery takes a lost boundary from canonical history only.
                    "step_event_start_seq": None if unknown_start_seq else step_event_start_seq,
                    **(
                        {
                            "reuse_session_from": reuse_source_name,
                            "reuse_source_step_run_id": getattr(
                                reuse_source_run, "step_run_id", None
                            )
                            or previous_runtime_info.get("reuse_source_step_run_id"),
                            "reuse_recovery": reuse_recovery or {"reason": "target_retry"},
                        }
                        if reuse_source_name
                        else {}
                    ),
                },
            }
            if latest_step_run is not None:
                update_kwargs["deliverable_id"] = None
            if not await update_step_run(db_session, step_run_id, **update_kwargs):
                raise StaleTaskExecutionOwner(task.task_id)
            await db_session.commit()

        # Session recovery does not imply instruction admission. Read Intaris
        # outside metadata transactions and before acquiring the runtime.
        deferred_instruction_admitted: bool | None = None
        if recovering_in_session:
            admitted_seq = await self._runtime_deferred_instruction_seq(
                session, step_run_id, previous_runtime_info.get("step_event_start_seq")
            )
            deferred_instruction_admitted = admitted_seq is not None
            if admitted_seq is not None and unknown_start_seq:
                # Steps suspended mid-turn by earlier releases lost their boundary;
                # their work starts at the admitted instruction. Re-entry derives it
                # again until the resolved runtime persists it.
                step_event_start_seq = admitted_seq
        elif resumed_into_copy:
            deferred_instruction_admitted = await self._resumed_step_started(session, step_run_id)

        # Evaluation and continued steps reuse sessions left idle by the prior run.
        if session.status == "idle":
            if not await self._session_manager.mark_active(session.session_id):
                raise RuntimeError("The reused step session is no longer available")
            session.status = "active"

        await self._event_bus.publish(
            Event(
                type=EventType.STEP_STARTED,
                data={
                    "task_id": task.task_id,
                    "step_name": step_def.name,
                    "step_run_id": step_run_id,
                },
            )
        )
        cluster_signals = getattr(self, "cluster_signals", None)
        if cluster_signals is not None:
            await cluster_signals.publish_task_change(task.task_id, step_run_id=step_run_id)

        # Resolve tool registry and executor for this step.
        try:
            executor_agent = self._executor_agent_for_step(primary_agent, agent)
            interaction_mode = task.interaction_mode_override or workflow.interaction.mode
            access_context = RuntimeAccessContext(
                user_email=task.created_by,
                agent_id=executor_agent.agent_id,
                agent_owner_email=executor_agent.owner_email,
                agent_type=executor_agent.agent_type,
                session_id=session.session_id,
                conversation_id=getattr(conversation, "conversation_id", None)
                if conversation is not None
                else None,
                task_id=task.task_id,
                step_name=step_def.name,
                step_run_id=step_run_id,
                parent_session_id=session.parent_session_id,
                delegation_mode=session.delegation_mode,
                workflow_step=True,
                interaction_mode=interaction_mode,
                interaction_mode_override=task.interaction_mode_override,
                session_policy=session_policy,
            )
            runtime_workspace_root, runtime_working_directory = _resolve_task_execution_paths(task)
            with scoped_runtime_context(
                workspace_root=runtime_workspace_root,
                effective_working_directory=runtime_working_directory,
            ):
                runtime = await self._resolve_step_runtime(
                    agent=agent,
                    executor_agent=executor_agent,
                    user_email=task.created_by,
                    access_context=access_context,
                    conversation_id=getattr(conversation, "conversation_id", None)
                    if conversation is not None
                    else None,
                    task_id=task.task_id,
                    cancel_event=cancel_event,
                    execution_fence=current_task_execution_fence(),
                )
            runtime_workspace_root, runtime_working_directory = _resolve_task_execution_paths(
                task,
                executor_home=getattr(runtime.executor_environment, "home", None),
                executor_cwd=getattr(runtime.executor_environment, "cwd", None),
            )
            task.workspace_root = runtime_workspace_root
            task.working_directory = runtime_working_directory
        except (TransientExecutorUnavailable, ExecutorRecoveryTimeout):
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    status="pending",
                    output={
                        "summary": "Deferred because the selected executor is not ready.",
                    },
                    runtime_info={
                        **previous_runtime_info,
                        "step_event_start_seq": step_event_start_seq,
                        **(
                            {
                                "reuse_session_from": reuse_source_name,
                                "reuse_source_step_run_id": getattr(
                                    reuse_source_run, "step_run_id", None
                                )
                                or previous_runtime_info.get("reuse_source_step_run_id"),
                                "reuse_recovery": reuse_recovery or {"reason": "target_retry"},
                            }
                            if reuse_source_name
                            else {}
                        ),
                        "runtime_source": "unresolved",
                        "failure_reason": "transient_executor_unavailable",
                        "agent_id": agent.agent_id,
                    },
                    completed_at=None,
                )
                await db_session.commit()
            raise
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
            logger.warning(
                "workflow: failed to resolve step runtime",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step_name": step_def.name,
                        "agent_id": agent.agent_id,
                        "error_type": exc.__class__.__name__,
                    }
                },
                exc_info=True,
            )
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    status="failed",
                    output={
                        "summary": "Failed to resolve step runtime.",
                        "error": error,
                    },
                    runtime_info={
                        **previous_runtime_info,
                        "step_event_start_seq": step_event_start_seq,
                        **(
                            {
                                "reuse_session_from": reuse_source_name,
                                "reuse_source_step_run_id": getattr(
                                    reuse_source_run, "step_run_id", None
                                )
                                or previous_runtime_info.get("reuse_source_step_run_id"),
                                "reuse_recovery": reuse_recovery or {"reason": "target_retry"},
                            }
                            if reuse_source_name
                            else {}
                        ),
                        "runtime_source": "unresolved",
                        "failure_reason": error,
                        "agent_id": agent.agent_id,
                    },
                    completed_at=datetime.now(UTC),
                )
                await db_session.commit()
            return None, step_run_id
        if runtime.runtime_info is not None:
            runtime_info = {
                **previous_runtime_info,
                **runtime.runtime_info,
                **resolved_step_agent_profile.audit_metadata(),
                "step_event_start_seq": step_event_start_seq,
            }
            if reuse_source_name:
                runtime_info.update(
                    {
                        "reuse_session_from": reuse_source_name,
                        "reuse_source_step_run_id": getattr(reuse_source_run, "step_run_id", None)
                        or previous_runtime_info.get("reuse_source_step_run_id"),
                        "reuse_recovery": reuse_recovery or {"reason": "target_retry"},
                    }
                )
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    runtime_info=runtime_info,
                )
                await db_session.commit()

        # Log resolved step input for debugging.  Prior step context is
        # delivered through event forking (type="full") or the step prompt
        # (type="last"/"summary"), not through a separate prior_context.
        resolved_sources = resolve_source_names(step_def, step_index, workflow.steps)
        input_source_runs = (
            await self._current_input_source_runs(task, resolved_sources)
            if reuse_source_name
            else {}
        )
        input_source_step_run_ids = {
            name: row.step_run_id for name, row in input_source_runs.items()
        }
        input_source_session_ids = {
            name: row.session_id
            for name, row in input_source_runs.items()
            if isinstance(row.session_id, str)
        }
        previously_injected_source_step_run_ids: dict[str, str] = {}
        provenance_runtime_infos = [previous_runtime_info]
        if reuse_source_run is not None and isinstance(reuse_source_run.runtime_info, dict):
            provenance_runtime_infos.append(reuse_source_run.runtime_info)
        for provenance_runtime_info in provenance_runtime_infos:
            raw_provenance = provenance_runtime_info.get("reuse_injected_step_run_ids")
            if not isinstance(raw_provenance, dict):
                continue
            previously_injected_source_step_run_ids.update(
                {
                    str(name): str(step_run_id)
                    for name, step_run_id in raw_provenance.items()
                    if isinstance(name, str) and isinstance(step_run_id, str)
                }
            )
        if reuse_source_name and reuse_source_run is not None:
            previously_injected_source_step_run_ids[reuse_source_name] = (
                reuse_source_run.step_run_id
            )
        prompt_boundary_recorded = self._step_prompt_boundary_recorded(
            session.session_id,
            step_run_id,
        )
        if deferred_instruction_admitted is not None:
            prompt_boundary_recorded = deferred_instruction_admitted
            is_retry = prompt_boundary_recorded
        if prompt_boundary_recorded:
            previously_injected_source_step_run_ids.update(input_source_step_run_ids)
        if reuse_source_name:
            merged_runtime_info = {
                **previous_runtime_info,
                **(runtime.runtime_info or {}),
                **resolved_step_agent_profile.audit_metadata(),
                "step_event_start_seq": step_event_start_seq,
                "reuse_session_from": reuse_source_name,
                "reuse_source_step_run_id": getattr(reuse_source_run, "step_run_id", None)
                or previous_runtime_info.get("reuse_source_step_run_id"),
                "reuse_recovery": reuse_recovery or {"reason": "target_retry"},
                "reuse_injected_step_run_ids": previously_injected_source_step_run_ids,
            }
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    runtime_info=merged_runtime_info,
                )
                await db_session.commit()
        logger.info(
            "workflow: resolved step input",
            extra={
                "extra_data": {
                    "step": step_def.name,
                    "input_type": effective_input.type,
                    "sources": resolved_sources,
                    "available_outputs": list(state.step_outputs.keys()),
                }
            },
        )
        prior_context = None

        # Select execution policy based on agent type.
        # Secondary agents get SECONDARY_POLICY (skip memory, no orchestration).
        if agent.agent_type == "secondary":
            step_policy = SECONDARY_POLICY
            step_orchestration = OrchestrationMode.NONE
        else:
            step_policy = WORKFLOW_POLICY
            step_orchestration = OrchestrationMode.TASK_PRIMARY

        project_context = await self._build_project_context(task)

        async def _consume_context_comments(reason: str) -> list[dict[str, Any]]:
            from cognis.core.task_followups import pending_task_follow_ups

            async with self._session_factory() as db_session:
                follow_ups = await pending_task_follow_ups(
                    db_session,
                    task_id=task.task_id,
                    attempt_number=task.attempt_number,
                    step_run_id=step_run_id,
                    consumer_session_id=ctx.session.session_id,
                )
                rows = await list_pending_context_task_comments(
                    db_session,
                    task_id=task.task_id,
                    step_name=step_def.name,
                    attempt_number=task.attempt_number,
                )

            return follow_ups + [
                {
                    "content": render_context_comment(
                        comment_id=row.comment_id,
                        author_email=row.author_email,
                        body=row.body,
                        target_step=row.target_step,
                    ),
                    "attachments": [],
                    "system_initiated": False,
                    "follow_up": None,
                    "source": "task_context_comment",
                    "author_email": row.author_email,
                    "comment_id": row.comment_id,
                    "applied_reason": reason,
                }
                for row in rows
                if agent.agent_type != "secondary"
            ]

        async def _ack_context_comment(item: dict[str, Any]) -> None:
            if item.get("source") == "task_follow_up":
                from cognis.core.task_followups import acknowledge_task_follow_up

                async with self._session_factory() as db_session:
                    await acknowledge_task_follow_up(db_session, item)
                    await db_session.commit()
                return
            if item.get("source") != "task_context_comment":
                return
            comment_id = item.get("comment_id")
            if not isinstance(comment_id, str) or not comment_id:
                return
            async with self._session_factory() as db_session:
                await mark_context_task_comment_applied(
                    db_session,
                    comment_id=comment_id,
                    step_name=step_def.name,
                    step_run_id=step_run_id,
                    reason=str(item.get("applied_reason") or "workflow_boundary"),
                )
                await db_session.commit()

        # Build step context. Primary task steps can coordinate restricted,
        # task-owned workstreams; secondary reviewer steps cannot orchestrate.
        from cognis.core.artifact_sharing import grant_referenced_inputs

        async with self._session_factory() as db_session:
            action_file_ids: set[str] = set()
            if state.action_context is not None:
                for value in state.action_context.inputs.values():
                    if not isinstance(value, list):
                        continue
                    for item in value:
                        if isinstance(item, dict) and isinstance(item.get("artifact_id"), str):
                            action_file_ids.add(item["artifact_id"])
            if action_file_ids:
                from sqlalchemy import select

                from cognis.store.models import ArtifactRecordRow

                run_id = state.action_context.run_id if state.action_context else ""
                if (
                    task.source_type != "deliverable_action"
                    or task.source_ref != run_id
                    or re.fullmatch(r"run_[0-9a-f]{32}", run_id) is None
                ):
                    raise ValueError("Action file context is unavailable")
                # Admission binds each adopted file to this run in the same
                # transaction as the task. Never grant IDs from caller text.
                bound_ids = set(
                    await db_session.scalars(
                        select(ArtifactRecordRow.artifact_id).where(
                            ArtifactRecordRow.artifact_id.in_(action_file_ids),
                            ArtifactRecordRow.owner_email == task.created_by,
                            ArtifactRecordRow.owner_agent_id == task.agent_id,
                            ArtifactRecordRow.purpose == "action_input",
                            ArtifactRecordRow.status == "attached",
                            ArtifactRecordRow.deleted_at.is_(None),
                            ArtifactRecordRow.source_anchor.startswith(
                                f"{run_id}:", autoescape=True
                            ),
                        )
                    )
                )
                if bound_ids != action_file_ids:
                    raise ValueError("Action input file is unavailable")
            await grant_referenced_inputs(
                db_session,
                owner_email=task.created_by,
                source_agent_id=task.agent_id,
                target_session_id=session.session_id,
                text="\n".join(
                    (
                        task.description or task.title,
                        prior_context or "",
                        step_def.prompt or "",
                        *sorted(action_file_ids),
                    )
                ),
            )
            await db_session.commit()
        ctx = StepContext(
            step_definition=step_def,
            rendered_step_prompt=rendered_step_prompt,
            session=session,
            conversation=conversation,
            agent=agent,
            executor_agent=executor_agent,
            task_step_profile_id=task.step_profile_id,
            task_id=task.task_id,
            task_title=task.title,
            task_description=task.description,
            task_expected_output=task.expected_output,
            task_source_type=task.source_type,
            task_source_ref=task.source_ref,
            intention_eligible=task.source_type != "deliverable_action",
            task_trigger_context=trigger_context,
            workflow_id=workflow.workflow_id,
            workflow_name=workflow.name,
            project_context=project_context,
            completion_delivery=task.completion_delivery,
            workspace_root=runtime_workspace_root,
            working_directory=runtime_working_directory,
            workspace_root_explicit=bool(task.workspace_root),
            working_directory_explicit=bool(task.working_directory),
            step_run_id=step_run_id,
            policy=step_policy,
            is_retry=is_retry,
            user_message_already_recorded=prompt_boundary_recorded,
            user_message=task.description or task.title,
            prior_context=prior_context,
            interaction_mode=interaction_mode,
            session_policy=session_policy,
            tool_registry=runtime.tool_registry,
            rebuild_tool_registry=runtime.rebuild_tool_registry,
            program_policy=getattr(runtime, "program_policy", None),
            executor_connection=runtime.executor_connection,
            executor_environment=runtime.executor_environment,
            executor_pool=getattr(runtime, "executor_pool", None),
            refresh_executor_pool=runtime.refresh_executor_pool,
            active_executor_id=getattr(runtime, "active_executor_id", None),
            runtime_info={
                **(runtime.runtime_info or {}),
                **resolved_step_agent_profile.audit_metadata(),
            },
            workflow_state=state,
            workflow_steps=workflow.steps,
            step_index=step_index,
            session_reuse_source_step=reuse_source_name,
            input_source_step_run_ids=input_source_step_run_ids,
            input_source_session_ids=input_source_session_ids,
            previously_injected_source_step_run_ids=previously_injected_source_step_run_ids,
            cancel_event=cancel_event,
            orchestration_mode=step_orchestration,
            turn_id=step_run_id,
            todos=persisted_todos,
            execution_fence=current_task_execution_fence(),
            consume_boundary_batch=_consume_context_comments,
            on_boundary_persisted=_ack_context_comment,
        )

        async def on_thinking(
            block_id: str,
            delta: str,
            title: str | None,
            complete: bool,
            content: str | None = None,
            started_at: str | None = None,
            completed_at: str | None = None,
            duration_ms: int | None = None,
            source: str | None = None,
            provider_block_index: int | None = None,
        ) -> None:
            if hasattr(self._session_cache, "update_active_thinking"):
                self._session_cache.update_active_thinking(
                    session.session_id,
                    message_id=step_run_id,
                    turn_id=step_run_id,
                    block_id=block_id,
                    delta=delta,
                    title=title,
                    complete=complete,
                    content=content,
                    started_at=started_at,
                    completed_at=completed_at,
                    duration_ms=duration_ms,
                    source=source,
                    provider_block_index=provider_block_index,
                )

        async def on_tool_progress(
            call_id: str,
            tool_name: str,
            progress: dict[str, Any],
        ) -> None:
            if on_progress is not None:
                phase = str(progress.get("phase") or "preparing_input")
                input_lines = progress.get("input_lines")
                input_chars = progress.get("input_chars")
                if tool_name == "apply_patch" and phase == "preparing_input":
                    details: list[str] = []
                    if isinstance(input_lines, int) and input_lines > 0:
                        details.append(f"{input_lines:,} lines")
                    if isinstance(input_chars, int) and input_chars > 0:
                        details.append(f"{input_chars:,} chars")
                    suffix = f" ({', '.join(details)})" if details else ""
                    await on_progress(f"\n\nPreparing apply_patch input{suffix}…")

        closed_session_recovery = False
        # Run agent loop
        try:
            with scoped_runtime_context(
                user_email=session.user_email,
                agent_id=executor_agent.agent_id,
                agent_owner_email=executor_agent.owner_email,
                workspace_root=ctx.workspace_root,
                effective_working_directory=ctx.working_directory,
                executor_environment=runtime.executor_environment,
                access_context=access_context,
            ):
                await self._session_manager.refresh_intaris_session_policy(session)
                recovery_fence = current_task_execution_fence()
                batches = (
                    await recovery_fence.recovery_batches() if recovery_fence is not None else {}
                )
                task.result_data = {**(task.result_data or {}), "execution_recovery": batches}
                closed_session_recovery = any(
                    batch.get("tool_calls") for batch in batches.values()
                ) and not self._is_reusable_step_session_status(session.status)
                if closed_session_recovery:
                    recovery = await self._agent_loop.run_step(ctx, settlement_only=True)
                    if isinstance(recovery, RecoveredTaskTools):
                        assert recovery.requires_delegation_continuation
                        continuation = await self._agent_loop.run_step(ctx, recovery_only=True)
                        if continuation is not None:
                            raise RuntimeError(
                                "Delegation recovery did not finish in its original context"
                            )
                else:
                    output = await self._agent_loop.run_step(
                        ctx,
                        on_token=on_progress,
                        on_thinking=on_thinking,
                        on_tool_progress=on_tool_progress,
                    )
                    assert output is None or isinstance(output, StepOutput)
        except StepInterrupted:
            current_status = await self._read_task_status(task.task_id)
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    status="cancelled" if current_status == TaskStatus.CANCELLED else "paused",
                    completed_at=datetime.now(UTC),
                )
                await db_session.commit()
            raise
        except StaleTaskExecutionOwner:
            raise
        except IntarisDependencyError:
            raise
        except (TaskRecoveryBlocked, StepProfileUnavailableError):
            # Pending calls are blocked, not failed: keep the step run for the
            # resumed recovery (run_step raises the profile error only then).
            raise
        except (TransientExecutorUnavailable, ExecutorRecoveryTimeout):
            # Keep the running step and its execution identity for re-entry.
            # This is suspension, not a failed or cancelled execution.
            raise
        except Exception:
            async with self._session_factory() as db_session:
                await assert_task_execution_fence(db_session)
                await update_step_run(
                    db_session,
                    step_run_id,
                    status="failed",
                    completed_at=datetime.now(UTC),
                )
                await db_session.commit()
            raise
        finally:
            await runtime.cleanup()

        if closed_session_recovery:
            return await self._execute_run_step(
                task,
                step_def,
                state,
                workflow,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )

        # Enrich output with session metadata
        assert output is None or isinstance(output, StepOutput)
        if output is not None:
            output.completed_at = datetime.now(UTC)
            output.session_id = session.session_id
            output.intaris_session_id = session.intaris_session_id

        # Update StepRun record — a StepOutput with error set is a failure.
        # If evaluation is configured, set status to "evaluating" instead of
        # premature "approved" — the evaluation will set the final status.
        completion = self._resolve_completion(step_def, workflow)
        missing_required_deliverable = self._missing_required_deliverable(step_def, output)
        if missing_required_deliverable and output is not None and output.error is None:
            output.error = (
                f"Step {step_def.name!r} requires a deliverable, but the step finished without one."
            )
        step_failed = output is None or output.error is not None or missing_required_deliverable
        if step_failed:
            initial_status = "failed"
        else:
            assert output is not None
            if output.outcome is not None and output.outcome.status == "failed":
                initial_status = "evaluating" if (completion and completion.evaluate) else "failed"
            else:
                initial_status = (
                    "evaluating" if (completion and completion.evaluate) else "approved"
                )
        step_event_end_seq = self._session_last_event_seq(session.session_id)
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            latest = await get_latest_step_run_for_task_step(
                db_session,
                task.task_id,
                step_def.name,
                attempt_number=task.attempt_number,
                current_revision_only=True,
            )
            final_runtime_info = (
                dict(latest.runtime_info)
                if latest is not None and isinstance(latest.runtime_info, dict)
                else {}
            )
            final_runtime_info["step_event_start_seq"] = step_event_start_seq
            final_runtime_info["step_event_end_seq"] = step_event_end_seq
            if reuse_source_name:
                final_runtime_info["reuse_injected_step_run_ids"] = {
                    **previously_injected_source_step_run_ids,
                    **input_source_step_run_ids,
                }
            await update_step_run(
                db_session,
                step_run_id,
                status=initial_status,
                deliverable_id=(
                    output.deliverable_id if output and output.deliverable_id else None
                ),
                output=output.model_dump(mode="json") if output else None,
                runtime_info=final_runtime_info,
                completed_at=datetime.now(UTC),
            )
            await db_session.commit()

        # Mark the step session as idle — the step has finished executing
        # but may be retried if evaluation rejects.  On approval, the
        # session will be marked completed by the main workflow loop.
        try:
            await self._session_manager.mark_idle(session.session_id)
        except Exception:
            logger.warning(
                "workflow: failed to mark step session idle",
                extra={"extra_data": {"session_id": session.session_id}},
            )

        # Preserve structured recovery metadata through the workflow boundary.
        return output, step_run_id

    async def _evaluate_step(
        self,
        step_def: StepDefinition,
        step_output: StepOutput,
        state: WorkflowState,
        task: TaskModel,
        workflow: Workflow,
    ) -> StepEvaluation:
        """Run the step evaluator."""
        step_output = await self._canonicalize_step_output_for_evaluation(step_output)
        step_index = self._find_step_index(workflow, step_def.name) or 0
        source_names = resolve_source_names(step_def, step_index, workflow.steps)

        step_inputs: dict[str, StepOutput] = {}
        for source_name in source_names:
            raw = state.step_outputs.get(source_name)
            if raw:
                step_inputs[source_name] = StepOutput.model_validate(raw)

        step_event_start_seq: int | None = None
        step_event_end_seq: int | None = None
        async with self._session_factory() as db_session:
            current_run = await get_latest_step_run_for_task_step(
                db_session,
                task.task_id,
                step_def.name,
                attempt_number=task.attempt_number,
                current_revision_only=True,
            )
        if current_run is not None and isinstance(current_run.runtime_info, dict):
            raw_start = current_run.runtime_info.get("step_event_start_seq")
            raw_end = current_run.runtime_info.get("step_event_end_seq")
            if isinstance(raw_start, int):
                step_event_start_seq = raw_start
            if isinstance(raw_end, int):
                step_event_end_seq = raw_end
        execution_evidence = await self._build_step_execution_evidence(
            step_output,
            event_start_seq=step_event_start_seq,
            event_end_seq=step_event_end_seq,
        )

        return await self._step_evaluator.evaluate(
            step_definition=step_def,
            step_output=step_output,
            step_inputs=step_inputs,
            task_context=self._build_step_task_context(task, state),
            execution_evidence=execution_evidence,
        )

    async def _canonicalize_step_output_for_evaluation(
        self,
        step_output: StepOutput,
    ) -> StepOutput:
        """Use persisted deliverable content as the evaluator source of truth."""

        if not step_output.deliverable_id:
            return step_output

        try:
            async with self._session_factory() as db_session:
                deliverable = await get_deliverable(db_session, step_output.deliverable_id)
        except Exception:
            logger.warning(
                "workflow: failed to load persisted deliverable for evaluation",
                extra={"extra_data": {"deliverable_id": step_output.deliverable_id}},
                exc_info=True,
            )
            return step_output

        if deliverable is None:
            logger.warning(
                "workflow: step output references missing deliverable during evaluation",
                extra={"extra_data": {"deliverable_id": step_output.deliverable_id}},
            )
            return step_output

        artifact_store = getattr(self._agent_loop, "artifact_store", None)
        if artifact_store is not None:
            try:
                await hydrate_deliverable_payload(deliverable, artifact_store)
            except Exception:
                logger.warning(
                    "workflow: failed to hydrate persisted deliverable for evaluation",
                    extra={"extra_data": {"deliverable_id": step_output.deliverable_id}},
                    exc_info=True,
                )
                return step_output

        persisted_content = getattr(deliverable, "content", None)
        if not isinstance(persisted_content, str) or not persisted_content.strip():
            logger.warning(
                "workflow: persisted deliverable has invalid content during evaluation",
                extra={
                    "extra_data": {
                        "deliverable_id": step_output.deliverable_id,
                        "content_type": type(persisted_content).__name__,
                    }
                },
            )
            return step_output

        metadata = dict(step_output.metadata or {})
        metadata["evaluator_deliverable_source"] = {
            "source": "persisted_deliverable",
            "deliverable_id": step_output.deliverable_id,
            "content_mirror_changed": persisted_content != step_output.content,
        }
        if persisted_content != step_output.content:
            logger.warning(
                "workflow: evaluator deliverable content mirror mismatch; using persisted content",
                extra={
                    "extra_data": {
                        "deliverable_id": step_output.deliverable_id,
                        "step_output_content_len": len(step_output.content or ""),
                        "persisted_content_len": len(persisted_content),
                    }
                },
            )

        return step_output.model_copy(
            update={
                "content": persisted_content,
                "metadata": metadata,
                "deliverable_version": getattr(
                    deliverable, "version", step_output.deliverable_version
                ),
                "deliverable_format": getattr(
                    deliverable, "format", step_output.deliverable_format
                ),
                "deliverable_title": getattr(deliverable, "title", step_output.deliverable_title),
            }
        )

    async def _build_step_execution_evidence(
        self,
        step_output: StepOutput,
        *,
        event_start_seq: int | None = None,
        event_end_seq: int | None = None,
    ) -> dict[str, Any]:
        """Combine step-reported evidence with actual session tool events."""

        base = (
            dict(step_output.execution_evidence)
            if isinstance(step_output.execution_evidence, dict)
            else {"tools": [], "files_read": [], "files_written": [], "commands": []}
        )
        session_id = step_output.intaris_session_id or step_output.session_id
        guardrails = getattr(self._providers, "guardrails", None)
        if not session_id or guardrails is None or not hasattr(guardrails, "read_events"):
            return base

        try:
            event_read = await guardrails.read_events(
                session_id=session_id,
                after_seq=max(0, event_start_seq - 1) if event_start_seq is not None else 0,
                types=["tool_call", "tool_result"],
                allow_missing_stream=True,
            )
        except TypeError:
            event_read = await guardrails.read_events(session_id=session_id, after_seq=0)
        except Exception:
            logger.warning(
                "workflow: failed to collect evaluator session evidence",
                extra={"extra_data": {"session_id": session_id}},
                exc_info=True,
            )
            base["session_events"] = {
                "session_id": session_id,
                "available": False,
                "error": "failed_to_read_events",
            }
            return base

        events = list(getattr(event_read, "events", []) or [])
        if event_start_seq is not None:
            events = [
                event
                for event in events
                if isinstance(event, dict)
                and isinstance(event.get("seq"), int)
                and event["seq"] >= event_start_seq
                and (event_end_seq is None or event["seq"] <= event_end_seq)
            ]
        tool_calls: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []
        for raw_event in events[-100:]:
            if not isinstance(raw_event, dict):
                continue
            event_type = str(raw_event.get("type") or "")
            raw_data = raw_event.get("data")
            data = raw_data if isinstance(raw_data, dict) else {}
            seq = raw_event.get("seq")
            if event_type == "tool_call":
                arguments = data.get("arguments")
                tool_calls.append(
                    {
                        "seq": seq,
                        "call_id": data.get("call_id"),
                        "name": data.get("name") or data.get("tool_name"),
                        "argument_keys": sorted(arguments) if isinstance(arguments, dict) else [],
                    }
                )
            elif event_type == "tool_result":
                result_text = (
                    data.get("content")
                    or data.get("result")
                    or data.get("output")
                    or data.get("summary")
                )
                tool_results.append(
                    {
                        "seq": seq,
                        "call_id": data.get("call_id"),
                        "name": data.get("name") or data.get("tool_name"),
                        "is_error": bool(data.get("is_error") or data.get("error")),
                        "summary": _short_evidence_text(result_text),
                    }
                )

        base["session_events"] = {
            "session_id": session_id,
            "available": True,
            "tool_call_count": len(tool_calls),
            "tool_result_count": len(tool_results),
            "tool_calls": tool_calls[-30:],
            "tool_results": tool_results[-30:],
            "event_start_seq": event_start_seq,
            "event_end_seq": event_end_seq,
        }
        return base

    async def _handle_gate_step(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        *,
        derived: bool = False,
    ) -> str:
        """Handle a gate step — pause and wait for caller response."""
        from cognis.models.workflow import GateConfig

        existing_pause_payload = state.pending_pause_payload or {}
        reuse_pause = (
            state.pending_pause_type == "gate"
            and str(existing_pause_payload.get("step_name") or "") == step_def.name
        )
        if state.pending_pause_type == "gate" and not reuse_pause:
            # Never reinterpret an unidentified saved approval as a new gate,
            # including autonomous/condition-skipped gates.
            raise StepInterrupted(task.task_id)
        step_names = [step.name for step in workflow.steps]
        # Derived outcome/exhaustion gates may revise their originating step.
        gate_index = state.current_step_index + 1 if derived else step_names.index(step_def.name)

        def validate_action(action: str) -> None:
            try:
                validate_gate_action(action, step_names=step_names, gate_index=gate_index)
            except ValueError as exc:
                raise TaskRecoveryBlocked(
                    f"Gate '{step_def.name}' has an unsupported action or target; "
                    "reconcile the workflow before resuming."
                ) from exc

        gate = step_def.gate
        if reuse_pause and isinstance(existing_pause_payload.get("gate_definition"), dict):
            try:
                gate = GateConfig.model_validate(existing_pause_payload["gate_definition"])
            except ValueError as exc:
                raise TaskRecoveryBlocked(
                    f"Gate '{step_def.name}' has an invalid saved definition; reconcile it."
                ) from exc
        if gate is not None:
            for option in gate.options:
                validate_action(option.action)
        if (
            not reuse_pause
            and (task.interaction_mode_override or workflow.interaction.mode) == "none"
        ):
            # Autonomous mode — gates become continue
            GATES_TOTAL.labels(action="auto_continue").inc()
            return "continue"

        if gate is None:
            return "continue"

        async def _persist_gate_evaluation(details: dict[str, Any]) -> None:
            async with self._session_factory() as db_session:
                latest = await get_latest_step_run_for_task_step(
                    db_session,
                    task.task_id,
                    step_def.name,
                    attempt_number=task.attempt_number,
                    current_revision_only=True,
                )
                if latest is None:
                    step_run_id = f"sr_{uuid.uuid4().hex}"
                    initial_status = (
                        "approved" if details.get("action_taken") == "continue" else "paused"
                    )
                    gate_recorded_at = datetime.now(UTC)
                    await create_step_run(
                        db_session,
                        task_id=task.task_id,
                        step_name=step_def.name,
                        step_type=step_def.type,
                        agent_id=task.agent_id,
                        attempt=1,
                        attempt_number=task.attempt_number,
                        step_run_id=step_run_id,
                        status=initial_status,
                        workspace_root=task.workspace_root,
                        working_directory=task.working_directory,
                        started_at=gate_recorded_at,
                        completed_at=gate_recorded_at,
                        runtime_info={"gate_evaluation": details},
                    )
                else:
                    step_run_id = latest.step_run_id
                    runtime_info = dict(latest.runtime_info or {})
                    runtime_info["gate_evaluation"] = details
                    gate_recorded_at = datetime.now(UTC)
                    await update_step_run(
                        db_session,
                        step_run_id,
                        status=(
                            "approved" if details.get("action_taken") == "continue" else "paused"
                        ),
                        runtime_info=runtime_info,
                        started_at=latest.started_at or gate_recorded_at,
                        completed_at=gate_recorded_at,
                    )
                await db_session.commit()

        if gate.conditions and not reuse_pause:
            gate_evaluation = evaluate_gate_conditions_detailed(
                [condition.expression for condition in gate.conditions],
                step_outputs=state.step_outputs,
                thresholds=gate.thresholds,
            )
            if gate_evaluation["errors"]:
                logger.warning(
                    "gate condition evaluation failed; requiring conditional gate",
                    extra={"extra_data": {"task_id": task.task_id, "step_name": step_def.name}},
                )
                should_pause = True
                gate_evaluation.update(
                    {"branch": "error_pause", "action_taken": "pause", "passed": True}
                )
            else:
                should_pause = bool(gate_evaluation["passed"])
                gate_evaluation.update(
                    {
                        "branch": "condition_pass" if should_pause else "condition_skip",
                        "action_taken": "pause" if should_pause else "continue",
                    }
                )
            if not should_pause:
                await _persist_gate_evaluation(gate_evaluation)
                GATES_TOTAL.labels(action="condition_skip").inc()
                return "continue"
        else:
            gate_evaluation = {
                "condition_mode": "any",
                "conditions": [],
                "passed": True,
                "errors": [],
                "branch": "unconditional_pause",
                "action_taken": "pause",
            }

        # Build gate context from specified inputs
        gate_context: dict[str, Any] = {}
        for input_name in gate.input:
            raw = state.step_outputs.get(input_name)
            if raw:
                gate_context[input_name] = raw

        pause_id = str(existing_pause_payload.get("pause_id") or "").strip() if reuse_pause else ""
        if reuse_pause and not pause_id:
            raise StepInterrupted(task.task_id)
        if not pause_id:
            pause_id = f"gate_{uuid.uuid4().hex[:12]}"

        existing_notification = None
        if reuse_pause and self._notification_service is not None:
            existing_notification = await self._notification_service.get(pause_id)
            if existing_notification is None:
                # A legacy pause without a recoverable original deadline must not
                # silently create a fresh approval window.
                if not existing_pause_payload.get("expires_at"):
                    raise StepInterrupted(task.task_id)
                reuse_pause = False
            elif existing_notification.status == "resolved":
                resolution = existing_notification.resolution or {}
                action = str(resolution.get("decision") or "continue")
                validate_action(action)
                instruction = str(
                    resolution.get("note") or resolution.get("feedback") or ""
                ).strip()
                GATES_TOTAL.labels(action=action).inc()
                gate_evaluation.update({"action_taken": action, "branch": "operator_decision"})
                await _persist_gate_evaluation(gate_evaluation)
                state.status = "running"
                state.current_step_status = "running"
                state.pending_pause_type = None
                state.pending_pause_payload = None
                if instruction and action != "cancel":
                    state.last_operator_instruction = instruction
                if action == "fail":
                    state.gate_failed_attempt = task.attempt_number
                task.status = TaskStatus.RUNNING
                # The caller commits this consumption with its destination/retry
                state.last_consumed_gate_id = pause_id
                # transition. Until then the durable pause remains replayable.
                return action

        expires_at = existing_pause_payload.get("expires_at")
        if existing_notification is not None:
            expires_at = (
                existing_notification.expires_at.isoformat()
                if existing_notification.expires_at
                else existing_notification.payload.get("expires_at") or expires_at
            )
        if not expires_at:
            if reuse_pause:
                raise StepInterrupted(task.task_id)
            expires_at = (
                datetime.now(UTC) + timedelta(seconds=max(1, gate.timeout_seconds))
            ).isoformat()
        deadline = datetime.fromisoformat(str(expires_at)).replace(
            tzinfo=datetime.fromisoformat(str(expires_at)).tzinfo or UTC
        )

        # Pause workflow — write status + workflow_state atomically
        state.status = "paused"
        state.current_step_status = "paused"
        gate_options = effective_gate_options([opt.model_dump(mode="json") for opt in gate.options])
        state.pending_pause_type = "gate"
        state.pending_pause_payload = {
            "pause_id": pause_id,
            "task_id": task.task_id,
            "step_name": step_def.name,
            "message": gate.message,
            "context": gate_context,
            "options": gate_options,
            "gate_definition": gate.model_dump(mode="json"),
            "origin_step": workflow.steps[state.current_step_index].name,
            "origin_step_index": state.current_step_index,
            "task_attempt": task.attempt_number,
            "expires_at": deadline.isoformat(),
            "timeout_action": gate.timeout_action,
        }
        task.status = TaskStatus.PAUSED
        await self._persist_workflow_state(task, sync_status=True)

        # Publish TASK_PAUSED so the chat delegation card updates status
        await self._event_bus.publish(
            Event(
                type=EventType.TASK_PAUSED,
                data={
                    "task_id": task.task_id,
                    "task_title": task.title,
                    "conversation_id": task.source_ref,
                },
            )
        )

        if not reuse_pause:
            # Create the gate via the notification service so it is persisted
            # to DB, resolved to the source conversation, and survives restarts.
            await self._notification_service.create(
                notification_type="gate",
                user_email=task.created_by,
                conversation_id=task.source_ref or "",
                task_id=task.task_id,
                step_name=step_def.name,
                notification_id=pause_id,
                payload={
                    "message": gate.message,
                    "context": gate_context,
                    "options": gate_options,
                    "question": gate.message,
                    "expires_at": deadline.isoformat(),
                    "timeout_action": gate.timeout_action,
                    "task_attempt": task.attempt_number,
                },
            )
        elif self._pause_waiter.get(pause_id) is None:
            self._pause_waiter.register(
                PendingPause(
                    pause_id=pause_id,
                    pause_type="gate",
                    task_id=task.task_id,
                    step_name=step_def.name,
                    conversation_id=task.source_ref or "",
                    question=gate.message,
                    options=gate_options,
                    context=gate_context,
                )
            )

        # Trigger a follow-up turn in the source conversation so the agent
        # can explain the pause to the user (why it paused, what the options are).
        if not reuse_pause and task.source_type in {"chat", "agent"} and task.source_ref:
            delivery_id: str | None = None
            channel_deliverable = False
            delivery_fallback_text: str | None = None
            try:
                async with self._session_factory() as db_session:
                    from cognis.store.queries import (
                        create_channel_delivery_outbox,
                        get_conversation_channel_route,
                    )

                    route = await get_conversation_channel_route(db_session, task.source_ref)
                    if route is not None:
                        channel_type, account_id, chat_id, thread_id, user_email = route
                        delivery_id = f"cdel_{uuid.uuid4().hex[:12]}"
                        delivery_fallback_text = "Background work paused and needs your attention. Please open the conversation for details."
                        await create_channel_delivery_outbox(
                            db_session,
                            delivery_id=delivery_id,
                            user_email=user_email,
                            conversation_id=task.source_ref,
                            session_id=task.source_session_id,
                            source_type="task_gate_follow_up",
                            source_id=task.task_id,
                            channel_type=channel_type,
                            account_id=account_id,
                            chat_id=chat_id,
                            thread_id=thread_id,
                            fallback_text=delivery_fallback_text,
                            next_attempt_at=datetime.now(UTC) + timedelta(minutes=2),
                        )
                        await db_session.commit()
                        channel_deliverable = True
            except Exception:
                logger.warning(
                    "gate_follow_up: failed to persist channel follow-up delivery intent",
                    extra={
                        "extra_data": {"task_id": task.task_id, "conversation_id": task.source_ref}
                    },
                    exc_info=True,
                )

            follow_up = self._follow_up_policy.build_gate_follow_up(
                conversation_id=task.source_ref,
                pause_id=pause_id,
                task_id=task.task_id,
                task_title=task.title,
                gate_message=gate.message,
                gate_options=gate_options,
            )

            await self._event_bus.publish(
                Event(
                    type=EventType.FOLLOW_UP_TURN_REQUESTED,
                    data={
                        "conversation_id": task.source_ref,
                        "origin_session_id": task.source_session_id,
                        "follow_up": follow_up.model_dump(mode="json"),
                        "delivery_id": delivery_id,
                        "channel_deliverable": channel_deliverable,
                        "delivery_fallback_text": delivery_fallback_text,
                    },
                )
            )

        # Wait for resolution
        timeout_seconds = max(0.001, (deadline - datetime.now(UTC)).total_seconds())
        try:
            wait_for_resolution = getattr(self._notification_service, "wait_for_resolution", None)
            if callable(wait_for_resolution):
                resolution = await wait_for_resolution(
                    pause_id,
                    timeout=timeout_seconds,
                )
            else:
                resolution = await self._pause_waiter.wait(pause_id, timeout=timeout_seconds)
            action = resolution.decision
            instruction = str(
                resolution.data.get("note") or resolution.data.get("feedback") or ""
            ).strip()
        except TimeoutError:
            logger.warning(
                "Gate timed out",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step": step_def.name,
                        "pause_id": pause_id,
                        "timeout_seconds": timeout_seconds,
                        "timeout_action": gate.timeout_action,
                    }
                },
            )
            if self._notification_service is not None:
                await self._notification_service.resolve(
                    pause_id,
                    gate.timeout_action,
                    {"reason": "timeout"},
                )
                # A concurrent operator may have won. Consume the durable winner,
                # never the timeout proposal merely because our local wait expired.
                try:
                    resolution = await self._notification_service.wait_for_resolution(
                        pause_id, timeout=60.0
                    )
                except TimeoutError:
                    raise StepInterrupted(task.task_id) from None
                action = resolution.decision
                instruction = str(
                    resolution.data.get("note") or resolution.data.get("feedback") or ""
                ).strip()
            else:
                action = gate.timeout_action
                instruction = ""

        validate_action(action)
        GATES_TOTAL.labels(action=action).inc()
        gate_evaluation.update({"action_taken": action, "branch": "operator_decision"})
        await _persist_gate_evaluation(gate_evaluation)

        # Resume — write status + workflow_state atomically
        state.status = "running"
        state.current_step_status = "running"
        revise_target = _parse_revise_action(action)
        if revise_target is not None and not state.last_revision_context:
            revision_parts = [
                f"Gate '{step_def.name}' requested revision of step '{revise_target}'."
            ]
            if gate.message:
                revision_parts.append(f"Gate message: {gate.message}")
            if gate_context:
                revision_parts.append(f"Gate context:\n{gate_context}")
            if instruction:
                revision_parts.append(f"Operator note:\n{instruction}")
            state.last_revision_context = "\n\n".join(revision_parts)
        state.pending_pause_type = None
        state.pending_pause_payload = None
        if instruction and action != "cancel":
            state.last_operator_instruction = instruction
        if action == "fail":
            # Recorded so schedule retry does not rerun a decided (or expired) gate.
            state.gate_failed_attempt = task.attempt_number
        task.status = TaskStatus.RUNNING
        # Persist only in the caller together with the gate's resulting transition.
        state.last_consumed_gate_id = pause_id

        return action

    async def _handle_review_loop(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
    ) -> bool:
        """Handle a review loop (on_reject → target step).

        Returns True if the loop was handled (workflow should continue from
        the target step), False if the loop is exhausted.
        """
        on_reject = step_def.on_reject
        if on_reject is None:
            return False

        loop_key = f"{on_reject.target}->{step_def.name}"
        current_iterations = state.loop_iterations.get(loop_key, 0)

        if current_iterations >= on_reject.max_loop_iterations:
            # Loop exhausted
            exhausted_action = on_reject.on_exhausted
            logger.warning(
                "Review loop exhausted",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step": step_def.name,
                        "target": on_reject.target,
                        "iterations": current_iterations,
                        "on_exhausted": exhausted_action,
                    }
                },
            )
            return await self._handle_exhausted(
                task,
                step_def,
                state,
                workflow,
                exhausted_action,
                last_error=state.last_evaluation_feedback,
            )

        REVIEW_LOOPS.labels(step_name=step_def.name).inc()
        state.loop_iterations[loop_key] = current_iterations + 1

        logger.info(
            "Review loop iteration",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "step": step_def.name,
                    "target": on_reject.target,
                    "iteration": current_iterations + 1,
                    "max_iterations": on_reject.max_loop_iterations,
                }
            },
        )

        # Jump back to the target step — reset its attempt counter so it
        # gets fresh attempts (same as gate-revise does).
        target_idx = self._find_step_index(workflow, on_reject.target)
        if target_idx is not None:
            state.current_step_index = target_idx
            state.loop_iterations.pop(f"attempts:{on_reject.target}", None)
            # The operator instruction belonged to the reviewed step.
            state.last_operator_instruction = None
            await self._persist_workflow_state(task)
            return True

        return False

    async def _handle_step_retry(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        evaluation: StepEvaluation | None = None,
        failure: StepOutput | None = None,
    ) -> bool:
        """Handle step retry — execution failure or evaluation rejection.

        Unified retry handler for both failure modes:
        - ``evaluation=None``: step execution failed (returned None)
        - ``evaluation`` provided: evaluator rejected the output

        When evaluation is provided, records feedback to the step's
        Intaris session so the agent sees it on retry.

        Retries up to ``max_attempts`` before delegating to
        ``_handle_exhausted``.

        Returns True if retry is possible, False if exhausted.
        """
        if failure is not None:
            from cognis.core.session_recovery import step_failure_traits

            state.last_retry_reason = "execution_failed"
            state.last_evaluation_feedback = failure.error
            transient, _ = step_failure_traits(failure)
            if transient:
                return await self._defer_step_recovery(task, step_def, state, workflow, failure)
            if isinstance(failure.metadata.get("model_error"), dict):
                # Do not multiply the inference owner's exhausted retries by
                # spending workflow quality attempts on the same request.
                state.last_evaluation_feedback = failure.error
                return await self._handle_exhausted(
                    task, step_def, state, workflow, "gate", last_error=failure.error
                )
            if failure.metadata.get("error_code") == STEP_PROFILE_UNAVAILABLE:
                # A retry cannot bring the profile back: the owner fixes the
                # reference (needs-attention gate) or, unattended, the task fails.
                return await self._handle_exhausted(
                    task, step_def, state, workflow, "gate", last_error=failure.error
                )

        completion = self._resolve_completion(step_def, workflow)
        max_attempts = completion.max_attempts if completion else 3
        reason: Literal["execution_failed", "evaluation_rejected"] = (
            "evaluation_rejected" if evaluation else "execution_failed"
        )

        # Count attempts for this step
        attempt_key = f"attempts:{step_def.name}"
        current_attempts = state.loop_iterations.get(attempt_key, 1)

        if current_attempts >= max_attempts:
            exhausted_action = self._get_on_exhausted(step_def, workflow)
            # Build a human-readable error summary for the exhaustion gate
            error_summary: str | None = None
            if evaluation:
                error_summary = evaluation.feedback or evaluation.reasoning
            elif state.last_evaluation_feedback:
                error_summary = state.last_evaluation_feedback
            logger.warning(
                "Step retry attempts exhausted",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step": step_def.name,
                        "attempts": current_attempts,
                        "max_attempts": max_attempts,
                        "on_exhausted": exhausted_action,
                        "reason": reason,
                    }
                },
            )
            return await self._handle_exhausted(
                task, step_def, state, workflow, exhausted_action, last_error=error_summary
            )

        # Record evaluation feedback if available (so agent sees it on retry)
        if evaluation:
            await self._record_evaluation_feedback(task, step_def, state, evaluation)

        state.last_retry_reason = reason
        state.loop_iterations[attempt_key] = current_attempts + 1
        logger.info(
            "Step retry",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "step": step_def.name,
                    "attempt": current_attempts + 1,
                    "max_attempts": max_attempts,
                    "reason": reason,
                }
            },
        )
        await self._persist_workflow_state(task)
        # Stay on the same step — the main loop will re-execute it
        return True

    async def _resume_derived_gate(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
    ) -> bool:
        """Resume persisted derived gates without re-entering step execution.

        Legacy pauses have only a derived name. Reconstruct those from the pinned
        workflow and saved output; unknown/ambiguous records remain paused.
        """
        payload = state.pending_pause_payload or {}
        name = payload.get("step_name")
        if (
            payload.get("task_attempt", task.attempt_number) != task.attempt_number
            or payload.get("origin_step", step_def.name) != step_def.name
            or payload.get("origin_step_index", state.current_step_index)
            != state.current_step_index
        ):
            return False
        if name == f"{step_def.name}_outcome_gate":
            raw_output = state.step_outputs.get(step_def.name)
            if not raw_output:
                return False
            output = StepOutput.model_validate(raw_output)
            route = self._resolve_outcome_route(
                step_def,
                output.outcome.status if output.outcome else "success",
                workflow,
                state.current_step_index,
            )
            if route is None or route.action != "gate":
                return False
            result = await self._handle_step_outcome(task, step_def, output, state, workflow)
            if result in {"failed", "cancelled"}:
                state.status = cast(Any, result)
            return True
        if name == f"{step_def.name}_exhausted":
            handled = await self._handle_exhausted(
                task,
                step_def,
                state,
                workflow,
                "gate",
                last_error=state.last_evaluation_feedback,
            )
            if not handled:
                state.status = "failed"
            return True
        if name == f"{step_def.name}:error":
            result = await self._pause_for_deterministic_error(
                task,
                step_def,
                state,
                workflow,
                str((state.step_outputs.get(step_def.name) or {}).get("error") or ""),
            )
            if result == "paused":
                return False
            if result in {"cancel", "fail"}:
                state.status = "cancelled" if result == "cancel" else "failed"
            else:
                target = payload.get("next_step_index")
                if not isinstance(target, int):
                    target = (
                        self._find_step_index(workflow, step_def.next)
                        if step_def.next
                        else state.current_step_index + 1
                    )
                if target is None:
                    state.status = "failed"
                else:
                    _clear_infrastructure_waits(state, step_def.name)
                    state.current_step_index = target
                    await self._persist_workflow_state(task, sync_status=True)
            return True
        logger.error(
            "Unknown persisted gate continuation",
            extra={"extra_data": {"task_id": task.task_id, "step_name": name}},
        )
        return False

    async def _handle_step_outcome(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        step_result: StepOutput,
        state: WorkflowState,
        workflow: Workflow,
    ) -> str:
        """Apply post-approval routing based on the completed step outcome."""

        outcome = step_result.outcome
        outcome_status = outcome.status if outcome is not None else "success"
        route = self._resolve_outcome_route(
            step_def, outcome_status, workflow, state.current_step_index
        )
        if route is None:
            state.last_evaluation_feedback = None
            state.last_retry_reason = None
            state.last_revision_context = None
            state.last_operator_instruction = None
            return "continue"
        action = route.action

        logger.info(
            "Applying step outcome route",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "step": step_def.name,
                    "outcome_status": outcome_status,
                    "action": action,
                }
            },
        )

        if action == "continue":
            state.last_evaluation_feedback = None
            state.last_retry_reason = None
            state.last_revision_context = None
            state.last_operator_instruction = None
            return "continue"
        if action == "fail":
            return "failed"
        if action == "cancel":
            return "cancelled"
        if action == "gate":
            if (
                state.pending_pause_type != "gate"
                and (task.interaction_mode_override or workflow.interaction.mode) == "none"
            ):
                logger.warning(
                    "Outcome gate requested in autonomous mode, failing workflow",
                    extra={
                        "extra_data": {
                            "task_id": task.task_id,
                            "step": step_def.name,
                            "outcome_status": outcome_status,
                        }
                    },
                )
                return "failed"

            gate_result = await self._handle_gate_step(
                task,
                StepDefinition(
                    name=f"{step_def.name}_outcome_gate",
                    type="gate",
                    gate=_build_outcome_gate(
                        step_def, outcome_reason=outcome.reason if outcome else None
                    ),
                ),
                state,
                workflow,
                derived=True,
            )
            if gate_result == "continue":
                state.last_evaluation_feedback = None
                state.last_retry_reason = None
                state.last_revision_context = None
                state.last_operator_instruction = None
                state.current_step_index += 1
                await self._persist_workflow_state(task)
                return "routed"
            if gate_result == "cancel":
                return "cancelled"
            if gate_result == "fail":
                return "failed"
            revise_target = _parse_revise_action(gate_result)
            if revise_target is None:
                logger.error(
                    "Outcome gate returned unsupported action",
                    extra={"extra_data": {"task_id": task.task_id, "action": gate_result}},
                )
                return "failed"
            target_idx = self._find_step_index(workflow, revise_target)
            if target_idx is None:
                logger.error(
                    "Outcome gate revise target step not found",
                    extra={
                        "extra_data": {
                            "task_id": task.task_id,
                            "revise_target": revise_target,
                        }
                    },
                )
                return "failed"
            state.current_step_index = target_idx
            state.loop_iterations.pop(f"attempts:{revise_target}", None)
            state.last_evaluation_feedback = outcome.reason if outcome else None
            state.last_revision_context = self._build_revision_context(step_def, step_result)
            await self._persist_workflow_state(task)
            return "routed"

        revise_target = _parse_revise_action(action)
        if revise_target is not None:
            loop_result = await self._handle_outcome_review_loop(
                task,
                step_def,
                state,
                workflow,
                route.max_loop_iterations,
                route.on_exhausted,
                action,
                outcome.reason if outcome else None,
            )
            if loop_result is not None:
                return loop_result
            target_idx = self._find_step_index(workflow, revise_target)
            if target_idx is None:
                logger.error(
                    "Outcome route target step not found",
                    extra={
                        "extra_data": {
                            "task_id": task.task_id,
                            "step": step_def.name,
                            "revise_target": revise_target,
                        }
                    },
                )
                return "failed"
            state.current_step_index = target_idx
            state.loop_iterations.pop(f"attempts:{revise_target}", None)
            state.last_evaluation_feedback = outcome.reason if outcome else None
            state.last_revision_context = self._build_revision_context(step_def, step_result)
            # The operator instruction belonged to the step that just completed.
            state.last_operator_instruction = None
            await self._persist_workflow_state(task)
            return "routed"

        logger.error(
            "Unsupported outcome route action",
            extra={
                "extra_data": {"task_id": task.task_id, "step": step_def.name, "action": action}
            },
        )
        return "failed"

    async def _handle_outcome_review_loop(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        max_iterations: int | None,
        on_exhausted: str,
        action: str,
        feedback: str | None,
    ) -> str | None:
        """Apply loop limits for outcome routes that jump back to earlier steps."""

        if max_iterations is None:
            return None

        loop_key = f"outcome:{step_def.name}:{action}"
        current_iterations = state.loop_iterations.get(loop_key, 0)
        if current_iterations >= max_iterations:
            handled = await self._handle_exhausted(
                task,
                step_def,
                state,
                workflow,
                on_exhausted,
                last_error=feedback,
            )
            if not handled:
                return "failed"
            return "routed"

        state.loop_iterations[loop_key] = current_iterations + 1
        return None

    def _resolve_outcome_route(
        self,
        step_def: StepDefinition,
        outcome_status: str,
        workflow: Workflow,
        step_index: int,
    ) -> Any | None:
        """Resolve the configured route for a completed step outcome.

        A declared outcome route always wins. Without one, a ``rejected`` review
        result continues to the next step when that step is a condition route
        declaring this step as its ``revision_source``: the condition owns the
        revise/continue decision, its loop limit and the revision context.
        Every other unrouted non-success outcome fails the workflow.
        """

        for route in step_def.outcome_routes:
            if route.status == outcome_status:
                return route
        if outcome_status == "success":
            return None
        if outcome_status == "rejected" and step_index + 1 < len(workflow.steps):
            successor = workflow.steps[step_index + 1]
            if (
                successor.type == "condition"
                and successor.condition is not None
                and successor.condition.revision_source == step_def.name
            ):
                return None
        return SimpleNamespace(action="fail", max_loop_iterations=None, on_exhausted="fail")

    def _build_revision_context(self, step_def: StepDefinition, step_result: StepOutput) -> str:
        """Build revision context from the rejecting step's final assistant output."""

        parts = [
            f"The previous step `{step_def.name}` completed successfully but requested revisions."
        ]
        if step_result.outcome is not None:
            parts.append(f"\n\nOutcome: {step_result.outcome.status}")
            if step_result.outcome.reason:
                parts.append(f"\nReason: {step_result.outcome.reason}")
        if step_result.summary:
            parts.append(f"\n\nSummary:\n{step_result.summary}")
        if step_result.content:
            parts.append(f"\n\nReviewer Output:\n{step_result.content}")
        elif step_result.claims:
            claims_text = "\n".join(f"- {claim}" for claim in step_result.claims)
            parts.append(f"\n\nReviewer Claims:\n{claims_text}")
        return "".join(parts)

    def _build_step_task_context(self, task: TaskModel, state: WorkflowState) -> str:
        """Build evaluator task context with any one-shot operator instruction."""

        parts: list[str] = []
        if task.title:
            parts.append(f"Task title: {task.title}")
        if task.description:
            parts.append(f"Task description: {task.description}")
        if task.expected_output:
            parts.append(f"Expected output: {task.expected_output}")
        if state.last_operator_instruction:
            parts.append(
                f"Operator instruction for this step: {state.last_operator_instruction.strip()}"
            )
        return "\n\n".join(part for part in parts if part).strip()

    async def _build_project_context(self, task: TaskModel) -> str | None:
        """Build project metadata injected into workflow step prompts."""

        if not task.project_id:
            return None
        async with self._session_factory() as db_session:
            project = await get_project(db_session, task.project_id)
            if project is None:
                return None
            sources = await list_project_sources(db_session, task.project_id)
            workflow_ids = await list_project_workflow_ids(db_session, task.project_id)
        return build_project_context_message(project, sources, workflow_ids)

    async def _record_evaluation_feedback(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        evaluation: StepEvaluation,
    ) -> None:
        """Append evaluation feedback event to the step's Intaris session.

        If Intaris recording fails, fall back to
        ``state.last_evaluation_feedback`` which will be consumed by the
        agent loop on retry (fail-open for feedback).
        """
        attempt = state.loop_iterations.get(f"attempts:{step_def.name}", 1)
        feedback_text = evaluation.feedback or evaluation.reasoning

        # Look up the step's Intaris session
        try:
            async with self._session_factory() as db_session:
                prior_run = await get_latest_step_run_for_task_step(
                    db_session,
                    task.task_id,
                    step_def.name,
                    attempt_number=task.attempt_number,
                    current_revision_only=True,
                )
            if prior_run is None or prior_run.intaris_session_id is None:
                # No prior run — store feedback in state as fallback
                state.last_evaluation_feedback = feedback_text
                return

            event = SessionEvent(
                type="evaluation",
                data={
                    "event": "evaluation_feedback",
                    "attempt": attempt,
                    "decision": evaluation.decision,
                    "feedback": feedback_text,
                },
            )
            await self._providers.guardrails.record_events(
                session_id=prior_run.intaris_session_id,
                events=with_session_events_turn_id([event], None),
                source="cognis",
                # A lost response after a successful append must not duplicate
                # the feedback event when the internal retry re-sends it.
                idempotency_key=(
                    f"{prior_run.intaris_session_id}:evaluation_feedback:{step_def.name}:{attempt}"
                ),
            )
            # Clear in-state fallback — the event is now in Intaris
            state.last_evaluation_feedback = None
        except Exception:
            logger.warning(
                "Failed to record evaluation feedback to Intaris, using state fallback",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step_name": step_def.name,
                    }
                },
            )
            state.last_evaluation_feedback = feedback_text

    async def _defer_step_recovery(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        failure: StepOutput,
    ) -> bool:
        """Release the worker while preserving the failed step's session and quality budget."""
        from cognis.store.models import Task as TaskRow

        recovery_key = f"recovery:{step_def.name}"
        attempts = state.loop_iterations.get(recovery_key, 0) + 1
        state.loop_iterations[recovery_key] = attempts
        state.last_retry_reason = "execution_failed"
        state.last_evaluation_feedback = failure.error
        # The failed StepRun remains evidence. Resumption reuses its session
        # and the already recorded tool results rather than replaying tools.
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            row = await db_session.get(TaskRow, task.task_id, with_for_update=True)
            waited, expired = _infrastructure_wait(
                state,
                step_def.name,
                task=task,
                interaction_mode=task.interaction_mode_override or workflow.interaction.mode,
                result_data=dict(row.result_data or {}) if row else None,
                failure_reason=failure.error or failure.summary,
            )
            if not expired:
                model_error = failure.metadata.get("model_error", {})
                retry_after = (
                    model_error.get("retry_after_seconds")
                    if isinstance(model_error, dict)
                    else None
                )
                delay = _infrastructure_delay(retry_after, attempts, 2)
                scheduled_for = _infrastructure_retry_at(state, step_def.name, delay)
                task.status = TaskStatus.READY
                task.scheduled_for = scheduled_for
                task.result_summary = (
                    f"{failure.error or failure.summary} {_waiting_sentence(waited)}"
                )
                state.current_step_status = None
                changed = await defer_running_task(
                    db_session,
                    task.task_id,
                    scheduled_for=scheduled_for,
                    workflow_state=state.model_dump(mode="json"),
                    result_summary=task.result_summary,
                )
                if not changed:
                    raise StaleTaskExecutionOwner(task.task_id)
                await db_session.commit()
        if expired:
            state.loop_iterations.pop(recovery_key, None)
            return await self._handle_exhausted(
                task, step_def, state, workflow, "gate", last_error=failure.error
            )
        return True

    async def _handle_exhausted(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        state: WorkflowState,
        workflow: Workflow,
        action: str,
        last_error: str | None = None,
    ) -> bool:
        """Handle exhausted attempts/loops.

        Returns True if handled (workflow continues), False if workflow should fail.
        """
        interaction_mode = task.interaction_mode_override or workflow.interaction.mode
        logger.info(
            "Handling exhausted step",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "step": step_def.name,
                    "action": action,
                    "interaction_mode": interaction_mode,
                }
            },
        )

        if action == "continue":
            async with self._session_factory() as db_session:
                prior_run = await get_latest_step_run_for_task_step(
                    db_session,
                    task.task_id,
                    step_def.name,
                    attempt_number=task.attempt_number,
                    current_revision_only=True,
                )
                if prior_run is not None:
                    rejected_deliverable = await get_latest_rejected_deliverable_for_step_run(
                        db_session, prior_run.step_run_id
                    )
                    # Approve only a draft that is still rejected: one moved to Trash
                    # (or purged) since it was read stays where it is.
                    if rejected_deliverable is not None and await update_deliverable_status(
                        db_session,
                        rejected_deliverable.deliverable_id,
                        status=DeliverableStatus.APPROVED,
                        evaluator_feedback=rejected_deliverable.evaluator_feedback,
                        from_statuses=(DeliverableStatus.REJECTED,),
                    ):
                        await update_step_run(
                            db_session,
                            prior_run.step_run_id,
                            deliverable_id=rejected_deliverable.deliverable_id,
                        )
                        await db_session.commit()
                        artifact_store = getattr(self._agent_loop, "artifact_store", None)
                        if artifact_store is not None:
                            await hydrate_deliverable_payload(rejected_deliverable, artifact_store)
                        raw_output = getattr(prior_run, "output", None)
                        latest_output = dict(raw_output) if isinstance(raw_output, dict) else {}
                        latest_output["deliverable_id"] = rejected_deliverable.deliverable_id
                        latest_output["deliverable_version"] = rejected_deliverable.version
                        latest_output["deliverable_format"] = rejected_deliverable.format
                        latest_output["deliverable_title"] = rejected_deliverable.title
                        latest_output["content"] = rejected_deliverable.content
                        latest_output.setdefault(
                            "summary",
                            rejected_deliverable.title or rejected_deliverable.content[:200],
                        )
                        state.step_outputs[step_def.name] = latest_output

            # Skip and advance — record the skipped step so the final
            # task status reflects that not all steps succeeded.
            state.skipped_steps.append(step_def.name)
            state.last_operator_instruction = None
            logger.warning(
                "Step skipped due to exhaustion",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step": step_def.name,
                    }
                },
            )
            _clear_infrastructure_waits(state, step_def.name)
            state.current_step_index += 1
            await self._persist_workflow_state(task)
            return True

        elif action == "gate":
            if interaction_mode == "none":
                # Autonomous mode — gate becomes fail
                logger.warning(
                    "Gate action in autonomous mode, failing step",
                    extra={
                        "extra_data": {
                            "task_id": task.task_id,
                            "step": step_def.name,
                        }
                    },
                )
                return False
            # Create a gate for user decision
            result = await self._handle_gate_step(
                task,
                StepDefinition(
                    name=f"{step_def.name}_exhausted",
                    type="gate",
                    gate=_build_exhaustion_gate(step_def, last_error=last_error),
                ),
                state,
                workflow,
                derived=True,
            )
            if result == "continue":
                state.last_evaluation_feedback = None
                state.last_retry_reason = None
                state.last_revision_context = None
                state.last_operator_instruction = None
                _clear_infrastructure_waits(state, step_def.name)
                state.current_step_index += 1
                await self._persist_workflow_state(task)
                return True
            elif result == "cancel":
                state.status = "cancelled"
                state.last_operator_instruction = None
                state.current_step_index = len(workflow.steps)
                await self._persist_workflow_state(task)
                return True
            elif result == "fail":
                return False
            revise_target = _parse_revise_action(result)
            if revise_target is not None:
                target_idx = self._find_step_index(workflow, revise_target)
                if target_idx is not None:
                    state.current_step_index = target_idx
                    # Reset attempt counter so the step gets fresh attempts
                    state.loop_iterations.pop(f"attempts:{revise_target}", None)
                    # The owner chose to retry: the next outage gets a fresh window.
                    reset_infrastructure_waits(state)
                    await self._persist_workflow_state(task)
                    return True
            return False

        else:  # "fail"
            return False

    async def _deliver_task_result(self, task: TaskModel) -> None:
        """Resolve delivery target and inject synthetic event."""
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
        from cognis.core.task_outcomes import task_outcome_completion_mode

        applied_mode = task_outcome_completion_mode(task)
        from cognis.core.project_task_delivery import fan_out_project_result

        async def deliver_project_result(user_email: str) -> None:
            await self._deliver_project_task_result(task, user_email)

        await fan_out_project_result(task, self._session_factory, deliver_project_result)
        if applied_mode == "silent":
            logger.info(
                "task_delivery: explicit silent completion, skipping outward delivery",
                extra={"extra_data": {"task_id": task.task_id}},
            )
            await self._publish_task_terminal_event(
                task,
                silent_delivery=True,
                delivery_skipped_reason="explicit_silent_completion",
            )
            return

        delivery_mode = task.delivery.mode
        if delivery_mode == "in_app_notifications":
            await self._deliver_task_result_inbox(task)
            return
        if delivery_mode == "silent" and applied_mode != "direct":
            await self._publish_task_terminal_event(task, silent_delivery=True)
            return
        target_conversation_id = await self._resolve_task_delivery_conversation(task)

        if target_conversation_id is None:
            logger.warning(
                "task_delivery: no target conversation resolved, skipping",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "delivery_mode": delivery_mode,
                        "source_ref": task.source_ref,
                    }
                },
            )
            if applied_mode == "direct":
                await self._deliver_task_result_inbox(task)
            else:
                await self._publish_task_terminal_event(
                    task, delivery_skipped_reason="no_target_conversation"
                )
            return

        async with self._session_factory() as db_session:
            target_conversation = await get_conversation(db_session, target_conversation_id)
            from cognis.store.queries import get_task, origin_session_is_in_active_scope

            conversation_origin = (
                task.source_type in {"chat", "agent"} and task.source_ref is not None
            )
            persisted_task = (
                await get_task(db_session, task.task_id) if conversation_origin else None
            )
            if persisted_task is not None and persisted_task.source_type not in {"chat", "agent"}:
                persisted_task = None
            origin_session_id = (
                persisted_task.source_session_id
                if persisted_task is not None
                else task.source_session_id
            )
            origin_is_current = not conversation_origin or persisted_task is None
            # A task created from a task step keeps that step's session as
            # provenance; the step has no chat activity scope to compare.
            if origin_session_id is not None and task.source_type != "task":
                scope_conversation_id = (
                    task.source_ref
                    if conversation_origin and task.source_ref is not None
                    else target_conversation_id
                )
                origin_is_current = await origin_session_is_in_active_scope(
                    db_session,
                    conversation_id=scope_conversation_id,
                    origin_session_id=origin_session_id,
                )
        if target_conversation is None or target_conversation.user_email != task.created_by:
            if applied_mode == "direct":
                await self._deliver_task_result_inbox(task)
            else:
                await self._publish_task_terminal_event(
                    task, delivery_skipped_reason="invalid_recipient"
                )
            return
        if not origin_is_current:
            logger.info(
                "task_delivery: stale activity scope, retaining historical result",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "target_conversation_id": target_conversation_id,
                    }
                },
            )
            await self._publish_task_terminal_event(
                task, delivery_skipped_reason="stale_activity_scope"
            )
            return

        if applied_mode == "direct":
            if target_conversation and target_conversation.context_type == "web":
                await self._deliver_task_result_default(task, target_conversation_id, direct=True)
            else:
                await self._deliver_task_result_direct(task, target_conversation_id)
            return

        if delivery_mode == "silent":
            logger.info(
                "task_delivery: legacy silent delivery mode, skipping",
                extra={"extra_data": {"task_id": task.task_id}},
            )
            await self._publish_task_terminal_event(
                task,
                conversation_id=target_conversation_id,
                silent_delivery=True,
                delivery_skipped_reason="legacy_silent_delivery",
            )
            return

        logger.info(
            "task_delivery: delivering result",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "status": str(task.status),
                    "target_conversation_id": target_conversation_id,
                    "delivery_mode": delivery_mode,
                }
            },
        )

        await self._deliver_task_result_default(task, target_conversation_id)

    async def _deliver_project_task_result(self, task: TaskModel, user_email: str) -> None:
        """Deliver one successful shared result under the recipient's own identity."""
        from cognis.core.artifact_inputs import authorize_outbound_artifact_refs_in_session
        from cognis.core.project_access import can_project_read_deliverable
        from cognis.core.project_task_delivery import (
            project_result_execution_target,
            project_result_recipient_allowed,
            project_result_target_allowed,
        )

        async with self._session_factory() as db:
            if not await project_result_recipient_allowed(db, task.task_id, user_email):
                return
        target_id = await self._resolve_preferred_channel_conversation(task, user_email=user_email)
        if target_id is None:
            return
        from cognis.core.task_outcomes import task_outcome_completion_mode

        direct = task_outcome_completion_mode(task) == "direct"
        async with self._session_factory() as db:
            if not direct:
                target_id = await project_result_execution_target(
                    db, task=task, conversation_id=target_id
                )
                await db.commit()
            if target_id is None or not await project_result_target_allowed(
                db, task.task_id, target_id, require_execution=not direct
            ):
                return
            target = await get_conversation(db, target_id)
            if target is None or target.user_email != user_email:
                return
            result_data = dict(task.result_data or {})
            result_data["attachments"] = await authorize_outbound_artifact_refs_in_session(
                db,
                result_data.get("attachments", []),
                user_email=user_email,
                conversation_id=target_id,
            )
            deliverable_id = result_data.get("final_deliverable_id")
            if isinstance(deliverable_id, str):
                deliverable = await get_deliverable(db, deliverable_id)
                if not await can_project_read_deliverable(db, deliverable, user_email):
                    result_data.pop("final_deliverable_id", None)
            needs_session = target.active_session_id is None
        # Never copy the owner's private control-chat or step-session references.
        recipient_task = task.model_copy(
            update={
                "source_ref": None,
                "source_session_id": None,
                "workflow_state": None,
                "result_data": result_data,
            }
        )
        if target.context_type == "web" and needs_session:
            await self._session_manager.ensure_root_session(
                conversation_id=target_id,
                user_email=user_email,
                agent_id=task.agent_id,
                intention="Receive and handle shared project task outcomes.",
            )
        if direct and target.context_type != "web":
            await self._deliver_task_result_direct(recipient_task, target_id, project_result=True)
        else:
            await self._deliver_task_result_default(
                recipient_task, target_id, direct=direct, project_result=True
            )
        await self._event_bus.publish(
            Event(type=EventType.CONVERSATION_UPDATED, data={"conversation_id": target_id})
        )

    async def _publish_task_terminal_event(self, task: TaskModel, **extra_data: object) -> None:
        """Publish the internal terminal task lifecycle event.

        Result delivery and task lifecycle propagation are separate concerns:
        silent or unresolved outward delivery must not suppress internal
        observers such as the scheduler.
        """

        event_type = EventType.TASK_FAILED
        if task.status == TaskStatus.COMPLETED:
            event_type = EventType.TASK_COMPLETED
        elif task.status == TaskStatus.CANCELLED:
            event_type = EventType.TASK_CANCELLED

        result_data = task.result_data if isinstance(task.result_data, dict) else {}
        data = {
            "task_id": task.task_id,
            "task_title": task.title,
            "title": task.title,
            "result_summary": task.result_summary,
            "attachments": result_data.get("attachments", []),
        }
        data.update(extra_data)

        await self._event_bus.publish(Event(type=event_type, data=data))
        cluster_signals = getattr(self, "cluster_signals", None)
        if cluster_signals is not None:
            await cluster_signals.publish_task_change(task.task_id)

    async def _resolve_task_delivery_conversation(self, task: TaskModel) -> str | None:
        """Resolve the conversation that should receive a task result."""

        delivery_mode = task.delivery.mode
        if delivery_mode == "same_conversation":
            return task.source_ref if task.source_type in {"chat", "agent"} else None
        if delivery_mode == "specific_conversation":
            return task.delivery.target
        if delivery_mode == "latest_active_for_agent":
            async with self._session_factory() as db_session:
                latest = await get_latest_active_conversation_for_agent(
                    db_session, task.created_by, task.agent_id
                )
            return latest.conversation_id if latest is not None else task.source_ref
        if delivery_mode == "preferred_channel":
            return await self._resolve_preferred_channel_conversation(task)
        if delivery_mode == "silent":
            return task.source_ref
        return None

    async def _resolve_preferred_channel_conversation(
        self, task: TaskModel, *, user_email: str | None = None
    ) -> str | None:
        from cognis.core.channel_delivery_targets import preferred_channel_target

        recipient = user_email or task.created_by
        async with self._session_factory() as db_session:
            target = await preferred_channel_target(
                db_session, user_email=recipient, agent_id=task.agent_id
            )
            if target is not None:
                return target

        if hasattr(self._session_manager, "get_or_create_agent_direct_conversation"):
            direct_model = await self._session_manager.get_or_create_agent_direct_conversation(
                user_email=recipient,
                agent_id=task.agent_id,
            )
            return str(direct_model.conversation_id)
        return None

    async def _deliver_task_result_direct(
        self, task: TaskModel, target_conversation_id: str, *, project_result: bool = False
    ) -> None:
        """Deliver the final workflow deliverable directly to the resolved channel."""

        final_content = ""
        attachments: list[dict[str, Any]] = []
        final_deliverable_id: str | None = None
        deliverable_already_delivered = False
        if isinstance(task.result_data, dict) and task.status == TaskStatus.COMPLETED:
            raw_format = task.result_data.get("final_format")
            final_format = raw_format if isinstance(raw_format, str) else None
            raw_deliverable_id = task.result_data.get("final_deliverable_id")
            if isinstance(raw_deliverable_id, str) and raw_deliverable_id:
                async with self._session_factory() as db_session:
                    deliverable_row = await get_deliverable(db_session, raw_deliverable_id)
                if deliverable_row is not None:
                    final_deliverable_id = deliverable_row.deliverable_id
                    deliverable_already_delivered = (
                        deliverable_row.status == DeliverableStatus.DELIVERED
                    )
            raw_content = None
            if final_deliverable_id is None:
                raw_content = task.result_data.get("final_channel_content")
            if not raw_content and (final_deliverable_id is not None or final_format != "html"):
                raw_content = task.result_data.get("final_content")
            if not final_content and isinstance(raw_content, str):
                final_content = raw_content.strip()
            raw_attachments = task.result_data.get("attachments")
            if isinstance(raw_attachments, list):
                attachments = [item for item in raw_attachments if isinstance(item, dict)]

        if not final_content and final_deliverable_id is not None:
            final_content = self._build_task_delivery_fallback(task)

        from cognis.core.task_outcomes import format_task_outcome, task_outcome_key

        final_content = format_task_outcome(
            task, content=final_content if final_deliverable_id is None else None, channel=True
        )

        if project_result:
            from cognis.core.project_task_delivery import project_result_target_allowed

            async with self._session_factory() as db:
                if not await project_result_target_allowed(
                    db, task.task_id, target_conversation_id
                ):
                    return
                target = await get_conversation(db, target_conversation_id)
            if target is None:
                return
            if self._channel_delivery is None:
                await self._deliver_task_result_inbox(task, recipient_email=target.user_email)
                return
            await self._channel_delivery.deliver_task_to_conversation(
                target_conversation_id,
                task_id=task.task_id,
                content=final_content,
                attachments=attachments,
                deliverable_id=final_deliverable_id,
                project_result=True,
                outcome_key=task_outcome_key(task),
            )
            return

        if self._channel_delivery is None:
            logger.warning(
                "task_delivery: direct delivery unavailable; channel delivery service missing",
                extra={"extra_data": {"task_id": task.task_id}},
            )
            task.applied_completion_reason = (
                "Channel delivery unavailable; delivered to the in-app notification inbox."
            )
            await self._update_applied_completion_fields(task)
            await self._deliver_task_result_inbox(task)
            return

        async with self._session_factory() as db_session:
            from cognis.store.queries import get_conversation_channel_route

            route = await get_conversation_channel_route(db_session, target_conversation_id)
        if route is None:
            logger.warning(
                "task_delivery: direct delivery requested but no channel route resolved; falling back",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "conversation_id": target_conversation_id,
                    }
                },
            )
            task.applied_completion_reason = (
                "No channel route; delivered to the in-app notification inbox."
            )
            await self._update_applied_completion_fields(task)
            await self._deliver_task_result_inbox(task)
            return

        if deliverable_already_delivered and final_deliverable_id is not None:
            logger.warning(
                "task_delivery: deliverable already marked delivered, skipping duplicate direct send",
                extra={
                    "extra_data": {"task_id": task.task_id, "deliverable_id": final_deliverable_id}
                },
            )
            await self._publish_task_terminal_event(
                task,
                conversation_id=target_conversation_id,
                direct_delivery=True,
                delivery_skipped_reason="deliverable_already_delivered",
            )
            return

        from cognis.channels.delivery import ChannelDeliveryStatus

        delivery_status = await self._channel_delivery.deliver_task_to_conversation(
            target_conversation_id,
            task_id=task.task_id,
            content=final_content,
            attachments=attachments,
            deliverable_id=final_deliverable_id,
            outcome_key=task_outcome_key(task),
        )
        if delivery_status != ChannelDeliveryStatus.SENT:
            logger.warning(
                "task_delivery: direct delivery remains incomplete",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "delivery_status": delivery_status,
                    }
                },
            )
            task.applied_completion_reason = (
                "Direct channel delivery is pending durable retry."
                if delivery_status != ChannelDeliveryStatus.UNCERTAIN
                else "Direct channel delivery outcome is uncertain and requires reconciliation."
            )
            await self._update_applied_completion_fields(task)
            await self._publish_task_terminal_event(
                task,
                conversation_id=target_conversation_id,
                direct_delivery=True,
                channel_delivery_status=delivery_status,
            )
            return

        logger.info(
            "task_delivery: direct delivery sent",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "conversation_id": target_conversation_id,
                }
            },
        )

        event_type = EventType.TASK_FAILED
        if task.status == TaskStatus.COMPLETED:
            event_type = EventType.TASK_COMPLETED
        elif task.status == TaskStatus.CANCELLED:
            event_type = EventType.TASK_CANCELLED

        await self._event_bus.publish(
            Event(
                type=event_type,
                data={
                    "task_id": task.task_id,
                    "task_title": task.title,
                    "title": task.title,
                    "conversation_id": target_conversation_id,
                    "result_summary": task.result_summary,
                    "attachments": (task.result_data or {}).get("attachments", []),
                    "direct_delivery": True,
                },
            )
        )

    async def deliver_task_outcome(self, task: TaskModel) -> None:
        """Route an externally committed terminal outcome after execution cleanup."""
        task.applied_completion_mode = task.completion_delivery.mode_for_outcome(
            succeeded=task.status == TaskStatus.COMPLETED
        )
        task.applied_completion_reason = None
        await self._update_applied_completion_fields(task)
        await self._deliver_task_result(task)

    async def _update_applied_completion_fields(self, task: TaskModel) -> None:
        async with self._session_factory() as db_session:
            from cognis.store.queries import get_task

            row = await get_task(db_session, task.task_id)
            if row is None:
                return
            row.applied_completion_mode = task.applied_completion_mode
            row.applied_completion_reason = task.applied_completion_reason
            await db_session.commit()

    async def _deliver_task_result_inbox(
        self, task: TaskModel, *, recipient_email: str | None = None
    ) -> None:
        """Persist an authorized recipient notification; never admit an agent turn."""
        from cognis.core.inbox import publish_notification, stage_notification
        from cognis.core.task_outcomes import (
            format_task_outcome,
            task_outcome_key,
            task_outcome_title,
        )
        from cognis.store.models import InboxNotificationRow

        notification_id = f"inbox_task_{task_outcome_key(task)}"
        if recipient_email is not None:
            notification_id += f"_{uuid.uuid5(uuid.NAMESPACE_URL, recipient_email).hex}"
        async with self._session_factory() as db:
            await assert_task_execution_fence(db)
            if recipient_email is not None:
                from cognis.core.project_task_delivery import project_result_recipient_allowed

                if not await project_result_recipient_allowed(db, task.task_id, recipient_email):
                    return
            row = await db.get(InboxNotificationRow, notification_id)
            if row is None:
                row = stage_notification(
                    db,
                    user_email=recipient_email or task.created_by,
                    kind=f"task.{task.status}",
                    title=task_outcome_title(task),
                    body=format_task_outcome(task),
                    href=f"/tasks/{task.task_id}",
                )
                row.notification_id = notification_id
                await db.commit()
        await publish_notification(self._event_bus, row)
        if recipient_email is None:
            await self._publish_task_terminal_event(task, direct_delivery=True)

    async def _deliver_task_result_default(
        self,
        task: TaskModel,
        target_conversation_id: str,
        *,
        direct: bool = False,
        project_result: bool = False,
    ) -> None:
        """Deliver task results through the normal follow-up flow."""

        task_event = {
            TaskStatus.COMPLETED: "task_result",
            TaskStatus.FAILED: "task_failed",
            TaskStatus.CANCELLED: "task_cancelled",
        }.get(task.status, "task_status")

        from cognis.core.task_outcomes import (
            format_task_outcome,
            task_outcome_context,
            task_outcome_key,
            task_outcome_reference,
        )

        outcome_key = task_outcome_key(task)
        recipient_email: str | None = None
        if project_result:
            from cognis.core.project_task_delivery import project_result_target_allowed

            async with self._session_factory() as db:
                if not await project_result_target_allowed(
                    db, task.task_id, target_conversation_id, require_execution=not direct
                ):
                    return
                target = await get_conversation(db, target_conversation_id)
                if target is None:
                    return
                recipient_email = target.user_email
        event = SessionEvent(
            type="lifecycle",
            data={
                "event": task_event,
                "task_id": task.task_id,
                "title": task.title,
                "status": task.status,
                "result_summary": task.result_summary,
                "attachments": (task.result_data or {}).get("attachments", []),
                "outcome_context": task_outcome_context(task),
            },
        )
        events = [event]
        if direct and task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
            from cognis.core.deliverable_presentation import task_result_deliverable_event

            context = task_outcome_context(task)
            partial_event = None
            async with self._session_factory() as db:
                target = await get_conversation(db, target_conversation_id)
                if target is not None:
                    partial_event = await task_result_deliverable_event(
                        db, task, recipient_email=target.user_email, include_partial=True
                    )
            event.data.update(
                {
                    "task_outcome_card": True,
                    "outcome_key": outcome_key,
                    "attempt_number": task.attempt_number,
                    "workflow_step": context.get("current_step"),
                    "failure_reason": context.get("last_error")
                    or context.get("failure_reason")
                    or context.get("error"),
                    "deliverable_ids": [partial_event.data["deliverable_id"]]
                    if partial_event is not None
                    else [],
                    "partial_result": partial_event.data.get("task_output")
                    if partial_event is not None
                    else None,
                }
            )
        elif direct:
            from cognis.core.deliverable_presentation import task_result_deliverable_event

            canonical_event = None
            result_data = task.result_data or {}
            final_deliverable_id = result_data.get("final_deliverable_id")
            document_unavailable = False
            async with self._session_factory() as db:
                target = await get_conversation(db, target_conversation_id)
                if target is not None:
                    canonical_event = await task_result_deliverable_event(
                        db, task, recipient_email=target.user_email
                    )
                if isinstance(final_deliverable_id, str) and final_deliverable_id:
                    final_row = await get_deliverable(db, final_deliverable_id)
                    document_unavailable = final_row is not None and not (
                        deliverable_row_is_readable(final_row)
                    )
            content = result_data.get("final_channel_content") or result_data.get("final_content")
            # The saved text summarizes the document, so it goes when the document does.
            if (
                result_data.get("final_format") == "html"
                or task.status != TaskStatus.COMPLETED
                or document_unavailable
            ):
                content = None
            attachments = result_data.get("attachments", [])
            if canonical_event is None or attachments:
                events.append(
                    SessionEvent(
                        type="assistant_message",
                        data={
                            "role": "assistant",
                            "content": ""
                            if canonical_event is not None
                            else format_task_outcome(
                                task, content=content if isinstance(content, str) else None
                            ),
                            "task_id": task.task_id,
                            "task_outcome": task_outcome_reference(task),
                            "attachments": attachments,
                        },
                    )
                )
            if canonical_event is not None:
                canonical_event.data["task_outcome"] = task_outcome_reference(task)
                events.append(canonical_event)

        # Record to target conversation's active Intaris session.
        # The Intaris provider already retries internally (exponential
        # backoff), so a failure here means retries were exhausted.
        # We do one additional delayed attempt before giving up.
        delivery_session_id: str | None = None
        recorded = False
        for attempt in range(2):
            try:
                async with self._session_factory() as db_session:
                    from cognis.store.queries import (
                        get_latest_active_session_for_conversation,
                        get_session_row,
                    )

                    if project_result and not await project_result_target_allowed(
                        db_session,
                        task.task_id,
                        target_conversation_id,
                        require_execution=not direct,
                    ):
                        return
                    sess = await get_latest_active_session_for_conversation(
                        db_session, target_conversation_id
                    )
                    if sess is None:
                        conv = await get_conversation(db_session, target_conversation_id)
                        if conv and conv.active_session_id:
                            sess = await get_session_row(db_session, conv.active_session_id)

                    if sess is not None:
                        delivery_session_id = sess.session_id
                    intaris_session_id = sess.intaris_session_id if sess else None
                if intaris_session_id:
                    append_result = await self._providers.guardrails.record_events(
                        session_id=intaris_session_id,
                        events=with_session_events_turn_id(events, None),
                        source="cognis",
                        # Both provider and delivery retries reuse this key after a lost response.
                        idempotency_key=(
                            f"{intaris_session_id}:task_delivery:{outcome_key}:{direct}"
                        ),
                    )
                    if direct and not append_result.ok:
                        raise RuntimeError("Intaris did not persist the direct task outcome")
                    recorded = True
                break  # Success
            except Exception:
                if attempt == 0:
                    logger.warning(
                        "Task result delivery failed, retrying in 2s",
                        extra={"extra_data": {"task_id": task.task_id}},
                    )
                    await asyncio.sleep(2.0)
                else:
                    logger.error(
                        "Task result delivery failed after retry",
                        extra={"extra_data": {"task_id": task.task_id}},
                        exc_info=True,
                    )

        if direct:
            if not recorded:
                if project_result:
                    await self._deliver_task_result_inbox(task, recipient_email=recipient_email)
                else:
                    await self._deliver_task_result_inbox(task)
                return
            async with self._session_factory() as db:
                await mark_conversation_unread(db, target_conversation_id)
                await db.commit()
            if not project_result:
                await self._publish_task_terminal_event(
                    task, conversation_id=target_conversation_id, direct_delivery=True
                )
            return

        # Publish events for WebSocket delivery and follow-up turn
        async with self._session_factory() as db_session:
            await mark_conversation_unread(db_session, target_conversation_id)
            await db_session.commit()

        logger.info(
            "task_delivery: publishing EventBus events",
            extra={
                "extra_data": {
                    "task_id": task.task_id,
                    "conversation_id": target_conversation_id,
                }
            },
        )
        event_type = EventType.TASK_FAILED
        if task.status == TaskStatus.COMPLETED:
            event_type = EventType.TASK_COMPLETED
        elif task.status == TaskStatus.CANCELLED:
            event_type = EventType.TASK_CANCELLED

        delivery_id: str | None = None
        channel_deliverable = False
        delivery_fallback_text: str | None = None
        try:
            async with self._session_factory() as db_session:
                from cognis.store.queries import (
                    create_or_get_channel_delivery_outbox,
                    get_conversation_channel_route,
                )

                await assert_task_execution_fence(db_session)
                route = await get_conversation_channel_route(db_session, target_conversation_id)
                if route is not None:
                    channel_type, account_id, chat_id, thread_id, user_email = route
                    identity = f"task_follow_up:{outcome_key}:{target_conversation_id}"
                    delivery_id = f"cdel_{uuid.uuid5(uuid.NAMESPACE_URL, identity).hex}"
                    delivery_fallback_text = self._build_task_delivery_fallback(task)
                    await create_or_get_channel_delivery_outbox(
                        db_session,
                        delivery_id=delivery_id,
                        user_email=user_email,
                        conversation_id=target_conversation_id,
                        session_id=delivery_session_id,
                        source_type=(
                            "project_task_result_follow_up"
                            if project_result
                            else "task_result_follow_up"
                        ),
                        source_id=task.task_id,
                        channel_type=channel_type,
                        account_id=account_id,
                        chat_id=chat_id,
                        thread_id=thread_id,
                        fallback_text=delivery_fallback_text,
                        next_attempt_at=datetime.now(UTC) + timedelta(minutes=2),
                    )
                    await db_session.commit()
                    channel_deliverable = True
        except Exception:
            logger.warning(
                "task_delivery: failed to persist channel follow-up delivery intent",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "conversation_id": target_conversation_id,
                    }
                },
                exc_info=True,
            )

        if not project_result:
            await self._event_bus.publish(
                Event(
                    type=event_type,
                    data={
                        "task_id": task.task_id,
                        "task_title": task.title,
                        "title": task.title,
                        "conversation_id": target_conversation_id,
                        "result_summary": task.result_summary,
                        "attachments": (task.result_data or {}).get("attachments", []),
                        "channel_follow_up_delivery_id": delivery_id,
                    },
                )
            )

        # Always request a follow-up turn so the agent can process the
        # result even if Intaris recording failed (degraded mode).
        follow_up = await self._follow_up_policy.build_task_result_follow_up(
            conversation_id=target_conversation_id,
            task_id=task.task_id,
            task_title=task.title,
            status=str(task.status),
            source_type=task.source_type,
            delivery_mode=task.delivery.mode,
            result_summary=task.result_summary,
            description=task.description,
            outcome_key=outcome_key,
            on_finish_instructions=task.completion_delivery.on_finish_instructions,
            outcome_context=task_outcome_context(task),
            project_result=project_result,
        )
        await self._event_bus.publish(
            Event(
                type=EventType.FOLLOW_UP_TURN_REQUESTED,
                data={
                    "conversation_id": target_conversation_id,
                    # A task-step child's source session is provenance, not a
                    # chat scope; its result belongs to the delivery session.
                    "origin_session_id": delivery_session_id
                    if project_result or task.source_type == "task"
                    else task.source_session_id,
                    "follow_up": follow_up.model_dump(mode="json"),
                    "delivery_id": delivery_id,
                    "channel_deliverable": channel_deliverable,
                    "delivery_fallback_text": delivery_fallback_text,
                },
            )
        )

    async def _persist_workflow_state(self, task: TaskModel, *, sync_status: bool = False) -> None:
        """Persist workflow state to DB after a step transition.

        Increments the workflow state version for optimistic concurrency.
        Before writing, checks the current DB status — if the task has
        been cancelled or failed externally (e.g. via API), the persist
        is aborted and ``StepInterrupted`` is raised so the workflow
        engine's exception handler catches it.

        When *sync_status* is ``True``, the task status is also written
        in the same transaction to avoid split-brain between
        ``task.status`` and ``workflow_state.status``.
        """
        if task.workflow_state is None:
            return

        # Check for external mutations (cancel, fail) before overwriting
        db_status = await self._read_task_status(task.task_id)
        consume_gate = (
            db_status == TaskStatus.PAUSED
            and task.status == TaskStatus.RUNNING
            and task.workflow_state.pending_pause_type is None
            and task.workflow_state.last_consumed_gate_id is not None
        )
        if db_status in {TaskStatus.CANCELLED, TaskStatus.FAILED} and task.status not in {
            TaskStatus.CANCELLED,
            TaskStatus.FAILED,
        }:
            logger.warning(
                "Task was externally %s, aborting workflow state persist",
                db_status,
                extra={"extra_data": {"task_id": task.task_id}},
            )
            task.status = db_status
            raise StepInterrupted(task.task_id)

        task.workflow_state.version += 1
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            if consume_gate:
                resumed = await update_task_status(
                    db_session,
                    task.task_id,
                    TaskStatus.RUNNING,
                    expected_status="paused",
                    expected_attempt=task.attempt_number,
                    expected_pause_id=task.workflow_state.last_consumed_gate_id,
                )
                if not resumed:
                    await db_session.rollback()
                    raise StaleTaskExecutionOwner(f"Gate changed for {task.task_id}")
            ok = await update_task_workflow_state(
                db_session,
                task.task_id,
                task.workflow_state.model_dump(mode="json"),
                expected_version=task.workflow_state.version,
            )
            if not ok:
                logger.warning(
                    "Stale workflow state write detected (version conflict)",
                    extra={
                        "extra_data": {
                            "task_id": task.task_id,
                            "version": task.workflow_state.version,
                        }
                    },
                )
                await db_session.rollback()
                raise StaleTaskExecutionOwner(f"Workflow state changed for {task.task_id}")
            if sync_status:
                await update_task_status(db_session, task.task_id, task.status)
            await db_session.commit()

    async def _persist_task_final(self, task: TaskModel) -> None:
        """Persist final task state (completed/failed)."""
        if task.workflow_state and task.status in {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }:
            task.workflow_state.status = (
                "completed"
                if task.status == TaskStatus.COMPLETED
                else "cancelled"
                if task.status == TaskStatus.CANCELLED
                else "failed"
            )
            task.workflow_state.pending_pause_type = None
            task.workflow_state.pending_pause_payload = None
            task.workflow_state.current_step_status = None
        fence = current_task_execution_fence()
        if fence is not None:
            fence.mark_terminal(str(task.status))
        async with self._session_factory() as db_session:
            await assert_task_execution_fence(db_session)
            if (
                task.workflow_state
                and task.workflow_state.pending_pause_type is None
                and task.workflow_state.last_consumed_gate_id is not None
            ):
                # A terminal gate decision consumes paused->running->terminal in
                # one transaction; never expose an intermediate runnable task.
                await update_task_status(
                    db_session,
                    task.task_id,
                    TaskStatus.RUNNING,
                    expected_status="paused",
                    expected_attempt=task.attempt_number,
                    expected_pause_id=task.workflow_state.last_consumed_gate_id,
                )
            updated = await update_task_status(
                db_session,
                task.task_id,
                task.status,
                completed_at=task.completed_at,
                result_summary=task.result_summary,
                result_data=task.result_data,
                applied_completion_mode=task.applied_completion_mode,
                applied_completion_reason=task.applied_completion_reason,
                delivery_mode=task.delivery.mode,
                expected_attempt=task.attempt_number,
            )
            if not updated:
                await db_session.rollback()
                authoritative = await self._read_task_status(task.task_id)
                task.status = authoritative
                raise StepInterrupted(task.task_id)
            if task.workflow_state:
                await update_task_workflow_state(
                    db_session,
                    task.task_id,
                    task.workflow_state.model_dump(mode="json"),
                )
            await db_session.commit()

    async def _cleanup_step_sessions(self, task: TaskModel) -> None:
        """Mark all step sessions as completed/failed based on final task status.

        Called at the end of ``execute_workflow`` to prevent session
        resource leaks.  Sessions that are already completed are skipped.
        """

        completion_reason = (
            "step_approved" if task.status == TaskStatus.COMPLETED else f"task_{task.status}"
        )
        try:
            async with self._session_factory() as db_session:
                step_runs = await list_step_runs_for_task(db_session, task.task_id)
            session_ids = list(dict.fromkeys(sr.session_id for sr in step_runs if sr.session_id))
            shared = await action_sessions.shared_sessions(self._session_factory, session_ids)
            key = await action_sessions.action_session_key(self._session_factory, task)
            holds_key = (
                key is not None
                and await action_sessions.holder(self._session_factory, key) == task.task_id
            )
            # Only a completed task leaves its session open for the key's next
            # run: it cannot be cancelled or resumed in place any more (a failed
            # one can be retried with its step context).
            hand_over = holds_key and task.status == TaskStatus.COMPLETED

            # Consecutive deterministic steps share one session; complete it once.
            for session_id in session_ids:
                if session_id in shared and not holds_key:
                    # Used by an earlier attempt; another run may hold it now.
                    continue
                with contextlib.suppress(Exception):
                    if session_id in shared and hand_over:
                        await self._session_manager.mark_idle(session_id)
                    else:
                        await self._session_manager.mark_completed(
                            session_id,
                            completion_reason=completion_reason,
                        )
            if holds_key:
                # Released after the session is idle, so the next holder finds it so.
                assert key is not None
                await action_sessions.release(self._session_factory, key, task.task_id)
        except Exception:
            logger.warning(
                "workflow: failed to clean up step sessions",
                extra={"extra_data": {"task_id": task.task_id}},
            )

    @staticmethod
    def _session_needed_by_future_reuse(
        workflow: Workflow,
        state: WorkflowState,
        *,
        current_step_index: int,
        current_step_name: str,
        session_id: str,
    ) -> bool:
        """Return whether a later static step can continue this physical session."""

        for future_step in workflow.steps[current_step_index + 1 :]:
            reuse_source = (
                future_step.input.reuse_session_from if future_step.input is not None else None
            )
            if reuse_source is None:
                continue
            if reuse_source == current_step_name:
                return True
            raw_output = state.step_outputs.get(reuse_source)
            if isinstance(raw_output, dict) and raw_output.get("session_id") == session_id:
                return True
        return False

    @staticmethod
    def _session_needed_by_reuse_from_index(
        workflow: Workflow,
        state: WorkflowState,
        *,
        start_step_index: int,
        session_id: str,
    ) -> bool:
        for future_step in workflow.steps[start_step_index:]:
            reuse_source = (
                future_step.input.reuse_session_from if future_step.input is not None else None
            )
            if reuse_source is None:
                continue
            raw_output = state.step_outputs.get(reuse_source)
            if isinstance(raw_output, dict) and raw_output.get("session_id") == session_id:
                return True
        return False

    async def _read_task_status(self, task_id: str) -> TaskStatus:
        """Read the latest persisted task status."""
        from cognis.store.queries import get_task

        async with self._session_factory() as db_session:
            row = await get_task(db_session, task_id)
        if row is None:
            return TaskStatus.FAILED
        return TaskStatus(str(row.status))

    async def _task_trigger_context(self, task: TaskModel) -> dict[str, str] | None:
        """Read immutable scheduler trigger metadata for a workflow task."""

        precheck = _CURRENT_PRECHECK.get()
        if precheck is not None:
            # The fire is not linked to a task yet.
            return precheck.trigger_context
        if task.source_type != "scheduler":
            return None
        from cognis.store.schedule_fires import get_task_schedule_trigger_context

        async with self._session_factory() as db_session:
            return await get_task_schedule_trigger_context(db_session, task.task_id)

    async def _fork_source_events(
        self,
        source_name: str | None,
        target_session: Any,
        state: WorkflowState,
        *,
        copy_prefix: bool = True,
    ) -> bool:
        """Copy events from a source step's session into the target session.

        This implements the ``type="full"`` fork behaviour: the new step
        session starts with the source step's conversation as natural
        history.  Events are written to Intaris (durable) and seeded into
        the session cache (avoids a cold load on context assembly).

        Full input requires complete history. Copy failures stop execution
        instead of silently substituting the structured summary. Incomplete
        targets remain fenced by their durable history-copy boundary.
        """
        if source_name is None:
            return False

        raw_output = state.step_outputs.get(source_name, {})
        return await self._fork_session_events(
            source_cognis_session_id=raw_output.get("session_id"),
            source_intaris_session_id=raw_output.get("intaris_session_id"),
            target_session=target_session,
            source_label=source_name,
            copy_prefix=copy_prefix,
        )

    async def _fork_session_events(
        self,
        *,
        source_cognis_session_id: str | None,
        source_intaris_session_id: str | None,
        target_session: Any,
        source_label: str,
        copy_prefix: bool = True,
        event_filter: Callable[[Any], bool] | None = None,
        event_transform: Callable[[Any], Any | None] | None = None,
    ) -> bool:
        """Copy events from one session into another session."""
        kwargs: dict[str, Any] = {}
        if event_filter is not None:
            kwargs["event_filter"] = event_filter
        if event_transform is not None:
            kwargs["event_transform"] = event_transform
        from cognis.core.canonical_history import CanonicalHistoryUnavailable

        try:
            return await fork_session_events(
                providers=self._providers,
                session_cache=self._session_cache,
                session_factory=self._session_factory,
                source_cognis_session_id=source_cognis_session_id,
                source_intaris_session_id=source_intaris_session_id,
                target_session=target_session,
                source_label=source_label,
                snapshot_source="fork",
                snapshot_extras={"source_step": source_label},
                copy_prefix=copy_prefix,
                **kwargs,
            )
        except CanonicalHistoryUnavailable:
            await self._session_manager.mark_failed(
                target_session.session_id,
                result_summary="Required workflow context could not be copied",
            )
            raise

    async def _resolve_step_runtime(
        self,
        *,
        agent: AgentDefinition,
        user_email: str,
        executor_agent: AgentDefinition | None = None,
        access_context: RuntimeAccessContext | None = None,
        conversation_id: str | None = None,
        task_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        execution_fence: Any | None = None,
        only_tool: str | None = None,
    ) -> ResolvedStepRuntime:
        """Resolve the tool registry and executor connection for one step/turn.

        ``only_tool`` lets the planner narrow the runtime to the one tool a
        deterministic step calls; the planner decides whether it can.
        """
        if callable(self._step_runtime_factory):
            attempts: list[dict[str, Any]] = [
                *(
                    [
                        {
                            "agent": agent,
                            "user_email": user_email,
                            "executor_agent": executor_agent,
                            "access_context": access_context,
                            "conversation_id": conversation_id,
                            "task_id": task_id,
                            "cancel_event": cancel_event,
                            "execution_fence": execution_fence,
                            "only_tool": only_tool,
                        }
                    ]
                    if only_tool is not None
                    else []
                ),
                {
                    "agent": agent,
                    "user_email": user_email,
                    "executor_agent": executor_agent,
                    "access_context": access_context,
                    "conversation_id": conversation_id,
                    "task_id": task_id,
                    "cancel_event": cancel_event,
                    "execution_fence": execution_fence,
                },
                # Compat: factory without task_id
                {
                    "agent": agent,
                    "user_email": user_email,
                    "executor_agent": executor_agent,
                    "access_context": access_context,
                    "conversation_id": conversation_id,
                },
                # Compat: factory without conversation_id
                {
                    "agent": agent,
                    "user_email": user_email,
                    "executor_agent": executor_agent,
                    "access_context": access_context,
                },
                # Compat: factory without access_context
                {
                    "agent": agent,
                    "user_email": user_email,
                    "executor_agent": executor_agent,
                },
            ]
            last_exc: TypeError | None = None
            for kwargs in attempts:
                try:
                    return cast(
                        ResolvedStepRuntime,
                        await self._step_runtime_factory(**kwargs),
                    )
                except TypeError as exc:
                    msg = str(exc)
                    last_exc = exc
                    # Only retry if the error is about an unexpected kwarg.
                    if "unexpected keyword" not in msg and "got an unexpected" not in msg:
                        raise
            if last_exc is not None:
                raise last_exc

        raise RuntimeError("Step runtime factory unavailable; refusing shared executor fallback")

    def _executor_agent_for_step(
        self,
        primary_agent: AgentDefinition,
        step_agent: AgentDefinition,
    ) -> AgentDefinition:
        """Return the agent whose executor is eligible for this step."""

        if step_agent.is_system or step_agent.agent_type == "secondary":
            return primary_agent
        return step_agent

    async def _resolve_step_agents(
        self,
        task: TaskModel,
        step_def: StepDefinition,
    ) -> tuple[AgentDefinition | None, AgentDefinition | None]:
        """Resolve which agent runs a step.

        If the step has ``agent_override``, resolve that agent (checking
        the AgentRegistry for system agents first, then DB). Otherwise,
        resolve the task's primary agent.
        """
        from cognis.core.agent_registry import AgentRegistry
        from cognis.core.project_access import resolve_agent_use_grant

        registry = AgentRegistry(self._session_factory)
        primary_agent = await registry.get(task.agent_id, owner_email=task.created_by)
        if primary_agent is None or primary_agent.status != "active":
            return None, None
        if not primary_agent.is_system and primary_agent.owner_email != task.created_by:
            # Re-authorize on every step: shares and project memberships can be
            # revoked after a task or schedule was created.
            async with self._session_factory() as db_session:
                primary_grant = await resolve_agent_use_grant(
                    db_session,
                    agent_id=primary_agent.agent_id,
                    user_email=task.created_by,
                    project_id=task.project_id,
                )
            if primary_grant is None:
                logger.warning(
                    "task agent is no longer accessible to task owner",
                    extra={"extra_data": {"task_id": task.task_id, "agent_id": task.agent_id}},
                )
                return None, None

        if step_def.agent_override:
            override_agent = await registry.get(
                step_def.agent_override, owner_email=task.created_by
            )
            if override_agent is None or override_agent.status != "active":
                logger.warning(
                    "agent_override agent not found or inactive",
                    extra={
                        "extra_data": {
                            "agent_override": step_def.agent_override,
                            "task_id": task.task_id,
                            "step_name": step_def.name,
                        }
                    },
                )
                return None, None

            if not override_agent.is_system and override_agent.owner_email != task.created_by:
                async with self._session_factory() as db_session:
                    grant = await resolve_agent_use_grant(
                        db_session,
                        agent_id=override_agent.agent_id,
                        user_email=task.created_by,
                        project_id=task.project_id,
                    )
                if grant is None:
                    logger.warning(
                        "agent_override agent is not accessible to task owner",
                        extra={
                            "extra_data": {
                                "agent_override": step_def.agent_override,
                                "task_id": task.task_id,
                            }
                        },
                    )
                    return None, None

            if override_agent.agent_type == "secondary":
                is_bound = await registry.is_secondary_bound(
                    primary_agent.agent_id,
                    override_agent.agent_id,
                )
                if not is_bound:
                    logger.warning(
                        "agent_override secondary is not bound to primary agent",
                        extra={
                            "extra_data": {
                                "agent_override": step_def.agent_override,
                                "primary_agent_id": primary_agent.agent_id,
                                "task_id": task.task_id,
                            }
                        },
                    )
                    return None, None

            return primary_agent, override_agent

        # Default: use the task's primary agent
        return primary_agent, primary_agent

    async def _create_step_session(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        agent: AgentDefinition,
        agent_profile_id: str | None = None,
        session_policy: dict[str, Any] | None = None,
        deterministic_chain: bool = False,
        shared_action_session: bool = False,
    ) -> tuple[Any, Any]:
        """Create a conversation and session for a workflow step.

        A ``deterministic_chain`` session may serve the following deterministic
        tool steps too, so its intention names the task rather than one step.
        A ``shared_action_session`` serves the deterministic steps of later runs
        of the task's deliverable action key as well.

        Stage 36: copies the task-level ``active_executor_id`` pin (if any)
        into the new step conversation so all steps of a task run on the
        same executor unless the agent or user explicitly switches.
        """
        from cognis.models.session import ConversationContext

        workspace_root, working_directory = _resolve_task_execution_paths(task)
        context = ConversationContext(
            type="task",
            ref=task.task_id,
            platform_data={
                "workspace_root": workspace_root,
                "working_directory": working_directory,
                **({action_sessions.SHARED_SESSION_FLAG: True} if shared_action_session else {}),
            },
        )
        # Stage 36: read the task-level active executor pin so it carries
        # forward to this step's conversation.
        task_active_executor_id: str | None = None
        task_active_executor_assigned_at = None
        task_active_executor_expires_at = None
        task_active_executor_source = None
        task_active_executor_generation = 0
        try:
            async with self._session_factory() as db_session:
                from cognis.store.queries import get_task

                task_row = await get_task(db_session, task.task_id)
                if task_row is not None:
                    task_active_executor_id = getattr(task_row, "active_executor_id", None)
                    task_active_executor_assigned_at = getattr(
                        task_row, "active_executor_assigned_at", None
                    )
                    task_active_executor_expires_at = getattr(
                        task_row, "active_executor_expires_at", None
                    )
                    task_active_executor_source = getattr(task_row, "active_executor_source", None)
                    task_active_executor_generation = task_row.active_executor_generation
        except Exception:
            logger.debug(
                "stage36: failed to read task.active_executor_id",
                exc_info=True,
            )
        with scoped_runtime_context(
            workspace_root=workspace_root,
            effective_working_directory=working_directory,
            access_context=RuntimeAccessContext(
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_owner_email=agent.owner_email,
                agent_type=agent.agent_type,
                session_id=None,
                task_id=task.task_id,
                step_name=step_def.name,
                workflow_step=True,
                interaction_mode_override=task.interaction_mode_override,
                session_policy=session_policy or {},
            ),
        ):
            (
                conversation,
                session,
            ) = await self._session_manager.create_conversation_with_root_session(
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_profile_id=agent_profile_id,
                context=context,
                title=(
                    "Deliverable action runs"
                    if shared_action_session
                    else f"Task: {task.title} / Step: {step_def.name}"
                ),
                title_source="manual",
                intention=(
                    _SHARED_ACTION_SESSION_INTENTION
                    if shared_action_session
                    else f"Task: {task.title} — deterministic workflow steps from {step_def.name}"
                    if deterministic_chain
                    else f"Task: {task.title} — Step: {step_def.name} — "
                    f"{step_def.description or step_def.prompt[:100]}"
                ),
                initial_active_executor_id=task_active_executor_id,
                initial_active_executor_assigned_at=task_active_executor_assigned_at,
                initial_active_executor_expires_at=task_active_executor_expires_at,
                initial_active_executor_source=task_active_executor_source,
                initial_active_executor_generation=task_active_executor_generation,
                project_id=task.project_id,
            )
        return conversation, session

    async def _reuse_or_create_step_session(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        agent: AgentDefinition,
        agent_profile_id: str | None = None,
        session_policy: dict[str, Any] | None = None,
        require_same_conversation: bool = False,
        continue_deterministic: bool = False,
        wait_for_shared_session: bool = False,
    ) -> tuple[Any, Any, bool]:
        """Reuse the prior step session on retry, or create a new one.

        On retry, the spec requires continuing the same Intaris session
        so the agent keeps its prior work and sees evaluation feedback.
        With ``continue_deterministic`` a step without its own session first
        continues the session of the immediately preceding deterministic
        tool step of this task attempt, then the session of its deliverable
        action key. ``wait_for_shared_session`` defers the run while another run
        of the key holds it; otherwise the run uses a session of its own.
        """
        fence = current_task_execution_fence()
        recovery_batches = await fence.recovery_batches() if fence is not None else {}
        pending_recovery = any(batch.get("tool_calls") for batch in recovery_batches.values())
        try:
            async with self._session_factory() as db_session:
                prior_run = await get_latest_step_run_for_task_step(
                    db_session,
                    task.task_id,
                    step_def.name,
                    attempt_number=task.attempt_number,
                    current_revision_only=True,
                    eligible_statuses={
                        "approved",
                        "rejected",
                        "failed",
                        "running",
                        "paused",
                        "pending",
                    },
                )
            if prior_run is not None and prior_run.session_id is not None:
                # Recover session and conversation from the prior run
                from cognis.core.session import _to_conversation_model, _to_session_model
                from cognis.store.queries import get_conversation, get_session_row

                async with self._session_factory() as db_session:
                    session_row = await get_session_row(db_session, prior_run.session_id)
                    conv_row = (
                        await get_conversation(db_session, session_row.conversation_id)
                        if session_row is not None
                        else None
                    )
                    if session_row is not None and conv_row is not None:
                        dispatch_sessions = {
                            key.partition(":")[0]
                            for key, batch in recovery_batches.items()
                            if batch.get("tool_calls")
                            and key.partition(":")[2] == prior_run.step_run_id
                        }
                        if (
                            step_def.type == "run"
                            and getattr(prior_run, "status", None) != "approved"
                        ) or (
                            step_def.type != "run"
                            and getattr(conv_row, "active_session_id", None) in dispatch_sessions
                        ):
                            session_row = await self._rotated_step_session(
                                db_session, session_row, conv_row
                            )
                        if session_row.session_id != prior_run.session_id:
                            # Bind the run to the session it continued in before any
                            # recovery uses it. Its event boundary belonged to the
                            # predecessor; recovery rederives it from canonical history.
                            await assert_task_execution_fence(db_session)
                            if not await update_step_run(
                                db_session,
                                prior_run.step_run_id,
                                session_id=session_row.session_id,
                                intaris_session_id=session_row.intaris_session_id,
                                runtime_info={
                                    **(
                                        prior_run.runtime_info
                                        if isinstance(prior_run.runtime_info, dict)
                                        else {}
                                    ),
                                    "step_event_start_seq": None,
                                },
                            ):
                                raise StaleTaskExecutionOwner(task.task_id)
                            await db_session.commit()
                    session = _to_session_model(session_row) if session_row is not None else None
                    conversation = (
                        _to_conversation_model(conv_row) if conv_row is not None else None
                    )
                if session is not None and conversation is not None:
                    if self._is_reusable_step_session_status(session.status) or pending_recovery:
                        return conversation, session, True
                    with scoped_runtime_context(
                        access_context=RuntimeAccessContext(
                            user_email=task.created_by,
                            agent_id=agent.agent_id,
                            agent_owner_email=agent.owner_email,
                            agent_type=agent.agent_type,
                            session_id=None,
                            conversation_id=session.conversation_id,
                            task_id=task.task_id,
                            step_name=step_def.name,
                            step_run_id=prior_run.step_run_id,
                            workflow_step=True,
                            interaction_mode_override=task.interaction_mode_override,
                            session_policy=session_policy or {},
                        )
                    ):
                        resumed_session = await self._session_manager.create_root_session(
                            conversation_id=session.conversation_id,
                            user_email=task.created_by,
                            agent_id=agent.agent_id,
                            agent_profile_id=agent_profile_id,
                            previous_session_id=session.session_id,
                            intention=(
                                f"Task: {task.title} — Step: {step_def.name} — "
                                f"{step_def.description or step_def.prompt[:100]}"
                            ),
                        )
                    seeded_from_prior = await self._fork_session_events(
                        source_cognis_session_id=session.session_id,
                        source_intaris_session_id=(
                            session.intaris_session_id
                            if session.session_id != prior_run.session_id
                            else prior_run.intaris_session_id or session.intaris_session_id
                        ),
                        target_session=resumed_session,
                        source_label=f"{step_def.name}:resume",
                    )
                    if require_same_conversation and not seeded_from_prior:
                        raise RuntimeError(
                            f"Could not recover continued step session for {step_def.name!r}"
                        )
                    return conversation, resumed_session, seeded_from_prior
            if require_same_conversation:
                raise RuntimeError(
                    f"Continued step {step_def.name!r} has no recoverable prior conversation"
                )
        except StaleTaskExecutionOwner:
            raise
        except Exception:
            if require_same_conversation:
                raise
            logger.warning(
                "Could not reuse prior step session, creating new one",
                extra={
                    "extra_data": {
                        "task_id": task.task_id,
                        "step_name": step_def.name,
                    }
                },
                exc_info=True,
            )

        if continue_deterministic:
            continued = await self._previous_deterministic_session(
                task, agent, agent_profile_id=agent_profile_id
            )
            if continued is not None:
                return (*continued, True)
            shared = await self._shared_action_session(
                task,
                step_def,
                agent,
                agent_profile_id=agent_profile_id,
                session_policy=session_policy,
                wait=wait_for_shared_session,
            )
            if shared is not None:
                return (*shared, True)

        # Fallback — create a fresh session
        conversation, session = await self._create_step_session(
            task,
            step_def,
            agent,
            agent_profile_id=agent_profile_id,
            session_policy=session_policy,
            deterministic_chain=continue_deterministic,
        )
        return conversation, session, False

    @staticmethod
    async def _rotated_step_session(
        db_session: Any,
        step_session: Any,
        conversation: Any,
    ) -> Any:
        """Return the compaction successor a step continued in, or its recorded session.

        Compaction inside a step rotates its root session and advances the
        conversation's active session, but the StepRun keeps the session it
        started in until the next resume rebinds it. The active root is selected
        only when its compaction chain is not owned by another step.
        """
        from sqlalchemy import select

        from cognis.store.models import StepRun
        from cognis.store.queries import get_session_row

        active_id = getattr(conversation, "active_session_id", None)
        if not active_id or active_id == step_session.session_id:
            return step_session
        chain: list[Any] = []
        cursor = await get_session_row(db_session, active_id)
        while cursor is not None and cursor.session_id != step_session.session_id:
            if (
                len(chain) >= 64
                or cursor.parent_session_id is not None
                or cursor.conversation_id != step_session.conversation_id
                or cursor.user_email != step_session.user_email
                or cursor.agent_id != step_session.agent_id
            ):
                return step_session
            chain.append(cursor)
            cursor = (
                await get_session_row(db_session, cursor.previous_session_id)
                if cursor.previous_session_id
                else None
            )
        # Only compaction rotation links a step's sessions.
        if cursor is None or any(
            row.status != "completed" or row.completion_reason != "compacted"
            for row in [*chain[1:], cursor]
        ):
            return step_session
        # A successor that another StepRun owns is that run's session, not this one's.
        claimed = await db_session.scalar(
            select(StepRun.step_run_id)
            .where(StepRun.session_id.in_([row.session_id for row in chain]))
            .limit(1)
        )
        return step_session if claimed is not None else chain[0]

    async def _previous_deterministic_session(
        self,
        task: TaskModel,
        agent: AgentDefinition,
        *,
        agent_profile_id: str | None,
    ) -> tuple[Any, Any] | None:
        """Return the session of the preceding deterministic tool step, if continuable.

        Only the latest session-bearing step run of this attempt qualifies, so an
        intervening agent step always ends the chain. Sessions are reused only for
        the same owner, agent and profile within this task's own conversation.
        Each call keeps its own declaration and events, keyed by its call identity.
        """
        from cognis.core.session import _to_conversation_model, _to_session_model
        from cognis.store.queries import get_conversation, get_session_row

        async with self._session_factory() as db_session:
            previous = next(
                (
                    run
                    for run in reversed(await list_step_runs_for_task(db_session, task.task_id))
                    if run.attempt_number == task.attempt_number
                    and run.superseded_by_step_run_id is None
                    and run.session_id is not None
                ),
                None,
            )
            runtime_info = previous.runtime_info if previous is not None else None
            if (
                previous is None
                or previous.session_id is None
                or previous.step_type != "tool_call"
                or not isinstance(runtime_info, dict)
                or runtime_info.get("deterministic_step") is not True
                or runtime_info.get("reuse_session_from")
            ):
                return None
            session_row = await get_session_row(db_session, previous.session_id)
            conversation_row = (
                await get_conversation(db_session, session_row.conversation_id)
                if session_row is not None
                else None
            )
            if session_row is None or conversation_row is None:
                return None
            session = _to_session_model(session_row)
            conversation = _to_conversation_model(conversation_row)
        if (
            session.user_email != task.created_by
            or session.agent_id != agent.agent_id
            or session.agent_profile_id != agent_profile_id
            or session.parent_session_id is not None
            or conversation.context.type != "task"
            or (
                # The task's own session, or its action key's session it holds
                # for this whole attempt (released only at the terminal state).
                conversation.context.ref != task.task_id
                and conversation.context.platform_data.get(action_sessions.SHARED_SESSION_FLAG)
                is not True
            )
            or not self._is_reusable_step_session_status(session.status)
        ):
            return None
        if session.status == "idle":
            if not await self._session_manager.mark_active(session.session_id):
                return None
            session.status = "active"
        return conversation, session

    async def _shared_action_session(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        agent: AgentDefinition,
        *,
        agent_profile_id: str | None,
        session_policy: dict[str, Any] | None,
        wait: bool,
    ) -> tuple[Any, Any] | None:
        """Hold the run's deliverable action key and return the key's session.

        Returns None for tasks without a key, or when another live run holds the
        key and ``wait`` is False. Raises ``_SharedActionSessionBusy`` to defer
        the run while it waits. The key's latest session is continued only when
        every other task that used it completed; otherwise the run
        starts a fresh conversation. The session is reused only for the same
        owner, agent, profile and project; it rotates to a successor in the same
        conversation after an idle gap or a bounded number of step runs.
        """
        key = await action_sessions.action_session_key(self._session_factory, task)
        if key is None:
            return None
        hold = await action_sessions.acquire(self._session_factory, key, task.task_id)
        if hold == "busy":
            if wait:
                raise _SharedActionSessionBusy(task.task_id)
            return None
        shared = await action_sessions.latest_shared_session(self._session_factory, key)
        if shared is not None and shared.continuable_by(task.task_id):
            continued = await self._continue_shared_session(
                shared.conversation,
                shared.session,
                task,
                agent,
                agent_profile_id=agent_profile_id,
                session_policy=session_policy or {},
                rotate=action_sessions.needs_rotation(shared),
                intention=_SHARED_ACTION_SESSION_INTENTION,
                runtime_task_id=task.task_id,
                step_name=step_def.name,
            )
            if continued is not None:
                return continued
        return await self._create_step_session(
            task,
            step_def,
            agent,
            agent_profile_id=agent_profile_id,
            session_policy=session_policy,
            deterministic_chain=True,
            shared_action_session=True,
        )

    async def _continue_shared_session(
        self,
        conversation: Any,
        session: Any,
        task: TaskModel,
        agent: AgentDefinition,
        *,
        agent_profile_id: str | None,
        session_policy: dict[str, Any],
        rotate: bool,
        intention: str,
        runtime_task_id: str | None,
        step_name: str | None,
    ) -> tuple[Any, Any] | None:
        """Continue the latest root session of a shared hidden conversation, or rotate it.

        Deterministic runs that share a session across tasks (deliverable action
        keys, schedule prechecks) keep one hidden task-type conversation per
        owning resource. Its latest root session is continued for the same
        owner, agent, profile and project unless ``rotate``; otherwise it is
        completed and a successor root session starts in the same conversation.
        None means the conversation cannot be continued, so the caller starts a
        fresh one. Finding the session, deciding when to rotate and serializing
        its users stay with the caller (action hold, schedule fire lease).
        """
        if not (
            session.user_email == task.created_by
            and session.agent_id == agent.agent_id
            and session.agent_profile_id == agent_profile_id
            and session.parent_session_id is None
            and conversation.context.type == "task"
            and conversation.project_id == task.project_id
        ):
            return None
        reusable = self._is_reusable_step_session_status(session.status)
        if reusable and not rotate:
            if session.status != "idle" or await self._session_manager.mark_active(
                session.session_id
            ):
                session.status = "active"
                return conversation, session
            # The session left the idle state meanwhile; its new owner settles
            # it, and this run continues in a successor.
        elif reusable:
            await self._session_manager.mark_completed(
                session.session_id, completion_reason="rotated"
            )
        with scoped_runtime_context(
            access_context=RuntimeAccessContext(
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_owner_email=agent.owner_email,
                agent_type=agent.agent_type,
                session_id=None,
                conversation_id=conversation.conversation_id,
                task_id=runtime_task_id,
                step_name=step_name,
                workflow_step=True,
                interaction_mode_override=task.interaction_mode_override,
                session_policy=session_policy,
            )
        ):
            successor = await self._session_manager.create_root_session(
                conversation_id=conversation.conversation_id,
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_profile_id=agent_profile_id,
                previous_session_id=session.session_id,
                intention=intention,
            )
        return conversation, successor

    async def _current_input_source_runs(
        self,
        task: TaskModel,
        source_names: list[str],
    ) -> dict[str, Any]:
        """Return current approved source rows for this task attempt."""

        rows: dict[str, Any] = {}
        async with self._session_factory() as db_session:
            for source_name in source_names:
                row = await get_latest_approved_step_run_for_task_step(
                    db_session,
                    task.task_id,
                    source_name,
                    attempt_number=task.attempt_number,
                )
                if row is not None:
                    rows[source_name] = row
        return rows

    def _session_last_event_seq(self, session_id: str) -> int:
        if self._session_cache is None:
            return 0
        entry = self._session_cache.get_entry(session_id)
        return int(getattr(entry, "last_event_seq", 0) or 0)

    def _step_prompt_boundary_recorded(self, session_id: str, step_run_id: str) -> bool:
        if self._session_cache is None:
            return False
        entry = self._session_cache.get_entry(session_id)
        if entry is None:
            return False
        return any(
            event.type == "user_message"
            and isinstance(event.data, dict)
            and event.data.get("turn_id") == step_run_id
            for event in entry.events
        )

    async def _resumed_step_started(self, session: Any, step_run_id: str) -> bool:
        """Return whether a resumed step copy holds the instruction or any work.

        A prior run that failed before its first model request (for example
        while its executor was offline) leaves only prefix and notice events.
        """
        history = await read_complete_history(
            self._providers.guardrails, session.intaris_session_id or session.session_id
        )
        return any(
            (event["type"] == "user_message" and event["data"].get("turn_id") == step_run_id)
            or event["type"] in {"assistant_message", "tool_call", "tool_result"}
            for event in history.events
        )

    async def _runtime_deferred_instruction_seq(
        self, session: Any, step_run_id: str, start_seq: Any
    ) -> int | None:
        """Return the durable admitted instruction seq, or None for bootstrap-only history."""
        history = await read_complete_history(
            self._providers.guardrails, session.intaris_session_id or session.session_id
        )
        bounded = type(start_seq) is int
        if max((event["seq"] for event in history.events), default=0) != history.last_seq or (
            bounded and not 1 <= start_seq <= history.last_seq + 1
        ):
            raise CanonicalHistoryUnavailable("Deferred step history boundary is unavailable")
        admitted_seq: int | None = next(
            (
                event["seq"]
                for event in history.events
                if event["type"] == "user_message" and event["data"].get("turn_id") == step_run_id
            ),
            None,
        )
        if admitted_seq is not None:
            return admitted_seq
        # Only unadmitted history needs the boundary to tell bootstrap from lost work.
        if not bounded:
            raise CanonicalHistoryUnavailable("Deferred step history boundary is unavailable")

        # A cold cache puts the boundary before events that precede admission:
        # bootstrap, the session lifecycle Intaris records itself, and the skill
        # state this turn queues before its instruction (flushed when admission
        # fails). Any execution/compaction evidence requires the original admission.
        prefix_sources = set(PREFIX_SOURCE_ORDER) - {"compaction_summary"}
        prefix_refs: list[dict[str, Any]] = []
        for event in history.events:
            data = event["data"]
            bootstrap_message = (
                event["type"] in PREFIX_EVENT_TYPES
                and data.get("source") in prefix_sources
                and data.get("turn_id") is None
            )
            if bootstrap_message:
                prefix_refs.append(
                    {
                        "role": data.get("role"),
                        "source": data["source"],
                        "seq": event["seq"],
                    }
                )
            if event["seq"] < start_seq or bootstrap_message:
                continue
            if (
                event["type"] == "context_snapshot"
                and data.get("source") == "bootstrap"
                and data.get("entries") == prefix_refs
            ):
                continue
            if event["type"] == "lifecycle" and (
                (
                    data.get("event") in {"session_created", "session_status_changed"}
                    and data.get("turn_id") is None
                )
                or (
                    data.get("event") == "loaded_skill_snapshot"
                    and data.get("turn_id") == step_run_id
                )
            ):
                continue
            raise CanonicalHistoryUnavailable("Current user instruction is missing from history")
        return None

    async def _refresh_reused_session_authoritatively(
        self,
        session: Any,
        step_name: str,
    ) -> Any:
        entry = await self._session_cache.refresh(session)
        if entry is None:
            raise RuntimeError(
                f"Cannot establish an evidence boundary for reused step {step_name!r}"
            )
        durable_session_id = session.intaris_session_id or session.session_id
        probe = await self._providers.guardrails.read_events(
            session_id=durable_session_id,
            after_seq=entry.last_event_seq,
            allow_missing_stream=False,
        )
        durable_events = [
            event for event in list(getattr(probe, "events", []) or []) if isinstance(event, dict)
        ]
        if durable_events:
            entry = await self._session_cache.refresh(session)
            max_seq = max(int(event.get("seq", 0) or 0) for event in durable_events)
            if entry.last_event_seq < max_seq:
                raise RuntimeError(
                    f"Cannot establish an authoritative evidence boundary "
                    f"for reused step {step_name!r}"
                )
        return entry

    async def _reuse_source_step_session(
        self,
        task: TaskModel,
        step_def: StepDefinition,
        agent: AgentDefinition,
        *,
        source_name: str,
        agent_profile_id: str | None,
        session_policy: dict[str, Any] | None,
    ) -> tuple[Any, Any, Any, dict[str, Any]]:
        """Continue an approved source step session without creating a new conversation."""

        from cognis.core.session import _to_conversation_model, _to_session_model
        from cognis.store.queries import get_conversation, get_session_row

        async with self._session_factory() as db_session:
            source_run = await get_latest_approved_step_run_for_task_step(
                db_session,
                task.task_id,
                source_name,
                attempt_number=task.attempt_number,
            )
            if source_run is None:
                raise RuntimeError(
                    f"No current approved StepRun is available for reuse source {source_name!r}"
                )
            if source_run.agent_id != agent.agent_id:
                raise RuntimeError(
                    f"Cannot reuse step {source_name!r}: resolved agent differs from "
                    f"target step {step_def.name!r}"
                )
            if source_run.agent_profile_id != agent_profile_id:
                raise RuntimeError(
                    f"Cannot reuse step {source_name!r}: resolved runtime profile differs from "
                    f"target step {step_def.name!r}"
                )

            source_session_row = (
                await get_session_row(db_session, source_run.session_id)
                if source_run.session_id
                else None
            )
            conversation_id = source_run.conversation_id or getattr(
                source_session_row, "conversation_id", None
            )
            if not conversation_id:
                raise RuntimeError(f"Reuse source {source_name!r} has no recoverable conversation")
            conversation_row = await get_conversation(db_session, conversation_id)
            if conversation_row is None:
                raise RuntimeError(f"Reuse source {source_name!r} conversation no longer exists")

            active_session_row = None
            active_session_id = getattr(conversation_row, "active_session_id", None)
            if active_session_id:
                active_session_row = await get_session_row(db_session, active_session_id)
            candidate = active_session_row or source_session_row
            if candidate is not None and self._is_reusable_step_session_status(candidate.status):
                reason = (
                    "conversation_active_session"
                    if candidate.session_id != source_run.session_id
                    else "reattached"
                )
                return (
                    _to_conversation_model(conversation_row),
                    _to_session_model(candidate),
                    source_run,
                    {
                        "reason": reason,
                        "source_session_id": source_run.session_id,
                        "selected_session_id": candidate.session_id,
                    },
                )

        seed_row = candidate or source_session_row
        with scoped_runtime_context(
            access_context=RuntimeAccessContext(
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_owner_email=agent.owner_email,
                agent_type=agent.agent_type,
                session_id=None,
                conversation_id=conversation_id,
                task_id=task.task_id,
                step_name=step_def.name,
                step_run_id=source_run.step_run_id,
                workflow_step=True,
                interaction_mode_override=task.interaction_mode_override,
                session_policy=session_policy or {},
            )
        ):
            resumed_session = await self._session_manager.create_root_session(
                conversation_id=conversation_id,
                user_email=task.created_by,
                agent_id=agent.agent_id,
                agent_profile_id=agent_profile_id,
                intention=(
                    f"Task: {task.title} — Step: {step_def.name} — "
                    f"{step_def.description or step_def.prompt[:100]}"
                ),
            )
        seeded = await self._fork_session_events(
            source_cognis_session_id=getattr(seed_row, "session_id", None) or source_run.session_id,
            source_intaris_session_id=getattr(seed_row, "intaris_session_id", None)
            or source_run.intaris_session_id,
            target_session=resumed_session,
            source_label=f"{source_name}:reuse_recovery",
            event_filter=lambda event: event.type not in {"assistant_thinking", "reasoning"},
            event_transform=self._sanitize_reuse_recovery_event,
        )
        if not seeded:
            raise RuntimeError(
                f"Could not recover reusable context for source step {source_name!r}"
            )
        return (
            _to_conversation_model(conversation_row),
            resumed_session,
            source_run,
            {
                "reason": "rotated_uncontinuable_session",
                "source_session_id": getattr(seed_row, "session_id", None) or source_run.session_id,
                "selected_session_id": resumed_session.session_id,
            },
        )

    @staticmethod
    def _sanitize_reuse_recovery_event(event: Any) -> Any | None:
        """Remove provider-private continuation state from copied history."""

        if event.type in {"assistant_thinking", "reasoning"}:
            return None
        data = dict(event.data or {})
        for key in (
            "responses_output_items",
            "anthropic_native_envelope",
            "provider_thinking_blocks",
            "thinking_blocks",
            "reasoning_content",
            "reasoning",
        ):
            data.pop(key, None)
        return replace(event, data=data)

    @staticmethod
    def _todos_for_evaluation_retry(
        state: WorkflowState,
        persisted_todos: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return active todos for a feedback-driven retry attempt.

        A rejected attempt may have completed all todos before calling
        step_complete. Reusing that terminal list would put the retry straight
        back into finalization-only mode, preventing the revision from doing
        normal work. Preserve the previous todo history on the rejected step
        run, but reopen the active retry with one pending revision todo.
        """

        terminal_statuses = {"completed", "cancelled", "done"}
        if not persisted_todos or not all(
            str(todo.get("status") or "pending") in terminal_statuses for todo in persisted_todos
        ):
            return persisted_todos

        if state.last_retry_reason == "routed_revision":
            content = "Revise this step based on the routed independent review."
            feedback = (state.last_revision_context or "").strip()
        else:
            content = "Revise the step output based on evaluator feedback."
            feedback = (state.last_evaluation_feedback or "").strip()
        if feedback:
            content = f"{content} Feedback: {feedback}"
        return [{"content": content, "status": "pending"}]

    async def _has_prior_step_session(
        self,
        task: TaskModel,
        step_def: StepDefinition,
    ) -> bool:
        """Return whether the latest prior step run exists."""

        async with self._session_factory() as db_session:
            prior_run = await get_latest_step_run_for_task_step(
                db_session,
                task.task_id,
                step_def.name,
                attempt_number=task.attempt_number,
                current_revision_only=True,
                eligible_statuses={"approved", "rejected", "failed", "running", "paused"},
            )
            return prior_run is not None and prior_run.session_id is not None

    def _is_reusable_step_session_status(self, status: str | None) -> bool:
        """Return whether a step session can be safely reused."""

        return status in {"active", "idle"}

    def _resolve_completion(
        self, step_def: StepDefinition, workflow: Workflow
    ) -> CompletionConfig | None:
        """Resolve completion config with workflow defaults."""
        if step_def.completion is not None:
            return step_def.completion
        if workflow.defaults.evaluate:
            return CompletionConfig(
                evaluate=workflow.defaults.evaluate,
                max_attempts=workflow.defaults.max_attempts,
                on_exhausted=workflow.defaults.on_exhausted,
            )
        return None

    @staticmethod
    def _missing_required_deliverable(
        step_def: StepDefinition,
        output: StepOutput | None,
    ) -> bool:
        """Return whether a finished run step violated its artifact contract."""

        return bool(
            output is not None and step_def.require_deliverable and not output.deliverable_id
        )

    def _get_on_exhausted(self, step_def: StepDefinition, workflow: Workflow) -> str:
        """Get the on_exhausted action for a step."""
        if step_def.completion and step_def.completion.on_exhausted:
            return step_def.completion.on_exhausted
        return workflow.defaults.on_exhausted

    def _find_step_index(self, workflow: Workflow, step_name: str) -> int | None:
        """Find a step's index by name."""
        for i, step in enumerate(workflow.steps):
            if step.name == step_name:
                return i
        return None

    def _build_result_summary(self, state: WorkflowState, workflow: Workflow) -> str:
        """Build a result summary from the last step's output."""
        if not workflow.steps:
            return ""
        last_step = workflow.steps[-1]
        raw_output = state.step_outputs.get(last_step.name)
        if raw_output and isinstance(raw_output, dict):
            return str(raw_output.get("summary", ""))
        return ""

    def _build_failure_result_summary(self, state: WorkflowState, workflow: Workflow) -> str:
        """Build the most specific available summary for a failed workflow."""

        if state.last_retry_reason == "execution_failed" and state.last_evaluation_feedback:
            return state.last_evaluation_feedback
        if workflow.steps:
            current_index = min(max(state.current_step_index, 0), len(workflow.steps) - 1)
            current_step = workflow.steps[current_index]
            raw_output = state.step_outputs.get(current_step.name)
            if raw_output and isinstance(raw_output, dict):
                summary = str(raw_output.get("summary", "")).strip()
                if summary:
                    return summary
                error = str(raw_output.get("error", "")).strip()
                if error:
                    return error

        return self._build_result_summary(state, workflow)

    def _build_task_delivery_fallback(self, task: TaskModel) -> str:
        """Build a bounded channel fallback that identifies the task and status."""
        from cognis.core.task_outcomes import format_task_outcome

        return format_task_outcome(task, channel=True)

    @staticmethod
    def _truncate_channel_fallback_field(value: str, *, max_length: int) -> str:
        """Normalize and bound text embedded into channel fallback messages."""

        normalized = re.sub(r"\s+", " ", value).strip()
        if len(normalized) <= max_length:
            return normalized
        return normalized[: max_length - 1].rstrip() + "…"

    def _channel_safe_deliverable_content(self, content: str, format_name: str) -> str:
        """Render deliverable content into a channel-safe text form."""

        if format_name != "html":
            return content
        stripped = re.sub(r"<[^>]+>", " ", content)
        normalized = re.sub(r"\n{3,}", "\n\n", stripped)
        normalized = re.sub(r"[ \t]{2,}", " ", normalized)
        return html.unescape(normalized).strip()

    async def _build_result_data(
        self,
        task: TaskModel,
        state: WorkflowState,
        workflow: Workflow,
    ) -> dict[str, Any] | None:
        result: dict[str, Any] = task_input_result_data(task.result_data)
        if task.status == TaskStatus.COMPLETED:
            final_deliverable = await self._resolve_final_deliverable(task, state, workflow)
            if final_deliverable is not None and final_deliverable.content.strip():
                channel_content = self._channel_safe_deliverable_content(
                    final_deliverable.content,
                    str(final_deliverable.format),
                )
                summary = self._truncate_channel_fallback_field(channel_content, max_length=2000)
                result["final_deliverable_id"] = final_deliverable.deliverable_id
                result["final_content"] = summary
                result["final_content_summary"] = summary
                result["final_format"] = final_deliverable.format
                if final_deliverable.title:
                    result["final_title"] = final_deliverable.title
            else:
                last_output = self._last_step_output(state)
                if last_output is not None and last_output.content.strip():
                    summary = self._truncate_channel_fallback_field(
                        last_output.content,
                        max_length=2000,
                    )
                    result["final_content"] = summary
                    result["final_content_summary"] = summary
                    result["final_format"] = "markdown"
                    result["final_channel_content"] = self._channel_safe_deliverable_content(
                        last_output.content,
                        "markdown",
                    )

        attachment_source: StepOutput | None = None
        if task.status == TaskStatus.COMPLETED and "final_deliverable_id" in result:
            final_deliverable_id = str(result["final_deliverable_id"])
            for raw in reversed(list(state.step_outputs.values())):
                if not isinstance(raw, dict):
                    continue
                if raw.get("deliverable_id") != final_deliverable_id:
                    continue
                try:
                    attachment_source = StepOutput.model_validate(raw)
                except Exception:
                    continue
                break
        if attachment_source is None:
            attachment_source = self._last_step_output(state)
        attachments = list(attachment_source.attachments) if attachment_source is not None else []
        if not attachments:
            return result or None
        deduped: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in attachments:
            artifact_id = str(item.get("artifact_id") or "")
            url = str(item.get("url") or "")
            key = (artifact_id, url)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        if deduped:
            result["attachments"] = deduped
        return result or None

    async def _resolve_final_deliverable(
        self,
        task: TaskModel,
        state: WorkflowState,
        workflow: Workflow,
    ) -> Deliverable | None:
        """Return the final approved deliverable for a workflow, if any.

        A run with an optional deliverable that wrote one in this attempt owns
        the result; without one it does not hide an earlier required producer.
        """

        for step in reversed(workflow.steps):
            if step.type != "run":
                continue
            raw_output = state.step_outputs.get(step.name)
            step_executed = isinstance(raw_output, dict)
            deliverable_id = (
                raw_output.get("deliverable_id") if isinstance(raw_output, dict) else None
            )
            if isinstance(deliverable_id, str) and deliverable_id:
                async with self._session_factory() as db_session:
                    row = await get_deliverable(db_session, deliverable_id)
                    step_run = (
                        await get_step_run(db_session, row.step_run_id)
                        if row is not None and row.step_run_id is not None
                        else None
                    )
                if (
                    row is not None
                    and step_run is not None
                    and step_run.task_id == task.task_id
                    and step_run.attempt_number == task.attempt_number
                    and row.attempt_number == task.attempt_number
                    and row.status
                    in {
                        DeliverableStatus.APPROVED,
                        DeliverableStatus.DELIVERED,
                    }
                ):
                    artifact_store = getattr(self._agent_loop, "artifact_store", None)
                    if artifact_store is not None:
                        await hydrate_deliverable_payload(row, artifact_store)
                    return Deliverable.model_validate(
                        {
                            "deliverable_id": row.deliverable_id,
                            "step_run_id": row.step_run_id,
                            "version": row.version,
                            "content": row.content,
                            "format": row.format,
                            "title": row.title,
                            "target": row.target,
                            "outputs": row.outputs or {},
                            "status": row.status,
                            "evaluator_feedback": row.evaluator_feedback,
                            "created_at": row.created_at,
                            "updated_at": row.updated_at,
                        }
                    )
            if not step.require_deliverable:
                continue

            async with self._session_factory() as db_session:
                prior_run = await get_latest_step_run_for_task_step(
                    db_session,
                    task.task_id,
                    step.name,
                    attempt_number=task.attempt_number,
                    current_revision_only=True,
                    eligible_statuses={"approved"},
                )
                if prior_run is None:
                    if step_executed:
                        return None
                    continue
                row = await get_latest_approved_deliverable_for_step_run(
                    db_session, prior_run.step_run_id
                )
            if row is not None:
                artifact_store = getattr(self._agent_loop, "artifact_store", None)
                if artifact_store is not None:
                    await hydrate_deliverable_payload(row, artifact_store)
                return Deliverable.model_validate(
                    {
                        "deliverable_id": row.deliverable_id,
                        "step_run_id": row.step_run_id,
                        "version": row.version,
                        "content": row.content,
                        "format": row.format,
                        "title": row.title,
                        "target": row.target,
                        "outputs": row.outputs or {},
                        "status": row.status,
                        "evaluator_feedback": row.evaluator_feedback,
                        "created_at": row.created_at,
                        "updated_at": row.updated_at,
                    }
                )
            if step_executed:
                # Do not hide a missing final artifact by promoting an earlier
                # planning deliverable. A skipped conditional step has no
                # output and can still fall through to the prior delivering
                # step that actually ran.
                return None
        return None

    def _last_step_output(self, state: WorkflowState) -> StepOutput | None:
        for raw in reversed(list(state.step_outputs.values())):
            if not isinstance(raw, dict):
                continue
            try:
                return StepOutput.model_validate(raw)
            except Exception:
                continue
        return None

    def _deterministic_completion_delivery_override(
        self,
        state: WorkflowState,
    ) -> str | None:
        last_output = self._last_step_output(state)
        if last_output is None or last_output.metadata.get("step_type") != "complete":
            return None
        override = last_output.metadata.get("delivery_mode_override")
        if override in {
            "same_conversation",
            "preferred_channel",
            "latest_active_for_agent",
            "specific_conversation",
            "silent",
        }:
            return str(override)
        return None

    def _resolve_applied_completion(
        self, task: TaskModel, state: WorkflowState
    ) -> tuple[str, str | None]:
        policy = task.completion_delivery or CompletionDeliveryPolicy()
        if (
            policy.on_finish_instructions
            and policy.mode_for_outcome(succeeded=task.status == TaskStatus.COMPLETED) == "default"
        ):
            return "default", None
        last_output = self._last_step_output(state)
        final_notification = last_output.notification if last_output is not None else None
        if (
            task.status == TaskStatus.COMPLETED
            and final_notification is not None
            and final_notification.mode == "silent"
        ):
            return "silent", final_notification.reason
        if (
            task.status == TaskStatus.COMPLETED
            and final_notification is not None
            and final_notification.mode == "direct"
        ):
            return "direct", final_notification.reason

        if (
            task.status == TaskStatus.COMPLETED
            and policy.allow_silent_completion
            and final_notification is None
        ):
            return (
                "silent",
                "Auto-silent completion: allow_silent_completion=true and no explicit notification override was requested.",
            )

        return policy.mode_for_outcome(succeeded=task.status == TaskStatus.COMPLETED), None


def _build_exhaustion_gate(step_def: StepDefinition, last_error: str | None = None) -> Any:
    """Build a gate config for exhausted step attempts.

    Includes the last error/evaluation feedback so the user knows what
    went wrong.  Offers "Retry step" — the user can cancel the task
    from the task board if they don't want to retry.
    """
    from cognis.models.workflow import GateConfig, GateOption

    max_attempts = step_def.completion.max_attempts if step_def.completion else 3
    message = f"Step '{step_def.name}' has exhausted its retry limit ({max_attempts} attempts)."
    if last_error:
        message += f"\n\nLast failure: {last_error[:500]}"
    message += "\n\nYou can retry or cancel the task from the task board."

    return GateConfig(
        message=message,
        input=[],
        options=[
            GateOption(label="Retry step", action=f"revise({step_def.name})"),
            GateOption(label="Continue anyway", action="continue"),
            GateOption(label="Cancel task", action="cancel"),
        ],
    )


def _build_outcome_gate(step_def: StepDefinition, outcome_reason: str | None = None) -> Any:
    """Build a gate config for an approved step that reported a failed outcome."""

    from cognis.models.workflow import GateConfig, GateOption

    message = f"Step '{step_def.name}' completed but reported a failed outcome."
    if outcome_reason:
        message += f"\n\nReason: {outcome_reason[:500]}"
    message += "\n\nYou can retry the step or continue anyway."

    return GateConfig(
        message=message,
        input=[],
        options=[
            GateOption(label="Retry step", action=f"revise({step_def.name})"),
            GateOption(label="Continue", action="continue"),
            GateOption(label="Cancel", action="cancel"),
        ],
    )


def reset_steps_for_reentry(
    state: WorkflowState,
    workflow: Workflow,
    *,
    target_index: int,
    source_index: int,
) -> None:
    """Prepare steps ``target_index..source_index`` to run again after a backward jump.

    Their outputs and routing skips are dropped, and each deterministic step
    moves to a new generation, so its next run gets a new step run and call
    identity instead of reusing a settled result or branch from before the jump.
    """

    for index in range(target_index, source_index + 1):
        name = workflow.steps[index].name
        state.routing_skips.pop(name, None)
        state.step_outputs.pop(name, None)
        generation_key = f"deterministic_generation:{name}"
        state.loop_iterations[generation_key] = state.loop_iterations.get(generation_key, 0) + 1


def _parse_revise_action(action: str) -> str | None:
    """Parse a revise action and return the target step name.

    Handles both 'revise(step_name)' and 'revise:step_name' formats.
    Returns None if the action is not a revise action.
    """
    if action.startswith("revise(") and action.endswith(")"):
        return action[7:-1]
    if action.startswith("revise:"):
        return action[7:]
    return None
