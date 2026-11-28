from __future__ import annotations

import contextlib
import importlib
import json
import os
import sqlite3
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, schema
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.executor_policy import ExecutorPolicy
from cognis.core.executor_pool import resolve_executor_pool, tool_observed_on
from cognis.store.database import create_engine, create_session_factory
from cognis.store.executor_tool_names_schema import ensure_executor_observed_tool_names
from cognis.store.models import ExecutorRow
from cognis.store.queries import (
    get_executor_row,
    repair_executor_observed_tool_names,
    update_executor_runtime_state,
)

UPDATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
# Catalog -> distinct names, sorted; None means "not yet observed".
CATALOGS: dict[str, tuple[object, list[str] | None]] = {
    "named": (
        [
            {"name": "read"},
            {"tool_name": "write"},
            "bash",
            {"name": "read"},
            {"name": "", "tool_name": "grep"},
            {"name": 5},
            "",
        ],
        ["", "bash", "grep", "read", "write"],
    ),
    "nameless": ([{"description": "no name"}], []),
    "empty": ([], None),
    "json_null": (None, None),
    "sql_null": (sa.null(), None),
}
# JSON text the column stores but PostgreSQL's json operators cannot read back.
NUL_ESCAPE = '[{"name":"read","inputSchema":{"enum":["\\u0000"]}},"\\u0000"]'
LONE_SURROGATE = '[{"name":"read","description":"\\ud800"}]'
RAW_CATALOGS = {
    "nul_escape": (NUL_ESCAPE, ["\x00", "read"]),
    "lone_surrogate": (LONE_SURROGATE, ["read"]),
}


# The columns a previous release writes; the current model adds defaults for new ones.
PREVIOUS_EXECUTORS = sa.table(
    "executors",
    sa.column("executor_id"),
    sa.column("name"),
    sa.column("executor_type"),
    sa.column("status"),
    sa.column("labels", sa.JSON),
    sa.column("desired_config_version"),
    sa.column("applied_config_version"),
    sa.column("observed_tools", sa.JSON),
    sa.column("runtime_state"),
    sa.column("created_at", sa.TIMESTAMP(timezone=True)),
    sa.column("updated_at", sa.TIMESTAMP(timezone=True)),
)


def _raw_catalog(connection, value: str) -> sa.ColumnElement:
    """Store exact JSON text, which no client serializer would produce for these."""

    literal = sa.literal(value, sa.String)
    return sa.cast(literal, sa.JSON) if connection.dialect.name == "postgresql" else literal


def _migrate(connection, action: str) -> None:
    migration = importlib.import_module("cognis.store.migrations.versions.201_executor_tool_names")
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, action)()


def _has_names_column(connection) -> bool:
    columns = inspect(connection).get_columns("executors")
    return any(column["name"] == "observed_tool_names" for column in columns)


@contextlib.asynccontextmanager
async def _database(tmp_path: Path, dialect: str) -> AsyncIterator[AsyncEngine]:
    url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    if dialect == "postgres" and not url:
        pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
    if dialect == "sqlite":
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/tool-names.db")
        try:
            yield engine
        finally:
            await engine.dispose()
        return
    assert url is not None
    url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    admin = create_engine(url)
    schema_name = f"executor_tool_names_{uuid.uuid4().hex}"
    async with admin.begin() as conn:
        await conn.execute(schema.CreateSchema(schema_name))
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": f'"{schema_name}"'}}
    )
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(schema.DropSchema(schema_name, cascade=True))
        await admin.dispose()


async def _rows(engine: AsyncEngine) -> dict[str, tuple]:
    """Read preserved fields, plus names when the column exists, decoded by type."""

    async with engine.connect() as connection:
        with_names = await connection.run_sync(_has_names_column)
        columns = [
            sa.column("executor_id"),
            sa.column("observed_tools", sa.JSON),
            sa.column("labels", sa.JSON),
            sa.column("desired_config_version"),
            sa.column("updated_at", sa.TIMESTAMP(timezone=True)),
        ]
        if with_names:
            columns.append(sa.column("observed_tool_names", sa.JSON))
        result = await connection.execute(sa.select(*columns).select_from(sa.table("executors")))
        rows = {}
        for executor_id, *values in result.all():
            stamp = values[3]
            values[3] = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
            rows[executor_id] = tuple(values)
        return rows


def _names(rows: dict[str, tuple]) -> dict[str, list[str] | None]:
    return {key: None if values[4] is None else sorted(values[4]) for key, values in rows.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
async def test_tool_names_upgrade_bootstrap_and_downgrade_preserve_executors(tmp_path, dialect):
    async with _database(tmp_path, dialect) as engine:
        await run_schema_bootstrap(engine)
        # Previous release layout, with live rows written before the names existed.
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: _migrate(sync, "downgrade"))
            assert not await conn.run_sync(_has_names_column)
            catalogs = {key: catalog for key, (catalog, _names) in CATALOGS.items()}
            catalogs |= {key: _raw_catalog(conn, text) for key, (text, _) in RAW_CATALOGS.items()}
            for key, catalog in catalogs.items():
                await conn.execute(
                    PREVIOUS_EXECUTORS.insert().values(
                        executor_id=key,
                        name=key,
                        executor_type="websocket",
                        status="active",
                        labels={"site": key},
                        desired_config_version=7,
                        applied_config_version=7,
                        observed_tools=catalog,
                        runtime_state="active",
                        created_at=UPDATED_AT,
                        updated_at=UPDATED_AT,
                    )
                )
        before = await _rows(engine)
        expected = {key: names for key, (_catalog, names) in {**CATALOGS, **RAW_CATALOGS}.items()}

        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: _migrate(sync, "upgrade"))
        upgraded = await _rows(engine)
        assert {key: values[:4] for key, values in upgraded.items()} == before
        assert _names(upgraded) == expected

        # Startup bootstrap after the migration changes nothing.
        await run_schema_bootstrap(engine)
        await run_schema_bootstrap(engine)
        assert await _rows(engine) == upgraded

        # Startup on the previous schema installs it first; the migration converges.
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: _migrate(sync, "downgrade"))
        assert await _rows(engine) == before
        async with engine.begin() as conn:
            await conn.run_sync(ensure_executor_observed_tool_names)
            await conn.run_sync(ensure_executor_observed_tool_names)
            await conn.run_sync(lambda sync: _migrate(sync, "upgrade"))
        assert await _rows(engine) == upgraded


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
async def test_catalog_write_from_a_stale_session_stores_its_own_names(tmp_path, dialect):
    async with _database(tmp_path, dialect) as engine:
        await run_schema_bootstrap(engine)
        factory = create_session_factory(engine)
        async with factory() as session:
            session.add(ExecutorRow(executor_id="exec", name="exec", executor_type="websocket"))
            await session.commit()
        async with factory() as session:
            await update_executor_runtime_state(
                session, "exec", observed_tools=[{"name": "read", "rev": 1}]
            )
            await session.commit()

        async with factory() as stale, factory() as other:
            # A caller holding the row keeps its loaded state across commits.
            held = await get_executor_row(stale, "exec")
            await stale.commit()
            await update_executor_runtime_state(other, "exec", observed_tools=[{"name": "bash"}])
            await other.commit()
            assert held is not None and held.observed_tool_names == ["read"]
            # Same names as the stale copy, different catalog.
            await update_executor_runtime_state(
                stale, "exec", observed_tools=[{"name": "read", "rev": 2}]
            )
            await stale.commit()

        async with engine.connect() as conn:
            catalog, names = (
                await conn.execute(
                    sa.select(
                        ExecutorRow.__table__.c.observed_tools,
                        ExecutorRow.__table__.c.observed_tool_names,
                    )
                )
            ).one()
        assert catalog == [{"name": "read", "rev": 2}]
        assert names == ["read"]


CURRENT_WRITE = (
    "UPDATE executors SET observed_tools = ?, observed_tool_names = ?, "
    "observed_tool_names_revision = observed_tool_names_revision + 1"
)
PREVIOUS_RELEASE_WRITE = "UPDATE executors SET observed_tools = ?"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write", "written_catalog", "written_names"),
    [
        (CURRENT_WRITE, '[{"name": "bash"}]', '["bash"]'),
        (CURRENT_WRITE, "[]", None),
        # A previous release writes the catalog alone; the trigger clears the names.
        (PREVIOUS_RELEASE_WRITE, '[{"name": "bash"}]', None),
    ],
    ids=["with-names", "empty-catalog", "previous-release"],
)
async def test_repair_never_stores_names_for_a_catalog_written_after_its_read(
    tmp_path, write, written_catalog, written_names
):
    # SQLite ignores FOR UPDATE, so another writer can commit between the
    # repair reading the catalog and storing its names.
    path = tmp_path / "repair-race.db"
    engine = create_engine(f"sqlite+aiosqlite:///{path}")
    factory = create_session_factory(engine)
    try:
        await run_schema_bootstrap(engine)
        async with engine.begin() as conn:
            await conn.execute(
                PREVIOUS_EXECUTORS.insert().values(
                    executor_id="exec",
                    name="exec",
                    executor_type="websocket",
                    status="active",
                    desired_config_version=1,
                    applied_config_version=1,
                    observed_tools=[{"name": "read"}],
                    runtime_state="active",
                    created_at=UPDATED_AT,
                    updated_at=UPDATED_AT,
                )
            )
        fired: list[str] = []

        def current_writer_commits_first(_conn, _cursor, statement, *_args) -> None:
            if fired or not statement.startswith("UPDATE executors SET observed_tool_names"):
                return
            fired.append(statement)
            other = sqlite3.connect(path, timeout=5)
            try:
                if write == CURRENT_WRITE:
                    other.execute(write, (written_catalog, written_names))
                else:
                    other.execute(write, (written_catalog,))
                other.commit()
            finally:
                other.close()

        sa.event.listen(engine.sync_engine, "before_cursor_execute", current_writer_commits_first)
        async with factory() as session:
            await repair_executor_observed_tool_names(session, "exec")
            await session.commit()
        assert fired

        async with engine.connect() as conn:
            catalog, names = (
                await conn.execute(
                    sa.select(
                        ExecutorRow.__table__.c.observed_tools,
                        ExecutorRow.__table__.c.observed_tool_names,
                    )
                )
            ).one()
        assert catalog == json.loads(written_catalog)
        assert names == (None if written_names is None else json.loads(written_names))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_migration_after_bootstrap_keeps_previous_release_writes_detected(tmp_path):
    # Bootstrap already installed everything; the Helm migration Job then runs
    # migration 201 while a previous-release pod keeps writing catalogs.
    path = tmp_path / "migrate-after-bootstrap.db"
    engine = create_engine(f"sqlite+aiosqlite:///{path}")
    factory = create_session_factory(engine)
    try:
        await run_schema_bootstrap(engine)
        async with engine.begin() as conn:
            await conn.execute(
                PREVIOUS_EXECUTORS.insert().values(
                    executor_id="exec",
                    name="exec",
                    executor_type="websocket",
                    status="active",
                    desired_config_version=1,
                    applied_config_version=1,
                    runtime_state="active",
                    created_at=UPDATED_AT,
                    updated_at=UPDATED_AT,
                )
            )
        async with factory() as session:
            await update_executor_runtime_state(session, "exec", observed_tools=[{"name": "read"}])
            await session.commit()
        fired: list[str] = []

        def previous_release_writes_during_trigger_install(_conn, _cursor, statement, *_a):
            if fired or not statement.lstrip().upper().startswith("CREATE TRIGGER"):
                return
            fired.append(statement)
            other = sqlite3.connect(path, timeout=5)
            try:
                other.execute(PREVIOUS_RELEASE_WRITE, ('[{"name": "bash"}]',))
                other.commit()
            finally:
                other.close()

        sa.event.listen(
            engine.sync_engine,
            "before_cursor_execute",
            previous_release_writes_during_trigger_install,
        )
        async with engine.connect() as conn:
            await conn.run_sync(lambda sync: _migrate(sync, "upgrade"))
            await conn.commit()
        assert fired

        async with engine.connect() as conn:
            catalog, names = (
                await conn.execute(
                    sa.select(
                        ExecutorRow.__table__.c.observed_tools,
                        ExecutorRow.__table__.c.observed_tool_names,
                    )
                )
            ).one()
        assert catalog == [{"name": "bash"}]
        assert names == ["bash"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
async def test_routing_follows_catalogs_written_without_the_names(tmp_path, dialect):
    async with _database(tmp_path, dialect) as engine:
        await run_schema_bootstrap(engine)
        factory = create_session_factory(engine)
        table = ExecutorRow.__table__

        async def available(*tools: str) -> dict[str, bool]:
            pool = await resolve_executor_pool(
                session_factory=factory,
                agent_execution={"executor_id": "exec"},
                user_email="owner@test",
                executor_owner_email="owner@test",
                policy=ExecutorPolicy(),
            )
            return {tool: tool_observed_on(pool.primary[0], tool) for tool in tools}

        async def stored_names() -> list[str] | None:
            async with engine.connect() as conn:
                return await conn.scalar(sa.select(table.c.observed_tool_names))

        async with engine.begin() as conn:
            await conn.execute(
                table.insert().values(
                    executor_id="exec",
                    name="exec",
                    executor_type="websocket",
                    enabled_tools=["*"],
                    runtime_state="active",
                    created_at=UPDATED_AT,
                    updated_at=UPDATED_AT,
                )
            )
        async with factory() as session:
            await update_executor_runtime_state(
                session, "exec", observed_tools=[{"name": "read"}, {"name": "write"}]
            )
            await session.commit()
        assert await stored_names() == ["read", "write"]
        assert await available("read", "write", "bash") == {
            "read": True,
            "write": True,
            "bash": False,
        }
        async with engine.begin() as conn:
            await conn.execute(table.update().values(runtime_metadata={"heartbeat": 1}))
        assert await stored_names() == ["read", "write"]

        # A controller release that predates the names rewrites the catalog
        # during a rolling upgrade: routing follows the new catalog exactly, and
        # the first pool read stores its names again, whatever the executor's state.
        for catalog, names, expected in (
            ([{"name": "bash"}], ["bash"], {"read": False, "write": False, "bash": True}),
            (NUL_ESCAPE, ["\x00", "read"], {"read": True, "write": False, "bash": False}),
            (LONE_SURROGATE, ["read"], {"read": True, "write": False, "bash": False}),
        ):
            async with engine.begin() as conn:
                value = _raw_catalog(conn, catalog) if isinstance(catalog, str) else catalog
                await conn.execute(PREVIOUS_EXECUTORS.update().values(observed_tools=value))
            assert await stored_names() is None
            assert await available("read", "write", "bash") == expected
            assert sorted(await stored_names() or []) == names

        # A resumed executor repairs them the same way.
        async with engine.begin() as conn:
            await conn.execute(PREVIOUS_EXECUTORS.update().values(observed_tools=[{"name": "x"}]))
        async with factory() as session:
            assert await repair_executor_observed_tool_names(session, "exec") == ["x"]
            await session.commit()
        assert await stored_names() == ["x"]

        # The current writer restores them, also for catalogs PostgreSQL cannot read.
        async with engine.begin() as conn:
            await conn.execute(
                PREVIOUS_EXECUTORS.update().values(
                    observed_tools=_raw_catalog(conn, LONE_SURROGATE)
                )
            )
        assert await stored_names() is None
        async with engine.connect() as conn:
            catalog = await conn.scalar(sa.select(table.c.observed_tools))
        async with factory() as session:
            await update_executor_runtime_state(session, "exec", observed_tools=catalog)
            await session.commit()
        assert await stored_names() == ["read"]
        assert await available("read", "bash") == {"read": True, "bash": False}

        async with factory() as session:
            await update_executor_runtime_state(session, "exec", observed_tools=[])
            await session.commit()
        # An empty catalog is not an observation; the executor's list_tools decides.
        assert await available("read", "bash") == {"read": True, "bash": True}
