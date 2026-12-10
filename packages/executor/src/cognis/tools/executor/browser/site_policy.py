"""Per-site pacing, backoff and image cache for the executor browser.

Digital archive viewers tolerate one researcher reading at a human pace, but
they block or slow down for everyone when a client requests many scans in a
short time. Sites listed in the executor's ``browser.site_pacing`` setting get:

- a minimum interval between browser actions and one active session per site
  across all agents (the gate in :meth:`SiteGuard.before_action`);
- a byte budget for images, enforced on the network by holding image requests
  (a token bucket) and a soft daily cap: no new request starts once the cap is
  reached, but a file already downloading is not cut off;
- a cooldown after HTTP 403, 429 or 503 responses and after a page shows an
  overload notice;
- a local cache of images already loaded, so viewing a scan again does not
  reach the archive.

Cooldowns and daily counters persist in the executor's data directory, so a
restart does not reset them. Sites that are not listed are not affected.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import math
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cognis.logging import get_logger

logger = get_logger(__name__)

_MB = 1024 * 1024
# A held image request gives up after this long; the viewer shows a gap
# instead of the browser hanging on a request the budget cannot admit.
_MAX_IMAGE_HOLD_SECONDS = 300.0
_INITIAL_IMAGE_ESTIMATE_BYTES = 50_000
_COUNTER_FLUSH_SECONDS = 10.0
_IMAGE_CACHE_TTL = timedelta(days=30)

DEFAULT_OVERLOAD_PATTERNS: tuple[str, ...] = (
    r"hromadn\w*\s+stahov",
    r"automati\w*(?:\s+\w+)?\s+stahov",
    r"too many requests",
    r"unusual traffic",
    r"temporarily\s+(?:been\s+)?blocked",
    r"dočasně\s+zablokov",
)


class SitePacingError(Exception):
    """A browser action on a paced site must not run now."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        site: str,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.site = site
        self.retry_after_seconds = retry_after_seconds

    def as_dict(self) -> dict[str, Any]:
        """Return the structured form used in tool results."""
        payload: dict[str, Any] = {"code": self.code, "site": self.site, "message": str(self)}
        if self.retry_after_seconds is not None:
            payload["retry_after_seconds"] = math.ceil(self.retry_after_seconds)
        return payload


@dataclass(frozen=True)
class SitePolicy:
    """Limits for one paced site. Defaults target one human researcher."""

    min_action_interval_seconds: float = 8.0
    max_wait_seconds: float = 30.0
    image_mb_per_minute: float = 2.0
    image_burst_mb: float = 6.0
    daily_image_mb: float = 150.0
    daily_page_loads: int = 300
    block_cooldown_minutes: float = 1440.0
    rate_limit_cooldown_minutes: float = 30.0
    overload_cooldown_minutes: float = 360.0
    image_cache: bool = True
    image_cache_mb: float = 500.0
    overload_patterns: tuple[str, ...] = DEFAULT_OVERLOAD_PATTERNS

    def with_overrides(self, overrides: Mapping[str, Any], *, where: str) -> SitePolicy:
        """Return a copy with validated overrides applied."""
        known = {item.name: item for item in fields(self)}
        values: dict[str, Any] = {}
        for key, raw in overrides.items():
            if key not in known:
                raise ValueError(f"Unknown browser site_pacing setting {where}.{key}")
            current = getattr(self, key)
            if key == "overload_patterns":
                if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
                    raise ValueError(f"browser site_pacing {where}.{key} must be a list of strings")
                for pattern in raw:
                    try:
                        re.compile(pattern)
                    except re.error as exc:
                        raise ValueError(
                            f"browser site_pacing {where}.{key} has an invalid pattern: {exc}"
                        ) from exc
                values[key] = tuple(raw)
            elif isinstance(current, bool):
                if not isinstance(raw, bool):
                    raise ValueError(f"browser site_pacing {where}.{key} must be true or false")
                values[key] = raw
            else:
                if isinstance(raw, bool) or not isinstance(raw, int | float) or raw < 0:
                    raise ValueError(
                        f"browser site_pacing {where}.{key} must be a non-negative number"
                    )
                values[key] = type(current)(raw)
        return SitePolicy(**{**{name: getattr(self, name) for name in known}, **values})


def parse_site_pacing(config: Any) -> dict[str, SitePolicy]:
    """Parse ``browser.site_pacing`` into a policy per site host."""
    if config is None:
        return {}
    if not isinstance(config, Mapping):
        raise ValueError("browser site_pacing must be an object")
    unknown = set(config) - {"defaults", "sites"}
    if unknown:
        raise ValueError(f"Unknown browser site_pacing keys: {', '.join(sorted(unknown))}")
    defaults_raw = config.get("defaults") or {}
    if not isinstance(defaults_raw, Mapping):
        raise ValueError("browser site_pacing.defaults must be an object")
    defaults = SitePolicy().with_overrides(defaults_raw, where="defaults")
    sites_raw = config.get("sites") or {}
    if isinstance(sites_raw, list):
        sites_raw = {str(item): {} for item in sites_raw}
    if not isinstance(sites_raw, Mapping):
        raise ValueError("browser site_pacing.sites must be an object or a list of hosts")
    policies: dict[str, SitePolicy] = {}
    for raw_host, overrides in sites_raw.items():
        host = normalize_site_host(str(raw_host))
        if not host:
            raise ValueError(f"browser site_pacing.sites has an invalid host: {raw_host!r}")
        if overrides is None:
            overrides = {}
        if not isinstance(overrides, Mapping):
            raise ValueError(f"browser site_pacing.sites.{host} must be an object")
        policies[host] = defaults.with_overrides(overrides, where=f"sites.{host}")
    return policies


def normalize_site_host(value: str) -> str:
    """Return a bare lowercase host for a configured site or URL."""
    text = value.strip().lower()
    if "://" in text:
        text = urlsplit(text).hostname or ""
    text = text.split("/", 1)[0].split(":", 1)[0].strip(".")
    return text.removeprefix("www.")


@dataclass(frozen=True)
class SiteBinding:
    """The browser session whose context a site route serves.

    ``cache_partition`` is the persistent profile the images may be cached
    for; ``None`` (ephemeral contexts) disables the cache. Cached images are
    never shared between profiles, so one profile's signed-in content cannot
    reach another.
    """

    session_id: str
    cache_partition: str | None
    holder_active: Callable[[str, str], bool]


@dataclass
class _ImageCacheEntry:
    content_type: str
    body: bytes


@dataclass
class _PendingRequest:
    request: Any
    site: str
    reservation: float
    cache_partition: str | None


@dataclass
class _SiteState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_action_at: float | None = None
    lease_session_id: str | None = None
    cooldown_until: float | None = None
    cooldown_reason: str | None = None
    day: str = ""
    image_bytes: int = 0
    page_loads: int = 0
    bucket_bytes: float | None = None
    bucket_at: float = 0.0
    inflight_bytes: float = 0.0
    image_estimate_bytes: float = _INITIAL_IMAGE_ESTIMATE_BYTES


class SiteGuard:
    """Own pacing state for paced sites on one executor."""

    def __init__(
        self,
        policies: Mapping[str, SitePolicy],
        *,
        state_dir: Path,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.policies = dict(policies)
        self._state_dir = state_dir
        self._state_path = state_dir / "site-state.json"
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._states: dict[str, _SiteState] = {}
        # Keyed by id(): the entries hold the request object, so the id stays
        # unique while the request is tracked.
        self._pending: dict[int, _PendingRequest] = {}
        self._cache_served: dict[int, Any] = {}
        self._cache_sizes: dict[Path, int] = {}
        self._refusals: dict[str, SitePacingError] = {}
        # Admitted main-frame navigations that have not answered or failed yet.
        self._navigations: dict[int, tuple[Any, str]] = {}
        self._counters_flushed_at = 0.0
        self._host_pattern = (
            re.compile(
                r"^https?://(?:[^/@]*@)?(?:[^/:]*\.)?(?:"
                + "|".join(re.escape(host) for host in sorted(self.policies, key=len, reverse=True))
                + r")(?::\d+)?(?:/|$)",
                re.IGNORECASE,
            )
            if self.policies
            else None
        )
        self._load_state()

    @property
    def enabled(self) -> bool:
        """Return whether any site is paced."""
        return bool(self.policies)

    def match(self, url: str) -> str | None:
        """Return the configured site that ``url`` belongs to, if any."""
        if not self.policies:
            return None
        host = (urlsplit(url).hostname or "").lower().strip(".")
        if not host:
            return None
        best: str | None = None
        for site in self.policies:
            if (host == site or host.endswith("." + site)) and (
                best is None or len(site) > len(best)
            ):
                best = site
        return best

    async def before_action(
        self,
        *,
        url: str,
        session_id: str,
        holder_active: Callable[[str, str], bool],
    ) -> float:
        """Wait for the site's pace, or raise when the action must not run now.

        Returns the seconds waited. ``holder_active(session_id, site)`` reports
        whether another session still works on the site.
        """
        site = self.match(url)
        if site is None:
            return 0.0
        policy = self.policies[site]
        state = self._state(site)
        async with state.lock:
            self._check_admission(site, state, policy, session_id, holder_active)
            now = self._monotonic()
            wait = 0.0
            if state.last_action_at is not None:
                wait = state.last_action_at + policy.min_action_interval_seconds - now
            wait = max(wait, self._image_debt_seconds(state, policy, now))
            if wait > policy.max_wait_seconds:
                raise SitePacingError(
                    "site_paced",
                    f"{site} is paced to a human reading speed; try again later.",
                    site=site,
                    retry_after_seconds=wait,
                )
            if wait > 0:
                await self._sleep(wait)
                # Route admission does not take this lock, so the site may have
                # been paused or taken by another session while this one waited.
                self._check_admission(site, state, policy, session_id, holder_active)
            state.last_action_at = self._monotonic()
            state.lease_session_id = session_id
            return max(wait, 0.0)

    def _check_admission(
        self,
        site: str,
        state: _SiteState,
        policy: SitePolicy,
        session_id: str,
        holder_active: Callable[[str, str], bool],
    ) -> None:
        self._raise_if_blocked(site, state, policy)
        holder = state.lease_session_id
        if holder and holder != session_id and self._holder_busy(holder, site, holder_active):
            raise SitePacingError(
                "site_busy",
                f"Another browser session is already working on {site}. Only one "
                "session per site is allowed; wait for it to finish or close it.",
                site=site,
            )

    def blocked(self, url: str) -> SitePacingError | None:
        """Return the reason the site of ``url`` is unavailable, if it is."""
        site = self.match(url)
        if site is None:
            return None
        try:
            self._raise_if_blocked(site, self._state(site), self.policies[site])
        except SitePacingError as exc:
            return exc
        return None

    def release(self, session_id: str) -> None:
        """Drop the site leases a closed session held."""
        self._refusals.pop(session_id, None)
        for state in self._states.values():
            if state.lease_session_id == session_id:
                state.lease_session_id = None

    def take_refusal(self, session_id: str) -> SitePacingError | None:
        """Return and clear the last navigation the route refused for a session."""
        return self._refusals.pop(session_id, None)

    def finish_navigation(self, request: Any) -> None:
        """Forget an admitted navigation once it answered or failed."""
        entry = self._navigations.get(id(request))
        if entry is not None and entry[0] is request:
            del self._navigations[id(request)]

    def _holder_busy(
        self, holder: str, site: str, holder_active: Callable[[str, str], bool]
    ) -> bool:
        if any(session_id == holder for _request, session_id in self._navigations.values()):
            return True
        return holder_active(holder, site)

    def observe_response(
        self,
        *,
        url: str,
        status: int,
        headers: Mapping[str, str],
        resource_type: str,
        main_frame_document: bool,
    ) -> None:
        """Count page loads and start a cooldown on refusal responses."""
        site = self.match(url)
        if site is None:
            return
        policy = self.policies[site]
        state = self._state(site)
        challenge = str(headers.get("cf-mitigated") or "").lower() == "challenge"
        if main_frame_document and status < 400:
            state.page_loads += 1
            self._flush_counters()
        if challenge:
            return
        if status in (429, 503):
            retry_after = _retry_after_seconds(headers.get("retry-after"), self._clock())
            self._start_cooldown(
                site,
                state,
                seconds=(
                    retry_after
                    if retry_after is not None
                    else policy.rate_limit_cooldown_minutes * 60
                ),
                reason=f"HTTP {status} from {site}",
            )
        elif status == 403 and resource_type in ("document", "image"):
            self._start_cooldown(
                site,
                state,
                seconds=policy.block_cooldown_minutes * 60,
                reason=f"HTTP 403 for a {resource_type} from {site}",
            )

    def observe_text(self, url: str, text: str) -> SitePacingError | None:
        """Start a cooldown when page text shows an overload notice."""
        site = self.match(url)
        if site is None or not text:
            return None
        policy = self.policies[site]
        for index, pattern in enumerate(policy.overload_patterns):
            if re.search(pattern, text, flags=re.IGNORECASE) is None:
                continue
            state = self._state(site)
            # The reason names the pattern, never the matched page text.
            self._start_cooldown(
                site,
                state,
                seconds=policy.overload_cooldown_minutes * 60,
                reason=f"an overload notice on {site} (pattern {index + 1})",
            )
            return self.blocked(url)
        return None

    def status(self, url: str) -> dict[str, Any] | None:
        """Return the remaining budget for the site of ``url``."""
        site = self.match(url)
        if site is None:
            return None
        policy = self.policies[site]
        state = self._state(site)
        return {
            "site": site,
            "image_mb_today": round(state.image_bytes / _MB, 1),
            "daily_image_mb": policy.daily_image_mb,
            "page_loads_today": state.page_loads,
            "daily_page_loads": policy.daily_page_loads,
            "min_action_interval_seconds": policy.min_action_interval_seconds,
        }

    async def install(self, context: Any, binding: SiteBinding) -> None:
        """Route requests to paced sites through admission, budget and cache."""
        if self._host_pattern is None:
            return
        await context.route(self._host_pattern, functools.partial(self._route_request, binding))

    async def _route_request(self, binding: SiteBinding, route: Any, request: Any) -> None:
        url = str(request.url)
        site = self.match(url)
        resource_type = request.resource_type
        if site is None or resource_type not in _ROUTED_RESOURCE_TYPES:
            await route.fallback()
            return
        if resource_type == "document":
            if _is_main_frame(request):
                refusal = self._admit_navigation(site, binding)
                if refusal is not None:
                    self._refusals[binding.session_id] = refusal
                    await route.abort("blockedbyclient")
                    return
                self._navigations[id(request)] = (request, binding.session_id)
            await route.fallback()
            return
        policy = self.policies[site]
        state = self._state(site)
        cache_partition = binding.cache_partition if policy.image_cache else None
        if cache_partition is not None and resource_type == "image" and request.method == "GET":
            cached = await self._cache_get(cache_partition, site, url)
            if cached is not None:
                self._cache_served[id(request)] = request
                await route.fulfill(
                    status=200,
                    headers={"content-type": cached.content_type},
                    body=cached.body,
                )
                return
        reservation = state.image_estimate_bytes
        if not await self._reserve_image(site, state, policy, reservation):
            await route.abort("blockedbyclient")
            return
        self._pending[id(request)] = _PendingRequest(request, site, reservation, cache_partition)
        await route.fallback()

    def _admit_navigation(self, site: str, binding: SiteBinding) -> SitePacingError | None:
        state = self._state(site)
        try:
            self._raise_if_blocked(site, state, self.policies[site])
        except SitePacingError as exc:
            return exc
        holder = state.lease_session_id
        if (
            holder
            and holder != binding.session_id
            and self._holder_busy(holder, site, binding.holder_active)
        ):
            return SitePacingError(
                "site_busy",
                f"Another browser session is already working on {site}; the navigation "
                "was stopped. Wait for that session to finish or close it.",
                site=site,
            )
        state.lease_session_id = binding.session_id
        return None

    async def settle_response(self, response: Any) -> None:
        """Charge a loaded image to its site and store it in the cache."""
        request = response.request
        if self._cache_served.pop(id(request), None) is request:
            return
        pending = self._take_pending(request)
        if pending is None:
            return
        policy = self.policies[pending.site]
        headers = response.headers
        content_type = str(headers.get("content-type") or "").lower()
        body: bytes | None = None
        with contextlib.suppress(Exception):
            body = await response.body()
        # The reservation stays in flight until the body has arrived, so slow
        # downloads cannot free the same budget twice.
        state = self._state(pending.site)
        state.inflight_bytes = max(state.inflight_bytes - pending.reservation, 0.0)
        self._refill(state, policy, self._monotonic())
        assert state.bucket_bytes is not None
        if request.resource_type != "image" and not content_type.startswith("image/"):
            # Script and API traffic is admitted through the bucket but only
            # image data counts against the image budget.
            state.bucket_bytes += pending.reservation
            return
        size = len(body) if body is not None else _content_length(headers)
        state.bucket_bytes += pending.reservation - size
        state.image_bytes += size
        if size > 0:
            state.image_estimate_bytes = 0.8 * state.image_estimate_bytes + 0.2 * size
        self._flush_counters()
        if (
            pending.cache_partition is not None
            and request.resource_type == "image"
            and body
            and response.status == 200
            and request.method == "GET"
            and content_type.startswith("image/")
            and (lifetime := _cache_lifetime_seconds(headers, now=self._clock())) is not None
        ):
            await self._cache_put(
                pending.cache_partition,
                pending.site,
                policy,
                str(response.url),
                content_type,
                body,
                lifetime,
            )

    def forget_request(self, request: Any) -> None:
        """Refund the reservation of a routed request that failed."""
        self.finish_navigation(request)
        if self._cache_served.get(id(request)) is request:
            del self._cache_served[id(request)]
        pending = self._take_pending(request)
        if pending is None:
            return
        state = self._state(pending.site)
        state.inflight_bytes = max(state.inflight_bytes - pending.reservation, 0.0)
        if state.bucket_bytes is not None:
            state.bucket_bytes += pending.reservation

    def flush(self) -> None:
        """Persist counters now."""
        self._write_state()

    # -- internals -------------------------------------------------------

    def _take_pending(self, request: Any) -> _PendingRequest | None:
        entry = self._pending.get(id(request))
        if entry is None or entry.request is not request:
            return None
        del self._pending[id(request)]
        return entry

    def _state(self, site: str) -> _SiteState:
        state = self._states.get(site)
        if state is None:
            state = _SiteState()
            self._states[site] = state
        today = self._today()
        if state.day != today:
            state.day = today
            state.image_bytes = 0
            state.page_loads = 0
        return state

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock()).astimezone().date().isoformat()

    def _raise_if_blocked(self, site: str, state: _SiteState, policy: SitePolicy) -> None:
        now = self._clock()
        if state.cooldown_until is not None and now < state.cooldown_until:
            raise SitePacingError(
                "site_backoff_active",
                f"Browsing {site} is paused until "
                f"{datetime.fromtimestamp(state.cooldown_until, UTC).isoformat(timespec='minutes')}"
                f" after {state.cooldown_reason}. Do not retry earlier or through another "
                "session.",
                site=site,
                retry_after_seconds=state.cooldown_until - now,
            )
        exhausted = None
        if state.image_bytes >= policy.daily_image_mb * _MB:
            exhausted = f"its daily image budget of {policy.daily_image_mb:g} MB"
        elif state.page_loads >= policy.daily_page_loads:
            exhausted = f"its daily budget of {policy.daily_page_loads} page loads"
        if exhausted:
            local_now = datetime.fromtimestamp(now).astimezone()
            midnight = (local_now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            raise SitePacingError(
                "site_daily_limit_reached",
                f"{site} has used {exhausted}. Continue tomorrow.",
                site=site,
                retry_after_seconds=(midnight - local_now).total_seconds(),
            )

    def _start_cooldown(self, site: str, state: _SiteState, *, seconds: float, reason: str) -> None:
        until = self._clock() + max(seconds, 0.0)
        if state.cooldown_until is not None and state.cooldown_until >= until:
            return
        state.cooldown_until = until
        state.cooldown_reason = reason
        logger.warning(
            "browser: site cooldown",
            extra={"extra_data": {"site": site, "seconds": round(seconds), "reason": reason}},
        )
        self._write_state()

    def _refill(self, state: _SiteState, policy: SitePolicy, now: float) -> None:
        capacity = policy.image_burst_mb * _MB
        if state.bucket_bytes is None:
            state.bucket_bytes = capacity
            state.bucket_at = now
            return
        rate = policy.image_mb_per_minute * _MB / 60.0
        state.bucket_bytes = min(capacity, state.bucket_bytes + (now - state.bucket_at) * rate)
        state.bucket_at = now

    def _image_debt_seconds(self, state: _SiteState, policy: SitePolicy, now: float) -> float:
        self._refill(state, policy, now)
        assert state.bucket_bytes is not None
        if state.bucket_bytes >= 0:
            return 0.0
        rate = policy.image_mb_per_minute * _MB / 60.0
        return math.inf if rate <= 0 else -state.bucket_bytes / rate

    async def _reserve_image(
        self, site: str, state: _SiteState, policy: SitePolicy, amount: float
    ) -> bool:
        """Admit one request, holding it until the bucket allows; False refuses it.

        Every check and the reservation happen without an await in between, so
        requests released together after a wait cannot overrun the budgets.
        """
        started = self._monotonic()
        while True:
            if (
                self.blocked(f"https://{site}/") is not None
                or state.image_bytes + state.inflight_bytes + amount > policy.daily_image_mb * _MB
            ):
                return False
            now = self._monotonic()
            self._refill(state, policy, now)
            assert state.bucket_bytes is not None
            if state.bucket_bytes > 0:
                state.bucket_bytes -= amount
                state.inflight_bytes += amount
                return True
            wait = self._image_debt_seconds(state, policy, now)
            if now - started + wait > _MAX_IMAGE_HOLD_SECONDS:
                return False
            await self._sleep(min(max(wait, 0.05), 5.0))

    def _cache_dir(self, partition: str, site: str) -> Path:
        partition_key = hashlib.sha256(partition.encode("utf-8")).hexdigest()[:16]
        return self._state_dir / "image-cache" / partition_key / site

    async def _cache_get(self, partition: str, site: str, url: str) -> _ImageCacheEntry | None:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        directory = self._cache_dir(partition, site)
        return await asyncio.to_thread(_read_cache_entry, directory, key, self._clock())

    async def _cache_put(
        self,
        partition: str,
        site: str,
        policy: SitePolicy,
        url: str,
        content_type: str,
        body: bytes,
        lifetime_seconds: float,
    ) -> None:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        directory = self._cache_dir(partition, site)
        limit = int(policy.image_cache_mb * _MB)
        if len(body) > limit:
            return
        self._cache_sizes[directory] = await asyncio.to_thread(
            _write_cache_entry,
            directory,
            key,
            content_type,
            body,
            self._clock() + lifetime_seconds,
            limit,
            self._cache_sizes.get(directory),
        )

    def _flush_counters(self) -> None:
        now = self._monotonic()
        if now - self._counters_flushed_at >= _COUNTER_FLUSH_SECONDS:
            self._write_state()

    def _load_state(self) -> None:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            logger.warning("browser: unreadable site pacing state ignored", exc_info=True)
            return
        if not isinstance(raw, dict):
            return
        for site, item in raw.items():
            if site not in self.policies or not isinstance(item, dict):
                continue
            state = _SiteState()
            cooldown_until = item.get("cooldown_until")
            if isinstance(cooldown_until, int | float):
                state.cooldown_until = float(cooldown_until)
                state.cooldown_reason = str(item.get("cooldown_reason") or "an earlier refusal")
            state.day = str(item.get("day") or "")
            state.image_bytes = int(item.get("image_bytes") or 0)
            state.page_loads = int(item.get("page_loads") or 0)
            self._states[site] = state

    def _write_state(self) -> None:
        self._counters_flushed_at = self._monotonic()
        payload = {
            site: {
                "cooldown_until": state.cooldown_until,
                "cooldown_reason": state.cooldown_reason,
                "day": state.day,
                "image_bytes": state.image_bytes,
                "page_loads": state.page_loads,
            }
            for site, state in self._states.items()
        }
        self._state_dir.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temporary, self._state_path)


_ROUTED_RESOURCE_TYPES = frozenset({"document", "image", "fetch", "xhr"})


def _is_main_frame(request: Any) -> bool:
    try:
        frame = request.frame
    except Exception:
        # Service-worker requests have no frame.
        return False
    return getattr(frame, "parent_frame", None) is None


def _cache_lifetime_seconds(headers: Mapping[str, str], *, now: float) -> float | None:
    """Return how long a response may be reused, or None when it must not be.

    The remaining freshness follows the response (max-age minus Age, or
    Expires minus Date). Scans are immutable, so a response without any
    freshness information is kept for the cache's maximum age. Responses that
    are private to a user, vary by request headers other than encoding, set
    cookies, forbid reuse or are already stale are never kept.
    """
    directives: dict[str, str] = {}
    for item in str(headers.get("cache-control") or "").split(","):
        name, _, value = item.strip().lower().partition("=")
        if name:
            directives[name] = value.strip('"')
    if {"no-store", "no-cache", "private"} & directives.keys():
        return None
    varies = {item.strip().lower() for item in str(headers.get("vary") or "").split(",")}
    if varies - {"", "accept-encoding"}:
        return None
    if "set-cookie" in headers:
        return None
    maximum = _IMAGE_CACHE_TTL.total_seconds()
    lifetime: float | None = None
    for name in ("s-maxage", "max-age"):
        if name in directives:
            try:
                lifetime = float(directives[name])
            except ValueError:
                return None
            break
    served = _http_date(headers.get("date"))
    if lifetime is None and headers.get("expires"):
        expires = _http_date(headers.get("expires"))
        if expires is None:
            # An invalid Expires means "already expired" (RFC 9111, 5.3).
            return None
        lifetime = expires - (served if served is not None else now)
    if lifetime is None:
        return maximum
    try:
        age_header = float(headers.get("age") or 0)
    except ValueError:
        return None
    # Corrected initial age (RFC 9111, 4.2.3): the larger of the Age header
    # and the time elapsed since the response's Date.
    apparent_age = now - served if served is not None else 0.0
    remaining = lifetime - max(age_header, apparent_age, 0.0)
    return min(remaining, maximum) if remaining > 0 else None


def _http_date(value: str | None) -> float | None:
    if not value:
        return None
    with contextlib.suppress(TypeError, ValueError, IndexError):
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return when.timestamp()
    return None


def _retry_after_seconds(value: str | None, now: float) -> float | None:
    if not value:
        return None
    text = value.strip()
    if text.isdigit():
        return float(text)
    with contextlib.suppress(TypeError, ValueError, IndexError):
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(when.timestamp() - now, 0.0)
    return None


def _content_length(headers: Mapping[str, str]) -> int:
    with contextlib.suppress(TypeError, ValueError):
        return max(int(headers.get("content-length") or 0), 0)
    return 0


def _read_cache_entry(directory: Path, key: str, now: float) -> _ImageCacheEntry | None:
    meta_path = directory / f"{key}.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if now >= float(meta["expires_at"]):
            return None
        body = (directory / f"{key}.bin").read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if len(body) != int(meta.get("size") or -1):
        return None
    return _ImageCacheEntry(content_type=str(meta.get("content_type") or ""), body=body)


def _write_cache_entry(
    directory: Path,
    key: str,
    content_type: str,
    body: bytes,
    expires_at: float,
    limit: int,
    known_total: int | None,
) -> int:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    total = known_total if known_total is not None else _cache_size(directory)
    body_path = directory / f"{key}.bin"
    with contextlib.suppress(FileNotFoundError):
        total -= body_path.stat().st_size
    if total + len(body) > limit:
        total = _evict_oldest(directory, target=max(limit - len(body), 0))
    _write_private(directory / f"{key}.tmp", body)
    os.replace(directory / f"{key}.tmp", body_path)
    meta = {"content_type": content_type, "size": len(body), "expires_at": expires_at}
    _write_private(directory / f"{key}.json", json.dumps(meta).encode("utf-8"))
    return total + len(body)


def _write_private(path: Path, content: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(content)


def _cache_size(directory: Path) -> int:
    return sum(path.stat().st_size for path in directory.glob("*.bin"))


def _evict_oldest(directory: Path, *, target: int) -> int:
    entries = sorted(directory.glob("*.bin"), key=lambda path: path.stat().st_mtime)
    total = sum(path.stat().st_size for path in entries)
    for path in entries:
        if total <= target:
            break
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
        total -= size
    return total
