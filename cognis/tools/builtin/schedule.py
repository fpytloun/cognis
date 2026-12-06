"""Built-in schedule management tool definitions and handlers.

These tools are controller-intercepted — they never reach the executor.
The agent can create, inspect, list, update, delete, and trigger schedules.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from cognis import json_codec as json
from cognis.api.serializers import agent_to_response
from cognis.core.agent_profiles import normalize_agent_profile_id, resolve_agent_profile
from cognis.core.schedule_management import (
    next_fire_for_update,
    timing_changed,
    validated_trigger_lineages,
)
from cognis.core.workflow_registry import SYSTEM_WORKFLOWS
from cognis.core.workflow_step_scope import AGENT_COMPOSED, OWNER_DELEGATED
from cognis.logging import get_logger
from cognis.models.agent import AgentDefinition
from cognis.models.schedule import (
    ScheduleModel,
    describe_schedule,
)
from cognis.models.tool import (
    NativeToolOperation,
    ToolDefinition,
    ToolDynamicOption,
    ToolMutationKind,
    ToolResult,
    ToolSource,
    ToolValueSemantics,
)
from cognis.models.workflow import CompletionDeliveryPolicy, CompletionModeFamily, SessionPolicy
from cognis.store.document_locks import ContentUnavailableError
from cognis.store.queries import (
    count_active_tasks_for_schedule,
    create_schedule,
    delete_schedule,
    get_conversation,
    get_schedule,
    list_schedules,
    list_workflows,
    update_schedule,
)
from cognis.tools.argument_normalization import strip_empty_optional_values

logger = get_logger(__name__)

_SOURCE = ToolSource(type="builtin")

_DESCRIPTION = (
    "Create, inspect, list, update, delete, and trigger scheduled tasks. "
    "Schedules are task factories that create tasks on a cron expression, "
    "fixed interval, or one-shot basis. Use this to set up recurring "
    "tasks, reminders, heartbeat checks, and timed automations. Use update "
    "as a patch: omitted fields are preserved. Use get/status before editing "
    "an existing schedule so task instructions are not lost. Call describe_tool "
    "before unfamiliar or complex mutations."
)

_BASE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "list",
                "get",
                "create",
                "update",
                "delete",
                "trigger",
                "status",
            ],
            "description": (
                "The operation to perform. Use describe_tool for full operation semantics "
                "and live option-provider metadata."
            ),
        },
        "schedule_id": {
            "type": "string",
            "description": "Schedule ID (required for update, delete, trigger, status).",
        },
        "name": {
            "type": "string",
            "description": "Human-readable name for the schedule.",
        },
        "description": {
            "type": "string",
            "description": "Description of what this schedule does.",
        },
        "schedule_type": {
            "type": "string",
            "enum": ["cron", "interval", "one_shot", "trigger"],
            "description": (
                "Type of schedule trigger. Default: cron. 'trigger' fires only on "
                "trigger_lineages changes and precheck wake times."
            ),
        },
        "cron_expr": {
            "type": "string",
            "description": (
                "Cron expression (5 fields: minute hour day month weekday). "
                "Examples: '0 9 * * 1-5' (weekdays at 9am), "
                "'*/30 * * * *' (every 30 min), '0 8 * * *' (daily at 8am)."
            ),
        },
        "interval_seconds": {
            "type": "integer",
            "minimum": 10,
            "description": "Interval in seconds (minimum 10). For interval type.",
        },
        "one_shot_at": {
            "type": "string",
            "description": "ISO-8601 timestamp for one-shot execution.",
        },
        "timezone": {
            "type": "string",
            "description": "IANA timezone for cron evaluation. Default: UTC.",
        },
        "agent_id": {
            "type": "string",
            "description": "Agent to run the task. Defaults to current agent.",
        },
        "agent_profile_id": {
            "type": ["string", "null"],
            "description": (
                "Optional runtime profile for the selected schedule agent. Omit or pass null "
                "to use that agent's default profile."
            ),
        },
        "workflow_id": {
            "type": "string",
            "description": "Workflow to use for the task (optional).",
        },
        "project_id": {
            "type": ["string", "null"],
            "minLength": 1,
            "description": "Project for create or list filtering. On update, omitted preserves it; "
            "null removes assignment. Use an exact known project ID; never guess.",
        },
        "task_title": {
            "type": "string",
            "description": "Title for tasks created by this schedule.",
        },
        "task_description": {
            "type": "string",
            "description": "Description/prompt for tasks created by this schedule.",
        },
        "task_priority": {
            "type": "integer",
            "description": "Priority for created tasks (0=normal, higher=more urgent).",
        },
        "enabled": {
            "type": "boolean",
            "description": "Whether the schedule is active.",
        },
        "delivery_mode": {
            "type": "string",
            "enum": [
                "preferred_channel",
                "latest_active_for_agent",
                "specific_conversation",
                "in_app_notifications",
            ],
            "description": (
                "How task results are delivered. On create, omit delivery_mode and "
                "completion_mode_family: the default is 'preferred_channel' with 'auto', so "
                "failures get agent handling. On update, omitting them keeps the current values. "
                "'latest_active_for_agent' delivers to the most recent active conversation; "
                "'specific_conversation' requires delivery_target. "
                "'in_app_notifications' (requires 'direct') sends every outcome only to the "
                "inbox, where no agent sees or repairs failures; use it only when the user "
                "explicitly asks for inbox-only results."
            ),
        },
        "delivery_target": {
            "type": "string",
            "description": "Conversation ID, required when delivery_mode is specific_conversation.",
        },
        "expected_output": {
            "type": "string",
            "description": (
                "What the agent should produce. Used for semantic step evaluation "
                "in workflow-driven tasks."
            ),
        },
        "completion_mode_family": {
            "type": "string",
            "enum": [family.value for family in CompletionModeFamily],
            "description": (
                "'auto' (Default) uses Direct on success and Agent otherwise. "
                "'default' (Agent, legacy wire value) uses agent handling for every outcome. "
                "'direct' notifies without an agent turn, "
                "including on failure or cancellation, so nothing repairs a failure; use it "
                "only when the user explicitly asks. in_app_notifications requires direct."
            ),
        },
        "allow_silent_completion": {
            "type": "boolean",
            "description": (
                "If true, a successful run completes silently unless the agent requests "
                "notification mode 'direct' in step_complete; the task description should say "
                "when to notify."
            ),
        },
        "on_finish_instructions": {
            "type": ["string", "null"],
            "maxLength": 8000,
            "description": "Optional Agent instructions, including bounded failure recovery. With auto (Default), they run only for non-success outcomes. Not available with direct delivery. Null clears on update.",
        },
        "max_concurrent_runs": {
            "type": "integer",
            "description": "Maximum active tasks this schedule may have at once.",
        },
        "delete_after_run": {
            "type": "boolean",
            "description": "Whether to delete a one-shot schedule after it fires.",
        },
        "retry_failed_tasks": {
            "type": "boolean",
            "description": "Retry failed tasks before the next regular fire. Defaults to false.",
        },
        "fail_paused_task_on_next_fire": {
            "type": "boolean",
            "description": "Fail paused tasks at the next regular fire. Defaults to true.",
        },
        "precheck": {
            "type": "boolean",
            "description": (
                "Run the workflow's leading deterministic steps when the schedule fires and "
                "create a task only when they reach an agent or gate step or a notifying "
                "completion; a silent completion records an idle check instead. Requires a "
                "workflow_id. Defaults to false. A precheck step output named next_wake_at "
                "(ISO date and time) makes the schedule fire again by then."
            ),
        },
        "trigger_lineages": {
            "type": "array",
            "items": {"type": "string", "pattern": "^(art|dlv)_[0-9a-f]{32}$"},
            "maxItems": 20,
            "description": (
                "Artifact or deliverable lineage IDs; a new revision of any of them runs "
                "the precheck (requires precheck). Revisions written by this schedule's "
                "own precheck or tasks do not. Changes while a check or task runs collapse "
                "into one check afterwards. An empty list removes the triggers."
            ),
        },
        "interaction_mode_override": {
            "type": "string",
            "enum": ["none", "explicit_gates", "step_requests"],
            "description": "Interaction policy for tasks created by this schedule.",
        },
        "session_policy": {
            "type": "object",
            "description": (
                "Optional Intaris session policy for created tasks. Supports "
                "allow_policies and deny_policies; prefer plain English strings."
            ),
        },
        "vars": {
            "type": "object",
            "description": (
                "JSON values that workflow templates of the schedule's tasks and prechecks "
                "read as vars.<name>, for example a journal artifact ID. On update, the given "
                "object replaces the stored vars; an empty object removes them."
            ),
        },
        "include_definition": {
            "type": "boolean",
            "description": (
                "For list/status, include the full persisted schedule definition. "
                "Defaults to true so prompt and delivery fields are visible for safe edits."
            ),
        },
    },
    "required": ["action"],
}

_READ_SEMANTICS = ToolValueSemantics(
    omitted="use the operation default or leave the value absent",
    null="accepted only where the operation schema explicitly permits null",
    arrays="arrays are filters or returned resource collections",
    concurrency="reads observe the current committed schedule state",
)
_MUTATION_SEMANTICS = ToolValueSemantics(
    omitted="use the operation default or leave the value absent",
    null="accepted only where the operation schema explicitly permits null",
    arrays="replace supplied arrays",
    concurrency="validated against current schedule state and committed atomically",
)
_PATCH_SEMANTICS = ToolValueSemantics(
    omitted="preserve the persisted schedule field",
    null="clear only fields whose operation schema explicitly permits null",
    arrays="replace supplied arrays",
    concurrency="call get/status first to avoid overwriting a concurrent edit",
)


def _operation(
    name: str,
    *,
    kind: ToolMutationKind,
    fields: tuple[str, ...] = (),
    required: tuple[str, ...] = (),
    example: dict[str, Any],
    semantics: ToolValueSemantics | None = None,
    dynamic_options: list[ToolDynamicOption] | None = None,
    validator_ids: tuple[str, ...] = (),
    all_of: list[dict[str, Any]] | None = None,
    side_effects: list[str] | None = None,
) -> NativeToolOperation:
    properties = _BASE_SCHEMA["properties"]
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "const": name},
            **{field: properties[field] for field in fields},
        },
        "required": ["action", *required],
        "additionalProperties": False,
    }
    if all_of:
        schema["allOf"] = all_of
    return NativeToolOperation(
        operation=name,
        summary=f"{name}: {_DESCRIPTION.split('.', 1)[0]}",
        mutation_kind=kind,
        input_schema=schema,
        semantics=semantics
        or (_READ_SEMANTICS if kind is ToolMutationKind.READ else _MUTATION_SEMANTICS),
        dynamic_options=dynamic_options or [],
        examples=[example],
        side_effects=side_effects
        if side_effects is not None
        else ([] if kind is ToolMutationKind.READ else ["May modify durable schedule state."]),
        validator_ids=list(validator_ids),
    )


_DEFINITION_FIELDS = (
    "name",
    "description",
    "schedule_type",
    "cron_expr",
    "interval_seconds",
    "one_shot_at",
    "timezone",
    "agent_id",
    "agent_profile_id",
    "workflow_id",
    "project_id",
    "task_title",
    "task_description",
    "task_priority",
    "enabled",
    "delivery_mode",
    "delivery_target",
    "expected_output",
    "completion_mode_family",
    "allow_silent_completion",
    "on_finish_instructions",
    "max_concurrent_runs",
    "delete_after_run",
    "retry_failed_tasks",
    "fail_paused_task_on_next_fire",
    "precheck",
    "trigger_lineages",
    "interaction_mode_override",
    "session_policy",
    "vars",
)
_SCHEDULE_OPTIONS = [
    ToolDynamicOption(path="$.agent_id", source="schedule.visible_agents"),
    ToolDynamicOption(path="$.agent_profile_id", source="schedule.agent_profiles"),
    ToolDynamicOption(path="$.workflow_id", source="schedule.available_workflows"),
]
_CREATE_CONSTRAINTS = [
    {
        "if": {"not": {"required": ["schedule_type"]}},
        "then": {"required": ["cron_expr"]},
    },
    {
        "if": {
            "properties": {"schedule_type": {"const": "interval"}},
            "required": ["schedule_type"],
        },
        "then": {"required": ["interval_seconds"]},
    },
    {
        "if": {
            "properties": {"schedule_type": {"const": "one_shot"}},
            "required": ["schedule_type"],
        },
        "then": {"required": ["one_shot_at"]},
        "else": {
            "if": {
                "properties": {"schedule_type": {"const": "cron"}},
                "required": ["schedule_type"],
            },
            "then": {"required": ["cron_expr"]},
        },
    },
]

MANAGE_SCHEDULES_TOOL = ToolDefinition(
    name="manage_schedules",
    description=_DESCRIPTION,
    parameters={},
    native_operations=[
        _operation(
            "list",
            kind=ToolMutationKind.READ,
            fields=("include_definition", "project_id"),
            example={"action": "list"},
        ),
        _operation(
            "get",
            kind=ToolMutationKind.READ,
            fields=("schedule_id",),
            required=("schedule_id",),
            example={"action": "get", "schedule_id": "schedule-id"},
        ),
        _operation(
            "create",
            kind=ToolMutationKind.CREATE,
            fields=_DEFINITION_FIELDS,
            required=("name",),
            example={
                "action": "create",
                "name": "Daily check",
                "schedule_type": "cron",
                "cron_expr": "0 8 * * *",
            },
            dynamic_options=_SCHEDULE_OPTIONS,
            validator_ids=("schedule.definition",),
            all_of=_CREATE_CONSTRAINTS,
        ),
        _operation(
            "update",
            kind=ToolMutationKind.UPDATE,
            fields=("schedule_id", *_DEFINITION_FIELDS),
            required=("schedule_id",),
            example={
                "action": "update",
                "schedule_id": "schedule-id",
                "name": "Updated schedule",
            },
            semantics=_PATCH_SEMANTICS,
            dynamic_options=_SCHEDULE_OPTIONS,
            validator_ids=("schedule.definition",),
        ),
        _operation(
            "delete",
            kind=ToolMutationKind.DELETE,
            fields=("schedule_id",),
            required=("schedule_id",),
            example={"action": "delete", "schedule_id": "schedule-id"},
        ),
        _operation(
            "trigger",
            kind=ToolMutationKind.EXECUTE,
            fields=("schedule_id",),
            required=("schedule_id",),
            example={"action": "trigger", "schedule_id": "schedule-id"},
            side_effects=[
                "Creates a task immediately without changing the schedule's next fire time."
            ],
        ),
        _operation(
            "status",
            kind=ToolMutationKind.READ,
            fields=("schedule_id", "include_definition"),
            required=("schedule_id",),
            example={"action": "status", "schedule_id": "schedule-id"},
        ),
    ],
    source=_SOURCE,
    category="schedule",
    read_only=False,
    timeout_seconds=30,
)

_TOOL_NAMES = {"manage_schedules"}
_ACTIONS = ("list", "get", "create", "update", "delete", "trigger", "status")
_SCHEDULE_TYPES = ("cron", "interval", "one_shot", "trigger")
_DELIVERY_MODES = (
    "preferred_channel",
    "latest_active_for_agent",
    "specific_conversation",
    "in_app_notifications",
)
_COMPLETION_MODE_FAMILIES = tuple(family.value for family in CompletionModeFamily)
_INTERACTION_MODE_OVERRIDES = ("none", "explicit_gates", "step_requests")


def schedule_tools() -> list[ToolDefinition]:
    """Return built-in schedule tool definitions."""
    return [MANAGE_SCHEDULES_TOOL]


def is_schedule_tool(name: str) -> bool:
    """Check if a tool name is a schedule management tool."""
    return name in _TOOL_NAMES


async def handle_schedule_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    session_factory: Any,
    scheduler: Any | None,
    user_email: str,
    agent_id: str | None = None,
    creation_origin: str | None = None,
) -> ToolResult:
    """Handle a schedule management tool call.

    ``creation_origin`` is the calling turn's agent provenance, decided by the
    agent loop; only ``owner_delegated`` keeps a created or changed schedule
    granting.
    """
    origin = OWNER_DELEGATED if creation_origin == OWNER_DELEGATED else AGENT_COMPOSED
    from cognis.core.intaris_policy import profile_mutation_error

    profile_error = profile_mutation_error(arguments)
    if profile_error is not None:
        return profile_error
    # An empty trigger list removes the triggers; it is not an omitted placeholder.
    clears_triggers = arguments.get("trigger_lineages") == []
    # Vars are user data: empty values inside them are values, and an empty
    # object removes them on update.
    has_vars = "vars" in arguments and arguments["vars"] is not None
    schedule_vars = arguments.get("vars")
    arguments = strip_empty_optional_values(dict(arguments), MANAGE_SCHEDULES_TOOL.parameters)
    if clears_triggers:
        arguments["trigger_lineages"] = []
    if has_vars:
        arguments["vars"] = schedule_vars
    action = arguments.get("action", "")

    try:
        if action == "list":
            return await _handle_list(session_factory, user_email, arguments)
        if action == "get":
            return await _handle_get(session_factory, user_email, arguments)
        if action == "create":
            return await _handle_create(
                session_factory, scheduler, user_email, agent_id, arguments, origin
            )
        if action == "update":
            return await _handle_update(
                session_factory,
                scheduler,
                user_email,
                arguments,
                agent_id=agent_id,
                creation_origin=origin,
            )
        if action == "delete":
            return await _handle_delete(session_factory, scheduler, user_email, arguments)
        if action == "trigger":
            return await _handle_trigger(session_factory, scheduler, user_email, arguments)
        if action == "status":
            return await _handle_status(session_factory, user_email, arguments)
        return ToolResult(
            output=f"Unknown action: {action}. Use one of: {', '.join(_ACTIONS)}.",
            is_error=True,
        )
    except Exception as exc:
        logger.exception("Schedule tool error: action=%s", action)
        return ToolResult(output=f"Error: {exc}", is_error=True)


# ---------------------------------------------------------------------------
# Action handlers
# ---------------------------------------------------------------------------


async def _handle_list(
    session_factory: Any,
    user_email: str,
    arguments: dict[str, Any],
) -> ToolResult:
    """List schedules for the current user."""
    async with session_factory() as db:
        rows = await list_schedules(
            db, created_by=user_email, project_id=arguments.get("project_id")
        )

    if not rows:
        return ToolResult(output="No schedules found.")

    include_definition = arguments.get("include_definition", True)
    items = []
    for r in rows:
        if include_definition:
            active_tasks = await _count_active_tasks_safe(session_factory, r.schedule_id)
            items.append(_schedule_definition_payload(r, active_tasks=active_tasks))
        else:
            model = _row_to_model(r)
            items.append(
                {
                    "schedule_id": r.schedule_id,
                    "name": r.name,
                    "type": r.schedule_type,
                    "schedule": describe_schedule(model),
                    "enabled": r.enabled,
                    "agent_id": r.agent_id,
                    "agent_profile_id": getattr(r, "agent_profile_id", None),
                    "project_id": getattr(r, "project_id", None),
                    "next_fire_at": _iso(r.next_fire_at),
                    "last_run_status": r.last_run_status,
                }
            )
    return ToolResult(output=json.dumps(items, indent=2))


async def _handle_get(
    session_factory: Any,
    user_email: str,
    arguments: dict[str, Any],
) -> ToolResult:
    """Get the full persisted definition of one schedule."""
    schedule_id = arguments.get("schedule_id")
    if not schedule_id:
        return ToolResult(output="'schedule_id' is required for get.", is_error=True)

    async with session_factory() as db:
        row = await get_schedule(db, schedule_id)
        if row is None or row.created_by != user_email:
            return ToolResult(output=f"Schedule {schedule_id} not found.", is_error=True)
        active_tasks = await count_active_tasks_for_schedule(db, schedule_id)

    return ToolResult(
        output=json.dumps(_schedule_definition_payload(row, active_tasks=active_tasks), indent=2)
    )


async def _handle_create(
    session_factory: Any,
    scheduler: Any | None,
    user_email: str,
    agent_id: str | None,
    arguments: dict[str, Any],
    creation_origin: str = AGENT_COMPOSED,
) -> ToolResult:
    """Create a new schedule."""
    name = arguments.get("name")
    if not name:
        return ToolResult(output="'name' is required for create.", is_error=True)

    timing_fields, timing_error = _resolve_timing_fields(arguments)
    if timing_error is not None:
        return timing_error
    stype = timing_fields["schedule_type"]
    cron_expr = timing_fields.get("cron_expr")
    interval_seconds = timing_fields.get("interval_seconds")
    one_shot_at = timing_fields.get("one_shot_at")

    for key, allowed in (
        ("completion_mode_family", _COMPLETION_MODE_FAMILIES),
        ("interaction_mode_override", _INTERACTION_MODE_OVERRIDES),
    ):
        enum_error = _validate_optional_enum_arg(arguments, key, allowed)
        if enum_error is not None:
            return enum_error

    # Build task template
    task_template: dict[str, Any] = {}
    if arguments.get("task_title"):
        task_template["title"] = arguments["task_title"]
    if arguments.get("task_description"):
        task_template["description"] = arguments["task_description"]
    if arguments.get("task_priority") is not None:
        task_template["priority"] = arguments["task_priority"]
    if arguments.get("expected_output"):
        task_template["expected_output"] = arguments["expected_output"]
    if isinstance(arguments.get("session_policy"), dict):
        task_template["session_policy"] = arguments["session_policy"]
    if arguments.get("vars"):
        task_template["vars"] = arguments["vars"]

    delivery, delivery_error = _resolve_delivery(arguments)
    if delivery_error is not None:
        return delivery_error

    target_agent = arguments.get("agent_id") or agent_id
    if not target_agent:
        return ToolResult(output="'agent_id' is required.", is_error=True)
    if arguments.get("precheck") and not arguments.get("workflow_id"):
        return ToolResult(output="precheck requires a workflow_id.", is_error=True)
    try:
        target_agent_profile = normalize_agent_profile_id(arguments.get("agent_profile_id"))
    except ValueError as exc:
        return ToolResult(output=str(exc), is_error=True)

    async with session_factory() as db:
        validation_error = await _validate_agent_and_workflow(
            db,
            user_email,
            target_agent=target_agent,
            workflow_id=arguments.get("workflow_id"),
            project_id=arguments.get("project_id"),
        )
        if validation_error is not None:
            return validation_error
        profile_error = await _validate_agent_profile(
            db,
            user_email,
            target_agent=target_agent,
            agent_profile_id=target_agent_profile,
            project_id=arguments.get("project_id"),
        )
        if profile_error is not None:
            return profile_error
        if delivery["mode"] == "specific_conversation":
            delivery_error = await _validate_delivery_target(
                db, user_email, str(delivery["target"])
            )
            if delivery_error is not None:
                return delivery_error
        try:
            trigger_lineages = await validated_trigger_lineages(
                db,
                arguments.get("trigger_lineages"),
                schedule_type=stype,
                precheck=bool(arguments.get("precheck", False)),
                owner_email=user_email,
                agent_id=target_agent,
            )
        except ValueError as exc:
            return ToolResult(output=str(exc), is_error=True)

    task_template["delivery"] = delivery

    # Compute initial next_fire_at
    from cognis.core.scheduler import Scheduler

    now = datetime.now(UTC)
    temp = type(
        "_S",
        (),
        {
            "schedule_type": stype,
            "cron_expr": cron_expr,
            "interval_seconds": interval_seconds,
            "one_shot_at": one_shot_at,
            "timezone": arguments.get("timezone", "UTC"),
            "last_fired_at": None,
        },
    )()
    sched_inst = Scheduler.__new__(Scheduler)
    next_fire = sched_inst._compute_next_fire(temp, now)

    async with session_factory() as db:
        try:
            row = await create_schedule(
                db,
                name=name,
                description=arguments.get("description"),
                schedule_type=stype,
                cron_expr=cron_expr,
                interval_seconds=interval_seconds,
                one_shot_at=one_shot_at,
                timezone=arguments.get("timezone", "UTC"),
                agent_id=target_agent,
                agent_profile_id=target_agent_profile,
                workflow_id=arguments.get("workflow_id"),
                task_template=task_template,
                project_id=arguments.get("project_id"),
                enabled=arguments.get("enabled", True),
                max_concurrent_runs=arguments.get("max_concurrent_runs", 1),
                delete_after_run=arguments.get("delete_after_run", False),
                retry_failed_tasks=arguments.get("retry_failed_tasks", False),
                fail_paused_task_on_next_fire=arguments.get("fail_paused_task_on_next_fire", True),
                precheck=bool(arguments.get("precheck", False)),
                trigger_lineages=trigger_lineages,
                completion_mode_family=arguments.get("completion_mode_family", "auto"),
                allow_silent_completion=arguments.get("allow_silent_completion", False),
                on_finish_instructions=arguments.get("on_finish_instructions"),
                interaction_mode_override=arguments.get("interaction_mode_override", "none"),
                next_fire_at=next_fire,
                created_by=user_email,
                creation_origin=creation_origin,
                configured_by_agent_id=agent_id,
            )
        except ContentUnavailableError as exc:
            return ToolResult(output=str(exc), is_error=True)
        await db.commit()
        schedule_id = row.schedule_id

    if scheduler is not None:
        await scheduler.notify_schedule_changed(schedule_id)

    model = _row_to_model(row)
    return ToolResult(
        output=(
            f"Schedule '{name}' created (ID: {schedule_id}). "
            f"Schedule: {describe_schedule(model)}. "
            f"Next fire: {next_fire.isoformat() if next_fire else 'N/A'}."
        )
    )


async def _handle_update(
    session_factory: Any,
    scheduler: Any | None,
    user_email: str,
    arguments: dict[str, Any],
    *,
    agent_id: str | None = None,
    creation_origin: str = AGENT_COMPOSED,
) -> ToolResult:
    """Update an existing schedule."""
    schedule_id = arguments.get("schedule_id")
    if not schedule_id:
        return ToolResult(output="'schedule_id' is required for update.", is_error=True)

    async with session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user_email:
            return ToolResult(output=f"Schedule {schedule_id} not found.", is_error=True)

        fields: dict[str, Any] = {}
        for key, allowed in (
            ("schedule_type", _SCHEDULE_TYPES),
            ("completion_mode_family", _COMPLETION_MODE_FAMILIES),
            ("interaction_mode_override", _INTERACTION_MODE_OVERRIDES),
        ):
            enum_error = _validate_optional_enum_arg(arguments, key, allowed)
            if enum_error is not None:
                return enum_error
        for key in (
            "name",
            "description",
            "timezone",
            "agent_id",
            "agent_profile_id",
            "workflow_id",
            "enabled",
            "max_concurrent_runs",
            "delete_after_run",
            "retry_failed_tasks",
            "fail_paused_task_on_next_fire",
            "precheck",
            "completion_mode_family",
            "allow_silent_completion",
            "on_finish_instructions",
            "interaction_mode_override",
        ):
            if key == "on_finish_instructions":
                if key in arguments:
                    fields[key] = arguments[key]
            elif key == "agent_profile_id":
                if key in arguments:
                    try:
                        fields[key] = normalize_agent_profile_id(arguments[key])
                    except ValueError as exc:
                        return ToolResult(output=str(exc), is_error=True)
            elif key in arguments and arguments[key] is not None:
                fields[key] = arguments[key]

        timing_keys = {"schedule_type", "cron_expr", "interval_seconds", "one_shot_at"}
        if timing_keys & arguments.keys():
            timing_fields, timing_error = _resolve_timing_fields(arguments, existing=existing)
            if timing_error is not None:
                return timing_error
            fields.update(timing_fields)
        if "project_id" in arguments:
            fields["project_id"] = arguments["project_id"]

        if {"agent_id", "project_id", "workflow_id"} & fields.keys():
            validation_error = await _validate_agent_and_workflow(
                db,
                user_email,
                target_agent=fields.get("agent_id", existing.agent_id),
                workflow_id=fields.get("workflow_id", existing.workflow_id),
                project_id=fields.get("project_id", existing.project_id),
            )
            if validation_error is not None:
                return validation_error
        if "agent_id" in fields and "agent_profile_id" not in fields:
            fields["agent_profile_id"] = None
        effective_agent_id = fields.get("agent_id", existing.agent_id)
        profile_error = await _validate_agent_profile(
            db,
            user_email,
            target_agent=effective_agent_id,
            agent_profile_id=fields.get("agent_profile_id"),
            project_id=fields.get("project_id", existing.project_id),
        )
        if profile_error is not None:
            return profile_error

        template_keys = {
            "task_title",
            "task_description",
            "task_priority",
            "delivery_mode",
            "delivery_target",
            "expected_output",
            "session_policy",
            "vars",
        }
        if template_keys & arguments.keys():
            template = dict(existing.task_template)
            if "task_title" in arguments and arguments["task_title"] is not None:
                template["title"] = arguments["task_title"]
            if "task_description" in arguments and arguments["task_description"] is not None:
                template["description"] = arguments["task_description"]
            if arguments.get("task_priority") is not None:
                template["priority"] = arguments["task_priority"]
            if arguments.get("expected_output") is not None:
                template["expected_output"] = arguments["expected_output"]
            if "vars" in arguments:
                if arguments["vars"]:
                    template["vars"] = arguments["vars"]
                else:
                    template.pop("vars", None)
            if "session_policy" in arguments:
                from cognis.core.intaris_policy import tool_session_policy

                template["session_policy"] = tool_session_policy(
                    arguments["session_policy"], template.get("session_policy")
                )
            if arguments.get("delivery_mode") or arguments.get("delivery_target") is not None:
                existing_delivery = template.get("delivery")
                if not isinstance(existing_delivery, dict):
                    existing_delivery = {}
                delivery, delivery_error = _resolve_delivery(arguments, existing=existing_delivery)
                if delivery_error is not None:
                    return delivery_error
                if delivery["mode"] == "specific_conversation":
                    delivery_error = await _validate_delivery_target(
                        db,
                        user_email,
                        str(delivery["target"]),
                    )
                    if delivery_error is not None:
                        return delivery_error
                template["delivery"] = delivery
            fields["task_template"] = template

        if "trigger_lineages" in arguments and arguments["trigger_lineages"] is not None:
            fields["trigger_lineages"] = arguments["trigger_lineages"]
        if not fields:
            return ToolResult(output="No fields to update.")
        if fields.get("precheck", existing.precheck) and not fields.get(
            "workflow_id", existing.workflow_id
        ):
            return ToolResult(output="precheck requires a workflow_id.", is_error=True)
        try:
            fields["trigger_lineages"] = await validated_trigger_lineages(
                db,
                fields.get("trigger_lineages", existing.trigger_lineages),
                schedule_type=fields.get("schedule_type", existing.schedule_type),
                precheck=bool(fields.get("precheck", existing.precheck)),
                owner_email=user_email,
                agent_id=effective_agent_id,
            )
        except ValueError as exc:
            return ToolResult(output=str(exc), is_error=True)
        if fields.get("enabled") is False:
            fields["disabled_reason"] = "disabled_by_user"
        elif fields.get("enabled") is True:
            fields["disabled_reason"] = None
            fields["consecutive_errors"] = 0
            fields["consecutive_check_errors"] = 0

        if timing_changed(existing, fields):
            fields["next_fire_at"] = next_fire_for_update(existing, fields)

        # Any agent change re-derives authority: the owner's own agent in the
        # owner's chat keeps it granting, every other agent demotes it.
        fields["creation_origin"] = creation_origin
        fields["configured_by_agent_id"] = agent_id
        try:
            row = await update_schedule(db, schedule_id, **fields)
        except ContentUnavailableError as exc:
            return ToolResult(output=str(exc), is_error=True)
        active_tasks = await count_active_tasks_for_schedule(db, schedule_id)
        output = _schedule_definition_payload(row or existing, active_tasks=active_tasks)
        await db.commit()

    if scheduler is not None:
        # The edit committed its next fire; the timer only needs to re-evaluate.
        scheduler.wake()

    return ToolResult(output=json.dumps(output, indent=2))


async def _handle_delete(
    session_factory: Any,
    scheduler: Any | None,
    user_email: str,
    arguments: dict[str, Any],
) -> ToolResult:
    """Delete a schedule."""
    schedule_id = arguments.get("schedule_id")
    if not schedule_id:
        return ToolResult(output="'schedule_id' is required for delete.", is_error=True)

    async with session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user_email:
            return ToolResult(output=f"Schedule {schedule_id} not found.", is_error=True)
        await delete_schedule(db, schedule_id)
        await db.commit()

    if scheduler is not None:
        scheduler.wake()

    return ToolResult(output=f"Schedule {schedule_id} deleted.")


async def _handle_trigger(
    session_factory: Any,
    scheduler: Any | None,
    user_email: str,
    arguments: dict[str, Any],
) -> ToolResult:
    """Trigger a schedule immediately."""
    schedule_id = arguments.get("schedule_id")
    if not schedule_id:
        return ToolResult(output="'schedule_id' is required for trigger.", is_error=True)

    async with session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user_email:
            return ToolResult(output=f"Schedule {schedule_id} not found.", is_error=True)

    if scheduler is None:
        return ToolResult(output="Scheduler is not running.", is_error=True)

    task_id = await scheduler.trigger_now(schedule_id)
    if task_id is None:
        return ToolResult(output=f"Schedule {schedule_id} was not triggered.")
    return ToolResult(output=f"Schedule {schedule_id} triggered as task {task_id}.")


async def _handle_status(
    session_factory: Any,
    user_email: str,
    arguments: dict[str, Any],
) -> ToolResult:
    """Get detailed status of a schedule."""
    schedule_id = arguments.get("schedule_id")
    if not schedule_id:
        return ToolResult(output="'schedule_id' is required for status.", is_error=True)

    async with session_factory() as db:
        row = await get_schedule(db, schedule_id)
        if row is None or row.created_by != user_email:
            return ToolResult(output=f"Schedule {schedule_id} not found.", is_error=True)
        active_tasks = await count_active_tasks_for_schedule(db, schedule_id)

    info = _schedule_definition_payload(row, active_tasks=active_tasks)
    return ToolResult(output=json.dumps(info, indent=2))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row_to_model(row: Any) -> ScheduleModel:
    """Convert a Schedule ORM row to a domain model for description."""
    return ScheduleModel(
        schedule_id=row.schedule_id,
        name=row.name,
        description=row.description,
        schedule_type=row.schedule_type,
        cron_expr=row.cron_expr,
        interval_seconds=row.interval_seconds,
        one_shot_at=row.one_shot_at,
        timezone=row.timezone,
        agent_id=row.agent_id,
        agent_profile_id=getattr(row, "agent_profile_id", None),
        workflow_id=row.workflow_id,
        project_id=getattr(row, "project_id", None),
        skill_id=getattr(row, "skill_id", None),
        task_template=row.task_template,
        enabled=row.enabled,
        max_concurrent_runs=row.max_concurrent_runs,
        delete_after_run=row.delete_after_run,
        retry_failed_tasks=bool(getattr(row, "retry_failed_tasks", False)),
        fail_paused_task_on_next_fire=bool(getattr(row, "fail_paused_task_on_next_fire", True)),
        completion_delivery=CompletionDeliveryPolicy(
            completion_mode_family=getattr(row, "completion_mode_family", "default"),
            allow_silent_completion=bool(getattr(row, "allow_silent_completion", False)),
            on_finish_instructions=getattr(row, "on_finish_instructions", None),
        ),
        session_policy=SessionPolicy.model_validate(
            (row.task_template or {}).get("session_policy") or {}
        ),
        last_fired_at=row.last_fired_at,
        next_fire_at=row.next_fire_at,
        last_run_status=row.last_run_status,
        consecutive_errors=row.consecutive_errors,
        disabled_reason=row.disabled_reason,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _count_active_tasks_safe(session_factory: Any, schedule_id: str) -> int:
    """Return active task count for list output without failing the whole listing."""
    async with session_factory() as db:
        return await count_active_tasks_for_schedule(db, schedule_id)


def _schedule_definition_payload(row: Any, *, active_tasks: int | None = None) -> dict[str, Any]:
    """Serialize the full persisted schedule definition for safe LLM edits."""
    template = row.task_template if isinstance(row.task_template, dict) else {}
    delivery_value = template.get("delivery")
    delivery: dict[str, Any] = delivery_value if isinstance(delivery_value, dict) else {}
    model = _row_to_model(row)
    return {
        "schedule_id": row.schedule_id,
        "name": row.name,
        "description": row.description,
        "schedule_type": row.schedule_type,
        "type": row.schedule_type,
        "cron_expr": row.cron_expr,
        "interval_seconds": row.interval_seconds,
        "one_shot_at": _iso(row.one_shot_at),
        "timezone": row.timezone,
        "human_schedule": describe_schedule(model),
        "schedule": describe_schedule(model),
        "agent_id": row.agent_id,
        "agent_profile_id": getattr(row, "agent_profile_id", None),
        "workflow_id": row.workflow_id,
        "project_id": getattr(row, "project_id", None),
        "skill_id": getattr(row, "skill_id", None),
        "task_title": template.get("title"),
        "task_description": template.get("description"),
        "task_priority": template.get("priority"),
        "expected_output": template.get("expected_output"),
        "delivery_mode": delivery.get("mode"),
        "delivery_target": delivery.get("target"),
        "delivery": _redact_sensitive(delivery),
        "completion_mode_family": getattr(row, "completion_mode_family", "default"),
        "allow_silent_completion": bool(getattr(row, "allow_silent_completion", False)),
        "on_finish_instructions": getattr(row, "on_finish_instructions", None),
        "enabled": row.enabled,
        "max_concurrent_runs": row.max_concurrent_runs,
        "delete_after_run": row.delete_after_run,
        "retry_failed_tasks": bool(getattr(row, "retry_failed_tasks", False)),
        "fail_paused_task_on_next_fire": bool(getattr(row, "fail_paused_task_on_next_fire", True)),
        "interaction_mode_override": getattr(row, "interaction_mode_override", "none"),
        "session_policy": template.get("session_policy") or {},
        "vars": template.get("vars") or {},
        "last_fired_at": _iso(row.last_fired_at),
        "next_fire_at": _iso(row.next_fire_at),
        "last_run_status": row.last_run_status,
        "consecutive_errors": row.consecutive_errors,
        "disabled_reason": row.disabled_reason,
        "precheck": row.precheck,
        "last_checked_at": _iso(row.last_checked_at),
        "last_check_outcome": row.last_check_outcome,
        "last_check_summary": row.last_check_summary,
        "consecutive_check_errors": row.consecutive_check_errors,
        "idle_checks_since_run": row.idle_checks_since_run,
        "trigger_lineages": list(row.trigger_lineages or []),
        "recheck_requested_at": _iso(row.recheck_requested_at),
        "active_tasks": active_tasks,
        "created_by": row.created_by,
        # owner_configured / owner_delegated grant a precheck; agent_composed bypasses it.
        "creation_origin": getattr(row, "creation_origin", None),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "task_template": _redact_sensitive(template),
    }


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return None


def _parse_datetime_arg(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _resolve_timing_fields(
    arguments: dict[str, Any],
    *,
    existing: Any | None = None,
) -> tuple[dict[str, Any], ToolResult | None]:
    current_type = getattr(existing, "schedule_type", None) if existing is not None else None
    stype = arguments.get("schedule_type") or current_type or "cron"
    enum_error = _validate_enum_value("schedule_type", stype, _SCHEDULE_TYPES)
    if enum_error is not None:
        return {}, enum_error

    cron_expr = arguments.get("cron_expr")
    if cron_expr is None and existing is not None and stype == current_type:
        cron_expr = getattr(existing, "cron_expr", None)

    interval_seconds = arguments.get("interval_seconds")
    if interval_seconds is None and existing is not None and stype == current_type:
        interval_seconds = getattr(existing, "interval_seconds", None)

    one_shot_at_value = arguments.get("one_shot_at")
    if one_shot_at_value is None and existing is not None and stype == current_type:
        one_shot_at_value = getattr(existing, "one_shot_at", None)

    fields: dict[str, Any] = {"schedule_type": stype}
    if stype == "cron":
        if not cron_expr:
            return {}, ToolResult(
                output="'cron_expr' is required for cron schedules.", is_error=True
            )
        try:
            from croniter import croniter

            croniter(cron_expr)
        except (ValueError, KeyError) as exc:
            return {}, ToolResult(output=f"Invalid cron expression: {exc}", is_error=True)
        fields.update(
            {
                "cron_expr": cron_expr,
                "interval_seconds": None,
                "one_shot_at": None,
            }
        )
        return fields, None

    if stype == "interval":
        if not interval_seconds:
            return {}, ToolResult(
                output="'interval_seconds' is required for interval schedules.", is_error=True
            )
        fields.update(
            {
                "cron_expr": None,
                "interval_seconds": interval_seconds,
                "one_shot_at": None,
            }
        )
        return fields, None

    if stype == "one_shot":
        if not one_shot_at_value:
            return {}, ToolResult(
                output="'one_shot_at' is required for one_shot schedules.", is_error=True
            )
        one_shot_at = _parse_datetime_arg(one_shot_at_value)
        if one_shot_at is None:
            return {}, ToolResult(output=f"Invalid one_shot_at: {one_shot_at_value}", is_error=True)
        fields.update(
            {
                "cron_expr": None,
                "interval_seconds": None,
                "one_shot_at": one_shot_at,
            }
        )
        return fields, None

    if stype == "trigger":
        fields.update({"cron_expr": None, "interval_seconds": None, "one_shot_at": None})
        return fields, None

    return {}, ToolResult(output=f"Invalid schedule_type: {stype!r}.", is_error=True)


async def _validate_delivery_target(
    db: Any, user_email: str, conversation_id: str
) -> ToolResult | None:
    conversation = await get_conversation(db, conversation_id)
    if conversation is None or conversation.user_email != user_email:
        return ToolResult(output=f"Conversation {conversation_id} not found.", is_error=True)
    return None


async def _validate_agent_profile(
    db: Any,
    user_email: str,
    *,
    target_agent: str | None,
    agent_profile_id: str | None,
    project_id: str | None = None,
) -> ToolResult | None:
    if agent_profile_id is None:
        return None
    if not target_agent:
        return ToolResult(
            output="'agent_id' is required when agent_profile_id is set.", is_error=True
        )
    from cognis.core.project_access import agent_usable_in_project
    from cognis.store.queries import get_agent

    agent_row = await get_agent(db, target_agent)
    if agent_row is None or not await agent_usable_in_project(
        db, agent=agent_row, user_email=user_email, project_id=project_id
    ):
        return ToolResult(
            output=f"Agent {target_agent} not found or not available to this user.",
            is_error=True,
        )
    agent_definition = AgentDefinition.model_validate(agent_to_response(agent_row).model_dump())
    try:
        resolve_agent_profile(agent_definition, agent_profile_id, source="manage_schedules")
    except ValueError as exc:
        return ToolResult(output=str(exc), is_error=True)
    return None


async def _validate_agent_and_workflow(
    db: Any,
    user_email: str,
    *,
    target_agent: str | None,
    workflow_id: str | None,
    project_id: str | None = None,
) -> ToolResult | None:
    from cognis.core.project_access import (
        agent_usable_in_project,
        resolve_project_role_by_id,
        role_satisfies,
    )
    from cognis.store.queries import get_agent, list_bound_workflow_ids, list_project_workflow_ids

    if workflow_id is not None and workflow_id not in SYSTEM_WORKFLOWS:
        workflows = await list_workflows(db, owner_email=user_email, include_system=False)
        if workflow_id not in {row.workflow_id for row in workflows}:
            return ToolResult(
                output=f"Workflow {workflow_id} not found or not available to this user.",
                is_error=True,
            )
    if project_id is not None:
        project, access = await resolve_project_role_by_id(db, project_id, user_email)
        if project is None or project.status != "active" or not role_satisfies(access.role, "use"):
            return ToolResult(output="Project not found or not accessible.", is_error=True)
    if target_agent is not None:
        agent = await get_agent(db, target_agent)
        if (
            agent is None
            or getattr(agent, "status", "active") != "active"
            or not await agent_usable_in_project(
                db, agent=agent, user_email=user_email, project_id=project_id
            )
        ):
            return ToolResult(
                output=f"Agent {target_agent} not found or not available to this user.",
                is_error=True,
            )

    if workflow_id is None:
        return None
    if workflow_id in set(await list_bound_workflow_ids(db)) and (
        project_id is None
        or workflow_id not in set(await list_project_workflow_ids(db, project_id))
    ):
        return ToolResult(output="Workflow not available in the selected project.", is_error=True)
    if workflow_id in SYSTEM_WORKFLOWS:
        return None

    return None


def _resolve_delivery(
    arguments: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], ToolResult | None]:
    current = existing if isinstance(existing, dict) else {}
    mode = arguments.get("delivery_mode") or current.get("mode") or "preferred_channel"
    enum_error = _validate_enum_value("delivery_mode", mode, _DELIVERY_MODES)
    if enum_error is not None:
        return {}, enum_error

    if mode == "specific_conversation":
        target = arguments.get("delivery_target")
        if target is None:
            target = current.get("target")
        if not target:
            return {}, ToolResult(
                output="'delivery_target' is required when delivery_mode is specific_conversation.",
                is_error=True,
            )
        return {"mode": mode, "target": target}, None

    return {"mode": mode, "target": None}, None


def _validate_optional_enum_arg(
    arguments: dict[str, Any],
    field_name: str,
    allowed: tuple[str, ...],
) -> ToolResult | None:
    if field_name not in arguments or arguments[field_name] is None:
        return None
    return _validate_enum_value(field_name, arguments[field_name], allowed)


def _validate_enum_value(
    field_name: str,
    value: Any,
    allowed: tuple[str, ...],
) -> ToolResult | None:
    if value in allowed:
        return None
    return ToolResult(
        output=f"Invalid {field_name}: {value!r}. Use one of: {', '.join(allowed)}.",
        is_error=True,
    )


_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "auth_header",
    "bearer",
    "cookie",
    "headers",
    "session",
)


def _redact_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if any(part in key_str.lower() for part in _SENSITIVE_KEY_PARTS):
                redacted[key_str] = "[redacted]"
            else:
                redacted[key_str] = _redact_sensitive(item)
        return redacted
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value
