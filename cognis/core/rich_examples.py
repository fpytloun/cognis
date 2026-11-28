"""Packaged, version-pinned authoring examples for the Rich skill."""

from __future__ import annotations

import hashlib
from importlib.resources import files
from typing import Any

FILENAMES = (
    "report.rich.json",
    "dashboard.rich.json",
    "pulse.rich.json",
    "rich-examples.md",
    "data-dashboard.md",
    "custom-block.md",
)


def load_rich_skill_assets() -> list[tuple[dict[str, Any], bytes]]:
    """Read packaged assets off the event loop before seeding metadata."""
    result = []
    for filename in FILENAMES:
        content = files("cognis.core").joinpath("rich_assets", filename).read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        result.append(
            (
                {
                    "filename": filename,
                    "content_hash": digest,
                    "size_bytes": len(content),
                    "content_type": "application/json"
                    if filename.endswith(".json")
                    else "text/markdown",
                    "artifact_namespace": "skills",
                    "artifact_object_id": f"rich-example-{digest}",
                },
                content,
            )
        )
    return result


async def store_rich_skill_assets(artifact_store: Any) -> None:
    """Store immutable packaged bytes before the application admits skill loads."""
    import asyncio

    for asset, content in await asyncio.to_thread(load_rich_skill_assets):
        await artifact_store.async_save(
            asset["artifact_namespace"],
            asset["artifact_object_id"],
            asset["filename"],
            content,
            content_type=asset["content_type"],
        )
