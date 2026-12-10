"""Unit tests for LSP auto-install strategies."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cognis.tools.executor.lsp.install import (
    NpmInstall,
    ToolchainInstall,
    resolve_command,
)

_TS_ENTRY = "node_modules/typescript-language-server/lib/cli.mjs"


@contextmanager
def _fake_toolchain(binary_relpath: str) -> Iterator[AsyncMock]:
    """Fake npm/go: an install writes ``binary_relpath`` where the command says.

    npm installs under ``--prefix``; go installs into ``GOBIN``.
    """

    async def _exec(*cmd: str, **kwargs: Any) -> Any:
        if "--prefix" in cmd:
            target = Path(cmd[cmd.index("--prefix") + 1]) / binary_relpath
        else:
            target = Path(kwargs["env"]["GOBIN"]) / binary_relpath

        class _Proc:
            returncode = 0

            async def communicate(self) -> tuple[bytes, bytes]:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
                return (b"", b"")

        return _Proc()

    with (
        patch("cognis.tools.executor.lsp.install.shutil.which", return_value="/usr/bin/tool"),
        patch(
            "cognis.tools.executor.lsp.install.asyncio.create_subprocess_exec",
            AsyncMock(side_effect=_exec),
        ) as mock_exec,
    ):
        yield mock_exec


class TestNpmInstall:
    """Test npm installation strategy."""

    @pytest.mark.asyncio()
    async def test_preinstalled_vue_is_available_with_downloads_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cognis.tools.executor.lsp.servers import VUE, VUE_TYPESCRIPT

        bundled = tmp_path / "image"
        monkeypatch.setenv("COGNIS_LSP_BUNDLED_CACHE_DIR", str(bundled))
        for definition, relative_entry in (
            (
                VUE,
                "vue/3.4.1+typescript@6.0.3/node_modules/@vue/language-server/bin/vue-language-server.js",
            ),
            (
                VUE_TYPESCRIPT,
                "vue-typescript/6.1.0+typescript@6.0.3+@vue_typescript-plugin@3.4.1/"
                "node_modules/typescript-language-server/lib/cli.mjs",
            ),
        ):
            entry = bundled / relative_entry
            entry.parent.mkdir(parents=True)
            entry.touch()
            assert await resolve_command(
                definition.command,
                definition.server_id,
                definition.install_strategy,
                auto_install=False,
                cache_dir=tmp_path / "mounted-home",
                path_lookup=definition.path_lookup,
            ) == str(entry)

    @pytest.mark.asyncio()
    async def test_retry_waits_for_cancelled_npm_process_to_exit(self, tmp_path: Path) -> None:
        strategy = NpmInstall("typescript-language-server", "6.1.0", _TS_ENTRY)
        running = asyncio.Event()
        killed = asyncio.Event()
        reaped = asyncio.Event()
        entered_retry = asyncio.Event()

        class FirstProcess:
            pid = 1234

            async def communicate(self) -> None:
                running.set()
                await asyncio.Event().wait()

            async def wait(self) -> None:
                await reaped.wait()

        async def resolve() -> str | None:
            return await resolve_command(
                "typescript-language-server",
                "vue-typescript",
                strategy,
                auto_install=True,
                cache_dir=tmp_path,
                path_lookup="never",
            )

        async def retry() -> str | None:
            entered_retry.set()
            return await resolve()

        async def launch(*args: str, **kwargs: Any) -> Any:
            if not running.is_set():
                return FirstProcess()
            assert reaped.is_set(), "retry started npm before the first process exited"
            entry = Path(kwargs["cwd"]) / _TS_ENTRY
            entry.parent.mkdir(parents=True)
            entry.touch()
            return MagicMock(returncode=0, communicate=AsyncMock())

        with (
            patch("cognis.tools.executor.lsp.install.shutil.which", return_value="/usr/bin/npm"),
            patch(
                "cognis.tools.executor.lsp.install.asyncio.create_subprocess_exec",
                side_effect=launch,
            ),
            patch(
                "cognis.tools.executor.lsp.install.os.killpg", side_effect=lambda *_: killed.set()
            ),
        ):
            first = asyncio.create_task(resolve())
            second = None
            try:
                await asyncio.wait_for(running.wait(), 1)
                first.cancel()
                await asyncio.wait_for(killed.wait(), 1)
                second = asyncio.create_task(retry())
                await asyncio.wait_for(entered_retry.wait(), 1)
                assert not second.done()
                reaped.set()
                with pytest.raises(asyncio.CancelledError):
                    await first
                assert await second == str(
                    strategy.install_dir("vue-typescript", tmp_path) / _TS_ENTRY
                )
            finally:
                reaped.set()
                await asyncio.gather(first, *([second] if second else []), return_exceptions=True)

    @pytest.mark.asyncio()
    async def test_detect_finds_the_installed_entry_point(self, tmp_path: Path) -> None:
        strategy = NpmInstall(
            package="pyright",
            version="1.1.390",
            entry_point="node_modules/pyright/dist/pyright-langserver.js",
        )
        with _fake_toolchain(strategy.entry_point):
            installed = await strategy.install("pyright", tmp_path)

        assert installed is not None
        assert await strategy.detect("pyright", tmp_path) == installed
        assert installed.name == "pyright-langserver.js"

    @pytest.mark.asyncio()
    async def test_changed_extra_package_pin_is_not_served_from_the_old_install(
        self, tmp_path: Path
    ) -> None:
        old = NpmInstall(
            package="typescript-language-server",
            version="4.3.3",
            entry_point=_TS_ENTRY,
            extra_packages=("typescript",),
        )
        new = NpmInstall(
            package="typescript-language-server",
            version="4.3.3",
            entry_point=_TS_ENTRY,
            extra_packages=("typescript@6.0.3",),
        )
        with _fake_toolchain(_TS_ENTRY):
            assert await old.install("typescript", tmp_path) is not None

        assert await old.detect("typescript", tmp_path) is not None
        assert await new.detect("typescript", tmp_path) is None

    @pytest.mark.asyncio()
    async def test_detect_not_cached(self, tmp_path: Path) -> None:
        """Should return None when not installed."""
        strategy = NpmInstall(
            package="pyright",
            version="1.1.390",
            entry_point="node_modules/pyright/dist/pyright-langserver.js",
        )
        result = await strategy.detect("pyright", tmp_path)
        assert result is None

    @pytest.mark.asyncio()
    async def test_install_no_npm(self, tmp_path: Path) -> None:
        """Should return None when npm is not available."""
        strategy = NpmInstall(
            package="pyright",
            version="1.1.390",
            entry_point="node_modules/pyright/dist/pyright-langserver.js",
        )
        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await strategy.install("pyright", tmp_path)
        assert result is None

    @pytest.mark.asyncio()
    async def test_install_includes_extra_packages(self, tmp_path: Path) -> None:
        strategy = NpmInstall(
            package="typescript-language-server",
            version="4.3.3",
            entry_point=_TS_ENTRY,
            extra_packages=("typescript@6.0.3",),
        )
        with _fake_toolchain(_TS_ENTRY) as mock_exec:
            result = await strategy.install("typescript", tmp_path)

        assert result is not None
        assert result == await strategy.detect("typescript", tmp_path)
        cmd = mock_exec.await_args.args
        assert "typescript-language-server@4.3.3" in cmd
        assert "typescript@6.0.3" in cmd


class TestToolchainInstall:
    """Test toolchain installation strategy."""

    @pytest.mark.asyncio()
    async def test_detect_finds_the_installed_binary(self, tmp_path: Path) -> None:
        strategy = ToolchainInstall(
            command=["go", "install", "golang.org/x/tools/gopls@v0.24.0"],
            binary_name="gopls",
            env_overrides={"GOBIN": "{cache_dir}"},
        )
        with _fake_toolchain("gopls"):
            installed = await strategy.install("gopls", tmp_path)

        assert installed is not None
        assert await strategy.detect("gopls", tmp_path) == installed
        assert installed.name == "gopls"

    @pytest.mark.asyncio()
    async def test_changed_version_pin_is_not_served_from_the_old_install(
        self, tmp_path: Path
    ) -> None:
        def gopls(version: str) -> ToolchainInstall:
            return ToolchainInstall(
                command=["go", "install", f"golang.org/x/tools/gopls@{version}"],
                binary_name="gopls",
                env_overrides={"GOBIN": "{cache_dir}"},
            )

        with _fake_toolchain("gopls"):
            assert await gopls("v0.17.1").install("gopls", tmp_path) is not None

        assert await gopls("v0.17.1").detect("gopls", tmp_path) is not None
        assert await gopls("v0.24.0").detect("gopls", tmp_path) is None

    @pytest.mark.asyncio()
    async def test_detect_not_cached(self, tmp_path: Path) -> None:
        strategy = ToolchainInstall(
            command=["go", "install", "golang.org/x/tools/gopls@latest"],
            binary_name="gopls",
            env_overrides={"GOBIN": "{cache_dir}"},
        )
        result = await strategy.detect("gopls", tmp_path)
        assert result is None

    @pytest.mark.asyncio()
    async def test_install_no_base_command(self, tmp_path: Path) -> None:
        """Should return None when the base command is not found."""
        strategy = ToolchainInstall(
            command=["go", "install", "golang.org/x/tools/gopls@latest"],
            binary_name="gopls",
            env_overrides={"GOBIN": "{cache_dir}"},
        )
        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await strategy.install("gopls", tmp_path)
        assert result is None


class TestResolveCommand:
    """Test command resolution logic."""

    @pytest.mark.asyncio()
    async def test_found_on_path(self, tmp_path: Path) -> None:
        """Should return PATH binary when available."""
        with patch(
            "cognis.tools.executor.lsp.install.shutil.which",
            return_value="/usr/bin/pyright-langserver",
        ):
            result = await resolve_command(
                "pyright-langserver",
                "pyright",
                None,
                cache_dir=tmp_path,
            )
        assert result == "/usr/bin/pyright-langserver"

    @pytest.mark.asyncio()
    async def test_not_found_no_strategy(self, tmp_path: Path) -> None:
        """Should return None when not on PATH and no install strategy."""
        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await resolve_command(
                "some-server",
                "some-server",
                None,
                cache_dir=tmp_path,
            )
        assert result is None

    @pytest.mark.asyncio()
    async def test_found_in_cache(self, tmp_path: Path) -> None:
        """Should check cache when not on PATH."""
        mock_strategy = MagicMock()
        mock_strategy.detect = AsyncMock(return_value=tmp_path / "cached-binary")
        mock_strategy.install = AsyncMock()

        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await resolve_command(
                "test-server",
                "test-server",
                mock_strategy,
                cache_dir=tmp_path,
            )
        assert result == str(tmp_path / "cached-binary")
        mock_strategy.detect.assert_awaited_once()
        mock_strategy.install.assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_auto_install_disabled(self, tmp_path: Path) -> None:
        """Should not install when auto_install=False."""
        mock_strategy = MagicMock()
        mock_strategy.detect = AsyncMock(return_value=None)
        mock_strategy.install = AsyncMock()

        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await resolve_command(
                "test-server",
                "test-server",
                mock_strategy,
                auto_install=False,
                cache_dir=tmp_path,
            )
        assert result is None
        mock_strategy.install.assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_auto_install_triggered(self, tmp_path: Path) -> None:
        """Should auto-install when not on PATH and not cached."""
        installed_path = tmp_path / "installed-binary"
        mock_strategy = MagicMock()
        mock_strategy.detect = AsyncMock(return_value=None)
        mock_strategy.install = AsyncMock(return_value=installed_path)

        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await resolve_command(
                "test-server",
                "test-server",
                mock_strategy,
                auto_install=True,
                cache_dir=tmp_path,
            )
        assert result == str(installed_path)
        mock_strategy.install.assert_awaited_once()

    @pytest.mark.asyncio()
    async def test_auto_install_failure(self, tmp_path: Path) -> None:
        """Should return None when auto-install fails."""
        mock_strategy = MagicMock()
        mock_strategy.detect = AsyncMock(return_value=None)
        mock_strategy.install = AsyncMock(return_value=None)

        with patch("cognis.tools.executor.lsp.install.shutil.which", return_value=None):
            result = await resolve_command(
                "test-server",
                "test-server",
                mock_strategy,
                auto_install=True,
                cache_dir=tmp_path,
            )
        assert result is None


_TSC = NpmInstall(
    package="typescript", version="7.0.2", entry_point="node_modules/typescript/lib/tsc.js"
)


def _tsc_on_path(bin_dir: Path, reported: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir.mkdir()
    tsc = bin_dir / "tsc"
    tsc.write_text(f"#!/bin/sh\necho '{reported}'\n")
    tsc.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return tsc


def _cached_tsc(cache: Path) -> Path:
    entry = _TSC.install_dir("typescript", cache) / _TSC.entry_point
    entry.parent.mkdir(parents=True)
    entry.touch()
    return entry


class TestPinnedPathLookup:
    """`path_lookup="pinned"` runs a PATH command only at the pinned version."""

    @pytest.mark.asyncio()
    async def test_matching_version_on_path_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tsc = _tsc_on_path(tmp_path / "bin", "Version 7.0.2", monkeypatch)
        result = await resolve_command(
            "tsc", "typescript", _TSC, cache_dir=tmp_path, path_lookup="pinned"
        )
        assert result == str(tsc)

    @pytest.mark.asyncio()
    async def test_older_tsc_on_path_falls_back_to_the_pinned_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tsc_on_path(tmp_path / "bin", "Version 5.9.3", monkeypatch)
        entry = _cached_tsc(tmp_path / "cache")
        result = await resolve_command(
            "tsc",
            "typescript",
            _TSC,
            auto_install=False,
            cache_dir=tmp_path / "cache",
            path_lookup="pinned",
        )
        assert result == str(entry)

    @pytest.mark.asyncio()
    async def test_older_tsc_without_pinned_install_is_unavailable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _tsc_on_path(tmp_path / "bin", "Version 5.9.3", monkeypatch)
        result = await resolve_command(
            "tsc",
            "typescript",
            _TSC,
            auto_install=False,
            cache_dir=tmp_path / "cache",
            path_lookup="pinned",
        )
        assert result is None
        assert "is not the pinned version" in caplog.text

    @pytest.mark.asyncio()
    async def test_hung_tsc_shim_falls_back_to_the_pinned_install(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sleep = shutil.which("sleep")
        assert sleep is not None
        tsc = _tsc_on_path(tmp_path / "bin", "unused", monkeypatch)
        # A shim whose child keeps stdout open while the shim itself hangs.
        tsc.write_text(f"#!/bin/sh\n{sleep} 60 &\n{sleep} 60\n")
        monkeypatch.setattr("cognis.tools.executor.lsp.install._VERSION_PROBE_TIMEOUT_S", 0.5)
        entry = _cached_tsc(tmp_path / "cache")
        result = await asyncio.wait_for(
            resolve_command(
                "tsc",
                "typescript",
                _TSC,
                auto_install=False,
                cache_dir=tmp_path / "cache",
                path_lookup="pinned",
            ),
            timeout=10,
        )
        assert result == str(entry)

    @pytest.mark.asyncio()
    async def test_never_ignores_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tsc_on_path(tmp_path / "bin", "Version 7.0.2", monkeypatch)
        entry = _cached_tsc(tmp_path / "cache")
        result = await resolve_command(
            "tsc",
            "typescript",
            _TSC,
            auto_install=False,
            cache_dir=tmp_path / "cache",
            path_lookup="never",
        )
        assert result == str(entry)
