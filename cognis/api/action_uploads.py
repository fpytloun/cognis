"""Raw streaming upload adaptation; authorization precedes reading the body."""

from __future__ import annotations

from fastapi import Request

from cognis.core.feedback.primitives import Actor, FeedbackError
from cognis.core.rich_actions import RichActions
from cognis.models.rich_actions import ActionFileRef


async def upload_action_file(
    request: Request,
    actions: RichActions,
    actor: Actor,
    subject_id: str,
    deliverable_id: str,
    action: str,
    input_name: str,
    idempotency_key: str,
    filename: str,
    slot: int,
) -> ActionFileRef:
    """Adapt a binary body without a multipart spool or a second storage path."""
    length = request.headers.get("content-length")
    if length is None:
        raise FeedbackError(411, "size_required", "Content-Length is required for action uploads")
    if length is not None and not length.isdigit():
        raise FeedbackError(422, "invalid_size", "Invalid upload size")
    return await actions.upload(
        actor,
        subject_id,
        deliverable_id,
        action,
        input_name,
        idempotency_key,
        filename,
        request.headers.get("content-type", "application/octet-stream"),
        int(length),
        request.stream(),
        slot,
    )
