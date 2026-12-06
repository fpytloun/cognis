"""Bounded, coalescing server-side raster tile fetches."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import httpx

from cognis import __version__

logger = logging.getLogger(__name__)
_MAX_TILE = 1024 * 1024
_CACHE_BYTES = 32 * 1024 * 1024
_MAX_INFLIGHT = 64
_FETCH_DEADLINE = 15.0
_tile_request = ContextVar("map_tile_request", default=False)


class _TileLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _tile_request.get()


_tile_log_filter = _TileLogFilter()


@dataclass(frozen=True)
class Tile:
    """A tile fetch result, including a safe HTTP status."""

    status: int
    content: bytes = b""
    content_type: str = ""


@dataclass
class _Fetch:
    task: asyncio.Task[Tile] | None = None
    waiters: int = 0
    started: bool = False


def _freshness(headers: httpx.Headers) -> float | None:
    directives = {
        part.strip().split("=", 1)[0].lower(): part.strip().partition("=")[2].strip('"')
        for part in headers.get("cache-control", "").split(",")
    }
    if "no-store" in directives or "private" in directives:
        return None
    age = 0.0
    try:
        if "max-age" in directives:
            age = float(directives["max-age"])
        elif "expires" in headers:
            age = parsedate_to_datetime(headers["expires"]).timestamp() - time.time()
    except (ValueError, TypeError, OverflowError):
        pass
    return min(30 * 86400, max(7 * 86400, age))


class MapTileService:
    """Own the upstream client, in-flight work, and per-replica tile cache."""

    def __init__(
        self,
        template: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_bytes: int = _CACHE_BYTES,
    ) -> None:
        self.template = template
        # HTTPX otherwise logs full tile URLs, including viewed coordinates.
        for name in (
            "httpx",
            "httpcore.connection",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.connection_pool",
            "httpcore.proxy",
        ):
            logging.getLogger(name).addFilter(_tile_log_filter)
        self._client = httpx.AsyncClient(transport=transport, timeout=10, trust_env=False)
        self._semaphore = asyncio.Semaphore(2)
        self._inflight: dict[tuple[str, int, int, int], _Fetch] = {}
        self._cache: OrderedDict[tuple[str, int, int, int], tuple[Tile, float]] = OrderedDict()
        self._cache_bytes = cache_bytes
        self._size = 0

    async def close(self) -> None:
        """Cancel owned fetches and close the HTTP client."""
        tasks = [fetch.task for fetch in self._inflight.values() if fetch.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._client.aclose()

    async def get(self, z: int, x: int, y: int) -> Tile:
        """Return a cached tile or join one cancellation-independent fetch."""
        key = (self.template, z, x, y)
        cached = self._cache.get(key)
        if cached is not None:
            if cached[1] > time.monotonic():
                self._cache.move_to_end(key)
                return cached[0]
            self._remove(key)
        fetch = self._inflight.get(key)
        if fetch is not None and fetch.task is not None and fetch.task.done():
            del self._inflight[key]
            fetch = None
        if fetch is None:
            if len(self._inflight) >= _MAX_INFLIGHT:
                return Tile(503)
            fetch = _Fetch()
            task = asyncio.create_task(self._bounded_fetch(key, fetch))
            fetch.task = task
            self._inflight[key] = fetch

            def cleanup(done: asyncio.Task[Tile]) -> None:
                if self._inflight.get(key) is fetch:
                    del self._inflight[key]

            task.add_done_callback(cleanup)
        assert fetch.task is not None
        fetch.waiters += 1
        try:
            return await asyncio.shield(fetch.task)
        finally:
            fetch.waiters -= 1
            if not fetch.waiters and not fetch.started and not fetch.task.done():
                if self._inflight.get(key) is fetch:
                    del self._inflight[key]
                fetch.task.cancel()

    def _remove(self, key: tuple[str, int, int, int]) -> None:
        tile, _ = self._cache.pop(key)
        self._size -= 256 + len(tile.content)

    async def _bounded_fetch(self, key: tuple[str, int, int, int], fetch: _Fetch) -> Tile:
        try:
            async with asyncio.timeout(_FETCH_DEADLINE):
                return await self._fetch_and_store(key, fetch)
        except TimeoutError:
            logger.info("map tile fetch status=timeout z=%s", key[1])
            return Tile(504)

    async def _fetch_and_store(self, key: tuple[str, int, int, int], fetch: _Fetch) -> Tile:
        _tile_request.set(True)
        template, z, x, y = key
        tile = Tile(502)
        ttl: float | None = 30
        status: int | str = "error"
        try:
            async with self._semaphore:
                fetch.started = True
                # Construct a request directly: the client must not add its cookie jar
                # or implicit headers, even if an upstream response sets a cookie.
                request = httpx.Request(
                    "GET",
                    template.format(z=z, x=x, y=y),
                    headers={
                        "User-Agent": f"Cognis/{__version__} (+https://github.com/fpytloun/cognis)",
                        "Accept": "image/png",
                    },
                )
                response = await self._client.send(request, stream=True)
                try:
                    status = response.status_code
                    if status == 404:
                        tile, ttl = Tile(404), 3600
                    elif (
                        status == 200
                        and response.headers.get("content-type", "").split(";")[0].strip().lower()
                        == "image/png"
                    ):
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            content.extend(chunk)
                            if len(content) > _MAX_TILE:
                                break
                        else:
                            tile = Tile(200, bytes(content), "image/png")
                            ttl = _freshness(response.headers)
                    if _freshness(response.headers) is None:
                        ttl = None
                finally:
                    await response.aclose()
        except httpx.TimeoutException:
            status = "timeout"
            tile = Tile(504)
        except httpx.HTTPError:
            status = "transport_error"
        logger.info("map tile fetch status=%s z=%s", status, z)
        if ttl is not None and tile.status in (200, 404):
            size = 256 + len(tile.content)
            if size <= self._cache_bytes:
                while self._cache and self._size + size > self._cache_bytes:
                    self._remove(next(iter(self._cache)))
                self._cache[key] = (tile, time.monotonic() + ttl)
                self._size += size
        return tile
