"""The retired compaction threshold setting is removed by migration and bootstrap."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from cognis.bootstrap import run_schema_bootstrap, seed_default_settings
from cognis.store.models import Base

KEY = "session.compaction_threshold"


def _keys(sync: sa.Connection) -> set[str]:
    return set(sync.execute(sa.text("SELECT key FROM settings")).scalars())


def _insert_retired_row(sync: sa.Connection) -> None:
    sync.execute(
        sa.text(
            "INSERT INTO settings (key, category, value, updated_at) "
            "VALUES (:key, 'session', '0.85', :now)"
        ),
        {"key": KEY, "now": datetime.now(UTC)},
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


@pytest.mark.asyncio
async def test_migration_removes_the_setting_and_downgrade_restores_it() -> None:
    migration = import_module(
        "cognis.store.migrations.versions.194_remove_compaction_threshold_setting"
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

            def downgrade_then_upgrade(sync: sa.Connection) -> None:
                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                    migration.downgrade()
                    assert KEY in _keys(sync)
                    migration.upgrade()
                    migration.upgrade()
                assert KEY not in _keys(sync)

            await connection.run_sync(downgrade_then_upgrade)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", _engines())
async def test_schema_bootstrap_removes_an_existing_row_and_seeding_keeps_it_gone(
    url: str,
) -> None:
    engine: AsyncEngine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.run_sync(lambda sync: sync.execute(sa.text("DELETE FROM settings")))
            await connection.run_sync(_insert_retired_row)

        # schema_mode="auto": bootstrap only, no Alembic; run twice for idempotency.
        await run_schema_bootstrap(engine)
        await run_schema_bootstrap(engine)
        async with async_sessionmaker(engine)() as session:
            await seed_default_settings(session)
            await session.commit()

        async with engine.connect() as connection:
            remaining = await connection.run_sync(_keys)
        assert KEY not in remaining
        assert "session.compaction_preserve_turns" in remaining
    finally:
        await engine.dispose()
