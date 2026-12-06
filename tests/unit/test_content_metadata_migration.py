"""Both schema paths install the document access and label tables and keep their rows."""

from __future__ import annotations

import importlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from cognis.store.content_metadata_schema import ensure_content_metadata
from tests.unit.test_schedule_triggers_migration import _engines

EXPECTED = {
    "content_access": (
        {"kind", "lineage_id", "last_accessed_at", "last_actor_kind"},
        ["kind", "lineage_id"],
        {"ix_content_access_last_accessed_at": ["last_accessed_at"]},
    ),
    "content_labels": (
        {"kind", "lineage_id", "key", "value", "set_by_email", "set_by_agent_id", "set_at"},
        ["kind", "lineage_id", "key"],
        {"ix_content_labels_key_value": ["key", "value"]},
    ),
}


def _assert_schema(conn) -> None:
    inspector = inspect(conn)
    for table, (columns, primary_key, indexes) in EXPECTED.items():
        assert {column["name"] for column in inspector.get_columns(table)} == columns
        assert inspector.get_pk_constraint(table)["constrained_columns"] == primary_key
        assert {
            index["name"]: index["column_names"] for index in inspector.get_indexes(table)
        } == indexes


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_content_metadata_migration(tmp_path, backend, upgrade_path):
    schema = f"content_metadata_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)
    migration = importlib.import_module(
        "cognis.store.migrations.versions.207_content_access_labels"
    )

    def upgrade(conn) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def exercise(conn):
        # The previous schema has neither table.
        if upgrade_path != "alembic":
            ensure_content_metadata(conn)
            ensure_content_metadata(conn)
        if upgrade_path != "bootstrap":
            upgrade(conn)
        _assert_schema(conn)
        conn.execute(
            text(
                "INSERT INTO content_access (kind, lineage_id, last_accessed_at, last_actor_kind) "
                "VALUES ('artifact', 'art_seed', '2026-12-01 08:00:00+00:00', 'person')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO content_labels (kind, lineage_id, key, value, set_by_email, set_at) "
                "VALUES ('artifact', 'art_seed', 'app', 'journal', 'alice@example.com', "
                "'2026-12-01 08:00:00+00:00')"
            )
        )
        # A second bootstrap and migration run over populated tables keeps the rows.
        ensure_content_metadata(conn)
        upgrade(conn)
        assert conn.execute(text("SELECT lineage_id FROM content_access")).scalar_one() == (
            "art_seed"
        )
        assert conn.execute(text("SELECT value FROM content_labels")).scalar_one() == "journal"

        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        assert not {"content_access", "content_labels"} & set(inspect(conn).get_table_names())
        upgrade(conn)
        ensure_content_metadata(conn)
        _assert_schema(conn)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
