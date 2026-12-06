"""Schedule CRUD and trigger routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

from fastapi import APIRouter, Query, Request

from cognis.api.common import (
    api_exception,
    check_agent_access,
    check_project_access,
    forbid_mutation_for_viewer,
    require_current_user,
)
from cognis.api.models import (
    CreateScheduleRequest,
    ScheduleResponse,
    ScheduleTriggerResponse,
    UpdateScheduleRequest,
)
from cognis.api.serializers import agent_to_response
from cognis.core.agent_profiles import resolve_agent_profile
from cognis.core.schedule_management import (
    next_fire_for_update,
    timing_changed,
    validated_trigger_lineages,
)
from cognis.core.step_profile_management import require_step_profile
from cognis.core.workflow_management import (
    get_attached_skill_workflow_source,
)
from cognis.core.workflow_registry import SYSTEM_WORKFLOWS
from cognis.models.agent import AgentDefinition
from cognis.models.schedule import ScheduleModel as _ScheduleModel
from cognis.models.schedule import describe_schedule
from cognis.models.workflow import CompletionDeliveryPolicy
from cognis.store.document_locks import ContentUnavailableError
from cognis.store.queries import (
    create_schedule,
    delete_schedule,
    get_agent,
    get_latest_schedule_task_runs,
    get_project,
    get_schedule,
    get_workflow,
    list_bound_workflow_ids,
    list_project_workflow_ids,
    list_schedules,
    update_schedule,
)

router = APIRouter(tags=["schedules"])


def _effective_project(body: Any, existing: Any) -> str | None:
    """Project a schedule will belong to after an update."""

    if "project_id" in body.model_fields_set:
        return cast(str | None, body.project_id)
    return cast(str | None, existing.project_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_VALID_SCHEDULE_RUN_STATUSES = {"success", "failed", "skipped", "cancelled"}
_ACTIVE_TASK_RUN_STATUSES = {"queued", "ready", "running", "paused"}
SCHEDULE_EXPIRATION_GRACE = timedelta(hours=24)


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalize DB timestamps to aware UTC for stable comparisons."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _schedule_expiration(row: Any, now: datetime) -> tuple[bool, datetime | None]:
    """Return terminal one-shot schedule expiration status and grace cutoff."""
    now = _as_utc(now) or datetime.now(UTC)
    next_fire_at = _as_utc(row.next_fire_at)
    if next_fire_at is not None:
        return False, None

    reference = _as_utc(row.last_fired_at)
    if reference is None:
        if row.schedule_type != "one_shot":
            return False, None
        one_shot_at = _as_utc(row.one_shot_at)
        if one_shot_at is None or one_shot_at > now:
            return False, None
        reference = one_shot_at

    if row.schedule_type != "one_shot":
        return False, None

    grace_until = reference + SCHEDULE_EXPIRATION_GRACE
    return now >= grace_until, grace_until


def _coerce_schedule_run_status(value: Any) -> str | None:
    """Accept the three valid ScheduleRunStatus strings; drop unknown values.

    Used only where the ScheduleRunStatus enum domain model constructor
    refuses anything else. The API response surface intentionally
    returns a free-form string so derived task statuses (``"running"``,
    ``"completed"``, etc.) can be surfaced to the UI without enum drift
    breaking the response validation.
    """

    if isinstance(value, str) and value in _VALID_SCHEDULE_RUN_STATUSES:
        return value
    return None


def _effective_last_run_status(
    row: Any,
    latest_task_run: tuple[str, datetime | None] | None,
) -> str | None:
    """Return the user-visible latest run status for a schedule."""

    if latest_task_run is None:
        value = getattr(row, "last_run_status", None)
        return value if isinstance(value, str) else None

    task_status, task_created_at = latest_task_run
    if row.last_run_status in {"failed", "skipped"} and (
        task_created_at is None
        or (row.last_fired_at is not None and task_created_at < row.last_fired_at)
    ):
        value = getattr(row, "last_run_status", None)
        return value if isinstance(value, str) else None
    return task_status


def _row_to_response(
    row: Any,
    latest_task_run: tuple[str, datetime | None] | None = None,
    *,
    now: datetime | None = None,
) -> ScheduleResponse:
    """Convert a Schedule ORM row to an API response."""
    is_expired, expiration_grace_until = _schedule_expiration(row, now or datetime.now(UTC))
    if latest_task_run is not None and latest_task_run[0] in _ACTIVE_TASK_RUN_STATUSES:
        is_expired = False
        expiration_grace_until = None
    model = _ScheduleModel(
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
        skill_id=row.skill_id,
        task_template=row.task_template,
        enabled=row.enabled,
        max_concurrent_runs=row.max_concurrent_runs,
        delete_after_run=row.delete_after_run,
        retry_failed_tasks=bool(getattr(row, "retry_failed_tasks", False)),
        fail_paused_task_on_next_fire=bool(getattr(row, "fail_paused_task_on_next_fire", True)),
        interaction_mode_override=getattr(row, "interaction_mode_override", "none"),
        step_profile_id=getattr(row, "step_profile_id", None),
        last_fired_at=row.last_fired_at,
        next_fire_at=row.next_fire_at,
        last_run_status=_coerce_schedule_run_status(row.last_run_status),
        consecutive_errors=row.consecutive_errors,
        disabled_reason=row.disabled_reason,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )
    return ScheduleResponse(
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
        skill_id=row.skill_id,
        task_template=row.task_template,
        enabled=row.enabled,
        max_concurrent_runs=row.max_concurrent_runs,
        delete_after_run=row.delete_after_run,
        retry_failed_tasks=bool(getattr(row, "retry_failed_tasks", False)),
        fail_paused_task_on_next_fire=bool(getattr(row, "fail_paused_task_on_next_fire", True)),
        completion_mode_family=getattr(row, "completion_mode_family", "default"),
        allow_silent_completion=bool(getattr(row, "allow_silent_completion", False)),
        on_finish_instructions=getattr(row, "on_finish_instructions", None),
        interaction_mode_override=getattr(row, "interaction_mode_override", "none"),
        step_profile_id=getattr(row, "step_profile_id", None),
        session_policy=(row.task_template or {}).get("session_policy") or {},
        last_fired_at=row.last_fired_at,
        next_fire_at=row.next_fire_at,
        last_run_status=_effective_last_run_status(row, latest_task_run),
        consecutive_errors=row.consecutive_errors,
        disabled_reason=row.disabled_reason,
        precheck=row.precheck,
        last_checked_at=row.last_checked_at,
        last_check_outcome=row.last_check_outcome,
        last_check_summary=row.last_check_summary,
        consecutive_check_errors=row.consecutive_check_errors,
        idle_checks_since_run=row.idle_checks_since_run,
        trigger_lineages=list(row.trigger_lineages or []),
        recheck_requested_at=row.recheck_requested_at,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        human_schedule=describe_schedule(model),
        is_expired=is_expired,
        expiration_grace_until=expiration_grace_until,
    )


async def _load_latest_task_run(
    request: Request,
    schedule_id: str,
    *,
    created_by: str,
) -> tuple[str, datetime | None] | None:
    """Load the latest scheduler-created task state for a schedule."""
    async with request.app.state.session_factory() as db:
        latest_runs = await get_latest_schedule_task_runs(
            db,
            [schedule_id],
            created_by=created_by,
        )
    return latest_runs.get(schedule_id)


async def _validate_project_access(request: Request, project_id: str | None) -> None:
    if project_id is None:
        return
    async with request.app.state.session_factory() as db:
        project = await get_project(db, project_id)
    if project is None or project.status != "active":
        raise api_exception(404, "not_found", "Project not found")
    await check_project_access(request, project, required="use")


async def _validate_project_access_in_session(
    db: Any, request: Request, project_id: str | None
) -> None:
    if project_id is None:
        return
    project = await get_project(db, project_id)
    if project is None or project.status != "active":
        raise api_exception(404, "not_found", "Project not found")
    await check_project_access(request, project, required="use")


async def _validate_workflow_access(
    db: Any,
    request: Request,
    workflow_id: str | None,
    *,
    project_id: str | None,
) -> None:
    if workflow_id is None:
        return
    user = require_current_user(request)
    bound_ids = await list_bound_workflow_ids(db)
    if workflow_id in bound_ids:
        if project_id is None:
            raise api_exception(404, "not_found", "Workflow not found")
        project_workflow_ids = await list_project_workflow_ids(db, project_id)
        if workflow_id not in set(project_workflow_ids):
            raise api_exception(404, "not_found", "Workflow not found")
    if workflow_id in SYSTEM_WORKFLOWS:
        return
    workflow = await get_workflow(db, workflow_id)
    if workflow is None or workflow.owner_email != user.email:
        raise api_exception(404, "not_found", "Workflow not found")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/api/v1/schedules", response_model=list[ScheduleResponse])
async def list_schedules_route(
    request: Request,
    enabled: bool | None = Query(None),
    schedule_type: str | None = Query(None),
    agent_id: str | None = Query(None),
    project_id: str | None = Query(None),
) -> list[ScheduleResponse]:
    """List schedules for the current user."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as db:
        rows = await list_schedules(
            db,
            created_by=user.email,
            enabled=enabled,
            schedule_type=schedule_type,
            agent_id=agent_id,
            project_id=project_id,
        )
        latest_runs = await get_latest_schedule_task_runs(
            db,
            [row.schedule_id for row in rows],
            created_by=user.email,
        )
    now = datetime.now(UTC)
    return [_row_to_response(r, latest_runs.get(r.schedule_id), now=now) for r in rows]


@router.post("/api/v1/schedules", response_model=ScheduleResponse, status_code=201)
async def create_schedule_route(
    request: Request,
    body: CreateScheduleRequest,
) -> ScheduleResponse:
    """Create a new schedule."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    if body.workflow_id is not None and body.skill_id is not None:
        raise api_exception(
            400,
            "validation_error",
            "Specify either workflow_id or skill_id, not both",
        )
    if body.precheck and body.workflow_id is None:
        raise api_exception(400, "validation_error", "precheck requires a workflow_id")

    # Validate agent exists and caller can use it
    async with request.app.state.session_factory() as db:
        agent = await get_agent(db, body.agent_id)
        if agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        await check_agent_access(request, agent, required="use", project_id=body.project_id)
        if body.agent_profile_id is not None:
            agent_definition = AgentDefinition.model_validate(agent_to_response(agent).model_dump())
            try:
                resolve_agent_profile(agent_definition, body.agent_profile_id, source="api")
            except ValueError as exc:
                raise api_exception(400, "invalid_agent_profile", str(exc)) from exc

    async with request.app.state.session_factory() as db:
        await _validate_workflow_access(db, request, body.workflow_id, project_id=body.project_id)
        try:
            trigger_lineages = await validated_trigger_lineages(
                db,
                body.trigger_lineages,
                schedule_type=body.schedule_type,
                precheck=body.precheck,
                owner_email=user.email,
                agent_id=body.agent_id,
            )
        except ValueError as exc:
            raise api_exception(400, "validation_error", str(exc)) from exc
    await _validate_project_access(request, body.project_id)

    if body.skill_id is not None:
        agent = await request.app.state.agent_registry.get(body.agent_id, owner_email=user.email)
        if agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        try:
            await get_attached_skill_workflow_source(
                session_factory=request.app.state.session_factory,
                owner_email=agent.owner_email,
                agent=agent,
                skill_id=body.skill_id,
            )
        except ValueError as exc:
            message = str(exc)
            status_code = 404 if message == "Skill not found" else 400
            raise api_exception(status_code, "validation_error", message) from exc

    # Validate cron expression
    if body.schedule_type == "cron" and body.cron_expr:
        try:
            from croniter import croniter

            croniter(body.cron_expr)
        except (ValueError, KeyError) as exc:
            raise api_exception(400, "invalid_cron", f"Invalid cron expression: {exc}") from exc

    # Compute initial next_fire_at
    from cognis.core.scheduler import Scheduler

    now = datetime.now(UTC)
    # Build a temporary model to compute next fire
    temp_sched = type(
        "_S",
        (),
        {
            "schedule_type": body.schedule_type,
            "cron_expr": body.cron_expr,
            "interval_seconds": body.interval_seconds,
            "one_shot_at": body.one_shot_at,
            "timezone": body.timezone,
            "last_fired_at": None,
        },
    )()
    scheduler_instance = Scheduler.__new__(Scheduler)
    next_fire = scheduler_instance._compute_next_fire(temp_sched, now)
    from cognis.models.task import TaskDelivery, validate_task_delivery

    try:
        validate_task_delivery(
            TaskDelivery.model_validate(body.task_template.get("delivery") or {}),
            CompletionDeliveryPolicy(
                completion_mode_family=body.completion_mode_family,
                allow_silent_completion=body.allow_silent_completion,
                on_finish_instructions=body.on_finish_instructions,
            ),
        )
    except ValueError as exc:
        raise api_exception(400, "validation_error", str(exc)) from exc
    await require_step_profile(request.app.state.step_profile_registry, body.step_profile_id)
    task_template = dict(body.task_template)
    task_template.pop("workflow_id", None)
    task_template.pop("skill_id", None)
    if "session_policy" in body.model_fields_set or "session_policy" not in task_template:
        task_template["session_policy"] = body.session_policy.model_dump()

    async with request.app.state.session_factory() as db:
        try:
            row = await create_schedule(
                db,
                name=body.name,
                description=body.description,
                schedule_type=body.schedule_type,
                cron_expr=body.cron_expr,
                interval_seconds=body.interval_seconds,
                one_shot_at=body.one_shot_at,
                timezone=body.timezone,
                agent_id=body.agent_id,
                agent_profile_id=body.agent_profile_id,
                workflow_id=body.workflow_id,
                project_id=body.project_id,
                skill_id=body.skill_id,
                task_template=task_template,
                enabled=body.enabled,
                max_concurrent_runs=body.max_concurrent_runs,
                delete_after_run=body.delete_after_run,
                retry_failed_tasks=body.retry_failed_tasks,
                fail_paused_task_on_next_fire=body.fail_paused_task_on_next_fire,
                completion_mode_family=body.completion_mode_family,
                allow_silent_completion=body.allow_silent_completion,
                on_finish_instructions=body.on_finish_instructions,
                interaction_mode_override=body.interaction_mode_override,
                step_profile_id=body.step_profile_id,
                next_fire_at=next_fire,
                created_by=user.email,
                creation_origin="owner_configured",
                precheck=body.precheck,
                trigger_lineages=trigger_lineages,
            )
        except ContentUnavailableError as exc:
            raise api_exception(400, "validation_error", str(exc)) from exc
        await db.commit()
        # Re-read to get all defaults
        reloaded_row = await get_schedule(db, row.schedule_id)
        if reloaded_row is None:
            raise api_exception(500, "internal_error", "Created schedule could not be reloaded")
        row = reloaded_row

    # Notify scheduler
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        await scheduler.notify_schedule_changed(row.schedule_id)

    return _row_to_response(
        row,
        await _load_latest_task_run(request, row.schedule_id, created_by=user.email),
    )


@router.get("/api/v1/schedules/{schedule_id}", response_model=ScheduleResponse)
async def get_schedule_route(
    request: Request,
    schedule_id: str,
) -> ScheduleResponse:
    """Get a schedule by ID."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as db:
        row = await get_schedule(db, schedule_id)
        latest_run = await get_latest_schedule_task_runs(
            db,
            [schedule_id],
            created_by=user.email,
        )
    if row is None or row.created_by != user.email:
        raise api_exception(404, "schedule_not_found", "Schedule not found")
    return _row_to_response(row, latest_run.get(schedule_id))


@router.put("/api/v1/schedules/{schedule_id}", response_model=ScheduleResponse)
async def update_schedule_route(
    request: Request,
    schedule_id: str,
    body: UpdateScheduleRequest,
) -> ScheduleResponse:
    """Update a schedule."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    await require_step_profile(request.app.state.step_profile_registry, body.step_profile_id)
    if body.workflow_id is not None and body.skill_id is not None:
        raise api_exception(
            400,
            "validation_error",
            "Specify either workflow_id or skill_id, not both",
        )

    async with request.app.state.session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user.email:
            raise api_exception(404, "schedule_not_found", "Schedule not found")
        current_agent = await get_agent(db, existing.agent_id)
        if current_agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        await check_agent_access(
            request, current_agent, required="use", project_id=_effective_project(body, existing)
        )

        effective_agent = current_agent
        # Validate agent if changing
        if body.agent_id is not None:
            agent = await get_agent(db, body.agent_id)
            if agent is None:
                raise api_exception(404, "agent_not_found", "Agent not found")
            await check_agent_access(
                request, agent, required="use", project_id=_effective_project(body, existing)
            )
            effective_agent = agent
        if "agent_profile_id" in body.model_fields_set and body.agent_profile_id is not None:
            agent_definition = AgentDefinition.model_validate(
                agent_to_response(effective_agent).model_dump()
            )
            try:
                resolve_agent_profile(agent_definition, body.agent_profile_id, source="api")
            except ValueError as exc:
                raise api_exception(400, "invalid_agent_profile", str(exc)) from exc
        if body.project_id is not None:
            await _validate_project_access_in_session(db, request, body.project_id)
        effective_project_id = (
            body.project_id
            if "project_id" in body.model_fields_set
            else getattr(existing, "project_id", None)
        )
        effective_workflow_id = (
            body.workflow_id
            if "workflow_id" in body.model_fields_set
            else (None if body.skill_id is not None else getattr(existing, "workflow_id", None))
        )
        if effective_workflow_id is not None:
            await _validate_workflow_access(
                db,
                request,
                effective_workflow_id,
                project_id=effective_project_id,
            )
        if (
            body.precheck if body.precheck is not None else existing.precheck
        ) and effective_workflow_id is None:
            raise api_exception(400, "validation_error", "precheck requires a workflow_id")
        if (
            body.agent_id is not None
            and body.workflow_id is None
            and body.skill_id is None
            and existing.skill_id is not None
        ):
            agent = await request.app.state.agent_registry.get(
                body.agent_id, owner_email=user.email
            )
            if agent is None:
                raise api_exception(404, "agent_not_found", "Agent not found")
            try:
                await get_attached_skill_workflow_source(
                    session_factory=request.app.state.session_factory,
                    owner_email=agent.owner_email,
                    agent=agent,
                    skill_id=existing.skill_id,
                )
            except ValueError as exc:
                message = str(exc)
                status_code = 404 if message == "Skill not found" else 400
                raise api_exception(status_code, "validation_error", message) from exc

        # Validate cron expression if changing
        if body.cron_expr is not None:
            try:
                from croniter import croniter

                croniter(body.cron_expr)
            except (ValueError, KeyError) as exc:
                raise api_exception(400, "invalid_cron", f"Invalid cron expression: {exc}") from exc

        fields = body.model_dump(exclude_unset=True)
        if "precheck" in fields and fields["precheck"] is None:
            del fields["precheck"]  # null leaves the setting unchanged
        if "trigger_lineages" in fields and fields["trigger_lineages"] is None:
            del fields["trigger_lineages"]
        try:
            fields["trigger_lineages"] = await validated_trigger_lineages(
                db,
                fields.get("trigger_lineages", existing.trigger_lineages),
                schedule_type=body.schedule_type or existing.schedule_type,
                precheck=bool(fields.get("precheck", existing.precheck)),
                owner_email=user.email,
                agent_id=body.agent_id or existing.agent_id,
            )
        except ValueError as exc:
            raise api_exception(400, "validation_error", str(exc)) from exc
        if fields.get("enabled") is False:
            fields["disabled_reason"] = "disabled_by_user"
        elif fields.get("enabled") is True:
            fields["disabled_reason"] = None
            fields["consecutive_errors"] = 0
            fields["consecutive_check_errors"] = 0
        if body.agent_id is not None and "agent_profile_id" not in body.model_fields_set:
            fields["agent_profile_id"] = None
        if body.skill_id is not None:
            agent_id = body.agent_id or existing.agent_id
            agent = await request.app.state.agent_registry.get(agent_id, owner_email=user.email)
            if agent is None:
                raise api_exception(404, "agent_not_found", "Agent not found")
            try:
                await get_attached_skill_workflow_source(
                    session_factory=request.app.state.session_factory,
                    owner_email=agent.owner_email,
                    agent=agent,
                    skill_id=body.skill_id,
                )
            except ValueError as exc:
                message = str(exc)
                status_code = 404 if message == "Skill not found" else 400
                raise api_exception(status_code, "validation_error", message) from exc
            fields["skill_id"] = body.skill_id
            if body.workflow_id is None:
                fields["workflow_id"] = None
        elif body.workflow_id is not None:
            fields["skill_id"] = None
        if "task_template" in fields and isinstance(fields["task_template"], dict):
            task_template = dict(fields["task_template"])
            task_template.pop("workflow_id", None)
            task_template.pop("skill_id", None)
            fields["task_template"] = task_template
        if body.session_policy is not None:
            task_template = dict(fields.get("task_template") or existing.task_template or {})
            task_template["session_policy"] = body.session_policy.model_dump()
            fields["task_template"] = task_template
        if not fields:
            return _row_to_response(
                existing,
                await _load_latest_task_run(request, schedule_id, created_by=user.email),
            )

        if timing_changed(existing, fields):
            fields["next_fire_at"] = next_fire_for_update(existing, fields)
        try:
            row = await update_schedule(db, schedule_id, **fields)
        except ValueError as exc:
            raise api_exception(400, "validation_error", str(exc)) from exc
        await db.commit()

    # The edit committed its next fire; the timer only needs to re-evaluate.
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.wake()
    if fields.get("enabled") is False:
        await request.app.state.notification_service.resolve_schedule_action(
            schedule_id, user_email=user.email, reason="schedule_decommissioned"
        )

    return _row_to_response(
        row,
        await _load_latest_task_run(request, schedule_id, created_by=user.email),
    )


@router.delete("/api/v1/schedules/{schedule_id}", status_code=204)
async def delete_schedule_route(
    request: Request,
    schedule_id: str,
) -> None:
    """Delete a schedule."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)

    async with request.app.state.session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user.email:
            raise api_exception(404, "schedule_not_found", "Schedule not found")
        agent = await get_agent(db, existing.agent_id)
        if agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        await check_agent_access(request, agent, required="use", project_id=existing.project_id)
        await delete_schedule(db, schedule_id)
        await db.commit()
    await request.app.state.notification_service.resolve_schedule_action(
        schedule_id, user_email=user.email, reason="schedule_deleted"
    )

    # Notify scheduler
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.wake()


@router.post("/api/v1/schedules/{schedule_id}/trigger", response_model=ScheduleTriggerResponse)
async def trigger_schedule_route(
    request: Request,
    schedule_id: str,
) -> ScheduleTriggerResponse:
    """Fire a schedule immediately (create a task now)."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    task_id: str | None = None

    async with request.app.state.session_factory() as db:
        row = await get_schedule(db, schedule_id)
        if row is None or row.created_by != user.email:
            raise api_exception(404, "schedule_not_found", "Schedule not found")
        agent = await get_agent(db, row.agent_id)
        if agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        await check_agent_access(request, agent, required="use", project_id=row.project_id)

    # Use the scheduler to fire it
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        task_id = await scheduler.trigger_now(schedule_id)
    else:
        raise api_exception(503, "scheduler_unavailable", "Scheduler is not running")

    # Re-read updated state
    async with request.app.state.session_factory() as db:
        row = await get_schedule(db, schedule_id)
    if row is None:
        raise api_exception(404, "schedule_not_found", "Schedule was deleted after trigger")
    async with request.app.state.session_factory() as db:
        latest_run = await get_latest_schedule_task_runs(
            db,
            [schedule_id],
            created_by=user.email,
        )
    return ScheduleTriggerResponse(
        **_row_to_response(row, latest_run.get(schedule_id)).model_dump(),
        task_id=task_id,
    )


@router.post("/api/v1/schedules/{schedule_id}/enable", response_model=ScheduleResponse)
async def enable_schedule_route(
    request: Request,
    schedule_id: str,
) -> ScheduleResponse:
    """Enable a schedule."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)

    async with request.app.state.session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user.email:
            raise api_exception(404, "schedule_not_found", "Schedule not found")
        agent = await get_agent(db, existing.agent_id)
        if agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        await check_agent_access(request, agent, required="use", project_id=existing.project_id)
        row = await update_schedule(
            db,
            schedule_id,
            enabled=True,
            disabled_reason=None,
            consecutive_errors=0,
            consecutive_check_errors=0,
        )
        await db.commit()

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        await scheduler.notify_schedule_changed(schedule_id)
    return _row_to_response(
        row,
        await _load_latest_task_run(request, schedule_id, created_by=user.email),
    )


@router.post("/api/v1/schedules/{schedule_id}/disable", response_model=ScheduleResponse)
async def disable_schedule_route(
    request: Request,
    schedule_id: str,
) -> ScheduleResponse:
    """Disable a schedule."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)

    async with request.app.state.session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user.email:
            raise api_exception(404, "schedule_not_found", "Schedule not found")
        agent = await get_agent(db, existing.agent_id)
        if agent is None:
            raise api_exception(404, "agent_not_found", "Agent not found")
        await check_agent_access(request, agent, required="use", project_id=existing.project_id)
        row = await update_schedule(
            db,
            schedule_id,
            enabled=False,
            disabled_reason="disabled_by_user",
        )
        await db.commit()

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        await scheduler.notify_schedule_changed(schedule_id)
    await request.app.state.notification_service.resolve_schedule_action(
        schedule_id, user_email=user.email, reason="schedule_decommissioned"
    )

    return _row_to_response(
        row,
        await _load_latest_task_run(request, schedule_id, created_by=user.email),
    )


@router.get(
    "/api/v1/schedules/{schedule_id}/runs",
    response_model=list[dict[str, Any]],
)
async def list_schedule_runs_route(
    request: Request,
    schedule_id: str,
    limit: int = Query(20, ge=1, le=100),
) -> list[dict[str, Any]]:
    """List recent tasks created by this schedule (run history)."""
    user = require_current_user(request)

    async with request.app.state.session_factory() as db:
        existing = await get_schedule(db, schedule_id)
        if existing is None or existing.created_by != user.email:
            raise api_exception(404, "schedule_not_found", "Schedule not found")

        from sqlalchemy import select

        from cognis.store.models import Task

        stmt = (
            select(Task)
            .where(Task.source_type == "scheduler", Task.source_ref == schedule_id)
            .order_by(Task.created_at.desc())
            .limit(limit)
        )
        result = await db.execute(stmt)
        tasks = list(result.scalars().all())

    return [
        {
            "task_id": t.task_id,
            "title": t.title,
            "status": t.status,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "started_at": t.started_at.isoformat() if t.started_at else None,
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
            "result_summary": t.result_summary,
        }
        for t in tasks
    ]
