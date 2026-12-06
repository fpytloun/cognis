"""Both schema paths add schedule triggers to existing schedules."""

from __future__ import annotations

import importlib
import os
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.bootstrap import _ensure_schedule_triggers

_COLUMNS = {"trigger_lineages", "recheck_requested_at"}


async def _engines(tmp_path, backend, schema):
    if backend == "postgres":
        url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        return admin, engine
    return None, create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/schema.db")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_schedule_triggers_migration(tmp_path, backend, upgrade_path):
    schema = f"schedule_triggers_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)

    def exercise(conn):
        # The previous schema: schedules without triggers.
        conn.execute(
            text(
                "CREATE TABLE schedules (schedule_id VARCHAR PRIMARY KEY, "
                "schedule_type VARCHAR NOT NULL, interval_seconds INTEGER, "
                "enabled BOOLEAN NOT NULL, next_fire_at TIMESTAMP, disabled_reason TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO schedules (schedule_id, schedule_type, enabled) "
                "VALUES ('historical', 'cron', true)"
            )
        )
        migration = importlib.import_module(
            "cognis.store.migrations.versions.204_schedule_triggers"
        )
        if upgrade_path != "alembic":
            _ensure_schedule_triggers(conn)
            _ensure_schedule_triggers(conn)
        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.upgrade()

        assert {column["name"] for column in inspect(conn).get_columns("schedules")} >= _COLUMNS
        row = conn.execute(
            text("SELECT trigger_lineages, recheck_requested_at FROM schedules")
        ).one()
        assert tuple(row) == (None, None)
        conn.execute(
            text(
                "INSERT INTO schedules (schedule_id, schedule_type, enabled) "
                "VALUES ('trigger-only', 'trigger', true)"
            )
        )

        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
            assert not _COLUMNS & {
                column["name"] for column in inspect(conn).get_columns("schedules")
            }
            rows = dict(
                conn.execute(
                    text("SELECT schedule_id, schedule_type || ':' || enabled FROM schedules")
                ).all()
            )
            # Older releases cannot fire a trigger-only schedule; it stays, disabled.
            assert rows["historical"] in {"cron:1", "cron:true"}
            assert rows["trigger-only"] in {"interval:0", "interval:false"}

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
