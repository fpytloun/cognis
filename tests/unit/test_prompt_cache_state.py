"""Cold provider prompt-cache estimates and the cross-turn projection they enable."""

from __future__ import annotations

import time

import pytest

from cognis.core.prompt_cache_state import (
    prompt_cache_coldness,
    prompt_cache_observation,
    prompt_cache_status,
)

WARM_USAGE = {"prompt_tokens": 300_000, "cache_read_input_tokens": 290_000, "cache_write_tokens": 9}


@pytest.mark.parametrize(
    ("ttl", "idle_seconds", "expected"),
    [
        ("5m", 290, None),
        # Completion time trails the cache refresh, but replica clocks may
        # disagree: only a full minute past the TTL counts as expired.
        ("5m", 330, None),
        ("5m", 361, "ttl_expired"),
        ("1h", 3000, None),
        ("1h", 3661, "ttl_expired"),
    ],
)
def test_idle_time_beyond_ttl_and_margin_marks_the_cache_cold(
    ttl: str, idle_seconds: float, expected: str | None
) -> None:
    observation = prompt_cache_observation(
        provider_id="anthropic",
        model="claude-opus-5-5",
        ttl=ttl,
        usage=WARM_USAGE,
        completed_at=1_000.0,
    )

    coldness = prompt_cache_coldness(observation, now=1_000.0 + idle_seconds)

    assert (coldness.reason if coldness else None) == expected


def test_a_response_without_cache_activity_never_marks_the_cache_cold() -> None:
    observation = prompt_cache_observation(
        provider_id="gateway",
        model="claude-opus-5-5",
        ttl="1h",
        usage={"prompt_tokens": 120_000, "cache_read_input_tokens": 0},
        completed_at=time.time() - 10 * 3600,
    )

    assert prompt_cache_coldness(observation) is None


@pytest.mark.parametrize("observation", [None, {}, {"ttl_seconds": 300}])
def test_unknown_cache_state_is_never_called_cold(observation: dict | None) -> None:
    assert prompt_cache_coldness(observation, now=10**10) is None


@pytest.mark.parametrize(
    ("observed_ttl", "observed_at", "idle_seconds", "expected"),
    [
        # No runtime observation: only idle past the longest TTL is proof.
        (None, None, 3_000, None),
        (None, None, 3_661, "idle_since_last_response"),
        # A 5m observation of an older response says nothing about the newer
        # one, which may have used the 1h TTL.
        ("5m", -1_000.0, 600, None),
        # An observation of the newest response keeps its own TTL.
        ("5m", 0.0, 600, "ttl_expired"),
    ],
)
def test_the_durable_response_time_bounds_idle_without_a_current_observation(
    observed_ttl: str | None, observed_at: float | None, idle_seconds: float, expected: str | None
) -> None:
    last_response_at = 50_000.0
    observation = (
        prompt_cache_observation(
            provider_id="anthropic",
            model="claude-opus-5-5",
            ttl=observed_ttl,
            usage=WARM_USAGE,
            completed_at=last_response_at + observed_at,
        )
        if observed_ttl is not None and observed_at is not None
        else None
    )

    coldness = prompt_cache_coldness(
        observation, last_response_at=last_response_at, now=last_response_at + idle_seconds
    )

    assert (coldness.reason if coldness else None) == expected


@pytest.mark.parametrize(
    ("ttl", "idle_seconds", "expected"),
    [
        ("5m", 100, "warm"),
        # The last fifth of the TTL before the cache is certainly cold.
        ("5m", 301, "expiring_soon"),
        ("5m", 361, "cold"),
        ("1h", 2_900, "warm"),
        ("1h", 3_000, "expiring_soon"),
        ("1h", 3_661, "cold"),
    ],
)
def test_cache_status_follows_the_coldness_rule(
    ttl: str, idle_seconds: float, expected: str
) -> None:
    observation = prompt_cache_observation(
        provider_id="anthropic",
        model="claude-opus-5-5",
        ttl=ttl,
        usage=WARM_USAGE,
        completed_at=1_000.0,
    )
    now = 1_000.0 + idle_seconds

    status = prompt_cache_status(observation, last_response_at=None, explicit_cache=True, now=now)

    ttl_seconds = {"5m": 300, "1h": 3_600}[ttl]
    assert status["state"] == expected
    assert status["ttl_seconds"] == ttl_seconds
    assert status["confirmed_at"] == 1_000.0
    assert status["cold_after"] == 1_000.0 + ttl_seconds + 60
    # The state shown is the one the projection policy acts on.
    assert (status["state"] == "cold") == (prompt_cache_coldness(observation, now=now) is not None)


def test_cache_status_falls_back_to_the_last_model_response() -> None:
    status = prompt_cache_status(
        None, last_response_at=5_000.0, explicit_cache=True, now=5_000.0 + 3_661
    )

    assert status["source"] == "last_model_response"
    assert status["ttl_seconds"] == 3_600
    assert status["state"] == "cold"


def test_implicit_cache_providers_report_a_provider_managed_cache() -> None:
    assert prompt_cache_status(None, last_response_at=1.0, explicit_cache=False) == {
        "mode": "provider_managed"
    }


def test_requests_without_an_anthropic_ttl_are_not_observed() -> None:
    assert (
        prompt_cache_observation(provider_id="codex", model="gpt", ttl=None, usage=WARM_USAGE)
        is None
    )
