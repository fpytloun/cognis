"""Step-profile application operations shared by REST and agent tools."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypedDict

from sqlalchemy import Text, cast, func, or_, select, update

from cognis.api.common import api_exception
from cognis.api.models import StepProfileCreateRequest, StepProfileResponse
from cognis.core.document_chat_policy import (
    CHAT_STEP_PROFILE_KEY,
    DOCUMENT_CHAT_KIND,
    document_chat_step_profile_id,
)
from cognis.core.management_access import ManagementActor
from cognis.core.step_profiles import (
    SEED_STEP_PROFILES,
    StepProfileDefinition,
    StepProfileRegistry,
    StepProfileUnavailableError,
    definition_from_row,
    normalize_profile_config,
    serialize_profile_config,
)
from cognis.models.workflow import StepProfileConfig, StepProfileMode
from cognis.store.local_models import lock_local_model_dispatch_guard
from cognis.store.models import (
    DELIVERABLE_LIVE_STATUSES,
    DeliverableRow,
    StepProfileRow,
    SystemAgentOverride,
    SystemWorkflowOverride,
    WorkflowRow,
)
from cognis.store.models import Agent as AgentRow
from cognis.store.models import Conversation as ConversationRow
from cognis.store.models import Schedule as ScheduleRow
from cognis.store.models import Task as TaskRow
from cognis.store.step_profiles import (
    bump_step_profile_revision,
    list_step_profile_rows,
    read_step_profile_revision,
    step_profile_row_values,
)

_PROFILE_ID_PATTERN = re.compile(r"[a-zA-Z0-9:_-]{1,80}")
# Config fields added with stored profiles. Clients written before them send
# configs without these keys; an update keeps the stored values instead of
# silently dropping rules such as the direct default's agent-group exposure.
_PRESERVED_WHEN_OMITTED = ("all_tools", "deferred", "agent_group_exposure")


class ProfileSnapshot(TypedDict):
    profiles: list[StepProfileResponse]
    revision: str


def response(definition: StepProfileDefinition) -> StepProfileResponse:
    """Return the API shape of one profile."""

    return StepProfileResponse(
        profile_id=definition.profile_id,
        name=definition.name,
        description=definition.description,
        mode=str(definition.mode),
        config=definition.config.model_dump(mode="json"),
        has_override=definition.is_system and definition.customized,
        is_custom=not definition.is_system,
        is_system=definition.is_system,
        revision=definition.revision,
    )


async def require_step_profile(
    registry: StepProfileRegistry, profile_id: str | None, referenced_by: str = "request"
) -> None:
    """Reject a reference to a profile that does not exist (``step_profile_unavailable``)."""

    if profile_id is None:
        return
    await registry.ensure_current()
    try:
        registry.require_definition(profile_id, referenced_by)
    except StepProfileUnavailableError as exc:
        raise api_exception(400, exc.code, exc.message, details=exc.details()) from exc


async def require_agent_tools_step_profile(
    registry: StepProfileRegistry, tools: dict[str, Any] | None
) -> None:
    """Reject an agent tools config whose ``step_profile_id`` names no profile."""

    profile_id = tools.get("step_profile_id") if isinstance(tools, dict) else None
    if profile_id is not None and not isinstance(profile_id, str):
        raise api_exception(400, "validation_error", "tools.step_profile_id must be a string")
    await require_step_profile(registry, profile_id or None, "agent")


# Reference kinds whose row can be moved to another profile in the same
# transaction. Workflow steps, steps pinned by runnable tasks (their digests),
# task-step chats (fork metadata) and document chats (the document's chat
# declaration, which its owner revises) must be changed or finished by their owner.
REPLACEABLE_REFERENCE_KINDS = (
    "tasks",
    "schedules",
    "agents",
    "system_agent_overrides",
    "conversations",
)
_ACTIVE_TASK_STATUSES = ("draft", "queued", "ready", "running", "paused", "failed")


@dataclass(frozen=True)
class ProfileReference:
    """One use of a step profile; the owner decides who may see its ID."""

    kind: str
    resource_id: str
    owner_email: str | None


def _workflow_step_profile_ids(definition: Any) -> set[str]:
    steps = definition.get("steps", []) if isinstance(definition, dict) else []
    if not isinstance(steps, list):
        return set()
    return {
        str(step["step_profile_id"])
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("step_profile_id"), str)
    }


def _pinned_definition(workflow_state: Any) -> Any:
    return (
        workflow_state.get("effective_workflow_definition")
        if isinstance(workflow_state, dict)
        else None
    )


def _deliverable_chat_profile(render_metadata: Any) -> str | None:
    value = (
        render_metadata.get(CHAT_STEP_PROFILE_KEY) if isinstance(render_metadata, dict) else None
    )
    return value if isinstance(value, str) else None


async def find_step_profile_references(session: Any) -> dict[str, list[ProfileReference]]:
    """Return every profile reference by profile ID.

    This is the one list of reference sources used for usage counts and
    deletion protection. Tasks count while they can still run (including
    failed tasks, which can be retried), for their own profile and for the
    workflow definition they pinned. Conversations count until deleted
    (archived chats can be restored), including chats forked from a task step,
    which keep the step's profile, and document chats, which use their
    document's declared profile. The latest revision of a document whose chat
    declares a profile counts too. A system agent override counts for the
    profile its tools override names.
    """

    references: dict[str, list[ProfileReference]] = {}

    def add(profile_id: Any, kind: str, resource_id: str, owner: str | None) -> None:
        if isinstance(profile_id, str) and profile_id:
            references.setdefault(profile_id, []).append(ProfileReference(kind, resource_id, owner))

    for workflow_id, owner, definition in await session.execute(
        select(WorkflowRow.workflow_id, WorkflowRow.owner_email, WorkflowRow.definition)
    ):
        for profile_id in _workflow_step_profile_ids(definition):
            add(profile_id, "workflows", workflow_id, owner)
    for workflow_id, owner, overrides in await session.execute(
        select(
            SystemWorkflowOverride.workflow_id,
            SystemWorkflowOverride.owner_email,
            SystemWorkflowOverride.step_overrides,
        )
    ):
        for step in overrides.values() if isinstance(overrides, dict) else []:
            if isinstance(step, dict):
                add(step.get("step_profile_id"), "system_workflow_overrides", workflow_id, owner)
    for task_id, owner, profile_id, workflow_state in await session.execute(
        select(
            TaskRow.task_id, TaskRow.created_by, TaskRow.step_profile_id, TaskRow.workflow_state
        ).where(TaskRow.status.in_(_ACTIVE_TASK_STATUSES))
    ):
        add(profile_id, "tasks", task_id, owner)
        for pinned in _workflow_step_profile_ids(_pinned_definition(workflow_state)):
            add(pinned, "task_workflows", task_id, owner)
    for schedule_id, owner, profile_id in await session.execute(
        select(ScheduleRow.schedule_id, ScheduleRow.created_by, ScheduleRow.step_profile_id).where(
            ScheduleRow.step_profile_id.is_not(None)
        )
    ):
        add(profile_id, "schedules", schedule_id, owner)
    for agent_id, owner, tools in await session.execute(
        select(AgentRow.agent_id, AgentRow.owner_email, AgentRow.tools)
    ):
        add(
            tools.get("step_profile_id") if isinstance(tools, dict) else None,
            "agents",
            agent_id,
            owner,
        )
    for agent_id, owner, tools in await session.execute(
        select(
            SystemAgentOverride.agent_id,
            SystemAgentOverride.owner_email,
            SystemAgentOverride.tools_override,
        )
    ):
        add(
            tools.get("step_profile_id") if isinstance(tools, dict) else None,
            "system_agent_overrides",
            agent_id,
            owner,
        )
    # A conversation's context data is its platform data (flat).
    for conversation_id, owner, profile_id, context_data in await session.execute(
        select(
            ConversationRow.conversation_id,
            ConversationRow.user_email,
            ConversationRow.step_profile_id,
            ConversationRow.context_data,
        ).where(
            ConversationRow.status != "deleted",
            or_(
                ConversationRow.step_profile_id.is_not(None),
                ConversationRow.context_data["forked_from"].as_string() == "task_step",
                ConversationRow.context_data["kind"].as_string() == DOCUMENT_CHAT_KIND,
            ),
        )
    ):
        add(profile_id, "conversations", conversation_id, owner)
        data = context_data if isinstance(context_data, dict) else {}
        if data.get("forked_from") == "task_step":
            add(data.get("step_profile_id"), "task_step_chats", conversation_id, owner)
        add(document_chat_step_profile_id(data), "document_chats", conversation_id, owner)
    # Latest live declaring revision per document lineage: (revision, owner, profile).
    declared: dict[str, tuple[int, str | None, str]] = {}
    for lineage_id, revision, deliverable_id, owner, render_metadata in await session.execute(
        select(
            DeliverableRow.lineage_id,
            DeliverableRow.revision,
            DeliverableRow.deliverable_id,
            DeliverableRow.owner_email,
            DeliverableRow.render_metadata,
        ).where(
            DeliverableRow.status.in_(DELIVERABLE_LIVE_STATUSES),
            cast(DeliverableRow.render_metadata, Text).like(f"%{CHAT_STEP_PROFILE_KEY}%"),
        )
    ):
        chat_profile = _deliverable_chat_profile(render_metadata)
        key = lineage_id or deliverable_id
        if chat_profile and revision >= declared.get(key, (-1, None, ""))[0]:
            declared[key] = (revision, owner, chat_profile)
    if declared:
        # The chat reads its declaration from the lineage head: the highest
        # live revision (get_deliverable_lineage_head), so only that one counts.
        heads = dict(
            (
                await session.execute(
                    select(DeliverableRow.lineage_id, func.max(DeliverableRow.revision))
                    .where(
                        DeliverableRow.lineage_id.in_(list(declared)),
                        DeliverableRow.status.in_(DELIVERABLE_LIVE_STATUSES),
                    )
                    .group_by(DeliverableRow.lineage_id)
                )
            ).all()
        )
        for key, (revision, owner, profile_id) in declared.items():
            if revision >= heads.get(key, revision):
                add(profile_id, "deliverables", key, owner)
    return references


def reference_counts(references: list[ProfileReference]) -> dict[str, int]:
    """Count references by kind; counts disclose no resource."""

    counts: dict[str, int] = {}
    for reference in references:
        counts[reference.kind] = counts.get(reference.kind, 0) + 1
    return counts


def visible_references(
    references: list[ProfileReference], viewer_email: str
) -> dict[str, list[str]]:
    """Return the IDs the viewer owns, by kind (admins see only counts of the rest)."""

    visible: dict[str, list[str]] = {}
    for reference in references:
        if reference.owner_email == viewer_email:
            visible.setdefault(reference.kind, []).append(reference.resource_id)
    return visible


def references_replaceable(references: list[ProfileReference]) -> bool:
    """Return whether every reference can move to a replacement profile."""

    return all(reference.kind in REPLACEABLE_REFERENCE_KINDS for reference in references)


async def _replace_references(
    session: Any, profile_id: str, replacement_id: str, references: list[ProfileReference]
) -> None:
    """Move replaceable references, re-checking each row still names the profile."""

    ids: dict[str, list[str]] = {}
    for reference in references:
        ids.setdefault(reference.kind, []).append(reference.resource_id)
    if ids.get("tasks"):
        await session.execute(
            update(TaskRow)
            .where(
                TaskRow.task_id.in_(ids["tasks"]),
                TaskRow.step_profile_id == profile_id,
                TaskRow.status.in_(_ACTIVE_TASK_STATUSES),
            )
            .values(step_profile_id=replacement_id)
        )
    if ids.get("schedules"):
        await session.execute(
            update(ScheduleRow)
            .where(
                ScheduleRow.schedule_id.in_(ids["schedules"]),
                ScheduleRow.step_profile_id == profile_id,
            )
            .values(step_profile_id=replacement_id)
        )
    if ids.get("conversations"):
        await session.execute(
            update(ConversationRow)
            .where(
                ConversationRow.conversation_id.in_(ids["conversations"]),
                ConversationRow.step_profile_id == profile_id,
            )
            .values(step_profile_id=replacement_id)
        )
    if ids.get("agents"):
        # Agent tools is a document: lock the rows so the edit cannot overwrite
        # a concurrent agent update (PostgreSQL; SQLite serializes writers).
        agents = await session.scalars(
            select(AgentRow).where(AgentRow.agent_id.in_(ids["agents"])).with_for_update()
        )
        for agent in agents:
            tools = agent.tools if isinstance(agent.tools, dict) else {}
            if tools.get("step_profile_id") == profile_id:
                agent.tools = {**tools, "step_profile_id": replacement_id}
    for reference in references:
        if reference.kind != "system_agent_overrides":
            continue
        override = await session.scalar(
            select(SystemAgentOverride)
            .where(
                SystemAgentOverride.owner_email == reference.owner_email,
                SystemAgentOverride.agent_id == reference.resource_id,
            )
            .with_for_update()
        )
        override_tools = override.tools_override if override is not None else None
        if isinstance(override_tools, dict) and override_tools.get("step_profile_id") == profile_id:
            override.tools_override = {**override_tools, "step_profile_id": replacement_id}


def _ordered(definitions: list[StepProfileDefinition]) -> list[StepProfileDefinition]:
    return StepProfileRegistry(definitions=definitions).list_definitions()


@dataclass(frozen=True)
class StepProfileManagement:
    """Create, edit and reset stored step profiles."""

    session_factory: Any
    registry: Any

    async def read(self) -> ProfileSnapshot:
        """Return every profile and the aggregate revision used for conflicts."""

        async with self.session_factory() as session:
            revision = await read_step_profile_revision(session)
            rows = await list_step_profile_rows(session)
            references = await find_step_profile_references(session)
        profiles = []
        for item in _ordered([definition_from_row(r) for r in rows]):
            profile = response(item)
            profile.usage = reference_counts(references.get(item.profile_id, []))
            profiles.append(profile)
        return {"profiles": profiles, "revision": revision}

    async def references(self, actor: ManagementActor, profile_id: str) -> dict[str, Any]:
        """Return what uses one profile: counts of everything, IDs the actor owns."""

        actor.require_admin()
        async with self.session_factory() as session:
            found = (await find_step_profile_references(session)).get(profile_id, [])
        return _reference_details(found, actor.email)

    async def duplicate(
        self,
        actor: ManagementActor,
        source_profile_id: str,
        profile_id: str,
        name: str | None,
        *,
        preview: bool = False,
    ) -> Any:
        """Create a custom profile with the rules of an existing one."""

        await self.registry.ensure_current()
        source = self.registry.get_definition(source_profile_id)
        if source is None:
            raise api_exception(404, "not_found", "Step profile not found")
        payload = StepProfileCreateRequest(
            profile_id=profile_id,
            name=name or f"{source.name} copy",
            description=source.description,
            mode=str(source.mode),
            config=serialize_profile_config(source.config),
        )
        return await self.mutate(actor, "create", profile_id, payload, preview=preview)

    async def mutate(
        self,
        actor: ManagementActor,
        action: str,
        profile_id: str,
        payload: Any = None,
        *,
        expected_revision: str | None = None,
        preview: bool = False,
        replacement_profile_id: str | None = None,
    ) -> Any:
        """Apply ``create``, ``update`` or ``reset`` in one transaction.

        ``reset`` restores a system profile to its seed or deletes a custom one.
        A custom profile in use is deleted only with ``replacement_profile_id``,
        which moves task, schedule, agent and conversation references to it in
        the same transaction; workflow and channel references always block.
        """

        actor.require_admin()
        if not _PROFILE_ID_PATTERN.fullmatch(profile_id):
            raise api_exception(400, "validation_error", "invalid profile_id")
        async with self.session_factory() as session:
            await lock_local_model_dispatch_guard(session)
            revision = await read_step_profile_revision(session)
            if expected_revision is not None and revision != expected_revision:
                raise api_exception(
                    409, "step_profile_conflict", "Step profiles changed; read again"
                )
            row = await session.get(StepProfileRow, profile_id)
            if action == "create":
                if row is not None:
                    raise api_exception(409, "conflict", "Step profile already exists")
                if profile_id.startswith("system:"):
                    raise api_exception(
                        400, "validation_error", "Profile IDs starting with system: are reserved"
                    )
            elif row is None:
                raise api_exception(404, "not_found", "Step profile not found")
            existing = definition_from_row(row) if row is not None else None
            after = (
                None
                if action == "reset"
                else self._definition_from_payload(profile_id, payload, existing)
            )
            references: list[ProfileReference] = []
            if action == "reset":
                assert existing is not None and row is not None
                if existing.is_system:
                    after = SEED_STEP_PROFILES[profile_id]
                else:
                    references = (await find_step_profile_references(session)).get(profile_id, [])
                    await self._check_deletable(
                        session, actor, profile_id, references, replacement_profile_id
                    )
            if preview:
                return {
                    "preview": True,
                    "profile_id": profile_id,
                    "action": action,
                    "after": None if after is None else _serialized(after),
                }
            if action == "create":
                assert after is not None
                session.add(
                    StepProfileRow(**step_profile_row_values(after), updated_by=actor.email)
                )
            elif after is None:
                assert row is not None
                if references and replacement_profile_id is not None:
                    await _replace_references(
                        session, profile_id, replacement_profile_id, references
                    )
                await session.delete(row)
            else:
                assert row is not None
                row.name = after.name
                row.description = after.description
                row.mode = str(after.mode)
                row.config = serialize_profile_config(after.config)
                row.customized = after.customized
                row.revision = int(row.revision or 0) + 1
                row.updated_by = actor.email
                row.updated_at = datetime.now(UTC)
            await session.flush()
            await bump_step_profile_revision(session, updated_by=actor.email)
            await session.commit()
            result_row = await session.get(StepProfileRow, profile_id)
            result = (
                response(definition_from_row(result_row))
                if result_row is not None
                else response(existing)
                if existing is not None
                else None
            )
        await self.registry.refresh()
        return result

    @staticmethod
    async def _check_deletable(
        session: Any,
        actor: ManagementActor,
        profile_id: str,
        references: list[ProfileReference],
        replacement_profile_id: str | None,
    ) -> None:
        if not references:
            return
        replaceable = references_replaceable(references)
        if not replaceable or replacement_profile_id is None:
            raise api_exception(
                409,
                "step_profile_in_use",
                (
                    "Step profile is used by workflows or running tasks; change them first"
                    if not replaceable
                    else "Step profile is in use; choose a replacement profile"
                ),
                details=_reference_details(references, actor.email),
            )
        if replacement_profile_id == profile_id or (
            await session.get(StepProfileRow, replacement_profile_id) is None
        ):
            raise api_exception(400, "validation_error", "Invalid replacement step profile")

    @staticmethod
    def _definition_from_payload(
        profile_id: str, payload: Any, existing: StepProfileDefinition | None
    ) -> StepProfileDefinition:
        raw_config = payload.config if isinstance(payload.config, dict) else {}
        try:
            mode = StepProfileMode(payload.mode)
            config = normalize_profile_config(StepProfileConfig.model_validate(raw_config))
        except (ValueError, TypeError) as exc:
            raise api_exception(
                400, "validation_error", "Invalid step profile configuration"
            ) from exc
        if existing is not None:
            config = config.model_copy(
                update={
                    name: getattr(existing.config, name)
                    for name in _PRESERVED_WHEN_OMITTED
                    if name not in raw_config
                }
            )
        description = getattr(payload, "description", None)
        return StepProfileDefinition(
            profile_id=profile_id,
            name=payload.name or (existing.name if existing is not None else profile_id),
            description=(
                description
                if isinstance(description, str)
                else (existing.description if existing is not None else "")
            ),
            mode=mode,
            config=config,
            is_system=existing.is_system if existing is not None else False,
            customized=existing is not None and existing.is_system,
        )


def _reference_details(references: list[ProfileReference], viewer_email: str) -> dict[str, Any]:
    return {
        "counts": reference_counts(references),
        "references": visible_references(references, viewer_email),
        "replaceable": references_replaceable(references),
    }


def _serialized(definition: StepProfileDefinition) -> dict[str, Any]:
    return {
        "name": definition.name,
        "description": definition.description,
        "mode": str(definition.mode),
        "config": serialize_profile_config(definition.config),
    }
