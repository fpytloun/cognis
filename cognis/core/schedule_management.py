"""Shared schedule management helpers."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from cognis.api.models import CreateScheduleRequest
from cognis.api.serializers import agent_to_response
from cognis.core.agent_profiles import resolve_agent_profile
from cognis.models.agent import AgentDefinition
from cognis.models.workflow import CompletionDeliveryPolicy
from cognis.store.queries import create_schedule, get_agent, get_schedule

TRIGGER_LINEAGE_LIMIT = 20
# Schedule fields whose change moves its next fire.
_TIMING_FIELDS = frozenset(
    {"schedule_type", "cron_expr", "interval_seconds", "one_shot_at", "timezone", "enabled"}
)
_LINEAGE_ID = re.compile(r"(art|dlv)_[0-9a-f]{32}")


def timing_changed(existing: Any, fields: dict[str, Any]) -> bool:
    """Whether an update of ``existing`` changes when it fires.

    Clients resend unchanged timing with other edits; only a different value
    counts. Call before applying ``fields``.
    """

    def comparable(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return value

    return any(
        comparable(fields[name]) != comparable(getattr(existing, name))
        for name in _TIMING_FIELDS & fields.keys()
    )


def next_fire_for_update(existing: Any, fields: dict[str, Any]) -> datetime | None:
    """The next fire of ``existing`` after a timing edit, committed with the edit.

    Committing both together means no fire is claimed against the previous
    time once the new timing is visible.
    """
    if fields.get("enabled", existing.enabled) is False:
        return None

    from cognis.core.scheduler import Scheduler

    schedule_type = fields.get("schedule_type", existing.schedule_type)
    last_fired_at = existing.last_fired_at
    if schedule_type == "one_shot" and (
        fields.get("schedule_type") == "one_shot" or "one_shot_at" in fields
    ):
        last_fired_at = None

    temp = type(
        "_S",
        (),
        {
            "schedule_type": schedule_type,
            "cron_expr": fields.get("cron_expr", existing.cron_expr),
            "interval_seconds": fields.get("interval_seconds", existing.interval_seconds),
            "one_shot_at": fields.get("one_shot_at", existing.one_shot_at),
            "timezone": fields.get("timezone", existing.timezone),
            "last_fired_at": last_fired_at,
        },
    )()
    sched_inst = Scheduler.__new__(Scheduler)
    return sched_inst._compute_next_fire(temp, datetime.now(UTC))


async def validated_trigger_lineages(
    db: Any,
    lineages: list[str] | None,
    *,
    schedule_type: str,
    precheck: bool,
    owner_email: str,
    agent_id: str,
) -> list[str] | None:
    """Validate a schedule's artifact triggers; None when it has none.

    A trigger requests the schedule's precheck, so triggers need one. Each
    lineage must be readable by the schedule's agent for its owner, the same
    authority its precheck reads with. A ``trigger`` schedule fires only on
    its triggers and precheck wake times, so it needs at least one.
    """
    from sqlalchemy import select

    from cognis.core.artifact_access import readable_artifact_ids, readable_deliverable_ids
    from cognis.store.models import ArtifactRecordRow, DeliverableRow

    unique = list(dict.fromkeys(lineages or []))
    if schedule_type == "trigger" and not unique:
        raise ValueError("trigger schedules need trigger_lineages")
    if not unique:
        return None
    if not precheck:
        raise ValueError("trigger_lineages require precheck")
    if schedule_type == "one_shot":
        raise ValueError("one_shot schedules cannot have trigger_lineages")
    if len(unique) > TRIGGER_LINEAGE_LIMIT:
        raise ValueError(f"At most {TRIGGER_LINEAGE_LIMIT} trigger_lineages are allowed")
    invalid = [lineage for lineage in unique if not _LINEAGE_ID.fullmatch(lineage)]
    if invalid:
        raise ValueError(f"Not an artifact or deliverable lineage ID: {invalid[0]}")
    readable = await readable_artifact_ids(
        db,
        [lineage for lineage in unique if lineage.startswith("art_")],
        owner_email=owner_email,
        agent_id=agent_id,
    ) | await readable_deliverable_ids(
        db,
        [lineage for lineage in unique if lineage.startswith("dlv_")],
        owner_email=owner_email,
        agent_id=agent_id,
    )
    unreadable = [lineage for lineage in unique if lineage not in readable]
    if unreadable:
        raise ValueError(f"Lineage not found: {unreadable[0]}")
    # A revision ID names its document: store the lineage its changes carry.
    roots = dict(
        (
            await db.execute(
                select(ArtifactRecordRow.artifact_id, ArtifactRecordRow.lineage_id).where(
                    ArtifactRecordRow.artifact_id.in_(unique)
                )
            )
        ).all()
    ) | dict(
        (
            await db.execute(
                select(DeliverableRow.deliverable_id, DeliverableRow.lineage_id).where(
                    DeliverableRow.deliverable_id.in_(unique)
                )
            )
        ).all()
    )
    return list(dict.fromkeys(roots.get(lineage) or lineage for lineage in unique))


async def create_user_schedule(
    *,
    session_factory: Any,
    scheduler: Any,
    workflow_registry: Any,
    owner_email: str,
    payload: dict[str, Any],
    creation_origin: str,
    configured_by_agent_id: str,
) -> Any:
    """Create a user-owned schedule an agent configured, after validation."""

    try:
        request_model = CreateScheduleRequest.model_validate(payload)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc

    async with session_factory() as db:
        agent = await get_agent(db, request_model.agent_id)
        if agent is None or agent.owner_email != owner_email:
            raise ValueError("Agent not found")
        if request_model.agent_profile_id is not None:
            agent_definition = AgentDefinition.model_validate(agent_to_response(agent).model_dump())
            try:
                resolve_agent_profile(
                    agent_definition,
                    request_model.agent_profile_id,
                    source="api",
                )
            except ValueError as exc:
                raise ValueError(str(exc)) from exc

    workflow_id = request_model.workflow_id
    if request_model.precheck and not workflow_id:
        raise ValueError("precheck requires a workflow_id")
    async with session_factory() as db:
        trigger_lineages = await validated_trigger_lineages(
            db,
            request_model.trigger_lineages,
            schedule_type=request_model.schedule_type,
            precheck=request_model.precheck,
            owner_email=owner_email,
            agent_id=request_model.agent_id,
        )
    if isinstance(workflow_id, str) and workflow_id.strip():
        workflow = await workflow_registry.get(
            workflow_id, owner_email=owner_email, include_disabled=True
        )
        if workflow is None:
            raise ValueError("Workflow not found")
        if str(getattr(workflow, "lifecycle", "persistent")) != "persistent":
            raise ValueError("Schedules require a persistent workflow")

    if request_model.schedule_type == "cron" and request_model.cron_expr:
        try:
            from croniter import croniter

            croniter(str(request_model.cron_expr))
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Invalid cron expression: {exc}") from exc

    now = datetime.now(UTC)
    temp_sched = type(
        "_S",
        (),
        {
            "schedule_type": request_model.schedule_type,
            "cron_expr": request_model.cron_expr,
            "interval_seconds": request_model.interval_seconds,
            "one_shot_at": request_model.one_shot_at,
            "timezone": request_model.timezone,
            "last_fired_at": None,
        },
    )()
    scheduler_instance = scheduler
    if scheduler_instance is None:
        from cognis.core.scheduler import Scheduler

        scheduler_instance = Scheduler.__new__(Scheduler)
    next_fire = scheduler_instance._compute_next_fire(temp_sched, now)

    CompletionDeliveryPolicy(
        completion_mode_family=request_model.completion_mode_family,
        allow_silent_completion=bool(request_model.allow_silent_completion),
        on_finish_instructions=request_model.on_finish_instructions,
    )
    task_template = dict(request_model.task_template)
    if request_model.session_policy:
        task_template["session_policy"] = request_model.session_policy.model_dump()

    async with session_factory() as db:
        created_row = await create_schedule(
            db,
            name=request_model.name,
            description=request_model.description,
            schedule_type=request_model.schedule_type,
            cron_expr=request_model.cron_expr,
            interval_seconds=request_model.interval_seconds,
            one_shot_at=request_model.one_shot_at,
            timezone=request_model.timezone,
            agent_id=request_model.agent_id,
            agent_profile_id=request_model.agent_profile_id,
            workflow_id=request_model.workflow_id,
            task_template=task_template,
            enabled=bool(request_model.enabled),
            max_concurrent_runs=int(request_model.max_concurrent_runs),
            delete_after_run=bool(request_model.delete_after_run),
            completion_mode_family=request_model.completion_mode_family,
            allow_silent_completion=bool(request_model.allow_silent_completion),
            on_finish_instructions=request_model.on_finish_instructions,
            interaction_mode_override=request_model.interaction_mode_override,
            next_fire_at=next_fire,
            created_by=owner_email,
            creation_origin=creation_origin,
            configured_by_agent_id=configured_by_agent_id,
            precheck=request_model.precheck,
            trigger_lineages=trigger_lineages,
        )
        await db.commit()
        row = await get_schedule(db, created_row.schedule_id)

    if scheduler is not None and row is not None:
        await scheduler.notify_schedule_changed(row.schedule_id)
    return row
