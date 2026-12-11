"""Write and resolve revisioned artifact documents.

Single owner of artifact document writes (``artifact_write`` and
``artifact_publish``) and of exact or latest content resolution. It reuses the
deliverable revision model: every revision is its own immutable artifact, the
first revision's ID is the document's stable ``lineage_id``, and a write that
supersedes anything but the live head is rejected with the head's ID.

Transaction and side-effect contract for a write:

1. Validate content, authorize the target, and resolve the project in a
   short transaction that is rolled back (no mutation).
2. Store the bytes under a fresh ``art_`` ID (external I/O, no DB session).
3. In one transaction, lock the target, re-check that it is still the head,
   insert the revision row, and commit. The insert *is* the head advance.
4. On any failure after step 2, the stored object is deleted, so a rejected
   write leaves no row and no payload.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.artifacts.json_validation import JSONStreamValidator
from cognis.artifacts.json_validation import is_json_mime_type as is_json_mime_type
from cognis.core.content_projects import (
    human_may_access_project_content,
    lock_document_scope,
    resolve_new_content_project_id,
)
from cognis.core.rich_composition import CompositionHint
from cognis.models.deliverable import ArtifactRevisionError
from cognis.store.document_locks import lock_document_lineages
from cognis.store.models import ArtifactRecordRow, BinaryTransferRow, BinaryTransferScopeRow
from cognis.store.queries import (
    complete_artifact_revision_conflict,
    create_artifact_record,
    get_artifact_lineage_head,
    get_artifact_lineage_summary,
    get_artifact_record,
    lock_artifact_revision_target,
)

logger = logging.getLogger(__name__)
ARTIFACT_WRITE_MAX_BYTES = 1_000_000

ARTIFACT_DOCUMENT_NAMESPACE = "artifacts"
ArtifactWriteParticipant = Callable[[AsyncSession, str, bool], Awaitable[None]]
DocumentWriteFence = Callable[[AsyncSession], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ContentActor:
    """Server-owned identity of the agent session reading or writing content."""

    user_email: str
    agent_id: str | None
    conversation_id: str | None
    session_id: str | None
    human: bool = False


@dataclass(frozen=True, slots=True)
class ArtifactRevisionView:
    """Revision facts of one artifact, as returned to agents and the API."""

    artifact_id: str
    lineage_id: str
    revision: int
    supersedes_artifact_id: str | None
    latest_artifact_id: str
    latest_revision: int
    revision_count: int
    is_latest: bool
    project_id: str | None
    author_email: str | None
    author_agent_id: str | None
    composition_hints: list[CompositionHint] | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the stable JSON shape of the revision facts."""

        result: dict[str, Any] = {
            "artifact_id": self.artifact_id,
            "lineage_id": self.lineage_id,
            "revision": self.revision,
            "supersedes_artifact_id": self.supersedes_artifact_id,
            "latest_artifact_id": self.latest_artifact_id,
            "latest_revision": self.latest_revision,
            "revision_count": self.revision_count,
            "is_latest": self.is_latest,
            "project_id": self.project_id,
            "author_email": self.author_email,
            "author_agent_id": self.author_agent_id,
        }
        if self.artifact_id.startswith("dlv_"):
            result.update(
                deliverable_id=self.artifact_id,
                supersedes_deliverable_id=self.supersedes_artifact_id,
                latest_deliverable_id=self.latest_artifact_id,
            )
            result["composition_hints"] = self.composition_hints or []
        return result


def validate_document_content(content: bytes, mime_type: str) -> None:
    """Reject JSON documents that do not parse; other content is stored as given."""

    if not is_json_mime_type(mime_type):
        return
    try:
        validator = JSONStreamValidator()
        for offset in range(0, len(content), 1024 * 1024):
            validator.feed(content[offset : offset + 1024 * 1024])
        validator.finish()
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArtifactRevisionError(
            "invalid_json",
            f"content is not valid JSON: {str(exc)[:200]}",
            path="$.content",
        ) from exc


async def revision_view(session: AsyncSession, row: ArtifactRecordRow) -> ArtifactRevisionView:
    """Return lineage facts for one artifact row."""

    summary = await get_artifact_lineage_summary(session, row)
    return ArtifactRevisionView(
        artifact_id=row.artifact_id,
        lineage_id=summary.lineage_id,
        revision=int(row.revision or 1),
        supersedes_artifact_id=row.supersedes_artifact_id,
        latest_artifact_id=summary.latest_artifact_id,
        latest_revision=summary.latest_revision,
        revision_count=summary.revision_count,
        is_latest=summary.latest_artifact_id == row.artifact_id,
        project_id=row.project_id,
        author_email=row.author_email,
        author_agent_id=row.author_agent_id,
    )


async def authorize_artifact_revision_target(
    session: AsyncSession, actor: ContentActor, artifact_id: str
) -> ArtifactRecordRow:
    """Return a target the actor may revise, or raise a correctable error.

    Agent access uses the current document write permissions; a denied target
    the person can see raises ``supersedes_access_denied`` with the reason.
    Human authors must own the document and retain project write access.
    Deliverable records are revised through ``write_deliverable``.
    """

    target = await get_artifact_record(session, artifact_id)
    not_found = ArtifactRevisionError(
        "supersedes_not_found",
        "The artifact to supersede was not found or is not accessible.",
    )
    if target is None or target.purpose == "conversation_deliverable":
        raise not_found
    if actor.human:
        if target.owner_email != actor.user_email:
            raise not_found
        if target.project_id and not await human_may_access_project_content(
            session, project_id=target.project_id, user_email=actor.user_email, access="write"
        ):
            raise not_found
        return target
    import sqlalchemy as sa

    from cognis.core.artifact_access import (
        artifact_row_unavailable,
        content_access_denial,
        content_read_predicate,
    )

    if artifact_row_unavailable(target):
        raise not_found
    predicate = await content_read_predicate(
        session,
        owner_email=actor.user_email,
        agent_id=actor.agent_id,
        conversation_id=actor.conversation_id,
        session_id=actor.session_id,
        access="write",
    )
    if not await session.scalar(
        sa.select(sa.literal(True)).where(ArtifactRecordRow.artifact_id == artifact_id, predicate)
    ):
        denial = await content_access_denial(
            session,
            artifact_id,
            user_email=actor.user_email,
            agent_id=actor.agent_id,
            conversation_id=actor.conversation_id,
            session_id=actor.session_id,
            access="write",
        )
        if denial is not None:
            raise ArtifactRevisionError("supersedes_access_denied", denial)
        raise not_found
    return target


async def _write_project(
    session: AsyncSession,
    actor: ContentActor,
    project_id: str | None,
    target: ArtifactRecordRow | None,
) -> str | None:
    if target is not None:
        if project_id is not None and project_id != target.project_id:
            raise ArtifactRevisionError(
                "project_not_writable", "A revision keeps its document's project."
            )
        # Target authorization already admitted project access or an explicit
        # lineage grant. A grant must not require project assignment a second time.
        return target.project_id
    if not actor.human:
        return await resolve_new_content_project_id(
            session,
            user_email=actor.user_email,
            agent_id=actor.agent_id,
            conversation_id=actor.conversation_id,
            session_id=actor.session_id,
            requested_project_id=project_id,
            inherited_project_id=target.project_id if target else None,
            inherit=target is not None,
        )
    resolved = target.project_id if target else project_id
    if target and project_id and project_id != resolved:
        raise ArtifactRevisionError(
            "project_not_writable", "A revision keeps its document's project."
        )
    if resolved and not await human_may_access_project_content(
        session, project_id=resolved, user_email=actor.user_email, access="write"
    ):
        raise ArtifactRevisionError("project_not_writable", "Project is not writable.")
    return resolved


async def inherit_artifact_revision_metadata(
    session: AsyncSession,
    actor: ContentActor,
    supersedes: str,
    *,
    filename: str | None,
    mime_type: str | None,
    kind: str | None = None,
) -> tuple[str, str, str]:
    """Resolve omitted revision metadata before storing or uploading its bytes."""

    target = await authorize_artifact_revision_target(session, actor, supersedes)
    return filename or target.filename, mime_type or target.mime_type, kind or target.kind


async def _stage_artifact_bytes(
    store: Any,
    actor: ContentActor,
    namespace: str,
    artifact_id: str,
    filename: str,
    mime_type: str,
    content: bytes,
) -> tuple[int, str, int]:
    """Store the bytes; return their size, SHA-256 and stored size."""
    stored = await store.async_save(
        namespace, artifact_id, filename, content, mime_type, owner_email=actor.user_email
    )
    return len(content), hashlib.sha256(content).hexdigest(), stored


async def _discard_unpublished_bytes(
    factory: Any,
    store: Any,
    namespace: str,
    artifact_id: str,
    *,
    check_publication: bool,
) -> None:
    if check_publication:
        # Never remove bytes that became durable before the commit acknowledgement was lost.
        async with factory() as db:
            if await get_artifact_record(db, artifact_id) is not None:
                return
    try:
        await store.async_delete_object(namespace, artifact_id)
    except Exception:
        logger.warning(
            "artifact revision cleanup failed",
            extra={"extra_data": {"artifact_id": artifact_id}},
            exc_info=True,
        )


async def _insert_artifact_revision(
    session: AsyncSession,
    *,
    actor: ContentActor,
    target: ArtifactRecordRow | None,
    artifact_id: str,
    namespace: str,
    filename: str,
    mime_type: str,
    kind: str,
    purpose: str,
    size_bytes: int,
    stored_bytes: int | None,
    content_hash: str | None,
    project_id: str | None = None,
    source_tool_call_id: str | None = None,
    source_anchor: str | None = None,
) -> ArtifactRecordRow:
    """Insert one revision under the caller's scope and lineage locks."""
    lineage = await lock_artifact_revision_target(session, target.artifact_id) if target else None
    return await create_artifact_record(
        session,
        artifact_id=artifact_id,
        namespace=namespace,
        object_id=artifact_id,
        filename=filename,
        owner_email=target.owner_email if target else actor.user_email,
        owner_agent_id=target.owner_agent_id if target else actor.agent_id,
        author_email=actor.user_email,
        author_agent_id=None if actor.human else actor.agent_id,
        purpose=purpose,
        kind=kind,
        mime_type=mime_type,
        size_bytes=size_bytes,
        stored_bytes=stored_bytes,
        status="attached",
        content_hash=content_hash,
        conversation_id=target.conversation_id if actor.human and target else actor.conversation_id,
        session_id=target.session_id if actor.human and target else actor.session_id,
        message_role="user" if actor.human else "assistant",
        lineage_id=lineage.lineage_id if lineage else None,
        revision=lineage.revision if lineage else 1,
        supersedes_artifact_id=lineage.supersedes_artifact_id if lineage else None,
        project_id=await _write_project(session, actor, project_id, target),
        source_tool_call_id=source_tool_call_id,
        source_anchor=source_anchor,
    )


async def write_artifact_document(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    content: bytes | None = None,
    filename: str | None,
    mime_type: str | None,
    kind: str | None,
    purpose: str,
    supersedes: str | None = None,
    project_id: str | None = None,
    agent_ids: list[str] | None = None,
    namespace: str = ARTIFACT_DOCUMENT_NAMESPACE,
    staged: BinaryTransferRow | None = None,
    source_tool_call_id: str | None = None,
    transaction_participant: ArtifactWriteParticipant | None = None,
    transaction_fence: DocumentWriteFence | None = None,
    document_id: str | None = None,
) -> tuple[ArtifactRecordRow, ArtifactRevisionView]:
    """Persist a new artifact document or the next revision of one."""

    from cognis.core.document_drafts import reject_draft_references

    if supersedes and supersedes.startswith("art_"):
        async with session_factory() as session:
            filename, mime_type, kind = await inherit_artifact_revision_metadata(
                session, actor, supersedes, filename=filename, mime_type=mime_type, kind=kind
            )
    filename = filename or (staged.filename if staged else "artifact")
    mime_type = mime_type or (
        staged.mime_type if staged else mimetypes.guess_type(filename)[0] or "text/plain"
    )
    kind = kind or "file"
    if content is not None:
        reject_draft_references(content)
    elif staged is not None and staged.size_bytes:
        tail = b""
        async for chunk in artifact_store.async_read_range(
            staged.namespace, staged.artifact_id, staged.filename, 0, staged.size_bytes - 1
        ):
            reject_draft_references(tail + chunk)
            tail = chunk[-64:]
    if staged is None:
        if content is None:
            raise ValueError("Artifact content is required")
        validate_document_content(content, mime_type)
    else:
        filename, mime_type, namespace = staged.filename, staged.mime_type, staged.namespace
    if (supersedes is not None and supersedes.startswith("dlv_")) or (
        mime_type.split(";", 1)[0].strip().lower() == "application/vnd.cognis.rich+json"
    ):
        from cognis.core.deliverable_authoring import DeliverableAuthoringError
        from cognis.core.deliverable_writes import write_deliverable_source
        from cognis.models.deliverable import RichPayloadValidationError

        try:
            return await write_deliverable_source(
                session_factory=session_factory,
                artifact_store=artifact_store,
                actor=actor,
                content=content,
                mime_type=mime_type,
                supersedes=supersedes,
                project_id=project_id,
                staged=staged,
                transaction_participant=transaction_participant,
                agent_ids=agent_ids,
                document_id=document_id,
            )
        except DeliverableAuthoringError as exc:
            raise ArtifactRevisionError(exc.code, exc.message, path=exc.path) from exc
        except RichPayloadValidationError as exc:
            # Every issue, so an author fixes all failed bindings in one retry.
            message = "; ".join(
                f"{issue['reason']} at {issue['path']}: expected {issue['expected']}"
                for issue in exc.issues
            )
            raise ArtifactRevisionError(exc.reason, message, path=exc.path) from exc
    if staged is None:
        # Inline storage needs an early authorization check before writing bytes.
        # Native bytes are already staged: their transaction must reconcile the
        # receipt before applying head checks that a previous acceptance changed.
        async with session_factory() as session:
            target = None
            if supersedes is not None:
                target = await authorize_artifact_revision_target(session, actor, supersedes)
                if document_id is None:
                    await lock_artifact_revision_target(session, target.artifact_id)
                if (
                    agent_ids is not None
                    and not actor.human
                    and target.owner_agent_id != actor.agent_id
                ):
                    raise ArtifactRevisionError(
                        "sharing_not_allowed", "Only the owner may change sharing."
                    )
            await _write_project(session, actor, project_id, target)
            if agent_ids is not None:
                from cognis.core.document_sharing import validate_recipients

                await validate_recipients(session, actor.user_email, agent_ids)
            await session.rollback()

    artifact_id = document_id or (
        staged.artifact_id if staged is not None else artifact_store.generate_id("art")
    )
    content_hash: str | None
    # Streamed uploads are measured by the storage inventory.
    stored_bytes: int | None = None
    if staged is None:
        assert content is not None
        size_bytes, content_hash, stored_bytes = await _stage_artifact_bytes(
            artifact_store,
            actor,
            namespace,
            artifact_id,
            filename,
            mime_type,
            content,
        )
    else:
        size_bytes, content_hash = staged.size_bytes, staged.sha256
    try:
        async with session_factory() as session:
            try:
                # Commit-time decision: lock the acting chat, then the target,
                # and re-resolve access and project under those locks so a
                # concurrent sharing change cannot leave this revision behind.
                await lock_document_scope(session, actor.conversation_id)
                if transaction_fence is not None:
                    await transaction_fence(session)
                if document_id is not None:
                    previous = await get_artifact_record(session, document_id)
                    if previous is not None:
                        return previous, await revision_view(session, previous)
                if staged is not None:
                    from cognis.core.binary_transfers import lock_transfer_publication

                    upload = await lock_transfer_publication(
                        session, staged, owner_email=actor.user_email, session_id=actor.session_id
                    )
                    if upload.state == "consumed":
                        previous = await get_artifact_record(session, staged.artifact_id)
                        if previous is None:
                            raise ArtifactRevisionError(
                                "invalid_transfer", "Published transfer is unavailable."
                            )
                        if transaction_participant is not None:
                            await transaction_participant(session, previous.artifact_id, False)
                        return previous, await revision_view(session, previous)
                    upload.state = "consumed"
                # Revalidate access before returning head-conflict details.
                target = None
                if supersedes:
                    preliminary = await get_artifact_record(session, supersedes)
                    if preliminary is not None:
                        await lock_document_lineages(
                            session, ArtifactRecordRow, [preliminary.lineage_id or supersedes]
                        )
                    target = await authorize_artifact_revision_target(session, actor, supersedes)
                row = await _insert_artifact_revision(
                    session,
                    actor=actor,
                    target=target,
                    artifact_id=artifact_id,
                    namespace=namespace,
                    filename=filename,
                    purpose=purpose,
                    kind=kind,
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    stored_bytes=stored_bytes,
                    content_hash=content_hash,
                    project_id=project_id,
                    source_tool_call_id=source_tool_call_id,
                )
                if agent_ids is not None:
                    from cognis.core.document_sharing import replace_explicit_shares

                    if target and not actor.human and target.owner_agent_id != actor.agent_id:
                        raise ArtifactRevisionError(
                            "sharing_not_allowed", "Only the owner may change sharing."
                        )
                    await replace_explicit_shares(session, row, actor.user_email, agent_ids)
                view = await revision_view(session, row)
                if transaction_participant is not None:
                    await transaction_participant(session, row.artifact_id, True)
                await session.commit()
            except ArtifactRevisionError as exc:
                raise await complete_artifact_revision_conflict(session, exc) from None
    except BaseException:
        if staged is not None:
            # The transfer lifecycle owns unconsumed cleanup. Deleting here can
            # race a recovered publication or a lost commit acknowledgement.
            raise
        await _discard_unpublished_bytes(
            session_factory,
            artifact_store,
            namespace,
            artifact_id,
            check_publication=document_id is not None,
        )
        raise
    return row, view


async def resolve_artifact_reference(
    session: AsyncSession,
    artifact_id: str,
    *,
    latest: bool,
) -> ArtifactRecordRow | None:
    """Return the exact artifact, or with ``latest`` the live head of its lineage.

    Authorization is the caller's: it must authorize the returned row, never
    only the reference it started from.
    """

    row = await get_artifact_record(session, artifact_id)
    if not latest:
        return row
    return await get_artifact_lineage_head(
        session, (row.lineage_id if row else None) or artifact_id
    )


def _batch_scope(actor: ContentActor, call_id: str) -> str:
    from cognis.core.workflow_step_scope import canonical_digest

    return "data_sql:" + canonical_digest(
        [actor.user_email, actor.agent_id, actor.conversation_id, actor.session_id, call_id]
    )


async def artifact_batch_receipt(
    session: AsyncSession, actor: ContentActor, call_id: str, digest: str
) -> dict[str, ArtifactRecordRow] | None:
    """Reconcile all outputs of one already committed SQL publication."""
    scope_id = _batch_scope(actor, call_id)
    receipt = await session.get(BinaryTransferScopeRow, scope_id)
    if receipt is None:
        return None
    if receipt.token_hash != hashlib.sha256(f"{scope_id}:{digest}".encode()).hexdigest():
        raise ArtifactRevisionError("sql_retry_mismatch", "This call has different arguments.")
    if receipt.state == "sql_unchanged":
        return {}
    rows = await session.scalars(
        sa.select(ArtifactRecordRow).where(
            ArtifactRecordRow.author_email == actor.user_email,
            ArtifactRecordRow.author_agent_id == actor.agent_id,
            ArtifactRecordRow.conversation_id == actor.conversation_id,
            ArtifactRecordRow.session_id == actor.session_id,
            ArtifactRecordRow.source_tool_call_id == call_id,
            ArtifactRecordRow.source_anchor.startswith("data_sql:"),
        )
    )
    outputs = {}
    for row in rows:
        assert row.source_anchor is not None
        _, bound, count, alias, *_ = row.source_anchor.split(":")
        if bound != digest:
            raise ArtifactRevisionError("sql_retry_mismatch", "This call has different arguments.")
        outputs[alias] = row
    if not outputs or any(
        int((row.source_anchor or "").split(":")[2]) != len(outputs) for row in outputs.values()
    ):
        raise ArtifactRevisionError("sql_receipt_incomplete", "Publication receipt is incomplete.")
    return outputs


async def write_artifact_batch(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    inputs: dict[str, ArtifactRecordRow],
    outputs: dict[str, tuple[bytes | BinaryTransferRow, str, str]],
    call_id: str,
    digest: str,
    check: Callable[[AsyncSession], Awaitable[dict[str, str]]],
    fence: DocumentWriteFence | None = None,
    session_ref: str | None = None,
    session_commit: bool = False,
) -> tuple[dict[str, ArtifactRecordRow], dict[str, str]]:
    """Publish all SQL outputs or none; the caller supplies the authorized CAS vector."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    from cognis.core.binary_transfers import lock_transfer_publication

    inline: dict[str, tuple[str, int, str, int | None]] = {}
    commit_started = False
    try:
        for alias, (content, filename, mime) in outputs.items():
            if isinstance(content, bytes):
                validate_document_content(content, mime)
                artifact_id = artifact_store.generate_id("art")
                inline[alias] = (artifact_id, 0, "", None)
                size, inline_hash, stored = await _stage_artifact_bytes(
                    artifact_store,
                    actor,
                    ARTIFACT_DOCUMENT_NAMESPACE,
                    artifact_id,
                    filename,
                    mime,
                    content,
                )
                inline[alias] = (artifact_id, size, inline_hash, stored)
        async with session_factory() as session:
            # sql_* states are terminal receipts, not grants: transfer cleanup only
            # handles active/finished/cancelled/expired. Insert first to serialize retries.
            insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
            scope_id = _batch_scope(actor, call_id)
            reservation = await session.scalar(
                insert(BinaryTransferScopeRow)
                .values(
                    scope_id=scope_id,
                    token_hash=hashlib.sha256(f"{scope_id}:{digest}".encode()).hexdigest(),
                    owner_email=actor.user_email,
                    agent_id=actor.agent_id,
                    conversation_id=actor.conversation_id,
                    session_id=actor.session_id or "",
                    call_id=call_id,
                    tool_name="data_sql",
                    executor_id="controller",
                    state="sql_published" if outputs else "sql_unchanged",
                    expires_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing(index_elements=[BinaryTransferScopeRow.scope_id])
                .returning(BinaryTransferScopeRow.scope_id)
            )
            await lock_document_scope(session, actor.conversation_id)
            if fence is not None:
                await fence(session)
            if reservation is None:
                previous = await artifact_batch_receipt(session, actor, call_id, digest)
                assert previous is not None
                return previous, {}
            session_receipt = None
            if session_commit:
                session_receipt = await session.get(
                    BinaryTransferScopeRow, "sql-session:" + str(session_ref), with_for_update=True
                )
                if session_receipt is None or session_receipt.call_id != call_id:
                    raise ArtifactRevisionError(
                        "session_commit_pending", "SQL commit fence changed."
                    )
                expires_at = session_receipt.expires_at
                if expires_at.replace(tzinfo=expires_at.tzinfo or UTC) <= datetime.now(UTC):
                    raise ArtifactRevisionError("session_lost", "SQL commit fence expired.")
            await lock_document_lineages(
                session,
                ArtifactRecordRow,
                [row.lineage_id or row.artifact_id for row in inputs.values()],
            )
            conflicts = await check(session)
            if conflicts:
                return {}, conflicts
            revisions = {}
            for alias, (content, filename, mime) in sorted(outputs.items()):
                target = inputs.get(alias)
                if isinstance(content, BinaryTransferRow):
                    upload = await lock_transfer_publication(
                        session, content, owner_email=actor.user_email, session_id=actor.session_id
                    )
                    if upload.state == "consumed":
                        raise ArtifactRevisionError(
                            "sql_receipt_incomplete", "Upload was already published."
                        )
                    upload.state = "consumed"
                    artifact_id, namespace = content.artifact_id, content.namespace
                    filename, mime = content.filename, content.mime_type
                    size, content_hash = content.size_bytes, content.sha256
                    stored_bytes = None
                else:
                    artifact_id, size, content_hash, stored_bytes = inline[alias]
                    namespace = ARTIFACT_DOCUMENT_NAMESPACE
                revisions[alias] = await _insert_artifact_revision(
                    session,
                    actor=actor,
                    target=target,
                    artifact_id=artifact_id,
                    namespace=namespace,
                    filename=filename,
                    purpose=target.purpose if target else "artifact_write",
                    kind=target.kind if target else "file",
                    size_bytes=size,
                    stored_bytes=stored_bytes,
                    mime_type=mime,
                    content_hash=content_hash,
                    source_tool_call_id=call_id,
                    source_anchor=f"data_sql:{digest}:{len(outputs)}:{alias}"
                    + (f":{session_ref}" if session_ref else ""),
                )
            if session_receipt is not None:
                session_receipt.state = "sql_session:" + json.dumps(
                    {
                        "bases": {
                            name: revisions.get(name, row).artifact_id
                            for name, row in inputs.items()
                        },
                        "resolved": call_id,
                    }
                )
                session_receipt.call_id = ""
            commit_started = True
            await session.commit()
            inline.clear()
            return revisions, {}
    finally:
        for artifact_id, _, _, _ in inline.values():
            await _discard_unpublished_bytes(
                session_factory,
                artifact_store,
                ARTIFACT_DOCUMENT_NAMESPACE,
                artifact_id,
                check_publication=commit_started,
            )
