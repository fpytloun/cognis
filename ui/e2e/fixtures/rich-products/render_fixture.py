"""Render a Rich fixture through the production standalone shell with synthetic media.

Reads ``{"payload": {...}}`` JSON on stdin. Every media key referenced by the
payload gets a locally drawn PNG (no network, no production artifacts); the
payload is validated by the canonical normalizer before rendering. Prints
``{"hosted": html, "media": {key: data_url}}``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from io import BytesIO
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw

from cognis.models.deliverable import normalize_required_rich_payload
from cognis.rendering.deliverables import render_standalone_shell

# Intrinsic sizes of the production photos the bed fixture mirrors, so cover
# cropping is exercised with the same wide and square ratios.
SIZES = {
    "media_0b84439df4051a9cce505fd9": (1600, 697),
    "media_647bb21ae4314f9de105d4e3": (1400, 1400),
    "media_a9d7e3b20e5d98cb2b298534": (1600, 908),
}


def _media(value: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(value, dict):
        media = value.get("media")
        if isinstance(media, dict) and isinstance(media.get("key"), str):
            found.append(media)
        for item in value.values():
            found.extend(_media(item))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and str(item.get("key", "")).startswith("media_"):
                found.append(item)
            found.extend(_media(item))
    return found


def _image(key: str) -> tuple[bytes, int, int]:
    width, height = SIZES.get(key, (1024, 768))
    hue = int(hashlib.sha256(key.encode()).hexdigest()[:6], 16)
    base = ((hue >> 16) % 120 + 90, (hue >> 8) % 100 + 110, hue % 90 + 120)
    image = Image.new("RGB", (width, height), base)
    draw = ImageDraw.Draw(image)
    # A simple bed silhouette: frame, roof and mattress, centred on the canvas.
    cx, cy, unit = width // 2, height // 2, min(width, height) // 6
    draw.rectangle((cx - 2 * unit, cy - unit // 2, cx + 2 * unit, cy + unit), fill=(245, 236, 220))
    draw.polygon(
        [(cx - 2 * unit, cy - unit // 2), (cx, cy - 2 * unit), (cx + 2 * unit, cy - unit // 2)],
        outline=(90, 60, 40),
        width=max(4, unit // 10),
    )
    draw.rectangle((cx - 2 * unit, cy + unit // 3, cx + 2 * unit, cy + unit), fill=(160, 110, 70))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue(), width, height


def main() -> None:
    """Validate, attach synthetic media and render the standalone shell."""

    payload = json.load(sys.stdin)["payload"]
    normalized, _warnings = normalize_required_rich_payload(payload)
    media: dict[str, str] = {}
    manifest: dict[str, dict[str, Any]] = {}
    for item in _media(normalized["blocks"]):
        key = item["key"]
        if key in manifest:
            continue
        data, width, height = _image(key)
        media[key] = "data:image/png;base64," + base64.b64encode(data).decode()
        manifest[key] = {"mime_type": "image/png", "width": width, "height": height}
    normalized["media_manifest"] = manifest
    row = SimpleNamespace(
        deliverable_id="dlv_rich_products_fixture",
        title=normalized.get("title") or "Fixture",
        format="rich",
        rich_payload=normalized,
        content="Fixture",
    )
    print(
        json.dumps(
            {
                "hosted": render_standalone_shell(
                    row, media_base="/fixture-media", standalone_url="", pdf_url=""
                ),
                "media": media,
            }
        )
    )


if __name__ == "__main__":
    main()
