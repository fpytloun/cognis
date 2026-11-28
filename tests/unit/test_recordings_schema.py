"""Recording schema: formal migration and startup bootstrap agree on SQLite and PostgreSQL."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from cognis.bootstrap import run_schema_bootstrap

MIGRATIONS = Path(__file__).resolve().parents[2] / "cognis/store/migrations"
TABLES = (
    "recordings",
    "recording_segments",
    "recording_segment_parts",
    "recording_transcriptions",
    "recording_transcription_chunks",
)


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def make_engine(request, tmp_path):
    engines: list[tuple[AsyncEngine, str | None]] = []

    async def factory(name: str) -> AsyncEngine:
        url = f"sqlite+aiosqlite:///{tmp_path}/{name}.db"
        options: dict[str, object] = {}
        schema = None
        if request.param == "postgresql":
            url = os.environ.get("COGNIS_TEST_POSTGRES_URL", "")
            if not url:
                pytest.skip("Requires a disposable PostgreSQL via COGNIS_TEST_POSTGRES_URL")
            assert sa.engine.make_url(url).host in {"127.0.0.1", "localhost"}
            schema = "recordings_" + uuid.uuid4().hex[:12]
            options["connect_args"] = {"server_settings": {"search_path": schema}}
        engine = create_async_engine(url, **options)
        if schema:
            async with engine.begin() as connection:
                await connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        engines.append((engine, schema))
        return engine

    yield factory
    for engine, schema in engines:
        if schema:
            async with engine.begin() as connection:
                await connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


def _describe(connection: sa.Connection) -> dict[str, object]:
    inspector = sa.inspect(connection)
    shape: dict[str, object] = {}
    for table in TABLES:
        if not inspector.has_table(table):
            continue
        shape[table] = {
            "columns": sorted(
                (c["name"], str(c["type"]).split("(")[0], c["nullable"])
                for c in inspector.get_columns(table)
            ),
            "pk": sorted(inspector.get_pk_constraint(table)["constrained_columns"]),
            "indexes": sorted(
                (i["name"], tuple(i["column_names"])) for i in inspector.get_indexes(table)
            ),
            "unique": sorted(
                (u["name"], tuple(u["column_names"]))
                for u in inspector.get_unique_constraints(table)
            ),
        }
    return shape


def _alembic(connection: sa.Connection, operation: str, revision: str) -> None:
    # Revision ids exceed Alembic's default VARCHAR(32); deployed databases use a wider column.
    connection.execute(
        sa.text(
            "CREATE TABLE IF NOT EXISTS alembic_version "
            "(version_num VARCHAR(255) NOT NULL PRIMARY KEY)"
        )
    )
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.attributes["connection"] = connection
    getattr(command, operation)(config, revision)


@pytest.mark.asyncio
async def test_migration_and_bootstrap_produce_the_same_schema(make_engine) -> None:
    booted = await make_engine("bootstrap")
    for _ in range(2):
        await run_schema_bootstrap(booted)
    async with booted.connect() as connection:
        bootstrap_shape = await connection.run_sync(_describe)
    assert set(bootstrap_shape) == set(TABLES)

    migrated = await make_engine("migrated")
    async with migrated.connect() as connection:
        await connection.run_sync(_alembic, "stamp", "196_usage_project_witness_indexes")
        await connection.run_sync(_alembic, "upgrade", "197_recordings")
        await connection.commit()
        assert await connection.run_sync(_describe) == bootstrap_shape
        await connection.run_sync(_alembic, "downgrade", "196_usage_project_witness_indexes")
        await connection.commit()
        assert await connection.run_sync(_describe) == {}
        await connection.run_sync(_alembic, "upgrade", "197_recordings")
        await connection.commit()
        assert await connection.run_sync(_describe) == bootstrap_shape


@pytest.mark.asyncio
async def test_bootstrap_after_migration_keeps_existing_rows(make_engine) -> None:
    engine = await make_engine("existing")
    async with engine.connect() as connection:
        await connection.run_sync(_alembic, "stamp", "196_usage_project_witness_indexes")
        await connection.run_sync(_alembic, "upgrade", "197_recordings")
        await connection.execute(
            sa.text(
                "INSERT INTO recordings (recording_id, owner_email, client_recording_id, "
                "request_digest, status, title_source, source_client, started_at, duration_ms, "
                "context, last_activity_at, created_at, updated_at) VALUES ('art_existing', "
                "'owner@test.local', 'client-0001', 'd', 'awaiting_audio', 'unset', 'upload', "
                "CURRENT_TIMESTAMP, 0, '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, "
                "CURRENT_TIMESTAMP)"
            )
        )
        await connection.commit()
    for _ in range(2):
        await run_schema_bootstrap(engine)
    async with engine.connect() as connection:
        assert (
            await connection.scalar(
                sa.text("SELECT status FROM recordings WHERE recording_id='art_existing'")
            )
            == "awaiting_audio"
        )
