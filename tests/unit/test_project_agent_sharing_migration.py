"""Both schema paths add member sharing to project agents and keep shared use working."""

from __future__ import annotations

import importlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from cognis.store.project_agent_sharing_schema import ensure_project_agent_sharing
from tests.unit.test_schedule_triggers_migration import _engines


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_project_agent_sharing_migration(tmp_path, backend, upgrade_path):
    schema = f"project_agent_sharing_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)
    migration = importlib.import_module(
        "cognis.store.migrations.versions.213_project_agent_sharing"
    )

    def upgrade(conn) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def sharing(conn) -> dict[tuple[str, str], bool]:
        rows = conn.execute(
            text("SELECT project_id, agent_id, shared_with_members FROM project_agents")
        )
        return {(project, agent): bool(shared) for project, agent, shared in rows}

    def exercise(conn):
        # The previous schema: every assignment was shared with all members.
        conn.execute(
            text(
                "CREATE TABLE project_agents (project_id VARCHAR NOT NULL, "
                "agent_id VARCHAR NOT NULL, PRIMARY KEY (project_id, agent_id))"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE project_grants (grant_id VARCHAR PRIMARY KEY, "
                "project_id VARCHAR NOT NULL, revoked_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO project_agents VALUES "
                "('proj_family', 'helper'), ('proj_solo', 'helper'), ('proj_left', 'coder')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO project_grants VALUES ('g_member', 'proj_family', NULL), "
                "('g_revoked', 'proj_left', CURRENT_TIMESTAMP)"
            )
        )
        for _ in range(2):
            if upgrade_path != "alembic":
                ensure_project_agent_sharing(conn)
            if upgrade_path != "bootstrap":
                upgrade(conn)
        # Members keep the agents they could use; nobody else gets them later.
        expected = {
            ("proj_family", "helper"): True,
            ("proj_solo", "helper"): False,
            ("proj_left", "coder"): False,
        }
        assert sharing(conn) == expected
        conn.execute(text("INSERT INTO project_agents (project_id, agent_id) VALUES ('p', 'a')"))
        assert sharing(conn)[("p", "a")] is False
        if upgrade_path == "bootstrap":
            return
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        columns = {item["name"] for item in inspect(conn).get_columns("project_agents")}
        assert "shared_with_members" not in columns

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
