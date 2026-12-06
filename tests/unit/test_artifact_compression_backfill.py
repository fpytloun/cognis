"""Compression of binary artifacts and the operator backfill, through the real store.

Shares the storage locations of ``test_artifact_compression``; the S3 variants
run against a task-owned loopback S3 service (``COGNIS_BINARY_TEST_S3_ENDPOINT``).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
import sqlalchemy as sa
import zstandard
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from cognis.artifacts import encoding as codec
from cognis.artifacts import store as store_module
from cognis.artifacts.backfill import (
    CandidateFilter,
    list_candidates,
    pending_raw,
    recompress_all,
)
from cognis.artifacts.store import ArtifactStore
from cognis.cli.artifacts import artifacts_app
from cognis.store.database import create_engine, create_session_factory
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.models import ArtifactRecordRow, Base, DeliverableRow
from cognis.store.queries import (
    create_agent,
    create_artifact_record,
    create_conversation,
    create_deliverable,
    create_user,
)
from tests.unit import test_artifact_compression as base
from tests.unit.test_artifact_compression import (
    JSON,
    NOISE,
    OWNER,
    Location,
    chunks,
    read_range_of,
)

# The storage-location fixtures of the base module, over filesystem and opt-in S3.
location = base.location
http_app = base.http_app
NOW = CandidateFilter(min_age=timedelta(0))
SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture(scope="module")
def duckdb_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """A real DuckDB database file shaped like the journal."""
    path = tmp_path_factory.mktemp("duckdb") / "journal.duckdb"
    with duckdb.connect(str(path)) as connection:
        connection.execute(
            "create table items(id integer, kind varchar, title varchar, due timestamp, body varchar)"
        )
        connection.execute(
            "insert into items select i, 'commitment', 'Item ' || i, timestamp '2026-12-04', "
            "repeat('note ', 20) from range(5000) t(i)"
        )
        connection.execute("checkpoint")
    return path.read_bytes()


def report_nothing(*_args: object) -> None:
    return None


async def read_all(store: ArtifactStore, namespace: str, object_id: str, filename: str) -> bytes:
    size = len((await store.async_load(namespace, object_id, filename))[0])
    blocks = store.async_read_range(namespace, object_id, filename, 0, size - 1)
    return b"".join([block async for block in blocks])


async def test_duckdb_database_is_compressed_on_every_write_path(
    location: Location, duckdb_bytes: bytes
) -> None:
    assert duckdb_bytes[8:12] == b"DUCK"
    store = location.make("zstd")
    await store.async_save(
        "attachments", "art_db_save", "journal.duckdb", duckdb_bytes, "application/octet-stream"
    )
    await store.async_save_stream(
        "attachments",
        "art_db_spool",
        "journal.duckdb",
        chunks(duckdb_bytes),
        "application/vnd.duckdb",
        OWNER,
        max_bytes=len(duckdb_bytes),
    )
    size, digest = await store.async_receive_stream(
        "attachments",
        "art_db_stream",
        "journal.duckdb",
        chunks(duckdb_bytes, 256 * 1024),
        "application/octet-stream",
        OWNER,
        expected_size=len(duckdb_bytes),
    )
    assert (size, digest) == (len(duckdb_bytes), hashlib.sha256(duckdb_bytes).hexdigest())

    for object_id in ("art_db_save", "art_db_spool", "art_db_stream"):
        stored = location.files("attachments", object_id)
        assert set(stored) == {"journal.duckdb~zst"}
        assert len(stored["journal.duckdb~zst"]) < len(duckdb_bytes) / 10
        assert (await store.async_load("attachments", object_id, "journal.duckdb"))[
            0
        ] == duckdb_bytes
        assert (
            await read_range_of(store, object_id, "journal.duckdb", 70000, 300000)
            == duckdb_bytes[70000:300001]
        )


@pytest.mark.parametrize(
    "content_type",
    [
        "application/octet-stream",
        "application/vnd.duckdb",
        "application/x-sqlite3",
        "application/x-tar",
        "application/pdf",
        "application/wasm",
        "image/bmp",
        "audio/wav",
        "font/ttf",
    ],
)
async def test_uncompressed_binary_types_are_compressed(
    location: Location, content_type: str
) -> None:
    store = location.make("zstd")
    await store.async_save("attachments", "art_bin", "f", JSON, content_type, OWNER)

    assert set(location.files("attachments", "art_bin")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_bin", "f")) == (JSON, content_type)


async def test_stream_with_a_compressed_signature_stays_raw(location: Location) -> None:
    content = b"PK\x03\x04" + JSON
    store = location.make("zstd")
    await store.async_receive_stream(
        "attachments",
        "art_zip",
        "f",
        chunks(content),
        "application/octet-stream",
        OWNER,
        expected_size=len(content),
    )

    assert location.files("attachments", "art_zip") == {"f": content}


async def test_encoded_duckdb_downloads_through_signed_urls(http_app, duckdb_bytes: bytes) -> None:
    store, client, factory = http_app
    await store.async_save(
        "attachments", "art_url", "journal.duckdb", duckdb_bytes, "application/octet-stream"
    )
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id="art_url",
            namespace="attachments",
            object_id="art_url",
            filename="journal.duckdb",
            owner_email=OWNER,
            purpose="journal",
            kind="file",
            mime_type="application/octet-stream",
            size_bytes=len(duckdb_bytes),
            status="attached",
        )
        await session.commit()

    url = await store.async_get_signed_url("attachments", "art_url", "journal.duckdb")
    full = await client.get(url)
    assert full.status_code == 200 and full.content == duckdb_bytes
    partial = await client.get(url, headers={"Range": "bytes=100-4195"})
    assert partial.status_code == 206 and partial.content == duckdb_bytes[100:4196]


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


@pytest.fixture
async def records(tmp_path: Path) -> AsyncIterator[SessionFactory]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/backfill.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def put(
    location: Location,
    factory: SessionFactory,
    object_id: str,
    content: bytes,
    content_type: str,
    *,
    namespace: str = "attachments",
    purpose: str = "chat_input",
    status: str = "attached",
) -> None:
    """Store raw bytes as an older release did and record them."""
    await location.make("none").async_save(namespace, object_id, "f", content, content_type, OWNER)
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=object_id,
            namespace=namespace,
            object_id=object_id,
            filename="f",
            owner_email=OWNER,
            purpose=purpose,
            kind="file",
            mime_type=content_type,
            size_bytes=len(content),
            status=status,
        )
        await session.commit()


SMALL_NOISE = NOISE[: 64 * 1024]


async def seed(location: Location, factory: SessionFactory, duckdb_bytes: bytes) -> None:
    await put(location, factory, "art_journal", duckdb_bytes, "application/octet-stream")
    await put(location, factory, "art_text", JSON, "text/plain", purpose="tool_output")
    await put(location, factory, "art_noise", SMALL_NOISE, "application/octet-stream")
    await put(location, factory, "art_png", JSON, "image/png")
    await put(location, factory, "art_tiny", JSON[:1024], "text/plain")
    await put(location, factory, "art_rec", JSON, "text/plain", namespace="recordings")
    # A staged upload may still be streaming its bytes.
    await put(location, factory, "art_staged", JSON, "text/plain", status="temporary")


async def test_backfill_dry_run_real_run_and_rerun(
    location: Location, records: SessionFactory, duckdb_bytes: bytes
) -> None:
    await seed(location, records, duckdb_bytes)
    store = location.make("zstd")

    candidates = await list_candidates(records, NOW)
    assert [candidate.object_id for candidate in candidates] == [
        "art_journal",
        "art_text",
        "art_noise",
    ]

    pending = await pending_raw(store, candidates)
    assert [stored for _candidate, stored in pending] == [
        len(duckdb_bytes),
        len(JSON),
        len(SMALL_NOISE),
    ]
    measured = await recompress_all(
        records, store, candidates, publish=False, report=report_nothing
    )
    assert dict(measured.outcomes) == {"would_compress": 2, "low_ratio": 1}
    assert measured.original == len(duckdb_bytes) + len(JSON)
    assert set(location.files("attachments", "art_journal")) == {"f"}

    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)
    assert dict(done.outcomes) == {"compressed": 2, "low_ratio": 1}
    assert (done.original, done.stored) == (measured.original, measured.stored)
    assert set(location.files("attachments", "art_journal")) == {"f~zst"}
    assert set(location.files("attachments", "art_text")) == {"f~zst"}
    assert location.files("attachments", "art_noise") == {"f": SMALL_NOISE}
    assert set(location.files("attachments", "art_png")) == {"f"}
    assert set(location.files("recordings", "art_rec")) == {"f"}
    assert set(location.files("attachments", "art_staged")) == {"f"}
    assert await read_all(store, "attachments", "art_journal", "f") == duckdb_bytes
    assert (await store.async_load("attachments", "art_text", "f"))[0] == JSON
    metadata = await store.async_load_metadata("attachments", "art_journal", "f")
    assert metadata is not None and metadata.size == len(duckdb_bytes)
    # Older releases' readers of the raw name keep working through the fallback.
    assert (await location.make("none").async_load("attachments", "art_journal", "f"))[
        0
    ] == duckdb_bytes

    rerun = await recompress_all(records, store, candidates, publish=True, report=report_nothing)
    assert dict(rerun.outcomes) == {"already_encoded": 2, "low_ratio": 1}
    assert [c.object_id for c, _ in await pending_raw(store, candidates)] == ["art_noise"]


async def test_backfill_filters(
    location: Location, records: SessionFactory, duckdb_bytes: bytes
) -> None:
    await seed(location, records, duckdb_bytes)

    by_purpose = await list_candidates(
        records, CandidateFilter(min_age=timedelta(0), purposes=frozenset({"tool_output"}))
    )
    assert [candidate.object_id for candidate in by_purpose] == ["art_text"]
    by_size = await list_candidates(
        records, CandidateFilter(min_age=timedelta(0), min_size=len(JSON) + 1)
    )
    assert [candidate.object_id for candidate in by_size] == ["art_journal"]
    limited = await list_candidates(records, CandidateFilter(min_age=timedelta(0), limit=1))
    assert [candidate.object_id for candidate in limited] == ["art_journal"]
    recent = await list_candidates(records, CandidateFilter())
    assert recent == []


async def test_backfill_finishes_an_interrupted_run(
    location: Location, records: SessionFactory
) -> None:
    await put(location, records, "art_both", JSON, "text/plain")
    store = location.make("zstd")
    # A run stopped after publishing its encoded copy left both forms.
    write_encoded(location, "art_both", zstandard.ZstdCompressor().compress(JSON))

    candidates = await list_candidates(records, NOW)
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert dict(done.outcomes) == {"compressed": 1}
    assert set(location.files("attachments", "art_both")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_both", "f"))[0] == JSON


async def test_a_different_encoded_form_is_left_alone(
    location: Location, records: SessionFactory
) -> None:
    await put(location, records, "art_other", JSON, "text/plain")
    store = location.make("zstd")
    write_encoded(location, "art_other", b"not a zstd frame")

    candidates = await list_candidates(records, NOW)
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert dict(done.outcomes) == {"conflict": 1}
    assert location.files("attachments", "art_other") == {
        "f": JSON,
        "f~zst": b"not a zstd frame",
    }


def write_encoded(location: Location, object_id: str, content: bytes) -> None:
    key = f"attachments/{object_id}/f~zst"
    if location.s3 is not None:
        location.s3.put_object(Bucket=location.bucket, Key=key, Body=content)  # type: ignore[attr-defined]
        return
    store = location.make("none")
    root = Path(store._config.path)  # noqa: SLF001
    (root / key).write_bytes(content)


def delete_stored(
    location: Location, object_id: str, name: str, *, namespace: str = "attachments"
) -> None:
    key = f"{namespace}/{object_id}/{name}"
    if location.s3 is not None:
        location.s3.delete_object(Bucket=location.bucket, Key=key)  # type: ignore[attr-defined]
        return
    root = Path(location.make("none")._config.path)  # noqa: SLF001
    (root / key).unlink()


def after_compressing(monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    """Run ``action`` once, after the backfill read the raw form and before it publishes."""
    compress = store_module._compress_raw
    pending = [action]

    def compress_then_act(*args: Any) -> Any:
        result = compress(*args)
        while pending:
            pending.pop()()
        return result

    monkeypatch.setattr(store_module, "_compress_raw", compress_then_act)


async def test_failed_verification_keeps_the_raw_form(
    location: Location, records: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put(location, records, "art_verify", JSON, "text/plain")
    store = location.make("zstd")
    monkeypatch.setattr(store_module.codec, "decoded_digest", lambda *_a, **_k: (0, "corrupt"))

    candidates = await list_candidates(records, NOW)
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert done.failed == 1
    assert location.files("attachments", "art_verify") == {"f": JSON}


async def test_raw_rewritten_during_verification_wins(
    location: Location, records: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put(location, records, "art_change", JSON, "text/plain")
    store = location.make("zstd")
    other = location.make("none")
    replacement = JSON[::-1]
    verify = codec.decoded_digest

    def verify_then_rewrite(source: object, *, key: str) -> tuple[int, str]:
        result = verify(source, key=key)
        other.save("attachments", "art_change", "f", replacement, "text/plain", OWNER)
        return result

    monkeypatch.setattr(store_module.codec, "decoded_digest", verify_then_rewrite)
    candidates = await list_candidates(records, NOW)
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert dict(done.outcomes) == {"changed": 1}
    assert location.files("attachments", "art_change") == {"f": replacement}


async def test_encoded_write_before_publication_wins(
    location: Location, records: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put(location, records, "art_writer", JSON, "text/plain")
    store = location.make("zstd")
    replacement = JSON[::-1]
    after_compressing(
        monkeypatch,
        lambda: store.save("attachments", "art_writer", "f", replacement, "text/plain", OWNER),
    )

    candidates = await list_candidates(records, NOW)
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert dict(done.outcomes) == {"conflict": 1}
    assert set(location.files("attachments", "art_writer")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_writer", "f"))[0] == replacement


async def test_overlapping_backfills_keep_one_encoded_form(
    location: Location, records: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put(location, records, "art_twice", JSON, "text/plain")
    store = location.make("zstd")
    concurrent: list[str] = []
    after_compressing(
        monkeypatch,
        lambda: concurrent.append(
            store._backend.recompress("attachments", "art_twice", "f", publish=True).outcome  # noqa: SLF001
        ),
    )

    candidates = await list_candidates(records, NOW)
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert concurrent == ["compressed"]
    assert dict(done.outcomes) == {"raw_gone": 1}
    assert set(location.files("attachments", "art_twice")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_twice", "f"))[0] == JSON


async def test_deletion_listed_before_publication_leaves_nothing(
    location: Location, records: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put(location, records, "art_gone", JSON, "text/plain")
    store = location.make("zstd")
    candidates = await list_candidates(records, NOW)
    # The record is deleted first; its storage deletion listed only the raw
    # form and removes it while the backfill publishes the encoded copy.
    async with records() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == "art_gone")
            .values(status="deleted")
        )
        await session.commit()
    after_compressing(monkeypatch, lambda: delete_stored(location, "art_gone", "f"))

    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert dict(done.outcomes) == {"deleted": 1}
    assert location.files("attachments", "art_gone") == {}


async def test_reads_during_backfill_always_return_the_original(
    location: Location, records: SessionFactory, duckdb_bytes: bytes
) -> None:
    for index in range(6):
        await put(location, records, f"art_live_{index}", duckdb_bytes, "application/vnd.duckdb")
    store = location.make("zstd")
    candidates = await list_candidates(records, NOW)
    finished = asyncio.Event()
    reads = 0

    async def reader() -> None:
        nonlocal reads
        while not finished.is_set():
            for index in range(6):
                object_id = f"art_live_{index}"
                assert (await store.async_load("attachments", object_id, "f"))[0] == duckdb_bytes
                assert (
                    await read_range_of(store, object_id, "f", 4096, 99999)
                    == duckdb_bytes[4096:100000]
                )
                reads += 1

    readers = [asyncio.create_task(reader()) for _ in range(3)]
    try:
        done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)
    finally:
        finished.set()
        await asyncio.gather(*readers)

    assert dict(done.outcomes) == {"compressed": 6}
    assert reads > 6


async def test_cli_dry_run_then_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duckdb_bytes: bytes
) -> None:
    from tests.unit.test_artifact_compression import _filesystem

    location = _filesystem(tmp_path)
    database = f"sqlite+aiosqlite:///{tmp_path}/backfill.db"
    engine = create_engine(database)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    await put(location, factory, "art_cli", duckdb_bytes, "text/csv")
    await put(location, factory, "art_new", duckdb_bytes, "text/csv")
    async with factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == "art_cli")
            .values(updated_at=datetime.now(UTC) - timedelta(minutes=61))
        )
        await session.commit()
    await engine.dispose()
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setenv("COGNIS_ARTIFACT_BACKEND", "filesystem")
    monkeypatch.setenv("COGNIS_ARTIFACT_PATH", str(tmp_path / "artifacts"))
    runner = CliRunner()

    monkeypatch.setenv("COGNIS_ARTIFACT_COMPRESSION", "none")
    refused = await asyncio.to_thread(
        runner.invoke, artifacts_app, ["compress-backfill", "--dry-run"]
    )
    assert refused.exit_code == 2

    monkeypatch.setenv("COGNIS_ARTIFACT_COMPRESSION", "zstd")
    too_recent = await asyncio.to_thread(
        runner.invoke, artifacts_app, ["compress-backfill", "--min-age-minutes", "0", "--dry-run"]
    )
    assert too_recent.exit_code == 2

    # The record written a minute ago may still be streaming its bytes.
    args = ["compress-backfill"]
    dry = await asyncio.to_thread(runner.invoke, artifacts_app, [*args, "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "Candidates: 1 files" in dry.output
    assert "Stored raw: 1 files" in dry.output
    assert "would_compress=1" in dry.output
    assert set(location.files("attachments", "art_cli")) == {"f"}

    real = await asyncio.to_thread(runner.invoke, artifacts_app, args)
    assert real.exit_code == 0, real.output
    assert "compressed=1" in real.output
    assert set(location.files("attachments", "art_cli")) == {"f~zst"}
    assert set(location.files("attachments", "art_new")) == {"f"}
    assert os.path.getsize(tmp_path / "artifacts/attachments/art_cli/f~zst") < len(duckdb_bytes)
    assert (await location.make("zstd").async_load("attachments", "art_cli", "f"))[
        0
    ] == duckdb_bytes


async def test_s3_signed_url_of_a_backfilled_object_routes_through_the_controller(
    location: Location, records: SessionFactory
) -> None:
    await put(location, records, "art_signed", JSON, "application/octet-stream")
    store = location.make("zstd")
    raw_url = await store.async_get_signed_url("attachments", "art_signed", "f")
    candidates = await list_candidates(records, NOW)
    await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    url = await store.async_get_signed_url("attachments", "art_signed", "f")
    assert url.startswith("http://cognis.test/api/v1/artifacts/content/attachments/art_signed/f?")
    if location.backend == "s3":
        async with httpx.AsyncClient() as client:
            # A URL presigned before the backfill now misses; new URLs decode.
            assert (await client.get(raw_url)).status_code == 404


REPORT = "# Report\n\n" + "A paragraph of the report body.\n" * 400


async def raw_deliverable(location: Location, records: SessionFactory) -> DeliverableRow:
    """A deliverable whose payload an older release stored raw."""
    async with records() as session:
        await create_user(session, email=OWNER, name=OWNER, password_hash="test")
        await create_agent(session, agent_id="writer", owner_email=OWNER, name="Writer")
        await create_conversation(
            session,
            conversation_id="conv_report",
            user_email=OWNER,
            agent_id="writer",
            context_type="web",
        )
        row = await create_deliverable(
            session,
            conversation_id="conv_report",
            content=REPORT,
            title="Report",
            artifact_store=location.make("none"),
            published_owner_email=OWNER,
        )
        await session.commit()
    before = location.files(row.storage_namespace, row.storage_object_id)
    assert row.content_key in before
    assert not any(name.endswith("~zst") for name in before)
    return row


async def test_backfill_compresses_deliverable_payloads(
    location: Location, records: SessionFactory
) -> None:
    row = await raw_deliverable(location, records)
    store = location.make("zstd")

    candidates = await list_candidates(
        records, CandidateFilter(min_age=timedelta(0), purposes=frozenset({"deliverable"}))
    )
    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert [candidate.ref for candidate in candidates] == [row.deliverable_id]
    assert dict(done.outcomes) == {"compressed": 1}
    after = location.files(row.storage_namespace, row.storage_object_id)
    assert f"{row.content_key}~zst" in after and row.content_key not in after
    assert (await hydrate_deliverable_payload(row, store)).content == REPORT


async def test_deliverable_superseded_during_backfill_leaves_nothing(
    location: Location, records: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await raw_deliverable(location, records)
    store = location.make("zstd")
    selection = CandidateFilter(min_age=timedelta(0), purposes=frozenset({"deliverable"}))
    candidates = await list_candidates(records, selection)
    # The deliverable is superseded; its payload deletion listed only the raw
    # file and removes it while the backfill publishes the encoded copy.
    async with records() as session:
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == row.deliverable_id)
            .values(status="superseded")
        )
        await session.commit()
    after_compressing(
        monkeypatch,
        lambda: delete_stored(
            location, row.storage_object_id, row.content_key, namespace=row.storage_namespace
        ),
    )

    done = await recompress_all(records, store, candidates, publish=True, report=report_nothing)

    assert dict(done.outcomes) == {"deleted": 1}
    assert row.content_key not in location.files(row.storage_namespace, row.storage_object_id)
    assert f"{row.content_key}~zst" not in location.files(
        row.storage_namespace, row.storage_object_id
    )
    assert await list_candidates(records, selection) == []
