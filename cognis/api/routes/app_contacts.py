"""Recipient-only native channel surfaces, separate from execution sessions."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from starlette.responses import Response

from cognis.api.artifact_responses import private_artifact_response
from cognis.api.chat_v2.participant_activity import (
    ParticipantToolCall,
    participant_tool_activity,
)
from cognis.api.common import api_exception, require_current_user
from cognis.artifacts import preview as artifact_preview
from cognis.channels.app_contact import AppContactService, AppContactView
from cognis.core.app_contact_access import get_app_contact_attachment
from cognis.store.models import ArtifactRecordRow

router = APIRouter(prefix="/api/v1/app-contacts", tags=["app-contacts"])
logger = logging.getLogger(__name__)


class AppContactReplyRequest(BaseModel):
    """An idempotent participant message, not an instruction to another user's agent."""

    content: str = Field(min_length=1, max_length=32000)
    client_message_id: str = Field(min_length=1, max_length=128)


class AppContactReplyResponse(BaseModel):
    """Admission acknowledgement; execution remains sender-owned."""

    status: Literal["accepted"]


class AppContactEndRequest(BaseModel):
    """End this exchange, optionally refusing subsequent contact from its sender."""

    block_sender: bool = False


class AppContactEndResponse(BaseModel):
    """Recipient refusal acknowledgement."""

    status: Literal["ended"] = "ended"


class AppContactViewResponse(AppContactView):
    """Delivered traffic plus the content-free tool activity of the answering turn."""

    activity: list[ParticipantToolCall] = Field(default_factory=list)


class AppContactQueuedDeleteResponse(BaseModel):
    """The held reply was withdrawn before the agent received it."""

    status: Literal["deleted"] = "deleted"


@router.get("/messages/{delivery_id}/attachments/{artifact_id}")
async def download_contact_attachment(
    request: Request,
    delivery_id: str,
    artifact_id: str,
    mode: Literal["download", "view"] = "download",
) -> dict[str, str]:
    """Authorize only an attachment explicitly published to the authenticated recipient."""
    artifact = await _attachment(request, delivery_id, artifact_id)
    if mode == "download":
        return {
            "url": str(
                request.url_for(
                    "contact_attachment_bytes", delivery_id=delivery_id, artifact_id=artifact_id
                )
            ),
        }
    if mode == "view" and not artifact_preview.supports_artifact_view(
        artifact.filename, artifact.mime_type
    ):
        raise api_exception(415, "unsupported_media_type", "Artifact cannot be previewed")
    ttl = 60
    if artifact.expires_at is not None:
        expires = artifact.expires_at
        expires = expires.replace(tzinfo=UTC) if expires.tzinfo is None else expires
        ttl = max(1, min(ttl, int((expires - datetime.now(UTC)).total_seconds())))
    url = await request.app.state.artifact_store.async_get_public_url(
        artifact.namespace, artifact.object_id, artifact.filename, ttl_seconds=ttl, mode=mode
    )
    return {"url": url}


@router.get("/messages/{delivery_id}/attachments/{artifact_id}/bytes")
async def contact_attachment_bytes(
    request: Request, delivery_id: str, artifact_id: str
) -> Response:
    """Recheck the published receipt whenever a recipient reads delivered bytes."""
    artifact = await _attachment(request, delivery_id, artifact_id)
    try:
        content, mime_type = await request.app.state.artifact_store.async_load(
            artifact.namespace, artifact.object_id, artifact.filename
        )
    except FileNotFoundError as exc:
        raise api_exception(404, "not_found", "Attachment not found") from exc
    return private_artifact_response(content, mime_type, artifact.filename)


@router.get("/messages/{delivery_id}/attachments/{artifact_id}/text-preview")
async def preview_contact_attachment(
    request: Request, delivery_id: str, artifact_id: str
) -> dict[str, object]:
    """Use the normal text preview policy with the exact delivery entitlement."""
    artifact = await _attachment(request, delivery_id, artifact_id)
    content, content_type = await request.app.state.artifact_store.async_load(
        artifact.namespace, artifact.object_id, artifact.filename
    )
    return {
        "artifact_id": artifact_id,
        **artifact_preview.artifact_preview_payload(
            filename=artifact.filename, content_type=content_type, content=content
        ),
    }


async def _attachment(request: Request, delivery_id: str, artifact_id: str) -> ArtifactRecordRow:
    user = require_current_user(request)
    async with request.app.state.session_factory() as db:
        artifact = await get_app_contact_attachment(db, delivery_id, artifact_id, user.email)
    if artifact is None:
        raise api_exception(404, "not_found", "Attachment not found")
    return artifact


@router.get("/{contact_id}", response_model=AppContactViewResponse)
async def get_app_contact(request: Request, contact_id: str) -> AppContactViewResponse:
    """Read delivered contact traffic and which tools the answering turn uses."""
    user = require_current_user(request)
    service: AppContactService = request.app.state.app_contact_service
    try:
        view = await service.view(contact_id, user.email)
    except LookupError as exc:
        raise api_exception(404, "not_found", "Contact not found") from exc
    activity: list[ParticipantToolCall] = []
    exchange = await service.live_exchange(contact_id, user.email) if view.working else None
    if exchange is not None:
        try:
            activity = await participant_tool_activity(
                request.app,
                owner_email=exchange.owner_email,
                conversation_id=exchange.conversation_id,
            )
        except Exception:
            # Tool groups decorate delivered history; their event-store read never hides it.
            logger.warning(
                "App contact activity unavailable",
                extra={"extra_data": {"contact_id": contact_id}},
                exc_info=True,
            )
    return AppContactViewResponse(**dict(view), activity=activity)


@router.delete("/{contact_id}/queued/{message_id}", response_model=AppContactQueuedDeleteResponse)
async def delete_queued_app_contact_reply(
    request: Request, contact_id: str, message_id: str
) -> AppContactQueuedDeleteResponse:
    """Withdraw the recipient's own reply while it still waits for the running turn."""
    user = require_current_user(request)
    if user.role == "viewer":
        raise api_exception(403, "forbidden", "Read-only users cannot change messages")
    try:
        await request.app.state.app_contact_service.withdraw_queued(
            contact_id, user.email, message_id
        )
    except LookupError as exc:
        raise api_exception(404, "not_found", "Queued message not found") from exc
    except ValueError as exc:
        raise api_exception(409, "conflict", str(exc)) from exc
    return AppContactQueuedDeleteResponse()


@router.post("/{contact_id}/replies", response_model=AppContactReplyResponse)
async def reply_app_contact(
    request: Request, contact_id: str, body: AppContactReplyRequest
) -> AppContactReplyResponse:
    """Reply only as the authenticated recipient of this managed contact."""
    user = require_current_user(request)
    if user.role == "viewer":
        raise api_exception(403, "forbidden", "Read-only users cannot send messages")
    if not body.content.strip():
        raise api_exception(422, "validation_error", "Reply must not be blank")
    try:
        await request.app.state.app_contact_service.reply(
            contact_id, user.email, body.content, body.client_message_id
        )
    except LookupError as exc:
        raise api_exception(404, "not_found", "Contact not found") from exc
    except ValueError as exc:
        raise api_exception(409, "contact_unavailable", str(exc)) from exc
    return AppContactReplyResponse(status="accepted")


@router.post("/{contact_id}/end", response_model=AppContactEndResponse)
async def end_app_contact(
    request: Request, contact_id: str, body: AppContactEndRequest
) -> AppContactEndResponse:
    """End or block contact, without granting controller authority."""
    user = require_current_user(request)
    try:
        await request.app.state.app_contact_service.end(
            contact_id, user.email, block=body.block_sender
        )
    except LookupError as exc:
        raise api_exception(404, "not_found", "Contact not found") from exc
    except ValueError as exc:
        raise api_exception(409, "conflict", str(exc)) from exc
    return AppContactEndResponse()
