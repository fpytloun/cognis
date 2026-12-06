"""Retired settings are removed by their migration and by bootstrap."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from cognis.bootstrap import run_schema_bootstrap, seed_default_settings
from cognis.store.models import Base, Setting

# (migration, retired key, its category, a neighbouring setting that must stay)
RETIRED = [
    pytest.param(
        "194_remove_compaction_threshold_setting",
        "session.compaction_threshold",
        "session",
        "session.compaction_preserve_turns",
        id="compaction_threshold",
    ),
    pytest.param(
        "212_remove_lifecycle_min_age_setting",
        "content.lifecycle_min_age_days",
        "content",
        "content.lifecycle_max_trash_per_sweep",
        id="lifecycle_min_age",
    ),
]


def _keys(sync: sa.Connection) -> set[str]:
    return set(sync.execute(sa.text("SELECT key FROM settings")).scalars())


def _insert_retired_row(sync: sa.Connection, key: str, category: str) -> None:
    sync.execute(
        sa.text(
            "INSERT INTO settings (key, category, value, updated_at) "
            "VALUES (:key, :category, '7', :now)"
        ),
        {"key": key, "category": category, "now": datetime.now(UTC)},
    )


def _engines() -> list[pytest.param]:
    params = [pytest.param("sqlite+aiosqlite:///:memory:", id="sqlite")]
    url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    params.append(
        pytest.param(
            url.replace("postgresql://", "postgresql+asyncpg://", 1) if url else None,
            id="postgresql",
            marks=pytest.mark.skipif(not url, reason="COGNIS_TEST_POSTGRES_URL is not configured"),
        )
    )
    return params


# The value each downgrade restores: the setting's default when it was retired.
RESTORED = {"session.compaction_threshold": 0.85, "content.lifecycle_min_age_days": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize("url", _engines())
@pytest.mark.parametrize(("revision", "key", "category", "kept"), RETIRED)
async def test_migration_removes_the_setting_and_downgrade_restores_it(
    url: str, revision: str, key: str, category: str, kept: str
) -> None:
    migration = import_module(f"cognis.store.migrations.versions.{revision}")
    # A schema of its own, so parallel tests on the same PostgreSQL never meet it.
    schema = f"migration_{uuid.uuid4().hex}" if url.startswith("postgresql") else None
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}} if schema else {}
    )
    try:
        async with engine.begin() as connection:
            if schema:
                await connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(sa.delete(Setting))

            def downgrade_then_upgrade(sync: sa.Connection) -> None:
                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                    migration.downgrade()
                    value = sync.execute(
                        sa.text("SELECT value FROM settings WHERE key = :key"), {"key": key}
                    ).scalar_one()
                    if isinstance(value, str):
                        value = json.loads(value)
                    assert value == RESTORED[key]
                    migration.upgrade()
                    migration.upgrade()
                assert key not in _keys(sync)

            await connection.run_sync(downgrade_then_upgrade)
            if schema:
                await connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", _engines())
@pytest.mark.parametrize(("revision", "key", "category", "kept"), RETIRED)
async def test_schema_bootstrap_removes_an_existing_row_and_seeding_keeps_it_gone(
    url: str, revision: str, key: str, category: str, kept: str
) -> None:
    engine: AsyncEngine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.run_sync(lambda sync: sync.execute(sa.text("DELETE FROM settings")))
            await connection.run_sync(lambda sync: _insert_retired_row(sync, key, category))

        # schema_mode="auto": bootstrap only, no Alembic; run twice for idempotency.
        await run_schema_bootstrap(engine)
        await run_schema_bootstrap(engine)
        async with async_sessionmaker(engine)() as session:
            await seed_default_settings(session)
            await session.commit()

        async with engine.connect() as connection:
            remaining = await connection.run_sync(_keys)
        assert key not in remaining
        assert kept in remaining
    finally:
        await engine.dispose()
