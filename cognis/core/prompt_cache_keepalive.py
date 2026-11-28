"""Keep a turn's provider prompt cache warm while the turn waits between model calls.

A long tool call (a test run, a build, a delegated child) can outlast the
prompt-cache lifetime, especially the 5-minute TTL used by tasks and
workflows. The next model call of the same turn then re-writes the whole
prefix. A keepalive re-reads that prefix shortly before it expires: a cache
read is a fraction of a cache write, and Anthropic refreshes the lifetime of
every entry it reads.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from cognis.core.prompt_cache_state import COLD_SAFETY_MARGIN_SECONDS, prompt_cache_prices
from cognis.models.config import ModelInfo

logger = logging.getLogger(__name__)

# Request kwarg that asks the provider to retain the sent request for refreshes.
PROMPT_CACHE_KEEPALIVE_KWARG = "cognis_prompt_cache_keepalive"
# Usage purpose of refresh requests, kept separate from inference in telemetry.
PROMPT_CACHE_KEEPALIVE_PURPOSE = "cache_keepalive"

# Lifetime is measured from the start of the request that read or wrote the
# entry, so refreshes are scheduled from request start minus this lead time.
REFRESH_LEAD_SECONDS = {300.0: 60.0, 3600.0: 300.0}
# Bounds the waste when a turn waits a long time and then never calls the
# model again (cancelled, abandoned question).
MAX_KEEPALIVE_SECONDS = 2 * 3600.0
# How long a turn waits for cancelled refreshes to unwind before its next model
# call and before it releases the session; stragglers go to the reaper. Also
# how long the reaper waits for them at shutdown.
SETTLE_TIMEOUT_SECONDS = 5.0
# A refresh is published, dated, before it is sent. Publishing it and the whole
# refresh call must end within this bound, so a request that went out started
# less than half the cold-cache safety margin after its date. The other half
# absorbs clock differences between replicas.
MAX_REFRESH_SECONDS = COLD_SAFETY_MARGIN_SECONDS / 2
# Backoff between the reaper's repeated cancellations of a stalled refresh.
_REAP_FIRST_RETRY_SECONDS = 1.0
_REAP_MAX_RETRY_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class KeepaliveTarget:
    """The cached request the turn will continue from."""

    llm_request_id: str
    session_id: str
    started_at: float
    ttl_seconds: float
    cached_tokens: int
    read_price: float
    write_price: float
    input_price: float
    # Prompt tokens after the last cache breakpoint; every refresh pays them as input.
    uncached_tokens: int = 0
    provider_id: str | None = None
    model: str | None = None

    @property
    def ttl(self) -> str:
        """The cache TTL in Anthropic's notation."""

        return "1h" if self.ttl_seconds >= 3600.0 else "5m"


def keepalive_target(
    *,
    llm_request_id: str,
    session_id: str,
    started_at: float,
    ttl: str | None,
    usage: dict[str, Any] | None,
    model_info: ModelInfo | None,
    provider_id: str | None = None,
    model: str | None = None,
) -> KeepaliveTarget | None:
    """Describe the request to keep warm, or ``None`` when it cached nothing."""

    ttl_seconds = {"5m": 300.0, "1h": 3600.0}.get(str(ttl or ""))
    if ttl_seconds is None or not isinstance(usage, dict):
        return None
    cached = int(usage.get("cache_read_input_tokens") or 0) + int(
        usage.get("cache_write_tokens") or usage.get("cache_creation_input_tokens") or 0
    )
    if cached <= 0:
        return None
    # Normalized prompt_tokens includes cached tokens; the rest was sent uncached.
    uncached = max(0, int(usage.get("prompt_tokens") or 0) - cached)
    input_price, read_price, write_price = prompt_cache_prices(model_info, ttl_seconds)
    return KeepaliveTarget(
        llm_request_id=llm_request_id,
        session_id=session_id,
        started_at=started_at,
        ttl_seconds=ttl_seconds,
        cached_tokens=cached,
        read_price=read_price,
        write_price=write_price,
        input_price=input_price,
        uncached_tokens=uncached,
        provider_id=provider_id,
        model=model,
    )


def _log_unexpected_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("prompt cache keepalive ended with an error", exc_info=task.exception())


def _target_log_data(target: KeepaliveTarget) -> dict[str, Any]:
    return {"session_id": target.session_id, "llm_request_id": target.llm_request_id}


class RefreshReaper:
    """Owns cancelled refreshes that did not unwind within their turn's bounded wait.

    A refresh whose cleanup stalls, for example a response close or a
    credential lock that does not return, must neither hold up its turn nor
    run unowned after the turn moved on. The reaper keeps it referenced,
    cancels it again with backoff until it ends, and logs the handoff and the
    end. One reaper serves every turn of a controller process; ``close`` ends
    what it still owns before the controller closes the provider clients,
    Redis and database those refreshes may use.
    """

    def __init__(self) -> None:
        self._adopted: dict[asyncio.Task[None], KeepaliveTarget] = {}
        self._reapers: set[asyncio.Task[None]] = set()

    def adopt(self, refresh: asyncio.Task[None], target: KeepaliveTarget) -> None:
        """Take ownership of a cancelled refresh that is still unwinding."""

        self._adopted[refresh] = target
        reaper = asyncio.create_task(
            self._reap(refresh, target), name="prompt-cache-keepalive-reaper"
        )
        self._reapers.add(reaper)
        reaper.add_done_callback(self._reapers.discard)

    async def close(self) -> None:
        """Cancel every refresh still owned and wait at most ``SETTLE_TIMEOUT_SECONDS``.

        Refreshes that are still running then are logged and given up.
        """

        # Ends the refreshes here rather than through their reapers: a reaper
        # cancelled before its first step never runs its own final join.
        await self._finish(list(self._adopted))
        reapers = set(self._reapers)
        for reaper in reapers:
            reaper.cancel()
        if reapers:
            await asyncio.wait(reapers)

    async def _finish(self, refreshes: list[asyncio.Task[None]]) -> None:
        owned = {task: self._adopted.pop(task) for task in refreshes if task in self._adopted}
        pending = {task for task in owned if not task.done()}
        for task in pending:
            task.cancel()
        if pending:
            _done, pending = await asyncio.wait(pending, timeout=SETTLE_TIMEOUT_SECONDS)
        for task in pending:
            logger.warning(
                "prompt cache keepalive refresh still running after its final cancellation",
                extra={"extra_data": _target_log_data(owned[task])},
            )

    async def _reap(self, refresh: asyncio.Task[None], target: KeepaliveTarget) -> None:
        loop = asyncio.get_running_loop()
        adopted_at = loop.time()
        logger.warning(
            "prompt cache keepalive refresh did not unwind in time; reaping it",
            extra={"extra_data": {**_target_log_data(target), "timeout": SETTLE_TIMEOUT_SECONDS}},
        )
        cancels = 0
        retry = _REAP_FIRST_RETRY_SECONDS
        try:
            while not refresh.done():
                # Each cancellation interrupts whatever cleanup step is stalled.
                refresh.cancel()
                cancels += 1
                await asyncio.wait({refresh}, timeout=retry)
                retry = min(2 * retry, _REAP_MAX_RETRY_SECONDS)
        except asyncio.CancelledError:
            # A stopped reaper must not leave its refresh running unowned.
            await self._finish([refresh])
            raise
        self._adopted.pop(refresh, None)
        logger.info(
            "prompt cache keepalive refresh reaped",
            extra={
                "extra_data": {
                    **_target_log_data(target),
                    "cancels": cancels,
                    "seconds": round(loop.time() - adopted_at, 3),
                }
            },
        )


class PromptCacheKeepalive:
    """Turn-owned refresher of the prompt cache behind the turn's last model call.

    The turn arms it after a model call that the turn will follow with another
    call, and disarms it before that call and when the turn ends. At most one
    refresh task is active. ``disarm`` only requests cancellation, so it can
    run in cleanup that must not be interrupted; the turn then awaits
    ``settle`` before its next model call and before releasing the session.
    ``settle`` waits at most ``SETTLE_TIMEOUT_SECONDS`` and hands refreshes
    that are still unwinding to the process-wide ``RefreshReaper``. A newly
    armed refresh waits for refreshes cancelled since the last ``settle``.
    Refreshes stop once their cost would exceed the cache write they avoid,
    or after ``MAX_KEEPALIVE_SECONDS``.

    Every refresh is published as the session's latest cache observation
    before it is sent, and is not sent when that fails. Cancellation can land
    anywhere after the request went out, so a refresh that may have reached
    the provider is always visible to the next turn on any replica. Publishing
    and the refresh share a ``MAX_REFRESH_SECONDS`` deadline; a refresh that
    misses it is cancelled and counts as failed, so no request starts long
    after its date.

    A failed refresh disables the keepalive for the rest of the turn. Its error
    stays inside the refresh task: it never reaches the turn, and the provider
    call bypasses inference recovery, so availability state is unchanged.
    """

    def __init__(
        self,
        *,
        refresh: Callable[[str], Awaitable[dict[str, Any] | None]],
        release: Callable[[str], None],
        publish: Callable[[KeepaliveTarget], Awaitable[bool]],
        reaper: RefreshReaper,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._refresh = refresh
        self._release = release
        self._publish = publish
        self._reaper = reaper
        self._clock = clock
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self._target: KeepaliveTarget | None = None
        self._cancelled: dict[asyncio.Task[None], KeepaliveTarget] = {}
        self._failed = False

    @property
    def enabled(self) -> bool:
        """False once a refresh failed in this turn."""

        return not self._failed

    def arm(self, target: KeepaliveTarget) -> None:
        """Start keeping ``target`` warm, replacing any previous target."""

        self.disarm()
        if self._failed:
            self._release(target.llm_request_id)
            return
        self._target = target
        self._task = asyncio.create_task(
            self._run(target, after=frozenset(self._cancelled)), name="prompt-cache-keepalive"
        )
        self._task.add_done_callback(_log_unexpected_failure)

    def disarm(self) -> None:
        """Request cancellation of refreshes and release the retained request.

        The cancelled refresh may still be unwinding; ``settle`` joins it.
        """

        task, target = self._task, self._target
        self._task = self._target = None
        if target is None:
            return
        if task is not None and not task.done():
            task.cancel()
            self._cancelled[task] = target
        self._release(target.llm_request_id)

    async def settle(self) -> None:
        """Wait for cancelled refreshes to finish their own cleanup, within a bound.

        Refreshes still unwinding after ``SETTLE_TIMEOUT_SECONDS`` go to the
        reaper, so a stalled cleanup holds up neither the next model call nor
        the release of the session. Caller cancellation does not cut the
        bounded wait short; it is re-raised afterwards, so the caller's later
        cleanup still runs after the refreshes.
        """

        cancelled, self._cancelled = self._cancelled, {}
        pending = {task for task in cancelled if not task.done()}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_TIMEOUT_SECONDS
        interrupted = False
        while pending and (remaining := deadline - loop.time()) > 0:
            try:
                _done, pending = await asyncio.wait(pending, timeout=remaining)
            except asyncio.CancelledError:
                interrupted = True
                pending = {task for task in pending if not task.done()}
        for task in pending:
            self._reaper.adopt(task, cancelled[task])
        if interrupted:
            raise asyncio.CancelledError

    def discard(self, llm_request_id: str) -> None:
        """Release a retained request that will not be kept warm."""

        if self._target is None or self._target.llm_request_id != llm_request_id:
            self._release(llm_request_id)

    async def _run(self, target: KeepaliveTarget, *, after: frozenset[asyncio.Task[None]]) -> None:
        if pending := {task for task in after if not task.done()}:
            await asyncio.wait(pending)
        lead = REFRESH_LEAD_SECONDS[target.ttl_seconds]
        rebuild_premium = target.cached_tokens * (target.write_price - target.read_price)
        spent = 0.0
        refreshes = 0
        last_start = target.started_at
        deadline = target.started_at + MAX_KEEPALIVE_SECONDS
        while True:
            due = last_start + target.ttl_seconds - lead
            expected = (
                target.cached_tokens * target.read_price
                + target.uncached_tokens * target.input_price
            )
            if due > deadline or spent + expected > rebuild_premium:
                self._log("prompt cache keepalive stopped", target, refreshes, spent)
                return
            await self._sleep(max(0.0, due - self._clock()))
            started = self._clock()
            if started - last_start >= target.ttl_seconds:
                # The loop could not run in time (for example an overloaded
                # event loop); the entry may already be gone, so stop rather
                # than pay a write that the next real call pays anyway.
                self._log("prompt cache keepalive missed its window", target, refreshes, spent)
                return
            try:
                # Once the request is sent, cancellation can land before its
                # response arrives, while the provider still refreshes the
                # cache. Publishing first means another replica either sees
                # this refresh or it never happened, so it never shrinks a warm
                # prefix. The Redis write and credential resolution can both
                # stall; a request not sent by the deadline is never sent.
                async with asyncio.timeout(MAX_REFRESH_SECONDS):
                    if not await self._publish(target):
                        self._log(
                            "prompt cache keepalive stopped: refresh not published",
                            target,
                            refreshes,
                            spent,
                        )
                        return
                    usage = await self._refresh(target.llm_request_id)
            except Exception as exc:
                self._failed = True
                # Provider error text can echo request details; log only its shape.
                logger.warning(
                    "prompt cache keepalive refresh failed; disabled for this turn",
                    extra={
                        "extra_data": {
                            "session_id": target.session_id,
                            "llm_request_id": target.llm_request_id,
                            "refreshes": refreshes,
                            "error_type": type(exc).__name__,
                            "status_code": getattr(exc, "status_code", None),
                        }
                    },
                )
                return
            if usage is None:
                return
            refreshes += 1
            read = int(usage.get("cache_read_input_tokens") or 0)
            written = int(usage.get("cache_creation_input_tokens") or 0)
            uncached = int(usage.get("input_tokens") or 0)
            spent += (
                read * target.read_price
                + written * target.write_price
                + uncached * target.input_price
            )
            last_start = started
            self._log(
                "prompt cache refreshed", target, refreshes, spent, read=read, written=written
            )

    @staticmethod
    def _log(
        message: str, target: KeepaliveTarget, refreshes: int, spent: float, **counts: int
    ) -> None:
        logger.info(
            message,
            extra={
                "extra_data": {
                    "session_id": target.session_id,
                    "llm_request_id": target.llm_request_id,
                    "ttl_seconds": target.ttl_seconds,
                    "cached_tokens": target.cached_tokens,
                    "refreshes": refreshes,
                    "spent_usd": round(spent / 1e6, 6),
                    **counts,
                }
            },
        )
