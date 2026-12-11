"""Artifact and attachment domain models."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

# An artifact purpose an agent may choose, such as a Rich table's image_purpose.
ARTIFACT_PURPOSE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")
PUBLISHED_ARTIFACT_PURPOSE = "artifact_publish"
# Purposes Cognis assigns itself and keys access, provenance or lookups on.
RESERVED_ARTIFACT_PURPOSES = frozenset(
    {
        "action_input",
        "artifact_write",
        "channel_input",
        "chat_input",
        "conversation_deliverable",
        # Holds a document's evaluated data: stays in that document's project.
        "custom_preview",
        "knowledgebase_document",
        "speech_script",
        "tool_artifact",
        "tool_output",
        "tts",
        "user_artifact",
        "workflow_deliverable",
        "recording",
        "recording_segment",
        "recording_playback",
        "recording_transcript",
        "recording_transcript_chunk",
    }
)


def published_artifact_purpose(value: object) -> str:
    """Return the purpose requested for an agent-published artifact.

    Raises ``ValueError`` with a caller-correctable message for a malformed or
    reserved purpose.
    """
    if value is None:
        return PUBLISHED_ARTIFACT_PURPOSE
    if not isinstance(value, str) or ARTIFACT_PURPOSE_PATTERN.fullmatch(value) is None:
        raise ValueError(
            "purpose must be a lowercase identifier matching [a-z][a-z0-9_]{0,63}, "
            "for example coffee_image."
        )
    if value in RESERVED_ARTIFACT_PURPOSES:
        raise ValueError(f"purpose {value} is reserved by Cognis; choose another label.")
    return value


class ArtifactKind(StrEnum):
    IMAGE = "image"
    AUDIO = "audio"
    PDF = "pdf"
    FILE = "file"
    VIDEO = "video"
    RECORDING = "recording"


class ArtifactStatus(StrEnum):
    TEMPORARY = "temporary"
    ATTACHED = "attached"
    DELETED = "deleted"


class AttachmentRef(BaseModel):
    artifact_id: str
    kind: ArtifactKind
    mime_type: str
    filename: str
    size_bytes: int
    url: str | None = None
    app_delivery_id: str | None = None


class ArtifactRecord(BaseModel):
    artifact_id: str
    namespace: str
    object_id: str
    filename: str
    owner_email: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    message_role: str | None = None
    purpose: str = "chat_input"
    kind: ArtifactKind = ArtifactKind.FILE
    mime_type: str = "application/octet-stream"
    size_bytes: int = 0
    status: ArtifactStatus = ArtifactStatus.TEMPORARY
    created_at: datetime | None = None
    expires_at: datetime | None = None
    deleted_at: datetime | None = None


class SignedArtifactURL(BaseModel):
    artifact_id: str
    url: str
    expires_at: datetime | None = None
