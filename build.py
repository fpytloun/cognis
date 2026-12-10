from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

REPO_ROOT = Path(__file__).resolve().parent
UI_DIR = REPO_ROOT / "ui"
UI_BUILD_DIR = UI_DIR / "build"
STANDALONE_UI_BUILD_DIR = UI_DIR / "standalone-build"
PACKAGE_UI_DIR = REPO_ROOT / "cognis" / "ui_dist"


class CustomBuildHook(BuildHookInterface):
    """Build and stage bundled SvelteKit assets for wheel builds."""

    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict[str, object]) -> None:
        # Editable installs (uv sync, uv run) must not rebuild the UI: every
        # pyproject change would rerun npm ci and two builds outside the
        # validation lock. Already built assets are still staged.
        if version != "editable":
            self._maybe_build_ui()
        self._stage_built_assets()
        if self.target_name == "sdist" and PACKAGE_UI_DIR.exists():
            force_include = build_data.setdefault("force_include", {})
            if isinstance(force_include, dict):
                force_include[str(PACKAGE_UI_DIR)] = "cognis/ui_dist"

    def _maybe_build_ui(self) -> None:
        if os.environ.get("COGNIS_SKIP_UI_BUILD") == "1":
            self._warn("Skipping UI build because COGNIS_SKIP_UI_BUILD=1.")
            return
        if not (UI_DIR / "package.json").exists():
            # The sdist ships the built UI in cognis/ui_dist, not its sources.
            return

        npm = shutil.which("npm")
        node = shutil.which("node")
        if npm is None or node is None:
            self._warn("Node.js/npm not found; continuing without rebuilding bundled UI assets.")
            return

        subprocess.run([npm, "ci"], cwd=UI_DIR, check=True)
        subprocess.run([npm, "run", "build"], cwd=UI_DIR, check=True)
        subprocess.run([npm, "run", "build:standalone"], cwd=UI_DIR, check=True)

    def _stage_built_assets(self) -> None:
        if not UI_BUILD_DIR.exists():
            if PACKAGE_UI_DIR.exists():
                self._warn("Reusing UI assets already staged in the source distribution.")
                return
            self._warn(
                "No built UI assets found; packaged wheel will not include bundled UI files."
            )
            return

        if PACKAGE_UI_DIR.exists():
            shutil.rmtree(PACKAGE_UI_DIR)
        shutil.copytree(UI_BUILD_DIR, PACKAGE_UI_DIR)
        if STANDALONE_UI_BUILD_DIR.exists():
            shutil.copytree(STANDALONE_UI_BUILD_DIR, PACKAGE_UI_DIR / "standalone")
        else:
            self._warn(
                "No standalone UI assets found; rich deliverables will use static HTML fallback."
            )

    def _warn(self, message: str) -> None:
        sys.stderr.write(f"[cognis build] {message}\n")
