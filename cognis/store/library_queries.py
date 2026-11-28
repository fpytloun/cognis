"""Human-facing content discovery, independent of agent runtime scopes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql.functions import FunctionElement

from cognis.store.document_people import user_grant_clause
from cognis.store.document_visibility import unmanaged_deliverable_clause
from cognis.store.models import (
    DELIVERABLE_LIVE_STATUSES,
    RECORDING_CHILD_PURPOSES,
    Agent,
    ArtifactRecordRow,
    Conversation,
    DeliverableRow,
    ManagedConversationLink,
    ProjectGrantRow,
    ProjectRow,
    RecordingRow,
    Session,
    StepRun,
    Task,
)


class _key_digest(FunctionElement[str]):  # noqa: N801 - SQL function name
    """First 32 hex characters of the SHA-256 of a text value, equal on every dialect."""

    type = sa.String()
    name = "library_key_digest"
    inherit_cache = True


@compiles(_key_digest)
def _key_digest_default(element: _key_digest, compiler: Any, **kw: Any) -> str:
    # SQLite: the connection registers this function (cognis.store.database.create_engine).
    return f"cognis_sha256_hex({compiler.process(element.clauses, **kw)})"


@compiles(_key_digest, "postgresql")
def _key_digest_postgresql(element: _key_digest, compiler: Any, **kw: Any) -> str:
    value = compiler.process(element.clauses, **kw)
    return f"substr(encode(sha256(convert_to({value}, 'UTF8')), 'hex'), 1, 32)"


def readable_projects(user_email: str) -> Any:
    """Projects a person may read; administrative status grants no content access."""
    grants = sa.select(ProjectGrantRow.project_id).where(
        ProjectGrantRow.grantee_type == "user",
        ProjectGrantRow.grantee_user_email == user_email,
        ProjectGrantRow.revoked_at.is_(None),
        ProjectGrantRow.permission.in_(("viewer", "member", "manager", "use")),
    )
    return sa.select(ProjectRow.project_id).where(
        ProjectRow.status != "deleted",
        sa.or_(ProjectRow.owner_email == user_email, ProjectRow.project_id.in_(grants)),
    )


def human_content_clause(model: Any, user_email: str) -> Any:
    """SQL equivalent of human owner/project reads, including legacy source scope."""
    projects = readable_projects(user_email)
    conversations = sa.select(Conversation.conversation_id).where(
        Conversation.visibility == "project",
        Conversation.project_id.in_(projects),
        Conversation.context_type.not_in(("agent_work", "managed_agent_conversation")),
        ~sa.exists().where(
            ManagedConversationLink.target_conversation_id == Conversation.conversation_id
        ),
    )
    shared = sa.or_(model.project_id.in_(projects), model.conversation_id.in_(conversations))
    if model is DeliverableRow:
        shared = sa.or_(
            shared,
            model.step_run_id.in_(
                sa.select(StepRun.step_run_id)
                .join(Task, Task.task_id == StepRun.task_id)
                .where(Task.visibility == "project", Task.project_id.in_(projects))
            ),
        )
        shared = sa.and_(shared, unmanaged_deliverable_clause(model))
    return sa.or_(model.owner_email == user_email, shared, user_grant_clause(model, user_email))


def discoverable_content_clause(model: Any, *, exact: bool = False) -> Any:
    """Current Library revisions, shared by browsing and lightweight name search."""
    if model is DeliverableRow:
        successor_d = aliased(DeliverableRow)
        return (
            sa.true()
            if exact
            else sa.and_(
                model.status.in_(DELIVERABLE_LIVE_STATUSES),
                ~sa.exists().where(
                    successor_d.supersedes_deliverable_id == model.deliverable_id,
                    successor_d.status.in_(DELIVERABLE_LIVE_STATUSES),
                ),
            )
        )
    successor_a = aliased(ArtifactRecordRow)

    def live(row: Any) -> Any:
        return sa.and_(
            row.status != "deleted",
            row.deleted_at.is_(None),
            sa.or_(row.expires_at.is_(None), row.expires_at > datetime.now(UTC)),
            row.purpose != "conversation_deliverable",
            # Derived recording content is reachable only through its recording.
            row.purpose.not_in(RECORDING_CHILD_PURPOSES),
            row.namespace.not_in(("avatars", "tool_outputs")),
        )

    return sa.and_(
        live(model),
        sa.true()
        if exact
        else sa.and_(
            model.status != "temporary",
            ~sa.exists().where(
                sa.or_(
                    successor_a.lineage_id == sa.func.coalesce(model.lineage_id, model.artifact_id),
                    sa.and_(
                        successor_a.lineage_id.is_(None),
                        successor_a.artifact_id
                        == sa.func.coalesce(model.lineage_id, model.artifact_id),
                    ),
                ),
                successor_a.revision > model.revision,
                successor_a.status != "temporary",
                live(successor_a),
            ),
        ),
    )


def content_origin_clause(model: Any) -> Any:
    """Canonical producer classification; attachment context is not authorship."""
    if model is DeliverableRow:
        return sa.literal("agent")
    return sa.case(
        (
            sa.or_(
                model.message_role == "user",
                model.purpose.in_(("chat_input", "channel_input")),
            ),
            "user",
        ),
        (
            sa.or_(model.message_role == "assistant", model.source_tool_call_id.is_not(None)),
            "agent",
        ),
        else_="other",
    )


def library_items(
    user_email: str, kind: str, *, exact: bool = False, ref_id: str | None = None
) -> Any:
    """Normalized metadata projection. Never reads object storage or message content.

    ``ref_id`` limits the projection, including its recursive producer lookup, to one
    document. The recursive CTE is always materialized, so an unrestricted seed would
    walk every readable document's sessions for a single-item read.
    """
    model = DeliverableRow if kind == "deliverable" else ArtifactRecordRow
    key_column = (
        DeliverableRow.deliverable_id if kind == "deliverable" else ArtifactRecordRow.artifact_id
    )
    only_ref = key_column == ref_id if ref_id is not None else sa.true()
    # Match work_project's bounded parent-session lookup, including specialist
    # output. Keep one nearest task per producer instead of multiplying rows.
    parent = aliased(Session)
    ancestors = (
        sa.select(
            Session.session_id.label("producer_id"),
            Session.session_id,
            Session.parent_session_id,
            Session.user_email,
            sa.literal(0).label("depth"),
        )
        .where(
            Session.session_id.in_(
                sa.select(model.session_id).where(only_ref, human_content_clause(model, user_email))
            )
        )
        .cte("library_session_ancestors", recursive=True)
    )
    ancestors = ancestors.union_all(
        sa.select(
            ancestors.c.producer_id,
            parent.session_id,
            parent.parent_session_id,
            parent.user_email,
            ancestors.c.depth + 1,
        )
        .join(
            parent,
            sa.and_(
                parent.session_id == ancestors.c.parent_session_id,
                parent.user_email == ancestors.c.user_email,
            ),
        )
        .where(ancestors.c.depth < 15)
    )
    # Resolve the nearest owned task once per producer session. A correlated
    # lookup rescans the whole ancestor CTE for every readable document.
    ancestor_run = aliased(StepRun)
    ancestor_task = aliased(Task)
    # Partition by task creator and collapse groups with an aggregate rather than
    # filtering: filters on the creator or row number make PostgreSQL estimate a
    # handful of rows and rescan the result per document in a nested loop.
    ranked = (
        sa.select(
            ancestors.c.producer_id,
            ancestors.c.user_email,
            ancestor_task.created_by,
            ancestor_run.task_id,
            sa.func.row_number()
            .over(
                partition_by=(
                    ancestors.c.producer_id,
                    ancestors.c.user_email,
                    ancestor_task.created_by,
                ),
                order_by=(ancestors.c.depth, ancestor_run.step_run_id),
            )
            .label("nearest"),
        )
        .join(ancestor_run, ancestor_run.session_id == ancestors.c.session_id)
        .join(ancestor_task, ancestor_task.task_id == ancestor_run.task_id)
        .subquery()
    )
    producer_task = (
        sa.select(
            ranked.c.producer_id,
            ranked.c.user_email,
            ranked.c.created_by,
            sa.func.min(sa.case((ranked.c.nearest == 1, ranked.c.task_id))).label("task_id"),
        )
        .group_by(ranked.c.producer_id, ranked.c.user_email, ranked.c.created_by)
        .subquery("library_producer_task")
    )
    session_task_id = producer_task.c.task_id
    ref = DeliverableRow.deliverable_id if kind == "deliverable" else ArtifactRecordRow.artifact_id
    projects = readable_projects(user_email)
    source_readable = sa.or_(
        Conversation.user_email == user_email,
        sa.and_(
            Conversation.visibility == "project",
            Conversation.project_id.in_(projects),
            Conversation.context_type.not_in(("agent_work", "managed_agent_conversation")),
        ),
    )
    task_readable = sa.or_(
        Task.created_by == user_email,
        sa.and_(Task.visibility == "project", Task.project_id.in_(projects)),
    )
    project_id = sa.case(
        (model.project_id.in_(projects), model.project_id),
        else_=sa.func.coalesce(Conversation.project_id, Task.project_id),
    )
    source_id = sa.case(
        (Task.task_id.is_not(None), sa.literal("task:") + Task.task_id),
        else_=Conversation.conversation_id,
    )
    source_title = sa.case(
        (
            Task.task_id.is_not(None),
            sa.literal("Task: ") + sa.func.coalesce(Task.title, "Untitled task"),
        ),
        else_=Conversation.title,
    )
    # Runs of one schedule share a folder; unscheduled tasks fold by project and title.
    schedule_ref = sa.case(
        (
            sa.and_(
                Task.task_id.is_not(None),
                Task.source_type == "scheduler",
                Task.source_ref.is_not(None),
            ),
            Task.source_ref,
        )
    )
    # Keys travel in URLs and cursors, so folded groups use a bounded digest of the full value.
    group_id = sa.case(
        (schedule_ref.is_not(None), sa.literal("schedule:") + _key_digest(schedule_ref)),
        (
            Task.task_id.is_not(None),
            sa.literal("title:")
            + _key_digest(sa.func.coalesce(Task.project_id, "") + "\x1f" + Task.title),
        ),
        else_=Conversation.conversation_id,
    )
    group_kind = sa.case(
        (schedule_ref.is_not(None), "schedule"),
        (Task.task_id.is_not(None), "title"),
        (Conversation.conversation_id.is_not(None), "conversation"),
    )
    # Only readable provenance is joined: document access alone does not expose
    # a private source's title, task ID, or project metadata.
    fields: list[sa.ColumnElement[Any] | InstrumentedAttribute[Any]] = [
        ref.label("id"),
        sa.literal(kind).label("kind"),
        (
            DeliverableRow.title
            if kind == "deliverable"
            else sa.func.coalesce(RecordingRow.title, ArtifactRecordRow.filename)
        ).label("title"),
        (DeliverableRow.format if kind == "deliverable" else ArtifactRecordRow.mime_type).label(
            "format"
        ),
        model.owner_email,
        model.author_email,
        model.author_agent_id,
        model.owner_agent_id.label("agent_id"),
        sa.func.coalesce(Agent.display_name, Agent.name).label("agent_name"),
        Agent.avatar_image_id.label("agent_avatar_image_id"),
        Agent.avatar_url.label("agent_avatar_raw_url"),
        project_id.label("project_id"),
        # Mirrors human_content_clause: project readers reach content through its own project,
        # a project-visible source chat, or (deliverables only) a project-visible step-run task.
        sa.case(
            (
                sa.or_(
                    model.project_id.is_not(None),
                    Conversation.visibility == "project",
                    sa.and_(StepRun.task_id.is_not(None), Task.visibility == "project")
                    if kind == "deliverable"
                    else sa.false(),
                ),
                True,
            ),
            else_=False,
        ).label("project_visible"),
        ProjectRow.name.label("project_name"),
        ProjectRow.avatar_image_id.label("project_avatar_image_id"),
        ProjectRow.avatar_url.label("project_avatar_raw_url"),
        ProjectRow.metadata_json["icon"].label("project_icon_raw"),
        ProjectRow.metadata_json["color"].label("project_color_raw"),
        Conversation.conversation_id,
        Conversation.title.label("conversation_title"),
        Task.task_id,
        Task.title.label("task_title"),
        source_id.label("source_id"),
        source_title.label("source_title"),
        group_id.label("group_id"),
        group_kind.label("group_kind"),
        Task.created_at.label("run_at"),
        model.lineage_id,
        model.revision,
        model.created_at,
        model.updated_at,
        (
            DeliverableRow.content_size if kind == "deliverable" else ArtifactRecordRow.size_bytes
        ).label("size_bytes"),
        model.status,
        content_origin_clause(model).label("origin"),
    ]
    if kind == "deliverable":
        fields.append(DeliverableRow.render_metadata["viewer_identity"].label("viewer_identity"))
    else:
        fields += [
            RecordingRow.status.label("recording_status"),
            RecordingRow.duration_ms.label("recording_duration_ms"),
            RecordingRow.started_at.label("recording_started_at"),
            RecordingRow.source_client.label("recording_source_client"),
            RecordingRow.title_source.label("recording_title_source"),
        ]
    stmt = (
        sa.select(*fields)
        .select_from(model)
        .outerjoin(
            Conversation,
            sa.and_(Conversation.conversation_id == model.conversation_id, source_readable),
        )
        .outerjoin(
            producer_task,
            sa.and_(
                producer_task.c.producer_id == model.session_id,
                producer_task.c.user_email == model.owner_email,
                producer_task.c.created_by == model.owner_email,
            ),
        )
    )
    if kind == "deliverable":
        stmt = stmt.outerjoin(StepRun, StepRun.step_run_id == DeliverableRow.step_run_id).outerjoin(
            Task,
            sa.and_(
                Task.task_id == sa.func.coalesce(StepRun.task_id, session_task_id), task_readable
            ),
        )
    else:
        stmt = stmt.outerjoin(
            Task, sa.and_(Task.task_id == session_task_id, task_readable)
        ).outerjoin(RecordingRow, RecordingRow.recording_id == ArtifactRecordRow.artifact_id)
    stmt = (
        stmt.outerjoin(
            ProjectRow,
            sa.and_(ProjectRow.project_id == project_id, ProjectRow.project_id.in_(projects)),
        )
        .outerjoin(Agent, Agent.agent_id == model.owner_agent_id)
        .where(only_ref, human_content_clause(model, user_email))
    )
    stmt = stmt.where(discoverable_content_clause(model, exact=exact))
    return stmt.subquery()
