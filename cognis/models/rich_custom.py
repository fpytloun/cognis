"""Contract of the `custom` block: agent HTML/CSS/JS in the sandboxed frame.

The block is an explicit exception to the renderer-neutral rule. Its source only
ever runs inside the platform's opaque-origin frame (`custom-frame`), which talks
to the document through a small validated bridge: declared `data` bindings,
declared `params`, declared `actions`, theme tokens and height requests.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, model_validator

from cognis.models.rich_data import ARTIFACT_PATTERN, NAME_PATTERN, Binding, Definition, Query

CUSTOM_BLOCK_TYPE = "custom"
CUSTOM_SOURCE_MAX_BYTES = 64 * 1024
CUSTOM_ARTIFACT_MAX_BYTES = 1024 * 1024
CUSTOM_ARTIFACT_MIME_TYPES = frozenset({"text/html"})
CUSTOM_BLOCKS_MAX = 8
CUSTOM_DATA_MAX_BYTES = 1024 * 1024
CUSTOM_HEIGHT_MIN = 80
CUSTOM_HEIGHT_MAX = 2000
CUSTOM_DEFAULT_HEIGHT = 320
# Platform-served libraries the frame can load by name. Versions and integrity
# hashes are pinned by the viewer that inlines them (ui/src/lib/rich-custom/).
CUSTOM_LIBRARIES = ("chartjs", "d3")
# Images and fonts a block names in `assets`, delivered into the frame as data: URLs
# (the frame CSP allows only data: images and fonts). The type comes from the bytes,
# not the stored MIME type. Mirrored by the asset URL checks in custom_frame.py and
# ui/src/lib/rich-custom/protocol.ts.
CUSTOM_ASSET_MIME_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/avif",
        "image/svg+xml",
        "font/woff2",
    }
)
CUSTOM_ASSET_MAX_BYTES = 1024 * 1024
CUSTOM_ASSETS_MAX_BYTES = 4 * 1024 * 1024
CUSTOM_ASSETS_MAX = 32
_RESERVED_DATA_NAMES = frozenset({"bind", "query"})
CUSTOM_LINK_HOSTS_MAX = 16
# A lowercase DNS name with a dot (no IP literals, ports or wildcards); it also admits its
# subdomains. Mirrored by linkAllowed in ui/src/lib/rich-custom/protocol.ts.
_LINK_HOST = re.compile(
    r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_ASPECT_RATIO = re.compile(r"^([1-9][0-9]?):([1-9][0-9]?)$")


class CustomSourceResponse(Definition):
    """HTML of one declared source artifact, as JSON so it never renders on the API origin."""

    artifact_id: str
    source: str


class CustomAssetResponse(Definition):
    """Bytes of one declared asset as base64 JSON, so it never renders on the API origin."""

    artifact_id: str
    mime_type: str
    data: str


class CustomBlock(Definition):
    """One sandboxed custom view and everything it may read or invoke."""

    type: Literal["custom"]
    title: str = Field(
        min_length=1,
        max_length=120,
        pattern=r"\S",
        description="Accessible name of the frame; also heads the static fallback.",
    )
    source: str | None = Field(
        default=None,
        description=(
            "Inline HTML document or fragment with its CSS and JS, at most 64 KiB. "
            "Runs only in an opaque-origin sandbox with no network."
        ),
    )
    source_artifact: str | None = Field(
        default=None,
        pattern=ARTIFACT_PATTERN,
        description=(
            "Exact revision of a published text/html artifact (at most 1 MiB) instead of "
            "inline source, for larger bundles."
        ),
    )
    height: int | None = Field(
        default=None,
        ge=CUSTOM_HEIGHT_MIN,
        le=CUSTOM_HEIGHT_MAX,
        description="Initial height in CSS pixels; the frame may resize itself afterwards.",
    )
    aspect_ratio: str | None = Field(
        default=None,
        description="Fixed width:height such as '16:9' (between 1:4 and 4:1); ignores resizing.",
    )
    fill: bool = Field(
        default=False,
        exclude_if=lambda value: value is False,
        description=(
            "Fill the viewport below the page bar. Only for the single block of a `pages` page."
        ),
    )
    data: dict[str, Binding | Query] = Field(
        default_factory=dict,
        max_length=8,
        description=(
            "Named bind/query definitions over data_sources, evaluated by the server; the "
            "frame receives only these results and live updates."
        ),
    )
    params: list[str] = Field(
        default_factory=list,
        max_length=24,
        description="Declared document params the frame may read and set.",
    )
    actions: list[str] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Declared actions the frame may run after a click inside it; admission is unchanged."
        ),
    )
    links: list[str] = Field(
        default_factory=list,
        max_length=CUSTOM_LINK_HOSTS_MAX,
        description=(
            "Hosts (with their subdomains) that cognis.openLink(url) may open in a new tab "
            "after a click inside the view, e.g. ['kofio.cz', 'youtube.com']."
        ),
    )
    assets: dict[str, str] = Field(
        default_factory=dict,
        max_length=CUSTOM_ASSETS_MAX,
        description=(
            "Name to exact artifact revision (art_) of a PNG, JPEG, GIF, WebP, AVIF or SVG "
            "image or a WOFF2 font, at most 1 MiB each and 4 MiB per block. The view gets "
            "cognis.assets[name] as a data: URL, CSS var(--cognis-asset-<name>) as url(), "
            "and each font as font-family <name>."
        ),
    )
    libraries: list[Literal["chartjs", "d3"]] = Field(
        default_factory=list,
        max_length=len(CUSTOM_LIBRARIES),
        description="Platform libraries loaded before the source: Chart.js 4 (`Chart`), d3 7 (`d3`).",
    )
    fallback: str | None = Field(
        default=None,
        min_length=1,
        max_length=16_384,
        pattern=r"\S",
        description=(
            "Markdown shown in PDF, HTML and Markdown exports and wherever the frame cannot run."
        ),
    )
    media: dict[str, object] | None = Field(
        default=None, description="Optional fallback image for static exports."
    )
    span: int | None = None
    surface: str | None = None

    @model_validator(mode="after")
    def check_block(self) -> CustomBlock:
        if (self.source is None) == (self.source_artifact is None):
            raise ValueError("exactly one of source or source_artifact is required")
        if self.source is not None:
            if not self.source.strip():
                raise ValueError("source must not be empty")
            if len(self.source.encode("utf-8")) > CUSTOM_SOURCE_MAX_BYTES:
                raise ValueError(
                    f"inline source exceeds {CUSTOM_SOURCE_MAX_BYTES} bytes; "
                    "publish it as a text/html artifact and use source_artifact"
                )
        if sum([self.height is not None, self.aspect_ratio is not None, self.fill]) > 1:
            raise ValueError("use at most one of height, aspect_ratio and fill")
        if self.aspect_ratio is not None:
            match = _ASPECT_RATIO.fullmatch(self.aspect_ratio)
            if match is None or not 0.25 <= int(match[1]) / int(match[2]) <= 4:
                raise ValueError("aspect_ratio must be width:height between 1:4 and 4:1")
        for name in self.data:
            if re.fullmatch(NAME_PATTERN, name) is None or name in _RESERVED_DATA_NAMES:
                raise ValueError(
                    f"data name {name!r} must be a bounded identifier other than bind or query"
                )
        for field, names in (("params", self.params), ("actions", self.actions)):
            if any(re.fullmatch(NAME_PATTERN, name) is None for name in names):
                raise ValueError(f"{field} must list bounded identifiers")
            if len(set(names)) != len(names):
                raise ValueError(f"{field} must not repeat a name")
        for name, artifact_id in self.assets.items():
            if re.fullmatch(NAME_PATTERN, name) is None:
                raise ValueError(f"asset name {name!r} must be a bounded identifier")
            if re.fullmatch(ARTIFACT_PATTERN, artifact_id) is None:
                raise ValueError(f"asset {name!r} must name an exact artifact revision (art_)")
        if len(set(self.libraries)) != len(self.libraries):
            raise ValueError("libraries must not repeat a name")
        if any(_LINK_HOST.fullmatch(host) is None for host in self.links):
            raise ValueError("links must list lowercase host names such as 'example.org'")
        if len(set(self.links)) != len(self.links):
            raise ValueError("links must not repeat a host")
        return self
