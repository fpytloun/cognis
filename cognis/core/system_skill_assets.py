"""Packaged, version-pinned assets of bundled system skills."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import PurePosixPath
from typing import Any

# Each bundled system skill with assets ships one packaged directory. Every file in
# it, nested paths included, becomes an asset of the skill's seeded version, so a
# changed file changes the version's content hash and bootstrap publishes it.
SYSTEM_SKILL_ASSET_DIRECTORIES: dict[str, Traversable] = {
    "cognis-rich-deliverable": files("cognis.core").joinpath("rich_assets"),
    "cognis-journal": files("cognis.system_skills").joinpath("journal"),
}
# Fixed here, not guessed from the host: the type is part of the version's content hash.
_CONTENT_TYPES = {
    ".json": "application/json",
    ".md": "text/markdown",
    ".py": "text/x-python",
    ".sql": "text/x-sql",
}


def _content_type(filename: str) -> str:
    suffix = PurePosixPath(filename).suffix
    if suffix not in _CONTENT_TYPES:
        raise ValueError(f"System skill asset {filename!r} has no known content type")
    return _CONTENT_TYPES[suffix]


def _walk(directory: Traversable, prefix: str = "") -> Iterator[tuple[str, Traversable]]:
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.is_dir():
            yield from _walk(entry, f"{prefix}{entry.name}/")
        else:
            yield f"{prefix}{entry.name}", entry


def load_system_skill_assets(skill_id: str) -> list[tuple[dict[str, Any], bytes]]:
    """Read a bundled skill's packaged assets; call it off the event loop."""
    directory = SYSTEM_SKILL_ASSET_DIRECTORIES.get(skill_id)
    if directory is None:
        return []
    result = []
    for filename, entry in _walk(directory):
        content = entry.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        result.append(
            (
                {
                    "filename": filename,
                    "content_hash": digest,
                    "size_bytes": len(content),
                    "content_type": _content_type(filename),
                    "artifact_namespace": "skills",
                    "artifact_object_id": f"system-skill-asset-{digest}",
                },
                content,
            )
        )
    return result


async def store_system_skill_assets(artifact_store: Any) -> None:
    """Store immutable packaged bytes before the application admits skill loads."""
    import asyncio

    for skill_id in SYSTEM_SKILL_ASSET_DIRECTORIES:
        for asset, content in await asyncio.to_thread(load_system_skill_assets, skill_id):
            await artifact_store.async_save(
                asset["artifact_namespace"],
                asset["artifact_object_id"],
                asset["filename"],
                content,
                content_type=asset["content_type"],
            )
