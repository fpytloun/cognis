"""Regression tests for active and starting language-server capacity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cognis.tools.executor.lsp.install import NpmInstall
from cognis.tools.executor.lsp.manager import LSPManager
from cognis.tools.executor.lsp.servers import LSPServerDefinition


def _project_file(tmp_path: Path, name: str) -> Path:
    project = tmp_path / name
    project.mkdir()
    (project / "package.json").write_text("{}", encoding="utf-8")
    target = project / "App.svelte"
    target.write_text("<div />", encoding="utf-8")
    return target


def _client() -> MagicMock:
    client = MagicMock()
    client.is_alive = True
    client.server_id = "svelte"
    client.server_name = "Svelte"
    client.start = AsyncMock()
    client.close = AsyncMock()
    client.did_open = AsyncMock()
    client.did_change = AsyncMock()
    client.wait_for_progress_idle = AsyncMock(return_value=True)
    return client


_SERVER = LSPServerDefinition(
    server_id="svelte",
    extensions=frozenset({".svelte"}),
    command="svelteserver",
    args=("--stdio",),
    root_markers=("package.json",),
)


def _resolved_command(command: str, server_id: str, strategy: object, **kwargs: object) -> str:
    if isinstance(strategy, NpmInstall):
        return str(Path("/image/lsp-bundled") / server_id / strategy.entry_point)
    return command


@pytest.fixture(autouse=True)
def _mock_node_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    # These tests stub LSPClient; starting one does not require a local Node install.
    monkeypatch.setattr("cognis.tools.executor.lsp.manager.shutil.which", lambda name: name)


@pytest.mark.asyncio
async def test_spawn_survives_the_first_request_deadline(tmp_path: Path) -> None:
    manager = LSPManager(max_concurrent_servers=1)
    target = _project_file(tmp_path, "slow")
    client = _client()
    release = asyncio.Event()
    client.start.side_effect = release.wait
    try:
        with (
            patch("cognis.tools.executor.lsp.manager._SPAWN_WAIT_TIMEOUT_S", 0.02),
            patch(
                "cognis.tools.executor.lsp.manager.get_servers_for_extension",
                return_value=[_SERVER],
            ),
            patch("cognis.tools.executor.lsp.manager.resolve_command", return_value="svelteserver"),
            patch("cognis.tools.executor.lsp.manager.LSPClient", return_value=client),
        ):
            assert await manager.prepare_file(str(target)) == []
            (spawn,) = manager._spawning.values()
            assert not spawn.done()
            release.set()
            prepared = await manager.prepare_file(str(target))
            assert prepared[0].client is client
    finally:
        await manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("active_count", [0, 1])
async def test_pending_start_reserves_capacity_and_can_be_reused(
    tmp_path: Path,
    active_count: int,
) -> None:
    manager = LSPManager(max_concurrent_servers=active_count + 1)
    first = _project_file(tmp_path, "first")
    second = _project_file(tmp_path, "second")
    started = asyncio.Event()
    release = asyncio.Event()
    client = _client()
    reuse: asyncio.Task | None = None

    async def start() -> None:
        started.set()
        await release.wait()

    client.start.side_effect = start
    if active_count:
        manager._clients[f"svelte:{tmp_path / 'active'}"] = _client()
    try:
        with (
            patch(
                "cognis.tools.executor.lsp.manager.get_servers_for_extension",
                return_value=[_SERVER],
            ),
            patch("cognis.tools.executor.lsp.manager.resolve_command", return_value="svelteserver"),
            patch("cognis.tools.executor.lsp.manager.LSPClient", return_value=client) as clients,
        ):
            await manager.touch_file(str(first), wait=False)
            await asyncio.wait_for(started.wait(), timeout=1)
            reuse = asyncio.create_task(manager.prepare_file(str(first)))
            await asyncio.sleep(0)
            assert not reuse.done()
            await manager.touch_file(str(second), wait=False)

            assert len(manager._spawning) == 1
            assert len(manager._clients) == active_count
            clients.assert_called_once()

            pending = list(manager._spawning.values())
            release.set()
            await asyncio.gather(*pending)
            prepared = await reuse

            assert len(prepared) == 1
            assert prepared[0].client is client
            assert len(manager._clients) == manager.max_concurrent_servers
            assert manager._spawning == {}
    finally:
        if reuse is not None:
            reuse.cancel()
            await asyncio.gather(reuse, return_exceptions=True)
        await manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_start", [False, True])
async def test_failed_or_cancelled_start_releases_capacity(
    tmp_path: Path,
    cancel_start: bool,
) -> None:
    manager = LSPManager(max_concurrent_servers=1)
    first = _project_file(tmp_path, "first")
    second = _project_file(tmp_path, "second")
    started = asyncio.Event()
    release = asyncio.Event()
    first_client = _client()
    second_client = _client()

    async def fail_start() -> None:
        started.set()
        await release.wait()
        raise RuntimeError("Language server initialization failed")

    first_client.start.side_effect = fail_start
    try:
        with (
            patch(
                "cognis.tools.executor.lsp.manager.get_servers_for_extension",
                return_value=[_SERVER],
            ),
            patch("cognis.tools.executor.lsp.manager.resolve_command", return_value="svelteserver"),
            patch(
                "cognis.tools.executor.lsp.manager.LSPClient",
                side_effect=[first_client, second_client],
            ) as clients,
        ):
            await manager.touch_file(str(first), wait=False)
            await asyncio.wait_for(started.wait(), timeout=1)
            pending = next(iter(manager._spawning.values()))
            if cancel_start:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                first_client.close.assert_awaited()
            else:
                release.set()
                await pending

            assert manager._clients == {}
            assert manager._spawning == {}

            await manager.touch_file(str(second), wait=False)
            await asyncio.gather(*list(manager._spawning.values()))

            assert clients.call_count == 2
            assert len(manager._clients) == 1
            assert manager._spawning == {}
    finally:
        await manager.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("max_servers", [2, 3])
async def test_vue_server_starts_only_together_with_its_tsserver_peer(
    tmp_path: Path,
    max_servers: int,
) -> None:
    manager = LSPManager(max_concurrent_servers=max_servers)
    project = tmp_path / "web"
    project.mkdir()
    (project / "package.json").write_text("{}", encoding="utf-8")
    app = project / "App.vue"
    app.write_text("<template><div /></template>\n", encoding="utf-8")
    manager._clients[f"svelte:{tmp_path / 'other'}"] = _client()
    try:
        with (
            patch(
                "cognis.tools.executor.lsp.manager.resolve_command",
                side_effect=_resolved_command,
            ),
            patch(
                "cognis.tools.executor.lsp.manager.LSPClient",
                side_effect=lambda **kwargs: _client(),
            ) as clients,
        ):
            await manager.touch_file(str(app), wait=False)
            await asyncio.gather(*list(manager._spawning.values()))

        started = sorted(call.kwargs["server_id"] for call in clients.call_args_list)
        if max_servers == 2:
            # One free slot: the Vue server alone could not answer the requests
            # it forwards, so only the tsserver (script/template hover and
            # definitions on its own) takes it.
            assert started == ["vue-typescript"]
        else:
            assert started == ["vue", "vue-typescript"]
    finally:
        await manager.cleanup()


@pytest.mark.asyncio
async def test_vue_server_yields_its_slot_while_its_tsserver_peer_cannot_run(
    tmp_path: Path,
) -> None:
    manager = LSPManager(max_concurrent_servers=3)
    project = tmp_path / "web"
    project.mkdir()
    (project / "package.json").write_text("{}", encoding="utf-8")
    app = project / "App.vue"
    app.write_text("<template><div /></template>\n", encoding="utf-8")
    manager._clients[f"svelte:{tmp_path / 'other'}"] = _client()
    peer_starts = 0

    def make_client(**kwargs: object) -> MagicMock:
        nonlocal peer_starts
        client = _client()
        if kwargs["server_id"] == "vue-typescript":
            peer_starts += 1
            if peer_starts == 1:
                client.start.side_effect = RuntimeError("tsserver failed to start")
        return client

    def running() -> list[str]:
        return sorted(key.split(":", 1)[0] for key in manager._clients)

    try:
        with (
            patch(
                "cognis.tools.executor.lsp.manager.resolve_command",
                side_effect=_resolved_command,
            ),
            patch("cognis.tools.executor.lsp.manager.LSPClient", side_effect=make_client),
        ):
            await manager.touch_file(str(app), wait=False)
            await asyncio.gather(*list(manager._spawning.values()))
            assert running() == ["svelte", "vue"]

            # Another server takes the slot the failed peer left.
            manager._clients[f"svelte:{tmp_path / 'third'}"] = _client()
            await manager.touch_file(str(app), wait=False)
            assert running() == ["svelte", "svelte"]

            # After the backoff the peer gets the slot the Vue server gave up.
            manager._broken.clear()
            await manager.touch_file(str(app), wait=False)
            await asyncio.gather(*list(manager._spawning.values()))
            assert running() == ["svelte", "svelte", "vue-typescript"]
    finally:
        await manager.cleanup()


@pytest.mark.asyncio
async def test_overlapping_vue_requests_restart_one_pair(tmp_path: Path) -> None:
    manager = LSPManager(max_concurrent_servers=5)
    project = tmp_path / "web"
    project.mkdir()
    (project / "package.json").write_text("{}", encoding="utf-8")
    app = project / "App.vue"
    app.write_text("<template><div /></template>\n", encoding="utf-8")
    # A Vue server whose tsserver peer is gone; closing it takes a while.
    closing = asyncio.Event()
    release = asyncio.Event()
    orphan = _client()

    async def slow_close() -> None:
        closing.set()
        await release.wait()

    orphan.close.side_effect = slow_close
    manager._clients[f"vue:{project}"] = orphan
    try:
        with (
            patch(
                "cognis.tools.executor.lsp.manager.resolve_command",
                side_effect=_resolved_command,
            ),
            patch(
                "cognis.tools.executor.lsp.manager.LSPClient",
                side_effect=lambda **kwargs: _client(),
            ) as clients,
        ):
            first = asyncio.create_task(manager.touch_file(str(app), wait=False))
            await asyncio.wait_for(closing.wait(), timeout=1)
            await manager.touch_file(str(app), wait=False)
            release.set()
            await first
            await asyncio.gather(*list(manager._spawning.values()))

        started = sorted(call.kwargs["server_id"] for call in clients.call_args_list)
        assert started == ["vue", "vue-typescript"]
        assert sorted(manager._clients) == [f"vue-typescript:{project}", f"vue:{project}"]
    finally:
        release.set()
        await manager.cleanup()
