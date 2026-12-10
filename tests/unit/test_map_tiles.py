from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from cognis.api.app import _configure_read_rate_limiters
from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import deliverables
from cognis.core import deliverable_links
from cognis.core.deliverable_links import _sign_share_token
from cognis.providers.map_tiles import MapTileService
from cognis.store.deliverable_storage import store_deliverable_payload
from cognis.store.queries import create_deliverable
from tests.unit.test_task_continuation_tools import _seed_managed_rich_deliverable

pytest_plugins = ("tests.unit.test_task_continuation_tools",)

TEMPLATE = "https://tiles.test/{z}/{x}/{y}.png"


@pytest.mark.asyncio
async def test_public_share_tile_limits_are_separate_from_document_reads() -> None:
    app = FastAPI()
    _configure_read_rate_limiters(app)
    app.add_middleware(AuthenticationMiddleware)

    @app.get("/api/v1/deliverables/share/{token}/map-tiles/{z}/{x}/{y}.png")
    async def tile(token: str, z: int, x: int, y: int) -> dict:
        return {"ok": True}

    @app.get("/api/v1/deliverables/share/{token}/data")
    async def data(token: str) -> dict:
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/api/v1/deliverables/share/token1/map-tiles/0/0/0.png"
        for _ in range(600):
            assert (await client.get(url)).status_code == 200
        assert (await client.get("/api/v1/deliverables/share/token1/data")).status_code == 200
        assert (await client.get(url)).status_code == 429
        url2 = "/api/v1/deliverables/share/token2/map-tiles/0/0/0.png"
        # The token-limited attempt also consumed the per-IP bucket.
        for _ in range(599):
            assert (await client.get(url2)).status_code == 200
        assert (await client.get(url2)).status_code == 429
        assert (await client.get("/api/v1/deliverables/share/token2/data")).status_code == 200


@pytest.mark.asyncio
async def test_disconnect_cancels_only_its_queued_waiter(monkeypatch) -> None:
    calls: list[str] = []
    ready, release = asyncio.Event(), asyncio.Event()
    entered = {2: asyncio.Event(), 3: asyncio.Event(), 4: asyncio.Event()}
    counts = {2: 0, 3: 0}

    async def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 2:
            ready.set()
        await release.wait()
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    class ObservedService(MapTileService):
        async def get(self, z: int, x: int, y: int):
            if y in counts:
                counts[y] += 1
                entered[4 if y == 3 and counts[y] == 2 else y].set()
            return await super().get(z, x, y)

    service = ObservedService(TEMPLATE, transport=httpx.MockTransport(upstream))
    row = SimpleNamespace(format="rich", rich_payload={"blocks": [{"type": "map"}]})

    async def public(request, deliverable_id):
        return row

    monkeypatch.setattr(deliverables, "_public_deliverable", public)
    monkeypatch.setattr(
        deliverables,
        "verify_deliverable_share_token",
        lambda store, token: ("doc", int(time.time()) + 60),
    )
    app = FastAPI()
    app.state.map_tiles = service
    app.state.artifact_store = object()
    app.include_router(deliverables.router)
    app.add_middleware(AuthenticationMiddleware)

    async def disconnected_request(y: int, disconnect: asyncio.Event) -> None:
        path = f"/api/v1/deliverables/share/token/map-tiles/2/0/{y}.png"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
        }
        first = True

        async def receive():
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        await app(scope, receive, send)

    blockers = [asyncio.create_task(service.get(2, 0, y)) for y in range(2)]
    abandoned_signal, coalesced_signal = asyncio.Event(), asyncio.Event()
    abandoned = coalesced = connected = None
    try:
        await asyncio.wait_for(ready.wait(), 2)
        abandoned = asyncio.create_task(disconnected_request(2, abandoned_signal))
        coalesced = asyncio.create_task(disconnected_request(3, coalesced_signal))
        await asyncio.wait_for(asyncio.gather(entered[2].wait(), entered[3].wait()), 2)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            connected = asyncio.create_task(
                client.get("/api/v1/deliverables/share/token/map-tiles/2/0/3.png")
            )
            await asyncio.wait_for(entered[4].wait(), 2)
            abandoned_signal.set()
            coalesced_signal.set()
            await asyncio.wait_for(asyncio.gather(abandoned, coalesced), 2)
            release.set()
            response = await asyncio.wait_for(connected, 2)
            assert response.status_code == 200 and response.content == b"png"
            await asyncio.gather(*blockers)
        assert "/2/0/2.png" not in calls
        assert calls.count("/2/0/3.png") == 1
    finally:
        release.set()
        for task in (abandoned, coalesced, connected, *blockers):
            if task is not None and not task.done():
                task.cancel()
        await service.close()


@pytest.mark.asyncio
async def test_cache_headers_coalescing_and_cancelled_waiter() -> None:
    calls: list[httpx.Request] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        started.set()
        await release.wait()
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    try:
        first = asyncio.create_task(service.get(2, 1, 1))
        await started.wait()
        second = asyncio.create_task(service.get(2, 1, 1))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert (await second).content == b"png"
        assert (await service.get(2, 1, 1)).content == b"png"
        assert len(calls) == 1
        assert calls[0].headers["user-agent"].startswith("Cognis/")
        assert calls[0].headers["accept"] == "image/png"
        assert not (
            {"cookie", "referer", "authorization", "accept-language", "x-forwarded-for"}
            & calls[0].headers.keys()
        )
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_concurrency_and_reject_large_or_non_png(caplog: pytest.LogCaptureFixture) -> None:
    active = maximum = 0
    ready, release = asyncio.Event(), asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 2:
            ready.set()
        await release.wait()
        active -= 1
        if request.url.path.endswith("/0.png"):
            return httpx.Response(
                200, content=b"x" * (1024 * 1024 + 1), headers={"content-type": "image/png"}
            )
        return httpx.Response(200, content=b"bad", headers={"content-type": "text/html"})

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    caplog.set_level(logging.INFO, logger="httpx")
    try:
        tasks = [asyncio.create_task(service.get(2, 0, y)) for y in range(3)]
        await ready.wait()
        release.set()
        results = await asyncio.gather(*tasks)
        assert maximum == 2
        assert [tile.status for tile in results] == [502, 502, 502]
        assert "tiles.test" not in caplog.text
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_overflow_and_abandoned_queued_fetch() -> None:
    calls: list[str] = []
    ready, release = asyncio.Event(), asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 2:
            ready.set()
        await release.wait()
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    tasks = [asyncio.create_task(service.get(7, 0, y)) for y in range(64)]
    try:
        await ready.wait()
        assert (await service.get(7, 0, 64)).status == 503
        assert len(calls) == 2
        tasks[2].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[2]
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert "/7/0/2.png" not in calls
        assert (await service.get(7, 0, 2)).status == 200
        assert "/7/0/2.png" in calls
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_queued_coalesced_fetch_retains_remaining_waiter() -> None:
    calls: list[str] = []
    ready, release = asyncio.Event(), asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 2:
            ready.set()
        await release.wait()
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    try:
        blockers = [asyncio.create_task(service.get(2, 0, y)) for y in range(2)]
        await ready.wait()
        first = asyncio.create_task(service.get(2, 0, 2))
        second = asyncio.create_task(service.get(2, 0, 2))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert (await second).content == b"png"
        await asyncio.gather(*blockers)
        assert calls.count("/2/0/2.png") == 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_total_deadline_includes_queue_and_does_not_cache_failure(monkeypatch) -> None:
    monkeypatch.setattr("cognis.providers.map_tiles._FETCH_DEADLINE", 0.02)
    calls: list[str] = []
    ready, release = asyncio.Event(), asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Keep the occupied slots until the queued deadline has expired,
            # irrespective of which timeout the event loop delivers first.
            await release.wait()
            raise
        return httpx.Response(200)

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    try:
        blockers = [asyncio.create_task(service.get(2, 0, y)) for y in range(2)]
        await ready.wait()
        assert (await service.get(2, 0, 2)).status == 504
        assert "/2/0/2.png" not in calls
        release.set()
        assert [tile.status for tile in await asyncio.gather(*blockers)] == [504, 504]
        assert (await service.get(2, 0, 2)).status == 504
        assert "/2/0/2.png" in calls
    finally:
        release.set()
        await service.close()


@pytest.mark.asyncio
async def test_real_authorization_and_share_expiry(task_continuation_db, monkeypatch) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    async with task_continuation_db() as session:
        row = await create_deliverable(
            session,
            deliverable_id="dlv_map_test",
            conversation_id="conv-controller",
            content="Map",
            format="rich",
            rich={"blocks": [{"type": "markdown", "content": "Map"}]},
            artifact_store=task_continuation_db.artifact_store,
        )
        stored = await store_deliverable_payload(
            task_continuation_db.artifact_store,
            deliverable_id=row.deliverable_id,
            content="Map",
            format="rich",
            outputs={},
            rich_payload={
                "pages": [{"blocks": [{"type": "section", "blocks": [{"type": "map"}]}]}]
            },
            owner_email="owner@example.com",
        )
        row.rich_size, row.rich_hash = stored.rich.size, stored.rich.hash
        await session.commit()

    service = MapTileService(
        TEMPLATE,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, content=b"tile", headers={"content-type": "image/png"}
            )
        ),
    )
    app = FastAPI()
    app.state.session_factory = task_continuation_db
    app.state.artifact_store = task_continuation_db.artifact_store
    app.state.map_tiles = service
    app.include_router(deliverables.router)
    identity = SimpleNamespace(email="other@example.com")
    monkeypatch.setattr(deliverables, "require_current_user", lambda request: identity)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            data = await client.get("/api/v1/deliverables/dlv_map_test/data")
            tile = await client.get("/api/v1/deliverables/dlv_map_test/map-tiles/0/0/0.png")
            assert data.status_code == tile.status_code == 404
            identity.email = "owner@example.com"
            tile = await client.get("/api/v1/deliverables/dlv_map_test/map-tiles/0/0/0.png")
            assert (
                tile.status_code == 200
                and tile.headers["cache-control"] == "private, max-age=86400"
            )
            secret = task_continuation_db.artifact_store._config.signing_secret
        public_app = FastAPI()
        public_app.state.session_factory = task_continuation_db
        public_app.state.artifact_store = task_continuation_db.artifact_store
        public_app.state.map_tiles = service
        public_app.include_router(deliverables.router)
        public_app.add_middleware(AuthenticationMiddleware)
        token = _sign_share_token(secret, "dlv_map_test", int(time.time()) + 20)
        expired = _sign_share_token(secret, "dlv_map_test", int(time.time()) - 10)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public_app), base_url="http://test"
        ) as client:
            shared = await client.get(f"/api/v1/deliverables/share/{token}/map-tiles/0/0/0.png")
            assert shared.status_code == 200 and shared.content == b"tile"
            assert 0 <= int(shared.headers["cache-control"].split("=")[1]) <= 20
            assert (
                await client.get(f"/api/v1/deliverables/share/{expired}/map-tiles/0/0/0.png")
            ).status_code == 404
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_no_store_lru_negative_cache_and_refetch(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    now = [100.0]
    monkeypatch.setattr("cognis.providers.map_tiles.time.monotonic", lambda: now[0])

    def upstream(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("/0.png"):
            return httpx.Response(500)
        return httpx.Response(
            200,
            content=b"abc",
            headers={
                "content-type": "image/png",
                "cache-control": "no-store" if path.endswith("/1.png") else "max-age=300",
            },
        )

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream), cache_bytes=259)
    try:
        assert (await service.get(2, 0, 0)).status == 502
        assert (await service.get(2, 0, 0)).status == 502
        now[0] += 31
        assert (await service.get(2, 0, 0)).status == 502
        assert calls.count("/2/0/0.png") == 3
        await service.get(2, 0, 1)
        await service.get(2, 0, 1)
        assert calls.count("/2/0/1.png") == 2
        await service.get(2, 0, 2)
        await service.get(2, 0, 3)
        await service.get(2, 0, 2)
        assert calls.count("/2/0/2.png") == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_share_expires_during_tile_fetch(task_continuation_db, monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(deliverable_links, "time", SimpleNamespace(time=lambda: now[0]))
    secret = task_continuation_db.artifact_store._config.signing_secret
    token = _sign_share_token(secret, "dlv_map_test", 1001)

    async def public(request, deliverable_id):
        return SimpleNamespace(format="rich", rich_payload={"blocks": [{"type": "map"}]})

    async def upstream(request: httpx.Request) -> httpx.Response:
        now[0] = 1002
        return httpx.Response(200, content=b"tile", headers={"content-type": "image/png"})

    monkeypatch.setattr(deliverables, "_public_deliverable", public)
    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    app = FastAPI()
    app.state.artifact_store = task_continuation_db.artifact_store
    app.state.map_tiles = service
    app.include_router(deliverables.router)
    app.add_middleware(AuthenticationMiddleware)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/api/v1/deliverables/share/{token}/map-tiles/0/0/0.png")
            assert response.status_code == 404
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_routes_and_anonymous_share_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"tile", headers={"content-type": "image/png"})

    service = MapTileService(TEMPLATE, transport=httpx.MockTransport(upstream))
    row = SimpleNamespace(
        format="rich",
        rich_payload={"pages": [{"blocks": [{"type": "section", "blocks": [{"type": "map"}]}]}]},
    )
    seen: list[str | None] = []

    async def authorized(request, deliverable_id, *, accessor_conversation_id=None):
        seen.append(accessor_conversation_id)
        return row

    async def public(request, deliverable_id):
        return row

    monkeypatch.setattr(deliverables, "_authorized_deliverable", authorized)
    monkeypatch.setattr(deliverables, "_public_deliverable", public)
    monkeypatch.setattr(
        deliverables,
        "verify_deliverable_share_token",
        lambda store, token: ("doc", int(time.time()) + 20),
    )

    async def shared(request, token):
        return row

    async def data(request, shared_row):
        return JSONResponse({"blocks": {}})

    # A link reader without a Cognis login evaluates the map's points like its tiles.
    monkeypatch.setattr(deliverables, "_shared_deliverable", shared)
    monkeypatch.setattr(deliverables, "_data_response", data)
    app = FastAPI()
    app.state.map_tiles = service
    app.state.artifact_store = object()
    app.include_router(deliverables.router)
    app.add_middleware(AuthenticationMiddleware)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            share = await client.get(
                "/api/v1/deliverables/share/valid/map-tiles/2/1/1.png",
                headers={
                    "Cookie": "secret=1",
                    "Referer": "https://private.test",
                    "Authorization": "Bearer secret",
                },
            )
            assert share.status_code == 200 and share.content == b"tile"
            assert 0 <= int(share.headers["cache-control"].split("=")[1]) <= 20
            assert share.headers["x-content-type-options"] == "nosniff"
            points = await client.get("/api/v1/deliverables/share/valid/data")
            assert points.status_code == 200, points.text
            assert (
                await client.get("/api/v1/deliverables/share/valid/map-tiles/2/4/1.png")
            ).status_code == 404
            row.rich_payload = {"blocks": [{"type": "markdown"}]}
            assert (
                await client.get("/api/v1/deliverables/share/valid/map-tiles/2/1/1.png")
            ).status_code == 404
            service.template = ""
            disabled = await client.get("/api/v1/deliverables/share/valid/map-tiles/2/1/1.png")
            assert disabled.status_code == 404
            assert "map_tiles_disabled" in disabled.text
        assert len(requests) == 1
        assert "cookie" not in requests[0].headers and "authorization" not in requests[0].headers
    finally:
        await service.close()
