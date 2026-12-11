"""Author-scoped source artifacts of custom blocks.

A custom block may name an exact `text/html` artifact revision instead of
inline source. Like a data source, it is authorized against the authoring agent
and conversation on every read, never against the viewer, and its bytes reach
the viewer only as JSON text that the viewer hands to the sandboxed frame.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import Any

from cognis.core.rich_sources import resolve_sources
from cognis.models.deliverable import RichPayloadValidationError
from cognis.models.rich_custom import CUSTOM_ARTIFACT_MAX_BYTES, CUSTOM_ARTIFACT_MIME_TYPES
from cognis.rendering.rich_pages import rich_block_roots


class CustomSourceUnavailable(LookupError):
    """The document declares no such source, or its author lost access to it."""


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
    try:
        async with session_factory() as session:
            row = (
                await resolve_sources(
                    session,
                    {"source": {"artifact": artifact_id, "pinned": artifact_id}},
                    owner_email=owner_email,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                )
            )["source"]
    except RichPayloadValidationError as exc:
        raise CustomSourceUnavailable("source artifact is not accessible to the author") from exc
    mime_type = str(row.mime_type).split(";", 1)[0].strip().lower()
    size = int(row.size_bytes or 0)
    if mime_type not in CUSTOM_ARTIFACT_MIME_TYPES or not 0 < size <= CUSTOM_ARTIFACT_MAX_BYTES:
        raise CustomSourceUnavailable(
            f"source artifact must be text/html of 1..{CUSTOM_ARTIFACT_MAX_BYTES} bytes"
        )
    try:
        loaded = await artifact_store.async_load(row.namespace, row.object_id, row.filename)
    except FileNotFoundError as exc:
        raise CustomSourceUnavailable("source artifact bytes are missing") from exc
    content: bytes = loaded[0]
    if len(content) != size or (
        row.content_hash and hashlib.sha256(content).hexdigest() != row.content_hash
    ):
        raise CustomSourceUnavailable("source artifact bytes do not match their metadata")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CustomSourceUnavailable("source artifact is not UTF-8 text") from exc


async def authorize_custom_sources(
    session_factory: Any,
    artifact_store: Any,
    payload: dict[str, Any],
    *,
    owner_email: str,
    agent_id: str | None,
    conversation_id: str | None,
) -> None:
    """Reject a write whose custom source artifacts the author cannot publish."""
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
