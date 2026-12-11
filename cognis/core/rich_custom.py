"""Author-scoped source and asset artifacts of custom blocks.

A custom block may name an exact `text/html` artifact revision instead of
inline source, and exact image and font revisions as `assets`. Like a data
source, each is authorized against the authoring agent and conversation on every
read, never against the viewer, and its bytes reach the viewer only as JSON that
the viewer hands to the sandboxed frame.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import Any

from cognis.core.rich_sources import resolve_sources
from cognis.models.deliverable import RichPayloadValidationError
from cognis.models.rich_custom import (
    CUSTOM_ARTIFACT_MAX_BYTES,
    CUSTOM_ARTIFACT_MIME_TYPES,
    CUSTOM_ASSET_MAX_BYTES,
    CUSTOM_ASSETS_MAX_BYTES,
)
from cognis.rendering.rich_pages import rich_block_roots

# Prologue items an SVG file may start with: XML declaration, comments, doctype.
_PROLOGUE = ((b"<?", b"?>"), (b"<!--", b"-->"), (b"<!", b">"))


def _is_svg(content: bytes) -> bool:
    """Whether the first element after the prologue is `<svg`; one linear pass."""
    head = content[:4096].removeprefix(b"\xef\xbb\xbf")
    position = 0
    while True:
        while head[position : position + 1].isspace():
            position += 1
        for opening, closing in _PROLOGUE:
            if head.startswith(opening, position):
                end = head.find(closing, position + len(opening))
                if end < 0:
                    return False
                position = end + len(closing)
                break
        else:
            after = head[position + 4 : position + 5]
            return head.startswith(b"<svg", position) and (after.isspace() or after in (b">", b"/"))


class CustomSourceUnavailable(LookupError):
    """The document declares no such source or asset, or its author lost access to it."""


def asset_type(content: bytes) -> str | None:
    """The asset type of these bytes by their signature, or None when not supported."""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    if content.startswith(b"wOF2"):
        return "font/woff2"
    if _is_svg(content):
        return "image/svg+xml"
    return None


def custom_blocks(payload: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    """Yield `(block, path)` for every custom block of a payload, in document order."""

    def visit(blocks: list[Any], path: str) -> Iterator[tuple[dict[str, Any], str]]:
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            block_path = f"{path}[{index}]"
            if block.get("type") == "custom":
                yield block, block_path
            for key in ("blocks", "children", "items"):
                if isinstance(block.get(key), list):
                    yield from visit(block[key], f"{block_path}.{key}")

    for blocks, path in rich_block_roots(payload):
        yield from visit(blocks, path)


def custom_source_artifacts(payload: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield `(source_artifact, path)` for every custom block of a payload."""
    for block, path in custom_blocks(payload):
        if isinstance(block.get("source_artifact"), str):
            yield block["source_artifact"], f"{path}.source_artifact"


def custom_asset_artifacts(payload: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield `(artifact_id, path)` for every asset of every custom block of a payload."""
    for block, path in custom_blocks(payload):
        assets = block.get("assets")
        for name, artifact_id in assets.items() if isinstance(assets, dict) else ():
            if isinstance(artifact_id, str):
                yield artifact_id, f"{path}.assets.{name}"


async def _authorized_rows(
    session_factory: Any,
    artifact_ids: list[str],
    *,
    owner_email: str,
    agent_id: str | None,
    conversation_id: str | None,
) -> dict[str, Any]:
    """Authorize exact revisions for the author, as pinned data sources are."""
    if not artifact_ids:
        return {}
    try:
        async with session_factory() as session:
            return await resolve_sources(
                session,
                {ref: {"artifact": ref, "pinned": ref} for ref in artifact_ids},
                owner_email=owner_email,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
    except RichPayloadValidationError as exc:
        raise CustomSourceUnavailable("artifact is not accessible to the author") from exc


async def _load_bytes(artifact_store: Any, row: Any) -> bytes:
    try:
        loaded = await artifact_store.async_load(row.namespace, row.object_id, row.filename)
    except FileNotFoundError as exc:
        raise CustomSourceUnavailable("artifact bytes are missing") from exc
    content: bytes = loaded[0]
    if len(content) != int(row.size_bytes or 0) or (
        row.content_hash and hashlib.sha256(content).hexdigest() != row.content_hash
    ):
        raise CustomSourceUnavailable("artifact bytes do not match their metadata")
    return content


async def load_custom_source(
    session_factory: Any,
    artifact_store: Any,
    artifact_id: str,
    *,
    owner_email: str,
    agent_id: str | None,
    conversation_id: str | None,
) -> str:
    """Authorize one exact revision for the author and return its HTML text."""
    row = (
        await _authorized_rows(
            session_factory,
            [artifact_id],
            owner_email=owner_email,
            agent_id=agent_id,
            conversation_id=conversation_id,
        )
    )[artifact_id]
    mime_type = str(row.mime_type).split(";", 1)[0].strip().lower()
    size = int(row.size_bytes or 0)
    if mime_type not in CUSTOM_ARTIFACT_MIME_TYPES or not 0 < size <= CUSTOM_ARTIFACT_MAX_BYTES:
        raise CustomSourceUnavailable(
            f"source artifact must be text/html of 1..{CUSTOM_ARTIFACT_MAX_BYTES} bytes"
        )
    try:
        return (await _load_bytes(artifact_store, row)).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CustomSourceUnavailable("source artifact is not UTF-8 text") from exc


async def load_custom_assets(
    session_factory: Any,
    artifact_store: Any,
    artifact_ids: list[str],
    *,
    owner_email: str,
    agent_id: str | None,
    conversation_id: str | None,
) -> dict[str, tuple[str, bytes]]:
    """Authorize exact revisions for the author; return `{id: (type, bytes)}`."""
    rows = await _authorized_rows(
        session_factory,
        artifact_ids,
        owner_email=owner_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
    )
    loaded: dict[str, tuple[str, bytes]] = {}
    for artifact_id, row in rows.items():
        if not 0 < int(row.size_bytes or 0) <= CUSTOM_ASSET_MAX_BYTES:
            raise CustomSourceUnavailable(f"asset must be 1..{CUSTOM_ASSET_MAX_BYTES} bytes")
        content = await _load_bytes(artifact_store, row)
        kind = asset_type(content)
        if kind is None:
            raise CustomSourceUnavailable(
                "asset must be a PNG, JPEG, GIF, WebP, AVIF or SVG image or a WOFF2 font"
            )
        loaded[artifact_id] = (kind, content)
    return loaded


async def authorize_custom_sources(
    session_factory: Any,
    artifact_store: Any,
    payload: dict[str, Any],
    *,
    owner_email: str,
    agent_id: str | None,
    conversation_id: str | None,
) -> None:
    """Reject a write whose custom source or asset artifacts the author cannot publish."""
    for block, path in custom_blocks(payload):
        # The payload is already validated: assets map names to art_ IDs.
        assets: dict[str, str] = block.get("assets") or {}
        for name, artifact_id in assets.items():
            try:
                await load_custom_assets(
                    session_factory,
                    artifact_store,
                    [artifact_id],
                    owner_email=owner_email,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                )
            except CustomSourceUnavailable as exc:
                raise RichPayloadValidationError(
                    reason="custom_asset_unavailable",
                    path=f"{path}.assets.{name}",
                    expected=(
                        "published PNG, JPEG, GIF, WebP, AVIF or SVG image or WOFF2 font of at "
                        f"most {CUSTOM_ASSET_MAX_BYTES} bytes accessible to the authoring agent "
                        f"and conversation: {exc}"
                    ),
                ) from exc
        total = await _declared_size(session_factory, list(assets.values()))
        if total > CUSTOM_ASSETS_MAX_BYTES:
            raise RichPayloadValidationError(
                reason="custom_assets_too_large",
                path=f"{path}.assets",
                expected=f"assets of one block of at most {CUSTOM_ASSETS_MAX_BYTES} bytes together",
            )
    for artifact_id, path in custom_source_artifacts(payload):
        try:
            await load_custom_source(
                session_factory,
                artifact_store,
                artifact_id,
                owner_email=owner_email,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
        except CustomSourceUnavailable as exc:
            raise RichPayloadValidationError(
                reason="custom_source_unavailable",
                path=path,
                expected=(
                    "published text/html artifact (UTF-8, at most "
                    f"{CUSTOM_ARTIFACT_MAX_BYTES} bytes) accessible to the authoring agent "
                    f"and conversation: {exc}"
                ),
            ) from exc


async def _declared_size(session_factory: Any, artifact_ids: list[str]) -> int:
    """Bytes the viewer delivers: an artifact named twice is delivered twice."""
    import sqlalchemy as sa

    from cognis.store.models import ArtifactRecordRow

    if not artifact_ids:
        return 0
    async with session_factory() as session:
        rows = await session.execute(
            sa.select(ArtifactRecordRow.artifact_id, ArtifactRecordRow.size_bytes).where(
                ArtifactRecordRow.artifact_id.in_(set(artifact_ids))
            )
        )
        sizes: dict[str, int] = {artifact_id: size for artifact_id, size in rows.tuples()}
    return sum(sizes.get(artifact_id, 0) for artifact_id in artifact_ids)


async def document_custom_asset(
    session_factory: Any, artifact_store: Any, row: Any, artifact_id: str
) -> tuple[str, bytes]:
    """Return `(type, bytes)` of a declared custom asset of an already authorized document."""
    payload = getattr(row, "rich_payload", None) or {}
    if artifact_id not in {ref for ref, _path in custom_asset_artifacts(payload)}:
        raise CustomSourceUnavailable("the document declares no such custom asset")
    return (
        await load_custom_assets(
            session_factory,
            artifact_store,
            [artifact_id],
            owner_email=row.author_email or row.owner_email,
            agent_id=row.author_agent_id or row.owner_agent_id,
            conversation_id=row.conversation_id,
        )
    )[artifact_id]


async def document_custom_source(
    session_factory: Any, artifact_store: Any, row: Any, artifact_id: str
) -> str:
    """Return a declared custom source of an already authorized document."""
    payload = getattr(row, "rich_payload", None) or {}
    if artifact_id not in {ref for ref, _path in custom_source_artifacts(payload)}:
        raise CustomSourceUnavailable("the document declares no such custom source")
    return await load_custom_source(
        session_factory,
        artifact_store,
        artifact_id,
        owner_email=row.author_email or row.owner_email,
        agent_id=row.author_agent_id or row.owner_agent_id,
        conversation_id=row.conversation_id,
    )
