"""Real language-server smoke tests for the executor ``lsp`` tool.

These tests spawn pinned language servers (pyright, TypeScript, Vue, gopls,
yaml) when they are on PATH or in the Cognis LSP cache.  By default they never
install anything and each server is skipped independently when unavailable, so
the module is safe in CI and useful locally.

The LSP qualification workflow sets ``COGNIS_LSP_QUALIFICATION=1``: every
server with an install strategy is then installed at its pinned version through
the executor installer into an empty cache, the smoke tests run against those
installs, and an unavailable server fails instead of skipping.

Run with::

    uv run pytest tests/integration/test_lsp_real_servers.py -m lsp_real -v
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from cognis.models.tool import ExecutorHandle
from cognis.tools.executor.lsp.install import (
    NpmInstall,
    ToolchainInstall,
    get_cache_dir,
    resolve_command,
)
from cognis.tools.executor.lsp.manager import LSPManager
from cognis.tools.executor.lsp.servers import BUILTIN_SERVERS, get_server_by_id
from cognis.tools.executor.lsp.tool import handle_lsp
from cognis.tools.registry import ToolExecutionContext

pytestmark = pytest.mark.lsp_real

QUALIFICATION = os.environ.get("COGNIS_LSP_QUALIFICATION") == "1"

# Pyright is skipped by the manager under /tmp, so smoke projects live in a
# non-scratch directory.
_PROJECT_BASE = Path(os.environ.get("COGNIS_LSP_SMOKE_DIR", str(Path.home() / ".cache")))


def _resolve(server_id: str) -> str | None:
    definition = get_server_by_id(server_id)
    if definition is None:
        return None
    return asyncio.run(
        resolve_command(
            definition.command,
            server_id,
            definition.install_strategy,
            auto_install=QUALIFICATION,
            cache_dir=get_cache_dir(),
            path_lookup=definition.path_lookup,
        )
    )


def _require(server_id: str) -> None:
    resolved = _resolve(server_id)
    if not QUALIFICATION:
        if resolved is None:
            pytest.skip(f"{server_id} not on PATH or in LSP cache")
        return
    # Qualification must exercise the pinned install, not a server found on PATH.
    assert resolved is not None, f"{server_id}: pinned install failed"
    assert Path(resolved).is_relative_to(get_cache_dir()), resolved


def _npm_pins(strategy: NpmInstall) -> dict[str, str]:
    """Package name to pinned version for the server package and its pinned extras."""
    pins = {strategy.package: strategy.version}
    for spec in strategy.extra_packages:
        name, _, version = spec.rpartition("@")
        assert name and version, f"{strategy.package}: extra package {spec!r} is not pinned"
        pins[name] = version
    return pins


@pytest.mark.parametrize(
    "server_id",
    sorted(server.server_id for server in BUILTIN_SERVERS if server.install_strategy is not None),
)
def test_pinned_install_provides_the_pinned_version(server_id: str) -> None:
    if not QUALIFICATION:
        pytest.skip("installs every pinned server; runs in the LSP qualification gate")
    _require(server_id)
    definition = get_server_by_id(server_id)
    assert definition is not None
    strategy = definition.install_strategy
    installed_path = asyncio.run(strategy.detect(server_id, get_cache_dir()))
    assert installed_path is not None
    if isinstance(strategy, NpmInstall):
        node_modules = Path(str(installed_path).split("/node_modules/", 1)[0]) / "node_modules"
        for package, version in _npm_pins(strategy).items():
            installed = json.loads((node_modules / package / "package.json").read_text())
            assert installed["version"] == version, package
    elif isinstance(strategy, ToolchainInstall):
        pinned = strategy.command[-1].rsplit("@", 1)[1]
        reported = subprocess.run(
            [str(installed_path), "version"], capture_output=True, text=True, check=True, timeout=60
        ).stdout
        assert pinned in reported.split(), reported
    else:
        pytest.fail(f"{server_id}: no qualification for {type(strategy).__name__}")


def test_development_image_installs_the_qualified_versions() -> None:
    """The development image preinstalls, at the qualified versions, the servers run from PATH."""
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile.executor").read_text()
    # The `# renovate:` annotation and ARG pairs are what .renovaterc.json updates.
    image_pins = dict(
        re.findall(
            r'^# renovate: datasource=npm depName=(\S+)\nARG \w+_VERSION="([^"]+)"$',
            dockerfile,
            flags=re.MULTILINE,
        )
    )
    executor_pins = {
        package: version
        for server in BUILTIN_SERVERS
        if isinstance(server.install_strategy, NpmInstall) and server.path_lookup != "never"
        for package, version in _npm_pins(server.install_strategy).items()
    }

    assert image_pins == executor_pins


@pytest.fixture()
def project() -> Iterator[Path]:
    _PROJECT_BASE.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="cognis-lsp-smoke-", dir=_PROJECT_BASE))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture()
async def manager() -> AsyncIterator[LSPManager]:
    instance = LSPManager(enabled=True, auto_install=False, diagnostics_timeout_ms=20_000)
    try:
        yield instance
    finally:
        await instance.cleanup()


def _context(manager: LSPManager, root: Path) -> ToolExecutionContext:
    return ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="smoke", executor_type="in_process"),
        runtime_metadata={"lsp_manager": manager, "working_directory": str(root)},
        execution_scope_id="scope-smoke",
    )


async def _call(
    manager: LSPManager, root: Path, operation: str, **params: Any
) -> tuple[str, dict[str, Any]]:
    result = await handle_lsp({"operation": operation, **params}, _context(manager, root))
    assert result.metadata is not None, result.output
    return result.output, result.metadata


def _assert_compact(output: str) -> None:
    assert "file://" not in output
    assert '"uri"' not in output
    assert '"range"' not in output


PY_MAIN = '''\
from helpers import add


def compute(a: int, b: int) -> int:
    """Add two numbers through a helper."""
    return add(a, b)


def entry() -> int:
    return compute(1, 2)


class Runner:
    def run(self) -> int:
        return entry()
'''

PY_HELPERS = """\
def add(x: int, y: int) -> int:
    return x + y
"""


class TestPyright:
    @pytest.fixture(autouse=True)
    def _available(self) -> None:
        _require("pyright")

    @pytest.fixture()
    def py_project(self, project: Path) -> Path:
        (project / "pyproject.toml").write_text('[project]\nname = "smoke"\nversion = "0.0.0"\n')
        (project / "main.py").write_text(PY_MAIN)
        (project / "helpers.py").write_text(PY_HELPERS)
        return project

    async def test_definition_crosses_files(self, manager: LSPManager, py_project: Path) -> None:
        # ``add`` inside ``return add(a, b)`` is on line 6, column 12.
        output, meta = await _call(
            manager,
            py_project,
            "goToDefinition",
            file_path=str(py_project / "main.py"),
            line=6,
            character=12,
        )
        _assert_compact(output)
        assert meta["status"] == "ok", output
        assert "helpers.py" in output
        assert "  1:5" in output

    async def test_references_and_limit(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(
            manager,
            py_project,
            "findReferences",
            file_path=str(py_project / "main.py"),
            line=4,
            character=5,
        )
        _assert_compact(output)
        assert meta["status"] == "ok", output
        assert meta["result_count"] >= 2  # definition + call in entry()
        limited, limited_meta = await _call(
            manager,
            py_project,
            "findReferences",
            file_path=str(py_project / "main.py"),
            line=4,
            character=5,
            limit=1,
        )
        assert limited_meta["truncated"] is True
        assert "more" in limited

    async def test_hover_is_text(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(
            manager,
            py_project,
            "hover",
            file_path=str(py_project / "main.py"),
            line=4,
            character=5,
        )
        assert meta["status"] == "ok", output
        assert "compute" in output
        _assert_compact(output)

    async def test_document_symbol_outline(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(
            manager, py_project, "documentSymbol", file_path=str(py_project / "main.py")
        )
        assert meta["status"] == "ok", output
        assert "class Runner" in output
        assert "  method run" in output
        assert "function compute" in output

    async def test_workspace_symbol(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(
            manager,
            py_project,
            "workspaceSymbol",
            file_path=str(py_project / "main.py"),
            query="compute",
        )
        assert meta["status"] == "ok", output
        assert "main.py:4" in output

    async def test_incoming_calls(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(
            manager,
            py_project,
            "incomingCalls",
            file_path=str(py_project / "helpers.py"),
            line=1,
            character=5,
            depth=3,
        )
        _assert_compact(output)
        assert meta["status"] in {"ok", "partial"}, output
        assert "compute" in output
        assert "entry" in output  # depth 2
        assert meta["edge_count"] >= 2

    async def test_outgoing_calls(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(
            manager,
            py_project,
            "outgoingCalls",
            file_path=str(py_project / "main.py"),
            line=14,
            character=9,
            depth=3,
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "entry" in output
        assert "compute" in output

    async def test_outline_directory(self, manager: LSPManager, py_project: Path) -> None:
        output, meta = await _call(manager, py_project, "outline", file_path=str(py_project))
        assert meta["status"] in {"ok", "partial"}, output
        assert "main.py" in output
        assert "helpers.py" in output
        assert "function add" in output

    async def test_capabilities_and_diagnostics(
        self, manager: LSPManager, py_project: Path
    ) -> None:
        output, meta = await _call(
            manager, py_project, "capabilities", file_path=str(py_project / "main.py")
        )
        assert meta["status"] == "ok", output
        assert "pyright" in output
        assert "incomingCalls" in output
        (py_project / "main.py").write_text(PY_MAIN + "\nbroken = undefined_name\n")
        await manager.touch_file(str(py_project / "main.py"), wait=True, purpose="semantic")
        output, meta = await _call(
            manager, py_project, "diagnostics", file_path=str(py_project / "main.py")
        )
        assert "undefined_name" in output or meta["result_count"] >= 1, output


TS_MAIN = """\
import { add } from "./helpers";

export function compute(a: number, b: number): number {
  return add(a, b);
}

export function entry(): number {
  return compute(1, 2);
}
"""

TS_HELPERS = """\
export function add(x: number, y: number): number {
  return x + y;
}
"""


class TestTypeScript:
    @pytest.fixture(autouse=True)
    def _available(self) -> None:
        _require("typescript")

    @pytest.fixture()
    def ts_project(self, project: Path) -> Path:
        (project / "package.json").write_text('{"name": "smoke", "version": "0.0.0"}\n')
        (project / "tsconfig.json").write_text(
            '{"compilerOptions": {"strict": true, "module": "commonjs", "target": "es2020"}}\n'
        )
        (project / "main.ts").write_text(TS_MAIN)
        (project / "helpers.ts").write_text(TS_HELPERS)
        return project

    async def test_definition_and_references(self, manager: LSPManager, ts_project: Path) -> None:
        output, meta = await _call(
            manager,
            ts_project,
            "goToDefinition",
            file_path=str(ts_project / "main.ts"),
            line=4,
            character=10,
        )
        _assert_compact(output)
        assert meta["status"] == "ok", output
        assert "helpers.ts" in output
        output, meta = await _call(
            manager,
            ts_project,
            "findReferences",
            file_path=str(ts_project / "helpers.ts"),
            line=1,
            character=17,
        )
        assert meta["status"] == "ok", output
        assert "main.ts" in output

    async def test_incoming_calls(self, manager: LSPManager, ts_project: Path) -> None:
        output, meta = await _call(
            manager,
            ts_project,
            "incomingCalls",
            file_path=str(ts_project / "helpers.ts"),
            line=1,
            character=17,
            depth=2,
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "compute" in output

    async def test_document_symbol(self, manager: LSPManager, ts_project: Path) -> None:
        output, meta = await _call(
            manager, ts_project, "documentSymbol", file_path=str(ts_project / "main.ts")
        )
        assert meta["status"] == "ok", output
        assert "function compute" in output
        assert "function entry" in output

    async def test_hover_and_pulled_diagnostics(
        self, manager: LSPManager, ts_project: Path
    ) -> None:
        output, meta = await _call(
            manager,
            ts_project,
            "hover",
            file_path=str(ts_project / "main.ts"),
            line=4,
            character=10,
        )
        assert meta["status"] == "ok", output
        assert "add(x: number, y: number): number" in output
        # TypeScript 7 publishes no diagnostics; the client pulls them.
        (ts_project / "main.ts").write_text(TS_MAIN + 'export const wrong: number = "text";\n')
        await manager.touch_file(str(ts_project / "main.ts"), wait=True, purpose="semantic")
        output, meta = await _call(
            manager, ts_project, "diagnostics", file_path=str(ts_project / "main.ts")
        )
        assert "is not assignable to type 'number'" in output, output

    async def test_javascript(self, manager: LSPManager, project: Path) -> None:
        (project / "package.json").write_text('{"name": "smoke", "type": "module"}\n')
        (project / "util.js").write_text(
            "export function greet(name) {\n  return `hi ${name}`;\n}\n"
        )
        (project / "app.js").write_text(
            'import { greet } from "./util.js";\n\nexport const message = greet("x");\n'
        )
        output, meta = await _call(
            manager,
            project,
            "goToDefinition",
            file_path=str(project / "app.js"),
            line=3,
            character=24,
        )
        assert meta["status"] == "ok", output
        assert "util.js" in output and "1:17" in output
        output, meta = await _call(
            manager, project, "hover", file_path=str(project / "app.js"), line=3, character=24
        )
        assert meta["status"] == "ok", output
        assert "function greet(name: any): string" in output
        output, meta = await _call(
            manager, project, "documentSymbol", file_path=str(project / "util.js")
        )
        assert meta["status"] == "ok", output
        assert "function greet" in output


VUE_APP = """\
<script setup lang="ts">
import { double } from "./math";

const count: number = 2;
const twice = double(count);
function reset(): void {}
</script>

<template>
  <button @click="reset">{{ twice }}</button>
</template>
"""

VUE_MATH = """\
export function double(n: number): number {
  return n * 2;
}
"""


class TestVue:
    """The Vue server with its tsserver peer (`tsserver/request` forwarding)."""

    @pytest.fixture(autouse=True)
    def _available(self) -> None:
        _require("vue")
        _require("vue-typescript")

    @pytest.fixture()
    def vue_project(self, project: Path) -> Path:
        (project / "package.json").write_text('{"name": "smoke", "version": "0.0.0"}\n')
        (project / "tsconfig.json").write_text(
            '{"compilerOptions": {"strict": true, "module": "esnext",'
            ' "moduleResolution": "bundler"}, "include": ["*.ts", "*.vue"]}\n'
        )
        (project / "App.vue").write_text(VUE_APP)
        (project / "math.ts").write_text(VUE_MATH)
        return project

    async def test_script_hover_and_definition(
        self, manager: LSPManager, vue_project: Path
    ) -> None:
        app = str(vue_project / "App.vue")
        output, meta = await _call(
            manager, vue_project, "hover", file_path=app, line=5, character=16
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "double(n: number): number" in output
        output, meta = await _call(
            manager, vue_project, "goToDefinition", file_path=app, line=5, character=16
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "math.ts" in output and "1:17" in output

    async def test_template_hover_and_definition(
        self, manager: LSPManager, vue_project: Path
    ) -> None:
        app = str(vue_project / "App.vue")
        output, meta = await _call(
            manager, vue_project, "hover", file_path=app, line=10, character=29
        )
        assert meta["status"] in {"ok", "partial"}, output
        # Without the `vue` package in the project, template bindings are `any`.
        assert "twice: any" in output
        output, meta = await _call(
            manager, vue_project, "goToDefinition", file_path=app, line=10, character=20
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "App.vue" in output and "6:10" in output

    async def test_document_symbol(self, manager: LSPManager, vue_project: Path) -> None:
        output, meta = await _call(
            manager, vue_project, "documentSymbol", file_path=str(vue_project / "App.vue")
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "template" in output
        assert "twice" in output


GO_MAIN = """\
package main

func add(x int, y int) int {
\treturn x + y
}

func compute(a int, b int) int {
\treturn add(a, b)
}

func main() {
\t_ = compute(1, 2)
}
"""


class TestGopls:
    @pytest.fixture(autouse=True)
    def _available(self) -> None:
        _require("gopls")

    @pytest.fixture()
    def go_project(self, project: Path) -> Path:
        (project / "go.mod").write_text("module smoke\n\ngo 1.21\n")
        (project / "main.go").write_text(GO_MAIN)
        return project

    async def test_definition_and_calls(self, manager: LSPManager, go_project: Path) -> None:
        output, meta = await _call(
            manager,
            go_project,
            "goToDefinition",
            file_path=str(go_project / "main.go"),
            line=8,
            character=9,
        )
        _assert_compact(output)
        assert meta["status"] == "ok", output
        assert "main.go" in output and "3:6" in output
        output, meta = await _call(
            manager,
            go_project,
            "incomingCalls",
            file_path=str(go_project / "main.go"),
            line=3,
            character=6,
            depth=2,
        )
        assert meta["status"] in {"ok", "partial"}, output
        assert "compute" in output
        assert "main" in output


class TestYaml:
    @pytest.fixture(autouse=True)
    def _available(self) -> None:
        _require("yaml")

    async def test_document_symbol(self, manager: LSPManager, project: Path) -> None:
        (project / "config.yaml").write_text("service:\n  port: 8080\n  hosts:\n    - a\n")
        output, meta = await _call(
            manager, project, "documentSymbol", file_path=str(project / "config.yaml")
        )
        assert meta["status"] == "ok", output
        assert "service" in output
        assert "port" in output
