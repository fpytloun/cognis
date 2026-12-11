"""Private mutable authoring, with publication owned by the normal write services.

Draft edits lock the conversation scope then CAS the version. Publication fences
that same version inside the publication transaction; its deletion and the replay
anchor commit together with the real revision and feedback. Cancellation belongs
to the caller. Reads never extend retention or create public capabilities.
"""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from cognis import json_codec as json
from cognis.artifacts.store import sanitize_artifact_filename
from cognis.core.artifact_revisions import (
    ARTIFACT_WRITE_MAX_BYTES,
    ContentActor,
    authorize_artifact_revision_target,
    validate_document_content,
)
from cognis.core.content_projects import lock_document_scope
from cognis.core.content_refs import RICH_SOURCE_MIME_TYPE, authorize_supersedes_target
from cognis.models.deliverable import ArtifactRevisionError
from cognis.models.tool import ToolResult
from cognis.store.models import ArtifactRecordRow, DocumentDraftRow

# Reuse A4's bounded batch budget as the private working-set cap.
DRAFT_MAX_PER_OWNER = 100
DRAFT_TTL = timedelta(hours=24)


def publication_id(draft_id: str, version: int, kind: str) -> str:
    """Derive one immutable revision identity for a working version."""
    prefix = "dlv" if kind == "deliverable" else "art"
    return prefix + "_" + uuid.uuid5(uuid.NAMESPACE_URL, f"cognis:draft:{draft_id}:{version}").hex


def publication_anchor(draft_id: str) -> str:
    """Keep a replay lookup without exposing a private ID in public metadata."""
    return "draft:" + hashlib.sha256(draft_id.encode()).hexdigest()


def reject_draft_references(content: bytes) -> None:
    """Never embed a private working reference in a published document."""
    if re.search(rb"\bdrf_[0-9a-f]{32}\b", content):
        raise ArtifactRevisionError(
            "draft_reference", "Published documents cannot reference drafts.", path="$.content"
        )


async def resolve_draft(
    session: AsyncSession, draft_id: str, actor: ContentActor
) -> DocumentDraftRow:
    """Resolve only the exact authoring identity, including across session rotation."""
    row = await session.get(DocumentDraftRow, draft_id)
    if (
        row is None
        or actor.human
        or not actor.agent_id
        or not actor.conversation_id
        or (row.owner_email, row.agent_id, row.conversation_id)
        != (actor.user_email, actor.agent_id, actor.conversation_id)
    ):
        raise ArtifactRevisionError("draft_not_found", "Draft not found.")
    expires = (
        row.expires_at.replace(tzinfo=UTC) if row.expires_at.tzinfo is None else row.expires_at
    )
    if expires <= datetime.now(UTC):
        raise ArtifactRevisionError("draft_expired", "draft expired")
    return row


async def draft_facts(session: AsyncSession, row: DocumentDraftRow) -> dict[str, Any]:
    """Return private mutable identity and early staleness feedback."""
    from cognis.store.queries import get_artifact_lineage_head, get_deliverable_lineage_head

    head_id = None
    if row.base_lineage_id:
        if row.kind == "deliverable":
            head = await get_deliverable_lineage_head(session, row.base_lineage_id)
            head_id = head.deliverable_id if head else None
        else:
            artifact_head = await get_artifact_lineage_head(session, row.base_lineage_id)
            head_id = artifact_head.artifact_id if artifact_head else None
    return {
        "artifact_id": row.draft_id,
        "draft": True,
        "draft_version": row.version,
        "base_revision_id": row.base_revision_id,
        "base_is_head": row.base_revision_id == head_id,
        "head_id": head_id,
        "filename": row.filename,
        "mime_type": row.mime_type,
        "size_bytes": len(row.content),
        "content_hash": hashlib.sha256(row.content).hexdigest(),
        "updated_at": row.updated_at.replace(tzinfo=UTC).isoformat(),
        "expires_at": row.expires_at.replace(tzinfo=UTC).isoformat(),
    }


async def draft_feedback(
    row: DocumentDraftRow, *, session_factory: Any, artifact_store: Any, actor: ContentActor
) -> dict[str, Any]:
    """Check without preventing invalid intermediate edits."""
    from cognis.core.deliverable_authoring import (
        DeliverableAuthoringError,
        resolve_deliverable_authoring,
    )
    from cognis.core.rich_composition import composition_hints
    from cognis.models.deliverable import DeliverableRevisionError, RichPayloadValidationError

    errors: list[dict[str, Any]] = []
    hints: list[Any] = []
    try:
        validate_document_content(row.content, row.mime_type)
        reject_draft_references(row.content)
        if row.kind == "deliverable":
            args: dict[str, Any]
            if row.mime_type == RICH_SOURCE_MIME_TYPE:
                args = {"action": "rich", "payload": json.loads(row.content.decode())}
            else:
                args = {
                    "content": row.content.decode(),
                    "format": {
                        "text/markdown": "markdown",
                        "text/html": "html",
                    }.get(row.mime_type, "plain"),
                }
            if row.base_revision_id:
                args["supersedes"] = row.base_revision_id
            authoring = await resolve_deliverable_authoring(
                args,
                session_factory=session_factory,
                artifact_store=artifact_store,
                owner_email=actor.user_email,
                conversation_id=row.conversation_id,
                agent_id=actor.agent_id,
            )
            hints = composition_hints(authoring.rich)
            await authorize_draft_media(
                authoring,
                row,
                session_factory=session_factory,
                artifact_store=artifact_store,
                actor=actor,
            )
    except (DeliverableRevisionError, DeliverableAuthoringError, RichPayloadValidationError) as exc:
        errors.append(
            {
                "code": getattr(exc, "code", getattr(exc, "reason", "invalid_content")),
                "path": getattr(exc, "path", None) or "$.content",
                "message": str(exc),
            }
        )
    except (UnicodeDecodeError, ValueError) as exc:
        errors.append({"code": "invalid_content", "path": "$.content", "message": str(exc)})
    return {"validation_errors": errors, "composition_hints": hints}


async def authorize_draft_media(
    authoring: Any,
    row: DocumentDraftRow,
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
) -> None:
    """Resolve preview media through the same non-retaining validation as publication."""
    from cognis.core.deliverable_media import authorize_rich_media

    if authoring.rich is not None:
        async with session_factory() as db:
            await authorize_rich_media(
                db,
                artifact_store,
                authoring.rich,
                owner_email=actor.user_email,
                accessor_conversation_id=row.conversation_id,
                accessor_agent_id=actor.agent_id,
                retain=False,
                base_revision_id=row.base_revision_id,
            )


async def _base(session: AsyncSession, actor: ContentActor, ref: str) -> tuple[str, str, str]:
    if ref.startswith("dlv_"):
        row = await authorize_supersedes_target(
            session,
            ref,
            user_email=actor.user_email,
            accessor_conversation_id=actor.conversation_id,
            accessor_agent_id=actor.agent_id,
            accessor_session_id=actor.session_id,
        )
        if row.step_run_id:
            raise ArtifactRevisionError("step_owned_deliverable", "Cannot draft a step output.")
        mime = (
            RICH_SOURCE_MIME_TYPE
            if row.format == "rich"
            else {
                "markdown": "text/markdown",
                "html": "text/html",
                "plain": "text/plain",
            }[row.format]
        )
        return "deliverable", row.lineage_id or ref, mime
    artifact = await authorize_artifact_revision_target(session, actor, ref)
    return "artifact", artifact.lineage_id or ref, artifact.mime_type


async def edit_draft(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    arguments: dict[str, Any],
    content: bytes | None = None,
    staged: Any = None,
    transaction_participant: Any = None,
    source_tool_call_id: str | None = None,
) -> dict[str, Any]:
    """Create, atomically edit, explicitly rebase, or discard a private draft."""
    from cognis.core.binary_transfers import (
        COPIED_TRANSFER_STATES,
        BinaryTransferService,
        lock_transfer_publication,
    )
    from cognis.core.document_patches import apply_document_patch

    if not actor.agent_id or not actor.conversation_id or actor.human:
        raise ArtifactRevisionError("invalid_context", "Drafts require an authoring conversation.")
    supersedes = arguments.get("supersedes")
    editing = isinstance(supersedes, str) and supersedes.startswith("drf_")
    terminal = [key for key in ("publish", "discard") if arguments.get(key)]
    sources = [key for key in ("content", "patch", "edits") if key in arguments]
    if (
        len(terminal) > 1
        or len(sources) > 1
        or (
            terminal
            and (
                sources
                or arguments.get("rebase_to")
                or arguments.get("draft")
                or staged is not None
            )
        )
    ):
        raise ArtifactRevisionError("invalid_draft_operation", "Use one draft operation per call.")
    if arguments.get("publish"):
        if staged or not editing:
            raise ArtifactRevisionError(
                "invalid_draft_operation", "publish requires drf_ supersedes."
            )
        assert isinstance(supersedes, str)
        return await publish_draft(
            session_factory=session_factory,
            artifact_store=artifact_store,
            actor=actor,
            draft_id=supersedes,
            expected_version=arguments.get("expected_version"),
            transaction_participant=transaction_participant,
            source_tool_call_id=source_tool_call_id,
        )
    if staged is not None:
        if staged.size_bytes > ARTIFACT_WRITE_MAX_BYTES:
            raise ArtifactRevisionError(
                "draft_size_limit", f"Draft exceeds {ARTIFACT_WRITE_MAX_BYTES} bytes."
            )
        if staged.state not in COPIED_TRANSFER_STATES:
            try:
                content, _ = await artifact_store.async_load(
                    staged.namespace, staged.artifact_id, staged.filename
                )
            except FileNotFoundError:
                # A concurrent successful draft copy can already have retired
                # the staging object. Reconcile consumption under its DB lock.
                content = None
            if content is not None and (
                len(content) != staged.size_bytes
                or hashlib.sha256(content).hexdigest() != staged.sha256
            ):
                raise ArtifactRevisionError(
                    "invalid_transfer", "Transfer content integrity check failed."
                )
    if content is None and isinstance(arguments.get("content"), str):
        content = arguments["content"].encode()
    if (
        content is None
        and not editing
        and isinstance(supersedes, str)
        and ("patch" in arguments or "edits" in arguments)
    ):
        from cognis.core.document_patches import patch_document_source

        # Start the draft from the patched published revision; the base is authorized
        # again inside the draft transaction below.
        content, _filename, _mime = await patch_document_source(
            session_factory=session_factory,
            artifact_store=artifact_store,
            actor=actor,
            supersedes=supersedes,
            arguments=arguments,
        )
    draft_id: str = (
        str(supersedes)
        if editing
        else "drf_"
        + (
            uuid.uuid5(uuid.NAMESPACE_URL, "cognis:draft-transfer:" + staged.transfer_id).hex
            if staged
            else uuid.uuid4().hex
        )
    )
    async with session_factory() as db:
        if not editing:
            from cognis.store.models import User

            if db.get_bind().dialect.name == "sqlite":
                await db.execute(
                    sa.update(User)
                    .where(User.email == actor.user_email)
                    .values(updated_at=User.updated_at)
                )
            else:
                await db.execute(
                    sa.select(User).where(User.email == actor.user_email).with_for_update()
                )
        await lock_document_scope(db, actor.conversation_id)
        if transaction_participant is not None:
            await transaction_participant(db, draft_id, False)
        transfer = None
        if staged:
            transfer = await lock_transfer_publication(
                db,
                staged,
                owner_email=actor.user_email,
                session_id=actor.session_id,
                allow_copied=True,
            )
            if transfer.state in COPIED_TRANSFER_STATES:
                row = await resolve_draft(db, draft_id, actor)
                facts = await draft_facts(db, row)
                db.expunge(row)
                await db.rollback()
                await BinaryTransferService(session_factory, artifact_store).retire_copied_upload(
                    staged.transfer_id
                )
                return {
                    **facts,
                    **await draft_feedback(
                        row,
                        session_factory=session_factory,
                        artifact_store=artifact_store,
                        actor=actor,
                    ),
                }
            if content is None:
                raise ArtifactRevisionError("invalid_transfer", "Staged draft content is missing.")
        if editing:
            row = await resolve_draft(db, draft_id, actor)
            previous_version = row.version
            expected = arguments.get("expected_version")
            if expected is not None and expected != row.version:
                raise ArtifactRevisionError(
                    "draft_version_conflict", f"Current draft version is {row.version}."
                )
            if arguments.get("discard"):
                changed = await db.execute(
                    sa.delete(DocumentDraftRow).where(
                        DocumentDraftRow.draft_id == draft_id,
                        DocumentDraftRow.version == previous_version,
                    )
                )
                if changed.rowcount != 1:
                    raise ArtifactRevisionError(
                        "draft_version_conflict", "Draft changed; read it again."
                    )
                await db.commit()
                return {"artifact_id": draft_id, "discarded": True}
            if arguments.get("draft"):
                raise ArtifactRevisionError(
                    "invalid_draft_operation", "Do not use draft=true when editing."
                )
            rebase = arguments.get("rebase_to")
            if rebase:
                kind, lineage, _ = await _base(db, actor, rebase)
                if kind != row.kind or lineage != row.base_lineage_id:
                    raise ArtifactRevisionError(
                        "invalid_rebase", "Rebase must stay in the same lineage."
                    )
                facts = await draft_facts(db, row)
                if facts["head_id"] != rebase:
                    raise ArtifactRevisionError(
                        "invalid_rebase", "rebase_to must name the current head."
                    )
                row.base_revision_id = rebase
            if "patch" in arguments or "edits" in arguments:
                content = await asyncio.to_thread(
                    apply_document_patch, row.content, row.mime_type, arguments
                )
            if content is None and not rebase:
                raise ArtifactRevisionError(
                    "invalid_draft_operation", "Supply content, patch, edits, or rebase_to."
                )
            if content is not None:
                row.content = content
            row.version += 1
        else:
            if (
                arguments.get("discard")
                or arguments.get("rebase_to")
                or arguments.get("expected_version")
            ):
                raise ArtifactRevisionError(
                    "invalid_draft_operation", "Operation requires a draft."
                )
            if content is None:
                raise ArtifactRevisionError("invalid_content", "Draft content is required.")
            count = await db.scalar(
                sa.select(sa.func.count())
                .select_from(DocumentDraftRow)
                .where(
                    DocumentDraftRow.owner_email == actor.user_email,
                    DocumentDraftRow.expires_at > datetime.now(UTC),
                )
            )
            if count >= DRAFT_MAX_PER_OWNER:
                raise ArtifactRevisionError("draft_limit", "Too many active drafts.")
            mime = arguments.get("mime_type") or (
                staged.mime_type
                if staged
                else mimetypes.guess_type(arguments.get("filename") or "")[0] or "text/plain"
            )
            kind, lineage = ("deliverable" if mime == RICH_SOURCE_MIME_TYPE else "artifact"), None
            base_filename = None
            if supersedes:
                kind, lineage, base_mime = await _base(db, actor, supersedes)
                mime = arguments.get("mime_type") or base_mime
                if kind == "artifact":
                    base = await authorize_artifact_revision_target(db, actor, supersedes)
                    base_filename = base.filename
            row = DocumentDraftRow(
                draft_id=draft_id,
                kind=kind,
                owner_email=actor.user_email,
                agent_id=actor.agent_id,
                conversation_id=actor.conversation_id,
                base_lineage_id=lineage,
                base_revision_id=supersedes,
                filename=sanitize_artifact_filename(
                    arguments.get("filename")
                    or base_filename
                    or (staged.filename if staged else "draft")
                ),
                mime_type=mime,
                content=content,
                version=1,
                project_id=arguments.get("project_id"),
            )
            db.add(row)
            previous_version = None
        if len(row.content) > ARTIFACT_WRITE_MAX_BYTES:
            raise ArtifactRevisionError(
                "draft_size_limit", f"Draft exceeds {ARTIFACT_WRITE_MAX_BYTES} bytes."
            )
        now = datetime.now(UTC)
        row.updated_at, row.expires_at = now, now + DRAFT_TTL
        if previous_version is not None:
            # A conditional update also fences SQLite, where FOR UPDATE is a no-op.
            values = {
                key: getattr(row, key)
                for key in ("content", "version", "base_revision_id", "updated_at", "expires_at")
            }
            db.expunge(row)
            changed = await db.execute(
                sa.update(DocumentDraftRow)
                .where(
                    DocumentDraftRow.draft_id == draft_id,
                    DocumentDraftRow.version == previous_version,
                )
                .values(**values)
            )
            if changed.rowcount != 1:
                raise ArtifactRevisionError(
                    "draft_version_conflict", "Draft changed; read it again."
                )
        if transfer:
            transfer.state = "copied"
        await db.flush()
        facts = await draft_facts(db, row)
        await db.commit()
    if staged is not None:
        await BinaryTransferService(session_factory, artifact_store).retire_copied_upload(
            staged.transfer_id
        )
    return {
        **facts,
        **await draft_feedback(
            row, session_factory=session_factory, artifact_store=artifact_store, actor=actor
        ),
    }


async def publish_draft(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    draft_id: str,
    expected_version: int | None,
    transaction_participant: Any = None,
    source_tool_call_id: str | None = None,
) -> dict[str, Any]:
    """Publish once; reconcile the durable private anchor before checking the base."""
    from cognis.core.artifact_revisions import revision_view, write_artifact_document
    from cognis.store.queries import get_deliverable, get_deliverable_lineage_summary

    async with session_factory() as db:
        previous = await db.scalar(
            sa.select(ArtifactRecordRow).where(
                ArtifactRecordRow.source_anchor == publication_anchor(draft_id),
                ArtifactRecordRow.author_email == actor.user_email,
                ArtifactRecordRow.author_agent_id == actor.agent_id,
                ArtifactRecordRow.conversation_id == actor.conversation_id,
            )
        )
        if previous:
            if expected_version is not None and previous.artifact_id != publication_id(
                draft_id,
                expected_version,
                "deliverable" if previous.artifact_id.startswith("dlv_") else "artifact",
            ):
                raise ArtifactRevisionError(
                    "draft_version_conflict", "Published a different draft version."
                )
            if transaction_participant is not None:
                await transaction_participant(db, previous.artifact_id, False)
            if previous.artifact_id.startswith("dlv_"):
                published = await get_deliverable(db, previous.artifact_id)
                if published is None:
                    raise ArtifactRevisionError(
                        "draft_replay_missing", "Published revision is unavailable."
                    )
                summary = await get_deliverable_lineage_summary(db, published)
                return {
                    "artifact_id": previous.artifact_id,
                    "deliverable_id": previous.artifact_id,
                    "revision": published.revision,
                    "lineage_id": summary.lineage_id,
                    "latest_deliverable_id": summary.latest_deliverable_id,
                }
            return (await revision_view(db, previous)).as_dict()
        row = await resolve_draft(db, draft_id, actor)
        if expected_version is not None and row.version != expected_version:
            raise ArtifactRevisionError(
                "draft_version_conflict", f"Current draft version is {row.version}."
            )
        db.expunge(row)
    identity = publication_id(draft_id, row.version, row.kind)

    async def finish(db: Any, result_id: str, fresh: bool) -> None:
        if not fresh:
            return
        current = await resolve_draft(db, draft_id, actor)
        changed = await db.execute(
            sa.delete(DocumentDraftRow).where(
                DocumentDraftRow.draft_id == draft_id,
                DocumentDraftRow.version == row.version,
            )
        )
        if current.version != row.version or changed.rowcount != 1:
            raise ArtifactRevisionError("draft_version_conflict", "Draft changed; read it again.")
        record = await db.get(ArtifactRecordRow, result_id)
        record.source_anchor = publication_anchor(draft_id)
        if transaction_participant is not None:
            await transaction_participant(db, result_id, fresh)

    record, view = await write_artifact_document(
        session_factory=session_factory,
        artifact_store=artifact_store,
        actor=actor,
        content=row.content,
        filename=row.filename,
        mime_type=row.mime_type,
        kind=None,
        purpose="artifact_write",
        supersedes=row.base_revision_id,
        project_id=row.project_id,
        document_id=identity,
        source_tool_call_id=source_tool_call_id,
        transaction_participant=finish,
    )
    return {**view.as_dict(), "filename": record.filename, "mime_type": record.mime_type}


async def read_draft_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    session_factory: Any,
    artifact_store: Any,
    user_email: str | None,
    agent_id: str | None,
    conversation_id: str | None,
    session_id: str | None,
    llm: Any,
    current_model: str | None,
    current_provider_id: str | None,
) -> ToolResult:
    """Read or visually inspect a draft, never mint a share/download URL."""
    from types import SimpleNamespace

    from cognis.core.content_refs import get_private_draft_ref
    from cognis.core.deliverable_authoring import resolve_deliverable_authoring
    from cognis.models.deliverable import DeliverableRevisionError
    from cognis.tools.builtin.artifact_tools import (
        _document_content_value,
        _inspect_rich_deliverable,
        _is_text_artifact,
        _render_text_excerpt,
    )

    actor = ContentActor(user_email or "", agent_id, conversation_id, session_id)
    try:
        if not session_factory or not artifact_store:
            raise ArtifactRevisionError("invalid_context", "Artifact support is unavailable.")
        if tool_name not in {"artifact_read", "artifact_get_content", "artifact_get_metadata"}:
            raise ArtifactRevisionError("private_draft", "Drafts cannot be shared or attached.")
        async with session_factory() as db:
            row = await get_private_draft_ref(db, arguments["artifact_id"], actor)
            facts = await draft_facts(db, row)
        feedback = await draft_feedback(
            row, session_factory=session_factory, artifact_store=artifact_store, actor=actor
        )
        facts.update(feedback)
        if tool_name == "artifact_get_content":
            facts["content"], error = _document_content_value(row.content, row.mime_type)
            if error:
                raise ArtifactRevisionError("binary_content", error)
        elif tool_name == "artifact_read":
            if arguments.get("rendered"):
                if row.mime_type != RICH_SOURCE_MIME_TYPE or feedback["validation_errors"]:
                    return ToolResult(output=json.dumps(facts), is_error=True, metadata=facts)
                args = {"action": "rich", "payload": json.loads(row.content.decode())}
                if row.base_revision_id:
                    args["supersedes"] = row.base_revision_id
                authoring = await resolve_deliverable_authoring(
                    args,
                    session_factory=session_factory,
                    artifact_store=artifact_store,
                    owner_email=actor.user_email,
                    conversation_id=row.conversation_id,
                    agent_id=actor.agent_id,
                )
                await authorize_draft_media(
                    authoring,
                    row,
                    session_factory=session_factory,
                    artifact_store=artifact_store,
                    actor=actor,
                )
                preview = SimpleNamespace(
                    deliverable_id=f"{row.draft_id}-v{row.version}",
                    version=row.version,
                    format="rich",
                    title=authoring.title,
                    content=authoring.content,
                    rich_payload=authoring.rich,
                    author_email=actor.user_email,
                    author_agent_id=actor.agent_id,
                    owner_email=actor.user_email,
                    owner_agent_id=actor.agent_id,
                    conversation_id=actor.conversation_id,
                    render_metadata={},
                    export_metadata={},
                )
                result = await _inspect_rich_deliverable(
                    SimpleNamespace(
                        deliverable=preview,
                        artifact_id=preview.deliverable_id,
                        filename=row.filename,
                    ),
                    artifact_store=artifact_store,
                    session_factory=session_factory,
                    llm=llm,
                    owner_email=user_email,
                    current_model=current_model,
                    current_provider_id=current_provider_id,
                    prompt=arguments.get("prompt"),
                    offset=arguments.get("offset", 1),
                    limit=arguments.get("limit", 200),
                )
                result.metadata = {**(result.metadata or {}), **facts}
                return result
            if not _is_text_artifact(row.mime_type, row.content):
                from cognis.models.artifact import AttachmentRef
                from cognis.tools.builtin.artifact_tools import (
                    _kind_for_mime_type,
                    analyze_attachment_ref,
                )

                result = await analyze_attachment_ref(
                    attachment=AttachmentRef(
                        artifact_id=f"{row.draft_id}-v{row.version}",
                        filename=row.filename,
                        mime_type=row.mime_type,
                        kind=_kind_for_mime_type(row.mime_type),
                        size_bytes=len(row.content),
                    ),
                    content=row.content,
                    llm=llm,
                    artifact_store=artifact_store,
                    session_factory=session_factory,
                    owner_email=user_email,
                    current_model=current_model,
                    current_provider_id=current_provider_id,
                    prompt=arguments.get("prompt"),
                    text_offset=arguments.get("offset", 1),
                    text_limit=arguments.get("limit", 200),
                )
                result.metadata = {**(result.metadata or {}), **facts}
                return result
            facts["excerpt"] = _render_text_excerpt(
                row.content.decode("utf-8", errors="replace"),
                arguments.get("offset", 1),
                arguments.get("limit", 200),
            )
        return ToolResult(output=json.dumps(facts), metadata=facts)
    except DeliverableRevisionError as exc:
        payload = exc.to_tool_result()
        return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)
