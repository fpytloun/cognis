"""Previous-192 reversible upgrade and idempotent bootstrap on SQLite/PostgreSQL."""

from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select

from cognis.store.usage.models import UsageAttemptRow
from cognis.store.usage.schema import ensure_usage_schema
from tests.usage_storage_harness import UsageStorageHarness

pytest_plugins = ("tests.usage_storage_harness",)
INDEX = "ix_usage_owner_day_subject_time"
COLUMNS = ("owner_key", "bucket_day", "usage_subject_key", "started_at_observed")


def installed_indexes(sync):
    return {item["name"]: item for item in inspect(sync).get_indexes("usage_attempts")}


@pytest.mark.asyncio
@pytest.mark.parametrize("installation", ["migration", "bootstrap"])
async def test_previous_192_attempt_subject_index_is_idempotent_and_reversible(
    usage_storage: UsageStorageHarness, installation: str
) -> None:
    h = usage_storage
    assert h.writer.try_emit(h.event())
    await h.pump()
    async with h.sessions() as session:
        before = list((await session.execute(select(UsageAttemptRow.__table__))).mappings())
    assert before
    migration = import_module(
        "cognis.store.migrations.versions.193_usage_attempt_owner_subject_index"
    )
    assert migration.down_revision == "192_deliverable_actions"
    async with h.engine.begin() as connection:

        def previous_and_install(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
                assert INDEX not in installed_indexes(sync)
                if installation == "migration":
                    migration.upgrade()
                    migration.upgrade()
            ensure_usage_schema(sync)
            ensure_usage_schema(sync)
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()  # Formal upgrade after bootstrap is also safe.
            index = installed_indexes(sync)[INDEX]
            assert tuple(index["column_names"]) == COLUMNS
            assert not index.get("unique")

        await connection.run_sync(previous_and_install)
    async with h.engine.begin() as connection:

        def rollback(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
            remaining = installed_indexes(sync)
            assert INDEX not in remaining
            assert "ix_usage_owner_day_row" in remaining

        await connection.run_sync(rollback)
    async with h.sessions() as session:
        after = list((await session.execute(select(UsageAttemptRow.__table__))).mappings())
    assert after == before
