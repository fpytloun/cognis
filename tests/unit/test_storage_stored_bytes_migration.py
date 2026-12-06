"""Both schema paths add stored-byte columns and daily storage snapshots, keeping rows."""

from __future__ import annotations

import importlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from cognis.bootstrap import _ensure_storage_stored_bytes
from cognis.store.models import Base
from tests.unit.test_schedule_triggers_migration import _engines

MIGRATION = "cognis.store.migrations.versions.206_storage_stored_bytes"
SNAPSHOT_COLUMNS = {
    "day": False,
    "scope_kind": False,
    "scope_id": False,
    "content_kind": False,
    "category": False,
    "objects": False,
    "original_bytes": False,
    "stored_bytes": False,
    "measured_objects": False,
    "measured_original_bytes": False,
    "computed_at": False,
}


def _bootstrap(conn) -> None:
    # Startup bootstrap: create_all creates missing tables, then the helper reconciles.
    Base.metadata.tables["storage_usage_daily"].create(conn, checkfirst=True)
    _ensure_storage_stored_bytes(conn)


def _assert_current(conn) -> None:
    inspector = inspect(conn)
    for table in ("artifacts", "deliverables"):
        columns = {column["name"]: column for column in inspector.get_columns(table)}
        assert columns["stored_bytes"]["nullable"] is True
        assert "INT" in str(columns["stored_bytes"]["type"]).upper()
    columns = {
        column["name"]: column["nullable"]
        for column in inspector.get_columns("storage_usage_daily")
    }
    assert columns == SNAPSHOT_COLUMNS
    assert inspector.get_pk_constraint("storage_usage_daily")["constrained_columns"] == [
        "day",
        "scope_kind",
        "scope_id",
        "content_kind",
        "category",
    ]
    indexes = {index["name"]: index for index in inspector.get_indexes("storage_usage_daily")}
    assert indexes["ix_storage_usage_daily_scope"]["column_names"] == [
        "scope_kind",
        "scope_id",
        "day",
    ]


def _rows(conn) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT 'a', artifact_id, size_bytes FROM artifacts "
                "UNION ALL SELECT 'd', deliverable_id, content_size FROM deliverables ORDER BY 2"
            )
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_storage_stored_bytes_migration(tmp_path, backend, upgrade_path):
    schema = f"stored_bytes_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)

    def exercise(conn):
        # The previous schema with populated rows.
        conn.execute(
            text("CREATE TABLE artifacts (artifact_id VARCHAR PRIMARY KEY, size_bytes BIGINT)")
        )
        conn.execute(
            text(
                "CREATE TABLE deliverables (deliverable_id VARCHAR PRIMARY KEY, "
                "content_size INTEGER)"
            )
        )
        conn.execute(text("INSERT INTO artifacts VALUES ('art_old', 4096)"))
        conn.execute(text("INSERT INTO deliverables VALUES ('dlv_old', 900)"))
        seeded = _rows(conn)
        migration = importlib.import_module(MIGRATION)
        if upgrade_path != "alembic":
            _bootstrap(conn)
            _bootstrap(conn)
        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.upgrade()
        _assert_current(conn)
        assert _rows(conn) == seeded
        assert conn.execute(
            text(
                "SELECT stored_bytes FROM artifacts UNION ALL SELECT stored_bytes FROM deliverables"
            )
        ).all() == [(None,), (None,)]
        conn.execute(text("UPDATE artifacts SET stored_bytes = 1024"))
        conn.execute(
            text(
                "INSERT INTO storage_usage_daily VALUES ('2026-12-05', 'instance', '', "
                "'artifact', 'head', 1, 4096, 1024, 1, 4096, CURRENT_TIMESTAMP)"
            )
        )

        if upgrade_path == "bootstrap":
            return
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        inspector = inspect(conn)
        assert "storage_usage_daily" not in inspector.get_table_names()
        for table in ("artifacts", "deliverables"):
            assert "stored_bytes" not in {column["name"] for column in inspector.get_columns(table)}
        assert _rows(conn) == seeded
        # Bootstrap on the downgraded schema converges again, then the upgrade is a no-op.
        _bootstrap(conn)
        _bootstrap(conn)
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        _assert_current(conn)
        assert _rows(conn) == seeded

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
