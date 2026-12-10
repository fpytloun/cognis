"""Real-browser checks for challenge waiting and per-site image pacing."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright

from cognis.models.tool import ExecutorHandle
from cognis.tools.executor.browser.handlers import handle_browser_open
from cognis.tools.executor.browser.manager import BROWSER_MANAGER_KEY, BrowserManager
from cognis.tools.registry import ToolExecutionContext

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

_VIEWER = b"""<!doctype html><title>Viewer</title>
<img src="/img/1.png"><img src="/img/2.png"><img src="/img/3.png">"""

_CHALLENGE = b"""<!doctype html><title>Just a moment...</title>
<script>setTimeout(() => location.replace('/passed'), 800);</script>"""


class _Site:
    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def do_GET(self) -> None:
                site.hits[self.path] += 1
                if self.path.startswith("/img/"):
                    self._send(200, "image/png", _PNG)
                elif self.path == "/cacheable.png":
                    self._send(200, "image/png", _PNG, {"Cache-Control": "max-age=3600"})
                elif self.path == "/cacheable":
                    self._send(200, "text/html", b'<!doctype html><img src="/cacheable.png">')
                elif self.path == "/viewer":
                    self._send(200, "text/html", _VIEWER)
                elif self.path == "/challenge":
                    self._send(403, "text/html", _CHALLENGE, {"cf-mitigated": "challenge"})
                elif self.path == "/passed":
                    self._send(200, "text/html", b"<!doctype html><title>Passed</title>ok")
                else:
                    self._send(404, "text/plain", b"missing")

            def _send(
                self,
                status: int,
                content_type: str,
                body: bytes,
                headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

        return Handler


@pytest.fixture
def site() -> Iterator[_Site]:
    served = _Site()
    thread = threading.Thread(target=served.server.serve_forever, daemon=True)
    thread.start()
    try:
        yield served
    finally:
        served.server.shutdown()
        served.server.server_close()


@pytest_asyncio.fixture
async def chromium_available() -> AsyncIterator[None]:
    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    yield


def _manager(tmp_path: Path, site_pacing: dict[str, object] | None = None) -> BrowserManager:
    return BrowserManager(
        runtime="playwright",
        channel=None,
        profile_base_dir=str(tmp_path / "profiles"),
        profile_mode_default="ephemeral",
        stealth_enabled=False,
        auto_consent="off",
        network_idle_after_dom_seconds=1,
        site_pacing=site_pacing,
    )


def _context(manager: BrowserManager) -> ToolExecutionContext:
    return ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="exec-1", executor_type="in_process"),
        runtime_metadata={
            BROWSER_MANAGER_KEY: manager,
            "runtime_access": {
                "session_id": "scope-1",
                "conversation_id": "conversation-1",
                "user_email": "user@example.com",
                "agent_id": "agent-1",
            },
        },
        execution_scope_id="scope-1",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("chromium_available")
async def test_open_waits_for_a_challenge_page_to_clear(tmp_path: Path, site: _Site) -> None:
    manager = _manager(tmp_path)
    try:
        result = await handle_browser_open(
            {"session_id": "s1", "url": f"{site.base}/challenge", "profile_mode": "ephemeral"},
            _context(manager),
        )
    finally:
        await manager.cleanup()

    payload = json.loads(result.output)
    assert payload["challenge"]["state"] == "passed"
    assert payload["title"] == "Passed"


def _open_arguments(session_id: str, url: str) -> dict[str, str]:
    return {
        "session_id": session_id,
        "url": url,
        "profile_mode": "persistent_local",
        "profile_id": "archive-site",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("chromium_available")
async def test_paced_site_serves_viewed_images_from_the_profile_cache(
    tmp_path: Path, site: _Site
) -> None:
    manager = _manager(tmp_path, {"sites": {"127.0.0.1": {"min_action_interval_seconds": 0}}})
    context = _context(manager)
    try:
        first = await handle_browser_open(_open_arguments("s1", f"{site.base}/viewer"), context)
        await manager.close_session("s1")
        second = await handle_browser_open(_open_arguments("s2", f"{site.base}/viewer"), context)
    finally:
        await manager.cleanup()

    assert first.is_error is False, first.output
    assert second.is_error is False, second.output
    # The images are sent without cache headers, so Chrome's own cache would
    # not reuse them across sessions; only the site cache does.
    assert [site.hits[f"/img/{n}.png"] for n in (1, 2, 3)] == [1, 1, 1]
    assert site.hits["/viewer"] == 2
    assert json.loads(second.output)["site_pacing"]["page_loads_today"] == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("chromium_available")
@pytest.mark.parametrize(("paced_host", "image_requests"), [("localhost", 1), ("127.0.0.1", 2)])
async def test_sessions_on_unlisted_sites_keep_the_http_cache(
    tmp_path: Path, site: _Site, paced_host: str, image_requests: int
) -> None:
    manager = _manager(tmp_path, {"sites": {paced_host: {"min_action_interval_seconds": 0}}})
    context = _context(manager)
    arguments = {"session_id": "s1", "url": f"{site.base}/cacheable", "profile_mode": "ephemeral"}
    try:
        await handle_browser_open(arguments, context)
        await handle_browser_open(arguments, context)
    finally:
        await manager.cleanup()

    # Only a routed (paced) context loses Chrome's HTTP cache.
    assert site.hits["/cacheable"] == 2
    assert site.hits["/cacheable.png"] == image_requests


@pytest.mark.asyncio
@pytest.mark.usefixtures("chromium_available")
async def test_concurrent_opens_on_a_paced_site_admit_one_session(
    tmp_path: Path, site: _Site
) -> None:
    manager = _manager(tmp_path, {"sites": {"127.0.0.1": {"min_action_interval_seconds": 0}}})
    context = _context(manager)
    try:
        results = await asyncio.gather(
            *(
                handle_browser_open(
                    {
                        "session_id": f"s{n}",
                        "url": f"{site.base}/viewer",
                        "profile_mode": "ephemeral",
                    },
                    context,
                )
                for n in range(2)
            )
        )
    finally:
        await manager.cleanup()

    outcomes = sorted(
        json.loads(result.output).get("site_pacing", {}).get("code", "opened") for result in results
    )
    assert outcomes == ["opened", "site_busy"]
    assert site.hits["/viewer"] == 1
