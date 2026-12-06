"""Cached PDF exports of deliverable revisions, shared by HTTP routes and channels."""

from __future__ import annotations

import asyncio
from typing import Any, cast

from sqlalchemy import update

from cognis.core.content_access import AccessActor, note_contents_access
from cognis.rendering.deliverables import (
    PDF_CACHE_FILENAME,
    deliverable_cache_key,
    render_pdf_bytes,
)
from cognis.store.models import DeliverableRow

_pdf_render_flights: dict[tuple[str, str, str], asyncio.Task[bytes]] = {}


async def cached_deliverable_pdf(
    row: DeliverableRow,
    *,
    artifact_store: Any,
    session_factory: Any,
    params: dict[str, Any] | None = None,
    reader: AccessActor | None = None,
) -> bytes:
    """Return the PDF of one hydrated, already-authorized revision.

    ``reader`` is who a data-backed PDF is served to; its data sources and media count
    as read once the PDF rendered. A cached static PDF cannot tell which media its
    earlier render embedded, so its readers count for the document only.

    Static documents are cached next to their payload and rendered once per cache key
    across concurrent callers. Data-backed documents are rendered for ``params`` each
    time. Raises ``DeliverableRenderError`` when rendering fails.
    """
    if (row.rich_payload or {}).get("data_sources"):
        from cognis.core.deliverable_preview import prepare_deliverable_html

        embedded: list[str] = []
        html = await prepare_deliverable_html(
            row,
            artifact_store=artifact_store,
            session_factory=session_factory,
            require_all=False,
            params=params,
            embedded=embedded,
        )
        pdf = (await render_pdf_bytes(html)).content
        if reader is not None:
            note_contents_access("artifact", embedded, reader)
        return pdf
    namespace, object_id = deliverable_storage_ref(row)
    cache_key = deliverable_cache_key(row)
    if row.pdf_cache_key == cache_key and await artifact_store.async_exists(
        namespace, object_id, PDF_CACHE_FILENAME
    ):
        content, _mime = await artifact_store.async_load(namespace, object_id, PDF_CACHE_FILENAME)
        return cast(bytes, content)
    flight_key = (namespace, object_id, cache_key)
    task = _pdf_render_flights.get(flight_key)
    if task is None:
        task = asyncio.create_task(
            _render_and_cache_pdf(
                row,
                artifact_store=artifact_store,
                session_factory=session_factory,
                cache_key=cache_key,
            )
        )
        _pdf_render_flights[flight_key] = task

        def clear_pdf_flight(
            completed: asyncio.Task[bytes], key: tuple[str, str, str] = flight_key
        ) -> None:
            if _pdf_render_flights.get(key) is completed:
                _pdf_render_flights.pop(key, None)

        task.add_done_callback(clear_pdf_flight)
    return await asyncio.shield(task)


async def _render_and_cache_pdf(
    row: DeliverableRow,
    *,
    artifact_store: Any,
    session_factory: Any,
    cache_key: str,
) -> bytes:
    namespace, object_id = deliverable_storage_ref(row)
    if row.pdf_cache_key == cache_key and await artifact_store.async_exists(
        namespace, object_id, PDF_CACHE_FILENAME
    ):
        content, _mime = await artifact_store.async_load(namespace, object_id, PDF_CACHE_FILENAME)
        return cast(bytes, content)
    from cognis.core.deliverable_preview import prepare_deliverable_html

    html_document = await prepare_deliverable_html(
        row,
        artifact_store=artifact_store,
        session_factory=session_factory,
        require_all=False,
    )
    rendered = await render_pdf_bytes(html_document)
    await artifact_store.async_save(
        namespace, object_id, PDF_CACHE_FILENAME, rendered.content, "application/pdf"
    )
    await update_deliverable_cache_key(session_factory, row.deliverable_id, pdf_cache_key=cache_key)
    row.pdf_cache_key = cache_key
    return rendered.content


async def update_deliverable_cache_key(
    session_factory: Any, deliverable_id: str, **values: Any
) -> None:
    """Persist an export cache key after its bytes were stored."""
    async with session_factory() as session:
        await session.execute(
            update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == deliverable_id)
            .values(**values)
        )
        await session.commit()


async def deliverable_revision_pdf(
    deliverable_id: str, *, artifact_store: Any, session_factory: Any
) -> tuple[bytes, str] | None:
    """Return ``(pdf, filename)`` for one stored revision, or ``None`` when it is gone.

    Callers authorize the revision first. Unlike the download cache, every embedded
    media item must resolve, so a sent copy never silently omits images. Raises
    ``DeliverableRenderError`` when the renderer cannot produce the document and
    ``ValueError`` when media is missing.
    """
    from cognis.artifacts.store import sanitize_artifact_filename
    from cognis.core.deliverable_preview import prepare_deliverable_html
    from cognis.store.deliverable_storage import hydrate_deliverable_payload
    from cognis.store.queries import get_deliverable

    async with session_factory() as session:
        row = await get_deliverable(session, deliverable_id)
    if row is None:
        return None
    await hydrate_deliverable_payload(row, artifact_store)
    html_document = await prepare_deliverable_html(
        row, artifact_store=artifact_store, session_factory=session_factory, require_all=True
    )
    content = (await render_pdf_bytes(html_document)).content
    base = sanitize_artifact_filename(
        str(row.title or "").strip() or f"deliverable-{row.deliverable_id}",
        default=f"deliverable-{row.deliverable_id}",
    )
    return content, base if base.lower().endswith(".pdf") else f"{base}.pdf"


def deliverable_storage_ref(row: DeliverableRow) -> tuple[str, str]:
    """Return the storage namespace and object holding a revision's payload."""
    return (
        row.storage_namespace or "deliverables",
        row.storage_object_id or row.deliverable_id,
    )
