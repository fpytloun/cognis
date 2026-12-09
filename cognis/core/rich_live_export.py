"""Live app export of a Rich document: its data and evaluation, run in the browser."""

from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import datetime
from typing import Any

from cognis.core.deliverable_media import (
    action_input_images,
    purpose_documents,
    purpose_images,
    resolve_deliverable_media,
)
from cognis.core.evaluation_runtime import EvaluationError
from cognis.core.rich_data import DOCUMENT_EVALUATION_TIMEOUT_SECONDS, data_service
from cognis.rendering.offline_deliverables import render_live_html
from cognis.rendering.rich_pages import rich_block_roots
from cognis.store.models import AuditLog

# The engine alone is about 13.5 MB of the file.
MAX_LIVE_HTML_BYTES = 64 * 1024 * 1024
# The public OpenStreetMap tiles a reader's browser loads when the exporter opts in; never
# the controller's configured upstream, which may carry credentials or a private host.
OSM_TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
OSM_TILE_ORIGIN = "https://tile.openstreetmap.org"
# What the live viewer reads of an evaluation; actions, custom block data and the
# document's own (unchanged) fields stay out of the file.
_SNAPSHOT_FIELDS = (
    "deliverable_id",
    "source_vector",
    "params",
    "options",
    "invalid_params",
    "default_params",
    "media_manifest",
    "series_colors",
    "evaluated_at",
    "evaluator_version",
)


class LiveExportTooLarge(ValueError):
    """The document's data and media do not fit one live app file."""


def _has_image_column(payload: dict[str, Any]) -> bool:
    def visit(blocks: Any) -> bool:
        return isinstance(blocks, list) and any(
            isinstance(block, dict)
            and (
                (
                    block.get("type") == "data_table"
                    and any(
                        isinstance(column, dict) and column.get("format") == "image"
                        for column in block.get("columns", [])
                    )
                )
                or any(visit(block.get(key)) for key in ("blocks", "children", "items"))
            )
            for block in blocks
        )

    return any(visit(blocks) for blocks, _ in rich_block_roots(payload))


async def build_live_export(
    row: Any,
    *,
    session_factory: Any,
    artifact_store: Any,
    exporter_email: str,
    frozen: bool,
    basemap: bool,
    theme_family: str | None,
) -> tuple[bytes, list[str]]:
    """Render a document as a live app and record the export.

    The caller authorizes the exporter for writing the document. The file contains every
    table of the document's sources, as the evaluation reads them, and the media the
    live viewer may show from them. Returns the file and the artifact revisions it embeds.
    Raises ``EvaluationError`` (``live_export_bound_parameters`` for a binding that
    reads parameters, ``live_export_sources_changed`` when a source changed during the
    export, ``live_export_evaluation_failed`` when the document cannot be evaluated from
    its current sources right now) or ``LiveExportTooLarge``.
    """
    service = data_service(session_factory)
    catalog, plan, sources = await service.live_catalog(row)
    # The reader's identity never enters the file: a tree's home query matches nobody.
    evaluation = await service.evaluate(
        row, {}, timeout=DOCUMENT_EVALUATION_TIMEOUT_SECONDS, last_good=False
    )
    # The snapshot (first paint, bound fields, options, media) must describe the catalog's
    # revisions, so it never takes earlier (last-good) results, and an evaluation that
    # failed as a whole or lost a source is not exported. A block whose own definition
    # fails is exported and fails in the browser too.
    if sorted(source.artifact_id for source in evaluation.source_vector.values()) != sorted(
        sources
    ):
        raise EvaluationError("live_export_sources_changed")
    if any(
        block.status == "unavailable"
        or (block.status == "failed" and block.error != "binding_failed")
        for block in evaluation.blocks.values()
    ):
        raise EvaluationError("live_export_evaluation_failed")
    snapshot = evaluation.model_dump(mode="json", include=set(_SNAPSHOT_FIELDS))
    snapshot["blocks"] = {
        path: block
        for path, block in evaluation.model_dump(mode="json")["blocks"].items()
        if path in plan["blocks"]
    }
    refs = set(plan.pop("refs"))
    async with session_factory() as session:
        grants = {
            "purpose": await purpose_images(session, row, refs),
            "documents": await purpose_documents(session, row, refs),
            # Action uploads show only in a table's image column, as in the live viewer.
            "uploads": await action_input_images(session, row, refs)
            if _has_image_column(row.rich_payload)
            else {},
        }
    keys = {
        *(row.rich_payload.get("media_manifest") or {}),
        *evaluation.media_manifest,
        *(key for items in grants.values() for key in items),
    }
    media: dict[str, str] = {}
    embedded = list(sources)
    total = 0
    for key in sorted(keys):
        async with session_factory() as session:
            resolved = await resolve_deliverable_media(session, artifact_store, row, key)
        if resolved is None:
            continue
        content, item, record = resolved
        total += len(content)
        if total * 4 // 3 > MAX_LIVE_HTML_BYTES:
            raise LiveExportTooLarge
        encoded = await asyncio.to_thread(base64.b64encode, content)
        media[key] = f"data:{item['mime_type']};base64,{encoded.decode('ascii')}"
        embedded.append(record.artifact_id)
    # Milliseconds: every browser parses them, and the engine's clock starts there.
    exported_at = datetime.fromisoformat(evaluation.evaluated_at).isoformat(timespec="milliseconds")
    live = {
        **plan,
        "exported_at": exported_at,
        "frozen": frozen,
        "snapshot": snapshot,
        "media": grants,
        "tiles": OSM_TILES if basemap else None,
    }
    document = await asyncio.to_thread(
        lambda: render_live_html(
            row,
            payload=row.rich_payload,
            live=live,
            media=media,
            catalog=catalog,
            theme_family=theme_family,
            tile_origin=OSM_TILE_ORIGIN if basemap else None,
        ).encode("utf-8")
    )
    if len(document) > MAX_LIVE_HTML_BYTES:
        raise LiveExportTooLarge
    async with session_factory() as session:
        session.add(
            AuditLog(
                log_id=f"audit_{uuid.uuid4().hex[:12]}",
                event_type="deliverable_live_export",
                user_email=exporter_email,
                details={
                    "deliverable_id": row.deliverable_id,
                    "lineage_id": row.lineage_id or row.deliverable_id,
                    "sources": sources,
                    "media": len(media),
                    "bytes": len(document),
                    "frozen": frozen,
                    "basemap": basemap,
                },
            )
        )
        await session.commit()
    return document, embedded
