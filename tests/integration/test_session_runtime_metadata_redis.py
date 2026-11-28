"""Shared runtime diagnostics against an isolated Redis via COGNIS_TEST_REDIS_URL."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest
import pytest_asyncio

from cognis.core.redis_service import RedisService
from cognis.core.session_cache import SessionCache
from cognis.models.session import SessionModel


class _Intaris:
    async def read_events(self, *_: object, **__: object) -> Any:
        from cognis.models.session import EventReadResult

        return EventReadResult(events=[], last_seq=0, has_more=False)


@pytest_asyncio.fixture
async def redis() -> Any:
    url = os.environ.get("COGNIS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set COGNIS_TEST_REDIS_URL to an isolated Redis instance")
    service = RedisService(url)
    assert await service.start()
    try:
        yield service
    finally:
        await service.aclose()


async def _wait_for_redis_clock_past(redis: RedisService, revision: int) -> None:
    """Wait until the Redis server clock in ms has passed ``revision``.

    A reset counter restarts at that clock; ordering is guaranteed only once
    the clock has passed the revision clients hold (writes within the same
    millisecond can run the counter ahead of it).
    """

    script = "local t = redis.call('TIME'); return tonumber(t[1]) * 1000 + math.floor(t[2] / 1000)"
    for _ in range(100):
        if int(await redis.eval(script)) > revision:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("Redis clock did not pass the held revision")


async def _measure(cache: SessionCache, session: SessionModel, prompt_tokens: int) -> None:
    cache.update_context_usage(
        session,
        prompt_tokens=prompt_tokens,
        max_context_tokens=1_000_000,
        available_prompt_tokens=839_232,
        model="claude-opus-5-5",
        provider_id="anthropic",
    )
    await cache.persist_runtime_metadata(session.session_id)


@pytest.mark.asyncio
async def test_usage_after_an_idle_expiry_supersedes_what_clients_already_hold(
    redis: RedisService,
) -> None:
    """Clients keep the usage with the highest revision; a new measurement must win.

    The runtime metadata and its revision counter expire after an idle hour.
    A browser that kept the last usage from before must still accept every
    measurement taken after the expiry, on any replica.
    """

    session = SessionModel(
        session_id=f"sess_{uuid.uuid4().hex}",
        conversation_id="conv-runtime-revision",
        user_email="user@example.com",
        agent_id="agent-1",
    )
    before = SessionCache(_Intaris(), redis_service=redis)
    await before.refresh(session)
    for tokens in (600_000, 610_000, 625_520):
        await _measure(before, session, tokens)
    held_by_client = await SessionCache(_Intaris(), redis_service=redis).load_context_usage(
        session.session_id
    )
    assert held_by_client is not None

    # An idle hour: Redis expires the payload and the counter; replicas restart.
    prefix = f"cognis:session-runtime:v1:{session.session_id}"
    await redis.delete(prefix)
    await redis.delete(f"{prefix}:revision")
    await _wait_for_redis_clock_past(redis, held_by_client["runtime_metadata_revision"])
    after = SessionCache(_Intaris(), redis_service=redis)
    await after.refresh(session)
    await _measure(after, session, 404_404)

    other_replica = SessionCache(_Intaris(), redis_service=redis)
    frames = [
        after.get_context_usage(session.session_id),
        await other_replica.load_context_usage(session.session_id),
    ]
    for frame in frames:
        assert frame is not None
        assert frame["prompt_tokens"] == 404_404
        assert frame["runtime_metadata_revision"] > held_by_client["runtime_metadata_revision"]
        assert frame["context_projection_policy"]["trigger_tokens"] == 713_347
    await redis.delete(prefix)
    await redis.delete(f"{prefix}:revision")


@pytest.mark.asyncio
async def test_a_replica_cached_before_the_first_measurement_reports_the_shared_usage(
    redis: RedisService,
) -> None:
    session = SessionModel(
        session_id=f"sess_{uuid.uuid4().hex}",
        conversation_id="conv-runtime-early-entry",
        user_email="user@example.com",
        agent_id="agent-1",
    )
    early = SessionCache(_Intaris(), redis_service=redis)
    await early.refresh(session)
    assert await early.load_context_usage(session.session_id) is None

    running = SessionCache(_Intaris(), redis_service=redis)
    await running.refresh(session)
    await _measure(running, session, 321_000)

    usage = await early.load_context_usage(session.session_id)
    assert usage is not None
    assert usage["prompt_tokens"] == 321_000
    prefix = f"cognis:session-runtime:v1:{session.session_id}"
    await redis.delete(prefix)
    await redis.delete(f"{prefix}:revision")


@pytest.mark.asyncio
async def test_after_a_redis_data_loss_another_replica_continues_above_every_revision(
    redis: RedisService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replica clocks do not order revisions; a replica far ahead cannot strand the next one."""

    import time as time_module

    session = SessionModel(
        session_id=f"sess_{uuid.uuid4().hex}",
        conversation_id="conv-runtime-revision-replicas",
        user_email="user@example.com",
        agent_id="agent-1",
    )
    ahead = SessionCache(_Intaris(), redis_service=redis)
    await ahead.refresh(session)
    real_time_ns = time_module.time_ns
    with monkeypatch.context() as clock:
        # This replica's clock runs a day ahead while it publishes.
        clock.setattr(time_module, "time_ns", lambda: real_time_ns() + 86_400 * 10**9)
        for tokens in (600_000, 610_000):
            await _measure(ahead, session, tokens)
    held_by_client = ahead.get_context_usage(session.session_id)
    assert held_by_client is not None

    # Redis loses its data; a replica that never served the session measures next.
    prefix = f"cognis:session-runtime:v1:{session.session_id}"
    await redis.delete(prefix)
    await redis.delete(f"{prefix}:revision")
    await _wait_for_redis_clock_past(redis, held_by_client["runtime_metadata_revision"])
    fresh = SessionCache(_Intaris(), redis_service=redis)
    await fresh.refresh(session)
    await _measure(fresh, session, 404_404)

    stored = await SessionCache(_Intaris(), redis_service=redis).load_context_usage(
        session.session_id
    )
    assert stored is not None
    assert stored["prompt_tokens"] == 404_404
    assert stored["runtime_metadata_revision"] > held_by_client["runtime_metadata_revision"]
    await redis.delete(prefix)
    await redis.delete(f"{prefix}:revision")
