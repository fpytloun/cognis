"""Storage statistics for the Library: totals, breakdowns, biggest documents, growth.

Original bytes are the bytes content had when it was written: ``artifacts.size_bytes``
and, for a deliverable, its content, Rich and outputs files. A published deliverable
also keeps a mirror artifact row with its own ID on the same object prefix; that row
is not counted again. Stored bytes are what the same files occupy in object storage
(compressed or not): recorded at write time or measured by the daily storage
inventory (``cognis.core.storage_inventory``), which also writes the daily snapshots
that growth and the inventory report read. Rows not measured yet count towards
``objects`` but not ``measured_objects``, so a ratio is computed only over measured
rows. By MIME type, a Rich deliverable counts as one Rich document (all three files)
and any other deliverable as its content type.

Every counted row falls in one category: the head (newest) revision of a document,
an older revision, or a temporary upload. Scopes are ``mine`` (the viewer owns the
content), ``project:<id>`` (a project where the viewer holds a role; totals cover the
whole project, document lists only what the viewer can read) and ``instance``
(admins; owners and sizes, titles only of the admin's own content).

Scope authorization runs on every call. Computed numbers and IDs are cached per
viewer, scope and query for ``ttl_seconds`` and carry ``computed_at``. What depends
on the viewer's current access is resolved on every response: whether a listed
document is still eligible, its title and project names.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, TypeVar, cast

import sqlalchemy as sa
from prometheus_client import Histogram
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from cognis.core.content_access import TRACKING_STARTED_KEY
from cognis.core.content_refs import RICH_SOURCE_MIME_TYPE
from cognis.core.project_access import resolve_project_role_by_id
from cognis.store.library_queries import human_content_clause, readable_projects
from cognis.store.models import (
    ARTIFACT_LIVE_STATUSES,
    DELIVERABLE_LIVE_STATUSES,
    RECORDING_CHILD_PURPOSES,
    ArtifactRecordRow,
    ContentAccessRow,
    DeliverableRow,
    ProjectRow,
    RecordingRow,
    Setting,
    StorageUsageDailyRow,
)

StorageCategoryName = Literal["head", "older", "temporary"]
StorageDimension = Literal["kind", "purpose", "mime", "project", "owner", "access_age"]
# Last opened within 30, 90 or 365 days, earlier, or not since tracking started.
ACCESS_AGE_BUCKETS = ("30d", "90d", "365d", "older", "never")
StorageLineageOrder = Literal["total_bytes", "revision_count"]
ContentKind = Literal["artifact", "deliverable"]

# The shared positive live list: a status added later (trash) stays out of these
# totals until it is counted deliberately.
_ARTIFACT_STATUSES = ARTIFACT_LIVE_STATUSES
# System-owned files that the Library never lists as documents.
_SYSTEM_NAMESPACES = ("avatars", "tool_outputs")
_BREAKDOWN_ROWS = 20
_CATEGORIES: tuple[StorageCategoryName, ...] = ("head", "older", "temporary")
_SNAPSHOT_COUNTS = (
    "objects",
    "original_bytes",
    "stored_bytes",
    "measured_objects",
    "measured_original_bytes",
)

STORAGE_STATS_QUERY_SECONDS = Histogram(
    "cognis_storage_stats_query_seconds",
    "Time to compute one Library storage statistics section (cache misses only)",
    labelnames=("section",),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)


class StorageCategory(BaseModel):
    """Objects, original and stored bytes of one category.

    ``stored_bytes`` sums the measured rows; ``measured_objects`` and
    ``measured_original_bytes`` are their count and original bytes.
    """

    category: StorageCategoryName
    objects: int
    original_bytes: int
    stored_bytes: int
    measured_objects: int
    measured_original_bytes: int


class StorageInventoryReport(BaseModel):
    """What the latest storage inventory found beyond Library content (instance scope).

    ``other`` is stored bytes of known rows outside the counted categories:
    metadata sidecars, render caches, rows awaiting deletion, replaced drafts.
    ``orphan`` objects belong to no row; ``missing`` rows have no stored object.
    Nothing is deleted on their account.
    """

    day: date
    computed_at: datetime
    other_objects: int
    other_bytes: int
    orphan_objects: int
    orphan_bytes: int
    missing_objects: int
    missing_original_bytes: int


class StorageSummary(BaseModel):
    """Totals of a scope, split into head revisions, older revisions and temporary uploads.

    ``inventory_at`` is when the latest storage inventory ran (null before the
    first); ``inventory`` is its report, for the instance scope only.
    """

    scope: str
    computed_at: datetime
    objects: int
    original_bytes: int
    stored_bytes: int
    measured_objects: int
    measured_original_bytes: int
    categories: list[StorageCategory]
    inventory_at: datetime | None = None
    inventory: StorageInventoryReport | None = None


class StorageBreakdownRow(BaseModel):
    """One value of a breakdown dimension.

    ``key`` is null for content without a value (deliverables have no purpose,
    content outside projects has no project). ``label`` names a project the
    viewer can read.
    """

    key: str | None
    label: str | None = None
    objects: int
    original_bytes: int
    # Bytes in object storage of the measured rows (the inventory measures the rest).
    stored_bytes: int = 0


class StorageBreakdownOther(BaseModel):
    """Everything beyond the largest rows, summed."""

    keys: int
    objects: int
    original_bytes: int
    stored_bytes: int = 0


class StorageBreakdown(BaseModel):
    """The largest values of one dimension, by original bytes."""

    scope: str
    computed_at: datetime
    dimension: StorageDimension
    rows: list[StorageBreakdownRow]
    other: StorageBreakdownOther | None = None
    # access_age only: when last-access tracking started; null before the first record.
    access_tracking_started_at: datetime | None = None


class StorageLineage(BaseModel):
    """One document with all its revisions. ``title`` is null when the viewer may not see it."""

    kind: ContentKind
    id: str
    lineage_id: str
    title: str | None = None
    format: str
    owner_email: str | None = None
    project_id: str | None = None
    revision_count: int
    head_bytes: int
    original_bytes: int
    first_created_at: datetime
    last_created_at: datetime


class StorageLineages(BaseModel):
    """Documents ordered by total original bytes or by revision count."""

    scope: str
    computed_at: datetime
    order: StorageLineageOrder
    items: list[StorageLineage]


class StorageGrowthDay(BaseModel):
    """Content still stored that was created on one UTC day."""

    day: date
    objects: int
    original_bytes: int


class StorageSnapshotDay(BaseModel):
    """Library content of a scope as the storage inventory measured it on one UTC day."""

    day: date
    objects: int
    original_bytes: int
    stored_bytes: int
    measured_objects: int
    measured_original_bytes: int


class StorageGrowth(BaseModel):
    """Bytes added per UTC day, oldest day first, including days without additions.

    ``snapshots`` are the daily inventory totals in the same window, oldest first,
    only for days the inventory ran.
    """

    scope: str
    computed_at: datetime
    days: list[StorageGrowthDay]
    snapshots: list[StorageSnapshotDay]


class StorageScopeError(Exception):
    """The scope is malformed or the viewer may not analyse it."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True, slots=True)
class StorageViewer:
    """The person asking; ``is_admin`` is the instance role, not content access."""

    email: str
    is_admin: bool


@dataclass(frozen=True, slots=True)
class _Scope:
    kind: Literal["mine", "project", "instance"]
    project_id: str | None = None

    @property
    def name(self) -> str:
        return f"project:{self.project_id}" if self.kind == "project" else self.kind


def parse_scope(value: str) -> _Scope:
    """Parse ``mine``, ``instance`` or ``project:<id>``."""
    if value == "mine":
        return _Scope("mine")
    if value == "instance":
        return _Scope("instance")
    prefix, _, project_id = value.partition(":")
    if prefix == "project" and project_id and len(project_id) <= 128:
        return _Scope("project", project_id)
    raise StorageScopeError(400, "invalid_scope", "Scope must be mine, project:<id> or instance")


class _utc_day(FunctionElement[str]):  # noqa: N801 - SQL function name
    """The UTC calendar day of a timestamp as YYYY-MM-DD, equal on every dialect."""

    type = sa.String()
    name = "storage_utc_day"
    inherit_cache = True


@compiles(_utc_day)
def _utc_day_default(element: _utc_day, compiler: Any, **kw: Any) -> str:
    # SQLite stores UTC timestamps as text; strftime reads them as UTC.
    return f"strftime('%Y-%m-%d', {compiler.process(element.clauses, **kw)})"


@compiles(_utc_day, "postgresql")
def _utc_day_postgresql(element: _utc_day, compiler: Any, **kw: Any) -> str:
    value = compiler.process(element.clauses, **kw)
    return f"to_char(({value}) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


class _bytewise(FunctionElement[str]):  # noqa: N801 - SQL function name
    """A text key compared byte by byte; lineage keys only need equality, not language order."""

    type = sa.String()
    name = "storage_bytewise"
    inherit_cache = True


@compiles(_bytewise)
def _bytewise_default(element: _bytewise, compiler: Any, **kw: Any) -> str:
    # SQLite compares text bytewise by default (BINARY).
    return str(compiler.process(element.clauses, **kw))


@compiles(_bytewise, "postgresql")
def _bytewise_postgresql(element: _bytewise, compiler: Any, **kw: Any) -> str:
    # Sorting partitions under a linguistic collation costs most of a statement's time.
    return f'({compiler.process(element.clauses, **kw)}) COLLATE "C"'


def counted_artifact_clause() -> Any:
    """Artifact rows these statistics count: live and not a deliverable's mirror row."""
    a = ArtifactRecordRow
    # One NOT EXISTS (not an OR around EXISTS), so PostgreSQL plans an anti-join.
    not_mirror = ~sa.exists().where(
        DeliverableRow.deliverable_id == a.artifact_id, a.purpose == "conversation_deliverable"
    )
    return sa.and_(a.status.in_(_ARTIFACT_STATUSES), a.deleted_at.is_(None), not_mirror)


def counted_deliverable_clause() -> Any:
    """Deliverable rows these statistics count: live revisions."""
    return DeliverableRow.status.in_(DELIVERABLE_LIVE_STATUSES)


def _artifact_rows(*, documents: bool, where: Sequence[Any] = ()) -> sa.Select[Any]:
    """Counted artifact rows; ``documents`` keeps only revisions the Library lists."""
    a = ArtifactRecordRow
    conditions = [counted_artifact_clause(), *where]
    if documents:
        conditions += [
            a.status != "temporary",
            a.purpose != "conversation_deliverable",
            a.purpose.not_in(RECORDING_CHILD_PURPOSES),
            a.namespace.not_in(_SYSTEM_NAMESPACES),
            sa.or_(a.expires_at.is_(None), a.expires_at > datetime.now(UTC)),
        ]
    return sa.select(
        sa.literal_column("'artifact'").label("kind"),
        a.artifact_id.label("ref"),
        _bytewise(sa.func.coalesce(a.lineage_id, a.artifact_id)).label("lineage_key"),
        a.revision.label("revision"),
        a.created_at.label("created_at"),
        a.owner_email.label("owner_email"),
        a.project_id.label("project_id"),
        a.purpose.label("purpose"),
        a.mime_type.label("format"),
        a.mime_type.label("mime"),
        sa.case((a.status == "temporary", "temporary"), else_="revision").label("bucket"),
        sa.cast(a.size_bytes, sa.BigInteger).label("original_bytes"),
        sa.cast(a.stored_bytes, sa.BigInteger).label("stored_bytes"),
        a.namespace.label("namespace"),
    ).where(*conditions)


def _deliverable_rows(*, where: Sequence[Any] = ()) -> sa.Select[Any]:
    """Live deliverable revisions with the bytes of all three stored files."""
    d = DeliverableRow
    return sa.select(
        sa.literal_column("'deliverable'").label("kind"),
        d.deliverable_id.label("ref"),
        _bytewise(sa.func.coalesce(d.lineage_id, d.deliverable_id)).label("lineage_key"),
        d.revision.label("revision"),
        d.created_at.label("created_at"),
        d.owner_email.label("owner_email"),
        d.project_id.label("project_id"),
        sa.cast(sa.null(), sa.String).label("purpose"),
        d.format.label("format"),
        sa.case((d.format == "rich", RICH_SOURCE_MIME_TYPE), else_=d.content_mime).label("mime"),
        sa.literal_column("'revision'").label("bucket"),
        sa.cast(
            d.content_size + sa.func.coalesce(d.rich_size, 0) + sa.func.coalesce(d.outputs_size, 0),
            sa.BigInteger,
        ).label("original_bytes"),
        sa.cast(d.stored_bytes, sa.BigInteger).label("stored_bytes"),
        d.storage_namespace.label("namespace"),
    ).where(counted_deliverable_clause(), *where)


def _scope_filter(model: Any, scope: _Scope, viewer: StorageViewer) -> list[Any]:
    if scope.kind == "mine":
        return [model.owner_email == viewer.email]
    if scope.kind == "project":
        return [model.project_id == scope.project_id]
    return []


def _rows(
    scope: _Scope,
    viewer: StorageViewer,
    *,
    documents: bool = False,
    readable_only: bool = False,
    created_after: datetime | None = None,
    refs: Sequence[str] | None = None,
) -> Any:
    """Union of counted artifact and deliverable rows of a scope.

    ``readable_only`` applies the Library's human read predicate, so document
    lists of a project never name content the viewer cannot open. ``refs`` limits
    the rows to these revisions.
    """

    def where(model: Any) -> list[Any]:
        conditions = _scope_filter(model, scope, viewer)
        if readable_only:
            conditions.append(human_content_clause(model, viewer.email))
        if created_after is not None:
            conditions.append(model.created_at >= created_after)
        if refs is not None:
            key = model.artifact_id if model is ArtifactRecordRow else model.deliverable_id
            conditions.append(key.in_(refs))
        return conditions

    return sa.union_all(
        _artifact_rows(documents=documents, where=where(ArtifactRecordRow)),
        _deliverable_rows(where=where(DeliverableRow)),
    ).subquery("storage_rows")


def _total(value: Any) -> int:
    # PostgreSQL returns numeric (Decimal) sums of bigint columns.
    return int(value or 0)


def _utc(value: datetime) -> datetime:
    # SQLite returns stored UTC timestamps without an offset.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _summary(
    session: AsyncSession, scope: _Scope, viewer: StorageViewer, now: datetime
) -> StorageSummary:
    rows = _rows(scope, viewer)
    # Only revisions are ranked; temporary uploads are summed without sorting them.
    rank = sa.func.row_number().over(
        partition_by=(rows.c.lineage_key, rows.c.kind),
        order_by=(rows.c.revision.desc(), rows.c.created_at.desc(), rows.c.ref.desc()),
    )
    ranked = (
        sa.select(rows.c.original_bytes, rows.c.stored_bytes, rank.label("position"))
        .where(rows.c.bucket == "revision")
        .subquery("storage_ranked")
    )
    # Categorize in a subquery: PostgreSQL rejects a GROUP BY expression whose
    # bound literals are numbered differently from the selected one.
    categorized = sa.select(
        sa.case((ranked.c.position == 1, "head"), else_="older").label("category"),
        ranked.c.original_bytes,
        ranked.c.stored_bytes,
    ).subquery("storage_categorized")

    def totals(source: Any) -> list[Any]:
        return [
            sa.func.count(),
            sa.func.coalesce(sa.func.sum(source.c.original_bytes), 0),
            sa.func.coalesce(sa.func.sum(source.c.stored_bytes), 0),
            sa.func.count(source.c.stored_bytes),
            sa.func.coalesce(
                sa.func.sum(
                    sa.case((source.c.stored_bytes.is_not(None), source.c.original_bytes), else_=0)
                ),
                0,
            ),
        ]

    result = await session.execute(
        sa.union_all(
            sa.select(categorized.c.category, *totals(categorized)).group_by(
                categorized.c.category
            ),
            sa.select(sa.literal("temporary"), *totals(rows)).where(rows.c.bucket == "temporary"),
        )
    )
    found = {
        str(name): tuple(_total(value) for value in values)
        for name, *values in result.tuples().all()
    }
    categories = [
        StorageCategory(
            category=name,
            objects=found.get(name, (0,) * 5)[0],
            original_bytes=found.get(name, (0,) * 5)[1],
            stored_bytes=found.get(name, (0,) * 5)[2],
            measured_objects=found.get(name, (0,) * 5)[3],
            measured_original_bytes=found.get(name, (0,) * 5)[4],
        )
        for name in _CATEGORIES
    ]
    inventory_at, inventory = await _latest_inventory(session, with_report=scope.kind == "instance")
    return StorageSummary(
        scope=scope.name,
        computed_at=now,
        objects=sum(item.objects for item in categories),
        original_bytes=sum(item.original_bytes for item in categories),
        stored_bytes=sum(item.stored_bytes for item in categories),
        measured_objects=sum(item.measured_objects for item in categories),
        measured_original_bytes=sum(item.measured_original_bytes for item in categories),
        categories=categories,
        inventory_at=inventory_at,
        inventory=inventory,
    )


async def _latest_inventory(
    session: AsyncSession, *, with_report: bool
) -> tuple[datetime | None, StorageInventoryReport | None]:
    """When the latest inventory ran and, for the instance scope, what it found."""
    s = StorageUsageDailyRow
    latest = await session.execute(
        sa.select(s.day, sa.func.max(s.computed_at))
        .where(s.scope_kind == "instance")
        .group_by(s.day)
        .order_by(s.day.desc())
        .limit(1)
    )
    found = latest.first()
    if found is None:
        return None, None
    day, computed_at = str(found[0]), _utc(found[1])
    if not with_report:
        return computed_at, None
    result = await session.execute(
        sa.select(
            s.category,
            sa.func.sum(s.objects),
            sa.func.sum(s.original_bytes),
            sa.func.sum(s.stored_bytes),
        )
        .where(
            s.day == day,
            s.scope_kind == "instance",
            s.category.in_(("other", "orphan", "missing")),
        )
        .group_by(s.category)
    )
    sums = {str(name): tuple(_total(v) for v in values) for name, *values in result.tuples()}
    other, orphan, missing = (sums.get(name, (0, 0, 0)) for name in ("other", "orphan", "missing"))
    return computed_at, StorageInventoryReport(
        day=date.fromisoformat(day),
        computed_at=computed_at,
        other_objects=other[0],
        other_bytes=other[2],
        orphan_objects=orphan[0],
        orphan_bytes=orphan[2],
        missing_objects=missing[0],
        missing_original_bytes=missing[1],
    )


@dataclass(frozen=True)
class SnapshotTotal:
    """Counted rows sharing one owner, project, kind and category in each scope."""

    owner_email: str | None
    project_id: str | None
    kind: ContentKind
    namespace: str
    instance_category: StorageCategoryName
    owner_category: StorageCategoryName
    project_category: StorageCategoryName
    objects: int
    original_bytes: int
    stored_bytes: int
    measured_objects: int
    measured_original_bytes: int


async def snapshot_totals(session: AsyncSession) -> list[SnapshotTotal]:
    """Totals of all counted rows, categorized as each scope's summary categorizes them.

    A document's head is ranked within the scope, so the instance, owner and project
    categories are computed separately; summing the rows of one owner or project by
    its category reproduces that scope's summary for the same data.
    """
    rows = _rows(_Scope("instance"), StorageViewer(email="", is_admin=True))
    order = (rows.c.revision.desc(), rows.c.created_at.desc(), rows.c.ref.desc())
    # Temporary uploads are ranked apart so they never displace a revision's head.
    lineage = (rows.c.lineage_key, rows.c.kind, rows.c.bucket)

    def category(*partition: Any) -> Any:
        position = sa.func.row_number().over(partition_by=(*partition, *lineage), order_by=order)
        return sa.case(
            (rows.c.bucket == "temporary", "temporary"), (position == 1, "head"), else_="older"
        )

    categorized = sa.select(
        rows.c.owner_email,
        rows.c.project_id,
        rows.c.kind,
        rows.c.namespace,
        rows.c.original_bytes,
        rows.c.stored_bytes,
        category().label("instance_category"),
        category(rows.c.owner_email).label("owner_category"),
        category(rows.c.project_id).label("project_category"),
    ).subquery("storage_snapshot_rows")
    c = categorized.c
    keys = (
        c.owner_email,
        c.project_id,
        c.kind,
        c.namespace,
        c.instance_category,
        c.owner_category,
        c.project_category,
    )
    result = await session.execute(
        sa.select(
            *keys,
            sa.func.count(),
            sa.func.coalesce(sa.func.sum(c.original_bytes), 0),
            sa.func.coalesce(sa.func.sum(c.stored_bytes), 0),
            sa.func.count(c.stored_bytes),
            sa.func.coalesce(
                sa.func.sum(sa.case((c.stored_bytes.is_not(None), c.original_bytes), else_=0)), 0
            ),
        ).group_by(*keys)
    )
    return [
        SnapshotTotal(
            owner_email=owner,
            project_id=project,
            kind=kind,
            namespace=namespace,
            instance_category=instance_category,
            owner_category=owner_category,
            project_category=project_category,
            objects=int(objects),
            original_bytes=_total(original),
            stored_bytes=_total(stored),
            measured_objects=int(measured),
            measured_original_bytes=_total(measured_original),
        )
        for (
            owner,
            project,
            kind,
            namespace,
            instance_category,
            owner_category,
            project_category,
            objects,
            original,
            stored,
            measured,
            measured_original,
        ) in result.tuples().all()
    ]


async def _breakdown(
    session: AsyncSession,
    scope: _Scope,
    viewer: StorageViewer,
    dimension: StorageDimension,
    now: datetime,
) -> StorageBreakdown:
    if dimension == "owner" and scope.kind != "instance":
        raise StorageScopeError(
            400, "invalid_dimension", "The owner breakdown is available for the instance scope"
        )
    if dimension == "access_age":
        return await _access_age(session, scope, viewer, now)
    rows = _rows(scope, viewer)
    key = {
        "kind": rows.c.kind,
        "purpose": rows.c.purpose,
        "mime": rows.c.mime,
        "project": rows.c.project_id,
        "owner": rows.c.owner_email,
    }[dimension].label("key")
    size = sa.func.coalesce(sa.func.sum(rows.c.original_bytes), 0)
    stored = sa.func.coalesce(sa.func.sum(rows.c.stored_bytes), 0)
    result = await session.execute(
        sa.select(key, sa.func.count(), size, stored)
        .group_by(key)
        .order_by(size.desc(), sa.func.count().desc(), key)
    )
    values = [
        (name, int(count), _total(total), _total(kept))
        for name, count, total, kept in result.tuples().all()
    ]
    top, rest = values[:_BREAKDOWN_ROWS], values[_BREAKDOWN_ROWS:]
    return StorageBreakdown(
        scope=scope.name,
        computed_at=now,
        dimension=dimension,
        rows=[
            StorageBreakdownRow(key=name, objects=count, original_bytes=total, stored_bytes=kept)
            for name, count, total, kept in top
        ],
        other=StorageBreakdownOther(
            keys=len(rest),
            objects=sum(item[1] for item in rest),
            original_bytes=sum(item[2] for item in rest),
            stored_bytes=sum(item[3] for item in rest),
        )
        if rest
        else None,
    )


async def _access_age(
    session: AsyncSession, scope: _Scope, viewer: StorageViewer, now: datetime
) -> StorageBreakdown:
    """Bytes by when their document was last opened, in fixed bucket order."""
    rows = _rows(scope, viewer)
    accessed = ContentAccessRow
    last = accessed.last_accessed_at
    # Bucket in a subquery: PostgreSQL rejects grouping by a CASE with bound literals.
    bucketed = (
        sa.select(
            sa.case(
                (last.is_(None), "never"),
                (last >= now - timedelta(days=30), "30d"),
                (last >= now - timedelta(days=90), "90d"),
                (last >= now - timedelta(days=365), "365d"),
                else_="older",
            ).label("bucket"),
            rows.c.original_bytes,
            rows.c.stored_bytes,
        )
        .select_from(
            rows.outerjoin(
                accessed,
                sa.and_(accessed.kind == rows.c.kind, accessed.lineage_id == rows.c.lineage_key),
            )
        )
        .subquery("storage_access_age")
    )
    result = await session.execute(
        sa.select(
            bucketed.c.bucket,
            sa.func.count(),
            sa.func.coalesce(sa.func.sum(bucketed.c.original_bytes), 0),
            sa.func.coalesce(sa.func.sum(bucketed.c.stored_bytes), 0),
        ).group_by(bucketed.c.bucket)
    )
    found = {
        name: (int(count), _total(size), _total(kept))
        for name, count, size, kept in result.tuples().all()
    }
    started = await session.scalar(
        sa.select(Setting.value).where(Setting.key == TRACKING_STARTED_KEY)
    )
    return StorageBreakdown(
        scope=scope.name,
        computed_at=now,
        dimension="access_age",
        rows=[
            StorageBreakdownRow(
                key=name,
                objects=found.get(name, (0, 0, 0))[0],
                original_bytes=found.get(name, (0, 0, 0))[1],
                stored_bytes=found.get(name, (0, 0, 0))[2],
            )
            for name in ACCESS_AGE_BUCKETS
        ],
        access_tracking_started_at=_utc(datetime.fromisoformat(started))
        if isinstance(started, str)
        else None,
    )


async def _lineages(
    session: AsyncSession,
    scope: _Scope,
    viewer: StorageViewer,
    order: StorageLineageOrder,
    limit: int,
    now: datetime,
) -> StorageLineages:
    rows = _rows(scope, viewer, documents=True, readable_only=scope.kind == "project")
    # One window for every column, so the rows are sorted and scanned once. The bytewise
    # lineage key comes first: it tells partitions apart without comparing the kind.
    window: dict[str, Any] = {
        "partition_by": (rows.c.lineage_key, rows.c.kind),
        "order_by": (rows.c.revision.desc(), rows.c.created_at.desc(), rows.c.ref.desc()),
        "rows": (None, None),
    }
    ranked = sa.select(
        rows.c.kind,
        rows.c.ref,
        rows.c.lineage_key,
        rows.c.format,
        rows.c.owner_email,
        rows.c.project_id,
        rows.c.original_bytes.label("head_bytes"),
        sa.func.count().over(**window).label("revision_count"),
        sa.func.sum(rows.c.original_bytes).over(**window).label("total_bytes"),
        sa.func.min(rows.c.created_at).over(**window).label("first_created_at"),
        sa.func.max(rows.c.created_at).over(**window).label("last_created_at"),
        sa.func.row_number().over(**window).label("position"),
    ).subquery("storage_lineages")
    stmt = sa.select(ranked).where(ranked.c.position == 1)
    if order == "revision_count":
        stmt = stmt.where(ranked.c.revision_count > 1).order_by(
            ranked.c.revision_count.desc(), ranked.c.total_bytes.desc()
        )
    else:
        stmt = stmt.order_by(ranked.c.total_bytes.desc(), ranked.c.revision_count.desc())
    stmt = stmt.order_by(ranked.c.kind, ranked.c.lineage_key).limit(limit)
    records = (await session.execute(stmt)).mappings().all()
    # Titles are added per response by _present_lineages, never cached.
    return StorageLineages(
        scope=scope.name,
        computed_at=now,
        order=order,
        items=[
            StorageLineage(
                kind=record["kind"],
                id=record["ref"],
                lineage_id=record["lineage_key"],
                format=record["format"],
                owner_email=record["owner_email"],
                project_id=record["project_id"],
                revision_count=int(record["revision_count"]),
                head_bytes=_total(record["head_bytes"]),
                original_bytes=_total(record["total_bytes"]),
                first_created_at=_utc(record["first_created_at"]),
                last_created_at=_utc(record["last_created_at"]),
            )
            for record in records
        ],
    )


async def _present_lineages(
    session: AsyncSession, scope: _Scope, viewer: StorageViewer, ranking: StorageLineages
) -> StorageLineages:
    """Check a fresh or cached ranking against current eligibility, then add titles.

    A listed revision that is no longer in scope, no longer a live Library document
    or (in a project) no longer readable is dropped. Titles are read now: the
    viewer's own content and, in a project, readable content; never other
    people's content on the instance scope.
    """
    if not ranking.items:
        return ranking
    rows = _rows(
        scope,
        viewer,
        documents=True,
        readable_only=scope.kind == "project",
        refs=[item.id for item in ranking.items],
    )
    # Eligibility and titles come from one statement, so they share one snapshot: a
    # title is never read after the access that allows it has changed.
    named = rows.c.owner_email == viewer.email if scope.kind == "instance" else sa.true()
    title = sa.case(
        (
            rows.c.kind == "artifact",
            sa.func.coalesce(RecordingRow.title, ArtifactRecordRow.filename),
        ),
        else_=DeliverableRow.title,
    )
    current = await session.execute(
        sa.select(rows.c.kind, rows.c.ref, sa.case((named, title)))
        .select_from(rows)
        .outerjoin(
            ArtifactRecordRow,
            sa.and_(rows.c.kind == "artifact", ArtifactRecordRow.artifact_id == rows.c.ref),
        )
        .outerjoin(RecordingRow, RecordingRow.recording_id == ArtifactRecordRow.artifact_id)
        .outerjoin(
            DeliverableRow,
            sa.and_(rows.c.kind == "deliverable", DeliverableRow.deliverable_id == rows.c.ref),
        )
    )
    titles = {(kind, ref): value for kind, ref, value in current.tuples().all()}
    return ranking.model_copy(
        update={
            "items": [
                item.model_copy(update={"title": titles[(item.kind, item.id)] or None})
                for item in ranking.items
                if (item.kind, item.id) in titles
            ]
        }
    )


async def _label_projects(
    session: AsyncSession, scope: _Scope, viewer: StorageViewer, breakdown: StorageBreakdown
) -> StorageBreakdown:
    """Name the projects of a fresh or cached project breakdown the viewer can read now."""
    project_ids = [row.key for row in breakdown.rows if row.key is not None]
    if breakdown.dimension != "project" or not project_ids:
        return breakdown
    result = await session.execute(
        sa.select(ProjectRow.project_id, ProjectRow.name).where(
            ProjectRow.project_id.in_(project_ids),
            ProjectRow.project_id.in_(readable_projects(viewer.email)),
        )
    )
    labels = {str(project_id): str(name) for project_id, name in result.tuples().all()}
    return breakdown.model_copy(
        update={
            "rows": [
                row.model_copy(update={"label": labels.get(row.key) if row.key else None})
                for row in breakdown.rows
            ]
        }
    )


async def _growth(
    session: AsyncSession, scope: _Scope, viewer: StorageViewer, days: int, now: datetime
) -> StorageGrowth:
    today = now.astimezone(UTC).date()
    first = today - timedelta(days=days - 1)
    start = datetime(first.year, first.month, first.day, tzinfo=UTC)
    rows = _rows(scope, viewer, created_after=start)
    day = _utc_day(rows.c.created_at).label("day")
    result = await session.execute(
        sa.select(day, sa.func.count(), sa.func.coalesce(sa.func.sum(rows.c.original_bytes), 0))
        .group_by(day)
        .order_by(day)
    )
    added = {
        date.fromisoformat(str(value)): (int(count), _total(size))
        for value, count, size in result.tuples().all()
    }
    series = [first + timedelta(days=offset) for offset in range(days)]
    return StorageGrowth(
        scope=scope.name,
        computed_at=now,
        days=[
            StorageGrowthDay(
                day=value,
                objects=added.get(value, (0, 0))[0],
                original_bytes=added.get(value, (0, 0))[1],
            )
            for value in series
        ],
        snapshots=await _snapshots(session, scope, viewer, first),
    )


def snapshot_scope(scope: _Scope, viewer: StorageViewer) -> tuple[str, str]:
    """The ``storage_usage_daily`` scope key of a statistics scope."""
    if scope.kind == "mine":
        return "owner", viewer.email
    if scope.kind == "project":
        return "project", scope.project_id or ""
    return "instance", ""


async def _snapshots(
    session: AsyncSession, scope: _Scope, viewer: StorageViewer, first: date
) -> list[StorageSnapshotDay]:
    s = StorageUsageDailyRow
    scope_kind, scope_id = snapshot_scope(scope, viewer)
    # Days the inventory ran: the instance scope always has rows for them, while an
    # owner or project without content that day has none and counts as zero.
    ran = (
        sa.select(s.day)
        .where(s.scope_kind == "instance", s.day >= first.isoformat())
        .distinct()
        .subquery("storage_inventory_days")
    )
    content = (
        sa.select(s)
        .where(
            s.scope_kind == scope_kind,
            s.scope_id == scope_id,
            s.category.in_(_CATEGORIES),
        )
        .subquery("storage_scope_snapshots")
    )
    result = await session.execute(
        sa.select(
            ran.c.day,
            *(
                sa.func.coalesce(sa.func.sum(getattr(content.c, name)), 0)
                for name in _SNAPSHOT_COUNTS
            ),
        )
        .select_from(ran)
        .outerjoin(content, content.c.day == ran.c.day)
        .group_by(ran.c.day)
        .order_by(ran.c.day)
    )
    return [
        StorageSnapshotDay(
            day=date.fromisoformat(str(day)),
            **{name: _total(value) for name, value in zip(_SNAPSHOT_COUNTS, values, strict=True)},
        )
        for day, *values in result.tuples().all()
    ]


async def document_totals(
    session: AsyncSession, viewer_email: str, kind: ContentKind, items: Mapping[str, str]
) -> dict[str, tuple[int, int]]:
    """Revision count and original bytes of each item's document, keyed by item ID.

    ``items`` maps item IDs to lineage keys. Counts the revisions a project document
    list counts: live, non-temporary revisions the Library shows and the viewer can
    read. An item that is not one of them (a temporary upload, a replaced draft) gets
    no entry.
    """
    if not items:
        return {}
    keys = sorted(set(items.values()))
    if kind == "artifact":
        a = ArtifactRecordRow
        select = _artifact_rows(
            documents=True,
            where=[
                sa.or_(
                    a.lineage_id.in_(keys), sa.and_(a.lineage_id.is_(None), a.artifact_id.in_(keys))
                ),
                human_content_clause(a, viewer_email),
            ],
        )
    else:
        d = DeliverableRow
        select = _deliverable_rows(
            where=[
                sa.or_(
                    d.lineage_id.in_(keys),
                    sa.and_(d.lineage_id.is_(None), d.deliverable_id.in_(keys)),
                ),
                human_content_clause(d, viewer_email),
            ]
        )
    rows = select.subquery("storage_lineage_rows")
    result = await session.execute(
        sa.select(
            rows.c.lineage_key,
            sa.func.count(),
            sa.func.coalesce(sa.func.sum(rows.c.original_bytes), 0),
        ).group_by(rows.c.lineage_key)
    )
    totals = {str(key): (int(count), _total(size)) for key, count, size in result.tuples().all()}
    counted = set(await session.scalars(sa.select(rows.c.ref).where(rows.c.ref.in_(list(items)))))
    return {ref: totals[key] for ref, key in items.items() if ref in counted and key in totals}


_Model = TypeVar("_Model", bound=BaseModel)


class StorageStatsService:
    """Compute Library storage statistics for one viewer and scope, with a short cache."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        ttl_seconds: float = 60.0,
        max_entries: int = 512,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._cache: OrderedDict[tuple[Any, ...], tuple[float, BaseModel]] = OrderedDict()

    async def summary(self, viewer: StorageViewer, scope: str) -> StorageSummary:
        """Totals per category."""
        return await self._run(viewer, scope, "summary", (), _summary)

    async def breakdown(
        self, viewer: StorageViewer, scope: str, dimension: StorageDimension
    ) -> StorageBreakdown:
        """The largest values of one dimension plus the rest summed."""
        return await self._run(
            viewer,
            scope,
            "breakdown",
            (dimension,),
            _breakdown,
            dimension,
            present=_label_projects,
        )

    async def lineages(
        self, viewer: StorageViewer, scope: str, order: StorageLineageOrder, limit: int
    ) -> StorageLineages:
        """Documents with the most bytes or the most revisions."""
        return await self._run(
            viewer,
            scope,
            "lineages",
            (order, limit),
            _lineages,
            order,
            limit,
            present=_present_lineages,
        )

    async def growth(self, viewer: StorageViewer, scope: str, days: int) -> StorageGrowth:
        """Bytes added per UTC day over the last ``days`` days."""
        return await self._run(viewer, scope, "growth", (days,), _growth, days)

    async def _run(
        self,
        viewer: StorageViewer,
        scope_value: str,
        section: str,
        params: tuple[Any, ...],
        compute: Callable[..., Awaitable[_Model]],
        *args: Any,
        present: Callable[[AsyncSession, _Scope, StorageViewer, _Model], Awaitable[_Model]]
        | None = None,
    ) -> _Model:
        """Authorize the scope, then serve a cached or fresh result.

        The cache holds numbers and IDs only. ``present`` runs on every response and
        adds what depends on the viewer's current access: titles and project names.
        """
        scope = parse_scope(scope_value)
        if scope.kind == "instance" and not viewer.is_admin:
            raise StorageScopeError(403, "forbidden", "Admin access required")
        async with self._session_factory() as session:
            if scope.kind == "project":
                _project, role = await resolve_project_role_by_id(
                    session, scope.project_id, viewer.email
                )
                if role.role is None:
                    raise StorageScopeError(404, "not_found", "Project not found")
            key = (viewer.email, scope.name, section, params)
            result = cast(_Model | None, self._cached(key))
            if result is None:
                started = time.perf_counter()
                result = await compute(session, scope, viewer, *args, datetime.now(UTC))
                STORAGE_STATS_QUERY_SECONDS.labels(section=section).observe(
                    time.perf_counter() - started
                )
                self._store(key, result)
            if present is not None:
                result = await present(session, scope, viewer, result)
        return result

    def _cached(self, key: tuple[Any, ...]) -> BaseModel | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires, value = entry
        if expires <= self._clock():
            del self._cache[key]
            return None
        return value

    def _store(self, key: tuple[Any, ...], value: BaseModel) -> None:
        self._cache[key] = (self._clock() + self._ttl, value)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)
