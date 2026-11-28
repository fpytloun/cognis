"""SQLAlchemy 2.x async engine and session factory."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any, cast

from prometheus_client import Counter, Gauge
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry, NullPool

from cognis import json_codec
from cognis.logging import get_logger
from cognis.store import work_live_invalidation as _work_live_invalidation  # noqa: F401

logger = get_logger(__name__)

DB_POOL_CHECKED_OUT = Gauge(
    "cognis_db_pool_checked_out",
    "Current SQLAlchemy database connections checked out by this process",
)
DB_POOL_CONNECTIONS_TOTAL = Counter(
    "cognis_db_pool_connections_total",
    "SQLAlchemy database connections created by this process",
)
DB_POOL_CONNECTIONS_CLOSED_TOTAL = Counter(
    "cognis_db_pool_connections_closed_total",
    "SQLAlchemy database connections closed by this process",
)
DB_POOL_INVALIDATIONS_TOTAL = Counter(
    "cognis_db_pool_invalidations_total",
    "SQLAlchemy database connections invalidated by this process",
)


def pool_snapshot(engine: AsyncEngine) -> dict[str, int]:
    """Return bounded QueuePool state for diagnostics."""
    pool = engine.sync_engine.pool
    snapshot: dict[str, int] = {}
    for name in ("size", "checkedin", "checkedout", "overflow"):
        value = getattr(pool, name, None)
        if callable(value):
            snapshot[name] = int(value())
    return snapshot


def _instrument_pool(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _connection_created(_: object, __: object) -> None:
        DB_POOL_CONNECTIONS_TOTAL.inc()

    @event.listens_for(engine.sync_engine, "close")
    def _connection_closed(_: object, __: object) -> None:
        DB_POOL_CONNECTIONS_CLOSED_TOTAL.inc()

    @event.listens_for(engine.sync_engine, "checkout")
    def _connection_checked_out(_: object, record: ConnectionPoolEntry, ___: object) -> None:
        info = record.record_info
        assert info is not None  # Pool events always supply an attached connection record.
        if not info.get("cognis_checked_out", False):
            info["cognis_checked_out"] = True
            DB_POOL_CHECKED_OUT.inc()

    @event.listens_for(engine.sync_engine, "checkin")
    def _connection_checked_in(_: object, record: ConnectionPoolEntry) -> None:
        # Failed acquisition can check in without checkout. record_info survives
        # invalidation, whose valid checkin may have no DBAPI connection.
        info = record.record_info
        assert info is not None
        if info.pop("cognis_checked_out", False):
            DB_POOL_CHECKED_OUT.dec()

    @event.listens_for(engine.sync_engine, "invalidate")
    def _connection_invalidated(_: object, __: object, ___: object) -> None:
        DB_POOL_INVALIDATIONS_TOTAL.inc()


def create_engine(database_url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine.

    Configures connection pooling and SQLite-specific settings.
    """
    connect_args: dict[str, object] = {}
    pool_kwargs: dict[str, object] = {}

    if database_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        pool_kwargs["poolclass"] = NullPool
    else:
        # Retain the existing 15-connection cap instead of discarding burst
        # connections and repeating synchronous driver authentication.
        pool_kwargs["pool_size"] = 15
        pool_kwargs["max_overflow"] = 0
        pool_kwargs["pool_pre_ping"] = True
        if database_url.startswith("postgresql+asyncpg:"):
            connect_args["server_settings"] = {
                "application_name": f"cognis-controller:{os.getpid()}",
                # Authorization subqueries inflate plan costs past the JIT
                # thresholds; compiling then takes seconds for queries that
                # execute in milliseconds.
                "jit": "off",
            }

    engine = create_async_engine(
        database_url,
        connect_args=connect_args,
        echo=False,
        json_deserializer=json_codec.decode,
        **pool_kwargs,
    )
    _instrument_pool(engine)

    # Enable WAL mode for SQLite to prevent "database is locked" errors
    if database_url.startswith("sqlite"):

        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragma(dbapi_conn: object, _: object) -> None:
            cursor = cast(Any, dbapi_conn).cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
            # Library folder keys (store/library_queries.py) hash like PostgreSQL's sha256().
            cast(Any, dbapi_conn).create_function(
                "cognis_sha256_hex",
                1,
                lambda value: (
                    hashlib.sha256(value.encode()).hexdigest()[:32] if value is not None else None
                ),
                deterministic=True,
            )

    return engine


class _OwnedAsyncSession(AsyncSession):
    """Keep transaction cleanup owned until it finishes, including on cancellation.

    Cleanup completion is driver-dependent; bounded drains retain unfinished work.
    """

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        cleanup = asyncio.create_task(self.close())
        cancelled: asyncio.CancelledError | None = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
        cleanup.result()
        if cancelled is not None:
            raise cancelled


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to the engine."""
    return async_sessionmaker(
        engine,
        class_=_OwnedAsyncSession,
        expire_on_commit=False,
    )


@asynccontextmanager
async def get_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    """Context manager for database sessions with automatic rollback on error."""
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def read_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    """Own a short database snapshot; callers must not perform external I/O.

    PostgreSQL READ COMMITTED is not a multi-query snapshot. SQLite's legacy
    driver does not begin a transaction for SELECT, so explicitly begin there.
    Closing rolls back and releases the snapshot, including on cancellation.
    """
    async with session_factory() as session:
        if session.get_bind().dialect.name == "postgresql":
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            await session.execute(text("SET TRANSACTION READ ONLY"))
        else:
            await session.execute(text("BEGIN"))
        yield session


async def check_connection(engine: AsyncEngine) -> bool:
    """Verify database connectivity."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception:
        logger.exception("Database connection check failed")
        return False
