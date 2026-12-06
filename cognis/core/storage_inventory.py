"""Daily storage inventory: measure stored bytes, snapshot usage, report strays.

Once per UTC day the replica holding the ``maintenance:storage-inventory`` lease
lists the whole object store, then reads which rows own which object prefixes
(``{namespace}/{object_id}/``). It never holds a database session across the
listing, and the listing runs in a worker thread.

A counted row's stored bytes are the bytes of its data files in whatever form they
are stored (``{name}`` and ``{name}~zst``): an artifact's file, or a deliverable's
content, Rich and outputs files. Metadata sidecars, render caches and other files
under a known prefix are ``other``. Rows whose measurement differs from
``stored_bytes`` are updated (``updated_at`` is kept, a measurement is not a
modification), unless a writer changed ``stored_bytes`` since the owners were read.
A counted row with a data file absent from the listing is reported as ``missing``;
an earlier measurement of it is cleared, and its surviving files count as ``other``.
An object under a prefix no row owns is reported as ``orphan``. Nothing is deleted
on account of either (decision Q9).

Objects written and rows created within ``GRACE`` before the listing started are
never reported, and a known stored size is not replaced from them: an upload may
write bytes before or after committing its row.

Each run replaces the day's ``storage_usage_daily`` rows, so reruns are
idempotent. Rows sharing one stored file are each measured with its full size.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast

import sqlalchemy as sa
from prometheus_client import Gauge
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts import encoding as codec
from cognis.artifacts.store import ArtifactStore, StoredObject
from cognis.core.maintenance_lease import run_periodic_maintenance
from cognis.core.storage_stats import (
    SnapshotTotal,
    counted_artifact_clause,
    counted_deliverable_clause,
    snapshot_totals,
)
from cognis.logging import get_logger
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.feedback_models import FeedbackPayloadRow
from cognis.store.models import (
    Agent,
    ArtifactRecordRow,
    DeliverableRow,
    ProjectRow,
    SkillAssetRow,
    StorageUsageDailyRow,
    User,
)

logger = get_logger(__name__)

GRACE = timedelta(hours=1)
# How often the lease holder checks whether today's inventory has run.
CHECK_INTERVAL_SECONDS = 15 * 60
_UPDATE_BATCH = 500
_RESOURCE_KEY = "maintenance:storage-inventory"
# One run at a time (scheduled or manual); not renewed, longer than any run takes.
_RUN_KEY = "maintenance:storage-inventory:run"
_RUN_LEASE_SECONDS = 3600
_DELIVERABLE_PREVIEWS = "deliverable_previews"

OtherKind = Literal["artifact", "deliverable", "system", "recent"]

STORAGE_STORED_BYTES = Gauge(
    "cognis_storage_stored_bytes",
    "Stored bytes in object storage by namespace and category, from the latest storage "
    "inventory on the replica that ran it (take the replica with the newest "
    "cognis_storage_inventory_completed_timestamp_seconds)",
    labelnames=("namespace", "category"),
)
STORAGE_ORPHAN_BYTES = Gauge(
    "cognis_storage_orphan_bytes",
    "Stored bytes of objects no row owns, from the latest storage inventory "
    "on the replica that ran it (take the replica with the newest completion timestamp)",
)
STORAGE_INVENTORY_COMPLETED = Gauge(
    "cognis_storage_inventory_completed_timestamp_seconds",
    "Unix time the latest storage inventory completed on this replica",
)


@dataclass(frozen=True)
class _Owner:
    """One row and the data files it owns under its prefix."""

    kind: Literal["artifact", "deliverable"]
    ref: str
    prefix: str
    files: tuple[str, ...]
    # The row's file columns as read (``_file_columns`` order), to fence updates.
    keys: tuple[str | None, ...]
    counted: bool
    created_at: datetime
    original_bytes: int
    stored_bytes: int | None


@dataclass
class _Bucket:
    objects: int = 0
    original_bytes: int = 0
    stored_bytes: int = 0

    def add(self, *, stored: int, original: int = 0) -> None:
        self.objects += 1
        self.stored_bytes += stored
        self.original_bytes += original


@dataclass
class InventoryReport:
    """Outcome of one inventory run (counts and bytes only)."""

    day: date
    listed_objects: int = 0
    listed_bytes: int = 0
    counted_rows: int = 0
    measured_rows: int = 0
    updated_rows: int = 0
    other: dict[tuple[str, OtherKind], _Bucket] = field(default_factory=dict)
    orphans: dict[str, _Bucket] = field(default_factory=dict)
    missing: dict[str, _Bucket] = field(default_factory=dict)
    seconds: float = 0.0

    @property
    def orphan_objects(self) -> int:
        """Objects no row owns."""
        return sum(bucket.objects for bucket in self.orphans.values())

    @property
    def orphan_bytes(self) -> int:
        """Stored bytes of objects no row owns."""
        return sum(bucket.stored_bytes for bucket in self.orphans.values())

    @property
    def missing_rows(self) -> int:
        """Counted rows with a data file absent from storage."""
        return sum(bucket.objects for bucket in self.missing.values())


def _split(key: str) -> tuple[str, str, str]:
    """``(namespace, prefix, filename)`` of a stored key; malformed keys have no filename."""
    parts = key.split("/", 2)
    if len(parts) < 3:
        return parts[0], key, ""
    return parts[0], f"{parts[0]}/{parts[1]}", parts[2]


def _logical(filename: str) -> str:
    return filename.removesuffix(codec.ENCODED_SUFFIX)


def _list_store(store: ArtifactStore) -> dict[str, dict[str, StoredObject]]:
    """Every stored object grouped by prefix and stored filename (blocking)."""
    listing: dict[str, dict[str, StoredObject]] = defaultdict(dict)
    for item in store.iter_objects():
        _namespace, prefix, filename = _split(item.key)
        listing[prefix][filename] = item
    return dict(listing)


def _still_stored(store: ArtifactStore, owners: list[_Owner]) -> set[str]:
    """Refs of rows whose data files all exist in some form now (blocking).

    ``is_stored`` raises on storage errors other than absence, so a failed probe
    fails the run instead of reporting a row missing.
    """
    found: set[str] = set()
    for owner in owners:
        namespace, object_id = owner.prefix.split("/", 1)
        if all(store.is_stored(namespace, object_id, name) for name in owner.files):
            found.add(owner.ref)
    return found


def _file_columns(model: type[ArtifactRecordRow] | type[DeliverableRow]) -> tuple[Any, ...]:
    if model is ArtifactRecordRow:
        return (ArtifactRecordRow.__table__.c.filename,)
    table = DeliverableRow.__table__
    return (table.c.content_key, table.c.rich_key, table.c.outputs_key)


def _update(owner: _Owner, measured: int | None) -> dict[str, Any]:
    keys = {f"key{index}": key for index, key in enumerate(owner.keys)}
    return {"ref": owner.ref, "measured": measured, "seen": owner.stored_bytes, **keys}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _load_owners(session: AsyncSession) -> list[_Owner]:
    a = ArtifactRecordRow
    owners = [
        _Owner(
            kind="artifact",
            ref=row.artifact_id,
            prefix=f"{row.namespace}/{row.object_id}",
            files=(row.filename,),
            keys=(row.filename,),
            counted=bool(row.counted),
            created_at=_utc(row.created_at),
            original_bytes=int(row.size_bytes or 0),
            stored_bytes=row.stored_bytes,
        )
        for row in await session.execute(
            sa.select(
                a.artifact_id,
                a.namespace,
                a.object_id,
                a.filename,
                a.size_bytes,
                a.stored_bytes,
                a.created_at,
                counted_artifact_clause().label("counted"),
            )
        )
    ]
    d = DeliverableRow
    for row in await session.execute(
        sa.select(
            d.deliverable_id,
            d.storage_namespace,
            d.storage_object_id,
            d.content_key,
            d.rich_key,
            d.outputs_key,
            d.content_size,
            d.rich_size,
            d.outputs_size,
            d.stored_bytes,
            d.created_at,
            counted_deliverable_clause().label("counted"),
        )
    ):
        owners.append(
            _Owner(
                kind="deliverable",
                ref=row.deliverable_id,
                # Legacy rows have an empty storage_object_id; their payload lives
                # under the deliverable ID (same rule as deliverable_storage reads).
                prefix=f"{row.storage_namespace}/{row.storage_object_id or row.deliverable_id}",
                files=tuple(key for key in (row.content_key, row.rich_key, row.outputs_key) if key),
                keys=(row.content_key, row.rich_key, row.outputs_key),
                counted=bool(row.counted),
                created_at=_utc(row.created_at),
                original_bytes=int(row.content_size or 0)
                + int(row.rich_size or 0)
                + int(row.outputs_size or 0),
                stored_bytes=row.stored_bytes,
            )
        )
    return owners


async def _system_prefixes(session: AsyncSession) -> set[str]:
    """Prefixes owned by tables other than artifacts and deliverables."""
    prefixes: set[str] = set()
    for model in (User, Agent, ProjectRow):
        found = await session.scalars(
            sa.select(model.avatar_image_id).where(model.avatar_image_id.is_not(None))
        )
        prefixes.update(f"avatars/{image_id}" for image_id in found)
    feedback = await session.scalars(sa.select(FeedbackPayloadRow.payload_id))
    prefixes.update(f"feedback/{payload_id}" for payload_id in feedback)
    skills = await session.execute(
        sa.select(SkillAssetRow.artifact_namespace, SkillAssetRow.artifact_object_id)
    )
    prefixes.update(f"{namespace}/{object_id}" for namespace, object_id in skills.tuples())
    return prefixes


def _scopes(total: SnapshotTotal) -> Iterable[tuple[str, str, str]]:
    yield "instance", "", total.instance_category
    if total.owner_email is not None:
        yield "owner", total.owner_email, total.owner_category
    if total.project_id is not None:
        yield "project", total.project_id, total.project_category


def _snapshot_rows(
    day: date, now: datetime, totals: list[SnapshotTotal], report: InventoryReport
) -> list[dict[str, Any]]:
    content: dict[tuple[str, str, str, str], list[int]] = defaultdict(lambda: [0] * 5)
    # Instance content rows exist every day the inventory ran, even when empty.
    for kind in ("artifact", "deliverable"):
        for category in ("head", "older", "temporary"):
            content[("instance", "", kind, category)]
    for total in totals:
        values = (
            total.objects,
            total.original_bytes,
            total.stored_bytes,
            total.measured_objects,
            total.measured_original_bytes,
        )
        for scope_kind, scope_id, category in _scopes(total):
            sums = content[(scope_kind, scope_id, total.kind, category)]
            for index, value in enumerate(values):
                sums[index] += value
    rows = [
        {
            "day": day.isoformat(),
            "scope_kind": scope_kind,
            "scope_id": scope_id,
            "content_kind": kind,
            "category": category,
            "objects": objects,
            "original_bytes": original,
            "stored_bytes": stored,
            "measured_objects": measured,
            "measured_original_bytes": measured_original,
            "computed_at": now,
        }
        for (scope_kind, scope_id, kind, category), (
            objects,
            original,
            stored,
            measured,
            measured_original,
        ) in content.items()
    ]
    extras: dict[tuple[str, str], _Bucket] = defaultdict(_Bucket)
    for (_namespace, kind), bucket in report.other.items():
        extras[("other", kind)].objects += bucket.objects
        extras[("other", kind)].stored_bytes += bucket.stored_bytes
    for bucket in report.orphans.values():
        extras[("orphan", "object")].objects += bucket.objects
        extras[("orphan", "object")].stored_bytes += bucket.stored_bytes
    for kind, bucket in report.missing.items():
        extras[("missing", kind)] = bucket
    for (category, kind), bucket in extras.items():
        measured = category != "missing"
        rows.append(
            {
                "day": day.isoformat(),
                "scope_kind": "instance",
                "scope_id": "",
                "content_kind": kind,
                "category": category,
                "objects": bucket.objects,
                "original_bytes": bucket.original_bytes,
                "stored_bytes": bucket.stored_bytes,
                "measured_objects": bucket.objects if measured else 0,
                "measured_original_bytes": bucket.original_bytes if measured else 0,
                "computed_at": now,
            }
        )
    return rows


class StorageInventoryService:
    """Run the storage inventory once per UTC day under a maintenance lease."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        artifact_store: ArtifactStore,
        lease_store: DatabaseLeaseStore | None = None,
        interval_seconds: float = CHECK_INTERVAL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._store = artifact_store
        self._lease_store = lease_store
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        """Start the background loop."""
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(
            run_periodic_maintenance(
                self._daily,
                stop=self._stop,
                interval_seconds=self._interval_seconds,
                resource_key=_RESOURCE_KEY,
                lease_store=self._lease_store,
            ),
            name="storage-inventory",
        )

    async def stop(self) -> None:
        """Stop the background loop, cancelling a run in progress."""
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _daily(self) -> None:
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            done = await session.scalar(
                sa.select(StorageUsageDailyRow.day)
                .where(
                    StorageUsageDailyRow.day == now.date().isoformat(),
                    StorageUsageDailyRow.scope_kind == "instance",
                )
                .limit(1)
            )
        if done is None:
            if self._lease_store is None:
                await self.run_once()
            else:
                await self.run_exclusive()

    async def run_exclusive(self) -> InventoryReport | None:
        """Run once while no other run is in progress; ``None`` if one is.

        Scheduled and manual runs share this per-run lease, so they never write the
        same day's snapshot at once. It is separate from the scheduler lease, which
        a controller holds between runs too.
        """
        if self._lease_store is None:
            raise RuntimeError("run_exclusive requires a lease store")
        lease = await self._lease_store.acquire(
            _RUN_KEY, f"run-{uuid.uuid4().hex}", ttl_seconds=_RUN_LEASE_SECONDS
        )
        if lease is None:
            return None
        try:
            return await self.run_once()
        finally:
            await self._lease_store.release(lease)

    async def run_once(self) -> InventoryReport:
        """List the store, measure rows, write today's snapshots and report strays."""
        started_clock = time.monotonic()
        started = datetime.now(UTC)
        settled = started - GRACE
        report = InventoryReport(day=started.date())
        listing = await asyncio.to_thread(_list_store, self._store)
        async with self._session_factory() as session:
            owners = await _load_owners(session)
            system = await _system_prefixes(session)
        deliverable_ids = {owner.ref for owner in owners if owner.kind == "deliverable"}

        by_prefix: dict[str, list[_Owner]] = defaultdict(list)
        for owner in owners:
            by_prefix[owner.prefix].append(owner)
        data_files: dict[str, set[str]] = defaultdict(set)
        artifact_updates: list[dict[str, Any]] = []
        deliverable_updates: list[dict[str, Any]] = []
        suspects: list[_Owner] = []
        for owner in owners:
            if not owner.counted:
                continue
            report.counted_rows += 1
            target = artifact_updates if owner.kind == "artifact" else deliverable_updates
            stored = listing.get(owner.prefix, {})
            found: list[StoredObject] = []
            complete = True
            for name in owner.files:
                forms = [stored.get(name), stored.get(f"{name}{codec.ENCODED_SUFFIX}")]
                present = [form for form in forms if form is not None]
                complete = complete and bool(present)
                found.extend(present)
            if complete:
                data_files[owner.prefix].update(owner.files)
                report.measured_rows += 1
                measured = sum(item.size for item in found)
                # A known size is replaced only once row and objects are settled: a
                # writer may have recorded a newer form than the listing saw.
                settled_row = owner.created_at < settled and all(
                    _utc(item.modified_at) < settled for item in found
                )
                if measured != owner.stored_bytes and (owner.stored_bytes is None or settled_row):
                    target.append(_update(owner, measured))
                continue
            if owner.created_at < settled:
                suspects.append(owner)

        # A listing can miss a file that was being re-encoded while it ran; ask again.
        still_stored = await asyncio.to_thread(_still_stored, self._store, suspects)
        for owner in suspects:
            if owner.ref in still_stored:
                data_files[owner.prefix].update(owner.files)
                continue
            # Surviving files of an incomplete row count as ``other`` below.
            report.missing.setdefault(owner.kind, _Bucket()).add(
                stored=0, original=owner.original_bytes
            )
            if owner.stored_bytes is not None:
                # An earlier measurement no longer describes what is stored.
                target = artifact_updates if owner.kind == "artifact" else deliverable_updates
                target.append(_update(owner, None))

        for prefix, files in listing.items():
            namespace = prefix.split("/", 1)[0]
            prefix_owners = by_prefix.get(prefix)
            for filename, item in files.items():
                report.listed_objects += 1
                report.listed_bytes += item.size
                if prefix_owners:
                    if _logical(filename) in data_files.get(prefix, ()):
                        continue
                    kind: OtherKind = prefix_owners[0].kind
                elif prefix in system:
                    kind = "system"
                elif namespace == _DELIVERABLE_PREVIEWS and (
                    prefix.partition("/")[2].split("-", 1)[0] in deliverable_ids
                ):
                    kind = "deliverable"
                elif _utc(item.modified_at) >= settled:
                    kind = "recent"
                else:
                    report.orphans.setdefault(namespace, _Bucket()).add(stored=item.size)
                    continue
                report.other.setdefault((namespace, kind), _Bucket()).add(stored=item.size)

        await self._write_measurements(ArtifactRecordRow, artifact_updates)
        await self._write_measurements(DeliverableRow, deliverable_updates)
        report.updated_rows = len(artifact_updates) + len(deliverable_updates)

        now = datetime.now(UTC)
        async with self._session_factory() as session:
            totals = await snapshot_totals(session)
            await session.execute(
                sa.delete(StorageUsageDailyRow).where(
                    StorageUsageDailyRow.day == report.day.isoformat()
                )
            )
            await session.execute(
                sa.insert(StorageUsageDailyRow), _snapshot_rows(report.day, now, totals, report)
            )
            await session.commit()
        report.seconds = time.monotonic() - started_clock
        known = {owner.prefix.split("/", 1)[0] for owner in owners}
        known.update(prefix.split("/", 1)[0] for prefix in system)
        known.add(_DELIVERABLE_PREVIEWS)
        self._publish_metrics(totals, report, known)
        logger.info(
            "storage inventory completed",
            extra={
                "extra_data": {
                    "day": report.day.isoformat(),
                    "listed_objects": report.listed_objects,
                    "listed_bytes": report.listed_bytes,
                    "counted_rows": report.counted_rows,
                    "measured_rows": report.measured_rows,
                    "updated_rows": report.updated_rows,
                    "missing_rows": report.missing_rows,
                    "orphan_objects": report.orphan_objects,
                    "orphan_bytes": report.orphan_bytes,
                    "seconds": round(report.seconds, 3),
                }
            },
        )
        return report

    async def _write_measurements(
        self, model: type[ArtifactRecordRow] | type[DeliverableRow], updates: list[dict[str, Any]]
    ) -> None:
        table = cast(sa.Table, model.__table__)
        key = table.c.artifact_id if model is ArtifactRecordRow else table.c.deliverable_id
        # Setting updated_at to itself suppresses its onupdate: a measurement is not an edit.
        # The update applies only if no writer changed stored_bytes since the owners were read.
        statement = (
            sa.update(table)
            .where(
                key == sa.bindparam("ref"),
                table.c.stored_bytes.is_not_distinct_from(
                    sa.bindparam("seen", type_=sa.BigInteger)
                ),
                # ...and only if its files are still the ones that were measured.
                *(
                    column.is_not_distinct_from(sa.bindparam(f"key{index}", type_=sa.String))
                    for index, column in enumerate(_file_columns(model))
                ),
            )
            .values(stored_bytes=sa.bindparam("measured"), updated_at=table.c.updated_at)
        )
        for start in range(0, len(updates), _UPDATE_BATCH):
            async with self._session_factory() as session:
                await session.execute(statement, updates[start : start + _UPDATE_BATCH])
                await session.commit()

    @staticmethod
    def _publish_metrics(
        totals: list[SnapshotTotal], report: InventoryReport, known: set[str]
    ) -> None:
        def label(namespace: str) -> str:
            # Stray top-level keys must not create unbounded series.
            return namespace if namespace in known else "unknown"

        stored: dict[tuple[str, str], int] = defaultdict(int)
        for total in totals:
            stored[(total.namespace, total.instance_category)] += total.stored_bytes
        for (namespace, _kind), bucket in report.other.items():
            stored[(label(namespace), "other")] += bucket.stored_bytes
        for namespace, bucket in report.orphans.items():
            stored[(label(namespace), "orphan")] += bucket.stored_bytes
        STORAGE_STORED_BYTES.clear()
        for (namespace, category), value in stored.items():
            STORAGE_STORED_BYTES.labels(namespace=namespace, category=category).set(value)
        STORAGE_ORPHAN_BYTES.set(report.orphan_bytes)
        STORAGE_INVENTORY_COMPLETED.set(time.time())
