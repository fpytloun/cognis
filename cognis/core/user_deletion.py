"""Explicit "delete user data" for a disabled Cognis user.

Removing a user is disabling the account. Deleting the data is a separate,
explicit admin operation that refuses while anything another person or a
project depends on still belongs to the user, and otherwise removes the user's
rows in one transaction.

The row set is derived from the SQLAlchemy metadata: every column that names a
user is classified below (foreign keys to ``users.email`` are found
automatically), and rows that reference deleted rows through a foreign key are
deleted with their parent. Artifact bytes are tombstoned for the maintenance
pass; deliverable and unreferenced feedback payloads are deleted after commit;
recordings are retired in the same transaction, which stops their playback.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.recordings.service import lock_recording, retire_recording
from cognis.store.feedback_models import (
    FeedbackGrantRow,
    FeedbackPayloadRow,
    FeedbackSubjectRow,
)
from cognis.store.models import (
    RECORDING_FAMILY_PURPOSES,
    Agent,
    AgentGrantRow,
    ArtifactGrantRow,
    ArtifactRecordRow,
    AuditLog,
    Base,
    DeliverableRow,
    DocumentUserGrant,
    KnowledgebaseArtifactRow,
    KnowledgebaseGrantRow,
    KnowledgebaseRow,
    ProjectAgentRow,
    ProjectGrantRow,
    ProjectKnowledgebaseRow,
    ProjectRow,
    ProjectWorkflowRow,
    RecordingRow,
    User,
    WorkflowRow,
)
from cognis.store.queries import (
    _notify_auth_cache_invalidated,
    _queue_deliverable_payload_delete,
    lock_user,
)
from cognis.store.work_live_invalidation import forget_live_work_owner

# User columns without a foreign key whose rows belong to the user.
OWNER_COLUMNS_WITHOUT_FK: frozenset[tuple[str, str]] = frozenset(
    {
        ("agent_hook_runs", "owner_email"),
        ("agent_hooks", "owner_email"),
        ("artifact_grants", "owner_email"),
        ("artifacts", "owner_email"),
        ("audio_jobs", "owner_email"),
        ("binary_transfer_scopes", "owner_email"),
        # A person's lifecycle rules and their runs; items of instance runs that
        # name the person's content go with that content.
        ("content_lifecycle_rules", "owner_email"),
        ("content_lifecycle_runs", "owner_email"),
        ("content_lifecycle_run_items", "owner_email"),
        # A purpose reference names the owner of its referrer, whose rows go too.
        ("content_references", "target_owner"),
        ("content_trash", "owner_email"),
        ("conversation_drivers", "owner_email"),
        ("deliverables", "owner_email"),
        ("document_drafts", "owner_email"),
        ("document_favorites", "user_email"),
        ("document_user_grants", "owner_email"),
        ("document_user_grants", "principal_email"),
        ("executor_pin_notice_outbox", "user_email"),
        ("executor_recovery_notices", "user_email"),
        ("feedback_drafts", "owner_email"),
        ("feedback_grants", "principal_email"),
        ("feedback_guest_sessions", "principal_email"),
        ("feedback_preferences", "owner_email"),
        ("feedback_preflights", "owner_email"),
        ("feedback_shares", "owner_email"),
        ("feedback_staging_items", "owner_email"),
        ("feedback_staging_scopes", "owner_email"),
        ("feedback_subjects", "owner_email"),
        ("inference_bindings", "owner_email"),
        ("inference_routes", "owner_email"),
        ("llm_provider_auth_sessions", "owner_email"),
        ("llm_providers", "owner_email"),
        ("model_routing", "owner_email"),
        ("secrets", "user_email"),
        ("sessions", "user_email"),
        ("signal_destination_policies", "user_email"),
        # Owner-scope snapshots name the owner; project and instance scope IDs never match.
        ("storage_usage_daily", "scope_id"),
        ("tts_cache", "owner_email"),
        ("video_budgets", "owner_email"),
        ("video_jobs", "owner_email"),
        ("work_record_files", "owner_email"),
    }
)

# User columns kept as historical attribution on rows that are not deleted.
KEPT_ATTRIBUTION_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("artifacts", "author_email"),
        ("audit_log", "user_email"),
        ("content_labels", "set_by_email"),
        # The admin who wrote an instance lifecycle rule.
        ("content_lifecycle_rules", "created_by"),
        ("content_lifecycle_rules", "updated_by"),
        # Who trashed or restored another person's project document.
        ("content_trash", "actor_email"),
        ("content_trash", "restored_by"),
        ("deliverable_action_runs", "triggered_by"),
        ("deliverables", "author_email"),
        ("feedback_anchors", "created_by"),
        ("feedback_audit", "actor_id"),
        ("feedback_captures", "actor_id"),
        ("feedback_entries", "author_id"),
        ("feedback_submissions", "sender_email"),
        ("feedback_threads", "author_id"),
        ("llm_provider_auth_sessions", "actor_email"),
        ("step_profiles", "updated_by"),
        ("task_revision_receipts", "actor_email"),
        ("users", "disabled_by"),
    }
)

# Foreign keys to users.email that record who acted on someone else's row.
# Nullable ones are cleared; a non-null one on a kept row refuses deletion.
ATTRIBUTION_FOREIGN_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        ("agent_grants", "granted_by"),
        ("knowledgebase_grants", "granted_by"),
        ("project_agents", "added_by"),
        ("project_grants", "granted_by"),
        ("project_knowledgebases", "assigned_by"),
        ("settings", "updated_by"),
        ("task_comments", "author_email"),
    }
)

# Access rows: deleting them with the user's resource is the point, so they never
# count as other people's records (active grants are reported separately).
ACCESS_TABLES: frozenset[str] = frozenset(
    {
        "agent_grants",
        "artifact_grants",
        "document_user_grants",
        "feedback_grants",
        "feedback_guest_sessions",
        "feedback_shares",
        "knowledgebase_grants",
        "project_grants",
    }
)


def _excluded(table: sa.Table) -> bool:
    # The user row is deleted last; recordings own their aggregate lifecycle.
    return table.name == "users" or table.name.startswith("recording")


def user_columns(table: sa.Table) -> list[sa.Column[Any]]:
    """Return columns of ``table`` that identify a user, by foreign key or classification."""
    columns: list[sa.Column[Any]] = []
    for column in table.columns:
        key = (table.name, column.name)
        if (
            any(fk.column.table.name == "users" for fk in column.foreign_keys)
            or key in OWNER_COLUMNS_WITHOUT_FK
            or key in KEPT_ATTRIBUTION_COLUMNS
        ):
            columns.append(column)
    return columns


@dataclass(frozen=True)
class _Plan:
    tables: list[sa.Table]
    conditions: dict[str, sa.ColumnElement[bool]]
    owner_conditions: dict[str, sa.ColumnElement[bool]]
    nullify: list[tuple[sa.Table, sa.Column[Any], sa.ColumnElement[bool]]]
    attribution: list[tuple[sa.Table, sa.Column[Any]]]


def _plan(email: str) -> _Plan:
    tables = [table for table in Base.metadata.sorted_tables if not _excluded(table)]
    conditions: dict[str, sa.ColumnElement[bool]] = {}
    owner_conditions: dict[str, sa.ColumnElement[bool]] = {}
    nullify: list[tuple[sa.Table, sa.Column[Any], sa.ColumnElement[bool]]] = []
    attribution: list[tuple[sa.Table, sa.Column[Any]]] = []
    for table in tables:
        owned: list[sa.ColumnElement[bool]] = []
        for column in user_columns(table):
            key = (table.name, column.name)
            if key in ATTRIBUTION_FOREIGN_KEYS:
                attribution.append((table, column))
            elif key not in KEPT_ATTRIBUTION_COLUMNS:
                owned.append(column == email)
        referenced: list[sa.ColumnElement[bool]] = []
        for column in table.columns:
            for fk in column.foreign_keys:
                parent = fk.column.table
                if parent.name not in conditions:
                    continue
                if parent is table:
                    # Self references are cleared before the referenced rows go.
                    nullify.append(
                        (
                            table,
                            column,
                            column.in_(sa.select(fk.column).where(conditions[parent.name])),
                        )
                    )
                    continue
                selected = column.in_(sa.select(fk.column).where(conditions[parent.name]))
                if fk.ondelete == "SET NULL" and column.nullable:
                    nullify.append((table, column, selected))
                else:
                    referenced.append(selected)
        if owned:
            owner_conditions[table.name] = sa.or_(*owned)
        if owned or referenced:
            conditions[table.name] = sa.or_(*owned, *referenced)
    return _Plan(tables, conditions, owner_conditions, nullify, attribution)


async def _count(session: AsyncSession, statement: sa.Select[Any]) -> int:
    return int(await session.scalar(statement) or 0)


def _count_of(entity: Any, *where: sa.ColumnElement[bool]) -> sa.Select[Any]:
    return sa.select(sa.func.count()).select_from(entity).where(*where)


async def shared_dependents(session: AsyncSession, email: str) -> dict[str, int]:
    """Count what another user or a project depends on, per kind. Empty means deletable."""
    owned_agents = sa.select(Agent.agent_id).where(Agent.owner_email == email)
    owned_kbs = sa.select(KnowledgebaseRow.knowledgebase_id).where(
        KnowledgebaseRow.owner_email == email
    )
    owned_artifacts = sa.select(ArtifactRecordRow.artifact_id).where(
        ArtifactRecordRow.owner_email == email
    )
    counts = {
        "owned_projects": _count_of(ProjectRow, ProjectRow.owner_email == email),
        "project_memberships": _count_of(
            ProjectGrantRow,
            ProjectGrantRow.grantee_user_email == email,
            ProjectGrantRow.revoked_at.is_(None),
        ),
        "project_grants": _count_of(
            ProjectGrantRow,
            ProjectGrantRow.project_id.in_(
                sa.select(ProjectRow.project_id).where(ProjectRow.owner_email == email)
            ),
            ProjectGrantRow.revoked_at.is_(None),
            sa.or_(
                ProjectGrantRow.grantee_user_email.is_(None),
                ProjectGrantRow.grantee_user_email != email,
            ),
        ),
        "project_agents": _count_of(ProjectAgentRow, ProjectAgentRow.agent_id.in_(owned_agents)),
        "project_knowledgebases": _count_of(
            ProjectKnowledgebaseRow, ProjectKnowledgebaseRow.knowledgebase_id.in_(owned_kbs)
        ),
        "project_workflows": _count_of(
            ProjectWorkflowRow,
            ProjectWorkflowRow.workflow_id.in_(
                sa.select(WorkflowRow.workflow_id).where(WorkflowRow.owner_email == email)
            ),
        ),
        "document_grants": _count_of(
            DocumentUserGrant,
            DocumentUserGrant.owner_email == email,
            DocumentUserGrant.principal_email != email,
            DocumentUserGrant.revoked.is_(False),
        ),
        "agent_grants": _count_of(
            AgentGrantRow,
            AgentGrantRow.agent_id.in_(owned_agents),
            AgentGrantRow.revoked_at.is_(None),
            sa.or_(
                AgentGrantRow.grantee_user_email.is_(None),
                AgentGrantRow.grantee_user_email != email,
            ),
        ),
        "knowledgebase_grants": _count_of(
            KnowledgebaseGrantRow,
            KnowledgebaseGrantRow.knowledgebase_id.in_(owned_kbs),
            KnowledgebaseGrantRow.revoked_at.is_(None),
            KnowledgebaseGrantRow.grantee_user_email != email,
        ),
        "artifact_agent_grants": _count_of(
            ArtifactGrantRow,
            ArtifactGrantRow.owner_email == email,
            ArtifactGrantRow.agent_id.not_in(owned_agents),
        ),
        "knowledgebase_documents": _count_of(
            KnowledgebaseArtifactRow,
            KnowledgebaseArtifactRow.artifact_id.in_(owned_artifacts),
            KnowledgebaseArtifactRow.removed_at.is_(None),
            KnowledgebaseArtifactRow.knowledgebase_id.not_in(owned_kbs),
        ),
    }
    result = {kind: await _count(session, statement) for kind, statement in counts.items()}
    feedback_grants = await session.scalars(
        sa.select(FeedbackGrantRow.capabilities).where(
            FeedbackGrantRow.subject_id.in_(
                sa.select(FeedbackSubjectRow.subject_id).where(
                    FeedbackSubjectRow.owner_email == email
                )
            ),
            FeedbackGrantRow.principal_email != email,
        )
    )
    result["feedback_grants"] = sum(
        1 for capabilities in feedback_grants if any((capabilities or {}).values())
    )
    plan = _plan(email)
    # Every row the user owns that is scoped to a project, from the metadata.
    for table in plan.tables:
        owner = plan.owner_conditions.get(table.name)
        if (
            owner is None
            or "project_id" not in table.c
            or table.name in ACCESS_TABLES
            or table.name == "projects"  # counted as owned_projects
            # Trash entries are audit records; trashed rows count in their own tables.
            or table.name == "content_trash"
        ):
            continue
        scoped = [owner, table.c.project_id.is_not(None)]
        if table.name == "artifacts":
            scoped.append(table.c.status != "deleted")
        result[f"project_{table.name}"] = await _count(session, _count_of(table, *scoped))
    attributed = 0
    for table, column in plan.attribution:
        if column.nullable:
            continue
        kept = sa.not_(plan.conditions[table.name]) if table.name in plan.conditions else sa.true()
        attributed += await _count(session, _count_of(table, column == email, kept))
    result["attributed_records"] = attributed
    others = 0
    for table in plan.tables:
        owner = plan.owner_conditions.get(table.name)
        if owner is None or table.name in ACCESS_TABLES or table.name not in plan.conditions:
            continue
        # Rows reached only through the user's resources but owned by someone else.
        others += await _count(
            session, _count_of(table, plan.conditions[table.name], sa.not_(owner))
        )
    result["other_users_records"] = others
    return {kind: count for kind, count in result.items() if count}


class UserDeletionError(Exception):
    """Delete-data was refused; ``code`` and ``details`` are API-safe."""

    def __init__(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


async def delete_user_data(
    session: AsyncSession,
    email: str,
    *,
    actor_email: str,
    artifact_store: Any,
) -> dict[str, int]:
    """Delete a disabled user's data and account; return deleted row counts per table.

    The caller commits. A disabled user cannot sign in, share or receive shares,
    so the dependency check and the deletion see the same state within this
    transaction.
    """
    # Serializes with enable_user: a concurrent re-enable waits for this purge.
    user = await lock_user(session, email)
    if user is None or user.role == "system":
        raise UserDeletionError(404, "not_found", f"User {email} not found")
    # Only disabled accounts are purged, so this never removes an active admin; the
    # last active admin is protected where an admin is disabled or demoted.
    if user.is_active:
        raise UserDeletionError(
            409, "user_not_disabled", "Disable the user before deleting their data"
        )
    deleted: dict[str, int] = {}
    blocking = await shared_dependents(session, email)
    if blocking:
        raise UserDeletionError(
            409,
            "user_data_shared",
            "Other people or projects still depend on this user's content",
            {"blocking": blocking},
        )
    # Recordings first: tombstoning the family stops playback links and fences writers.
    for recording_id in list(
        await session.scalars(
            sa.select(RecordingRow.recording_id).where(RecordingRow.owner_email == email)
        )
    ):
        recording = await lock_recording(session, recording_id)
        if recording is not None:
            await retire_recording(session, recording)
            deleted["recordings"] = deleted.get("recordings", 0) + 1
    plan = _plan(email)
    now = datetime.now(UTC)
    for table, column in plan.attribution:
        if column.nullable:
            await session.execute(
                sa.update(table).where(column == email).values({column.name: None})
            )
    for table, column, selected in plan.nullify:
        await session.execute(sa.update(table).where(selected).values({column.name: None}))

    artifacts = sa.and_(
        plan.conditions["artifacts"],
        ArtifactRecordRow.status != "deleted",
        sa.or_(
            ArtifactRecordRow.purpose.is_(None),
            ArtifactRecordRow.purpose.not_in(RECORDING_FAMILY_PURPOSES),
        ),
    )
    # Maintenance deletes the bytes and then the tombstoned rows.
    result = await session.execute(
        sa.update(ArtifactRecordRow)
        .where(artifacts)
        .values(status="deleted", deleted_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    _add(deleted, "artifacts", result)
    for namespace, object_id, deliverable_id in await session.execute(
        sa.select(
            DeliverableRow.storage_namespace,
            DeliverableRow.storage_object_id,
            DeliverableRow.deliverable_id,
        ).where(plan.conditions["deliverables"])
    ):
        _queue_deliverable_payload_delete(
            session,
            artifact_store,
            namespace=namespace or "deliverables",
            object_id=object_id or deliverable_id,
            when="commit",
        )
    # Feedback rows that name a subject without a foreign key go with the subject.
    subject_ids = list(
        await session.scalars(
            sa.select(FeedbackSubjectRow.subject_id).where(plan.conditions["feedback_subjects"])
        )
    )
    for table, column in feedback_subject_references():
        if subject_ids:
            result = await session.execute(
                sa.delete(table)
                .where(column.in_(subject_ids))
                .execution_options(synchronize_session=False)
            )
            _add(deleted, table.name, result)
    for table in reversed(plan.tables):
        if table.name == "artifacts" or table.name not in plan.conditions:
            continue
        result = await session.execute(
            sa.delete(table)
            .where(plan.conditions[table.name])
            .execution_options(synchronize_session=False)
        )
        _add(deleted, table.name, result)
    await _delete_unreferenced_feedback_payloads(session, email, artifact_store, deleted)
    await session.execute(sa.delete(User).where(User.email == email))
    # The user's Work revision row is gone; the commit must not recreate it.
    forget_live_work_owner(session, email)
    _notify_auth_cache_invalidated("user", email)
    session.add(
        AuditLog(
            log_id=str(uuid.uuid4()),
            event_type="user.data_deleted",
            user_email=actor_email,
            details={"deleted_user": email, "deleted": deleted},
        )
    )
    return deleted


def feedback_subject_references() -> list[tuple[sa.Table, sa.Column[Any]]]:
    """Feedback columns that name a comment subject by value, without a foreign key."""
    return [
        (table, column)
        for table in Base.metadata.sorted_tables
        if table.name.startswith("feedback_") and table.name != "feedback_subjects"
        for column in table.columns
        if column.name.endswith("subject_id") and not column.foreign_keys
    ]


def _feedback_payload_references() -> list[sa.Column[Any]]:
    return [
        column
        for table in Base.metadata.sorted_tables
        if table.name.startswith("feedback_") and table.name != "feedback_payloads"
        for column in table.columns
        if column.name.endswith("payload_id")
    ]


async def _delete_unreferenced_feedback_payloads(
    session: AsyncSession, email: str, artifact_store: Any, deleted: dict[str, int]
) -> None:
    """Remove the user's feedback payloads that no surviving feedback row references.

    Payloads referenced by kept records (comments other people still read) stay.
    Bytes are deleted after commit, like deliverable payloads.
    """
    referenced = [
        sa.exists(sa.select(sa.literal(1)).where(column == FeedbackPayloadRow.payload_id))
        for column in _feedback_payload_references()
    ]
    payload_ids = list(
        await session.scalars(
            sa.select(FeedbackPayloadRow.payload_id).where(
                FeedbackPayloadRow.owner_id == email, sa.not_(sa.or_(*referenced))
            )
        )
    )
    if not payload_ids:
        return
    await session.execute(
        sa.delete(FeedbackPayloadRow).where(FeedbackPayloadRow.payload_id.in_(payload_ids))
    )
    deleted["feedback_payloads"] = len(payload_ids)
    for payload_id in payload_ids:
        _queue_deliverable_payload_delete(
            session, artifact_store, namespace="feedback", object_id=payload_id, when="commit"
        )


def _add(deleted: dict[str, int], name: str, result: Any) -> None:
    count = int(getattr(result, "rowcount", 0) or 0)
    if count > 0:
        deleted[name] = deleted.get(name, 0) + count
