"""Estimate whether a session's provider prompt cache is still warm.

The controller never learns about cache expiry directly. It records what the
last model response reported (TTL requested, cache reads/writes, completion
time) and estimates coldness from idle time. A cold cache makes any prefix
change free, which is when cross-turn projection can shrink history
aggressively without paying a cache rewrite.

The observation lives in replica memory and in Redis runtime metadata, whose
TTL is shorter than the coldness threshold of a 1h cache. After a restart, a
replica switch or Redis expiry the durable Intaris timestamp of the last model
response still bounds the idle time.
"""

from __future__ import annotations

import datetime
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from cognis.models.config import ModelInfo

PROMPT_CACHE_METADATA_KEY = "prompt_cache"
TTL_SECONDS = {"5m": 300.0, "1h": 3600.0}
# Without an observation the requested TTL is unknown; only idle time past the
# longest one proves the cache expired.
MAX_TTL_SECONDS = max(TTL_SECONDS.values())
# Wall clocks of different controller replicas may disagree slightly; the
# estimate must only call a cache cold once it has certainly expired.
COLD_SAFETY_MARGIN_SECONDS = 60.0
# The context details call a cache "expiring soon" in the last fifth of its TTL.
EXPIRING_SOON_FRACTION = 0.2
# Anthropic multipliers relative to the base input price, used when the
# model metadata lacks a price. The read default is the conservative one.
DEFAULT_CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = {300.0: 1.25, 3600.0: 2.0}


def prompt_cache_prices(
    model_info: ModelInfo | None, ttl_seconds: float
) -> tuple[float, float, float]:
    """Return the input, cache-read and cache-write price per MTok for explicit caching.

    Metadata carries one cache-write price, the 5-minute one; the 1-hour write
    price follows from the input price.
    """

    input_price = (model_info.input_cost_per_mtok if model_info else None) or 1.0
    read_price = (model_info.cache_read_cost_per_mtok if model_info else None) or (
        input_price * DEFAULT_CACHE_READ_MULTIPLIER
    )
    write_price = input_price * CACHE_WRITE_MULTIPLIER[ttl_seconds]
    configured_write = model_info.cache_write_cost_per_mtok if model_info else None
    if ttl_seconds == 300.0 and configured_write:
        write_price = configured_write
    return input_price, read_price, write_price


@dataclass(frozen=True, slots=True)
class PromptCacheColdness:
    """Why the next request cannot read the previous prompt cache."""

    reason: str
    idle_seconds: float | None


def prompt_cache_observation(
    *,
    provider_id: str | None,
    model: str | None,
    ttl: str | None,
    usage: dict[str, Any] | None,
    completed_at: float | None = None,
) -> dict[str, Any] | None:
    """Build the bounded, content-free record of one cache-relevant response."""

    ttl_seconds = TTL_SECONDS.get(str(ttl or ""))
    if ttl_seconds is None or not isinstance(usage, dict):
        return None
    read = int(usage.get("cache_read_input_tokens") or usage.get("cached_tokens") or 0)
    write = int(usage.get("cache_write_tokens") or usage.get("cache_creation_input_tokens") or 0)
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    return {
        "provider_id": provider_id,
        "model": model,
        "ttl_seconds": ttl_seconds,
        "completed_at": time.time() if completed_at is None else completed_at,
        "cache_read_tokens": read,
        "cache_write_tokens": write,
        "prompt_tokens": prompt,
    }


def prompt_cache_coldness(
    observation: dict[str, Any] | None,
    *,
    last_response_at: float | None = None,
    now: float | None = None,
) -> PromptCacheColdness | None:
    """Return why the cache is known or estimated cold, or ``None`` when it may be warm.

    ``observation`` is the runtime record of the last response seen by any
    replica. ``last_response_at`` is the durable time of the last model
    response in the session history. The observation decides while it
    describes that response; a missing or older one falls back to the
    durable time and the longest TTL. Without either the state is unknown and
    treated as possibly warm: projecting a warm prefix would pay the rewrite
    this estimate exists to avoid.
    """

    window = prompt_cache_window(observation, last_response_at=last_response_at)
    if window is None or window.cold_after is None:
        return None
    now = time.time() if now is None else now
    if now <= window.cold_after:
        return None
    reason = "ttl_expired" if window.source == "observation" else "idle_since_last_response"
    return PromptCacheColdness(reason=reason, idle_seconds=now - window.confirmed_at)


@dataclass(frozen=True, slots=True)
class PromptCacheWindow:
    """When the cache was last confirmed and from when it is certainly cold."""

    # "observation": the runtime record of the last response; TTL is known.
    # "last_model_response": only the durable response time; the longest TTL applies.
    source: str
    confirmed_at: float
    ttl_seconds: float
    # None when the response confirmed no cache entry: nothing can expire.
    cold_after: float | None


def prompt_cache_window(
    observation: dict[str, Any] | None, *, last_response_at: float | None
) -> PromptCacheWindow | None:
    """Return the cache window that ``prompt_cache_coldness`` judges, if any is known."""

    observation = observation if isinstance(observation, dict) else {}
    ttl_seconds = observation.get("ttl_seconds")
    completed_at = observation.get("completed_at")
    if (
        isinstance(ttl_seconds, int | float)
        and isinstance(completed_at, int | float)
        and (
            last_response_at is None
            or last_response_at <= completed_at + COLD_SAFETY_MARGIN_SECONDS
        )
    ):
        # A response that confirmed no cache entry says nothing about what
        # the next request could read.
        cached = bool(observation.get("cache_read_tokens") or observation.get("cache_write_tokens"))
        return PromptCacheWindow(
            source="observation",
            confirmed_at=float(completed_at),
            ttl_seconds=float(ttl_seconds),
            cold_after=(
                float(completed_at) + ttl_seconds + COLD_SAFETY_MARGIN_SECONDS if cached else None
            ),
        )
    if last_response_at is None:
        return None
    return PromptCacheWindow(
        source="last_model_response",
        confirmed_at=last_response_at,
        ttl_seconds=MAX_TTL_SECONDS,
        cold_after=last_response_at + MAX_TTL_SECONDS + COLD_SAFETY_MARGIN_SECONDS,
    )


def prompt_cache_status(
    observation: dict[str, Any] | None,
    *,
    last_response_at: float | None,
    explicit_cache: bool,
    now: float | None = None,
) -> dict[str, Any]:
    """Return the content-free cache state shown in the context details.

    The state comes from the same window as ``prompt_cache_coldness``.
    ``expiring_soon_after`` and ``cold_after`` let a client move between
    states while it counts down, without deriving them itself.
    """

    if not explicit_cache:
        return {"mode": "provider_managed"}
    now = time.time() if now is None else now
    window = prompt_cache_window(observation, last_response_at=last_response_at)
    if window is None:
        return {"mode": "explicit", "state": "unknown", "evaluated_at": now}
    status: dict[str, Any] = {
        "mode": "explicit",
        "source": window.source,
        "ttl_seconds": window.ttl_seconds,
        "confirmed_at": window.confirmed_at,
        "cold_after": window.cold_after,
        "expiring_soon_after": None,
        "evaluated_at": now,
    }
    if window.cold_after is None:
        status["state"] = "not_cached"
        return status
    expiring_soon_after = window.cold_after - EXPIRING_SOON_FRACTION * window.ttl_seconds
    status["expiring_soon_after"] = expiring_soon_after
    if now > window.cold_after:
        status["state"] = "cold"
    elif now > expiring_soon_after:
        status["state"] = "expiring_soon"
    else:
        status["state"] = "warm"
    return status


_MODEL_RESPONSE_EVENT_TYPES = frozenset({"assistant_message", "tool_call"})


def last_model_response_at(history_events: Sequence[Any]) -> float | None:
    """Return the Intaris time of the newest model-response event, if it is known.

    Only the newest such event counts: an older timestamp would overstate the
    idle time. Events appended by this replica carry no Intaris timestamp.
    """

    for event in reversed(history_events):
        if getattr(event, "type", None) not in _MODEL_RESPONSE_EVENT_TYPES:
            continue
        ts = getattr(event, "ts", None)
        if not ts:
            return None
        try:
            recorded_at = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return None
        return recorded_at.timestamp() if recorded_at.tzinfo is not None else None
    return None
