"""Shared authorization and hydration for explicit artifact inputs."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from cognis.core.artifact_access import artifact_authorized_for_conversation
from cognis.models.artifact import AttachmentRef
from cognis.store.content_liveness import artifact_row_is_live
from cognis.store.queries import (
    get_artifact_record,
    get_conversation,
    get_managed_conversation_link_for_target,
)

MAX_EXPLICIT_ARTIFACTS = 10
MAX_OUTBOUND_ARTIFACT_BYTES = 25 * 1024 * 1024
MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES = 50 * 1024 * 1024
OUTBOUND_ARTIFACT_GRANT_KEY = "_delivery_authorization"
# Outbox entries for deliverables carry the document reference, not bytes. Each
# channel renders them natively (app) or exports the sent revision (external).
DELIVERABLE_ATTACHMENT_MIME = "application/vnd.cognis.deliverable"
_OUTBOUND_MIME_TYPES = frozenset(
    {
        "application/json",
        "application/pdf",
        "application/zip",
        "audio/aac",
        "audio/flac",
        "audio/m4a",
        "audio/mpeg",
        "audio/mp4",
        "audio/ogg",
        "audio/wav",
        "audio/webm",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
        "text/csv",
        "text/markdown",
        "text/plain",
        "video/mp4",
        "video/webm",
    }
)


async def resolve_owned_artifact_refs(
    session_factory: Any,
    artifact_ids: object,
    *,
    user_email: str,
    conversation_id: str,
    agent_id: str | None = None,
) -> list[AttachmentRef]:
    """Resolve ordered persisted artifacts owned by the current user."""

    if artifact_ids is None:
        return []
    if (
        not isinstance(artifact_ids, Sequence)
        or isinstance(artifact_ids, (str, bytes))
        or len(artifact_ids) > MAX_EXPLICIT_ARTIFACTS
    ):
        raise ValueError(f"artifact_ids must contain at most {MAX_EXPLICIT_ARTIFACTS} IDs")
    refs: list[AttachmentRef] = []
    async with session_factory() as session:
        for raw_id in artifact_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError("artifact_ids must contain persisted Cognis artifact IDs")
            artifact_id = raw_id.strip()
            record = await get_artifact_record(session, artifact_id)
            expires_at = getattr(record, "expires_at", None)
            authorized = await artifact_authorized_for_conversation(
                session,
                artifact=record,
                owner_email=user_email,
                conversation_id=conversation_id,
                agent_id=agent_id,
            )
            if (
                record is None
                or record.artifact_id != artifact_id
                or not authorized
                or not artifact_row_is_live(record)
                or (
                    expires_at is not None
                    and (
                        expires_at.replace(tzinfo=UTC)
                        if expires_at.tzinfo is None
                        else expires_at.astimezone(UTC)
                    )
                    <= datetime.now(UTC)
                )
                or not record.mime_type
                or not record.filename
                or record.size_bytes < 0
            ):
                raise ValueError(f"Artifact is unavailable: {artifact_id}")
            refs.append(
                AttachmentRef(
                    artifact_id=artifact_id,
                    kind=record.kind,
                    mime_type=record.mime_type,
                    filename=record.filename,
                    size_bytes=record.size_bytes,
                )
            )
    return refs


def is_deliverable_attachment(value: object) -> bool:
    """Return whether an outbox attachment names a deliverable document."""
    return (
        isinstance(value, dict)
        and value.get("mime_type") == DELIVERABLE_ATTACHMENT_MIME
        and str(value.get("artifact_id") or "").startswith("dlv_")
        and isinstance(value.get("deliverable"), dict)
    )


async def resolve_outbound_content_refs(
    session_factory: Any,
    content_refs: Sequence[str],
    *,
    user_email: str,
    conversation_id: str,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    """Resolve explicit outbound refs into ordered, authorized outbox attachments.

    Artifacts keep their stored bytes. A ``dlv_`` ref resolves to the deliverable
    itself rather than the Markdown fallback copy stored under the same ID.
    """
    from cognis.core.content_refs import is_deliverable_ref

    if len(content_refs) > MAX_EXPLICIT_ARTIFACTS:
        raise ValueError(f"artifact_ids must contain at most {MAX_EXPLICIT_ARTIFACTS} IDs")
    deliverable_refs = [ref for ref in content_refs if is_deliverable_ref(ref)]
    if len(set(deliverable_refs)) != len(deliverable_refs):
        raise ValueError("artifact_ids lists a deliverable more than once; send it once")
    artifact_refs = await resolve_owned_artifact_refs(
        session_factory,
        [ref for ref in content_refs if not is_deliverable_ref(ref)],
        user_email=user_email,
        conversation_id=conversation_id,
        agent_id=agent_id,
    )
    artifacts = iter(
        await authorize_outbound_artifact_refs(
            session_factory,
            artifact_refs,
            user_email=user_email,
            conversation_id=conversation_id,
            agent_id=agent_id,
        )
    )
    deliverables: dict[str, dict[str, Any]] = {}
    async with session_factory() as session:
        for ref in content_refs:
            if is_deliverable_ref(ref) and ref not in deliverables:
                deliverables[ref] = await _authorize_outbound_deliverable(
                    session,
                    ref,
                    user_email=user_email,
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                )
    return [
        deliverables[ref] if is_deliverable_ref(ref) else next(artifacts) for ref in content_refs
    ]


async def authorize_channel_final_deliverable(
    session: Any,
    deliverable_id: str,
    *,
    user_email: str,
    conversation_id: str,
    participant_email: str,
) -> dict[str, Any]:
    """Authorize a managed app channel's final document for its bound participant.

    Only the binding-validated managed final delivery calls this; it may send the
    channel's own (otherwise fenced) output to that participant and nobody else.
    """

    return await _authorize_outbound_deliverable(
        session,
        deliverable_id,
        user_email=user_email,
        conversation_id=conversation_id,
        agent_id=None,
        channel_participant=participant_email,
    )


async def _authorize_outbound_deliverable(
    session: Any,
    deliverable_id: str,
    *,
    user_email: str,
    conversation_id: str,
    agent_id: str | None,
    channel_participant: str | None = None,
) -> dict[str, Any]:
    from cognis.store.queries import get_deliverable

    accessor = await get_conversation(session, conversation_id)
    if accessor is None or accessor.user_email != user_email:
        raise ValueError("Artifact authorization conversation is unavailable")
    resolved_agent_id = agent_id or accessor.agent_id
    row = await get_deliverable(session, deliverable_id)
    if row is None or not await _sendable_deliverable(
        session,
        row,
        owner_email=user_email,
        accessor_conversation_id=conversation_id,
        accessor_agent_id=resolved_agent_id,
        channel_participant=channel_participant,
    ):
        raise ValueError(
            f"Deliverable is unavailable: {deliverable_id}. "
            "Only your own published deliverables can be sent."
        )
    grant = await _outbound_grant(
        session,
        user_email=user_email,
        conversation_id=conversation_id,
        agent_id=resolved_agent_id,
        source_conversation_id=row.conversation_id,
    )
    grant["content_kind"] = "deliverable"
    return {
        "artifact_id": row.deliverable_id,
        "kind": "file",
        "mime_type": DELIVERABLE_ATTACHMENT_MIME,
        "filename": str(row.title or row.deliverable_id),
        "size_bytes": 0,
        "deliverable": {
            "lineage_id": row.lineage_id or row.deliverable_id,
            "revision": row.revision or 1,
            "title": row.title,
            "format": row.format,
        },
        OUTBOUND_ARTIFACT_GRANT_KEY: grant,
    }


async def _sendable_deliverable(
    session: Any,
    row: Any,
    *,
    owner_email: str,
    accessor_conversation_id: Any,
    accessor_agent_id: Any,
    channel_participant: str | None = None,
) -> bool:
    """Only the owner re-shares a live, unmanaged document its agent may read.

    The one exception is a managed app channel's final delivery
    (``channel_participant`` set): that channel conversation may send its own
    output to its bound participant.
    """
    import sqlalchemy as sa

    from cognis.core.content_refs import authorize_deliverable_access
    from cognis.store.document_visibility import (
        channel_output_clause,
        unmanaged_deliverable_clause,
    )
    from cognis.store.models import DELIVERABLE_LIVE_STATUSES

    if (
        row.owner_email != owner_email
        or row.status not in DELIVERABLE_LIVE_STATUSES
        or not isinstance(accessor_conversation_id, str)
        or not isinstance(accessor_agent_id, str)
    ):
        return False
    if not await session.scalar(sa.select(unmanaged_deliverable_clause(row))) and not (
        channel_participant is not None
        and row.conversation_id == accessor_conversation_id
        and await session.scalar(sa.select(channel_output_clause(row, channel_participant)))
    ):
        return False
    return (
        await authorize_deliverable_access(
            session,
            row,
            owner_email,
            accessor_conversation_id=accessor_conversation_id,
            accessor_agent_id=accessor_agent_id,
        )
        is not None
    )


async def _outbound_grant(
    session: Any,
    *,
    user_email: str,
    conversation_id: str,
    agent_id: str,
    source_conversation_id: str | None,
) -> dict[str, Any]:
    grant: dict[str, Any] = {
        "version": 2,
        "owner_email": user_email,
        "accessor_conversation_id": conversation_id,
        "accessor_agent_id": agent_id,
        "source_conversation_id": source_conversation_id,
        "scope": "agent",
    }
    accessor_link = await get_managed_conversation_link_for_target(
        session, conversation_id, user_email=user_email
    )
    if accessor_link is not None:
        grant["accessor_link_id"] = accessor_link.link_id
        grant["accessor_owner_epoch"] = accessor_link.owner_epoch
    return grant


async def authorize_outbound_artifact_refs(
    session_factory: Any,
    refs: Sequence[AttachmentRef | dict[str, Any]],
    *,
    user_email: str,
    conversation_id: str,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    """Persist the exact artifact grant used to authorize an outbound send."""

    async with session_factory() as session:
        return await authorize_outbound_artifact_refs_in_session(
            session,
            refs,
            user_email=user_email,
            conversation_id=conversation_id,
            agent_id=agent_id,
        )


async def authorize_outbound_artifact_refs_in_session(
    session: Any,
    refs: Sequence[AttachmentRef | dict[str, Any]],
    *,
    user_email: str,
    conversation_id: str,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    if len(refs) > MAX_EXPLICIT_ARTIFACTS:
        raise ValueError(f"At most {MAX_EXPLICIT_ARTIFACTS} artifacts can be sent")
    if not refs:
        return []
    total_size = 0
    authorized: list[dict[str, Any]] = []
    accessor = await get_conversation(session, conversation_id)
    if accessor is None or accessor.user_email != user_email:
        raise ValueError("Artifact authorization conversation is unavailable")
    resolved_agent_id = agent_id or accessor.agent_id
    for value in refs:
        if isinstance(value, dict) and not value.get("artifact_id"):
            mime_type = str(value.get("mime_type") or "").casefold()
            content_b64 = value.get("content_b64")
            if mime_type not in _OUTBOUND_MIME_TYPES or not isinstance(content_b64, str):
                raise ValueError("Unsupported inline outbound attachment")
            try:
                content = base64.b64decode(content_b64, validate=True)
            except Exception as exc:
                raise ValueError("Inline outbound attachment is not valid base64") from exc
            if len(content) > MAX_OUTBOUND_ARTIFACT_BYTES:
                raise ValueError(f"Outbound artifact exceeds {MAX_OUTBOUND_ARTIFACT_BYTES} bytes")
            total_size += len(content)
            if total_size > MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES:
                raise ValueError(
                    f"Outbound artifacts exceed {MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES} bytes"
                )
            authorized.append({**value, "size_bytes": len(content), "mime_type": mime_type})
            continue
        ref = value if isinstance(value, AttachmentRef) else AttachmentRef.model_validate(value)
        record = await get_artifact_record(session, ref.artifact_id)
        if record is None:
            raise ValueError(f"Artifact is unavailable: {ref.artifact_id}")
        if not await artifact_authorized_for_conversation(
            session,
            artifact=record,
            owner_email=user_email,
            conversation_id=conversation_id,
            agent_id=resolved_agent_id,
        ):
            raise ValueError(f"Artifact is unavailable: {ref.artifact_id}")
        _validate_outbound_record(record, ref)
        total_size += record.size_bytes
        if total_size > MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES:
            raise ValueError(f"Outbound artifacts exceed {MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES} bytes")
        grant = await _outbound_grant(
            session,
            user_email=user_email,
            conversation_id=conversation_id,
            agent_id=resolved_agent_id,
            source_conversation_id=record.conversation_id,
        )
        payload = safe_attachment_metadata([ref])[0]
        payload[OUTBOUND_ARTIFACT_GRANT_KEY] = grant
        authorized.append(payload)
    return authorized


async def outbound_artifact_grant_is_valid(
    session: Any,
    *,
    attachment: dict[str, Any],
    artifact: Any | None,
    owner_email: str,
    channel_participant: str | None = None,
) -> bool:
    """Revalidate an attachment against the exact persisted authorization grant.

    For a deliverable attachment ``artifact`` is ignored; the document is reloaded.
    ``channel_participant`` is set only by a binding-validated managed app channel
    final delivery (see ``authorize_channel_final_deliverable``).
    """

    grant = attachment.get(OUTBOUND_ARTIFACT_GRANT_KEY)
    if is_deliverable_attachment(attachment):
        from cognis.store.queries import get_deliverable

        if (
            not isinstance(grant, dict)
            or grant.get("version") != 2
            or grant.get("content_kind") != "deliverable"
            or grant.get("owner_email") != owner_email
            or not await _accessor_link_valid(session, grant, owner_email)
        ):
            return False
        row = await get_deliverable(session, str(attachment["artifact_id"]))
        return row is not None and await _sendable_deliverable(
            session,
            row,
            owner_email=owner_email,
            accessor_conversation_id=grant.get("accessor_conversation_id"),
            accessor_agent_id=grant.get("accessor_agent_id"),
            channel_participant=channel_participant,
        )
    if isinstance(grant, dict) and grant.get("version") == 2:
        if artifact is None or grant.get("owner_email") != owner_email:
            return False
        try:
            _validate_outbound_record(artifact, AttachmentRef.model_validate(attachment))
        except ValueError:
            return False
        if not await _accessor_link_valid(session, grant, owner_email):
            return False
        return await artifact_authorized_for_conversation(
            session,
            artifact=artifact,
            owner_email=owner_email,
            conversation_id=grant.get("accessor_conversation_id"),
            agent_id=grant.get("accessor_agent_id"),
        )
    # Retain validation of already-queued v1 outbox payloads during rollout.
    if not isinstance(grant, dict) or grant.get("version") != 1 or artifact is None:
        return False
    if grant.get("owner_email") != owner_email or artifact.owner_email != owner_email:
        return False
    if not artifact_row_is_live(artifact):
        return False
    expires_at = getattr(artifact, "expires_at", None)
    if expires_at is not None:
        normalized_expiry = (
            expires_at.replace(tzinfo=UTC)
            if expires_at.tzinfo is None
            else expires_at.astimezone(UTC)
        )
        if normalized_expiry <= datetime.now(UTC):
            return False
    if artifact.conversation_id != grant.get("source_conversation_id"):
        return False
    try:
        _validate_outbound_record(artifact, AttachmentRef.model_validate(attachment))
    except ValueError:
        return False
    scope = grant.get("scope")
    if scope == "owner_global":
        return artifact.conversation_id is None
    accessor_id = grant.get("accessor_conversation_id")
    if not isinstance(accessor_id, str):
        return False
    accessor = await get_conversation(session, accessor_id)
    if (
        accessor is None
        or accessor.user_email != owner_email
        or accessor.agent_id != grant.get("accessor_agent_id")
    ):
        return False
    if scope == "conversation":
        return bool(artifact.conversation_id == accessor_id)
    if scope not in {"ancestor", "descendant"}:
        return False
    target_conversation_id = accessor_id if scope == "ancestor" else artifact.conversation_id
    link = await get_managed_conversation_link_for_target(
        session,
        target_conversation_id=target_conversation_id,
    )
    return bool(
        link is not None
        and link.link_id == grant.get("descendant_link_id")
        and link.owner_epoch == grant.get("descendant_owner_epoch")
        and link.conversation_state == "open"
        and await artifact_authorized_for_conversation(
            session,
            artifact=artifact,
            owner_email=owner_email,
            conversation_id=accessor_id,
            agent_id=grant.get("accessor_agent_id"),
        )
    )


async def _accessor_link_valid(session: Any, grant: dict[str, Any], owner_email: str) -> bool:
    """A grant made from a managed conversation lapses when that link changes."""
    if not grant.get("accessor_link_id"):
        return True
    accessor_conversation_id = grant.get("accessor_conversation_id")
    if not isinstance(accessor_conversation_id, str) or not accessor_conversation_id:
        return False
    link = await get_managed_conversation_link_for_target(
        session, accessor_conversation_id, user_email=owner_email
    )
    return (
        link is not None
        and link.link_id == grant["accessor_link_id"]
        and link.owner_epoch == grant.get("accessor_owner_epoch")
        and link.conversation_state == "open"
    )


def validate_outbound_attachment_batch(
    attachments: Sequence[dict[str, Any]],
) -> None:
    if len(attachments) > MAX_EXPLICIT_ARTIFACTS:
        raise ValueError(f"At most {MAX_EXPLICIT_ARTIFACTS} artifacts can be sent")
    total = 0
    for item in attachments:
        mime_type = str(item.get("mime_type") or "").casefold()
        size_bytes = item.get("size_bytes")
        if mime_type not in _OUTBOUND_MIME_TYPES:
            raise ValueError(f"Unsupported outbound artifact MIME type: {mime_type or 'missing'}")
        if not isinstance(size_bytes, int) or size_bytes < 0:
            raise ValueError("Outbound artifact size metadata is invalid")
        if size_bytes > MAX_OUTBOUND_ARTIFACT_BYTES:
            raise ValueError(f"Outbound artifact exceeds {MAX_OUTBOUND_ARTIFACT_BYTES} bytes")
        total += size_bytes
        if total > MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES:
            raise ValueError(f"Outbound artifacts exceed {MAX_OUTBOUND_ARTIFACT_TOTAL_BYTES} bytes")


def _validate_outbound_record(record: Any, ref: AttachmentRef) -> None:
    if record.mime_type.casefold() not in _OUTBOUND_MIME_TYPES:
        raise ValueError(f"Unsupported outbound artifact MIME type: {record.mime_type}")
    if record.size_bytes > MAX_OUTBOUND_ARTIFACT_BYTES:
        raise ValueError(f"Outbound artifact exceeds {MAX_OUTBOUND_ARTIFACT_BYTES} bytes")
    if (
        ref.mime_type.casefold() != record.mime_type.casefold()
        or ref.size_bytes != record.size_bytes
        or ref.filename != record.filename
    ):
        raise ValueError(f"Artifact metadata changed: {ref.artifact_id}")


def safe_attachment_metadata(value: object) -> list[dict[str, object]]:
    """Return metadata that cannot expose bytes, local paths, or provider URLs."""

    if not isinstance(value, list):
        return []
    result: list[dict[str, object]] = []
    for item in value:
        try:
            ref = item if isinstance(item, AttachmentRef) else AttachmentRef.model_validate(item)
        except Exception:
            continue
        entry: dict[str, object] = {
            "artifact_id": ref.artifact_id,
            "kind": ref.kind.value,
            "mime_type": ref.mime_type,
            "filename": ref.filename,
            "size_bytes": ref.size_bytes,
        }
        if is_deliverable_attachment(item):
            document = item["deliverable"]
            entry["deliverable"] = {
                key: document.get(key) for key in ("lineage_id", "revision", "title", "format")
            }
        result.append(entry)
    return result
