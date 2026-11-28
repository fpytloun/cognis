"""Prompt-cache keepalive scheduling, cost cap and turn-owned cancellation."""

from __future__ import annotations

import asyncio
import logging

import pytest

from cognis.core import prompt_cache_keepalive
from cognis.core.prompt_cache_keepalive import (
    KeepaliveTarget,
    PromptCacheKeepalive,
    RefreshReaper,
    keepalive_target,
)
from cognis.models.config import ModelInfo

OPUS = ModelInfo(model_id="claude-opus-5-5", input_cost_per_mtok=4.0, cache_read_cost_per_mtok=0.2)
CACHED = {"cache_read_input_tokens": 90_000, "cache_creation_input_tokens": 10_000}


class _Clock:
    """Virtual time: sleeping advances the clock instead of waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


async def _settle() -> None:
    for _ in range(500):
        await asyncio.sleep(0)


async def _published(target: KeepaliveTarget) -> bool:
    del target
    return True


def _keepalive(clock: _Clock, refreshes: list[float], released: list[str]) -> PromptCacheKeepalive:
    async def refresh(request_id: str) -> dict[str, int]:
        assert request_id == "llmr_turn"
        refreshes.append(clock.now)
        return {"cache_read_input_tokens": 100_000}

    return PromptCacheKeepalive(
        refresh=refresh,
        release=released.append,
        publish=_published,
        reaper=RefreshReaper(),
        clock=clock.time,
        sleep=clock.sleep,
    )


def _target(ttl: str) -> object:
    target = keepalive_target(
        llm_request_id="llmr_turn",
        session_id="sess",
        started_at=0.0,
        ttl=ttl,
        usage=CACHED,
        model_info=OPUS,
    )
    assert target is not None
    return target


@pytest.mark.asyncio
async def test_five_minute_cache_is_refreshed_until_refreshes_would_cost_a_rebuild() -> None:
    clock, refreshes, released = _Clock(), [], []
    keepalive = _keepalive(clock, refreshes, released)

    keepalive.arm(_target("5m"))
    await _settle()

    # 100k tokens: a 5m rebuild costs $5 - $0.20 more per MTok than a read,
    # so 24 reads ($4.80) are the most that can still pay off.
    assert len(refreshes) == 24
    assert refreshes[:3] == [240.0, 480.0, 720.0]
    keepalive.disarm()
    assert released == ["llmr_turn"]


@pytest.mark.asyncio
async def test_one_hour_cache_is_refreshed_before_expiry_within_the_duration_limit() -> None:
    clock, refreshes, released = _Clock(), [], []
    keepalive = _keepalive(clock, refreshes, released)

    keepalive.arm(_target("1h"))
    await _settle()

    # Five minutes before each expiry, and never past two hours of waiting.
    assert refreshes == [3300.0, 6600.0]
    keepalive.disarm()


@pytest.mark.asyncio
async def test_disarm_before_the_next_model_call_stops_pending_refreshes() -> None:
    clock, refreshes, released = _Clock(), [], []
    due = asyncio.Event()

    async def sleep_until_due(seconds: float) -> None:
        await due.wait()
        clock.now += seconds

    async def refresh(request_id: str) -> dict[str, int]:
        refreshes.append(clock.now)
        return {"cache_read_input_tokens": 100_000}

    keepalive = PromptCacheKeepalive(
        refresh=refresh,
        release=released.append,
        publish=_published,
        reaper=RefreshReaper(),
        clock=clock.time,
        sleep=sleep_until_due,
    )
    keepalive.arm(_target("5m"))
    await _settle()

    keepalive.disarm()
    due.set()
    await _settle()

    assert refreshes == []
    assert released == ["llmr_turn"]


class _SlowCleanupRefresh:
    """The first refresh stays in flight; once cancelled, its cleanup suspends.

    This is the shape of a refresh cancelled while its HTTP response or
    credential resolution is still unwinding.
    """

    def __init__(self) -> None:
        self.calls = 0
        self.in_flight = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.finish_cleanup = asyncio.Event()
        self.cleanup_done = False

    async def __call__(self, request_id: str) -> dict[str, int]:
        del request_id
        self.calls += 1
        if self.calls > 1:
            return {"cache_read_input_tokens": 100_000}
        self.in_flight.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.cleanup_started.set()
            await self.finish_cleanup.wait()
            self.cleanup_done = True
        return {}


class _StalledCleanupRefresh:
    """The refresh stays in flight; once cancelled, closing its response never ends by itself."""

    def __init__(self) -> None:
        self.in_flight = asyncio.Event()
        self.tasks: list[asyncio.Task[object]] = []

    async def __call__(self, request_id: str) -> dict[str, int]:
        del request_id
        task = asyncio.current_task()
        assert task is not None
        self.tasks.append(task)
        self.in_flight.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.Event().wait()
        return {}


async def _cancellation_resistant_refresh(
    survives: int, release: asyncio.Event | None = None
) -> asyncio.Task[None]:
    """A refresh whose cleanup swallows the first ``survives`` cancellations."""

    async def refresh() -> None:
        survived = 0
        while True:
            try:
                await (release or asyncio.Event()).wait()
                return
            except asyncio.CancelledError:
                if survived >= survives:
                    raise
                survived += 1

    task = asyncio.create_task(refresh())
    await asyncio.sleep(0)
    return task


def _reaper_tasks() -> list[asyncio.Task[object]]:
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "prompt-cache-keepalive-reaper" and not task.done()
    ]


async def _in_flight_refresh(
    refresh: _SlowCleanupRefresh | _StalledCleanupRefresh,
) -> PromptCacheKeepalive:
    clock = _Clock()
    keepalive = PromptCacheKeepalive(
        refresh=refresh,
        release=lambda _id: None,
        publish=_published,
        reaper=RefreshReaper(),
        clock=clock.time,
        sleep=clock.sleep,
    )
    keepalive.arm(_target("5m"))
    await asyncio.wait_for(refresh.in_flight.wait(), 1)
    return keepalive


@pytest.mark.asyncio
async def test_settle_waits_until_a_cancelled_refresh_has_finished_its_cleanup() -> None:
    refresh = _SlowCleanupRefresh()
    keepalive = await _in_flight_refresh(refresh)

    keepalive.disarm()
    settle = asyncio.create_task(keepalive.settle())
    await asyncio.wait_for(refresh.cleanup_started.wait(), 1)
    await _settle()
    assert not settle.done()

    refresh.finish_cleanup.set()
    await asyncio.wait_for(settle, 1)
    assert refresh.cleanup_done


@pytest.mark.asyncio
async def test_cancelled_turn_releases_the_session_only_after_refresh_cleanup() -> None:
    refresh = _SlowCleanupRefresh()
    keepalive = await _in_flight_refresh(refresh)
    teardown: list[str] = []

    async def turn_cleanup() -> None:
        keepalive.disarm()
        try:
            await keepalive.settle()
        finally:
            teardown.append("session lock released")

    task = asyncio.create_task(turn_cleanup())
    await asyncio.wait_for(refresh.cleanup_started.wait(), 1)
    task.cancel()
    await _settle()
    assert teardown == []

    refresh.finish_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert refresh.cleanup_done
    assert teardown == ["session lock released"]


@pytest.mark.asyncio
async def test_a_new_refresh_waits_for_the_cancelled_one_to_finish() -> None:
    refresh = _SlowCleanupRefresh()
    keepalive = await _in_flight_refresh(refresh)

    keepalive.disarm()
    keepalive.arm(_target("5m"))
    await asyncio.wait_for(refresh.cleanup_started.wait(), 1)
    await _settle()
    assert refresh.calls == 1

    refresh.finish_cleanup.set()
    await _settle()
    assert refresh.cleanup_done
    assert refresh.calls > 1
    keepalive.disarm()
    await keepalive.settle()


@pytest.mark.asyncio
async def test_settle_hands_a_refresh_whose_cleanup_never_ends_to_the_reaper(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(prompt_cache_keepalive, "SETTLE_TIMEOUT_SECONDS", 0.05)
    refresh = _StalledCleanupRefresh()
    keepalive = await _in_flight_refresh(refresh)

    with caplog.at_level(logging.INFO, logger=prompt_cache_keepalive.__name__):
        keepalive.disarm()
        await asyncio.wait_for(keepalive.settle(), 1)
        (stalled,) = refresh.tasks
        assert not stalled.done()

        await asyncio.wait_for(asyncio.wait({stalled}), 1)
        await _settle()

    assert stalled.cancelled()
    reaper_logs = [
        (record.getMessage(), getattr(record, "extra_data", {}).get("llm_request_id"))
        for record in caplog.records
        if "reap" in record.getMessage()
    ]
    assert reaper_logs == [
        ("prompt cache keepalive refresh did not unwind in time; reaping it", "llmr_turn"),
        ("prompt cache keepalive refresh reaped", "llmr_turn"),
    ]


@pytest.mark.asyncio
async def test_closing_the_reaper_ends_a_refresh_it_still_owns() -> None:
    reaper = RefreshReaper()
    # Outlives the reaper's first cancellation; its next retry is a second away.
    refresh = await _cancellation_resistant_refresh(survives=1)
    reaper.adopt(refresh, _target("5m"))
    await _settle()
    assert not refresh.done()

    await asyncio.wait_for(reaper.close(), 0.5)

    assert refresh.cancelled()
    assert _reaper_tasks() == []


@pytest.mark.asyncio
async def test_closing_the_reaper_logs_a_refresh_that_outlives_its_final_cancellation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(prompt_cache_keepalive, "SETTLE_TIMEOUT_SECONDS", 0.05)
    reaper = RefreshReaper()
    release = asyncio.Event()
    refresh = await _cancellation_resistant_refresh(survives=1_000, release=release)
    reaper.adopt(refresh, _target("5m"))

    with caplog.at_level(logging.WARNING, logger=prompt_cache_keepalive.__name__):
        await asyncio.wait_for(reaper.close(), 1)

    assert not refresh.done()
    assert _reaper_tasks() == []
    (survivor,) = [
        record
        for record in caplog.records
        if record.getMessage()
        == "prompt cache keepalive refresh still running after its final cancellation"
    ]
    assert getattr(survivor, "extra_data", None) == {
        "session_id": "sess",
        "llm_request_id": "llmr_turn",
    }
    release.set()
    await asyncio.wait_for(refresh, 1)


@pytest.mark.asyncio
async def test_cancelling_the_reaper_still_ends_its_refresh() -> None:
    reaper = RefreshReaper()
    refresh = await _cancellation_resistant_refresh(survives=1)
    reaper.adopt(refresh, _target("5m"))
    await _settle()
    (reaping,) = _reaper_tasks()

    reaping.cancel()
    await asyncio.wait({reaping}, timeout=0.5)

    assert reaping.cancelled()
    assert refresh.cancelled()


@pytest.mark.asyncio
async def test_each_refresh_is_published_before_it_is_sent() -> None:
    clock, events = _Clock(), []

    async def publish(target: KeepaliveTarget) -> bool:
        events.append(("published", target.llm_request_id, clock.now))
        return True

    async def refresh(request_id: str) -> dict[str, int]:
        events.append(("refreshed", request_id, clock.now))
        return {"cache_read_input_tokens": 100_000}

    keepalive = PromptCacheKeepalive(
        refresh=refresh,
        release=lambda _id: None,
        publish=publish,
        reaper=RefreshReaper(),
        clock=clock.time,
        sleep=clock.sleep,
    )
    keepalive.arm(_target("1h"))
    await _settle()

    assert events == [
        ("published", "llmr_turn", 3300.0),
        ("refreshed", "llmr_turn", 3300.0),
        ("published", "llmr_turn", 6600.0),
        ("refreshed", "llmr_turn", 6600.0),
    ]
    keepalive.disarm()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("published", "publish_seconds", "dispatch_seconds", "disabled"),
    [(False, 0.0, 0.0, False), (True, 3_600.0, 0.0, True), (True, 0.0, 0.2, True)],
    ids=["publication failed", "publication stalled", "dispatch slow"],
)
async def test_a_refresh_goes_out_only_soon_after_it_was_published(
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
    publish_seconds: float,
    dispatch_seconds: float,
    disabled: bool,
) -> None:
    monkeypatch.setattr(prompt_cache_keepalive, "MAX_REFRESH_SECONDS", 0.1)
    clock, publications, sent = _Clock(), [], []

    async def publish(target: KeepaliveTarget) -> bool:
        del target
        publications.append(clock.now)
        await asyncio.sleep(publish_seconds)
        return published

    async def refresh(request_id: str) -> dict[str, int]:
        # Resolving the credential can wait on a lock before the request goes out.
        await asyncio.sleep(dispatch_seconds)
        sent.append(request_id)
        return {"cache_read_input_tokens": 100_000}

    keepalive = PromptCacheKeepalive(
        refresh=refresh,
        release=lambda _id: None,
        publish=publish,
        reaper=RefreshReaper(),
        clock=clock.time,
        sleep=clock.sleep,
    )
    keepalive.arm(_target("5m"))
    await asyncio.sleep(0.4)

    assert publications == [240.0]
    assert sent == []
    assert keepalive.enabled is not disabled
    keepalive.disarm()


@pytest.mark.asyncio
async def test_repeated_turn_cancellation_neither_cuts_short_nor_extends_the_bounded_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prompt_cache_keepalive, "SETTLE_TIMEOUT_SECONDS", 0.3)
    refresh = _StalledCleanupRefresh()
    keepalive = await _in_flight_refresh(refresh)
    loop = asyncio.get_running_loop()
    released_at: list[float] = []

    async def turn_cleanup() -> None:
        keepalive.disarm()
        try:
            await keepalive.settle()
        finally:
            released_at.append(loop.time())

    started = loop.time()
    turn = asyncio.create_task(turn_cleanup())
    for _ in range(3):
        await asyncio.sleep(0.08)
        turn.cancel()
    assert not turn.done()

    await asyncio.wait({turn}, timeout=2)
    assert turn.cancelled()
    # The bound runs from the start of the settle: restarting it at the last
    # cancellation (0.24 s) would release the session only after 0.54 s.
    assert 0.29 <= released_at[0] - started < 0.45
    (stalled,) = refresh.tasks
    await asyncio.wait_for(asyncio.wait({stalled}), 2)
    assert stalled.cancelled()


@pytest.mark.asyncio
async def test_refresh_budget_counts_the_uncached_tail_after_the_last_breakpoint() -> None:
    clock, refreshes = _Clock(), []

    async def refresh(request_id: str) -> dict[str, int]:
        del request_id
        refreshes.append(clock.now)
        return {"cache_read_input_tokens": 100_000, "input_tokens": 20_000}

    keepalive = PromptCacheKeepalive(
        refresh=refresh,
        release=lambda _id: None,
        publish=_published,
        reaper=RefreshReaper(),
        clock=clock.time,
        sleep=clock.sleep,
    )
    target = keepalive_target(
        llm_request_id="llmr_turn",
        session_id="sess",
        started_at=0.0,
        ttl="5m",
        usage={"prompt_tokens": 120_000, "cache_read_input_tokens": 100_000},
        model_info=OPUS,
    )
    assert target is not None

    keepalive.arm(target)
    await _settle()

    # Each refresh: 100k reads at $0.20 plus 20k uncached at $4 = $0.10.
    # A rebuild of the 100k cached prefix costs $0.48 more than reading it.
    assert len(refreshes) == 4
    keepalive.disarm()


@pytest.mark.asyncio
async def test_a_refresh_that_could_not_run_before_expiry_is_skipped() -> None:
    clock, refreshes, released = _Clock(), [], []
    keepalive = _keepalive(clock, refreshes, released)
    target = _target("5m")
    clock.now = 400.0  # the event loop stalled past the 5-minute lifetime

    keepalive.arm(target)
    await _settle()

    assert refreshes == []


def test_a_response_that_cached_nothing_has_no_keepalive_target() -> None:
    assert (
        keepalive_target(
            llm_request_id="llmr",
            session_id="sess",
            started_at=0.0,
            ttl="5m",
            usage={"prompt_tokens": 2_000},
            model_info=OPUS,
        )
        is None
    )
