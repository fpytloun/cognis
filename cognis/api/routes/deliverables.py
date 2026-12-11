"""Deliverable retrieval and standalone export API routes."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from cognis.api.chat_v2.schemas import ChatSnapshot, ChatSyncResponse, TimelineBackfillResponse
from cognis.api.chat_v2.sync import (
    BACKFILL_DEFAULT_LIMIT,
    BACKFILL_MAX_LIMIT,
    BACKFILL_MIN_LIMIT,
    SYNC_DEFAULT_LIMIT,
    SYNC_MAX_LIMIT,
    SYNC_MIN_LIMIT,
)
from cognis.api.common import (
    api_exception,
    forbid_mutation_for_viewer,
    require_current_user,
    unavailable_content_exception,
)
from cognis.api.models import (
    DeliverableResponse,
    DeliverableRevisionsResponse,
    DeliverableRevisionSummary,
)
from cognis.api.serializers import deliverable_to_response
from cognis.api.user_preferences import theme_family_for_user
from cognis.core.content_access import AccessActor, note_content_access, note_contents_access
from cognis.core.content_refs import (
    get_deliverable_ref_unscoped,
    task_for_step_run,
)
from cognis.core.deliverable_icon import deliverable_icon
from cognis.core.deliverable_links import (
    DEFAULT_DELIVERABLE_SHARE_TTL_SECONDS,
    DeliverableShareUnavailable,
    signed_deliverable_view_link,
    verify_deliverable_share_token,
)
from cognis.core.deliverable_media import authorized_media_item, load_media_item
from cognis.core.deliverable_pdf import (
    cached_deliverable_pdf,
    deliverable_storage_ref,
    update_deliverable_cache_key,
)
from cognis.core.deliverable_reads import readable_deliverables
from cognis.core.evaluation_runtime import LIVE_EXPORT_BOUND_PARAMETERS, EvaluationError
from cognis.core.feedback.primitives import Actor
from cognis.core.image_variants import downscaled_image, pdf_first_page
from cognis.core.rich_data import (
    DOCUMENT_EVALUATION_TIMEOUT_SECONDS,
    data_service,
    evaluated_payload,
    for_viewer,
)
from cognis.models.document_chat import DocumentChatMessageRequest, DocumentChatState
from cognis.models.rich_actions import (
    ActionFileRef,
    ActionRunRequest,
    ActionRunResponse,
    ActionRunsResponse,
)
from cognis.models.rich_custom import CustomAssetResponse, CustomSourceResponse
from cognis.models.rich_data import (
    DeliverableDataResponse,
    RichDefinitionResponse,
    WatchDocument,
)
from cognis.models.rich_details import RichDetailsResponse
from cognis.rendering.deliverables import (
    HTML_CACHE_FILENAME,
    DeliverableRenderError,
    _markdown_headings,
    deliverable_cache_key,
    render_standalone_html,
    render_standalone_shell,
)
from cognis.rendering.offline_deliverables import render_offline_html
from cognis.rendering.render_worker import RenderWorkerError
from cognis.rendering.rich_video import VIDEO_PLAYER_ORIGINS
from cognis.rendering.rich_visuals import MediaReference, ResolvedMedia
from cognis.store.content_liveness import deliverable_row_is_readable
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.document_people import person_may_read_document
from cognis.store.document_visibility import unmanaged_deliverable_clause
from cognis.store.models import DELIVERABLE_LIVE_STATUSES, DeliverableRow
from cognis.store.queries import (
    deliverable_lineage_key,
    disabled_user_emails,
    get_conversation,
    get_deliverable,
    get_deliverable_lineage_head,
    get_deliverable_lineage_summary,
    list_deliverable_lineage,
)
from cognis.ui_assets import resolve_standalone_asset, resolve_standalone_manifest

router = APIRouter(prefix="/api/v1/deliverables", tags=["deliverables"])
logger = logging.getLogger(__name__)

# Widths offered to `srcset`; a fixed set keeps cached variants few.
MEDIA_VARIANT_WIDTHS = (160, 320, 640, 960, 1280, 1920)


@router.post("/{deliverable_id}/actions/{name}/uploads/{input_name}", response_model=ActionFileRef)
async def upload_action(
    deliverable_id: str,
    name: str,
    input_name: str,
    request: Request,
    idempotency_key: str = Query(min_length=1, max_length=128),
    filename: str = Query(min_length=1, max_length=240),
    slot: int = Query(default=0, ge=0, le=9),
) -> ActionFileRef:
    from cognis.api.action_uploads import upload_action_file

    actor = Actor.user(require_current_user(request).email)
    actions = request.app.state.rich_actions
    return await upload_action_file(
        request,
        actions,
        actor,
        await actions.subject(actor, deliverable_id),
        deliverable_id,
        name,
        input_name,
        idempotency_key,
        filename,
        slot,
    )


@router.get("/{deliverable_id}/action-runs/{run_id}/files/{artifact_id}")
async def action_file(
    deliverable_id: str,
    run_id: str,
    artifact_id: str,
    request: Request,
) -> dict[str, str]:
    from cognis.core.rich_actions import RichActions

    actor = Actor.user(require_current_user(request).email)
    actions: RichActions = request.app.state.rich_actions
    return await actions.file_url(
        actor, await actions.subject(actor, deliverable_id), run_id, artifact_id
    )


@router.post("/{deliverable_id}/actions/{name}/runs", response_model=ActionRunResponse)
async def run_action(
    deliverable_id: str, name: str, payload: ActionRunRequest, request: Request
) -> ActionRunResponse:
    """Run a published action as its owner, including for account-level viewers."""
    actor = Actor.user(require_current_user(request).email)
    from cognis.core.rich_actions import RichActions

    actions: RichActions = request.app.state.rich_actions
    subject_id = await actions.subject(actor, deliverable_id)
    return await actions.run(actor, subject_id, deliverable_id, name, payload)


@router.get("/{deliverable_id}/action-runs", response_model=ActionRunsResponse)
async def action_runs(deliverable_id: str, request: Request) -> ActionRunsResponse:
    """Read the retained action audit under current document access."""
    actor = Actor.user(require_current_user(request).email)
    from cognis.core.rich_actions import RichActions

    actions: RichActions = request.app.state.rich_actions
    return await actions.list(actor, await actions.subject(actor, deliverable_id))


@router.get("/{deliverable_id}/action-runs/{run_id}", response_model=ActionRunResponse)
async def action_run(deliverable_id: str, run_id: str, request: Request) -> ActionRunResponse:
    actor = Actor.user(require_current_user(request).email)
    from cognis.core.rich_actions import RichActions

    actions: RichActions = request.app.state.rich_actions
    return await actions.get(actor, await actions.subject(actor, deliverable_id), run_id)


@router.get("/{deliverable_id}/chat", response_model=DocumentChatState)
async def document_chat_state(deliverable_id: str, request: Request) -> DocumentChatState:
    """The reader's embedded chat for this document, without creating it."""
    from cognis.core.document_chat import DocumentChat

    actor = Actor.user(require_current_user(request).email)
    actions = request.app.state.rich_actions
    chat: DocumentChat = request.app.state.document_chat
    return await chat.state(actor, await actions.subject(actor, deliverable_id))


@router.post("/{deliverable_id}/chat/messages", response_model=DocumentChatState)
async def send_document_chat_message(
    deliverable_id: str, payload: DocumentChatMessageRequest, request: Request
) -> DocumentChatState:
    """Send one reader message; permission is the same as running the document's actions."""
    from cognis.core.document_chat import DocumentChat

    actor = Actor.user(require_current_user(request).email)
    actions = request.app.state.rich_actions
    chat: DocumentChat = request.app.state.document_chat
    return await chat.send(
        actor, await actions.subject(actor, deliverable_id), deliverable_id, payload
    )


async def _reader_conversation(request: Request, deliverable_id: str) -> Any:
    from cognis.core.document_chat import DocumentChat

    actor = Actor.user(require_current_user(request).email)
    actions = request.app.state.rich_actions
    chat: DocumentChat = request.app.state.document_chat
    conversation = await chat.reader_conversation(
        actor, await actions.subject(actor, deliverable_id)
    )
    if conversation is None:
        raise api_exception(404, "not_found", "No chat yet")
    return conversation


@router.get("/{deliverable_id}/chat/snapshot", response_model=ChatSnapshot)
async def document_chat_snapshot(deliverable_id: str, request: Request) -> ChatSnapshot:
    """The reader's chat as a Chat v2 snapshot, for the panel's timeline."""
    from cognis.api.document_chat_timeline import reader_errors, reader_snapshot

    conversation = await _reader_conversation(request, deliverable_id)
    with reader_errors():
        return await reader_snapshot(request.app, conversation)


@router.get("/{deliverable_id}/chat/sync", response_model=ChatSyncResponse)
async def document_chat_sync(
    deliverable_id: str,
    request: Request,
    cursor: str,
    limit: int = Query(default=SYNC_DEFAULT_LIMIT, ge=SYNC_MIN_LIMIT, le=SYNC_MAX_LIMIT),
) -> ChatSyncResponse:
    """Chat v2 updates of the reader's chat after ``cursor``."""
    from cognis.api.document_chat_timeline import reader_errors, reader_sync

    conversation = await _reader_conversation(request, deliverable_id)
    with reader_errors():
        return await reader_sync(request.app, conversation, cursor=cursor, limit=limit)


@router.get("/{deliverable_id}/chat/timeline", response_model=TimelineBackfillResponse)
async def document_chat_timeline(
    deliverable_id: str,
    request: Request,
    before: str | None = None,
    limit: int = Query(
        default=BACKFILL_DEFAULT_LIMIT, ge=BACKFILL_MIN_LIMIT, le=BACKFILL_MAX_LIMIT
    ),
) -> TimelineBackfillResponse:
    """An older page of the reader's chat, for scrollback."""
    from cognis.api.document_chat_timeline import reader_backfill, reader_errors

    conversation = await _reader_conversation(request, deliverable_id)
    with reader_errors():
        return await reader_backfill(request.app, conversation, before=before, limit=limit)


DEFAULT_SHARE_TTL_SECONDS = DEFAULT_DELIVERABLE_SHARE_TTL_SECONDS
MAX_SINGLE_HTML_BYTES = 32 * 1024 * 1024
STANDALONE_CSP = (
    # Popups let links (and cognis.openLink) open in a new, unsandboxed tab; the custom
    # block's own frame still has no popups.
    "sandbox allow-scripts allow-same-origin allow-downloads allow-popups "
    "allow-popups-to-escape-sandbox; default-src 'none'; "
    "script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "img-src 'self' data:; font-src 'self' data:; media-src 'self' data:; "
    # The custom block sandbox, which applies its own opaque-origin CSP, and the video
    # block's privacy-enhanced players.
    f"frame-src 'self' {' '.join(VIDEO_PLAYER_ORIGINS)}"
)
STATIC_CSP = (
    "sandbox allow-scripts allow-same-origin allow-downloads; default-src 'none'; "
    "connect-src 'self'; img-src 'self' data:; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; font-src data:; media-src data:;"
)


@router.get("/s/{token}")
async def short_public_deliverable_view(token: str) -> RedirectResponse:
    """Redirect a bounded signed URL to the public standalone view."""

    return RedirectResponse(
        url=f"/api/v1/deliverables/share/{quote(token, safe='')}/view",
        status_code=307,
    )


@router.get("/standalone-assets/{asset_path:path}")
async def standalone_deliverable_asset(asset_path: str) -> FileResponse:
    """Serve one hashed standalone bundle asset without session authentication."""

    asset = resolve_standalone_asset(asset_path)
    if asset is None:
        raise api_exception(404, "not_found", "Standalone deliverable asset not found")
    return FileResponse(
        asset,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/custom-frame")
async def custom_block_frame(request: Request) -> Response:
    """Serve the static custom block sandbox; it holds no document data or credential."""
    from cognis.rendering.custom_frame import (
        CUSTOM_FRAME_CSP,
        CUSTOM_FRAME_ETAG,
        CUSTOM_FRAME_HTML,
    )

    headers = {
        "Cache-Control": "public, max-age=300",
        "Content-Security-Policy": CUSTOM_FRAME_CSP,
        "ETag": CUSTOM_FRAME_ETAG,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-DNS-Prefetch-Control": "off",
    }
    if request.headers.get("if-none-match") == CUSTOM_FRAME_ETAG:
        return Response(status_code=304, headers=headers)
    return Response(CUSTOM_FRAME_HTML, media_type="text/html; charset=utf-8", headers=headers)


async def _custom_source_response(
    request: Request, row: DeliverableRow, artifact_id: str
) -> CustomSourceResponse:
    from cognis.core.rich_custom import CustomSourceUnavailable, document_custom_source

    try:
        source = await document_custom_source(
            request.app.state.session_factory, request.app.state.artifact_store, row, artifact_id
        )
    except CustomSourceUnavailable as exc:
        raise api_exception(404, "not_found", "Custom block source unavailable") from exc
    note_content_access("artifact", artifact_id, _reader(request))
    return CustomSourceResponse(artifact_id=artifact_id, source=source)


async def _custom_asset_response(
    request: Request, row: DeliverableRow, artifact_id: str, reader: AccessActor
) -> CustomAssetResponse:
    import base64

    from cognis.core.rich_custom import CustomSourceUnavailable, document_custom_asset

    try:
        mime_type, content = await document_custom_asset(
            request.app.state.session_factory, request.app.state.artifact_store, row, artifact_id
        )
    except CustomSourceUnavailable as exc:
        raise api_exception(404, "not_found", "Custom block asset unavailable") from exc
    note_content_access("artifact", artifact_id, reader)
    return CustomAssetResponse(
        artifact_id=artifact_id,
        mime_type=mime_type,
        data=base64.b64encode(content).decode("ascii"),
    )


@router.get("/{deliverable_id}", response_model=DeliverableResponse)
async def deliverable_detail(
    request: Request,
    deliverable_id: str,
    accessor_conversation_id: str | None = None,
) -> DeliverableResponse:
    """Return a conversation-scoped deliverable available to the current user."""

    row = await _authorized_deliverable(
        request,
        deliverable_id,
        accessor_conversation_id=accessor_conversation_id,
        allow_unscoped_ref=False,
    )
    async with request.app.state.session_factory() as session:
        lineage = await get_deliverable_lineage_summary(session, row)
    return deliverable_to_response(row, lineage=lineage)


def _data_params(request: Request) -> dict[str, Any]:
    try:
        text = request.query_params.get("params", "{}")
        if len(text) > 8192:
            raise ValueError
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, TypeError) as exc:
        raise api_exception(422, "invalid_parameters", "Invalid dashboard parameters") from exc


def _data_page(request: Request) -> str | None:
    """The one `pages` page a viewer shows; omitted evaluates the whole document."""
    page = request.query_params.get("page")
    if page is not None and len(page) > 64:
        raise api_exception(422, "invalid_page", "Invalid dashboard page")
    return page


async def _data_response(
    request: Request,
    row: DeliverableRow,
    *,
    can_edit: bool = False,
    can_export_live: bool = False,
    viewer_email: str | None = None,
) -> Response:
    try:
        result = await data_service(request.app.state.session_factory).evaluate(
            row, _data_params(request), page=_data_page(request), viewer_email=viewer_email
        )
        result = for_viewer(result, request.query_params.get("choices") == "shared")
    except EvaluationError as exc:
        status = 422 if str(exc) in {"invalid_parameters", "invalid_page"} else 503
        raise api_exception(status, str(exc), "Dashboard evaluation failed") from exc
    note_contents_access(
        "artifact",
        (source.artifact_id for source in result.source_vector.values()),
        _reader(request),
    )
    body = result.model_dump_json().encode()
    etag = '"' + hashlib.sha256(body).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    headers["X-Rich-Can-Edit"] = "true" if can_edit else "false"
    headers["X-Rich-Can-Export-Live"] = "true" if can_export_live else "false"
    fresh = all(block.status in {"fresh", "empty"} for block in result.blocks.values())
    if fresh and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@router.get("/{deliverable_id}/details", response_model=RichDetailsResponse)
async def deliverable_details(
    request: Request,
    deliverable_id: str,
    include_source: bool = False,
    accessor_conversation_id: str | None = None,
) -> RichDetailsResponse:
    """Return dependency metadata filtered for this document reader."""
    from cognis.core.rich_details import rich_details

    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        details = await rich_details(
            session,
            row,
            viewer_email=user.email,
            include_source=include_source,
            allow_edit=user.role != "viewer",
        )
    if all(entry.artifact_id for entry in details.data):
        try:
            result = await data_service(request.app.state.session_factory).evaluate(
                row, _data_params(request), page=_data_page(request)
            )
        except EvaluationError as exc:
            if str(exc) != "invalid_page":
                raise
            raise api_exception(422, "invalid_page", "Invalid dashboard page") from exc
        details.errors = {
            address: re.sub(r"art_[0-9a-f]{32}", "[artifact reference]", block.diagnostic)
            for address, block in result.blocks.items()
            if block.diagnostic
        }
    return details


@router.get("/share/{token}/details", response_model=RichDetailsResponse)
async def public_deliverable_details(request: Request, token: str) -> RichDetailsResponse:
    """Share links never confer artifact or source authority."""
    from cognis.core.rich_details import rich_details

    row = await _shared_deliverable(request, token)
    async with request.app.state.session_factory() as session:
        return await rich_details(session, row, viewer_email=None)


@router.get("/{deliverable_id}/data", response_model=DeliverableDataResponse)
async def deliverable_data(
    request: Request,
    deliverable_id: str,
    accessor_conversation_id: str | None = None,
) -> Response:
    """Evaluate only stored definitions after current deliverable authorization."""
    row = await _authorized_deliverable(
        request,
        deliverable_id,
        accessor_conversation_id=accessor_conversation_id,
    )
    from cognis.core.rich_details import person_may_edit

    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        writer = await person_may_edit(session, row, user.email, allow_edit=user.role != "viewer")
    return await _data_response(
        request,
        row,
        can_edit=row.owner_email == user.email,
        can_export_live=writer,
        viewer_email=user.email,
    )


def _contains_map(row: DeliverableRow) -> bool:
    from cognis.rendering.rich_pages import rich_block_roots

    if row.format != "rich" or not isinstance(row.rich_payload, dict):
        return False

    def visit(value: Any) -> bool:
        if isinstance(value, list):
            return any(visit(item) for item in value)
        if isinstance(value, dict):
            if value.get("type") == "map":
                return True
            if any(visit(value.get(key)) for key in ("blocks", "children")):
                return True
            return value.get("type") in {"accordion", "gallery", "modal", "tabs"} and visit(
                value.get("items")
            )
        return False

    return any(visit(blocks) for blocks, _ in rich_block_roots(row.rich_payload))


async def _map_tile_response(
    request: Request, row: DeliverableRow, z: int, x: int, y: int, *, expires_at: int | None = None
) -> Response:
    service = request.app.state.map_tiles
    if not service.template:
        raise api_exception(404, "map_tiles_disabled", "Map tiles are disabled")
    if not _contains_map(row) or not (0 <= z <= 19 and 0 <= x < 2**z and 0 <= y < 2**z):
        raise api_exception(404, "not_found", "Map tile not found")

    async def wait_for_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    fetch = asyncio.create_task(service.get(z, x, y))
    # The watcher is never cancelled: Starlette's middleware receive waits for the response
    # to be sent and would deadlock a cancelled watcher; it ends on its own once it is sent.
    disconnect = asyncio.create_task(wait_for_disconnect())
    disconnect.add_done_callback(lambda task: task.cancelled() or task.exception())
    try:
        done, _ = await asyncio.wait((fetch, disconnect), return_when=asyncio.FIRST_COMPLETED)
        # A reader that left releases its waiter, so a tile nobody awaits drops before upstream.
        if disconnect in done and disconnect.exception() is None:
            return Response(status_code=499, headers={"Cache-Control": "no-store"})
        tile = await fetch
    finally:
        if not fetch.done():
            fetch.cancel()
            await asyncio.gather(fetch, return_exceptions=True)
    if tile.status != 200:
        return Response(status_code=tile.status, headers={"Cache-Control": "no-store"})
    max_age = 86400 if expires_at is None else max(0, min(60, expires_at - int(time.time())))
    return Response(
        tile.content,
        media_type=tile.content_type,
        headers={
            "Cache-Control": f"private, max-age={max_age}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{deliverable_id}/map-tiles/{z}/{x}/{y}.png")
async def deliverable_map_tile(
    request: Request,
    deliverable_id: str,
    z: int,
    x: int,
    y: int,
    accessor_conversation_id: str | None = None,
) -> Response:
    """Fetch a tile only for an authorized Rich map."""
    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    return await _map_tile_response(request, row, z, x, y)


@router.get("/share/{token}/map-tiles/{z}/{x}/{y}.png")
async def public_deliverable_map_tile(
    request: Request, token: str, z: int, x: int, y: int
) -> Response:
    """Fetch a tile for a currently valid shared Rich map."""
    try:
        deliverable_id, expires_at = verify_deliverable_share_token(
            request.app.state.artifact_store, token
        )
    except DeliverableShareUnavailable as exc:
        raise api_exception(404, "not_found", str(exc)) from exc
    row = await _public_deliverable(request, deliverable_id)
    response = await _map_tile_response(request, row, z, x, y, expires_at=expires_at)
    try:
        verify_deliverable_share_token(request.app.state.artifact_store, token)
    except DeliverableShareUnavailable as exc:
        raise api_exception(404, "not_found", str(exc)) from exc
    return response


class RichDefaultsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    params: dict[str, Any] = Field(max_length=24)


@router.post("/{deliverable_id}/defaults", response_model=DeliverableResponse)
async def save_rich_defaults(
    request: Request,
    deliverable_id: str,
    body: RichDefaultsRequest,
    accessor_conversation_id: str | None = None,
) -> DeliverableResponse:
    """An owner can publish declared parameter values, never arbitrary definitions."""
    from cognis.core.artifact_revisions import ContentActor
    from cognis.core.deliverable_authoring import resolve_deliverable_authoring
    from cognis.core.deliverable_writes import write_deliverable_document

    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    if row.owner_email != user.email:
        raise api_exception(403, "forbidden", "Only the document owner can save defaults")
    if row.rich_payload is None or row.conversation_id is None:
        raise api_exception(
            422,
            "invalid_document",
            "Defaults require a Rich document with an authoring conversation",
        )
    result = await data_service(request.app.state.session_factory).evaluate(
        row, body.params, strict=True, timeout=DOCUMENT_EVALUATION_TIMEOUT_SECONDS
    )
    if result.invalid_params:
        raise api_exception(422, "invalid_parameters", "Selected options are unavailable")
    payload = copy.deepcopy(row.rich_payload)
    for name in body.params:
        payload["params"][name]["default"] = result.params[name]
    authoring = await resolve_deliverable_authoring(
        {"action": "rich", "payload": payload, "supersedes": row.deliverable_id},
        session_factory=request.app.state.session_factory,
        artifact_store=request.app.state.artifact_store,
        owner_email=user.email,
        agent_id=row.author_agent_id or row.owner_agent_id,
        conversation_id=row.conversation_id,
    )
    revised = await write_deliverable_document(
        session_factory=request.app.state.session_factory,
        artifact_store=request.app.state.artifact_store,
        actor=ContentActor(
            user.email,
            row.author_agent_id or row.owner_agent_id,
            row.conversation_id,
            row.session_id,
        ),
        turn_id=None,
        step_run_id=row.step_run_id,
        authoring=authoring,
    )
    return deliverable_to_response(revised)


@router.get("/share/{token}/data", response_model=DeliverableDataResponse)
async def public_deliverable_data(request: Request, token: str) -> Response:
    row = await _shared_deliverable(request, token)
    return await _data_response(request, row)


@router.get("/{deliverable_id}/custom-sources/{artifact_id}", response_model=CustomSourceResponse)
async def deliverable_custom_source(
    request: Request,
    deliverable_id: str,
    artifact_id: str,
    accessor_conversation_id: str | None = None,
) -> CustomSourceResponse:
    """Return a declared custom block source, authorized for the reader and the author."""
    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    # The source bytes are read with the author's authority, so a conversation scope only
    # opens the owner's own unpublished output; other readers keep the unscoped rule.
    if accessor_conversation_id and row.owner_email != require_current_user(request).email:
        row = await _authorized_deliverable(request, deliverable_id)
    return await _custom_source_response(request, row, artifact_id)


@router.get("/share/{token}/custom-sources/{artifact_id}", response_model=CustomSourceResponse)
async def public_deliverable_custom_source(
    request: Request, token: str, artifact_id: str
) -> CustomSourceResponse:
    row = await _shared_deliverable(request, token)
    return await _custom_source_response(request, row, artifact_id)


@router.get("/{deliverable_id}/custom-assets/{artifact_id}", response_model=CustomAssetResponse)
async def deliverable_custom_asset(
    request: Request,
    deliverable_id: str,
    artifact_id: str,
    accessor_conversation_id: str | None = None,
) -> CustomAssetResponse:
    """Return a declared custom block asset, authorized for the reader and the author."""
    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    # As for sources: the bytes are read with the author's authority.
    if accessor_conversation_id and row.owner_email != require_current_user(request).email:
        row = await _authorized_deliverable(request, deliverable_id)
    return await _custom_asset_response(request, row, artifact_id, _reader(request))


@router.get("/share/{token}/custom-assets/{artifact_id}", response_model=CustomAssetResponse)
async def public_deliverable_custom_asset(
    request: Request, token: str, artifact_id: str
) -> CustomAssetResponse:
    row = await _shared_deliverable(request, token)
    return await _custom_asset_response(request, row, artifact_id, _reader(request))


@router.get("/share/{token}/definition", response_model=RichDefinitionResponse)
async def public_deliverable_definition(request: Request, token: str) -> RichDefinitionResponse:
    row = await _shared_deliverable(request, token)
    if row.rich_payload is None:
        raise api_exception(404, "not_found", "Rich definition unavailable")
    return RichDefinitionResponse(
        deliverable_id=row.deliverable_id,
        title=row.title or "",
        rich_payload=row.rich_payload,
    )


@router.get("/{deliverable_id}/definition", response_model=DeliverableResponse)
async def private_deliverable_definition(
    request: Request, deliverable_id: str, accessor_conversation_id: str | None = None
) -> DeliverableResponse:
    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    async with request.app.state.session_factory() as session:
        head = await get_deliverable_lineage_head(session, deliverable_lineage_key(row))
    if head:
        row = await _authorized_deliverable(
            request, head.deliverable_id, accessor_conversation_id=accessor_conversation_id
        )
    return deliverable_to_response(row)


async def _document_stream(
    request: Request, row: DeliverableRow, resolve: Any, expires_at: float
) -> Response:
    import uuid

    watches = request.app.state.document_watches
    connection_id = "sse_" + uuid.uuid4().hex
    definition = WatchDocument(
        view_id=connection_id, deliverable_id=row.deliverable_id, mode="follow"
    )
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)

    async def send(value: dict[str, Any]) -> None:
        if queue.full():
            pending = queue.get_nowait()
            if pending.get("action_runs_changed"):
                value = {**value, "action_runs_changed": True}
        queue.put_nowait(value)

    async def stream() -> Any:
        try:
            await watches.watch(connection_id, definition, resolve, send)
            async with asyncio.timeout(max(0, expires_at - time.time())):
                while True:
                    value = await queue.get()
                    yield "event: document_changed\ndata: " + json.dumps(value) + "\n\n"
                    if value.get("unavailable"):
                        return
        except TimeoutError:
            yield "event: expired\ndata: {}\n\n"
        finally:
            watches.unwatch(connection_id)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "private, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/share/{token}/events")
async def public_deliverable_events(request: Request, token: str) -> Response:
    row = await _shared_deliverable(request, token)
    _, expires_at = verify_deliverable_share_token(request.app.state.artifact_store, token)

    async def resolve() -> Any:
        from fastapi import HTTPException

        try:
            return await _shared_deliverable(request, token)
        except HTTPException:
            return None

    return await _document_stream(request, row, resolve, expires_at)


@router.get("/{deliverable_id}/events")
async def private_deliverable_events(
    request: Request, deliverable_id: str, accessor_conversation_id: str | None = None
) -> Response:
    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )

    async def resolve() -> Any:
        from fastapi import HTTPException

        try:
            current = await _authorized_deliverable(
                request, deliverable_id, accessor_conversation_id=accessor_conversation_id
            )
            async with request.app.state.session_factory() as session:
                head = await get_deliverable_lineage_head(session, deliverable_lineage_key(current))
            return (
                await _authorized_deliverable(
                    request, head.deliverable_id, accessor_conversation_id=accessor_conversation_id
                )
                if head
                else None
            )
        except HTTPException:
            return None

    return await _document_stream(request, row, resolve, time.time() + 3600)


@router.get("/{deliverable_id}/revisions", response_model=DeliverableRevisionsResponse)
async def deliverable_revisions(
    request: Request, deliverable_id: str
) -> DeliverableRevisionsResponse:
    """List live revisions in the lineage of a deliverable the current user may read.

    Readers are the owner of each revision or, for project documents, people
    with a role in the document's project.

    Only metadata is returned; each revision is opened through its normal detail
    endpoint, which applies its own access rules.
    """

    user = require_current_user(request)
    from cognis.core.library import item as library_item

    async with request.app.state.session_factory() as session:
        row = await get_deliverable(session, deliverable_id)
        if (
            row is None
            or not deliverable_row_is_readable(row)
            or not await _person_may_read_revision(session, row, user.email)
        ):
            raise api_exception(404, "not_found", "Deliverable not found")
        lineage_id = deliverable_lineage_key(row)
        lineage_rows = await list_deliverable_lineage(session, lineage_id)
        if all(item.deliverable_id != row.deliverable_id for item in lineage_rows):
            # A rejected or replaced draft is outside live history; list it last
            # so its own view still has context.
            lineage_rows.append(row)
        revisions: list[DeliverableRevisionSummary] = []
        for item in lineage_rows:
            if not await _person_may_read_revision(session, item, user.email):
                continue
            _owner_email, task_id = await _deliverable_owner(session, item)
            conversation_id = item.conversation_id
            step_run_id = item.step_run_id
            if _owner_email != user.email:
                source = await library_item(session, user.email, "deliverable", item.deliverable_id)
                conversation_id = source.conversation_id if source else None
                task_id = source.task_id if source else None
                if task_id is None:
                    step_run_id = None
            revisions.append(
                DeliverableRevisionSummary(
                    deliverable_id=item.deliverable_id,
                    author_email=item.author_email,
                    author_agent_id=item.author_agent_id,
                    revision=item.revision or 1,
                    title=item.title,
                    format=item.format,
                    status=item.status,
                    step_run_id=step_run_id,
                    task_id=task_id,
                    conversation_id=conversation_id,
                    created_at=item.created_at,
                    icon=deliverable_icon(
                        item.deliverable_id, (item.render_metadata or {}).get("viewer_identity")
                    ),
                )
            )
        disabled = await disabled_user_emails(session, (item.author_email for item in revisions))
    for summary in revisions:
        summary.author_disabled = summary.author_email in disabled
    latest_id = next(
        (item.deliverable_id for item in revisions if item.status in DELIVERABLE_LIVE_STATUSES),
        row.deliverable_id,
    )
    for summary in revisions:
        summary.is_latest = summary.deliverable_id == latest_id
    return DeliverableRevisionsResponse(
        lineage_id=lineage_id,
        latest_deliverable_id=latest_id,
        revisions=revisions,
    )


async def _person_may_read_revision(session: Any, row: DeliverableRow, user_email: str) -> bool:
    if (await _deliverable_owner(session, row))[0] == user_email:
        return True
    return not await _is_managed_deliverable(session, row) and await person_may_read_document(
        session, row, user_email
    )


async def _deliverable_owner(session: Any, row: DeliverableRow) -> tuple[str | None, str | None]:
    """Return the human owner email and task ID for a deliverable."""

    if row.step_run_id is not None:
        task = await task_for_step_run(session, row.step_run_id)
        return (
            (row.owner_email or task.created_by, task.task_id)
            if task is not None
            else (row.owner_email, None)
        )
    if row.conversation_id is not None:
        conversation = await get_conversation(session, row.conversation_id)
        return (
            row.owner_email or (conversation.user_email if conversation is not None else None)
        ), None
    return row.owner_email, None


@router.get("/{deliverable_id}/view")
async def deliverable_view(
    request: Request,
    deliverable_id: str,
    accessor_conversation_id: str | None = None,
    expired_link: bool = False,
) -> Response:
    """Return a standalone HTML render for a deliverable available to the current user."""

    row = await _authorized_deliverable(
        request,
        deliverable_id,
        accessor_conversation_id=accessor_conversation_id,
    )
    if expired_link:
        await _require_deliverable_owner(request, deliverable_id)
    # A reader admitted through a chat keeps that scope for every media request on the page.
    media_query = (
        urlencode({"accessor_conversation_id": accessor_conversation_id})
        if accessor_conversation_id
        else ""
    )
    query = f"?{media_query}" if media_query else ""
    html_bytes = (
        _try_render_standalone_response(
            row,
            theme_family=await _publication_theme_family(request, row),
            media_base=f"/api/v1/deliverables/{quote(row.deliverable_id)}/media",
            share_expired=expired_link,
            standalone_url=f"/api/v1/deliverables/{quote(row.deliverable_id)}/view",
            pdf_url=f"/api/v1/deliverables/{quote(row.deliverable_id)}/download.pdf{query}",
            html_url=f"/api/v1/deliverables/{quote(row.deliverable_id)}/download.html{query}",
            markdown_url=(
                f"/api/v1/deliverables/{quote(row.deliverable_id)}/download.md{query}"
                if row.format in {"rich", "markdown"}
                else ""
            ),
            media_query=media_query,
        )
        if _standalone_assets_available(request)
        else None
    )
    standalone = html_bytes is not None
    if html_bytes is None:
        html_bytes = await _cached_html(request, row, media_query=media_query)
    return Response(
        html_bytes,
        media_type="text/html; charset=utf-8",
        headers=_html_headers(
            row,
            len(html_bytes),
            cache_control="private, max-age=60",
            standalone=standalone,
        ),
    )


@router.get("/{deliverable_id}/download.pdf")
async def deliverable_pdf(
    request: Request, deliverable_id: str, accessor_conversation_id: str | None = None
) -> Response:
    """Return a cached standalone PDF render for a deliverable available to the current user."""

    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    pdf_bytes = await _cached_pdf(
        request,
        row,
        access_scope=str(request.state.deliverable_user_scope),
    )
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers=_pdf_headers(row, len(pdf_bytes), cache_control="private, max-age=60"),
    )


@router.get("/{deliverable_id}/media/{media_key}")
async def deliverable_media(
    request: Request,
    deliverable_id: str,
    media_key: str,
    accessor_conversation_id: str | None = None,
    w: str | None = None,
) -> Response:
    """Serve one manifest-referenced image to an authenticated deliverable reader.

    ``w`` asks for a copy at most that many pixels wide.
    """

    row = await _authorized_deliverable(
        request,
        deliverable_id,
        accessor_conversation_id=accessor_conversation_id,
    )
    return await _media_response(
        request,
        row,
        media_key,
        cache_control="private, max-age=60",
        width=w,
    )


@router.get("/{deliverable_id}/download.html")
async def deliverable_html_download(
    request: Request, deliverable_id: str, accessor_conversation_id: str | None = None
) -> Response:
    """Download an offline, self-contained publication."""

    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    return await _single_html_response(request, row, cache_control="private, no-store")


@router.get("/{deliverable_id}/download-live.html")
async def deliverable_live_download(
    request: Request,
    deliverable_id: str,
    accessor_conversation_id: str | None = None,
    live_clock: bool = False,
    basemap: bool = False,
) -> Response:
    """Download the document as a live app, for a reader who may change it.

    The file contains all data of the document's sources. ``live_clock`` keeps the clock
    running instead of the export time; ``basemap`` adds the online map tiles.
    """
    from cognis.core.rich_details import person_may_edit
    from cognis.core.rich_live_export import LiveExportTooLarge, build_live_export

    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        allowed = await person_may_edit(session, row, user.email, allow_edit=user.role != "viewer")
    if not allowed:
        raise api_exception(
            403, "live_export_denied", "Downloading a live app needs write access to the document"
        )
    if row.format != "rich" or not (row.rich_payload or {}).get("data_sources"):
        raise api_exception(404, "not_found", "Only documents with data sources are live apps")
    try:
        document, embedded = await build_live_export(
            row,
            session_factory=request.app.state.session_factory,
            artifact_store=request.app.state.artifact_store,
            exporter_email=user.email,
            frozen=not live_clock,
            basemap=basemap,
            theme_family=await _publication_theme_family(request, row, use_viewer=True),
        )
    except LiveExportTooLarge as exc:
        raise api_exception(413, "export_too_large", "The live app exceeds 64 MiB") from exc
    except DeliverableRenderError as exc:
        raise api_exception(503, "export_unavailable", "Live app assets are unavailable") from exc
    except EvaluationError as exc:
        conflicts = {
            LIVE_EXPORT_BOUND_PARAMETERS: (
                "A binding of this document reads filter values, which a live app cannot run"
            ),
            "live_export_sources_changed": "A data source changed during the export; try again",
        }
        if str(exc) in conflicts:
            raise api_exception(409, str(exc), conflicts[str(exc)]) from exc
        raise api_exception(
            503, str(exc), "The document's data cannot be evaluated right now; try again"
        ) from exc
    note_contents_access("artifact", embedded, _reader(request))
    return Response(
        document,
        media_type="text/html; charset=utf-8",
        headers={
            **_html_headers(row, len(document), cache_control="private, no-store"),
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{quote(_filename(row, '.html'), safe='')}"
            ),
        },
    )


@router.get("/{deliverable_id}/download.md")
async def deliverable_markdown_download(
    request: Request, deliverable_id: str, accessor_conversation_id: str | None = None
) -> Response:
    """Download canonical Markdown or rich fallback content."""

    row = await _authorized_deliverable(
        request, deliverable_id, accessor_conversation_id=accessor_conversation_id
    )
    return _markdown_response(row, cache_control="private, no-store")


class DeliverableShareOptions(BaseModel):
    ttl_seconds: int | None = Field(default=None, ge=60, le=90 * 86400)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def validate_expiration(self) -> DeliverableShareOptions:
        if self.ttl_seconds is not None and self.expires_at is not None:
            raise ValueError("Select a duration or an expiration date, not both")
        if self.expires_at is not None:
            if self.expires_at.tzinfo is None:
                raise ValueError("Expiration requires a timezone")
            remaining = (self.expires_at - datetime.now(UTC)).total_seconds()
            if not 60 <= remaining <= 90 * 86400:
                raise ValueError("Expiration must be 1 minute to 90 days from now")
        return self


@router.get("/{deliverable_id}/viewer-context")
async def deliverable_viewer_context(request: Request, deliverable_id: str) -> dict[str, str]:
    """Expose owner-only controls after normal session authentication."""
    forbid_mutation_for_viewer(request)
    await _require_deliverable_owner(request, deliverable_id)
    return {"share_link_url": f"/api/v1/deliverables/{quote(deliverable_id)}/share-link"}


async def _require_deliverable_owner(request: Request, deliverable_id: str) -> None:
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        ref = await get_deliverable_ref_unscoped(
            session, request.app.state.artifact_store, deliverable_id
        )
    if ref is None or ref.owner_email != user.email:
        raise api_exception(404, "not_found", "Deliverable not found")


@router.post("/{deliverable_id}/share-link")
async def deliverable_share_link(
    request: Request,
    deliverable_id: str,
    options: DeliverableShareOptions | None = None,
) -> dict[str, str]:
    """Create a stateless signed public share link for a deliverable."""

    forbid_mutation_for_viewer(request)
    # Public links are an owner decision; project readers cannot mint them.
    await _authorized_deliverable(request, deliverable_id, allow_project_reader=False)
    ttl_seconds = (
        options.ttl_seconds
        if options and options.ttl_seconds is not None
        else _share_ttl_seconds(request)
    )
    try:
        link = signed_deliverable_view_link(
            request.app.state.artifact_store,
            deliverable_id,
            base_url=_public_base_url(request),
            ttl_seconds=ttl_seconds,
            expires_at=int(options.expires_at.timestamp())
            if options and options.expires_at
            else None,
        )
    except DeliverableShareUnavailable as exc:
        raise api_exception(503, "share_unavailable", str(exc)) from exc
    return {
        "url": link.url,
        "expires_at": (link.expires_at or datetime.now(UTC)).isoformat(),
    }


@router.get("/share/{token}/view")
async def public_deliverable_view(request: Request, token: str) -> Response:
    """Return a standalone HTML render for a signed public share token."""

    try:
        deliverable_id, _expires_at = verify_deliverable_share_token(
            request.app.state.artifact_store, token
        )
    except DeliverableShareUnavailable as exc:
        if request.cookies.get("cognis_session") or request.headers.get("Authorization"):
            try:
                deliverable_id, expires_at = verify_deliverable_share_token(
                    request.app.state.artifact_store, token, allow_expired=True
                )
            except DeliverableShareUnavailable:
                pass
            else:
                if expires_at < int(time.time()):
                    return RedirectResponse(
                        f"/api/v1/deliverables/{quote(deliverable_id)}/view?expired_link=true",
                        status_code=307,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                    )
        raise api_exception(404, "not_found", str(exc)) from exc
    row = await _public_deliverable(request, deliverable_id)
    html_bytes = (
        _try_render_standalone_response(
            row,
            theme_family=await _publication_theme_family(request, row),
            media_base=f"/api/v1/deliverables/share/{quote(token)}/media",
            standalone_url=f"/api/v1/deliverables/share/{quote(token)}/view",
            pdf_url=f"/api/v1/deliverables/share/{quote(token)}/download.pdf",
            html_url=f"/api/v1/deliverables/share/{quote(token)}/download.html",
            markdown_url=(
                f"/api/v1/deliverables/share/{quote(token)}/download.md"
                if row.format in {"rich", "markdown"}
                else ""
            ),
        )
        if _standalone_assets_available(request)
        else None
    )
    standalone = html_bytes is not None
    if html_bytes is None:
        sources: list[str] = []
        if row.rich_payload and row.rich_payload.get("data_sources"):
            evaluation = await data_service(request.app.state.session_factory).evaluate(
                row, _data_params(request), timeout=DOCUMENT_EVALUATION_TIMEOUT_SECONDS
            )
            sources = [source.artifact_id for source in evaluation.source_vector.values()]
            definition = row.rich_payload
            row = copy.copy(row)
            row.rich_payload = evaluated_payload(definition, evaluation)
        html_document = _render_html_with_media(
            row,
            download_pdf_url=f"/api/v1/deliverables/share/{quote(token)}/download.pdf",
            media_resolver=_proxy_media_resolver(
                row,
                route_prefix=f"/api/v1/deliverables/share/{quote(token)}/media",
            ),
        )
        html_bytes = html_document.encode("utf-8")
        note_contents_access("artifact", sources, "public")
    return Response(
        html_bytes,
        media_type="text/html; charset=utf-8",
        headers=_html_headers(
            row,
            len(html_bytes),
            cache_control="no-store",
            standalone=standalone,
        ),
    )


@router.get("/share/{token}/download.pdf")
async def public_deliverable_pdf(request: Request, token: str) -> Response:
    """Return a standalone PDF render for a signed public share token."""

    try:
        deliverable_id, _expires_at = verify_deliverable_share_token(
            request.app.state.artifact_store, token
        )
    except DeliverableShareUnavailable as exc:
        raise api_exception(404, "not_found", str(exc)) from exc
    row = await _public_deliverable(request, deliverable_id)
    pdf_bytes = await _cached_pdf(request, row, access_scope=f"share:{token}")
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers=_pdf_headers(row, len(pdf_bytes), cache_control="no-store"),
    )


@router.get("/share/{token}/media/{media_key}")
async def public_deliverable_media(
    request: Request, token: str, media_key: str, w: str | None = None
) -> Response:
    """Serve one manifest-referenced image under the deliverable share token."""

    try:
        deliverable_id, expires_at = verify_deliverable_share_token(
            request.app.state.artifact_store, token
        )
    except DeliverableShareUnavailable as exc:
        raise api_exception(404, "not_found", str(exc)) from exc
    row = await _public_deliverable(request, deliverable_id)
    max_age = max(0, min(60, expires_at - int(time.time())))
    return await _media_response(
        request,
        row,
        media_key,
        cache_control=f"public, max-age={max_age}",
        width=w,
    )


@router.get("/share/{token}/download.html")
async def public_deliverable_html_download(request: Request, token: str) -> Response:
    """Download an offline publication using a valid share token."""

    row = await _shared_deliverable(request, token)
    return await _single_html_response(request, row, cache_control="no-store")


@router.get("/share/{token}/download.md")
async def public_deliverable_markdown_download(request: Request, token: str) -> Response:
    """Download the Markdown fallback using a valid share token."""

    row = await _shared_deliverable(request, token)
    return _markdown_response(row, cache_control="no-store")


@router.get("/share/{token}/download")
async def public_deliverable_download(request: Request, token: str) -> Response:
    """Download a shared deliverable in its own format: Markdown or an offline page."""

    row = await _shared_deliverable(request, token)
    if row.format == "markdown":
        return _markdown_response(row, cache_control="no-store")
    return await _single_html_response(request, row, cache_control="no-store")


async def _shared_deliverable(request: Request, token: str) -> DeliverableRow:
    try:
        deliverable_id, _expires_at = verify_deliverable_share_token(
            request.app.state.artifact_store, token
        )
    except DeliverableShareUnavailable as exc:
        raise api_exception(404, "not_found", str(exc)) from exc
    return await _public_deliverable(request, deliverable_id)


async def _single_html_response(
    request: Request, row: DeliverableRow, *, cache_control: str
) -> Response:
    definition = row.rich_payload
    # The export embeds data sources and media; they count as read once it is served.
    embedded: list[str] = []
    if definition and definition.get("data_sources"):
        evaluation = await data_service(request.app.state.session_factory).evaluate(
            row, _data_params(request), timeout=DOCUMENT_EVALUATION_TIMEOUT_SECONDS
        )
        embedded.extend(source.artifact_id for source in evaluation.source_vector.values())
        row = copy.copy(row)
        row.rich_payload = evaluated_payload(definition, evaluation, keep_filter_blocks=True)
    media_resolver = await _embedded_media_resolver(
        request, row, require_all=True, embedded=embedded
    )
    theme_family = await _publication_theme_family(request, row, use_viewer=True)
    format_ = str(row.format).lower()
    payload = (
        row.rich_payload
        if format_ == "rich" and isinstance(row.rich_payload, dict)
        else _wrapped_standalone_rich_payload(row, format_=format_)
    )
    try:
        document = (
            await asyncio.to_thread(
                render_offline_html,
                row,
                payload=payload,
                media_resolver=media_resolver,
                theme_family=theme_family,
            )
        ).encode("utf-8")
    except DeliverableRenderError as exc:
        raise api_exception(
            503, "export_unavailable", "Offline publication assets are unavailable"
        ) from exc
    if len(document) > MAX_SINGLE_HTML_BYTES:
        raise api_exception(413, "export_too_large", "Single HTML export exceeds 32 MiB")
    note_contents_access("artifact", embedded, _reader(request))
    return Response(
        document,
        media_type="text/html; charset=utf-8",
        headers={
            **_html_headers(row, len(document), cache_control=cache_control),
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{quote(_filename(row, '.html'), safe='')}"
            ),
        },
    )


async def _publication_theme_family(
    request: Request, row: DeliverableRow, *, use_viewer: bool = False
) -> str:
    # Only the family is public. Appearance and all other preferences stay private.
    viewer_email = getattr(request.state, "deliverable_user_scope", None) if use_viewer else None
    email = viewer_email or row.owner_email
    return await theme_family_for_user(request.app.state.session_factory, email)


def _markdown_response(row: DeliverableRow, *, cache_control: str) -> Response:
    if row.format not in {"rich", "markdown"}:
        raise api_exception(404, "not_found", "Markdown export not available")
    document = str(row.content or "").encode("utf-8")
    return Response(
        document,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Cache-Control": cache_control,
            "Content-Length": str(len(document)),
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{quote(_filename(row, '.md'), safe='')}"
            ),
            "X-Content-Type-Options": "nosniff",
        },
    )


async def _authorized_deliverable(
    request: Request,
    deliverable_id: str,
    *,
    accessor_conversation_id: str | None = None,
    allow_unscoped_ref: bool = True,
    allow_project_reader: bool = True,
) -> DeliverableRow:
    user = require_current_user(request)
    request.state.deliverable_user_scope = user.email
    artifact_store = request.app.state.artifact_store
    async with request.app.state.session_factory() as session:
        rows = await readable_deliverables(
            session,
            [deliverable_id],
            user.email,
            accessor_conversation_id=accessor_conversation_id,
            allow_unscoped_ref=allow_unscoped_ref,
            allow_project_reader=allow_project_reader,
        )
    read = rows.get(deliverable_id)
    if read is None:
        raise await unavailable_content_exception(
            request.app.state.session_factory,
            deliverable_id,
            user.email,
            message="Deliverable not found",
        )
    await _hydrate_available_payload(
        read.row, artifact_store, hide_missing=read.kind == "reference"
    )
    note_content_access("deliverable", read.row.deliverable_id, "person")
    return read.row


async def _public_deliverable(request: Request, deliverable_id: str) -> DeliverableRow:
    """Resolve a public link to the newest live revision of the shared document.

    Links name the revision they were created from, but outside viewers always see the latest
    version; the head must belong to the same owner and also be publishable.
    """
    async with request.app.state.session_factory() as session:
        row = await get_deliverable(session, deliverable_id)
        if (
            row is None
            or not deliverable_row_is_readable(row)
            or await _is_managed_deliverable(session, row)
        ):
            raise api_exception(404, "not_found", "Deliverable not found")
        head = await get_deliverable_lineage_head(session, deliverable_lineage_key(row))
        if (
            head is not None
            and head.deliverable_id != row.deliverable_id
            and head.owner_email == row.owner_email
            and not await _is_managed_deliverable(session, head)
        ):
            row = head
    await _hydrate_available_payload(row, request.app.state.artifact_store)
    note_content_access("deliverable", row.deliverable_id, "public")
    return row


def _reader(request: Request) -> AccessActor:
    """Who reads the document's embedded items: its signed-in reader or a link holder."""
    return "person" if getattr(request.state, "deliverable_user_scope", None) else "public"


async def _hydrate_available_payload(
    row: DeliverableRow, artifact_store: Any, *, hide_missing: bool = False
) -> None:
    """Translate absent payload storage after access has been authorized."""
    try:
        await hydrate_deliverable_payload(row, artifact_store)
    except FileNotFoundError as exc:
        if hide_missing:
            raise api_exception(404, "not_found", "Deliverable not found") from exc
        raise api_exception(
            409, "deliverable_payload_unavailable", "Deliverable payload is unavailable"
        ) from exc


async def _media_response(
    request: Request,
    row: DeliverableRow,
    media_key: str,
    *,
    cache_control: str,
    width: str | None = None,
) -> Response:
    if re.fullmatch(r"media_(?:[0-9a-f]{24}|[0-9a-f]{32})", media_key) is None:
        raise api_exception(404, "not_found", "Deliverable media not found")
    if width is not None and width not in {str(value) for value in MEDIA_VARIANT_WIDTHS}:
        raise api_exception(
            400, "validation_error", f"w must be one of {list(MEDIA_VARIANT_WIDTHS)}"
        )
    store = request.app.state.artifact_store
    async with request.app.state.session_factory() as session:
        authorized = await authorized_media_item(session, row, media_key)
    if authorized is None:
        raise api_exception(404, "not_found", "Deliverable media not found")
    item, artifact = authorized
    filename = str(item.get("filename") or media_key)
    media_type = str(item["mime_type"])
    readable_pdf = False
    if media_type == "application/pdf" and width:
        # A sized PDF is a preview of its first page.
        content = await _pdf_page_preview(request, row, media_key, item, artifact, int(width))
        media_type = "image/png"
    else:
        # The browser's PDF viewer does not run in a sandboxed document, so a PDF opens
        # inline without the sandbox only once it rendered as a PDF; any other file
        # claiming to be one is only downloaded, inside the sandbox.
        readable_pdf = media_type == "application/pdf" and await _renders_as_pdf(
            request, row, media_key, item, artifact
        )
        loaded = await load_media_item(store, media_key, item, artifact)
        if loaded is None:
            raise api_exception(404, "not_found", "Deliverable media not found")
        content = loaded
    note_content_access("artifact", artifact.artifact_id, _reader(request))
    resized = await downscaled_image(content, media_type, int(width)) if width else None
    if resized is not None:
        content, media_type = resized, "image/webp"
    disposition = "attachment" if media_type == "application/pdf" and not readable_pdf else "inline"
    headers = {
        "Cache-Control": cache_control,
        "Content-Length": str(len(content)),
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
        # Opened directly, an (SVG) image becomes a document: keep it inert.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    }
    if readable_pdf:
        del headers["Content-Security-Policy"]
    return Response(content, media_type=media_type, headers=headers)


# The preview width whose successful render marks a PDF as one the browser may open.
_PDF_CHECK_WIDTH = 320


async def _renders_as_pdf(
    request: Request, row: DeliverableRow, media_key: str, item: dict[str, Any], artifact: Any
) -> bool:
    """Whether the PDF's first page renders; reuses (and fills) the preview cache."""
    try:
        await _pdf_page_preview(request, row, media_key, item, artifact, _PDF_CHECK_WIDTH)
    except HTTPException as exc:
        if exc.status_code == 422:
            return False
        raise
    return True


# Previews being rendered, by cache object: concurrent requests for one share the render.
_PDF_PREVIEWS: dict[str, asyncio.Future[bytes | None]] = {}


async def _pdf_page_preview(
    request: Request,
    row: DeliverableRow,
    media_key: str,
    item: dict[str, Any],
    artifact: Any,
    width: int,
) -> bytes:
    """First-page PNG of an authorized PDF, cached by the PDF's content hash.

    A cached preview is served without reading the PDF. Otherwise the PDF is read
    only once a render slot is free, and one render serves every waiting request.
    """
    store = request.app.state.artifact_store
    object_id = f"pdf-page1-{item['sha256']}-{width}"
    try:
        preview, _ = await store.async_load("media_previews", object_id, "page1.png")
        return cast(bytes, preview)
    except FileNotFoundError:
        pass

    async def render() -> bytes | None:
        rendered = await pdf_first_page(
            lambda: load_media_item(store, media_key, item, artifact), width
        )
        if rendered is not None:
            await store.async_save(
                "media_previews", object_id, "page1.png", rendered, content_type="image/png"
            )
        return rendered

    running = _PDF_PREVIEWS.get(object_id)
    if running is None:
        running = asyncio.ensure_future(render())
        _PDF_PREVIEWS[object_id] = running
        # Retrieve the outcome so a render whose requests all left logs nothing stray.
        running.add_done_callback(
            lambda done: (
                _PDF_PREVIEWS.pop(object_id, None),
                done.cancelled() or done.exception(),
            )
        )
    try:
        # A request that leaves does not cancel the render others may wait for.
        preview = await asyncio.shield(running)
    except (TimeoutError, RenderWorkerError) as exc:
        logger.warning(
            "PDF preview failed deliverable_id=%s media_key=%s error=%s",
            row.deliverable_id,
            media_key,
            type(exc).__name__ if isinstance(exc, TimeoutError) else exc.category,
        )
        raise api_exception(
            422, "preview_unavailable", "This PDF has no preview; open the file"
        ) from exc
    if preview is None:
        raise api_exception(404, "not_found", "Deliverable media not found")
    return cast(bytes, preview)


def _media_manifest(row: DeliverableRow) -> dict[str, dict[str, Any]]:
    payload = getattr(row, "rich_payload", None)
    manifest = payload.get("media_manifest") if isinstance(payload, dict) else None
    if not isinstance(manifest, dict):
        return {}
    return {
        key: value
        for key, value in manifest.items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def _proxy_media_resolver(
    row: DeliverableRow,
    *,
    route_prefix: str,
    media_query: str = "",
) -> Any:
    manifest = _media_manifest(row)
    suffix = f"?{media_query}" if media_query else ""

    def resolve(reference: MediaReference, target: str) -> ResolvedMedia | None:
        item = manifest.get(reference.ref_id)
        mime_type = str((item or {}).get("mime_type") or reference.mime_type or "")
        if target != "html" or item is None or not mime_type.startswith("image/"):
            return None
        return ResolvedMedia(
            src=f"{route_prefix}/{quote(reference.ref_id, safe='')}{suffix}",
            mime_type=mime_type,
            filename=str(item.get("filename") or "") or None,
        )

    return resolve


def _render_html_with_media(
    row: DeliverableRow,
    *,
    download_pdf_url: str | None,
    media_resolver: Any,
) -> str:
    if _media_manifest(row):
        return render_standalone_html(
            row,
            download_pdf_url=download_pdf_url,
            media_resolver=media_resolver,
        )
    return render_standalone_html(row, download_pdf_url=download_pdf_url)


def _standalone_assets_available(request: Request) -> bool:
    return bool(getattr(request.app.state, "serve_ui", False)) and (
        resolve_standalone_manifest() is not None
    )


_MIN_HEADINGS_FOR_STANDALONE_TOC = 3


def _wrapped_standalone_rich_payload(row: DeliverableRow, *, format_: str) -> dict[str, Any]:
    """Wraps a non-rich deliverable's content as a single rich block.

    Mirrors `AssistantDeliverableBlock.svelte`'s client-side wrap so the
    standalone page renders markdown/plain/html deliverables through the
    exact same unified RichDeliverable shell (TOC, full-view, hero, etc.)
    as embedded chat and rich deliverables, instead of falling back to the
    older, more limited `render_standalone_html` renderer.
    """

    content = str(getattr(row, "content", "") or "")
    block_type = "code" if format_ == "plain" else "raw_html" if format_ == "html" else "markdown"
    metadata: dict[str, Any] = {}
    if block_type == "markdown":
        # A single wrapped markdown block only ever contributes one
        # top-level TOC entry (its own title), so the generic multi-block
        # substantiality heuristic (`isSubstantialDocument` in
        # publication.ts, gated on >= 4 top-level headings) can never
        # trigger here -- force the TOC on/off explicitly instead, using
        # the same heading-count threshold the old bespoke markdown card
        # used, with a depth deep enough for nested markdown headings to
        # actually be extracted (`buildTocItems` only descends into a
        # markdown block's own headings when `depth > level`).
        heading_count = len(_markdown_headings(content))
        metadata = {
            "toc": {"enabled": heading_count >= _MIN_HEADINGS_FOR_STANDALONE_TOC, "depth": 4}
        }
    return {"metadata": metadata, "blocks": [{"type": block_type, "content": content}]}


def _try_render_standalone_response(
    row: DeliverableRow,
    *,
    media_base: str,
    standalone_url: str,
    pdf_url: str,
    html_url: str = "",
    markdown_url: str = "",
    share_expired: bool = False,
    theme_family: str | None = None,
    media_query: str = "",
) -> bytes | None:
    format_ = str(getattr(row, "format", "") or "").lower()
    rich_payload_override = (
        None if format_ == "rich" else _wrapped_standalone_rich_payload(row, format_=format_)
    )
    try:
        document = render_standalone_shell(
            row,
            media_base=media_base,
            standalone_url=standalone_url,
            pdf_url=pdf_url,
            html_url=html_url,
            markdown_url=markdown_url,
            rich_payload_override=rich_payload_override,
            share_expired=share_expired,
            theme_family=theme_family,
            media_query=media_query,
        )
    except DeliverableRenderError:
        return None
    return document.encode("utf-8")


async def _embedded_media_resolver(
    request: Request,
    row: DeliverableRow,
    *,
    require_all: bool = False,
    embedded: list[str] | None = None,
) -> Any:
    from cognis.core.deliverable_preview import embedded_media_resolver

    manifest = _media_manifest(row)
    if (
        require_all
        and sum(int(item.get("size_bytes") or 0) for item in manifest.values()) * 4 // 3
        > MAX_SINGLE_HTML_BYTES
    ):
        raise api_exception(413, "export_too_large", "Single HTML export exceeds 32 MiB")
    try:
        return await embedded_media_resolver(
            row,
            artifact_store=request.app.state.artifact_store,
            session_factory=request.app.state.session_factory,
            require_all=require_all,
            embedded=embedded,
        )
    except ValueError as exc:
        raise api_exception(
            409, "deliverable_media_unavailable", "Deliverable media is unavailable"
        ) from exc


async def _is_managed_deliverable(session: Any, row: DeliverableRow) -> bool:
    return bool(await session.scalar(select(~unmanaged_deliverable_clause(row))))


async def _cached_html(request: Request, row: DeliverableRow, *, media_query: str = "") -> bytes:
    download_pdf_url = f"/api/v1/deliverables/{quote(row.deliverable_id)}/download.pdf" + (
        f"?{media_query}" if media_query else ""
    )
    media_prefix = f"/api/v1/deliverables/{quote(row.deliverable_id)}/media"
    if (row.rich_payload or {}).get("data_sources"):
        from cognis.core.deliverable_preview import prepare_deliverable_html

        embedded: list[str] = []
        html = await prepare_deliverable_html(
            row,
            artifact_store=request.app.state.artifact_store,
            session_factory=request.app.state.session_factory,
            require_all=False,
            params=_data_params(request),
            page_media_resolver=_proxy_media_resolver(
                row, route_prefix=media_prefix, media_query=media_query
            ),
            embedded=embedded,
        )
        note_contents_access("artifact", embedded, _reader(request))
        return html.encode()
    if media_query:
        # Chat-scoped media URLs belong to one reader, so they never enter the shared cache.
        return _render_html_with_media(
            row,
            download_pdf_url=download_pdf_url,
            media_resolver=_proxy_media_resolver(
                row, route_prefix=media_prefix, media_query=media_query
            ),
        ).encode()
    artifact_store = request.app.state.artifact_store
    namespace, object_id = deliverable_storage_ref(row)
    cache_key = deliverable_cache_key(row)
    if row.html_cache_key == cache_key and await artifact_store.async_exists(
        namespace, object_id, HTML_CACHE_FILENAME
    ):
        content, _mime = await artifact_store.async_load(namespace, object_id, HTML_CACHE_FILENAME)
        return cast(bytes, content)
    html_bytes = _render_html_with_media(
        row,
        download_pdf_url=download_pdf_url,
        media_resolver=_proxy_media_resolver(row, route_prefix=media_prefix),
    ).encode()
    await artifact_store.async_save(
        namespace, object_id, HTML_CACHE_FILENAME, html_bytes, "text/html; charset=utf-8"
    )
    await _update_cache_key(request, row.deliverable_id, html_cache_key=cache_key)
    row.html_cache_key = cache_key
    return html_bytes


async def _cached_pdf(request: Request, row: DeliverableRow, *, access_scope: str) -> bytes:
    del access_scope
    state = request.app.state
    if (row.rich_payload or {}).get("data_sources"):
        pdf = await cached_deliverable_pdf(
            row,
            artifact_store=state.artifact_store,
            session_factory=state.session_factory,
            params=_data_params(request),
            reader=_reader(request),
        )
    else:
        try:
            pdf = await cached_deliverable_pdf(
                row, artifact_store=state.artifact_store, session_factory=state.session_factory
            )
        except DeliverableRenderError as exc:
            raise api_exception(503, "render_unavailable", exc.reason) from exc
    return pdf


async def _update_cache_key(request: Request, deliverable_id: str, **values: Any) -> None:
    await update_deliverable_cache_key(request.app.state.session_factory, deliverable_id, **values)


def _filename(row: DeliverableRow, extension: str) -> str:
    raw_title = str(row.title or f"deliverable-{row.deliverable_id}").strip()
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in raw_title).strip(".-_")
    safe = safe or f"deliverable-{row.deliverable_id}"
    if not safe.lower().endswith(extension):
        safe = f"{safe}{extension}"
    return safe


def _html_headers(
    row: DeliverableRow,
    content_length: int,
    *,
    cache_control: str,
    standalone: bool = False,
) -> dict[str, str]:
    return {
        "Cache-Control": cache_control,
        "Content-Length": str(content_length),
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(_filename(row, '.html'), safe='')}",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": STANDALONE_CSP if standalone else STATIC_CSP,
    }


def _pdf_headers(row: DeliverableRow, content_length: int, *, cache_control: str) -> dict[str, str]:
    return {
        "Cache-Control": cache_control,
        "Content-Length": str(content_length),
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(_filename(row, '.pdf'), safe='')}",
        "X-Content-Type-Options": "nosniff",
    }


def _public_base_url(request: Request) -> str:
    config = getattr(request.app.state.artifact_store, "_config", None)
    base_url = str(getattr(config, "base_url", "") or "").rstrip("/")
    if base_url:
        return base_url
    return str(request.base_url).rstrip("/")


def _share_ttl_seconds(request: Request) -> int:
    config = getattr(request.app.state, "config", None)
    raw = getattr(config, "deliverable_share_link_ttl_seconds", DEFAULT_SHARE_TTL_SECONDS)
    try:
        return max(60, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_SHARE_TTL_SECONDS
