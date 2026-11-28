"""Staged context settings default on, and seeding keeps a value stored before upgrade."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from cognis.bootstrap import run_schema_bootstrap, seed_default_settings
from cognis.store.models import Base
from cognis.store.queries import get_setting_value

PRIOR_THINKING = "session.prior_thinking_projection_enabled"
FOLLOW_UP = "session.follow_up_context_replay_enabled"

# The rerunnable statement docs/guide/context-management.md gives for a key the
# running version does not know.
TURN_OFF = sa.text(
    "INSERT INTO settings (key, value, category, updated_at) "
    "VALUES (:key, 'false', 'session', CURRENT_TIMESTAMP) "
    "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
)
STORE_ON = sa.text(
    "INSERT INTO settings (key, value, category, updated_at) "
    "VALUES (:key, 'true', 'session', CURRENT_TIMESTAMP)"
)


@pytest_asyncio.fixture
async def sqlite_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        yield engine
    finally:
        await engine.dispose()


# postgres_migration_engine is an isolated schema dropped afterwards; it skips
# without COGNIS_TEST_POSTGRES_URL.
@pytest.fixture(params=["sqlite_engine", "postgres_migration_engine"], ids=["sqlite", "postgresql"])
def engine(request: pytest.FixtureRequest) -> AsyncEngine:
    return request.getfixturevalue(request.param)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_on", "turned_off", "expected"),
    [
        ((), (), [True, True]),
        # A build that knew one key already stored it; the procedure is run twice.
        ((FOLLOW_UP,), (PRIOR_THINKING, FOLLOW_UP, PRIOR_THINKING, FOLLOW_UP), [False, False]),
        ((), (PRIOR_THINKING,), [False, True]),
    ],
    ids=["fresh", "both-turned-off-twice-over-a-stored-key", "one-turned-off"],
)
async def test_seeding_turns_the_settings_on_unless_a_value_is_stored(
    engine: AsyncEngine,
    stored_on: tuple[str, ...],
    turned_off: tuple[str, ...],
    expected: list[object],
) -> None:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        for key in stored_on:
            await connection.execute(STORE_ON, {"key": key})
        for key in turned_off:
            await connection.execute(TURN_OFF, {"key": key})

    await run_schema_bootstrap(engine)
    factory = async_sessionmaker(engine)
    async with factory() as session:
        await seed_default_settings(session)
        await session.commit()
    async with factory() as session:
        values = [await get_setting_value(session, key) for key in (PRIOR_THINKING, FOLLOW_UP)]

    assert values == expected
