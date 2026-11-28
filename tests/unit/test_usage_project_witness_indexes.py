"""Previous-195 reversible upgrade and idempotent bootstrap on SQLite/PostgreSQL."""

from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select, text

from cognis.store.usage.models import UsageAttemptRow, UsageRequestStatsRow
from cognis.store.usage.schema import ensure_usage_schema
from tests.usage_storage_harness import UsageStorageHarness

pytest_plugins = ("tests.usage_storage_harness",)
INDEXES = {
    "usage_attempts": "ix_usage_owner_day_project_time",
    "usage_request_stats": "ix_usage_request_project_time",
}


def installed(sync) -> set[str]:
    # Catalog lookup by name: SQLite reflection omits expression indexes.
    catalog = (
        "SELECT name FROM sqlite_master WHERE type = 'index'"
        if sync.dialect.name == "sqlite"
        else "SELECT indexname FROM pg_indexes"
    )
    names = set(sync.execute(text(catalog)).scalars())
    return names & set(INDEXES.values())


async def facts(h: UsageStorageHarness) -> list[list[dict]]:
    async with h.sessions() as session:
        return [
            list((await session.execute(select(row.__table__))).mappings())
            for row in (UsageAttemptRow, UsageRequestStatsRow)
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("installation", ["migration", "bootstrap"])
async def test_previous_195_project_witness_indexes_are_idempotent_and_reversible(
    usage_storage: UsageStorageHarness, installation: str
) -> None:
    h = usage_storage
    assert h.writer.try_emit(h.event())
    await h.pump()
    before = await facts(h)
    assert before[0]
    migration = import_module("cognis.store.migrations.versions.196_usage_project_witness_indexes")
    assert migration.down_revision == "195_user_avatar_image"
    async with h.engine.begin() as connection:

        def previous_and_install(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
                assert installed(sync) == set()
                if installation == "migration":
                    migration.upgrade()
                    migration.upgrade()
            ensure_usage_schema(sync)
            ensure_usage_schema(sync)
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()  # Formal upgrade after bootstrap is also safe.
            assert installed(sync) == set(INDEXES.values())

        await connection.run_sync(previous_and_install)
    async with h.engine.begin() as connection:

        def rollback(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
            assert installed(sync) == set()
            assert inspect(sync).has_index("usage_attempts", "ix_usage_owner_day_subject_time")

        await connection.run_sync(rollback)
    assert await facts(h) == before
