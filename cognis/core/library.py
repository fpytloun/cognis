"""Paginated Library application boundary for authenticated human readers."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

import sqlalchemy as sa
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.content_labels import (
    EMPTY_LABELS_VERSION,
    document_labels,
    labels_version,
    last_accessed,
)
from cognis.core.deliverable_icon import DeliverableIcon, deliverable_icon
from cognis.core.image_variants import avatar_image_url
from cognis.core.project_identity import project_color
from cognis.core.storage_stats import document_totals
from cognis.models.recordings import RecordingSummary
from cognis.store.document_favorites import favorite_expression
from cognis.store.library_queries import library_items
from cognis.store.queries import disabled_user_emails


class LibraryFilters(BaseModel):
    """Metadata filters shared by flat and lazy grouped browsing."""

    kind: Literal["deliverable", "artifact"] = "deliverable"
    q: str = Field(default="", max_length=200)
    project_id: str | None = None
    conversation_id: str | None = None
    source_id: str | None = None
    group_id: str | None = None
    agent_id: str | None = None
    origin: Literal["all", "user", "agent", "other"] = "all"
    ownership: Literal["all", "mine", "shared"] = "all"
    format: str | None = None
    after: datetime | None = None
    before: datetime | None = None
    sort: Literal["updated", "created"] = "updated"
    favorites: bool = False


class LibraryItem(BaseModel):
    """List/detail metadata; payloads are fetched separately by exact reference."""

    id: str
    kind: Literal["deliverable", "artifact"]
    title: str | None = None
    format: str
    owner_email: str | None = None
    # Set on exact item reads only; list pages leave both false.
    owner_disabled: bool = False
    author_email: str | None = None
    author_disabled: bool = False
    author_agent_id: str | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    project_id: str | None = None
    project_name: str | None = None
    conversation_id: str | None = None
    conversation_title: str | None = None
    task_id: str | None = None
    task_title: str | None = None
    source_id: str | None = None
    source_title: str | None = None
    # When the producing task run started; null for content without a readable task.
    run_at: datetime | None = None
    lineage_id: str | None = None
    revision: int = 1
    # Live revisions of the document the reader can read and their original bytes; null
    # when the item is not such a revision (a temporary upload, a replaced draft).
    revision_count: int | None = None
    lineage_original_bytes: int | None = None
    # Labels of the whole document and the version a label change must name.
    labels: dict[str, str] = Field(default_factory=dict)
    labels_version: str = EMPTY_LABELS_VERSION
    # When any revision was last opened; null when not opened since tracking began.
    last_accessed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    size_bytes: int = 0
    status: str
    origin: Literal["user", "agent", "other"]
    is_readonly: bool = False
    # May move the item to Trash: its owner, or an owner or manager of its project.
    can_trash: bool = False
    is_favorite: bool = False
    # Open, visible comments on any revision of the document; owner-only.
    open_comments: int = 0
    # How the owner shares the document; empty for private and for others' items.
    sharing: list[Literal["project", "people", "link"]] = Field(default_factory=list)
    agent_avatar_url: str | None = None
    project_avatar_url: str | None = None
    project_icon: str | None = None
    project_color: str | None = None
    recording: RecordingSummary | None = None
    # The deliverable's identity icon; replaces the type icon or thumbnail when set.
    icon: DeliverableIcon | None = None
    project_visible: bool = Field(default=False, exclude=True)


class LibraryPage(BaseModel):
    """A deterministic keyset page of accessible content."""

    items: list[LibraryItem]
    next_cursor: str | None = None


class LibraryGroup(BaseModel):
    """One folder with a complete matching-item count."""

    id: str
    label: str
    count: int
    # Conversation folders only: a schedule or same-title task group folds repeated runs.
    kind: Literal["conversation", "schedule", "title"] | None = None
    runs: int | None = None
    # Last activity of the folder; the start of the run for run folders.
    at: datetime | None = None


class LibraryGroupsPage(BaseModel):
    """A paginated set of folders, not a grouping of a truncated item page."""

    groups: list[LibraryGroup]
    next_cursor: str | None = None


def _to_item(row: Any, user_email: str) -> LibraryItem:
    """Map a projection row; avatar URLs follow the palette and conversation identity rules."""
    values = dict(row)
    values.pop("group_id", None)
    values.pop("group_kind", None)
    agent_image = values.pop("agent_avatar_image_id", None)
    agent_url = values.pop("agent_avatar_raw_url", None)
    project_image = values.pop("project_avatar_image_id", None)
    project_url = values.pop("project_avatar_raw_url", None)
    icon = values.pop("project_icon_raw", None)
    color = values.pop("project_color_raw", None)
    recording_status = values.pop("recording_status", None)
    viewer_identity = values.pop("viewer_identity", None)
    recording = (
        RecordingSummary(
            status=recording_status,
            duration_ms=values.pop("recording_duration_ms"),
            started_at=values.pop("recording_started_at"),
            source_client=values.pop("recording_source_client"),
            title_source=values.pop("recording_title_source"),
        )
        if recording_status is not None
        else None
    )
    for key in (
        "recording_duration_ms",
        "recording_started_at",
        "recording_source_client",
        "recording_title_source",
    ):
        values.pop(key, None)
    project_id = values.get("project_id")
    conversation_id = values.get("conversation_id")
    conversation_id = values.get("conversation_id")
    has_project = project_id is not None and bool(values.get("project_name"))
    return LibraryItem(
        **values,
        recording=recording,
        icon=deliverable_icon(values["id"], viewer_identity) if viewer_identity else None,
        is_readonly=row["owner_email"] != user_email,
        # Readers without an agent grant reach the avatar through the readable source conversation.
        agent_avatar_url=avatar_image_url(agent_image, conversation_id=conversation_id)
        if agent_image
        else agent_url,
        project_avatar_url=(avatar_image_url(project_image) if project_image else project_url)
        if has_project
        else None,
        project_icon=icon if has_project and isinstance(icon, str) and len(icon) <= 64 else None,
        project_color=project_color(project_id, {"color": color})
        if project_id and has_project
        else None,
    )


def _scope(user_email: str, filters: LibraryFilters, group_by: str = "") -> str:
    return hashlib.sha256(
        f"{user_email}:{filters.model_dump_json()}:{group_by}".encode()
    ).hexdigest()


def _cursor(scope: str, values: list[str]) -> str:
    return base64.urlsafe_b64encode(json.dumps([scope, values]).encode()).decode()


def _decode(cursor: str | None, scope: str) -> list[str] | None:
    if not cursor:
        return None
    try:
        stored_scope, values = json.loads(base64.urlsafe_b64decode(cursor))
        if (
            stored_scope != scope
            or not isinstance(values, list)
            or not all(isinstance(value, str) for value in values)
        ):
            raise ValueError
        return values
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid cursor for these filters") from exc


def _filtered(user_email: str, filters: LibraryFilters) -> Any:
    rows = library_items(user_email, filters.kind)
    favorite = favorite_expression(
        user_email, filters.kind, sa.func.coalesce(rows.c.lineage_id, rows.c.id)
    )
    stmt = sa.select(rows, favorite.label("is_favorite"))
    if filters.favorites:
        stmt = stmt.where(favorite)
    for name in ("project_id", "conversation_id", "source_id", "group_id"):
        value = getattr(filters, name)
        if value is not None:
            stmt = stmt.where(rows.c[name].is_(None) if value == "" else rows.c[name] == value)
    for name in ("agent_id", "format"):
        if value := getattr(filters, name):
            stmt = stmt.where(rows.c[name] == value)
    if filters.origin != "all":
        stmt = stmt.where(rows.c.origin == filters.origin)
    if filters.ownership == "mine":
        stmt = stmt.where(rows.c.owner_email == user_email)
    elif filters.ownership == "shared":
        stmt = stmt.where(rows.c.owner_email != user_email)
    if filters.after:
        stmt = stmt.where(rows.c.created_at >= filters.after)
    if filters.before:
        stmt = stmt.where(rows.c.created_at <= filters.before)
    for token in filters.q.strip().split():
        escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(sa.func.lower(rows.c.title).like(f"%{escaped.lower()}%", escape="\\"))
    return stmt.subquery()


async def _attach_open_comments(
    session: AsyncSession, user_email: str, items: list[LibraryItem]
) -> None:
    """Count open comments per owned document in one query, across all its revisions."""
    counts = await _open_comments_by_lineage(
        session, user_email, {item.lineage_id or item.id for item in items if not item.is_readonly}
    )
    for item in items:
        if not item.is_readonly:
            item.open_comments = counts.get(item.lineage_id or item.id, 0)


async def _attach_lineage_totals(
    session: AsyncSession, user_email: str, items: list[LibraryItem]
) -> None:
    """Revision count and original bytes of every listed document, two queries per kind."""
    kinds: tuple[Literal["deliverable", "artifact"], ...] = ("deliverable", "artifact")
    for kind in kinds:
        listed = [item for item in items if item.kind == kind]
        totals = await document_totals(
            session, user_email, kind, {item.id: item.lineage_id or item.id for item in listed}
        )
        for item in listed:
            if found := totals.get(item.id):
                item.revision_count, item.lineage_original_bytes = found


async def _attach_labels_and_access(session: AsyncSession, items: list[LibraryItem]) -> None:
    """Document labels and last access, one query per kind and table."""
    kinds: tuple[Literal["deliverable", "artifact"], ...] = ("deliverable", "artifact")
    for kind in kinds:
        listed = [item for item in items if item.kind == kind]
        if not listed:
            continue
        lineages = {item.lineage_id or item.id for item in listed}
        labels = await document_labels(session, kind, lineages)
        accessed = await last_accessed(session, kind, lineages)
        for item in listed:
            lineage = item.lineage_id or item.id
            item.labels = labels.get(lineage, {})
            item.labels_version = labels_version(item.labels)
            item.last_accessed_at = accessed.get(lineage)


async def _attach_trash_rights(
    session: AsyncSession, user_email: str, items: list[LibraryItem]
) -> None:
    """Mark what the person may move to Trash, with the rule Trash itself enforces."""
    from cognis.core.content_lifecycle import managed_projects

    foreign = {item.project_id for item in items if item.is_readonly}
    managed = await managed_projects(session, user_email, foreign)
    for item in items:
        item.can_trash = not item.is_readonly or item.project_id in managed


async def _attach_sharing(session: AsyncSession, user_email: str, items: list[LibraryItem]) -> None:
    """Describe the owner's sharing for a page in three batched queries."""
    from cognis.store.feedback_models import FeedbackShareRow, FeedbackSubjectRow
    from cognis.store.models import DocumentUserGrant, ProjectGrantRow

    owned = [item for item in items if not item.is_readonly]
    if not owned:
        return
    lineages = {item.lineage_id or item.id for item in owned}
    projects = {item.project_id for item in owned if item.project_id}
    people = set(
        await session.scalars(
            sa.select(DocumentUserGrant.lineage_id).where(
                DocumentUserGrant.owner_email == user_email,
                DocumentUserGrant.lineage_id.in_(lineages),
                DocumentUserGrant.revoked.is_(False),
            )
        )
    )
    links = set(
        await session.scalars(
            sa.select(FeedbackSubjectRow.lineage_id)
            .join(FeedbackShareRow, FeedbackShareRow.subject_id == FeedbackSubjectRow.subject_id)
            .where(
                FeedbackSubjectRow.owner_email == user_email,
                FeedbackSubjectRow.lineage_id.in_(lineages),
                FeedbackShareRow.revoked.is_(False),
                FeedbackShareRow.expires_at > datetime.now(UTC),
            )
        )
    )
    shared_projects = (
        set(
            await session.scalars(
                sa.select(ProjectGrantRow.project_id)
                .where(
                    ProjectGrantRow.project_id.in_(projects),
                    ProjectGrantRow.revoked_at.is_(None),
                )
                .distinct()
            )
        )
        if projects
        else set()
    )
    for item in owned:
        lineage = item.lineage_id or item.id
        sharing: list[Literal["project", "people", "link"]] = []
        if item.project_visible and item.project_id in shared_projects:
            sharing.append("project")
        if lineage in people:
            sharing.append("people")
        if lineage in links:
            sharing.append("link")
        item.sharing = sharing


async def _open_comments_by_lineage(
    session: AsyncSession, user_email: str, lineages: set[str]
) -> dict[str, int]:
    from cognis.store.feedback_models import FeedbackSubjectRow, FeedbackThreadRow

    if not lineages:
        return {}
    result = await session.execute(
        sa.select(FeedbackSubjectRow.lineage_id, sa.func.count(FeedbackThreadRow.thread_id))
        .join(FeedbackThreadRow, FeedbackThreadRow.subject_id == FeedbackSubjectRow.subject_id)
        .where(
            FeedbackSubjectRow.owner_email == user_email,
            FeedbackSubjectRow.lineage_id.in_(lineages),
            FeedbackThreadRow.state == "open",
            FeedbackThreadRow.hidden.is_(False),
        )
        .group_by(FeedbackSubjectRow.lineage_id)
    )
    return {str(lineage): int(count) for lineage, count in result.tuples().all()}


async def document_comment_counts(
    session: AsyncSession, user_email: str, refs: list[str]
) -> dict[str, int]:
    """Read owner-only counts for a bounded batch of exact document references.

    Shared, missing and unavailable documents all return zero; neither document
    existence nor somebody else's private review metadata is disclosed.
    """
    from cognis.store.library_queries import discoverable_content_clause
    from cognis.store.models import ArtifactRecordRow, DeliverableRow

    counts = dict.fromkeys(refs, 0)
    if not refs:
        return counts
    records = (
        (
            await session.execute(
                sa.union_all(
                    sa.select(
                        ArtifactRecordRow.artifact_id,
                        sa.func.coalesce(
                            ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id
                        ),
                    ).where(
                        ArtifactRecordRow.artifact_id.in_(refs),
                        ArtifactRecordRow.owner_email == user_email,
                        discoverable_content_clause(ArtifactRecordRow, exact=True),
                    ),
                    sa.select(
                        DeliverableRow.deliverable_id,
                        sa.func.coalesce(DeliverableRow.lineage_id, DeliverableRow.deliverable_id),
                    ).where(
                        DeliverableRow.deliverable_id.in_(refs),
                        DeliverableRow.owner_email == user_email,
                    ),
                )
            )
        )
        .tuples()
        .all()
    )
    by_lineage = await _open_comments_by_lineage(
        session, user_email, {str(lineage) for _, lineage in records}
    )
    for ref, lineage in records:
        counts[ref] = by_lineage.get(lineage, 0)
    return counts


async def browse(
    session: AsyncSession,
    user_email: str,
    filters: LibraryFilters,
    *,
    cursor: str | None = None,
    limit: int = 40,
) -> LibraryPage:
    """List authorized metadata with access applied before pagination."""
    rows = _filtered(user_email, filters)
    timestamp = rows.c.updated_at if filters.sort == "updated" else rows.c.created_at
    # A folder of task runs lists newest run first, whatever its files' own times; inside one
    # run the selected sort applies.
    by_run = bool(filters.group_id) and filters.source_id is None
    if by_run:
        timestamp = sa.func.coalesce(rows.c.run_at, timestamp)
    scope = _scope(user_email, filters)
    stmt = sa.select(rows)
    if values := _decode(cursor, scope):
        if len(values) != 2:
            raise ValueError("Invalid item cursor")
        date = datetime.fromisoformat(values[0])
        stmt = stmt.where(
            sa.or_(timestamp < date, sa.and_(timestamp == date, rows.c.id < values[1]))
        )
    records = (
        (await session.execute(stmt.order_by(timestamp.desc(), rows.c.id.desc()).limit(limit + 1)))
        .mappings()
        .all()
    )
    items = [_to_item(row, user_email) for row in records[:limit]]
    await _attach_open_comments(session, user_email, items)
    await _attach_sharing(session, user_email, items)
    await _attach_trash_rights(session, user_email, items)
    await _attach_lineage_totals(session, user_email, items)
    await _attach_labels_and_access(session, items)
    next_cursor = None
    if len(records) > limit and items:
        last = items[-1]
        date = last.updated_at if filters.sort == "updated" else last.created_at
        if by_run and last.run_at:
            date = last.run_at
        next_cursor = _cursor(scope, [date.isoformat(), last.id])
    return LibraryPage(items=items, next_cursor=next_cursor)


async def groups(
    session: AsyncSession,
    user_email: str,
    filters: LibraryFilters,
    *,
    group_by: Literal["project", "conversation", "run", "agent", "format"],
    cursor: str | None = None,
    limit: int = 40,
) -> LibraryGroupsPage:
    """List lazy folder nodes over all matching readable items."""
    rows = _filtered(user_email, filters)
    key = sa.func.coalesce(
        rows.c.group_id
        if group_by == "conversation"
        else rows.c.source_id
        if group_by == "run"
        else rows.c.format
        if group_by == "format"
        else rows.c[f"{group_by}_id"],
        "",
    )
    folded = rows.c.group_kind.in_(("schedule", "title"))
    label_column = {
        "project": rows.c.project_name,
        "conversation": sa.case((folded, rows.c.task_title), else_=rows.c.source_title),
        "run": rows.c.source_title,
        "agent": rows.c.agent_name,
        "format": rows.c.format,
    }[group_by]
    label = sa.func.coalesce(sa.func.max(label_column), f"No {group_by}")
    activity = rows.c.updated_at if filters.sort == "updated" else rows.c.created_at
    timestamp = sa.func.max(
        sa.func.coalesce(rows.c.run_at, activity) if group_by == "run" else activity
    )
    columns = [
        key.label("id"),
        label.label("label"),
        sa.func.count().label("count"),
        timestamp.label("at"),
    ]
    if group_by == "conversation":
        columns += [
            sa.func.max(rows.c.group_kind).label("kind"),
            sa.func.count(sa.distinct(rows.c.source_id)).label("runs"),
        ]
    stmt = sa.select(*columns).group_by(key)
    scope = _scope(user_email, filters, group_by)
    if values := _decode(cursor, scope):
        if len(values) != 2:
            raise ValueError("Invalid folder cursor")
        date = datetime.fromisoformat(values[0])
        stmt = stmt.having(sa.or_(timestamp < date, sa.and_(timestamp == date, key < values[1])))
    records = (
        (await session.execute(stmt.order_by(timestamp.desc(), key.desc()).limit(limit + 1)))
        .mappings()
        .all()
    )
    result = [LibraryGroup(**dict(row)) for row in records[:limit]]
    return LibraryGroupsPage(
        groups=result,
        next_cursor=_cursor(scope, [records[limit - 1]["at"].isoformat(), result[-1].id])
        if len(records) > limit and result
        else None,
    )


async def item(
    session: AsyncSession,
    user_email: str,
    kind: str,
    ref: str,
) -> LibraryItem | None:
    """Resolve an exact, independently authorized content reference."""
    rows = library_items(user_email, kind, exact=True, ref_id=ref)
    favorite = favorite_expression(user_email, kind, sa.func.coalesce(rows.c.lineage_id, rows.c.id))
    row = (
        (
            await session.execute(
                sa.select(rows, favorite.label("is_favorite")).where(rows.c.id == ref)
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    result = _to_item(row, user_email)
    await _attach_sharing(session, user_email, [result])
    await _attach_trash_rights(session, user_email, [result])
    await _attach_lineage_totals(session, user_email, [result])
    await _attach_labels_and_access(session, [result])
    disabled = await disabled_user_emails(session, [result.owner_email, result.author_email])
    result.owner_disabled = result.owner_email in disabled
    result.author_disabled = result.author_email in disabled
    return result
