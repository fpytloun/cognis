"""Storage inventory against real stores (filesystem and opt-in loopback S3) on both databases.

Expected stored sizes come from listing the store directly (``os.walk`` or the S3
SDK), never from the inventory or the artifact store under test.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import pytest
import sqlalchemy as sa
from botocore.config import Config
from sqlalchemy import schema as sa_schema
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core import storage_inventory
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.storage_inventory import StorageInventoryService
from cognis.core.storage_stats import StorageStatsService, StorageViewer
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import ArtifactRecordRow, Base, DeliverableRow, StorageUsageDailyRow
from cognis.store.queries import (
    create_agent,
    create_artifact_record,
    create_conversation,
    create_deliverable,
    create_project,
    create_user,
)

S3_ENDPOINT = os.environ.get("COGNIS_BINARY_TEST_S3_ENDPOINT")
S3_ACCESS_KEY = os.environ.get("COGNIS_BINARY_TEST_S3_ACCESS_KEY", "test")
S3_SECRET_KEY = os.environ.get("COGNIS_BINARY_TEST_S3_SECRET_KEY", "test")
OWNER = "owner@inventory.test"
OTHER = "other@inventory.test"
ADMIN = "admin@inventory.test"
PROJECT = "proj-inventory"
# Live rows besides the hand-placed ones, so one missing object stays under 1 %.
BULK_ROWS = 120


def _json(size: int) -> bytes:
    rows, data = [], b""
    while len(data) < size:
        rows.append({"id": len(rows), "name": f"row {len(rows)}", "status": "ready"})
        data = json.dumps(rows).encode()
    return data


@dataclass
class Location:
    store: ArtifactStore
    listing: Callable[[], dict[str, int]]
    put: Callable[[str, bytes], None]


def _filesystem(tmp_path: Path) -> Location:
    root = tmp_path / "objects"
    root.mkdir()

    def listing() -> dict[str, int]:
        found = {}
        for directory, _dirs, files in os.walk(root):
            for name in files:
                path = Path(directory) / name
                found[path.relative_to(root).as_posix()] = path.stat().st_size
        return found

    def put(key: str, content: bytes) -> None:
        (root / key).write_bytes(content)

    store = ArtifactStore(
        ArtifactStoreConfig(path=str(root), signing_secret="inventory", compression="zstd")
    )
    return Location(store, listing, put)


@pytest.fixture(
    params=[
        "filesystem",
        pytest.param(
            "s3",
            marks=pytest.mark.skipif(
                not S3_ENDPOINT, reason="Requires an explicitly task-owned loopback S3 service"
            ),
        ),
    ]
)
def location(request, tmp_path):
    if request.param == "filesystem":
        yield _filesystem(tmp_path)
        return
    assert S3_ENDPOINT is not None
    assert urlsplit(S3_ENDPOINT).hostname in {"127.0.0.1", "localhost"}
    bucket = "storage-inventory-" + uuid.uuid4().hex[:12]
    sdk = boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name="us-east-1",
        config=Config(signature_version="s3v4"),
    )
    sdk.create_bucket(Bucket=bucket)

    def listing() -> dict[str, int]:
        found = {}
        for page in sdk.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for item in page.get("Contents", []):
                found[item["Key"]] = item["Size"]
        return found

    def put(key: str, content: bytes) -> None:
        sdk.put_object(Bucket=bucket, Key=key, Body=content)

    store = ArtifactStore(
        ArtifactStoreConfig(
            backend="s3",
            s3_endpoint=S3_ENDPOINT,
            s3_bucket=bucket,
            s3_access_key=S3_ACCESS_KEY,
            s3_secret_key=S3_SECRET_KEY,
            s3_region="us-east-1",
            signing_secret="inventory",
            compression="zstd",
        )
    )
    try:
        yield Location(store, listing, put)
    finally:
        for key in listing():
            sdk.delete_object(Bucket=bucket, Key=key)
        sdk.delete_bucket(Bucket=bucket)


@pytest.fixture(params=["sqlite", "postgresql"])
async def factory(request, tmp_path) -> AsyncIterator:
    if request.param == "sqlite":
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/inventory.db")
        admin = schema = None
    else:
        database_url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
        if not database_url:
            pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
        url = make_url(database_url).set(drivername="postgresql+asyncpg")
        schema = f"inventory_{uuid.uuid4().hex}"
        admin = create_async_engine(url)
        async with admin.begin() as connection:
            await connection.execute(sa_schema.CreateSchema(schema))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield create_session_factory(engine)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(sa_schema.DropSchema(schema, cascade=True))
            await admin.dispose()


@pytest.fixture(autouse=True)
def no_grace(monkeypatch):
    # Everything in the fixture was written before the run starts.
    monkeypatch.setattr(storage_inventory, "GRACE", timedelta(0))


async def _record(factory, store, artifact_id: str, content: bytes, mime: str, **fields) -> None:
    await store.async_save("artifacts", artifact_id, "data.bin", content, mime)
    await _row(factory, artifact_id, len(content), mime, **fields)


async def _row(factory, artifact_id: str, size: int, mime: str, **fields) -> None:
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=artifact_id,
            namespace="artifacts",
            object_id=artifact_id,
            filename="data.bin",
            owner_email=fields.pop("owner", OWNER),
            purpose=fields.pop("purpose", "artifact_write"),
            kind="file",
            mime_type=mime,
            size_bytes=size,
            status=fields.pop("status", "attached"),
            **fields,
        )
        await session.commit()


async def _seed(factory, location: Location) -> dict[str, str]:
    """Rows and objects; returns the object prefix of every counted row by its ID."""
    store = location.store
    async with factory() as session:
        for email in (OWNER, OTHER, ADMIN):
            await create_user(session, email=email, name=email, password_hash="test")
        await create_agent(session, agent_id="writer", owner_email=OWNER, name="Writer")
        await create_project(session, project_id=PROJECT, owner_email=OWNER, name="Inventory")
        await create_conversation(
            session,
            conversation_id="conv_w",
            user_email=OWNER,
            agent_id="writer",
            context_type="web",
        )
        await session.commit()
    counted: dict[str, str] = {}
    # Written through the product paths, which record stored bytes at write time.
    written, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=ContentActor(
            user_email=OWNER, agent_id="writer", conversation_id="conv_w", session_id=None
        ),
        content=_json(64 * 1024),
        filename="table.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    counted[written.artifact_id] = f"{written.namespace}/{written.object_id}"
    async with factory() as session:
        deliverable = await create_deliverable(
            session,
            conversation_id="conv_w",
            content="# Report\n\n" + "A paragraph of the report body.\n" * 400,
            title="Report",
            artifact_store=store,
            published_owner_email=OWNER,
        )
        await session.commit()
    counted[deliverable.deliverable_id] = (
        f"{deliverable.storage_namespace}/{deliverable.storage_object_id}"
    )
    # Rows from before write-time capture: compressible, incompressible, a temporary
    # upload, two revisions of one document in a project, and other people's files.
    await _record(factory, store, "art_json", _json(48 * 1024), "application/json")
    await _record(factory, store, "art_noise", os.urandom(32 * 1024), "application/octet-stream")
    await _record(factory, store, "art_tmp", b"x" * 900, "text/plain", status="temporary")
    await _record(
        factory, store, "art_rev1", _json(20 * 1024), "application/json", project_id=PROJECT
    )
    await _record(
        factory,
        store,
        "art_rev2",
        _json(24 * 1024),
        "application/json",
        project_id=PROJECT,
        lineage_id="art_rev1",
        revision=2,
        supersedes_artifact_id="art_rev1",
    )
    # A newer temporary upload in the same lineage is not that document's head.
    await _record(
        factory,
        store,
        "art_rev_tmp",
        b"draft " * 100,
        "text/plain",
        status="temporary",
        project_id=PROJECT,
        lineage_id="art_rev1",
        revision=3,
    )
    for index in range(BULK_ROWS):
        await _record(
            factory,
            store,
            f"art_bulk{index:03d}",
            f"bulk {index}".encode() * 50,
            "text/plain",
            owner=OTHER,
        )
    counted.update(
        {
            ref: f"artifacts/{ref}"
            for ref in ("art_json", "art_noise", "art_tmp", "art_rev1", "art_rev2", "art_rev_tmp")
        }
    )
    counted.update({f"art_bulk{i:03d}": f"artifacts/art_bulk{i:03d}" for i in range(BULK_ROWS)})
    # A live row whose object is gone (measured earlier), a tombstone whose object
    # remains, an orphan and a stray key at the top level of a known namespace.
    await _row(factory, "art_missing", 5_000, "text/plain", stored_bytes=1_500)
    await _record(factory, store, "art_tomb", b"t" * 700, "text/plain", status="deleted")
    await store.async_save("artifacts", "art_orphan", "data.bin", b"o" * 1_234, "text/plain")
    location.put("deliverable_previews", b"stray")
    return counted


def _data_keys(listing: dict[str, int], prefix: str) -> dict[str, int]:
    return {
        key: size
        for key, size in listing.items()
        if key.startswith(f"{prefix}/") and not key.endswith("/.metadata.json")
    }


async def _stored(factory) -> dict[str, tuple[int | None, datetime]]:
    async with factory() as session:
        artifacts = await session.execute(
            sa.select(
                ArtifactRecordRow.artifact_id,
                ArtifactRecordRow.stored_bytes,
                ArtifactRecordRow.updated_at,
            )
        )
        deliverables = await session.execute(
            sa.select(
                DeliverableRow.deliverable_id,
                DeliverableRow.stored_bytes,
                DeliverableRow.updated_at,
            )
        )
        return {ref: (stored, updated) for ref, stored, updated in [*artifacts, *deliverables]}


async def _snapshots(factory) -> list[tuple]:
    async with factory() as session:
        result = await session.execute(
            sa.select(
                StorageUsageDailyRow.day,
                StorageUsageDailyRow.scope_kind,
                StorageUsageDailyRow.scope_id,
                StorageUsageDailyRow.content_kind,
                StorageUsageDailyRow.category,
                StorageUsageDailyRow.objects,
                StorageUsageDailyRow.original_bytes,
                StorageUsageDailyRow.stored_bytes,
                StorageUsageDailyRow.measured_objects,
                StorageUsageDailyRow.measured_original_bytes,
            ).order_by(
                StorageUsageDailyRow.scope_kind,
                StorageUsageDailyRow.scope_id,
                StorageUsageDailyRow.content_kind,
                StorageUsageDailyRow.category,
            )
        )
        return [tuple(row) for row in result]


async def test_inventory_measures_rows_and_reports_strays(factory, location) -> None:
    counted = await _seed(factory, location)
    listing = location.listing()
    expected = {ref: sum(_data_keys(listing, prefix).values()) for ref, prefix in counted.items()}

    before = await _stored(factory)
    # Write-time capture already matches the stored form of product writes.
    written = [ref for ref in counted if before[ref][0] is not None]
    assert before["art_missing"][0] == 1_500
    assert len(written) == 2
    assert all(before[ref][0] == expected[ref] for ref in written)

    service = StorageInventoryService(session_factory=factory, artifact_store=location.store)
    report = await service.run_once()

    after = await _stored(factory)
    measured = [ref for ref in [*counted, "art_missing"] if after[ref][0] is not None]
    assert report.counted_rows == len(counted) + 1
    assert len(measured) == report.measured_rows == len(counted)
    assert report.measured_rows / report.counted_rows >= 0.99
    assert {ref: after[ref][0] for ref in counted} == expected
    # A measurement is not a modification.
    assert all(after[ref][1] == before[ref][1] for ref in counted)
    # The earlier measurement of the row whose object is gone no longer counts.
    assert after["art_missing"][0] is None
    assert after["art_tomb"][0] is None

    # Strays are reported, never removed: the orphan's file and its metadata sidecar,
    # and the top-level stray key.
    orphans = {
        key: size
        for key, size in listing.items()
        if key.startswith("artifacts/art_orphan/") or key == "deliverable_previews"
    }
    assert len(orphans) == 3
    assert report.orphan_objects == 3
    assert report.orphan_bytes == sum(orphans.values())
    assert report.missing_rows == 1
    assert report.missing["artifact"].original_bytes == 5_000
    assert location.listing() == listing
    async with factory() as session:
        assert await session.get(ArtifactRecordRow, "art_missing") is not None

    # Content, other and orphan bytes account for the whole listing exactly.
    assert report.listed_bytes == sum(listing.values())
    other = sum(bucket.stored_bytes for bucket in report.other.values())
    assert sum(expected.values()) + other + report.orphan_bytes == sum(listing.values())

    # The ratio over measured rows equals the listing's.
    original = {ref: before_size for ref, before_size in await _original(factory, counted)}
    instance = await StorageStatsService(factory).summary(
        StorageViewer(email=ADMIN, is_admin=True), "instance"
    )
    assert instance.stored_bytes == sum(expected.values())
    assert instance.measured_original_bytes == sum(original.values())
    # The row with a missing object is counted but not measured.
    assert (instance.measured_objects, instance.objects) == (len(counted), len(counted) + 1)
    assert instance.inventory is not None
    assert instance.inventory.orphan_bytes == sum(orphans.values())
    assert (instance.inventory.missing_objects, instance.inventory.missing_original_bytes) == (
        1,
        5_000,
    )
    assert instance.inventory.other_bytes == other

    first = await _snapshots(factory)
    again = await service.run_once()
    assert again.updated_rows == 0
    assert await _snapshots(factory) == first
    assert await _stored(factory) == after


async def _original(factory, counted: dict[str, str]) -> list[tuple[str, int]]:
    async with factory() as session:
        artifacts = await session.execute(
            sa.select(ArtifactRecordRow.artifact_id, ArtifactRecordRow.size_bytes).where(
                ArtifactRecordRow.artifact_id.in_(list(counted))
            )
        )
        deliverables = await session.execute(
            sa.select(
                DeliverableRow.deliverable_id,
                DeliverableRow.content_size
                + sa.func.coalesce(DeliverableRow.rich_size, 0)
                + sa.func.coalesce(DeliverableRow.outputs_size, 0),
            ).where(DeliverableRow.deliverable_id.in_(list(counted)))
        )
        return [(ref, int(size)) for ref, size in [*artifacts, *deliverables]]


async def test_snapshots_match_each_scope_summary(factory, location) -> None:
    await _seed(factory, location)
    service = StorageInventoryService(session_factory=factory, artifact_store=location.store)
    await service.run_once()
    stats = StorageStatsService(factory, ttl_seconds=0)
    today = datetime.now(UTC).date()
    for viewer, scope in (
        (StorageViewer(email=OWNER, is_admin=False), "mine"),
        (StorageViewer(email=OTHER, is_admin=False), "mine"),
        (StorageViewer(email=OWNER, is_admin=False), f"project:{PROJECT}"),
        (StorageViewer(email=ADMIN, is_admin=True), "instance"),
    ):
        summary = await stats.summary(viewer, scope)
        growth = await stats.growth(viewer, scope, 7)
        assert [day.day for day in growth.snapshots] == [today]
        snapshot = growth.snapshots[0]
        assert (
            snapshot.objects,
            snapshot.original_bytes,
            snapshot.stored_bytes,
            snapshot.measured_objects,
            snapshot.measured_original_bytes,
        ) == (
            summary.objects,
            summary.original_bytes,
            summary.stored_bytes,
            summary.measured_objects,
            summary.measured_original_bytes,
        ), scope
        assert summary.inventory_at is not None
    # The project holds two revisions of one document (one head, one older) and a
    # newer temporary upload in that lineage.
    project = await stats.summary(StorageViewer(email=OWNER, is_admin=False), f"project:{PROJECT}")
    assert {item.category: item.objects for item in project.categories} == {
        "head": 1,
        "older": 1,
        "temporary": 1,
    }
    # The snapshot categorizes them the same way.
    assert {
        category: objects
        for _day, scope_kind, scope_id, kind, category, objects, *_ in await _snapshots(factory)
        if (scope_kind, scope_id, kind) == ("project", PROJECT, "artifact")
    } == {"head": 1, "older": 1, "temporary": 1}
    # Only admins get the instance report.
    mine = await stats.summary(StorageViewer(email=OWNER, is_admin=False), "mine")
    assert mine.inventory is None


async def test_file_missed_by_the_listing_is_not_reported_missing(
    factory, location, monkeypatch
) -> None:
    async with factory() as session:
        await create_user(session, email=OWNER, name=OWNER, password_hash="test")
        await session.commit()
    content = _json(16 * 1024)
    stored = await location.store.async_save(
        "artifacts", "art_moving", "data.bin", content, "application/json"
    )
    await _row(factory, "art_moving", len(content), "application/json", stored_bytes=stored)
    listed = list(location.store.iter_objects())
    # Only the compressed form is stored.
    assert "artifacts/art_moving/data.bin~zst" in location.listing()
    assert "artifacts/art_moving/data.bin" not in location.listing()
    # The listing ran while the file was being re-encoded and saw neither form.
    monkeypatch.setattr(
        location.store,
        "iter_objects",
        lambda: iter([item for item in listed if not item.key.startswith("artifacts/art_moving/")]),
    )

    report = await StorageInventoryService(
        session_factory=factory, artifact_store=location.store
    ).run_once()

    assert report.missing_rows == 0
    assert (await _stored(factory))["art_moving"][0] == stored


async def test_legacy_deliverable_without_storage_object_id_is_measured(factory, location) -> None:
    async with factory() as session:
        await create_user(session, email=OWNER, name=OWNER, password_hash="test")
        await create_agent(session, agent_id="writer", owner_email=OWNER, name="Writer")
        await create_conversation(
            session,
            conversation_id="conv_w",
            user_email=OWNER,
            agent_id="writer",
            context_type="web",
        )
        deliverable = await create_deliverable(
            session,
            conversation_id="conv_w",
            content="# Legacy\n\n" + "Body.\n" * 200,
            title="Legacy",
            artifact_store=location.store,
            published_owner_email=OWNER,
        )
        await session.commit()
    deliverable_id = deliverable.deliverable_id
    namespace = deliverable.storage_namespace
    source = f"{namespace}/{deliverable.storage_object_id}/"
    # Rows written before storage_object_id existed keep it empty; their payload
    # lives under the deliverable ID.
    files = {
        filename: await location.store.async_load(
            namespace, deliverable.storage_object_id, filename
        )
        for filename in (
            item.key.removeprefix(source).removesuffix("~zst")
            for item in location.store.iter_objects()
            if item.key.startswith(source) and not item.key.endswith("/.metadata.json")
        )
    }
    assert files
    await location.store.async_delete_object(namespace, deliverable.storage_object_id)
    for filename, (data, mime) in files.items():
        await location.store.async_save(namespace, deliverable_id, filename, data, mime)
    async with factory() as session:
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == deliverable_id)
            .values(storage_object_id="", stored_bytes=None)
        )
        await session.commit()
    expected = sum(_data_keys(location.listing(), f"{namespace}/{deliverable_id}").values())
    assert expected > 0

    report = await StorageInventoryService(
        session_factory=factory, artifact_store=location.store
    ).run_once()

    assert report.missing_rows == 0
    assert report.orphan_objects == 0
    assert (await _stored(factory))[deliverable_id][0] == expected


async def test_manual_run_waits_only_for_a_running_inventory(factory, location) -> None:
    await _seed(factory, location)
    leases = DatabaseLeaseStore(factory)
    service = StorageInventoryService(
        session_factory=factory, artifact_store=location.store, lease_store=leases
    )
    # An idle controller holds the scheduler lease between runs.
    idle = await leases.acquire("maintenance:storage-inventory", "controller", ttl_seconds=60)
    assert idle is not None
    running = asyncio.Event()
    release = asyncio.Event()
    run_once = service.run_once

    async def slow_run() -> storage_inventory.InventoryReport:
        running.set()
        await release.wait()
        return await run_once()

    other = StorageInventoryService(
        session_factory=factory, artifact_store=location.store, lease_store=leases
    )
    other.run_once = slow_run  # type: ignore[method-assign]
    async with asyncio.timeout(60):
        in_progress = asyncio.create_task(other.run_exclusive())
        await running.wait()
        assert await service.run_exclusive() is None
        release.set()
        assert await in_progress is not None
        report = await service.run_exclusive()
    assert report is not None and report.counted_rows > 0


async def test_measurement_is_dropped_when_the_files_change(factory, location, monkeypatch) -> None:
    counted = await _seed(factory, location)
    deliverable_id = next(ref for ref in counted if ref.startswith("dlv_"))
    async with factory() as session:
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == deliverable_id)
            .values(stored_bytes=None)
        )
        await session.commit()

    async def swap() -> None:
        # A writer replaces the document's content file after the owners were read.
        async with factory() as session:
            await session.execute(
                sa.update(DeliverableRow)
                .where(DeliverableRow.deliverable_id == deliverable_id)
                .values(content_key="content-replaced.md")
            )
            await session.commit()

    load_owners = storage_inventory._load_owners  # noqa: SLF001

    async def load_then_swap(session):
        owners = await load_owners(session)
        await swap()
        return owners

    monkeypatch.setattr(storage_inventory, "_load_owners", load_then_swap)
    await StorageInventoryService(session_factory=factory, artifact_store=location.store).run_once()

    assert (await _stored(factory))[deliverable_id][0] is None


async def test_daily_pass_runs_once_per_day(factory, location) -> None:
    await _seed(factory, location)
    service = StorageInventoryService(session_factory=factory, artifact_store=location.store)
    await service._daily()  # noqa: SLF001 - the lease loop's pass
    first = await _snapshots(factory)
    assert first
    await location.store.async_save("artifacts", "art_late", "data.bin", b"l" * 99, "text/plain")
    await service._daily()  # noqa: SLF001
    # Today's inventory has run; the new orphan waits for tomorrow's.
    assert await _snapshots(factory) == first
