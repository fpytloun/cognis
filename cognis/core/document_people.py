"""Owner-controlled sharing with signed-in people across a document lineage."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.document_sharing import owned_document
from cognis.core.feedback.primitives import FeedbackError, affected
from cognis.store.document_visibility import (
    person_grant_deliverable_clause,
    unmanaged_deliverable_clause,
)
from cognis.store.models import (
    ArtifactRecordRow,
    AuditLog,
    DeliverableRow,
    DocumentUserGrant,
)
from cognis.store.queries import disabled_user_emails, get_active_user

DocumentKind = Literal["artifact", "deliverable"]


class PersonGrantRequest(BaseModel):
    """Explicit desired access plus the version the owner reviewed."""

    model_config = ConfigDict(extra="forbid")
    principal_email: str = Field(min_length=3, max_length=320)
    expected_version: int = Field(ge=0)
    allow_comments: bool = False
    allow_actions: bool = False
    revoked: bool = False


class PersonGrant(BaseModel):
    """Revoked records retain their versions to prevent revoke/regrant ABA."""

    principal_email: str
    allow_comments: bool
    allow_actions: bool = False
    version: int
    revoked: bool
    principal_disabled: bool = False


class PeoplePage(BaseModel):
    kind: DocumentKind
    lineage_id: str
    items: list[PersonGrant]


async def people(db: AsyncSession, email: str, kind: DocumentKind, ref: str) -> PeoplePage:
    """Only the owner can enumerate direct recipients."""
    row = await owned_document(db, kind, ref, email)
    if kind == "deliverable" and not await db.scalar(
        sa.select(person_grant_deliverable_clause(row, None))
    ):
        raise LookupError("Document not found")
    lineage = row.lineage_id or ref
    grants = (
        await db.scalars(
            sa.select(DocumentUserGrant)
            .where(
                DocumentUserGrant.kind == kind,
                DocumentUserGrant.lineage_id == lineage,
                DocumentUserGrant.owner_email == email,
            )
            .order_by(DocumentUserGrant.principal_email)
        )
    ).all()
    disabled = await disabled_user_emails(db, (item.principal_email for item in grants))
    return PeoplePage(
        kind=kind,
        lineage_id=lineage,
        items=[
            PersonGrant(
                principal_email=item.principal_email,
                allow_comments=item.allow_comments,
                allow_actions=item.allow_actions,
                version=item.version,
                revoked=item.revoked,
                principal_disabled=item.principal_email in disabled,
            )
            for item in grants
        ],
    )


async def set_person(
    db: AsyncSession, email: str, kind: DocumentKind, ref: str, request: PersonGrantRequest
) -> PeoplePage:
    """Serialize with document edits; CAS fences concurrent grants and revocation."""
    row = await owned_document(db, kind, ref, email, lock=True)
    principal = request.principal_email.strip().lower()
    # A channel output's existing participant grant can be changed or revoked;
    # sharing it with anyone new needs a regular chat to publish it first.
    if kind == "deliverable" and not await db.scalar(
        sa.select(
            unmanaged_deliverable_clause(row)
            if request.expected_version == 0
            else person_grant_deliverable_clause(row, principal)
        )
    ):
        raise LookupError("Document not found")
    if principal == email or (not request.revoked and await get_active_user(db, principal) is None):
        raise FeedbackError(422, "invalid_recipient", "Choose another active Cognis user")
    values = dict(
        kind=kind,
        lineage_id=row.lineage_id or ref,
        principal_email=principal,
        owner_email=email,
        allow_comments=request.allow_comments,
        allow_actions=request.allow_actions,
        revoked=request.revoked,
        updated_at=datetime.now(UTC),
    )
    if request.expected_version == 0:
        if request.revoked:
            raise FeedbackError(409, "version_conflict", "Reload sharing before changing access")
        result = await _insert_grant(db, values)
    else:
        result = await db.execute(
            sa.update(DocumentUserGrant)
            .where(
                DocumentUserGrant.kind == kind,
                DocumentUserGrant.lineage_id == values["lineage_id"],
                DocumentUserGrant.principal_email == principal,
                DocumentUserGrant.owner_email == email,
                DocumentUserGrant.version == request.expected_version,
            )
            .values(
                allow_comments=request.allow_comments,
                allow_actions=request.allow_actions,
                revoked=request.revoked,
                updated_at=values["updated_at"],
                version=request.expected_version + 1,
            )
        )
    if affected(result) != 1:
        raise FeedbackError(
            409, "version_conflict", "Access changed; reload sharing before retrying"
        )
    await db.commit()
    return await people(db, email, kind, ref)


async def _insert_grant(db: AsyncSession, values: dict[str, Any]) -> Any:
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    return await db.execute(
        insert(DocumentUserGrant).values(**values, version=1).on_conflict_do_nothing()
    )


async def _attachment_document(
    db: AsyncSession, owner_email: str, attachment: dict[str, Any]
) -> tuple[DocumentKind, str, str] | None:
    """Return ``(kind, ref, lineage_id)`` of an owner's attached document.

    A deliverable's Markdown copy, which deliveries carried before deliverables were
    sent natively, is the deliverable document itself.
    """
    from cognis.core.artifact_inputs import is_deliverable_attachment

    ref = str(attachment.get("artifact_id") or "")
    if is_deliverable_attachment(attachment):
        return "deliverable", ref, str(attachment["deliverable"]["lineage_id"] or ref)
    row = await db.get(ArtifactRecordRow, ref)
    if row is None or row.owner_email != owner_email:
        return None
    if row.purpose == "conversation_deliverable":
        document = await db.get(DeliverableRow, ref)
        return "deliverable", ref, (document.lineage_id if document else None) or ref
    return "artifact", ref, row.lineage_id or ref


async def person_share_target(
    db: AsyncSession, owner_email: str, attachment: dict[str, Any]
) -> tuple[DocumentKind, str, str] | None:
    """Return ``(kind, ref, lineage_id)`` when sending an attachment shares its document.

    Deliverables and Library documents are shared like Library people sharing.
    Temporary, expiring, tool-output and other non-Library artifacts are not; the
    recipient keeps delivery-scoped access to the exact bytes instead.
    """
    target = await _attachment_document(db, owner_email, attachment)
    if target is None or target[0] == "deliverable":
        return target
    try:
        row = await owned_document(db, "artifact", target[1], owner_email)
    except LookupError:
        return None
    if (
        not isinstance(row, ArtifactRecordRow)
        or row.status == "temporary"
        or row.expires_at is not None
        or row.namespace in {"avatars", "tool_outputs"}
    ):
        return None
    return target


async def person_access_revoked(
    db: AsyncSession, kind: DocumentKind, lineage_id: str, principal_email: str
) -> bool:
    """Return whether the document owner revoked this person's access to a lineage."""
    grant = await db.get(DocumentUserGrant, (kind, lineage_id, principal_email.strip().lower()))
    return grant is not None and grant.revoked


async def revoked_person_refs(
    db: AsyncSession, owner_email: str, principal_email: str, attachments: list[dict[str, Any]]
) -> list[str]:
    """Return attachment refs whose document access the owner revoked for this person.

    This covers every attached document, including ones a send would not share, so a
    revoked person cannot receive the bytes through a delivery instead.
    """
    revoked: list[str] = []
    for attachment in attachments:
        target = await _attachment_document(db, owner_email, attachment)
        if target is not None and await person_access_revoked(
            db, target[0], target[2], principal_email
        ):
            revoked.append(target[1])
    return revoked


async def grant_person_on_send(
    db: AsyncSession,
    *,
    owner_email: str,
    agent_id: str | None,
    kind: DocumentKind,
    ref: str,
    principal_email: str,
    delivery_id: str,
) -> Literal["created", "existing", "revoked"]:
    """Give a delivery recipient read access to the whole lineage, as Library sharing does.

    Existing grants keep their permissions; a revoked grant is never reopened and is
    reported as ``"revoked"`` without an audit entry. The lineage lock serializes this
    with revisions and owner edits; the caller's transaction owns the commit. A channel
    output is shared only with its own channel's participant.
    """
    row = await owned_document(db, kind, ref, owner_email, lock=True)
    principal = principal_email.strip().lower()
    if kind == "deliverable" and not await db.scalar(
        sa.select(person_grant_deliverable_clause(row, principal))
    ):
        raise LookupError("Document not found")
    lineage_id = row.lineage_id or ref
    outcome: Literal["created", "existing", "revoked"] = "existing"
    existing = await db.get(DocumentUserGrant, (kind, lineage_id, principal))
    if existing is None:
        if await get_active_user(db, principal) is None:
            raise LookupError("Recipient is unavailable")
        await _insert_grant(
            db,
            dict(
                kind=kind,
                lineage_id=lineage_id,
                principal_email=principal,
                owner_email=owner_email,
                allow_comments=False,
                allow_actions=False,
                revoked=False,
                updated_at=datetime.now(UTC),
            ),
        )
        existing = await db.get(
            DocumentUserGrant, (kind, lineage_id, principal), populate_existing=True
        )
        outcome = "created"
    if existing is None or existing.owner_email != owner_email:
        raise LookupError("Document not found")
    if existing.revoked:
        return "revoked"
    db.add(
        AuditLog(
            log_id=f"audit_{uuid.uuid4().hex[:12]}",
            event_type="document_person_grant",
            user_email=owner_email,
            agent_id=agent_id,
            details={
                "source": "channel_send",
                "kind": kind,
                "lineage_id": lineage_id,
                "content_ref": ref,
                "principal_email": principal,
                "delivery_id": delivery_id,
                "result": outcome,
            },
        )
    )
    return outcome
