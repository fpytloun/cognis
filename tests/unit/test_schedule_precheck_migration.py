"""Both schema paths add schedule precheck state to existing schedules and fires."""

from __future__ import annotations

import importlib
import os
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.bootstrap import _ensure_schedule_precheck

_SCHEDULE_COLUMNS = {
    "precheck",
    "last_checked_at",
    "last_check_outcome",
    "last_check_summary",
    "consecutive_check_errors",
    "idle_checks_since_run",
}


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


def _insert_fire(conn, fire_id: str, status: str) -> None:
    conn.execute(
        text(
            "INSERT INTO schedule_fires (fire_id, schedule_id, status) "
            "VALUES (:fire_id, 'historical', :status)"
        ),
        {"fire_id": fire_id, "status": status},
    )


def _accepts(conn, fire_id: str, status: str) -> bool:
    savepoint = conn.begin_nested()
    try:
        _insert_fire(conn, fire_id, status)
    except IntegrityError:
        savepoint.rollback()
        return False
    savepoint.commit()
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_schedule_precheck_migration(tmp_path, backend, upgrade_path):
    schema = f"schedule_precheck_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)

    def exercise(conn):
        # The previous schema: schedules and fires without precheck state.
        conn.execute(text("CREATE TABLE schedules (schedule_id VARCHAR PRIMARY KEY)"))
        conn.execute(text("INSERT INTO schedules (schedule_id) VALUES ('historical')"))
        conn.execute(
            text(
                "CREATE TABLE schedule_fires (fire_id VARCHAR PRIMARY KEY, "
                "schedule_id VARCHAR NOT NULL, status VARCHAR NOT NULL, "
                "CONSTRAINT ck_schedule_fires_status CHECK "
                "(status IN ('claimed', 'dispatched', 'skipped', 'failed')))"
            )
        )
        _insert_fire(conn, "claimed-fire", "claimed")
        migration = importlib.import_module(
            "cognis.store.migrations.versions.203_schedule_precheck"
        )
        if upgrade_path != "alembic":
            _ensure_schedule_precheck(conn)
            _ensure_schedule_precheck(conn)
        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.upgrade()

        columns = {column["name"] for column in inspect(conn).get_columns("schedules")}
        assert columns >= _SCHEDULE_COLUMNS
        row = conn.execute(
            text(
                "SELECT precheck, consecutive_check_errors, idle_checks_since_run, "
                "last_check_outcome FROM schedules"
            )
        ).one()
        assert (bool(row[0]), row[1], row[2], row[3]) == (False, 0, 0, None)
        assert "precheck" in {c["name"] for c in inspect(conn).get_columns("schedule_fires")}
        assert _accepts(conn, "idle-fire", "idle")
        assert not _accepts(conn, "bogus-fire", "bogus")
        assert (
            conn.execute(
                text("SELECT status FROM schedule_fires WHERE fire_id = 'claimed-fire'")
            ).scalar_one()
            == "claimed"
        )

        if upgrade_path != "bootstrap":
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
            assert not _SCHEDULE_COLUMNS & {
                column["name"] for column in inspect(conn).get_columns("schedules")
            }
            assert conn.execute(text("SELECT fire_id FROM schedule_fires")).scalars().all() == [
                "claimed-fire"
            ]
            assert not _accepts(conn, "idle-again", "idle")

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
