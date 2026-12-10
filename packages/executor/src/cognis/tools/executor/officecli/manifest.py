"""Pinned OfficeCLI compatibility manifest."""

from __future__ import annotations

import platform
from dataclasses import dataclass
from typing import Any

# Renovate updates the version and every asset digest below in one PR.
# renovate: datasource=github-release-attachments depName=iOfficeAI/OfficeCLI
OFFICECLI_CERTIFIED_VERSION = "v1.0.164"
OFFICECLI_RELEASE_BASE = (
    "https://github.com/iOfficeAI/OfficeCLI/releases/download/" + OFFICECLI_CERTIFIED_VERSION
)


@dataclass(frozen=True)
class OfficeCliAsset:
    platform_key: str
    filename: str
    sha256: str
    url: str


OFFICECLI_ASSETS: dict[str, OfficeCliAsset] = {
    "linux-x64": OfficeCliAsset(
        platform_key="linux-x64",
        filename="officecli-linux-x64",
        # renovate: datasource=github-release-attachments depName=iOfficeAI/OfficeCLI digestVersion=v1.0.164
        sha256="5454cafbe0b923c20f2869e72ec8a01783f523e697e73726bf9f61b1a039fdcd",
        url=f"{OFFICECLI_RELEASE_BASE}/officecli-linux-x64",
    ),
    "linux-arm64": OfficeCliAsset(
        platform_key="linux-arm64",
        filename="officecli-linux-arm64",
        # renovate: datasource=github-release-attachments depName=iOfficeAI/OfficeCLI digestVersion=v1.0.164
        sha256="842e35581e9e5936e23e4f0bb5f458c4a92afe84d2a37462d536d5f75ea06c2a",
        url=f"{OFFICECLI_RELEASE_BASE}/officecli-linux-arm64",
    ),
    "darwin-arm64": OfficeCliAsset(
        platform_key="darwin-arm64",
        filename="officecli-mac-arm64",
        # renovate: datasource=github-release-attachments depName=iOfficeAI/OfficeCLI digestVersion=v1.0.164
        sha256="b4d2c7d9c331d898a9bc49e25e74d793862f24a8f863f9c5f4675e4c7592fce5",
        url=f"{OFFICECLI_RELEASE_BASE}/officecli-mac-arm64",
    ),
    "darwin-x64": OfficeCliAsset(
        platform_key="darwin-x64",
        filename="officecli-mac-x64",
        # renovate: datasource=github-release-attachments depName=iOfficeAI/OfficeCLI digestVersion=v1.0.164
        sha256="1a48d9e3cc666a0650bb321acb158187054dc38377e2cb7262ae87656b85cf77",
        url=f"{OFFICECLI_RELEASE_BASE}/officecli-mac-x64",
    ),
}

OFFICECLI_CERTIFIED_CAPABILITIES: dict[str, Any] = {
    "version": OFFICECLI_CERTIFIED_VERSION,
    "formats": ["docx", "xlsx", "pptx"],
    "tools": [
        "office_read",
        "office_get",
        "office_query",
        "office_validate",
        "office_render",
        "office_create",
        "office_patch",
    ],
    "read_views": ["outline", "stats", "issues", "text", "annotated", "html", "json"],
    "render_views": ["html", "screenshot", "svg", "pdf", "forms"],
    "verbs": ["create", "view", "get", "query", "validate", "add", "set", "remove"],
}


def normalize_platform(system: str | None = None, machine: str | None = None) -> str | None:
    os_name = (system or platform.system()).lower()
    arch = (machine or platform.machine()).lower()
    if arch in {"x86_64", "amd64"}:
        arch_key = "x64"
    elif arch in {"aarch64", "arm64"}:
        arch_key = "arm64"
    else:
        return None
    if os_name == "linux":
        return f"linux-{arch_key}"
    if os_name == "darwin":
        return f"darwin-{arch_key}"
    return None


def certified_asset_for_platform(platform_key: str | None = None) -> OfficeCliAsset | None:
    return OFFICECLI_ASSETS.get(platform_key or normalize_platform() or "")


def certified_capabilities_for_version(version: str | None) -> dict[str, Any] | None:
    if version == OFFICECLI_CERTIFIED_VERSION:
        return dict(OFFICECLI_CERTIFIED_CAPABILITIES)
    return None


def certified_tool_names(version: str | None = OFFICECLI_CERTIFIED_VERSION) -> set[str]:
    capabilities = certified_capabilities_for_version(version)
    if not capabilities:
        return set()
    return set(capabilities["tools"])
