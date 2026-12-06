"""Both schema paths add the tool-output manifest and call-ID index to artifacts."""

from __future__ import annotations

import importlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from cognis.bootstrap import _ensure_artifact_tool_output_manifest
from tests.unit.test_schedule_triggers_migration import _engines


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_artifact_tool_output_manifest_migration(tmp_path, backend, upgrade_path):
    schema = f"tool_output_manifest_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)

    def exercise(conn):
        # The previous schema: artifacts without a manifest, one existing tool output.
        conn.execute(
            text(
                "CREATE TABLE artifacts (artifact_id VARCHAR PRIMARY KEY, "
                "purpose VARCHAR, source_tool_call_id VARCHAR)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO artifacts (artifact_id, purpose, source_tool_call_id) "
                "VALUES ('toolout_old', 'tool_output', 'call-old')"
            )
        )
        migration = importlib.import_module(
            "cognis.store.migrations.versions.205_artifact_tool_output_manifest"
        )
        if upgrade_path != "alembic":
            _ensure_artifact_tool_output_manifest(conn)
            _ensure_artifact_tool_output_manifest(conn)
        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.upgrade()

        inspector = inspect(conn)
        assert "anchor_manifest" in {
            column["name"] for column in inspector.get_columns("artifacts")
        }
        indexes = {index["name"]: index for index in inspector.get_indexes("artifacts")}
        assert indexes["ix_artifacts_source_call"]["column_names"] == ["source_tool_call_id"]
        assert conn.execute(text("SELECT anchor_manifest FROM artifacts")).scalar_one() is None
        conn.execute(
            text(
                "UPDATE artifacts SET anchor_manifest = :manifest "
                "WHERE source_tool_call_id = 'call-old'"
            ),
            {"manifest": '{"anchors": []}'},
        )

        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
            inspector = inspect(conn)
            assert "anchor_manifest" not in {
                column["name"] for column in inspector.get_columns("artifacts")
            }
            assert "ix_artifacts_source_call" not in {
                index["name"] for index in inspector.get_indexes("artifacts")
            }
            assert conn.execute(text("SELECT artifact_id FROM artifacts")).scalar_one() == (
                "toolout_old"
            )

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
