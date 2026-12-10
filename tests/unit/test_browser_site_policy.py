from __future__ import annotations

import asyncio
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.tools.executor.browser.manager import BrowserManager, BrowserSession
from cognis.tools.executor.browser.site_policy import (
    SiteBinding,
    SiteGuard,
    SitePacingError,
    SitePolicy,
    parse_site_pacing,
)

# 2026-03-04 10:00:00 UTC, far from midnight in any European time zone.
_START = 1_772_618_400.0


class _Clock:
    def __init__(self) -> None:
        self.wall = _START
        self.mono = 1_000.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.advance(seconds)


def _guard(tmp_path: Path, clock: _Clock, **overrides: Any) -> SiteGuard:
    policies = parse_site_pacing({"sites": {"archive.example.org": overrides}})
    return SiteGuard(
        policies,
        state_dir=tmp_path,
        clock=clock.time,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


def _nobody_active(_session_id: str, _site: str) -> bool:
    return False


async def _act(guard: SiteGuard, url: str, session_id: str = "s1") -> float:
    return await guard.before_action(url=url, session_id=session_id, holder_active=_nobody_active)


def test_parse_site_pacing_applies_defaults_and_overrides() -> None:
    policies = parse_site_pacing(
        {
            "defaults": {"min_action_interval_seconds": 12},
            "sites": {
                "https://www.Archive.example.org/viewer": {"daily_image_mb": 40},
                "other.example.net": None,
            },
        }
    )

    assert set(policies) == {"archive.example.org", "other.example.net"}
    assert policies["archive.example.org"].min_action_interval_seconds == 12
    assert policies["archive.example.org"].daily_image_mb == 40
    assert policies["other.example.net"].daily_image_mb == SitePolicy().daily_image_mb
    assert parse_site_pacing({"sites": ["a.example.org"]})["a.example.org"] == SitePolicy()


@pytest.mark.parametrize(
    "config",
    [
        {"sites": {"a.example.org": {"min_interval": 3}}},
        {"sites": {"a.example.org": {"daily_page_loads": -1}}},
        {"sites": {"a.example.org": {"overload_patterns": ["("]}}},
        {"site": ["a.example.org"]},
    ],
)
def test_parse_site_pacing_rejects_invalid_settings(config: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="site_pacing"):
        parse_site_pacing(config)


def test_match_covers_subdomains_but_not_lookalike_hosts(tmp_path: Path) -> None:
    guard = _guard(tmp_path, _Clock())

    assert guard.match("https://archive.example.org/a") == "archive.example.org"
    assert guard.match("https://img.archive.example.org/tile?x=1") == "archive.example.org"
    assert guard.match("https://evil-archive.example.org/") is None
    assert guard.match("https://archive.example.org.evil.test/") is None
    assert guard.match("https://example.com/") is None


@pytest.mark.asyncio
async def test_actions_on_a_paced_site_keep_the_minimum_interval(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock, min_action_interval_seconds=8)

    assert await _act(guard, "https://archive.example.org/page/1") == 0
    clock.advance(3)
    waited = await _act(guard, "https://archive.example.org/page/2")
    assert waited == pytest.approx(5)
    assert clock.slept == [pytest.approx(5)]
    assert await _act(guard, "https://example.com/") == 0


@pytest.mark.asyncio
async def test_a_wait_longer_than_allowed_is_returned_instead_of_slept(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock, min_action_interval_seconds=60, max_wait_seconds=30)

    await _act(guard, "https://archive.example.org/")
    with pytest.raises(SitePacingError) as raised:
        await _act(guard, "https://archive.example.org/")

    assert raised.value.code == "site_paced"
    assert raised.value.retry_after_seconds == pytest.approx(60)
    assert clock.slept == []


@pytest.mark.asyncio
async def test_only_one_session_works_on_a_site_at_a_time(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock, min_action_interval_seconds=0)
    active = {"s1"}

    def holder_active(session_id: str, site: str) -> bool:
        assert site == "archive.example.org"
        return session_id in active

    await guard.before_action(
        url="https://archive.example.org/", session_id="s1", holder_active=holder_active
    )
    with pytest.raises(SitePacingError) as raised:
        await guard.before_action(
            url="https://archive.example.org/", session_id="s2", holder_active=holder_active
        )
    assert raised.value.code == "site_busy"

    active.clear()
    await guard.before_action(
        url="https://archive.example.org/", session_id="s2", holder_active=holder_active
    )


@pytest.mark.asyncio
async def test_rate_limit_response_pauses_the_site_for_retry_after(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock, min_action_interval_seconds=0)

    guard.observe_response(
        url="https://img.archive.example.org/tile/3",
        status=429,
        headers={"retry-after": "120"},
        resource_type="image",
        main_frame_document=False,
    )
    with pytest.raises(SitePacingError) as raised:
        await _act(guard, "https://archive.example.org/")
    assert raised.value.code == "site_backoff_active"
    assert raised.value.retry_after_seconds == pytest.approx(120)

    clock.advance(121)
    await _act(guard, "https://archive.example.org/")


@pytest.mark.asyncio
async def test_forbidden_image_blocks_the_site_but_a_challenge_does_not(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock, min_action_interval_seconds=0, block_cooldown_minutes=1440)

    guard.observe_response(
        url="https://archive.example.org/",
        status=403,
        headers={"cf-mitigated": "challenge"},
        resource_type="document",
        main_frame_document=True,
    )
    await _act(guard, "https://archive.example.org/")

    guard.observe_response(
        url="https://archive.example.org/iip/tile.jpg",
        status=403,
        headers={},
        resource_type="image",
        main_frame_document=False,
    )
    with pytest.raises(SitePacingError) as raised:
        await _act(guard, "https://archive.example.org/")
    assert raised.value.retry_after_seconds == pytest.approx(24 * 3600)


def test_overload_notice_starts_a_cooldown(tmp_path: Path) -> None:
    guard = _guard(tmp_path, _Clock(), overload_cooldown_minutes=360)

    assert guard.observe_text("https://archive.example.org/", "Vyhledávání matrik") is None
    notice = guard.observe_text(
        "https://archive.example.org/",
        "Badatelna je zpomalená z důvodu automatizovaného hromadného stahování digitalizátů.",
    )

    assert notice is not None
    assert notice.code == "site_backoff_active"
    assert notice.retry_after_seconds == pytest.approx(6 * 3600)
    assert "stahov" not in str(notice)
    assert "stahov" not in (tmp_path / "site-state.json").read_text(encoding="utf-8")
    assert guard.observe_text("https://example.com/", "too many requests") is None


@pytest.mark.asyncio
async def test_daily_page_load_budget_resets_the_next_day(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock, min_action_interval_seconds=0, daily_page_loads=2)
    for _ in range(2):
        guard.observe_response(
            url="https://archive.example.org/",
            status=200,
            headers={},
            resource_type="document",
            main_frame_document=True,
        )

    with pytest.raises(SitePacingError) as raised:
        await _act(guard, "https://archive.example.org/")
    assert raised.value.code == "site_daily_limit_reached"

    clock.advance(24 * 3600)
    await _act(guard, "https://archive.example.org/")


class _FakeContext:
    """Collects the route the guard installs, as Playwright would call it."""

    def __init__(self) -> None:
        self.handler: Any = None

    async def route(self, _pattern: Any, handler: Any) -> None:
        self.handler = handler

    async def send(self, request: Any) -> _FakeRoute:
        route = _FakeRoute()
        await self.handler(route, request)
        return route


async def _routed(
    guard: SiteGuard,
    *,
    session_id: str = "s1",
    cache_partition: str | None = "profile-a",
    holder_active: Any = _nobody_active,
) -> _FakeContext:
    context = _FakeContext()
    await guard.install(context, SiteBinding(session_id, cache_partition, holder_active))
    return context


def _image(url: str) -> SimpleNamespace:
    return SimpleNamespace(url=url, resource_type="image", method="GET")


def _navigation(url: str) -> SimpleNamespace:
    return SimpleNamespace(
        url=url, resource_type="document", method="GET", frame=SimpleNamespace(parent_frame=None)
    )


@pytest.mark.asyncio
async def test_loaded_image_bytes_slow_the_next_action(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(
        tmp_path,
        clock,
        min_action_interval_seconds=0,
        image_burst_mb=1,
        image_mb_per_minute=1,
        image_cache=False,
    )
    context = await _routed(guard)
    request = _image("https://archive.example.org/scan/1.jpg")
    assert (await context.send(request)).outcome == "fallback"

    body = b"x" * (3 * 1024 * 1024)
    await guard.settle_response(_FakeResponse(request, body))

    # 1 MB burst minus a 3 MB scan leaves 2 MB of debt at 1 MB per minute.
    with pytest.raises(SitePacingError) as raised:
        await _act(guard, "https://archive.example.org/next")
    assert raised.value.code == "site_paced"
    assert raised.value.retry_after_seconds == pytest.approx(120, rel=0.05)
    assert guard.status("https://archive.example.org/")["image_mb_today"] == 3.0

    clock.advance(120)
    assert await _act(guard, "https://archive.example.org/next") == 0


@pytest.mark.asyncio
async def test_parallel_image_requests_stop_at_the_daily_budget(tmp_path: Path) -> None:
    # 0.1 MB is room for two tiles at the initial 50 kB estimate, not a third.
    guard = _guard(tmp_path, _Clock(), daily_image_mb=0.1, image_cache=False)
    context = await _routed(guard)

    outcomes = [
        (await context.send(_image(f"https://archive.example.org/tile/{n}.jpg"))).outcome
        for n in range(3)
    ]

    assert outcomes == ["fallback", "fallback", "abort"]


@pytest.mark.asyncio
async def test_cached_image_is_served_without_reaching_the_site(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock)
    context = await _routed(guard)
    url = "https://archive.example.org/iip?FIF=scan.tif&JTL=2,5"
    first_request = _image(url)
    first_route = await context.send(first_request)
    await guard.settle_response(_FakeResponse(first_request, b"\xff\xd8jpeg-bytes"))

    second_request = _image(url)
    second_route = await context.send(second_request)

    assert first_route.outcome == "fallback"
    assert second_route.outcome == "fulfill"
    assert second_route.fulfilled == {
        "status": 200,
        "headers": {"content-type": "image/jpeg"},
        "body": b"\xff\xd8jpeg-bytes",
    }
    await guard.settle_response(_FakeResponse(second_request, b"\xff\xd8jpeg-bytes"))
    assert guard.status(url)["image_mb_today"] == pytest.approx(0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("other_partition", "headers", "expected"),
    [
        ("profile-b", {}, "fallback"),
        (None, {}, "fallback"),
        ("profile-a", {"cache-control": "no-store"}, "fallback"),
        ("profile-a", {"cache-control": "private, max-age=600"}, "fallback"),
        ("profile-a", {"vary": "Cookie"}, "fallback"),
        ("profile-a", {"cache-control": "public, max-age=600"}, "fulfill"),
        ("profile-a", {"vary": "Accept-Encoding"}, "fulfill"),
    ],
)
async def test_cached_images_stay_within_their_profile_and_http_rules(
    tmp_path: Path, other_partition: str | None, headers: dict[str, str], expected: str
) -> None:
    guard = _guard(tmp_path, _Clock())
    url = "https://archive.example.org/private/scan.jpg"
    first = _image(url)
    await (await _routed(guard, cache_partition="profile-a")).send(first)
    await guard.settle_response(_FakeResponse(first, b"scan", headers=headers))

    later = await _routed(guard, session_id="s2", cache_partition=other_partition)

    assert (await later.send(_image(url))).outcome == expected


@pytest.mark.asyncio
async def test_cached_image_expires_with_the_origin_max_age(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock)
    context = await _routed(guard)
    url = "https://archive.example.org/scan.jpg"
    first = _image(url)
    await context.send(first)
    await guard.settle_response(
        _FakeResponse(first, b"scan", headers={"cache-control": "max-age=60"})
    )

    clock.advance(59)
    assert (await context.send(_image(url))).outcome == "fulfill"
    clock.advance(2)
    assert (await context.send(_image(url))).outcome == "fallback"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "fresh_for"),
    [
        ({"cache-control": "max-age=120", "age": "60"}, 60),
        ({"cache-control": "max-age=60", "age": "60"}, None),
        # Served 30 s ago according to Date, without an Age header.
        ({"cache-control": "max-age=120", "date": formatdate(_START - 30, usegmt=True)}, 90),
        # Date < Expires < now: already expired when it arrives.
        (
            {
                "date": formatdate(_START - 120, usegmt=True),
                "expires": formatdate(_START - 60, usegmt=True),
            },
            None,
        ),
        (
            {
                "date": formatdate(_START, usegmt=True),
                "expires": formatdate(_START + 60, usegmt=True),
            },
            60,
        ),
        (
            {
                "date": formatdate(_START, usegmt=True),
                "expires": formatdate(_START - 1, usegmt=True),
            },
            None,
        ),
        ({"expires": "0"}, None),
    ],
)
async def test_cached_image_keeps_only_its_remaining_freshness(
    tmp_path: Path, headers: dict[str, str], fresh_for: int | None
) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock)
    context = await _routed(guard)
    url = "https://archive.example.org/scan.jpg"
    first = _image(url)
    await context.send(first)
    await guard.settle_response(_FakeResponse(first, b"scan", headers=headers))

    if fresh_for is None:
        assert (await context.send(_image(url))).outcome == "fallback"
        return
    clock.advance(fresh_for - 1)
    assert (await context.send(_image(url))).outcome == "fulfill"
    clock.advance(2)
    assert (await context.send(_image(url))).outcome == "fallback"


@pytest.mark.asyncio
async def test_a_waiting_action_does_not_take_a_site_claimed_while_it_waited(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    claimed: dict[str, Any] = {}

    async def sleep_while_another_session_navigates(seconds: float) -> None:
        await clock.sleep(seconds)
        claimed["route"] = await other.send(_navigation("https://archive.example.org/"))

    guard = SiteGuard(
        parse_site_pacing({"sites": {"archive.example.org": {"min_action_interval_seconds": 8}}}),
        state_dir=tmp_path,
        clock=clock.time,
        monotonic=clock.monotonic,
        sleep=sleep_while_another_session_navigates,
    )
    other = await _routed(guard, session_id="s2")
    await _act(guard, "https://archive.example.org/", session_id="s1")
    guard.release("s1")

    with pytest.raises(SitePacingError) as raised:
        await _act(guard, "https://archive.example.org/", session_id="s3")

    assert claimed["route"].outcome == "fallback"
    assert raised.value.code == "site_busy"


@pytest.mark.asyncio
async def test_site_route_is_installed_once_and_retried_after_a_failure(tmp_path: Path) -> None:
    class _Context:
        def __init__(self) -> None:
            self.installs = 0
            self.fail_next = True

        async def route(self, _pattern: Any, _handler: Any) -> None:
            self.installs += 1
            await asyncio.sleep(0)
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("route registration failed")

    manager = BrowserManager(
        profile_base_dir=str(tmp_path / "profiles"),
        site_pacing={"sites": ["archive.example.org"]},
    )
    context = _Context()
    session = BrowserSession(session_id="s1", context=context, page=SimpleNamespace(url=""))
    url = "https://archive.example.org/register"

    await manager.ensure_site_route(session, "https://example.com/")
    assert context.installs == 0

    results = await asyncio.gather(
        manager.ensure_site_route(session, url),
        manager.ensure_site_route(session, url),
        return_exceptions=True,
    )
    assert [type(result) for result in results] == [RuntimeError, RuntimeError]
    assert context.installs == 1

    await manager.ensure_site_route(session, url)
    await manager.ensure_site_route(session, url)
    assert context.installs == 2


@pytest.mark.asyncio
async def test_downloading_images_keep_their_daily_budget_reservation(tmp_path: Path) -> None:
    guard = _guard(tmp_path, _Clock(), daily_image_mb=0.1, image_cache=False)
    context = await _routed(guard)
    first = _image("https://archive.example.org/tile/1.jpg")
    await context.send(first)
    await context.send(_image("https://archive.example.org/tile/2.jpg"))

    body_ready = asyncio.Event()
    download = asyncio.create_task(
        guard.settle_response(_FakeResponse(first, b"x" * 50_000, body_ready=body_ready))
    )
    await asyncio.sleep(0)
    third = await context.send(_image("https://archive.example.org/tile/3.jpg"))
    body_ready.set()
    await download

    assert third.outcome == "abort"


@pytest.mark.asyncio
async def test_a_loading_navigation_keeps_the_site_for_its_session(tmp_path: Path) -> None:
    guard = _guard(tmp_path, _Clock(), min_action_interval_seconds=0)
    first = await _routed(guard, session_id="s1")
    second = await _routed(guard, session_id="s2")
    loading = _navigation("https://archive.example.org/slow")

    assert (await first.send(loading)).outcome == "fallback"
    assert (await second.send(_navigation("https://archive.example.org/"))).outcome == "abort"
    refusal = guard.take_refusal("s2")
    assert refusal is not None and refusal.code == "site_busy"

    guard.forget_request(loading)
    assert (await second.send(_navigation("https://archive.example.org/"))).outcome == "fallback"


@pytest.mark.asyncio
async def test_navigation_into_a_busy_or_paused_site_is_stopped(tmp_path: Path) -> None:
    guard = _guard(tmp_path, _Clock(), min_action_interval_seconds=0)
    await _act(guard, "https://archive.example.org/", session_id="holder")

    other = await _routed(guard, session_id="s2", holder_active=lambda sid, _site: sid == "holder")
    route = await other.send(_navigation("https://archive.example.org/register/7"))

    assert route.outcome == "abort"
    refusal = guard.take_refusal("s2")
    assert refusal is not None and refusal.code == "site_busy"
    assert guard.take_refusal("s2") is None

    guard.observe_response(
        url="https://archive.example.org/",
        status=429,
        headers={},
        resource_type="document",
        main_frame_document=True,
    )
    holder = await _routed(guard, session_id="holder")
    assert (await holder.send(_navigation("https://archive.example.org/"))).outcome == "abort"
    paused = guard.take_refusal("holder")
    assert paused is not None and paused.code == "site_backoff_active"


@pytest.mark.asyncio
async def test_cooldown_and_counters_survive_a_restart(tmp_path: Path) -> None:
    clock = _Clock()
    guard = _guard(tmp_path, clock)
    guard.observe_response(
        url="https://archive.example.org/",
        status=503,
        headers={},
        resource_type="document",
        main_frame_document=True,
    )
    guard.flush()

    restarted = _guard(tmp_path, clock)
    with pytest.raises(SitePacingError) as raised:
        await _act(restarted, "https://archive.example.org/")
    assert raised.value.code == "site_backoff_active"
    assert raised.value.retry_after_seconds == pytest.approx(30 * 60)


class _FakeRoute:
    def __init__(self) -> None:
        self.outcome: str | None = None
        self.fulfilled: dict[str, Any] | None = None

    async def fallback(self) -> None:
        self.outcome = "fallback"

    async def abort(self, _error_code: str) -> None:
        self.outcome = "abort"

    async def fulfill(self, **kwargs: Any) -> None:
        self.outcome = "fulfill"
        self.fulfilled = kwargs


class _FakeResponse:
    def __init__(
        self,
        request: Any,
        body: bytes,
        *,
        headers: dict[str, str] | None = None,
        body_ready: asyncio.Event | None = None,
    ) -> None:
        self.request = request
        self.url = request.url
        self.status = 200
        self.headers = {
            "content-type": "image/jpeg",
            "content-length": str(len(body)),
            **{key.lower(): value for key, value in (headers or {}).items()},
        }
        self._body_ready = body_ready
        self._body = body

    async def body(self) -> bytes:
        if self._body_ready is not None:
            await self._body_ready.wait()
        return self._body
