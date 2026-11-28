"""Thin HTTP adapters for private side threads (``core/side_threads.py``)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from cognis.api.chat_v2.event_store import IntarisSessionEventStore
from cognis.api.chat_v2.routes import _require_mutable_conversation
from cognis.api.chat_v2.schemas import (
    SideThread,
    SideThreadCreateRequest,
    SideThreadListResponse,
    SideThreadMessageRequest,
)
from cognis.api.chat_v2.sync import (
    SNAPSHOT_WINDOW_EVENT_LIMIT,
    ConversationSessionRef,
    project_session_window,
)
from cognis.api.common import (
    api_exception,
    forbid_mutation_for_viewer,
    require_current_user,
)
from cognis.core.side_threads import (
    SideThreadAnchor,
    SideThreadError,
    SideThreadService,
    SideThreadView,
)
from cognis.models.session import SessionModel
from cognis.providers.guardrails.events import EventStoreAuthority

router = APIRouter(prefix="/api/v1", tags=["side-threads"])


def side_thread_payload(view: SideThreadView) -> dict[str, Any]:
    """Render the requester-facing contract; never the requester identity."""
    return SideThread.model_validate(
        {
            "thread_id": view.thread_id,
            "conversation_id": view.conversation_id,
            "kind": view.kind,
            "status": view.status,
            "anchor": view.anchor,
            "after_item_id": view.after_item_id,
            "question": view.question,
            "answer_preview": view.answer_preview,
            "turn_count": view.turn_count,
            "follow_up_allowed": view.follow_up_allowed,
            "created_at": view.created_at.isoformat(),
            "updated_at": view.updated_at.isoformat(),
        }
    ).model_dump(mode="json")


def after_item_resolver(event_store: IntarisSessionEventStore) -> Any:
    """Build the resolver that names the Chat v2 item a ``/btw`` card follows."""

    async def resolve(source: SessionModel, agent_owner_email: str, through_seq: int) -> str | None:
        bound = event_store.bind(
            EventStoreAuthority(
                user_email=source.user_email,
                agent_id=source.agent_id,
                agent_owner_email=agent_owner_email,
            )
        )
        ref = ConversationSessionRef(
            session_id=source.session_id,
            event_store_session_id=source.intaris_session_id or source.session_id,
            store=bound.store_id,
            ordinal=0,
            reader=bound,
        )
        page = await bound.read_session_events(
            session_id=ref.event_store_session_id,
            before_seq=through_seq + 1,
            # The main snapshot's window and (by default) its pairing lookback,
            # so a pair the timeline folds is folded here too.
            limit=SNAPSHOT_WINDOW_EVENT_LIMIT,
            direction="backward",
        )
        # Hydrated like the conversation timeline, so the id exists there.
        window = await project_session_window(page.events, ref=ref, event_store=bound)
        return window.items[-1].id if window.items else None

    return resolve


def _service(request: Request) -> SideThreadService:
    service: SideThreadService | None = getattr(request.app.state, "side_thread_service", None)
    if service is None:
        raise api_exception(503, "unavailable", "Side threads are unavailable")
    return service


def _error(exc: SideThreadError) -> Exception:
    return api_exception(exc.status, exc.code, exc.message)


@router.post(
    "/conversations/{conversation_id}/side-threads",
    response_model=SideThread,
    status_code=202,
)
async def create_side_thread(
    request: Request, conversation_id: str, payload: SideThreadCreateRequest
) -> dict[str, Any]:
    """Start an Explain side thread about a selection in the conversation."""
    user, _ = await _require_mutable_conversation(request, conversation_id)
    anchor = payload.anchor
    try:
        view = await _service(request).create(
            user_email=user.email,
            conversation_id=conversation_id,
            kind=payload.kind,
            question=payload.question or "",
            anchor=SideThreadAnchor(
                source_item_id=anchor.source_item_id,
                source_event_id=anchor.source_event_id,
                field_path=list(anchor.field_path),
                start=anchor.start,
                end=anchor.end,
                text_digest=anchor.text_digest,
            ),
            quote=payload.quote,
            context_before=payload.context_before,
            context_after=payload.context_after,
        )
    except SideThreadError as exc:
        raise _error(exc) from exc
    return side_thread_payload(view)


@router.get(
    "/conversations/{conversation_id}/side-threads",
    response_model=SideThreadListResponse,
)
async def list_side_threads(request: Request, conversation_id: str) -> dict[str, Any]:
    """List the caller's own side threads in one conversation."""
    user = require_current_user(request)
    views = await _service(request).list_for_conversation(
        user_email=user.email, conversation_id=conversation_id
    )
    return {"threads": [side_thread_payload(view) for view in views]}


@router.get("/side-threads/{thread_id}", response_model=SideThread)
async def get_side_thread(request: Request, thread_id: str) -> dict[str, Any]:
    """Return one of the caller's side threads."""
    user = require_current_user(request)
    try:
        view = await _service(request).get(user_email=user.email, thread_id=thread_id)
    except SideThreadError as exc:
        raise _error(exc) from exc
    return side_thread_payload(view)


@router.post("/side-threads/{thread_id}/messages", response_model=SideThread, status_code=202)
async def post_side_thread_message(
    request: Request, thread_id: str, payload: SideThreadMessageRequest
) -> dict[str, Any]:
    """Ask a follow-up in an idle side thread whose fork is still current."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    service = _service(request)
    try:
        current = await service.get(user_email=user.email, thread_id=thread_id)
        # Same conversation authority as creating it: owner, agent use, active.
        await _require_mutable_conversation(request, current.conversation_id)
        view = await service.follow_up(
            user_email=user.email, thread_id=thread_id, content=payload.content
        )
    except SideThreadError as exc:
        raise _error(exc) from exc
    return side_thread_payload(view)
