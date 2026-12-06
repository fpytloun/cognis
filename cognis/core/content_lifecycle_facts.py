"""Candidate facts for lifecycle rules and the SQL superset that narrows them.

A candidate is a document (its head and live revisions) or a temporary upload.
:func:`facts_subquery` selects, per candidate, every field a condition can read;
:func:`superset_clause` turns a condition tree into a SQL filter over those
columns that never drops a match. Translatable leaves become exact two-valued
SQL (NULLs handled explicitly, so ``not`` stays exact); regex, case-insensitive
and non-prefix glob leaves become TRUE (or their label's existence), and ``not``
over anything inexact becomes TRUE as a whole. The exact tree is then evaluated
in Python (:func:`cognis.core.content_lifecycle_rules.evaluate`) on values read
through the same expressions.

These reads are system reads: they never record document access.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from cognis.core.content_access import TRACKING_STARTED_KEY
from cognis.core.content_lifecycle import (
    SYSTEM_NAMESPACES,
    SYSTEM_PURPOSES,
    TRASHABLE_ARTIFACT_STATUSES,
)
from cognis.core.content_lifecycle_rules import (
    Candidate,
    Condition,
    ConditionAll,
    ConditionLeaf,
    ConditionNot,
    ContentFacts,
    RevisionFacts,
    field_type,
    parse_duration,
    utc,
)
from cognis.core.content_refs import RICH_SOURCE_MIME_TYPE
from cognis.store.content_liveness import (
    artifact_has_newer_live_revision,
    artifact_live_clause,
    deliverable_has_newer_live_revision,
    deliverable_live_clause,
)
from cognis.store.feedback_models import FeedbackShareRow, FeedbackSubjectRow
from cognis.store.models import (
    CONTENT_DELETED_STATUS,
    CONTENT_TRASHED_STATUS,
    ArtifactRecordRow,
    ChatAttachmentRow,
    ContentAccessRow,
    ContentLabelRow,
    Conversation,
    DeliverableRow,
    DocumentFavorite,
    DocumentUserGrant,
    Setting,
)

ContentKind = Literal["artifact", "deliverable"]

PAGE_SIZE = 2_000
_CHUNK = 500
_CLOSED = (CONTENT_TRASHED_STATUS, CONTENT_DELETED_STATUS)
_UPLOAD_PURPOSES = ("chat_input", "channel_input", "action_input")
_TOOL_PURPOSES = ("tool_output", "tool_artifact")
_FLAGS = ("is_shared", "has_public_link", "is_favorite", "in_project", "chat_attachment")
_AGE_COLUMNS = {
    "created_age": "created_at",
    "modified_age": "modified_at",
    "access_age": "accessed_at",
}


def _flag(condition: Any) -> Any:
    return sa.case((condition, 1), else_=0)


def _text(value: Any = None) -> Any:
    return sa.cast(sa.null() if value is None else value, sa.String)


def _effective_access(last: Any, head_created: Any, tracking_start: datetime) -> Any:
    """coalesce(last access, greatest(head created_at, tracking start))."""
    start = sa.literal(tracking_start, sa.TIMESTAMP(timezone=True))
    return sa.type_coerce(
        sa.case(
            (last.is_not(None), last),
            (head_created > start, head_created),
            else_=start,
        ),
        sa.TIMESTAMP(timezone=True),
    )


def _shared(kind: str, lineage: Any) -> Any:
    grant = DocumentUserGrant
    return sa.exists().where(
        grant.kind == kind, grant.lineage_id == lineage, grant.revoked == sa.false()
    )


def _public_link(lineage: Any, now: datetime) -> Any:
    share, subject = FeedbackShareRow, FeedbackSubjectRow
    return sa.exists().where(
        share.subject_id == subject.subject_id,
        subject.lineage_id == lineage,
        share.revoked == sa.false(),
        share.expires_at > now,
    )


def _favorite(kind: str, lineage: Any) -> Any:
    favorite = DocumentFavorite
    return sa.exists().where(favorite.kind == kind, favorite.lineage_id == lineage)


def _lineage_totals(
    model: Any, live: Any, owners: Sequence[str] | None, lineages: Sequence[str] | None
) -> Any:
    """Per lineage: live revision count, bytes and first creation, and over every row
    not in Trash (what a document Trash moves) the latest hold and newest creation."""
    row = aliased(model, name=f"lifecycle_{model.__tablename__}_rows")
    key = row.deliverable_id if model is DeliverableRow else row.artifact_id
    lineage = sa.func.coalesce(row.lineage_id, key)
    is_live = live(row)
    if model is DeliverableRow:
        size = (
            row.content_size
            + sa.func.coalesce(row.rich_size, 0)
            + sa.func.coalesce(row.outputs_size, 0)
        )
    else:
        size = row.size_bytes
    statement = sa.select(
        lineage.label("lineage_key"),
        sa.func.count(sa.case((is_live, 1))).label("revision_count"),
        sa.func.sum(sa.case((is_live, sa.cast(size, sa.BigInteger)))).label("total_bytes"),
        sa.func.sum(sa.case((is_live, sa.cast(row.stored_bytes, sa.BigInteger)))).label(
            "stored_bytes"
        ),
        sa.func.min(sa.case((is_live, row.created_at))).label("first_created_at"),
        sa.func.max(row.retention_hold_until).label("held_until"),
    ).where(row.status.not_in(_CLOSED))
    if owners is not None:
        statement = statement.where(row.owner_email.in_(owners))
    if lineages is not None:
        statement = statement.where(lineage.in_(lineages))
    return statement.group_by(lineage).subquery(f"lifecycle_{model.__tablename__}_totals")


def facts_subquery(
    kind: ContentKind,
    *,
    upload: bool,
    now: datetime,
    tracking_start: datetime,
    owners: Sequence[str] | None = None,
    lineages: Sequence[str] | None = None,
) -> Any:
    """One row per candidate with every condition field, named as ``ContentFacts``.

    Documents are trashable heads (the highest live revision); uploads are
    temporary artifact heads. System-owned files never appear. ``owners`` and
    ``lineages`` limit the candidates (and the per-lineage totals) to these.
    """
    access = ContentAccessRow
    if kind == "artifact":
        a = ArtifactRecordRow
        lineage = sa.func.coalesce(a.lineage_id, a.artifact_id)
        totals = _lineage_totals(ArtifactRecordRow, artifact_live_clause, owners, lineages)
        conversation = aliased(Conversation, name="lifecycle_chat")
        attached = aliased(Conversation, name="lifecycle_attached_chat")
        status = a.status == "temporary" if upload else a.status.in_(TRASHABLE_ARTIFACT_STATUSES)
        conditions = [
            status,
            a.deleted_at.is_(None),
            a.purpose.not_in(SYSTEM_PURPOSES),
            a.namespace.not_in(SYSTEM_NAMESPACES),
            sa.not_(artifact_has_newer_live_revision(a)),
        ]
        if owners is not None:
            conditions.append(a.owner_email.in_(owners))
        if lineages is not None:
            conditions.append(lineage.in_(lineages))
        chat = sa.or_(
            sa.and_(
                a.message_role.is_not(None),
                sa.exists().where(
                    conversation.conversation_id == a.conversation_id,
                    conversation.status != "deleted",
                ),
            ),
            sa.exists().where(
                ChatAttachmentRow.artifact_id == a.artifact_id,
                attached.conversation_id == ChatAttachmentRow.conversation_id,
                attached.status != "deleted",
            ),
        )
        origin = sa.case(
            (a.purpose.in_(_TOOL_PURPOSES), "tool_output"),
            (sa.or_(a.purpose.in_(_UPLOAD_PURPOSES), a.status == "temporary"), "upload"),
            (a.author_agent_id.is_not(None), "agent"),
            else_="person",
        )
        columns = [
            sa.literal_column("'artifact'").label("content_kind"),
            lineage.label("lineage_id"),
            a.artifact_id.label("head_id"),
            a.owner_email.label("owner_email"),
            a.purpose.label("purpose"),
            a.kind.label("kind"),
            _text().label("format"),
            _text().label("presentation"),
            a.status.label("status"),
            a.mime_type.label("mime_type"),
            a.filename.label("filename"),
            _text().label("title"),
            a.project_id.label("project_id"),
            a.conversation_id.label("conversation_id"),
            a.owner_agent_id.label("owner_agent_id"),
            a.author_agent_id.label("author_agent_id"),
            a.author_email.label("author_email"),
            origin.label("origin"),
            sa.cast(a.size_bytes, sa.BigInteger).label("size_bytes"),
            totals.c.total_bytes.label("total_bytes"),
            totals.c.stored_bytes.label("stored_bytes"),
            totals.c.revision_count.label("revision_count"),
            a.revision.label("revision_number"),
            sa.type_coerce(totals.c.first_created_at, sa.TIMESTAMP(timezone=True)).label(
                "created_at"
            ),
            a.created_at.label("modified_at"),
            _effective_access(access.last_accessed_at, a.created_at, tracking_start).label(
                "accessed_at"
            ),
            _flag(_shared("artifact", lineage)).label("is_shared"),
            _flag(_public_link(lineage, now)).label("has_public_link"),
            _flag(_favorite("artifact", lineage)).label("is_favorite"),
            _flag(a.project_id.is_not(None)).label("in_project"),
            _flag(chat).label("chat_attachment"),
            sa.type_coerce(totals.c.held_until, sa.TIMESTAMP(timezone=True)).label("held_until"),
        ]
        source: Any = a
    else:
        d = DeliverableRow
        lineage = sa.func.coalesce(d.lineage_id, d.deliverable_id)
        totals = _lineage_totals(DeliverableRow, deliverable_live_clause, owners, lineages)
        conditions = [deliverable_live_clause(d), sa.not_(deliverable_has_newer_live_revision(d))]
        if owners is not None:
            conditions.append(d.owner_email.in_(owners))
        if lineages is not None:
            conditions.append(lineage.in_(lineages))
        columns = [
            sa.literal_column("'deliverable'").label("content_kind"),
            lineage.label("lineage_id"),
            d.deliverable_id.label("head_id"),
            d.owner_email.label("owner_email"),
            _text().label("purpose"),
            _text().label("kind"),
            d.format.label("format"),
            d.render_metadata["presentation"].as_string().label("presentation"),
            d.status.label("status"),
            sa.case((d.format == "rich", RICH_SOURCE_MIME_TYPE), else_=d.content_mime).label(
                "mime_type"
            ),
            _text().label("filename"),
            d.title.label("title"),
            d.project_id.label("project_id"),
            d.conversation_id.label("conversation_id"),
            d.owner_agent_id.label("owner_agent_id"),
            d.author_agent_id.label("author_agent_id"),
            d.author_email.label("author_email"),
            sa.case((d.author_agent_id.is_not(None), "agent"), else_="person").label("origin"),
            sa.cast(
                d.content_size
                + sa.func.coalesce(d.rich_size, 0)
                + sa.func.coalesce(d.outputs_size, 0),
                sa.BigInteger,
            ).label("size_bytes"),
            totals.c.total_bytes.label("total_bytes"),
            totals.c.stored_bytes.label("stored_bytes"),
            totals.c.revision_count.label("revision_count"),
            d.revision.label("revision_number"),
            sa.type_coerce(totals.c.first_created_at, sa.TIMESTAMP(timezone=True)).label(
                "created_at"
            ),
            d.created_at.label("modified_at"),
            _effective_access(access.last_accessed_at, d.created_at, tracking_start).label(
                "accessed_at"
            ),
            _flag(_shared("deliverable", lineage)).label("is_shared"),
            _flag(_public_link(lineage, now)).label("has_public_link"),
            _flag(_favorite("deliverable", lineage)).label("is_favorite"),
            _flag(d.project_id.is_not(None)).label("in_project"),
            sa.literal_column("0").label("chat_attachment"),
            sa.type_coerce(totals.c.held_until, sa.TIMESTAMP(timezone=True)).label("held_until"),
        ]
        source = d
    return (
        sa.select(*columns)
        .select_from(source)
        .outerjoin(totals, totals.c.lineage_key == lineage)
        .outerjoin(access, sa.and_(access.kind == kind, access.lineage_id == lineage))
        .where(*conditions)
        .subquery(f"lifecycle_{kind}_{'uploads' if upload else 'documents'}")
    )


# ---------------------------------------------------------------------- superset


def _glob_literal(pattern: str) -> tuple[str, bool] | None:
    """(literal, is_prefix) when a glob is plain text or text followed by one ``*``."""
    specials = set("*?[")
    if not specials & set(pattern):
        return pattern, False
    if pattern.endswith("*") and not specials & set(pattern[:-1]):
        return pattern[:-1], True
    return None


def _string_clause(column: Any, leaf: ConditionLeaf) -> tuple[Any, bool]:
    """Exact SQL for case-sensitive equality, membership and prefix globs."""
    present = column.is_not(None)
    if leaf.op == "exists":
        return present, True
    if leaf.case_insensitive:
        # SQLite and Python fold case differently outside ASCII: decide in Python.
        return (present, False) if leaf.op in ("eq", "in", "glob", "regex") else (sa.true(), False)
    if leaf.op == "ne":
        return sa.or_(column.is_(None), column != leaf.value), True
    if leaf.op == "not_in":
        return sa.or_(column.is_(None), column.not_in(leaf.value)), True
    if leaf.op == "eq":
        return sa.and_(present, column == leaf.value), True
    if leaf.op == "in":
        return sa.and_(present, column.in_(leaf.value)), True
    if leaf.op == "glob":
        found = _glob_literal(str(leaf.value))
        if found is None:
            return present, False
        literal, prefix = found
        if not prefix:
            return sa.and_(present, column == literal), True
        if not literal:
            return present, True
        return sa.and_(present, sa.func.substr(column, 1, len(literal)) == literal), True
    return present, False


@dataclass(frozen=True, slots=True)
class FactColumns:
    """Columns of a facts subquery, by condition field."""

    columns: Any

    def __getitem__(self, name: str) -> Any:
        return getattr(self.columns, _AGE_COLUMNS.get(name, name))

    def label(self, key: str, value: Callable[[Any], Any] | None = None) -> Any:
        """EXISTS a label ``key`` on the candidate's document (whose value matches)."""
        label = ContentLabelRow
        conditions = [
            label.kind == self.columns.content_kind,
            label.lineage_id == self.columns.lineage_id,
            label.key == key,
        ]
        if value is not None:
            conditions.append(value(label.value))
        return sa.exists().where(*conditions)


def superset_clause(condition: Condition, columns: FactColumns, now: datetime) -> tuple[Any, bool]:
    """A SQL filter admitting every candidate the tree matches, and whether it is exact."""
    if isinstance(condition, ConditionLeaf):
        return _leaf_clause(condition, columns, now)
    if isinstance(condition, ConditionNot):
        inner, exact = superset_clause(condition.not_, columns, now)
        return (sa.not_(inner), True) if exact else (sa.true(), False)
    children = condition.all if isinstance(condition, ConditionAll) else condition.any
    compiled = [superset_clause(child, columns, now) for child in children]
    combine = sa.and_ if isinstance(condition, ConditionAll) else sa.or_
    return combine(*(clause for clause, _ in compiled)), all(exact for _, exact in compiled)


def _leaf_clause(leaf: ConditionLeaf, columns: FactColumns, now: datetime) -> tuple[Any, bool]:
    kind = field_type(leaf.field)
    if kind == "label":
        key = leaf.field[6:]
        if leaf.op == "exists":
            return columns.label(key), True
        if leaf.op == "missing":
            return sa.not_(columns.label(key)), True
        if leaf.case_insensitive or leaf.op == "regex":
            return columns.label(key), False
        if leaf.op == "glob" and _glob_literal(str(leaf.value)) is None:
            return columns.label(key), False
        return columns.label(key, lambda value: _string_clause(value, leaf)[0]), True
    column = columns[leaf.field]
    if kind == "flag":
        return column == (1 if leaf.value else 0), True
    if kind == "age":
        cutoff = now - parse_duration(str(leaf.value))
        compared = column <= cutoff if leaf.op == "older_than" else column > cutoff
        return sa.and_(column.is_not(None), compared), True
    if kind == "number":
        if leaf.op == "between":
            low, high = leaf.value  # type: ignore[misc]
            compared = column.between(int(low), int(high))
        else:
            limit = int(leaf.value)  # type: ignore[arg-type]
            compared = {
                "lt": column < limit,
                "le": column <= limit,
                "gt": column > limit,
                "ge": column >= limit,
            }[leaf.op]
        return sa.and_(column.is_not(None), compared), True
    return _string_clause(column, leaf)


# ---------------------------------------------------------------------- loading


async def tracking_start(session: AsyncSession, now: datetime) -> datetime:
    """When access tracking started; ``now`` before it did, so nothing counts as unused."""
    value = await session.scalar(
        sa.select(Setting.value).where(Setting.key == TRACKING_STARTED_KEY)
    )
    return utc(datetime.fromisoformat(value)) if isinstance(value, str) else now


def _int(value: Any) -> int | None:
    # PostgreSQL returns numeric (Decimal) sums of bigint columns.
    return None if value is None else int(value)


def _facts(row: Any, labels: Mapping[str, str]) -> ContentFacts:
    return ContentFacts(
        content_kind=row["content_kind"],
        lineage_id=row["lineage_id"],
        head_id=row["head_id"],
        owner_email=row["owner_email"],
        purpose=row["purpose"],
        kind=row["kind"],
        format=row["format"],
        presentation=row["presentation"],
        status=row["status"],
        mime_type=row["mime_type"],
        filename=row["filename"],
        title=row["title"],
        project_id=row["project_id"],
        conversation_id=row["conversation_id"],
        owner_agent_id=row["owner_agent_id"],
        author_agent_id=row["author_agent_id"],
        author_email=row["author_email"],
        origin=row["origin"],
        size_bytes=_int(row["size_bytes"]),
        total_bytes=_int(row["total_bytes"]),
        stored_bytes=_int(row["stored_bytes"]),
        revision_count=_int(row["revision_count"]),
        revision_number=_int(row["revision_number"]),
        created_at=utc(row["created_at"]) if row["created_at"] is not None else None,
        modified_at=utc(row["modified_at"]) if row["modified_at"] is not None else None,
        accessed_at=utc(row["accessed_at"]) if row["accessed_at"] is not None else None,
        labels=dict(labels),
        **{name: bool(row[name]) for name in _FLAGS},
    )


async def _labels(
    session: AsyncSession, kind: str, lineages: Sequence[str]
) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for start in range(0, len(lineages), _CHUNK):
        rows = await session.execute(
            sa.select(ContentLabelRow.lineage_id, ContentLabelRow.key, ContentLabelRow.value).where(
                ContentLabelRow.kind == kind,
                ContentLabelRow.lineage_id.in_(lineages[start : start + _CHUNK]),
            )
        )
        for lineage_id, key, value in rows.tuples():
            found.setdefault(lineage_id, {})[key] = value
    return found


async def _revisions(
    session: AsyncSession, kind: str, lineages: Sequence[str]
) -> dict[str, list[RevisionFacts]]:
    """Live revisions of documents, with the rows Trash may take on their own."""
    found: dict[str, list[RevisionFacts]] = {}
    for start in range(0, len(lineages), _CHUNK):
        chunk = lineages[start : start + _CHUNK]
        if kind == "deliverable":
            d = DeliverableRow
            lineage = sa.func.coalesce(d.lineage_id, d.deliverable_id)
            statement: Any = sa.select(
                lineage,
                d.deliverable_id,
                d.revision,
                d.created_at,
                d.content_size
                + sa.func.coalesce(d.rich_size, 0)
                + sa.func.coalesce(d.outputs_size, 0),
                d.stored_bytes,
                d.retention_hold_until,
                sa.true(),
            ).where(lineage.in_(chunk), deliverable_live_clause(d))
        else:
            a = ArtifactRecordRow
            lineage = sa.func.coalesce(a.lineage_id, a.artifact_id)
            trashable = sa.and_(
                a.status.in_(TRASHABLE_ARTIFACT_STATUSES),
                a.purpose.not_in(SYSTEM_PURPOSES),
                a.namespace.not_in(SYSTEM_NAMESPACES),
            )
            statement = sa.select(
                lineage,
                a.artifact_id,
                a.revision,
                a.created_at,
                a.size_bytes,
                a.stored_bytes,
                a.retention_hold_until,
                trashable,
            ).where(lineage.in_(chunk), artifact_live_clause(a))
        for lineage_id, ref, revision, created_at, size, stored, held, ok in (
            await session.execute(statement)
        ).tuples():
            found.setdefault(lineage_id, []).append(
                RevisionFacts(
                    revision_id=ref,
                    revision=int(revision or 1),
                    created_at=utc(created_at),
                    original_bytes=int(size or 0),
                    stored_bytes=_int(stored),
                    held_until=utc(held) if held is not None else None,
                    trashable=bool(ok),
                )
            )
    return found


async def load_candidates(
    session: AsyncSession,
    kind: ContentKind,
    *,
    upload: bool,
    now: datetime,
    started: datetime,
    where: Callable[[FactColumns], Any] | None = None,
    owners: Sequence[str] | None = None,
    lineages: Sequence[str] | None = None,
    after: str | None = None,
    limit: int = PAGE_SIZE,
) -> list[Candidate]:
    """One keyset page of candidates (by lineage), narrowed by ``where``."""
    facts = facts_subquery(
        kind, upload=upload, now=now, tracking_start=started, owners=owners, lineages=lineages
    )
    columns = FactColumns(facts.c)
    statement = sa.select(facts)
    if where is not None:
        statement = statement.where(where(columns))
    if after is not None:
        statement = statement.where(facts.c.lineage_id > after)
    rows = list(
        (await session.execute(statement.order_by(facts.c.lineage_id).limit(limit))).mappings()
    )
    lineages = [row["lineage_id"] for row in rows]
    labels = await _labels(session, kind, lineages)
    multi = [row["lineage_id"] for row in rows if not upload and (row["revision_count"] or 0) > 1]
    revisions = await _revisions(session, kind, multi) if multi else {}
    candidates = []
    for row in rows:
        facts_row = _facts(row, labels.get(row["lineage_id"], {}))
        held = row["held_until"]
        candidates.append(
            Candidate(
                facts=facts_row,
                upload=upload,
                revisions=tuple(
                    revisions.get(row["lineage_id"])
                    or [
                        RevisionFacts(
                            revision_id=facts_row.head_id,
                            revision=int(facts_row.revision_number or 1),
                            created_at=facts_row.modified_at or now,
                            original_bytes=int(facts_row.size_bytes or 0),
                            stored_bytes=facts_row.stored_bytes,
                        )
                    ]
                ),
                held_until=utc(held) if held is not None else None,
            )
        )
    return candidates
