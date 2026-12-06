"""Restorable Trash for artifacts and deliverables: the one owner of logical deletion.

``ContentLifecycleService`` owns every logical transition of stored content:

* active -> trashed (:meth:`ContentLifecycleService.trash`): one transaction locks
  the document's lineage roots and rows (the order revision writers use), checks
  authority and :func:`cognis.core.content_dependencies.content_uses`, moves the
  rows to ``trashed`` (keeping ``pre_trash_status``) and records a ``content_trash``
  entry. No bytes change; the rows' own references keep protecting their targets.
* trashed -> active (:meth:`ContentLifecycleService.restore`).
* trashed -> tombstone (:meth:`ContentLifecycleService.purge_now` and the periodic
  sweep after ``purge_after``): the in-use check runs again as a backstop, the rows
  become ``deleted``, their outgoing references and dependent metadata are deleted
  and the entry is closed, all in one transaction before any storage I/O.
* replaced step draft -> tombstone (the same sweep): a draft replaced by a later
  write of its step keeps its payload until nothing uses it.

The physical step stays with ``ArtifactMaintenanceService``, which reaps artifact
and deliverable tombstones through ``release_content_storage``. A deliverable
and its mirror artifact row (same ID, same object prefix) always move together.

Callers (HTTP routes, agent tools, lifecycle rules) pass a :class:`LifecycleActor`
and map :class:`ContentLifecycleError` (``status``, ``code``, ``message``,
``details``) to their transport; none of them writes these statuses itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from prometheus_client import Counter
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from cognis import json_codec as json
from cognis.core.content_dependencies import (
    ContentUse,
    PurposeChecker,
    PurposeCheckUnavailable,
    PurposeVerdict,
    TrashSet,
    content_uses,
    purpose_declarations,
    purpose_targets,
)
from cognis.core.content_references import (
    WARNING_KINDS,
    chat_attachments_recorded,
    index_pending_references,
    index_video_inputs,
    references_ready,
)
from cognis.core.maintenance_lease import run_periodic_maintenance
from cognis.logging import get_logger
from cognis.store.content_liveness import (
    DELIVERABLE_MIRROR_PURPOSE,
    artifact_in_lineage,
    artifact_row_is_live,
    deliverable_in_lineage,
)
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.document_locks import lock_content_rows, lock_document_lineages
from cognis.store.feedback_models import FeedbackSubjectRow
from cognis.store.models import (
    CONTENT_DELETED_STATUS,
    CONTENT_TRASHED_STATUS,
    DELIVERABLE_LIVE_STATUSES,
    DELIVERABLE_READABLE_STATUSES,
    RECORDING_FAMILY_PURPOSES,
    SUPERSEDED_DRAFT_STATUS,
    ArtifactGrantRow,
    ArtifactRecordRow,
    Base,
    ContentAccessRow,
    ContentLabelRow,
    ContentReferenceRow,
    ContentTrashRow,
    DeliverableRow,
    DocumentFavorite,
    DocumentUserGrant,
)
from cognis.store.queries import get_setting_value

logger = get_logger(__name__)

ContentKind = Literal["artifact", "deliverable"]
TrashScope = Literal["document", "revision"]
ActorKind = Literal["person", "agent", "rule"]

RETENTION_KEY = "content.trash_retention_days"
DEFAULT_RETENTION_DAYS = 7
# Closed entries (restored or purged) stay listed for audit (decision Q13).
CLOSED_ENTRY_RETENTION = timedelta(days=90)
# Content restored from a lifecycle rule's Trash: no rule trashes it again before.
RULE_RESTORE_HOLD = timedelta(days=30)
SWEEP_LEASE = "maintenance:content-lifecycle"
SWEEP_INTERVAL_SECONDS = 300
_PURGE_BATCH = 200
# Artifact rows people and agents may trash: attached or saved files. Temporary
# uploads expire on their own; system-owned files keep their own retention.
TRASHABLE_ARTIFACT_STATUSES = ("attached", "saved")
SYSTEM_PURPOSES = frozenset(
    {*RECORDING_FAMILY_PURPOSES, "tool_output", "tool_artifact", "tts", DELIVERABLE_MIRROR_PURPOSE}
)
SYSTEM_NAMESPACES = frozenset({"avatars", "tool_outputs", "tts"})
_CLOSED = (CONTENT_TRASHED_STATUS, CONTENT_DELETED_STATUS)
# Files wait while chats from before chat attachments were recorded are unread.
_CHAT_INDEX_NOT_READY = (
    503,
    "references_not_ready",
    "Deleting files is unavailable until the chat attachments backfill has completed; "
    "an administrator runs 'cognis-controller artifacts chat-attachments-backfill'.",
)

CONTENT_TRASH_TOTAL = Counter(
    "cognis_content_trash_total",
    "Trash entries created",
    labelnames=("kind", "scope", "actor_kind"),
)
CONTENT_RESTORE_TOTAL = Counter(
    "cognis_content_restore_total", "Trash entries restored", labelnames=("kind",)
)
CONTENT_PURGE_TOTAL = Counter(
    "cognis_content_purge_total",
    "Trash entries processed for purge, by outcome",
    labelnames=("kind", "result"),
)
CONTENT_PURGE_BYTES = Counter(
    "cognis_content_purge_bytes_total", "Original bytes of purged Trash entries"
)
CONTENT_IN_USE_BLOCKS = Counter(
    "cognis_content_in_use_blocks_total",
    "Trash or purge attempts refused because the content is in use",
    labelnames=("actor_kind", "ref_kind"),
)


class ContentLifecycleError(Exception):
    """A refused lifecycle operation; ``status`` and ``code`` follow the HTTP contract."""

    def __init__(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class ContentInUseError(ContentLifecycleError):
    """The content is still used; ``uses`` lists every user the actor may learn of."""

    def __init__(self, message: str, uses: list[ContentUseItem]) -> None:
        super().__init__(
            409, "in_use", message, {"in_use": [use.model_dump(mode="json") for use in uses]}
        )
        self.uses = uses


@dataclass(frozen=True, slots=True)
class LifecycleActor:
    """Who asks: a person, an agent acting for ``email``, or a lifecycle rule.

    A rule acts with ``rule_level`` ``user`` (the rule of ``email``, matching only
    that person's content) or ``instance``.
    """

    kind: ActorKind
    email: str | None
    agent_id: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    rule_id: str | None = None
    run_id: str | None = None
    rule_level: Literal["user", "instance"] | None = None


class TrashedItem(BaseModel):
    """One revision in a Trash entry or a deletion impact."""

    kind: ContentKind
    id: str
    lineage_id: str
    revision: int
    original_bytes: int
    stored_bytes: int | None = None


class ContentUseItem(BaseModel):
    """One user of the content; another person's items carry only their owner."""

    target_id: str
    user_kind: str
    ref_kind: str
    blocking: bool
    user_id: str | None = None
    title: str | None = None
    owner_email: str | None = None


class DeletionImpact(BaseModel):
    """What a Trash request would move, what blocks it and what would break."""

    kind: ContentKind
    ref: str
    scope: TrashScope
    lineage_id: str
    title: str | None
    items: list[TrashedItem]
    original_bytes: int
    stored_bytes: int | None
    in_use: list[ContentUseItem]
    links: list[ContentUseItem]
    exclusive_dependencies: list[TrashedItem]
    # Links that break only when the exclusive dependencies are deleted too.
    dependency_links: list[ContentUseItem]
    impact_digest: str


class TrashEntry(BaseModel):
    """A Trash entry as listed to people and agents."""

    trash_id: str
    kind: ContentKind
    lineage_id: str
    scope: TrashScope
    owner_email: str
    project_id: str | None
    title: str | None
    item_count: int
    original_bytes: int
    stored_bytes: int | None
    actor_kind: ActorKind
    actor_email: str | None
    actor_agent_id: str | None
    rule_id: str | None
    # A lifecycle rule that explicitly targeted chat attachments (decision Q14).
    chat_attachments_allowed: bool = False
    state: Literal["trashed", "restored", "purged"]
    trashed_at: datetime
    purge_after: datetime
    restored_at: datetime | None
    purged_at: datetime | None


class TrashResult(BaseModel):
    """A created Trash entry and the revisions it holds."""

    entry: TrashEntry
    items: list[TrashedItem]


class RestoreResult(BaseModel):
    """A restored entry and the current head of its document."""

    entry: TrashEntry
    items: list[TrashedItem]
    head_id: str | None


class TrashPage(BaseModel):
    """Restorable entries, newest first."""

    entries: list[TrashEntry]
    next_cursor: str | None


class TrashedContent(BaseModel):
    """What a person who could see trashed content learns about it.

    ``trash_id`` is set only for people who may restore the entry.
    """

    ref: str
    message: str
    purge_after: datetime | None
    trash_id: str | None


@dataclass(slots=True)
class SweepReport:
    """Outcome counts of one sweep."""

    indexed: int = 0
    purged: int = 0
    blocked: int = 0
    deferred: int = 0
    expired_entries: int = 0
    released_drafts: int = 0


@dataclass(slots=True)
class UploadExpiry:
    """Uploads a rule ended, those still in use, and those no longer eligible."""

    expired: list[str] = field(default_factory=list)
    in_use: dict[str, list[ContentUseItem]] = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Plan:
    kind: ContentKind
    scope: TrashScope
    lineage_id: str
    subject: Any
    deliverables: list[DeliverableRow] = field(default_factory=list)
    artifacts: list[ArtifactRecordRow] = field(default_factory=list)
    # Exclusive files of a document: artifact lineage -> its rows.
    dependencies: dict[str, list[ArtifactRecordRow]] = field(default_factory=dict)

    def targets(self, *, with_dependencies: bool) -> TrashSet:
        artifacts = [*self.artifacts]
        lineages = {self.lineage_id} if self.scope == "document" else set()
        if with_dependencies:
            for rows in self.dependencies.values():
                artifacts += rows
        return TrashSet(
            artifact_ids=frozenset(row.artifact_id for row in artifacts),
            deliverable_ids=frozenset(row.deliverable_id for row in self.deliverables),
            artifact_lineages=frozenset(
                (lineages if self.kind == "artifact" else set())
                | (set(self.dependencies) if with_dependencies else set())
            ),
            deliverable_lineages=frozenset(lineages if self.kind == "deliverable" else set()),
        )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _lineage(row: Any) -> str:
    if isinstance(row, DeliverableRow):
        return row.lineage_id or row.deliverable_id
    return str(row.lineage_id or row.artifact_id)


def _row_id(row: Any) -> str:
    return str(row.deliverable_id if isinstance(row, DeliverableRow) else row.artifact_id)


def _is_live(row: Any) -> bool:
    if isinstance(row, DeliverableRow):
        return row.status in DELIVERABLE_LIVE_STATUSES
    return artifact_row_is_live(row)


def _is_readable(row: Any) -> bool:
    """Openable by exact reference: live, or a replaced or rejected deliverable revision."""
    if isinstance(row, DeliverableRow):
        return row.status in DELIVERABLE_READABLE_STATUSES
    return artifact_row_is_live(row)


def _original_bytes(row: Any) -> int:
    if isinstance(row, DeliverableRow):
        return int(row.content_size or 0) + int(row.rich_size or 0) + int(row.outputs_size or 0)
    return int(row.size_bytes or 0)


def _item(row: Any) -> TrashedItem:
    return TrashedItem(
        kind="deliverable" if isinstance(row, DeliverableRow) else "artifact",
        id=_row_id(row),
        lineage_id=_lineage(row),
        revision=int(row.revision or 1),
        original_bytes=_original_bytes(row),
        stored_bytes=row.stored_bytes,
    )


def _stored_total(rows: Iterable[Any]) -> int | None:
    measured = [int(row.stored_bytes) for row in rows if row.stored_bytes is not None]
    return sum(measured) if measured else None


def _set_status(
    row: Any, status: str, *, trash_id: str | None, pre_trash_status: str | None
) -> None:
    """Change lifecycle state through the ORM (lineage events see it), keeping updated_at.

    ``updated_at`` means "modified"; moving content to Trash and back is not one.
    """
    updated_at = row.updated_at
    row.status = status
    row.trash_id = trash_id
    row.pre_trash_status = pre_trash_status
    row.updated_at = updated_at
    attributes.flag_modified(row, "updated_at")


def _refuse_held(rows: Sequence[Any], ref: str, now: datetime) -> None:
    """A rule leaves content restored from a rule's Trash alone until its hold ends."""
    holds = [
        _utc(row.retention_hold_until)
        for row in rows
        if row.retention_hold_until is not None and _utc(row.retention_hold_until) > now
    ]
    if holds:
        until = max(holds).strftime("%Y-%m-%d %H:%M UTC")
        raise ContentLifecycleError(
            409,
            "held",
            f"{ref} was restored from a lifecycle rule's Trash; rules leave it until {until}.",
        )


def entry_view(entry: ContentTrashRow) -> TrashEntry:
    """The listed form of a Trash entry."""
    return TrashEntry.model_validate(entry, from_attributes=True)


async def _named_users(
    session: AsyncSession, uses: Sequence[ContentUse], viewer: LifecycleActor | None
) -> set[tuple[str, str]]:
    """Users the viewer may learn by name: their own, and for a person documents they
    can open (design: "documents the person can open by title and link"). An agent's
    reads are narrower than its person's, so it learns only the person's own users."""
    from cognis.store.document_people import person_may_read_document

    viewer_email = viewer.email if viewer is not None else None
    if viewer is None or viewer_email is None:
        return set()
    named: set[tuple[str, str]] = {
        (use.user_kind, use.user_id) for use in uses if use.user_owner_email == viewer_email
    }
    if viewer.kind != "person":
        return named
    for use in uses:
        key: tuple[str, str] = (use.user_kind, use.user_id)
        if use.user_kind != "document" or key in named:
            continue
        document = await session.get(DeliverableRow, use.user_id)
        if document is not None and await person_may_read_document(session, document, viewer_email):
            named.add(key)
    return named


async def _document_lineages(session: AsyncSession, uses: Sequence[ContentUse]) -> dict[str, str]:
    """The document each referencing revision belongs to."""
    ids = {use.user_id for use in uses if use.user_kind == "document"}
    if not ids:
        return {}
    rows = await session.execute(
        sa.select(
            DeliverableRow.deliverable_id,
            sa.func.coalesce(DeliverableRow.lineage_id, DeliverableRow.deliverable_id),
        ).where(DeliverableRow.deliverable_id.in_(ids))
    )
    return dict(rows.tuples().all())


def _use_views(
    uses: Sequence[ContentUse],
    named: set[tuple[str, str]],
    lineages: dict[str, str] | None = None,
    hidden: set[tuple[str, str, bool]] | None = None,
) -> list[ContentUseItem]:
    """Uses as the viewer may see them. A hidden user appears once however many
    references or revisions it holds, so counts are counts of users; pass the same
    ``hidden`` set to lists that are shown together."""
    views: list[ContentUseItem] = []
    hidden = set() if hidden is None else hidden
    for use in uses:
        key = (use.user_kind, use.user_id)
        shown = key in named
        if not shown:
            user = (use.user_kind, (lineages or {}).get(use.user_id, use.user_id), use.blocking)
            if user in hidden:
                continue
            hidden.add(user)
        views.append(
            ContentUseItem(
                target_id=use.target_id,
                user_kind=use.user_kind,
                ref_kind=use.ref_kind,
                blocking=use.blocking,
                user_id=use.user_id if shown else None,
                title=use.user_title if shown else None,
                owner_email=use.user_owner_email,
            )
        )
    return views


_USER_NAMES = {
    "document": "document",
    "knowledgebase": "knowledgebase",
    "task": "task",
    "schedule": "schedule",
    "audio_job": "audio job",
    "video_job": "video job",
    "chat": "chat",
    "feedback": "comment thread",
    "workflow": "workflow",
}


def in_use_message(label: str, uses: Sequence[ContentUseItem]) -> str:
    """The denial text: every user, by name where the reader may see it."""
    named: list[str] = []
    hidden: dict[tuple[str, str | None], int] = defaultdict(int)
    for use in uses:
        noun = _USER_NAMES.get(use.user_kind, use.user_kind)
        if use.user_id is None:
            hidden[(noun, use.owner_email)] += 1
            continue
        text = f"{noun} '{use.title}' ({use.user_id})" if use.title else f"{noun} {use.user_id}"
        if text not in named:
            named.append(text)
    for (noun, owner), count in sorted(
        hidden.items(), key=lambda item: (item[0][0], item[0][1] or "")
    ):
        plural = noun if count == 1 else f"{noun}s"
        named.append(f"{count} {plural} of {owner or 'another person'}")
    return (
        f"{label} is in use and cannot be deleted. Used by: {', '.join(named)}. "
        "Remove these uses first."
    )


def impact_digest(
    items: Sequence[TrashedItem],
    uses: Sequence[ContentUseItem],
    dependencies: Sequence[TrashedItem],
) -> str:
    """Digest of what an impact preview showed, compared again when trashing."""
    encoded = json.dumps(
        {
            "items": sorted(item.id for item in items),
            "dependencies": sorted(item.id for item in dependencies),
            "uses": sorted(
                f"{use.target_id}|{use.user_kind}|{use.user_id}|{use.owner_email}|"
                f"{use.ref_kind}|{use.blocking}"
                for use in uses
            ),
        }
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


class ContentLifecycleService:
    """Trash, restore and purge of artifacts and deliverables, and the purge sweep."""

    def __init__(
        self,
        *,
        session_factory: Any,
        artifact_store: Any,
        purpose_checker: PurposeChecker | None = None,
        lease_store: DatabaseLeaseStore | None = None,
        interval_seconds: int = SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._artifact_store = artifact_store
        self._purpose_checker = purpose_checker
        self._lease_store = lease_store
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        """Start the periodic sweep under the ``maintenance:content-lifecycle`` lease."""
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(
                run_periodic_maintenance(
                    self.run_once,
                    stop=self._stop,
                    interval_seconds=self._interval_seconds,
                    resource_key=SWEEP_LEASE,
                    lease_store=self._lease_store,
                ),
                name="content-lifecycle",
            )

    async def stop(self) -> None:
        """Stop the sweep."""
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    # ------------------------------------------------------------------ authority

    async def _person_sees(self, session: AsyncSession, row: Any, email: str | None) -> bool:
        from cognis.store.document_people import person_may_read_document

        if email is None:
            return False
        if row.owner_email == email:
            return True
        if isinstance(row, ArtifactRecordRow) and row.purpose == DELIVERABLE_MIRROR_PURPOSE:
            document = await session.get(DeliverableRow, row.artifact_id)
            return document is not None and await person_may_read_document(session, document, email)
        return await person_may_read_document(session, row, email)

    async def _authorize_trash(
        self, session: AsyncSession, actor: LifecycleActor, row: Any
    ) -> None:
        owner = row.owner_email
        if actor.kind == "rule":
            if actor.rule_level == "instance" or (actor.email and actor.email == owner):
                return
        elif actor.kind == "person":
            if actor.email and actor.email == owner:
                return
            if actor.email and row.project_id in await managed_projects(
                session, actor.email, [row.project_id]
            ):
                return
        elif actor.email and actor.email == owner:
            from cognis.core.artifact_access import content_access_denial, content_read_predicate

            model = type(row)
            key = model.deliverable_id if model is DeliverableRow else model.artifact_id
            predicate = await content_read_predicate(
                session,
                owner_email=actor.email,
                agent_id=actor.agent_id,
                conversation_id=actor.conversation_id,
                session_id=actor.session_id,
                model=model,
                access="write",
            )
            if await session.scalar(sa.select(key).where(key == _row_id(row), predicate)):
                return
            denial = await content_access_denial(
                session,
                _row_id(row),
                user_email=actor.email,
                agent_id=actor.agent_id,
                conversation_id=actor.conversation_id,
                session_id=actor.session_id,
                access="write",
            )
            raise ContentLifecycleError(
                403,
                "trash_forbidden",
                denial or f"Access denied: agent '{actor.agent_id}' may not delete {_row_id(row)}.",
            )
        if await self._person_sees(session, row, actor.email):
            raise ContentLifecycleError(
                403,
                "trash_forbidden",
                f"Only the owner of {_row_id(row)}, or an owner or manager of its project, "
                "can delete it; an agent can delete only its own person's documents.",
            )
        raise ContentLifecycleError(404, "not_found", f"Content not found: {_row_id(row)}")

    async def _entry_access(
        self, session: AsyncSession, actor: LifecycleActor, entry: ContentTrashRow
    ) -> bool:
        """Whether ``actor`` may see and restore an entry (decisions Q2, Q5)."""
        return await _may_restore(session, actor, entry)

    # ------------------------------------------------------------------ planning

    @staticmethod
    def _require_trashable(row: Any) -> None:
        if isinstance(row, DeliverableRow):
            return
        if (
            row.status not in TRASHABLE_ARTIFACT_STATUSES
            or row.purpose in SYSTEM_PURPOSES
            or row.namespace in SYSTEM_NAMESPACES
        ):
            raise ContentLifecycleError(
                409,
                "not_trashable",
                f"{row.artifact_id} is kept by the system (an upload, tool output, recording, "
                "cache or a document's own file) and cannot be deleted on its own.",
            )

    async def _lineage_rows(
        self, session: AsyncSession, model: Any, lineage_id: str, *, lock: bool
    ) -> list[Any]:
        clause = (
            deliverable_in_lineage(lineage_id)
            if model is DeliverableRow
            else artifact_in_lineage(lineage_id)
        )
        statement = sa.select(model).where(clause).execution_options(populate_existing=True)
        if lock:
            statement = statement.with_for_update()
        return list(await session.scalars(statement))

    async def _plan(
        self,
        session: AsyncSession,
        actor: LifecycleActor,
        kind: ContentKind,
        ref: str,
        scope: TrashScope,
        *,
        lock: bool,
    ) -> _Plan:
        model: Any = DeliverableRow if kind == "deliverable" else ArtifactRecordRow
        row = await session.get(model, ref)
        if row is None:
            raise ContentLifecycleError(404, "not_found", f"Content not found: {ref}")
        lineage_id = _lineage(row)
        if lock:
            await lock_document_lineages(session, model, [lineage_id])
        rows = await self._lineage_rows(session, model, lineage_id, lock=lock)
        target = next(item for item in rows if _row_id(item) == ref)
        live = [item for item in rows if _is_live(item)]
        head = max(
            live, key=lambda item: (int(item.revision or 1), _utc(item.created_at)), default=None
        )
        await self._authorize_trash(session, actor, head or target)
        if head is None:
            if any(item.status == CONTENT_TRASHED_STATUS for item in rows):
                raise ContentLifecycleError(409, "already_in_trash", f"{ref} is already in Trash.")
            raise ContentLifecycleError(404, "not_found", f"Content not found: {ref}")
        if scope == "document":
            self._require_trashable(head)
            selected = [item for item in rows if item.status not in _CLOSED]
        else:
            if not _is_readable(target):
                raise ContentLifecycleError(404, "not_found", f"Content not found: {ref}")
            if target is head:
                raise ContentLifecycleError(
                    409,
                    "head_revision",
                    f"{ref} is the current revision; it can only be deleted with its document.",
                )
            self._require_trashable(target)
            selected = [target]
        plan = _Plan(kind=kind, scope=scope, lineage_id=lineage_id, subject=head)
        if kind == "deliverable":
            plan.deliverables = selected
            ids = [item.deliverable_id for item in selected]
            if lock:
                await lock_content_rows(session, ArtifactRecordRow, ids)
            plan.artifacts = [
                mirror
                for mirror in await session.scalars(
                    sa.select(ArtifactRecordRow)
                    .where(
                        ArtifactRecordRow.artifact_id.in_(ids),
                        ArtifactRecordRow.purpose == DELIVERABLE_MIRROR_PURPOSE,
                        ArtifactRecordRow.status.not_in(_CLOSED),
                    )
                    .execution_options(populate_existing=True)
                )
            ]
            # Only the document's owner bundles files: one entry has one owner, who
            # alone may delete it now, so it never holds another person's files.
            if scope == "document" and actor.email and actor.email == head.owner_email:
                candidates = await self._exclusive_candidates(session, actor.email, ids, lock=lock)
                if actor.kind == "agent":
                    # An agent bundles only files it could delete on their own.
                    writable = await _agent_writable(
                        session,
                        actor,
                        ArtifactRecordRow,
                        [row.artifact_id for rows in candidates.values() for row in rows],
                    )
                    candidates = {
                        key: rows
                        for key, rows in candidates.items()
                        if all(row.artifact_id in writable for row in rows)
                    }
                plan.dependencies = candidates
        else:
            plan.artifacts = selected
        return plan

    async def _exclusive_candidates(
        self, session: AsyncSession, owner_email: str, source_ids: list[str], *, lock: bool
    ) -> dict[str, list[ArtifactRecordRow]]:
        """The person's own file documents this document references (links excluded)."""
        refs = await session.execute(
            sa.select(ContentReferenceRow.target_id, ContentReferenceRow.target_lineage_id).where(
                ContentReferenceRow.source_id.in_(source_ids),
                ContentReferenceRow.target_kind == "artifact",
                ContentReferenceRow.ref_kind.not_in(WARNING_KINDS),
            )
        )
        exact, lineages = set(), set()
        for target_id, lineage_id in refs.tuples():
            if lineage_id:
                lineages.add(lineage_id)
            elif target_id:
                exact.add(target_id)
        lineages |= set(
            await session.scalars(
                sa.select(
                    sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id)
                ).where(ArtifactRecordRow.artifact_id.in_(exact))
            )
        )
        if not lineages:
            return {}
        if lock:
            await lock_document_lineages(session, ArtifactRecordRow, sorted(lineages))
        candidates: dict[str, list[ArtifactRecordRow]] = {}
        for lineage_id in sorted(lineages):
            rows = await self._lineage_rows(session, ArtifactRecordRow, lineage_id, lock=lock)
            live = [row for row in rows if artifact_row_is_live(row)]
            head = max(live, key=lambda row: int(row.revision or 1), default=None)
            if head is None or head.owner_email != owner_email:
                continue
            try:
                self._require_trashable(head)
            except ContentLifecycleError:
                continue
            candidates[lineage_id] = [row for row in rows if row.status not in _CLOSED]
        return candidates

    async def _purpose_verdict(self, artifact_ids: set[str]) -> PurposeVerdict | None:
        """The precise purpose check of a person's or agent's delete.

        None means the check could not run: every declaration then blocks.
        """
        if not artifact_ids:
            return PurposeVerdict(checked=frozenset())
        async with self._session_factory() as session:
            grouped = await purpose_targets(session, artifact_ids)
            if not await purpose_declarations(session, list(grouped)):
                return PurposeVerdict(checked=frozenset())
        if self._purpose_checker is None:
            return None
        try:
            return await self._purpose_checker.verify(artifact_ids)
        except PurposeCheckUnavailable as exc:
            logger.warning(
                "content purpose check unavailable",
                extra={"extra_data": {"reason": str(exc), "artifacts": len(artifact_ids)}},
            )
            return None

    async def _evaluate(
        self,
        session: AsyncSession,
        actor: LifecycleActor,
        plan: _Plan,
        verdict: PurposeVerdict | None,
        *,
        chat_attachments: bool,
    ) -> tuple[list[ContentUse], dict[str, list[ArtifactRecordRow]]]:
        """Uses of the plan's rows, and the dependencies no outside user holds."""
        uses = await content_uses(
            session,
            plan.targets(with_dependencies=True),
            purpose=verdict,
            chat_attachments=chat_attachments,
            unfinished_turns=actor.kind == "rule",
        )
        held: set[str] = set()
        for lineage_id, rows in plan.dependencies.items():
            ids = {row.artifact_id for row in rows} | {lineage_id}
            if any(use.blocking and use.target_id in ids for use in uses):
                held.add(lineage_id)
        exclusive = {key: rows for key, rows in plan.dependencies.items() if key not in held}
        dependency_ids = {
            value
            for key, rows in plan.dependencies.items()
            for value in {key, *(row.artifact_id for row in rows)}
        }
        exclusive_ids = {
            value
            for key, rows in exclusive.items()
            for value in {key, *(row.artifact_id for row in rows)}
        }
        own = [use for use in uses if use.target_id not in dependency_ids]
        # Plain links to an exclusive dependency stay in the impact (and its digest):
        # deleting the files with the document breaks them.
        own += [use for use in uses if not use.blocking and use.target_id in exclusive_ids]
        return own, exclusive

    async def _impact(
        self,
        session: AsyncSession,
        actor: LifecycleActor,
        plan: _Plan,
        uses: list[ContentUse],
        exclusive: dict[str, list[ArtifactRecordRow]],
        ref: str,
    ) -> DeletionImpact:
        rows = [*plan.deliverables, *(a for a in plan.artifacts if plan.kind == "artifact")]
        items = [_item(row) for row in rows]
        dependencies = [_item(row) for group in exclusive.values() for row in group]
        named = await _named_users(session, uses, actor)
        dependency_ids = {item.id for item in dependencies} | {
            item.lineage_id for item in dependencies
        }
        lineages = await _document_lineages(session, uses)
        in_use = _use_views([use for use in uses if use.blocking], named, lineages)
        # The dialog shows both link lists together.
        linking: set[tuple[str, str, bool]] = set()
        links = _use_views(
            [use for use in uses if not use.blocking and use.target_id not in dependency_ids],
            named,
            lineages,
            linking,
        )
        dependency_links = _use_views(
            [use for use in uses if not use.blocking and use.target_id in dependency_ids],
            named,
            lineages,
            linking,
        )
        subject = plan.subject
        title = subject.title if isinstance(subject, DeliverableRow) else subject.filename
        return DeletionImpact(
            kind=plan.kind,
            ref=ref,
            scope=plan.scope,
            lineage_id=plan.lineage_id,
            title=title,
            items=items,
            original_bytes=sum(item.original_bytes for item in items),
            stored_bytes=_stored_total(rows),
            in_use=in_use,
            links=links,
            exclusive_dependencies=dependencies,
            dependency_links=dependency_links,
            # Every reference counts toward the digest, also those the lists fold together.
            impact_digest=impact_digest(
                items, [view for use in uses for view in _use_views([use], named)], dependencies
            ),
        )

    async def _require_index(self, session: AsyncSession) -> None:
        if not await references_ready(session):
            raise ContentLifecycleError(
                503,
                "references_not_ready",
                "Deleting is unavailable until every document's references are indexed; "
                "try again in a few minutes.",
            )

    async def _require_chat_index(self, session: AsyncSession, plan: _Plan) -> None:
        """Files wait until every chat they are attached to is recorded."""
        if plan.targets(with_dependencies=True).artifact_ids and not (
            await chat_attachments_recorded(session)
        ):
            raise ContentLifecycleError(*_CHAT_INDEX_NOT_READY)

    # ------------------------------------------------------------------ transitions

    async def deletion_impact(
        self, actor: LifecycleActor, kind: ContentKind, ref: str, *, scope: TrashScope = "document"
    ) -> DeletionImpact:
        """Preview a Trash request; no writes."""
        async with self._session_factory() as session:
            plan = await self._plan(session, actor, kind, ref, scope, lock=False)
            candidates = set(plan.targets(with_dependencies=True).artifact_ids)
        verdict = None if actor.kind == "rule" else await self._purpose_verdict(candidates)
        async with self._session_factory() as session:
            await self._require_index(session)
            plan = await self._plan(session, actor, kind, ref, scope, lock=False)
            await self._require_chat_index(session, plan)
            uses, exclusive = await self._evaluate(
                session, actor, plan, verdict, chat_attachments=True
            )
            return await self._impact(session, actor, plan, uses, exclusive, ref)

    async def trash(
        self,
        actor: LifecycleActor,
        kind: ContentKind,
        ref: str,
        *,
        scope: TrashScope = "document",
        include_exclusive_dependencies: bool = False,
        impact_digest: str | None = None,
        reason: str | None = None,
        allow_chat_attachments: bool = False,
        guard: Callable[[AsyncSession], Awaitable[None]] | None = None,
        record: Callable[[AsyncSession, str], Awaitable[None]] | None = None,
    ) -> TrashResult:
        """Move a document, or one non-head revision, to Trash if nothing uses it.

        ``allow_chat_attachments`` is honoured only for a rule that explicitly
        targets chat attachments (decision Q14). A rule never trashes held rows or
        content a plain link uses, and its ``guard`` re-plans the content under the
        Trash locks, raising a ``ContentLifecycleError`` when the rule no longer
        selects it. ``record`` writes the rule's outcome for the new Trash entry in
        the same transaction.
        """
        if allow_chat_attachments and actor.kind != "rule":
            raise ContentLifecycleError(
                403, "trash_forbidden", "Only a lifecycle rule may delete chat attachments."
            )
        async with self._session_factory() as session:
            plan = await self._plan(session, actor, kind, ref, scope, lock=False)
            candidates = set(plan.targets(with_dependencies=True).artifact_ids)
        verdict = None if actor.kind == "rule" else await self._purpose_verdict(candidates)
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            await self._require_index(session)
            plan = await self._plan(session, actor, kind, ref, scope, lock=True)
            if not allow_chat_attachments:
                await self._require_chat_index(session, plan)
            if actor.kind == "rule":
                _refuse_held([*plan.deliverables, *plan.artifacts], ref, now)
            if guard is not None:
                await guard(session)
            uses, exclusive = await self._evaluate(
                session, actor, plan, verdict, chat_attachments=not allow_chat_attachments
            )
            impact = await self._impact(session, actor, plan, uses, exclusive, ref)
            if impact_digest is not None and impact.impact_digest != impact_digest:
                raise ContentLifecycleError(
                    409,
                    "impact_changed",
                    "What this delete affects changed since it was previewed; review it again.",
                    {"impact": impact.model_dump(mode="json")},
                )
            # A plain link only warns a person; nothing automatic removes linked content.
            automatic = actor.kind == "rule"
            dependency_ids = {
                value
                for item in impact.exclusive_dependencies
                for value in (item.id, item.lineage_id)
            }
            blocking = [
                use
                for use in uses
                if use.blocking
                or (
                    automatic
                    and (include_exclusive_dependencies or use.target_id not in dependency_ids)
                )
            ]
            if blocking:
                for use in blocking:
                    CONTENT_IN_USE_BLOCKS.labels(actor_kind=actor.kind, ref_kind=use.ref_kind).inc()
                links = [
                    *impact.links,
                    *(impact.dependency_links if include_exclusive_dependencies else []),
                ]
                shown = [*impact.in_use, *(links if automatic else [])]
                raise ContentInUseError(in_use_message(ref, shown), shown)
            rows: list[Any] = [*plan.deliverables, *plan.artifacts]
            dependency_rows = (
                [row for group in exclusive.values() for row in group]
                if include_exclusive_dependencies
                else []
            )
            rows += dependency_rows
            trash_id = f"trash_{uuid.uuid4().hex}"
            retention = await _retention_days(session)
            subject = plan.subject
            counted = [
                *plan.deliverables,
                *(a for a in plan.artifacts if kind == "artifact"),
                *dependency_rows,
            ]
            entry = ContentTrashRow(
                trash_id=trash_id,
                kind=kind,
                lineage_id=plan.lineage_id,
                scope=scope,
                owner_email=subject.owner_email or "",
                project_id=subject.project_id,
                title=subject.title if isinstance(subject, DeliverableRow) else subject.filename,
                item_count=len(counted),
                original_bytes=sum(_original_bytes(row) for row in counted),
                stored_bytes=_stored_total(counted),
                actor_kind=actor.kind,
                actor_email=actor.email,
                actor_agent_id=actor.agent_id,
                rule_id=actor.rule_id,
                run_id=actor.run_id,
                reason=reason,
                chat_attachments_allowed=allow_chat_attachments,
                state="trashed",
                trashed_at=now,
                purge_after=now + timedelta(days=retention),
                object_keys=sorted(
                    {
                        f"{row.storage_namespace or 'deliverables'}/"
                        f"{row.storage_object_id or row.deliverable_id}"
                        if isinstance(row, DeliverableRow)
                        else f"{row.namespace}/{row.object_id}"
                        for row in rows
                    }
                ),
            )
            session.add(entry)
            for row in rows:
                _set_status(
                    row,
                    CONTENT_TRASHED_STATUS,
                    trash_id=trash_id,
                    pre_trash_status=row.status,
                )
            if record is not None:
                await record(session, trash_id)
            await session.commit()
            view = entry_view(entry)
        CONTENT_TRASH_TOTAL.labels(kind=kind, scope=scope, actor_kind=actor.kind).inc()
        logger.info(
            "content trashed",
            extra={
                "extra_data": {
                    "trash_id": trash_id,
                    "kind": kind,
                    "scope": scope,
                    "lineage_id": plan.lineage_id,
                    "items": len(rows),
                    "actor_kind": actor.kind,
                    "rule_id": actor.rule_id,
                }
            },
        )
        return TrashResult(entry=view, items=[_item(row) for row in counted])

    async def expire_uploads(
        self,
        actor: LifecycleActor,
        artifact_ids: Sequence[str],
        *,
        created_before: datetime,
        guard: Callable[[AsyncSession, list[ArtifactRecordRow]], Awaitable[set[str]]] | None = None,
        record: Callable[[AsyncSession, list[str]], Awaitable[None]] | None = None,
    ) -> UploadExpiry:
        """A lifecycle rule ends temporary uploads early, through upload expiry.

        Under the rows' locks (ID order, as reference writers and expiry take them)
        an upload expires only while it is still temporary, created before
        ``created_before``, not system-owned, not held, in the rule's scope, still
        selected by ``guard`` and unused (the Trash in-use check, plain links
        included). Used uploads are reported and left as they are; expired ones
        become tombstones the reaper removes. ``record`` writes the rule's outcome
        for the expired uploads in the same transaction.
        """
        from cognis.core.artifact_maintenance import expire_unused_uploads

        if actor.kind != "rule":
            raise ContentLifecycleError(
                403, "expire_forbidden", "Only a lifecycle rule ends uploads early."
            )
        result = UploadExpiry()
        ids = sorted(set(artifact_ids))
        if not ids:
            return result
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            await self._require_index(session)
            if not await chat_attachments_recorded(session):
                raise ContentLifecycleError(*_CHAT_INDEX_NOT_READY)
            await lock_content_rows(session, ArtifactRecordRow, ids)
            statement = (
                sa.select(ArtifactRecordRow)
                .where(
                    ArtifactRecordRow.artifact_id.in_(ids),
                    ArtifactRecordRow.status == "temporary",
                    ArtifactRecordRow.deleted_at.is_(None),
                    ArtifactRecordRow.created_at <= created_before,
                    ArtifactRecordRow.purpose.not_in(SYSTEM_PURPOSES),
                    ArtifactRecordRow.namespace.not_in(SYSTEM_NAMESPACES),
                    sa.or_(
                        ArtifactRecordRow.retention_hold_until.is_(None),
                        ArtifactRecordRow.retention_hold_until <= now,
                    ),
                )
                .order_by(ArtifactRecordRow.artifact_id)
                .execution_options(populate_existing=True)
            )
            if actor.rule_level != "instance":
                statement = statement.where(ArtifactRecordRow.owner_email == actor.email)
            rows = list(await session.scalars(statement))
            if guard is not None and rows:
                selected = await guard(session, rows)
                rows = [row for row in rows if row.artifact_id in selected]
            eligible = {row.artifact_id for row in rows}
            result.changed = [ref for ref in ids if ref not in eligible]
            # Uploads are single-revision documents: each leaves as a whole.
            uses = await content_uses(
                session,
                TrashSet(
                    artifact_ids=frozenset(eligible),
                    artifact_lineages=frozenset(row.lineage_id or row.artifact_id for row in rows),
                ),
                chat_attachments=True,
            )
            by_target: dict[str, str] = {}
            for row in rows:
                by_target[row.artifact_id] = row.artifact_id
                by_target[row.lineage_id or row.artifact_id] = row.artifact_id
            # Like upload expiry itself, any use keeps an upload, plain links included.
            for use in uses:
                owner = by_target.get(use.target_id)
                if owner is not None:
                    result.in_use.setdefault(owner, []).extend(_use_views([use], set()))
            free = [row for row in rows if row.artifact_id not in result.in_use]
            if free:
                await session.execute(
                    sa.update(ArtifactRecordRow)
                    .where(ArtifactRecordRow.artifact_id.in_([row.artifact_id for row in free]))
                    .values(expires_at=now)
                    .execution_options(synchronize_session=False)
                )
                kept = set(await expire_unused_uploads(session, free, now=now))
                result.expired = [row.artifact_id for row in free if row.artifact_id not in kept]
            if record is not None and result.expired:
                await record(session, result.expired)
            await session.commit()
        for used in result.in_use.values():
            for blocked in used:
                CONTENT_IN_USE_BLOCKS.labels(actor_kind=actor.kind, ref_kind=blocked.ref_kind).inc()
        logger.info(
            "uploads expired by a lifecycle rule",
            extra={
                "extra_data": {
                    "rule_id": actor.rule_id,
                    "run_id": actor.run_id,
                    "expired": len(result.expired),
                    "in_use": len(result.in_use),
                    "changed": len(result.changed),
                }
            },
        )
        return result

    async def _entry_rows(
        self, session: AsyncSession, trash_id: str, *, lock: bool
    ) -> tuple[list[DeliverableRow], list[ArtifactRecordRow]]:
        """The entry's rows, with lineage roots locked first when ``lock``."""
        lineages = {
            DeliverableRow: set(
                await session.scalars(
                    sa.select(
                        sa.func.coalesce(DeliverableRow.lineage_id, DeliverableRow.deliverable_id)
                    ).where(DeliverableRow.trash_id == trash_id)
                )
            ),
            ArtifactRecordRow: set(
                await session.scalars(
                    sa.select(
                        sa.func.coalesce(
                            ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id
                        )
                    ).where(
                        ArtifactRecordRow.trash_id == trash_id,
                        ArtifactRecordRow.purpose != DELIVERABLE_MIRROR_PURPOSE,
                    )
                )
            ),
        }
        if lock:
            for model in (DeliverableRow, ArtifactRecordRow):
                await lock_document_lineages(session, model, sorted(lineages[model]))
        deliverables = sa.select(DeliverableRow).where(DeliverableRow.trash_id == trash_id)
        artifacts = sa.select(ArtifactRecordRow).where(ArtifactRecordRow.trash_id == trash_id)
        if lock:
            deliverables = deliverables.with_for_update()
            artifacts = artifacts.with_for_update()
        return (
            list(await session.scalars(deliverables.execution_options(populate_existing=True))),
            list(await session.scalars(artifacts.execution_options(populate_existing=True))),
        )

    async def _locked_entry(self, session: AsyncSession, trash_id: str) -> ContentTrashRow | None:
        entry: ContentTrashRow | None = await session.scalar(
            sa.select(ContentTrashRow)
            .where(ContentTrashRow.trash_id == trash_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return entry

    async def restore(self, actor: LifecycleActor, trash_id: str) -> RestoreResult:
        """Return an entry's rows to the state they had before Trash."""
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            entry = await self._locked_entry(session, trash_id)
            if entry is None or not await self._entry_access(session, actor, entry):
                raise ContentLifecycleError(404, "not_found", f"Trash entry not found: {trash_id}")
            if entry.state != "trashed":
                raise ContentLifecycleError(
                    409, "entry_not_trashed", f"Trash entry {trash_id} is already {entry.state}."
                )
            deliverables, artifacts = await self._entry_rows(session, trash_id, lock=True)
            if entry.scope == "revision":
                model: Any = DeliverableRow if entry.kind == "deliverable" else ArtifactRecordRow
                others = await self._lineage_rows(session, model, entry.lineage_id, lock=False)
                if not any(_is_live(row) for row in others):
                    raise ContentLifecycleError(
                        409,
                        "document_in_trash",
                        "The document of this revision is in Trash; restore the document first.",
                    )
            rows: list[Any] = [*deliverables, *artifacts]
            for row in rows:
                _set_status(row, row.pre_trash_status, trash_id=None, pre_trash_status=None)
                if entry.actor_kind == "rule":
                    row.retention_hold_until = now + RULE_RESTORE_HOLD
            entry.state = "restored"
            entry.restored_at = now
            entry.restored_by = actor.email
            await session.flush()
            model = DeliverableRow if entry.kind == "deliverable" else ArtifactRecordRow
            lineage_rows = await self._lineage_rows(session, model, entry.lineage_id, lock=False)
            live = [row for row in lineage_rows if _is_live(row)]
            head = max(live, key=lambda row: int(row.revision or 1), default=None)
            await session.commit()
            view = entry_view(entry)
        CONTENT_RESTORE_TOTAL.labels(kind=entry.kind).inc()
        logger.info(
            "content restored",
            extra={
                "extra_data": {"trash_id": trash_id, "items": len(rows), "actor_kind": actor.kind}
            },
        )
        return RestoreResult(
            entry=view,
            items=[
                _item(row)
                for row in rows
                if not (
                    isinstance(row, ArtifactRecordRow) and row.purpose == DELIVERABLE_MIRROR_PURPOSE
                )
            ],
            head_id=_row_id(head) if head is not None else None,
        )

    async def restore_content(
        self, actor: LifecycleActor, kind: ContentKind, ref: str
    ) -> RestoreResult:
        """Restore the Trash entry holding ``ref`` (an agent names content, not entries)."""
        model: Any = DeliverableRow if kind == "deliverable" else ArtifactRecordRow
        async with self._session_factory() as session:
            row = await session.get(model, ref)
            trash_id = (
                row.trash_id if row is not None and row.status == CONTENT_TRASHED_STATUS else None
            )
        not_in_trash = ContentLifecycleError(404, "not_found", f"{ref} is not in Trash.")
        if not trash_id:
            raise not_in_trash
        try:
            return await self.restore(actor, trash_id)
        except ContentLifecycleError as exc:
            # The entry ID of content the actor may not restore stays unknown.
            if exc.code == "not_found":
                raise not_in_trash from exc
            raise

    async def purge_now(self, actor: LifecycleActor, trash_id: str) -> TrashEntry:
        """Delete now: the document owner, as a person, ends the restore period early."""
        async with self._session_factory() as session:
            entry = await session.get(ContentTrashRow, trash_id)
            if entry is None or not await self._entry_access(session, actor, entry):
                raise ContentLifecycleError(404, "not_found", f"Trash entry not found: {trash_id}")
            if actor.kind != "person" or entry.owner_email != actor.email:
                raise ContentLifecycleError(
                    403, "purge_forbidden", "Only the document owner can delete it permanently."
                )
        outcome = await self._purge(trash_id, actor=actor, now=datetime.now(UTC))
        if isinstance(outcome, ContentLifecycleError):
            raise outcome
        async with self._session_factory() as session:
            entry = await session.get(ContentTrashRow, trash_id)
            assert entry is not None
            return entry_view(entry)

    async def _purge(
        self, trash_id: str, *, actor: LifecycleActor | None, now: datetime
    ) -> str | ContentLifecycleError:
        """Tombstone one entry; returns the outcome or, for Delete now, the refusal."""
        async with self._session_factory() as session:
            entry = await session.get(ContentTrashRow, trash_id)
            if entry is None or entry.state != "trashed":
                return ContentLifecycleError(
                    409, "entry_not_trashed", f"Trash entry {trash_id} is not in Trash."
                )
            artifact_ids = set(
                await session.scalars(
                    sa.select(ArtifactRecordRow.artifact_id).where(
                        ArtifactRecordRow.trash_id == trash_id
                    )
                )
            )
            kind = entry.kind
            by_rule = entry.actor_kind == "rule"
        # The backstop uses the precision of the delete it completes.
        verdict = None if by_rule else await self._purpose_verdict(artifact_ids)
        if verdict is None and not by_rule and actor is None:
            # The precise check could not run: retry on a later sweep.
            CONTENT_PURGE_TOTAL.labels(kind=kind, result="deferred").inc()
            return "deferred"
        async with self._session_factory() as session:
            entry = await self._locked_entry(session, trash_id)
            if entry is None or entry.state != "trashed":
                return ContentLifecycleError(
                    409, "entry_not_trashed", f"Trash entry {trash_id} is not in Trash."
                )
            if actor is None and _utc(entry.purge_after) > now:
                return "not_due"
            if not await references_ready(session):
                CONTENT_PURGE_TOTAL.labels(kind=entry.kind, result="deferred").inc()
                return ContentLifecycleError(
                    503,
                    "references_not_ready",
                    "Deleting is unavailable until every document's references are indexed.",
                )
            deliverables, artifacts = await self._entry_rows(session, trash_id, lock=True)
            if artifacts and not await chat_attachments_recorded(session):
                CONTENT_PURGE_TOTAL.labels(kind=entry.kind, result="deferred").inc()
                return ContentLifecycleError(*_CHAT_INDEX_NOT_READY)
            whole = await self._whole_lineages(session, trash_id, deliverables, artifacts)
            targets = TrashSet(
                artifact_ids=frozenset(row.artifact_id for row in artifacts),
                deliverable_ids=frozenset(row.deliverable_id for row in deliverables),
                artifact_lineages=frozenset(whole["artifact"]),
                deliverable_lineages=frozenset(whole["deliverable"]),
            )
            # A fork can copy a message showing a trashed file into another chat, so
            # chats count again; only a rule's explicit chat-attachment delete
            # (decision Q14) purges what chats show. Nothing automatic removes
            # what a link names: the sweep keeps a rule's entry while anything links
            # to it (a link to a live document can commit during the rule's Trash).
            links_block = actor is None and entry.actor_kind == "rule"
            uses = [
                use
                for use in await content_uses(
                    session,
                    targets,
                    purpose=verdict,
                    # The rule's choice covers its own timed purge, not Delete now by
                    # a person, who may never remove what a live chat shows (Q14).
                    chat_attachments=actor is not None or not entry.chat_attachments_allowed,
                )
                if use.blocking or links_block
            ]
            if uses:
                for use in uses:
                    CONTENT_IN_USE_BLOCKS.labels(
                        actor_kind=actor.kind if actor else "sweep", ref_kind=use.ref_kind
                    ).inc()
                CONTENT_PURGE_TOTAL.labels(kind=entry.kind, result="in_use").inc()
                logger.warning(
                    "trash purge blocked: content in use",
                    extra={"extra_data": {"trash_id": trash_id, "uses": len(uses)}},
                )
                named = await _named_users(session, uses, actor)
                views = _use_views(uses, named, await _document_lineages(session, uses))
                return ContentInUseError(in_use_message(trash_id, views), views)
            original = sum(
                _original_bytes(row)
                for row in [*deliverables, *artifacts]
                if not (
                    isinstance(row, ArtifactRecordRow) and row.purpose == DELIVERABLE_MIRROR_PURPOSE
                )
            )
            for deliverable in deliverables:
                deliverable.status = CONTENT_DELETED_STATUS
                deliverable.updated_at = now
            for artifact in artifacts:
                artifact.status = CONTENT_DELETED_STATUS
                artifact.deleted_at = now
                artifact.updated_at = now
            ids = targets.ids
            await session.execute(
                sa.delete(ContentReferenceRow).where(
                    ContentReferenceRow.source_id.in_(targets.deliverable_ids)
                )
            )
            await _delete_dependents(session, ids, whole)
            entry.state = "purged"
            entry.purged_at = now
            await session.commit()
        CONTENT_PURGE_TOTAL.labels(kind=entry.kind, result="purged").inc()
        CONTENT_PURGE_BYTES.inc(original)
        logger.info(
            "trash entry purged",
            extra={
                "extra_data": {
                    "trash_id": trash_id,
                    "rows": len(deliverables) + len(artifacts),
                    "original_bytes": original,
                }
            },
        )
        return "purged"

    async def _whole_lineages(
        self,
        session: AsyncSession,
        trash_id: str,
        deliverables: list[DeliverableRow],
        artifacts: list[ArtifactRecordRow],
    ) -> dict[str, set[str]]:
        """Documents that leave completely: no row outside the entry is still kept."""
        whole: dict[str, set[str]] = {"artifact": set(), "deliverable": set()}
        groups: list[tuple[str, Any, set[str]]] = [
            ("deliverable", DeliverableRow, {_lineage(row) for row in deliverables}),
            (
                "artifact",
                ArtifactRecordRow,
                {_lineage(row) for row in artifacts if row.purpose != DELIVERABLE_MIRROR_PURPOSE},
            ),
        ]
        for kind, model, lineages in groups:
            for lineage_id in lineages:
                rows = await self._lineage_rows(session, model, lineage_id, lock=False)
                if all(
                    row.trash_id == trash_id or row.status == CONTENT_DELETED_STATUS for row in rows
                ):
                    whole[kind].add(lineage_id)
        return whole

    async def list_trash(
        self,
        actor: LifecycleActor,
        *,
        kind: ContentKind | None = None,
        project_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> TrashPage:
        """Restorable entries the actor may restore, newest first (keyset paging)."""
        if actor.kind == "rule" or actor.email is None:
            return TrashPage(entries=[], next_cursor=None)
        from cognis.store.database import read_snapshot
        from cognis.store.queries import list_projects_for_user

        # One snapshot: a restore committing between the entry list and the item
        # checks must not make an entry look like the agent's.
        async with read_snapshot(self._session_factory) as session:
            managed: set[str] = set()
            if actor.kind == "person":
                managed = await managed_projects(
                    session,
                    actor.email,
                    [
                        project.project_id
                        for project in await list_projects_for_user(session, actor.email)
                    ],
                )
            visible = sa.or_(
                ContentTrashRow.owner_email == actor.email,
                ContentTrashRow.project_id.in_(managed),
            )
            statement = sa.select(ContentTrashRow).where(
                ContentTrashRow.state == "trashed", visible
            )
            if kind is not None:
                statement = statement.where(ContentTrashRow.kind == kind)
            if project_id is not None:
                statement = statement.where(ContentTrashRow.project_id == project_id)
            statement = statement.order_by(
                ContentTrashRow.trashed_at.desc(), ContentTrashRow.trash_id.desc()
            )
            # An agent sees only entries it could restore. Entries it may not see never
            # bound a page or a cursor, so keep reading until the page is full.
            rows: list[ContentTrashRow] = []
            after = cursor
            while len(rows) <= limit:
                batch = list(
                    await session.scalars(_after(statement, after).limit(limit + 1 - len(rows)))
                )
                if not batch:
                    break
                after = _trash_cursor(batch[-1])
                rows += [
                    row
                    for row in batch
                    if actor.kind != "agent"
                    or await _agent_may_write_entry(session, actor, row.trash_id)
                ]
        page = rows[:limit]
        next_cursor = _trash_cursor(page[-1]) if len(rows) > limit else None
        return TrashPage(entries=[entry_view(row) for row in page], next_cursor=next_cursor)

    # ------------------------------------------------------------------ sweep

    async def run_once(self, *, now: datetime | None = None) -> SweepReport:
        """Index pending references, purge due entries, release unused replaced drafts
        and forget old closed entries."""
        now = now or datetime.now(UTC)
        report = SweepReport()
        async with self._session_factory() as session:
            ready = await references_ready(session)
        if not ready:
            indexed = await index_pending_references(self._session_factory, self._artifact_store)
            videos = await index_video_inputs(self._session_factory, self._artifact_store)
            report.indexed = indexed.indexed + videos.indexed
            async with self._session_factory() as session:
                ready = await references_ready(session)
        # Every due entry gets its turn: entries that stay blocked or deferred
        # cannot hold back the ones after them.
        cursor: tuple[datetime, str] | None = None
        while ready:
            async with self._session_factory() as session:
                statement = sa.select(ContentTrashRow.purge_after, ContentTrashRow.trash_id).where(
                    ContentTrashRow.state == "trashed", ContentTrashRow.purge_after <= now
                )
                if cursor is not None:
                    statement = statement.where(
                        sa.or_(
                            ContentTrashRow.purge_after > cursor[0],
                            sa.and_(
                                ContentTrashRow.purge_after == cursor[0],
                                ContentTrashRow.trash_id > cursor[1],
                            ),
                        )
                    )
                due = list(
                    (
                        await session.execute(
                            statement.order_by(
                                ContentTrashRow.purge_after, ContentTrashRow.trash_id
                            ).limit(_PURGE_BATCH)
                        )
                    ).tuples()
                )
            if not due:
                break
            for purge_after, trash_id in due:
                cursor = (purge_after, trash_id)
                outcome = await self._purge(trash_id, actor=None, now=now)
                if outcome == "purged":
                    report.purged += 1
                elif outcome == "deferred":
                    report.deferred += 1
                elif isinstance(outcome, ContentInUseError):
                    report.blocked += 1
        if ready:
            report.released_drafts = await self._release_replaced_drafts(now)
        async with self._session_factory() as session:
            closed_before = now - CLOSED_ENTRY_RETENTION
            result = await session.execute(
                sa.delete(ContentTrashRow).where(
                    ContentTrashRow.state.in_(("restored", "purged")),
                    sa.func.coalesce(ContentTrashRow.purged_at, ContentTrashRow.restored_at)
                    < closed_before,
                )
            )
            report.expired_entries = int(getattr(result, "rowcount", 0) or 0)
            await session.commit()
        return report

    async def _release_replaced_drafts(self, now: datetime) -> int:
        """Tombstone replaced step drafts nothing uses any more; returns how many.

        A draft replaced by a later write of its step keeps its payload while any
        document, comment, job or task uses it (links included: nothing automatic
        removes what a document points to). Locked like a purge, its document
        exclusively and then its rows, so a new reference to it and its release
        never both commit. The reaper then frees its bytes.
        """
        released = 0
        cursor = ""
        lineage = sa.func.coalesce(DeliverableRow.lineage_id, DeliverableRow.deliverable_id)
        while True:
            async with self._session_factory() as session:
                batch = list(
                    (
                        await session.execute(
                            sa.select(DeliverableRow.deliverable_id, lineage)
                            .where(
                                DeliverableRow.status == SUPERSEDED_DRAFT_STATUS,
                                DeliverableRow.deliverable_id > cursor,
                            )
                            .order_by(DeliverableRow.deliverable_id)
                            .limit(_PURGE_BATCH)
                        )
                    ).tuples()
                )
                if not batch:
                    return released
                cursor = batch[-1][0]
                await lock_document_lineages(
                    session, DeliverableRow, sorted({str(root) for _, root in batch})
                )
                drafts = list(
                    await session.scalars(
                        sa.select(DeliverableRow)
                        .where(
                            DeliverableRow.deliverable_id.in_([ref for ref, _ in batch]),
                            DeliverableRow.status == SUPERSEDED_DRAFT_STATUS,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                ids = sorted(draft.deliverable_id for draft in drafts)
                await lock_content_rows(session, ArtifactRecordRow, ids)
                mirrors = list(
                    await session.scalars(
                        sa.select(ArtifactRecordRow)
                        .where(
                            ArtifactRecordRow.artifact_id.in_(ids),
                            ArtifactRecordRow.purpose == DELIVERABLE_MIRROR_PURPOSE,
                            ArtifactRecordRow.status.not_in(_CLOSED),
                        )
                        .execution_options(populate_existing=True)
                    )
                )
                mirror_ids = {mirror.artifact_id for mirror in mirrors}
                # Uses from inside the set do not count, so a draft kept because it
                # is used still protects the drafts it uses: check again without it.
                gone = frozenset(ids)
                while gone:
                    uses = await content_uses(
                        session,
                        TrashSet(deliverable_ids=gone, artifact_ids=gone & mirror_ids),
                        chat_attachments=False,
                    )
                    used = {use.target_id for use in uses}
                    if not used & gone:
                        break
                    gone -= used
                for draft in drafts:
                    if draft.deliverable_id in gone:
                        draft.status = CONTENT_DELETED_STATUS
                        draft.updated_at = now
                for mirror in mirrors:
                    if mirror.artifact_id in gone:
                        mirror.status = CONTENT_DELETED_STATUS
                        mirror.deleted_at = now
                        mirror.updated_at = now
                if gone:
                    await session.execute(
                        sa.delete(ContentReferenceRow).where(
                            ContentReferenceRow.source_id.in_(gone)
                        )
                    )
                    await _delete_dependents(
                        session, gone, {"artifact": set(), "deliverable": set()}
                    )
                await session.commit()
            if gone:
                released += len(gone)
                logger.info(
                    "replaced drafts released",
                    extra={"extra_data": {"released": len(gone), "kept": len(ids) - len(gone)}},
                )


async def _retention_days(session: AsyncSession) -> int:
    value = await get_setting_value(session, RETENTION_KEY, DEFAULT_RETENTION_DAYS)
    return (
        int(value)
        if isinstance(value, int) and not isinstance(value, bool)
        else DEFAULT_RETENTION_DAYS
    )


async def _delete_dependents(
    session: AsyncSession, ids: frozenset[str], whole: dict[str, set[str]]
) -> None:
    """Metadata of purged content: agent grants per revision; per document, people's
    grants, favorites, labels, access record and comment threads."""
    await session.execute(sa.delete(ArtifactGrantRow).where(ArtifactGrantRow.content_ref.in_(ids)))
    for kind, lineages in whole.items():
        if not lineages:
            continue
        for model in (DocumentUserGrant, DocumentFavorite, ContentLabelRow, ContentAccessRow):
            await session.execute(
                sa.delete(model).where(model.kind == kind, model.lineage_id.in_(lineages))
            )
    lineages = whole["artifact"] | whole["deliverable"]
    content_ref = FeedbackSubjectRow.source["content_ref"].as_string()
    subject_ids = list(
        await session.scalars(
            sa.select(FeedbackSubjectRow.subject_id).where(
                sa.or_(content_ref.in_(ids), FeedbackSubjectRow.lineage_id.in_(lineages))
            )
        )
    )
    if subject_ids:
        await _delete_feedback_subjects(session, subject_ids)


async def _delete_feedback_subjects(session: AsyncSession, subject_ids: list[str]) -> None:
    """Delete comment subjects with their anchors, threads, entries, grants and shares."""
    from cognis.core.user_deletion import feedback_subject_references

    subjects = Base.metadata.tables["feedback_subjects"]
    conditions: dict[str, Any] = {"feedback_subjects": subjects.c.subject_id.in_(subject_ids)}
    for table, column in feedback_subject_references():
        selected = column.in_(subject_ids)
        conditions[table.name] = (
            sa.or_(conditions[table.name], selected) if table.name in conditions else selected
        )
    nullify: list[tuple[sa.Table, sa.Column[Any], Any]] = []
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            for foreign_key in column.foreign_keys:
                parent = foreign_key.column.table
                if parent.name not in conditions or parent is table:
                    continue
                selected = column.in_(sa.select(foreign_key.column).where(conditions[parent.name]))
                if foreign_key.ondelete == "SET NULL" and column.nullable:
                    nullify.append((table, column, selected))
                else:
                    conditions[table.name] = (
                        sa.or_(conditions[table.name], selected)
                        if table.name in conditions
                        else selected
                    )
    for table, column, selected in nullify:
        await session.execute(sa.update(table).where(selected).values({column.name: None}))
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in conditions:
            await session.execute(
                sa.delete(table)
                .where(conditions[table.name])
                .execution_options(synchronize_session=False)
            )


async def _may_restore(
    session: AsyncSession, actor: LifecycleActor, entry: ContentTrashRow
) -> bool:
    """The entry's owner, or as a person an owner or manager of its project. An agent
    acts for the owner and also needs write access to every item of the entry."""
    if actor.kind == "rule" or actor.email is None:
        return False
    if entry.owner_email == actor.email:
        return actor.kind != "agent" or await _agent_may_write_entry(session, actor, entry.trash_id)
    return actor.kind == "person" and entry.project_id in await managed_projects(
        session, actor.email, [entry.project_id]
    )


def _trash_cursor(row: ContentTrashRow) -> str:
    return f"{_utc(row.trashed_at).isoformat()}|{row.trash_id}"


def _after(statement: Any, cursor: str | None) -> Any:
    """Trash entries after ``cursor`` in newest-first order."""
    if not cursor:
        return statement
    stamp, _, last = cursor.partition("|")
    at = datetime.fromisoformat(stamp)
    return statement.where(
        sa.or_(
            ContentTrashRow.trashed_at < at,
            sa.and_(ContentTrashRow.trashed_at == at, ContentTrashRow.trash_id < last),
        )
    )


async def _agent_writable(
    session: AsyncSession, actor: LifecycleActor, model: Any, ids: Sequence[str]
) -> set[str]:
    """The rows among ``ids`` the agent may change: the predicate that guards trash."""
    from cognis.core.artifact_access import content_read_predicate

    if not ids:
        return set()
    key = model.deliverable_id if model is DeliverableRow else model.artifact_id
    predicate = await content_read_predicate(
        session,
        owner_email=actor.email,
        agent_id=actor.agent_id,
        conversation_id=actor.conversation_id,
        session_id=actor.session_id,
        model=model,
        access="write",
    )
    return set(await session.scalars(sa.select(key).where(key.in_(ids), predicate)))


async def _agent_may_write_entry(
    session: AsyncSession, actor: LifecycleActor, trash_id: str
) -> bool:
    """Whether the agent may change every document and file in a Trash entry.

    Mirror artifacts follow their deliverable, so only the deliverable is checked. An
    entry without items (restored meanwhile) is not the agent's to see.
    """
    checked = 0
    for model, key, extra in (
        (DeliverableRow, DeliverableRow.deliverable_id, sa.true()),
        (
            ArtifactRecordRow,
            ArtifactRecordRow.artifact_id,
            ArtifactRecordRow.purpose != DELIVERABLE_MIRROR_PURPOSE,
        ),
    ):
        ids = list(await session.scalars(sa.select(key).where(model.trash_id == trash_id, extra)))
        if len(await _agent_writable(session, actor, model, ids)) != len(ids):
            return False
        checked += len(ids)
    return checked > 0


async def managed_projects(
    session: AsyncSession, email: str, project_ids: Iterable[str | None]
) -> set[str]:
    """Active projects among ``project_ids`` that ``email`` owns or manages.

    Besides the owner, these people may move the project's documents to Trash and
    restore them (decision Q2); only the owner deletes them permanently.
    """
    from cognis.core.project_access import resolve_project_role_by_id

    managed: set[str] = set()
    for project_id in {value for value in project_ids if value}:
        project, resolution = await resolve_project_role_by_id(session, project_id, email)
        if (
            project is not None
            and getattr(project, "status", None) == "active"
            and resolution.role in ("owner", "manager")
        ):
            managed.add(project_id)
    return managed


async def trashed_content(
    session: AsyncSession, ref_id: str, email: str | None
) -> TrashedContent | None:
    """The honest denial for content in Trash, for people who could see it; else None.

    Everyone else keeps the existing not-found answer, so Trash never confirms that
    another person's content exists.
    """
    model: Any = DeliverableRow if ref_id.startswith("dlv_") else ArtifactRecordRow
    row = await session.get(model, ref_id)
    if row is None or row.status != CONTENT_TRASHED_STATUS or not email:
        return None
    from cognis.store.document_people import person_may_read_document

    if row.owner_email != email and not await person_may_read_document(session, row, email):
        return None
    entry = await session.get(ContentTrashRow, row.trash_id) if row.trash_id else None
    if entry is None or entry.state != "trashed":
        return TrashedContent(
            ref=ref_id, message=f"{ref_id} is in Trash.", purge_after=None, trash_id=None
        )
    purge_after = _utc(entry.purge_after)
    until = purge_after.strftime("%Y-%m-%d %H:%M UTC")
    restorer = await _may_restore(session, LifecycleActor(kind="person", email=email), entry)
    return TrashedContent(
        ref=ref_id,
        message=f"{ref_id} is in Trash, restorable until {until}.",
        purge_after=purge_after,
        trash_id=entry.trash_id if restorer else None,
    )


async def trashed_content_notice(
    session: AsyncSession, ref_id: str, email: str | None
) -> str | None:
    """The text of :func:`trashed_content`, for agent denials."""
    state = await trashed_content(session, ref_id, email)
    return state.message if state is not None else None
