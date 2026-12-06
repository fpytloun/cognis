"""What still uses content: the in-use block of Trash and purge.

:func:`content_uses` is the one check. ``ContentLifecycleService`` runs it under
the row locks of a Trash, again before a purge, for an impact preview and before
it releases a replaced draft; upload expiry runs it before it removes an expired
upload. A use blocks a Trash unless it is a plain link (decision Q15); nothing
automatic removes content with any use, links included. Referrers that count:
every deliverable revision in ``REFERRER_STATUSES`` (trashed ones until purged),
and the relational users of content where they live:

* payload references of deliverable revisions (``content_references``);
* knowledgebase sources that are not detached or removed;
* workflow step outputs (decision Q3: always protected);
* schedule document triggers;
* audio and video jobs that are not finished;
* chat message attachments while their conversation exists (decision Q14); the
  chat a revision was written in holds it only until a newer revision follows,
  older revisions are the document's history;
* for a lifecycle rule, content a chat's unfinished turn wrote: the turn presents
  it only when it ends;
* comment subjects anchored on an exact revision;
* action-run input files of a document;
* literal IDs in stored workflow definitions.

A reference that follows a document's head (an unpinned data source, a ``/latest``
URL, a schedule trigger) blocks Trash of the whole document, while older
revisions can still go. Uses from inside the set being trashed never block.

Purpose declarations (``image_purpose``, ``document_purpose``) grant every
artifact of the owner with that purpose. Rules treat each such artifact as in use;
a person's or agent's delete runs :class:`PurposeChecker` first, which searches
the declaring revisions' payloads and data for the exact ID and refuses when it
cannot run (decision Q16). The verdict records the data revisions it searched;
under the Trash locks a newer data revision makes it stale for its documents.

Concurrency: every writer of a new use holds what it names in its own transaction
and re-checks it, so it and a Trash (or a purge, a draft release or an expiry)
never both commit unseen. Deliverable writes, schedule triggers, comment subjects,
workflow saves, audio jobs and knowledgebase retries use
:func:`cognis.store.document_locks.hold_content`; video job admission share-locks
its input rows; knowledgebase and chat attachment update the exact file row under
a liveness condition (a chat attachment also records its chat in
``chat_attachments``); action runs lock their document's lineage and adopt only
temporary uploads, which Trash never takes.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from cognis import json_codec as json
from cognis.core.content_references import (
    DATA_BASE,
    PURPOSE,
    REFERRER_STATUSES,
    ROOT_OPTIONAL_KINDS,
    WARNING_KINDS,
    literal_content_ids,
    stored_payload,
)
from cognis.logging import get_logger
from cognis.models.task import TaskStatus
from cognis.models.video import TERMINAL_VIDEO_STATES
from cognis.store.content_liveness import DELIVERABLE_MIRROR_PURPOSE
from cognis.store.document_locks import lock_document_lineages
from cognis.store.feedback_models import FeedbackSubjectRow
from cognis.store.models import (
    ARTIFACT_LIVE_STATUSES,
    CONTENT_TRASHED_STATUS,
    ArtifactRecordRow,
    AudioJobRow,
    ChatAttachmentRow,
    ContentReferenceRow,
    Conversation,
    DeliverableActionRun,
    DeliverableRow,
    DirectTurnRequestRow,
    KnowledgebaseArtifactRow,
    KnowledgebaseRow,
    Schedule,
    StepRun,
    Task,
    VideoJobRow,
    WorkflowRow,
)

logger = get_logger(__name__)

UseKind = Literal[
    "document",
    "knowledgebase",
    "task",
    "schedule",
    "audio_job",
    "video_job",
    "chat",
    "feedback",
    "workflow",
]

TASK_TERMINAL_STATUSES = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
# Direct turn requests that can still run and present what they wrote.
UNFINISHED_TURN_STATUSES = ("queued", "claimed", "running", "absorbing", "recoverable")
TURN_CLOCK_SKEW = timedelta(minutes=10)
# Bounds of one precise purpose check; beyond them the check cannot run.
PURPOSE_CHECK_MAX_DOCUMENTS = 50
PURPOSE_CHECK_MAX_SOURCES = 32


@dataclass(frozen=True, slots=True)
class TrashSet:
    """Rows about to leave, and the documents that leave as a whole."""

    artifact_ids: frozenset[str] = frozenset()
    deliverable_ids: frozenset[str] = frozenset()
    artifact_lineages: frozenset[str] = frozenset()
    deliverable_lineages: frozenset[str] = frozenset()

    @property
    def ids(self) -> frozenset[str]:
        """Every exact row ID; a deliverable's mirror artifact shares its ID."""
        return self.artifact_ids | self.deliverable_ids

    @property
    def lineages(self) -> frozenset[str]:
        """Every document trashed as a whole."""
        return self.artifact_lineages | self.deliverable_lineages


@dataclass(frozen=True, slots=True)
class ContentUse:
    """One user of one row (or whole document) in a :class:`TrashSet`."""

    target_id: str
    user_kind: UseKind
    user_id: str
    user_title: str | None
    user_owner_email: str | None
    ref_kind: str
    blocking: bool = True


@dataclass(frozen=True, slots=True)
class PurposeVerdict:
    """Result of a precise purpose check.

    ``checked`` are the declaring revisions that were searched; ``used`` maps an
    artifact to the checked revisions whose payload or data names it.
    ``followed`` maps a checked revision to each data lineage it reads at its head
    and the head revision that was searched for it ("" when there was none); a
    different head under the Trash locks makes the verdict stale for that revision.
    """

    checked: frozenset[str]
    used: dict[str, frozenset[str]] = field(default_factory=dict)
    followed: dict[str, dict[str, str]] = field(default_factory=dict)


class PurposeCheckUnavailable(RuntimeError):
    """The precise purpose check could not run; the delete is refused."""


class PurposeChecker(Protocol):
    """Searches declaring documents for exact artifact IDs."""

    async def verify(self, artifact_ids: set[str]) -> PurposeVerdict:
        """Return which declaring revisions name each artifact, or raise unavailable."""
        ...


async def content_uses(
    session: AsyncSession,
    targets: TrashSet,
    *,
    purpose: PurposeVerdict | None = None,
    chat_attachments: bool = True,
    unfinished_turns: bool = False,
) -> list[ContentUse]:
    """Every use of ``targets`` from outside the set; ``blocking=False`` are links.

    ``purpose`` is the precise verdict for a person's or agent's delete; without
    it every purpose declaration of a target's owner and purpose blocks (rules).
    ``chat_attachments=False`` is only for a rule that explicitly targets chat
    attachments (decision Q14). ``unfinished_turns`` is for rules: what a running
    turn wrote stays until the turn has presented it. A person or agent may still
    remove it, for example the agent's own scratch output.
    """
    if not targets.ids and not targets.lineages:
        return []
    uses: list[ContentUse] = []
    uses += await _payload_uses(session, targets)
    uses += await _purpose_uses(session, targets, purpose)
    uses += await _knowledgebase_uses(session, targets)
    uses += await _step_output_uses(session, targets)
    uses += await _schedule_uses(session, targets)
    uses += await _job_uses(session, targets)
    if chat_attachments:
        uses += await _chat_uses(session, targets)
    if unfinished_turns:
        uses += await _turn_output_uses(session, targets)
    uses += await _feedback_uses(session, targets)
    uses += await _action_input_uses(session, targets)
    uses += await _workflow_uses(session, targets)
    return sorted(
        set(uses),
        key=lambda use: (not use.blocking, use.target_id, use.user_kind, use.user_id, use.ref_kind),
    )


def _referrer(model: Any, targets: TrashSet) -> Any:
    return sa.and_(
        model.status.in_(REFERRER_STATUSES), model.deliverable_id.not_in(targets.deliverable_ids)
    )


async def _payload_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    ref = ContentReferenceRow
    source = aliased(DeliverableRow)
    exact = sa.and_(
        ref.target_id.in_(targets.ids),
        sa.not_(
            sa.and_(
                ref.ref_kind.in_(ROOT_OPTIONAL_KINDS),
                ref.target_id == ref.target_lineage_id,
            )
        ),
    )
    follows = sa.and_(ref.target_lineage_id.in_(targets.lineages), ref.ref_kind != DATA_BASE)
    rows = await session.execute(
        sa.select(
            ref.ref_kind,
            ref.target_id,
            ref.target_lineage_id,
            source.deliverable_id,
            source.title,
            source.owner_email,
        )
        .join(source, source.deliverable_id == ref.source_id)
        .where(ref.target_kind != "purpose", _referrer(source, targets), sa.or_(exact, follows))
    )
    uses = []
    for ref_kind, target_id, lineage_id, source_id, title, owner in rows.tuples():
        target = str(target_id if target_id in targets.ids else lineage_id)
        uses.append(
            ContentUse(
                target,
                "document",
                source_id,
                title,
                owner,
                ref_kind,
                blocking=ref_kind not in WARNING_KINDS,
            )
        )
    return uses


async def purpose_targets(
    session: AsyncSession, artifact_ids: set[str] | frozenset[str]
) -> dict[tuple[str, str], list[str]]:
    """Targets grouped by (owner, purpose), the key of purpose declarations."""
    rows = await session.execute(
        sa.select(
            ArtifactRecordRow.artifact_id, ArtifactRecordRow.owner_email, ArtifactRecordRow.purpose
        ).where(
            ArtifactRecordRow.artifact_id.in_(artifact_ids),
            ArtifactRecordRow.purpose != DELIVERABLE_MIRROR_PURPOSE,
            ArtifactRecordRow.owner_email.is_not(None),
        )
    )
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for artifact_id, owner, purpose in rows.tuples():
        grouped[(str(owner), str(purpose))].append(artifact_id)
    return dict(grouped)


async def purpose_declarations(
    session: AsyncSession, pairs: list[tuple[str, str]], *, exclude: frozenset[str] = frozenset()
) -> list[tuple[Any, ...]]:
    """Referrer revisions declaring one of ``pairs``.

    Rows are (declared owner, purpose, revision ID, revision title, revision owner).
    """
    if not pairs:
        return []
    ref = ContentReferenceRow
    source = aliased(DeliverableRow)
    rows = await session.execute(
        sa.select(
            ref.target_owner,
            ref.target_purpose,
            source.deliverable_id,
            source.title,
            source.owner_email,
        )
        .join(source, source.deliverable_id == ref.source_id)
        .where(
            ref.ref_kind == PURPOSE,
            source.status.in_(REFERRER_STATUSES),
            source.deliverable_id.not_in(exclude),
            sa.or_(
                *(
                    sa.and_(ref.target_owner == owner, ref.target_purpose == purpose)
                    for owner, purpose in pairs
                )
            ),
        )
    )
    return [tuple(row) for row in rows.tuples()]


async def _stale_revisions(session: AsyncSession, verdict: PurposeVerdict) -> set[str]:
    """Checked revisions whose followed data has a new head since it was searched.

    Share-locks the followed lineages first, so no data revision commits until
    the caller's transaction ends. Two such checks do not wait for each other;
    a Trash of a followed lineage itself holds it exclusively and is waited for.
    """
    from cognis.store.queries import get_artifact_lineage_head

    lineages = sorted({lineage for heads in verdict.followed.values() for lineage in heads})
    if not lineages:
        return set()
    await lock_document_lineages(session, ArtifactRecordRow, lineages, shared=True)
    current = {}
    for lineage_id in lineages:
        head = await get_artifact_lineage_head(session, lineage_id)
        current[lineage_id] = head.artifact_id if head is not None else ""
    return {
        revision
        for revision, heads in verdict.followed.items()
        if any(current[lineage] != searched for lineage, searched in heads.items())
    }


async def _purpose_uses(
    session: AsyncSession, targets: TrashSet, verdict: PurposeVerdict | None
) -> list[ContentUse]:
    grouped = await purpose_targets(session, targets.artifact_ids)
    declarations = await purpose_declarations(
        session, list(grouped), exclude=targets.deliverable_ids
    )
    stale = await _stale_revisions(session, verdict) if verdict and declarations else set()
    uses = []
    for owner, purpose, source_id, title, source_owner in declarations:
        assert source_id is not None and owner is not None and purpose is not None
        for artifact_id in grouped[(owner, purpose)]:
            if (
                verdict is None
                or source_id in stale
                or source_id not in verdict.checked
                or source_id in verdict.used.get(artifact_id, frozenset())
            ):
                uses.append(
                    ContentUse(artifact_id, "document", source_id, title, source_owner, PURPOSE)
                )
    return uses


async def _knowledgebase_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    source = KnowledgebaseArtifactRow
    rows = await session.execute(
        sa.select(
            source.artifact_id,
            source.pending_artifact_id,
            KnowledgebaseRow.knowledgebase_id,
            KnowledgebaseRow.name,
            KnowledgebaseRow.owner_email,
        )
        .join(KnowledgebaseRow, KnowledgebaseRow.knowledgebase_id == source.knowledgebase_id)
        .where(
            sa.or_(
                source.artifact_id.in_(targets.artifact_ids),
                source.pending_artifact_id.in_(targets.artifact_ids),
            ),
            source.status.not_in(("detached", "removed")),
            KnowledgebaseRow.status != "deleted",
        )
    )
    uses = []
    for active, pending, kb_id, name, owner in rows.tuples():
        for target in {active, pending} & targets.artifact_ids:
            uses.append(
                ContentUse(str(target), "knowledgebase", kb_id, name, owner, "knowledgebase")
            )
    return uses


async def _step_output_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    if not targets.deliverable_ids:
        return []
    # A step's recorded output, whatever state its task is in (decision Q3).
    by_output = (
        sa.select(StepRun.deliverable_id, Task.task_id, Task.title, Task.created_by)
        .join(Task, Task.task_id == StepRun.task_id)
        .where(StepRun.deliverable_id.in_(targets.deliverable_ids))
    )
    # Every draft a task that has not finished wrote: its workflow can still
    # approve a rejected draft (review loops, exhausted handling).
    by_writer = (
        sa.select(DeliverableRow.deliverable_id, Task.task_id, Task.title, Task.created_by)
        .join(StepRun, StepRun.step_run_id == DeliverableRow.step_run_id)
        .join(Task, Task.task_id == StepRun.task_id)
        .where(
            DeliverableRow.deliverable_id.in_(targets.deliverable_ids),
            Task.status.not_in(TASK_TERMINAL_STATUSES),
        )
    )
    uses = []
    for statement in (by_output, by_writer):
        for target, task_id, title, owner in (await session.execute(statement)).tuples():
            uses.append(ContentUse(str(target), "task", task_id, title, owner, "step_output"))
    return uses


async def _schedule_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    if not targets.lineages:
        return []
    rows = await session.execute(
        sa.select(
            Schedule.schedule_id, Schedule.name, Schedule.created_by, Schedule.trigger_lineages
        ).where(Schedule.trigger_lineages.is_not(None))
    )
    uses = []
    for schedule_id, name, owner, lineages in rows.tuples():
        for lineage in set(lineages or ()) & targets.lineages:
            uses.append(ContentUse(lineage, "schedule", schedule_id, name, owner, "trigger"))
    return uses


async def _job_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    from cognis.core.audio_jobs import TERMINAL as AUDIO_TERMINAL

    uses = []
    audio = await session.scalars(
        sa.select(AudioJobRow).where(AudioJobRow.status.not_in(AUDIO_TERMINAL))
    )
    for job in audio:
        used = {job.deliverable_id, job.script_artifact_id, *(job.part_artifact_ids or ())}
        for target in used & targets.ids:
            uses.append(
                ContentUse(str(target), "audio_job", job.job_id, None, job.owner_email, "job")
            )
    video = await session.scalars(
        sa.select(VideoJobRow).where(VideoJobRow.status.not_in(TERMINAL_VIDEO_STATES))
    )
    for video_job in video:
        # Jobs from before 208 get their inputs indexed before any delete runs.
        used = {video_job.request_artifact_id, *(video_job.input_artifact_ids or ())} | {
            str(output.get("artifact_id"))
            for output in video_job.outputs or ()
            if isinstance(output, dict)
        }
        for target in used & targets.ids:
            uses.append(
                ContentUse(
                    target, "video_job", video_job.job_id, None, video_job.owner_email, "job"
                )
            )
    return uses


async def _chat_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    # The chat a revision was written in holds it only until a newer revision,
    # live or in Trash, follows: older revisions are the document's history.
    newer = aliased(ArtifactRecordRow)
    superseded = sa.exists().where(
        newer.lineage_id
        == sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id),
        newer.revision > ArtifactRecordRow.revision,
        newer.status.in_((*ARTIFACT_LIVE_STATUSES, CONTENT_TRASHED_STATUS)),
    )
    rows = await session.execute(
        sa.select(
            ArtifactRecordRow.artifact_id,
            Conversation.conversation_id,
            Conversation.title,
            Conversation.user_email,
        )
        .join(Conversation, Conversation.conversation_id == ArtifactRecordRow.conversation_id)
        .where(
            ArtifactRecordRow.artifact_id.in_(targets.artifact_ids),
            ArtifactRecordRow.message_role.is_not(None),
            ArtifactRecordRow.purpose != DELIVERABLE_MIRROR_PURPOSE,
            Conversation.status != "deleted",
            sa.not_(superseded),
        )
    )
    # Every other chat a person attached the exact file to, and forks of it.
    attached = await session.execute(
        sa.select(
            ChatAttachmentRow.artifact_id,
            Conversation.conversation_id,
            Conversation.title,
            Conversation.user_email,
        )
        .join(Conversation, Conversation.conversation_id == ChatAttachmentRow.conversation_id)
        .where(
            ChatAttachmentRow.artifact_id.in_(targets.artifact_ids),
            Conversation.status != "deleted",
        )
    )
    # A file attached in the chat it came from is found by both queries.
    unique = dict.fromkeys([*rows.tuples(), *attached.tuples()])
    return [
        ContentUse(artifact_id, "chat", conversation_id, title, owner, "chat_attachment")
        for artifact_id, conversation_id, title, owner in unique
    ]


async def _turn_output_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    turn = DirectTurnRequestRow
    written: list[tuple[Any, ...]] = []
    for model, key, ids in (
        (ArtifactRecordRow, ArtifactRecordRow.artifact_id, targets.artifact_ids),
        (DeliverableRow, DeliverableRow.deliverable_id, targets.deliverable_ids),
    ):
        if ids:
            rows = await session.execute(
                sa.select(
                    key,
                    Conversation.conversation_id,
                    Conversation.title,
                    Conversation.user_email,
                    model.created_at,
                )
                .join(Conversation, Conversation.conversation_id == model.conversation_id)
                .where(key.in_(ids))
            )
            written += list(rows.tuples())
    if not written:
        return []
    earliest = await session.execute(
        sa.select(turn.conversation_id, sa.func.min(turn.created_at))
        .where(
            turn.conversation_id.in_({row[1] for row in written}),
            turn.status.in_(UNFINISHED_TURN_STATUSES),
        )
        .group_by(turn.conversation_id)
    )
    admitted = {conversation_id: at for conversation_id, at in earliest.tuples()}
    # Admission uses the database clock and the write the controller's; the
    # allowance covers skew between them.
    return [
        ContentUse(str(target), "chat", conversation_id, title, owner, "turn_output")
        for target, conversation_id, title, owner, created_at in written
        if conversation_id in admitted
        and _aware(admitted[conversation_id]) <= _aware(created_at) + TURN_CLOCK_SKEW
    ]


def _aware(value: datetime) -> datetime:
    # SQLite returns naive UTC timestamps.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _feedback_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    # A comment thread belongs to its document: it never blocks Trash of the whole
    # document, only of the exact revision it is anchored on.
    content_ref = FeedbackSubjectRow.source["content_ref"].as_string()
    rows = await session.execute(
        sa.select(FeedbackSubjectRow.subject_id, content_ref, FeedbackSubjectRow.owner_email).where(
            content_ref.in_(targets.ids),
            sa.or_(
                FeedbackSubjectRow.lineage_id.is_(None),
                FeedbackSubjectRow.lineage_id.not_in(targets.lineages),
            ),
        )
    )
    return [
        ContentUse(str(target), "feedback", subject_id, None, owner, "comments")
        for subject_id, target, owner in rows.tuples()
    ]


async def _action_input_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    run = DeliverableActionRun
    document = aliased(DeliverableRow)
    rows = await session.execute(
        sa.select(
            ArtifactRecordRow.artifact_id,
            document.deliverable_id,
            document.title,
            document.owner_email,
        )
        .join(run, sa.func.substr(ArtifactRecordRow.source_anchor, 1, 36) == run.run_id)
        .join(
            document,
            sa.func.coalesce(document.lineage_id, document.deliverable_id) == run.lineage_id,
        )
        .where(
            ArtifactRecordRow.artifact_id.in_(targets.artifact_ids),
            ArtifactRecordRow.purpose == "action_input",
            _referrer(document, targets),
        )
    )
    return [
        ContentUse(artifact_id, "document", source_id, title, owner, "action_input")
        for artifact_id, source_id, title, owner in rows.tuples()
    ]


async def _workflow_uses(session: AsyncSession, targets: TrashSet) -> list[ContentUse]:
    needles = sorted(targets.ids | targets.lineages)
    if not needles:
        return []
    text = sa.cast(WorkflowRow.definition, sa.Text)
    uses = []
    for start in range(0, len(needles), 100):
        chunk = needles[start : start + 100]
        rows = await session.execute(
            sa.select(
                WorkflowRow.workflow_id,
                WorkflowRow.name,
                WorkflowRow.owner_email,
                WorkflowRow.definition,
            ).where(sa.or_(*(text.contains(needle, autoescape=True) for needle in chunk)))
        )
        for workflow_id, name, owner, definition in rows.tuples():
            # The same rule a workflow save holds its literal IDs by.
            named = literal_content_ids(definition)
            for needle in chunk:
                if needle in named:
                    uses.append(
                        ContentUse(needle, "workflow", workflow_id, name, owner, "workflow_arg")
                    )
    return uses


class RichPurposeChecker:
    """Precise purpose check over declaring revisions' payloads and data sources.

    Runs outside database transactions: it reads payloads from object storage and
    searches data sources in the evaluation worker. Every declaring revision that
    counts as a referrer is searched, head or older, through its current
    (unpinned) and pinned data sources.
    """

    def __init__(self, session_factory: Any, artifact_store: Any, rich_data: Any | None) -> None:
        self._session_factory = session_factory
        self._artifact_store = artifact_store
        self._rich_data = rich_data

    async def verify(self, artifact_ids: set[str]) -> PurposeVerdict:
        """Return which declaring revisions name each artifact; raise when it cannot run."""
        from cognis.store.queries import get_artifact_lineage_head

        async with self._session_factory() as session:
            grouped = await purpose_targets(session, artifact_ids)
            declarations = await purpose_declarations(session, list(grouped))
            if not declarations:
                return PurposeVerdict(checked=frozenset())
            ids = sorted({row[2] for row in declarations if row[2]})
            if len(ids) > PURPOSE_CHECK_MAX_DOCUMENTS:
                raise PurposeCheckUnavailable("too many documents declare this purpose")
            documents = list(
                await session.scalars(
                    sa.select(DeliverableRow).where(DeliverableRow.deliverable_id.in_(ids))
                )
            )
        needles_by_document: dict[str, set[str]] = defaultdict(set)
        for owner, purpose, source_id, _title, _owner in declarations:
            assert source_id is not None and owner is not None and purpose is not None
            needles_by_document[source_id].update(grouped[(owner, purpose)])
        used: dict[str, set[str]] = defaultdict(set)
        sources: dict[str, Any] = {}
        searched_by: dict[str, set[str]] = defaultdict(set)
        checked: set[str] = set()
        # Per declaring revision: followed lineage -> the head revision searched.
        followed: dict[str, dict[str, str]] = defaultdict(dict)
        for document in documents:
            needles = needles_by_document[document.deliverable_id]
            try:
                payload, content = await stored_payload(document, self._artifact_store)
            except FileNotFoundError:
                # Not searched, so it keeps counting as a user.
                continue
            checked.add(document.deliverable_id)
            text = json.dumps(payload) + content
            for needle in needles:
                if needle in text:
                    used[needle].add(document.deliverable_id)
            declared = (payload or {}).get("data_sources") or {}
            async with self._session_factory() as session:
                for declaration in declared.values():
                    if not isinstance(declaration, dict):
                        continue
                    if declaration.get("pinned"):
                        row = await session.get(ArtifactRecordRow, declaration["pinned"])
                    else:
                        base = await session.get(ArtifactRecordRow, declaration.get("artifact"))
                        lineage = (
                            (base.lineage_id or base.artifact_id)
                            if base is not None
                            else declaration.get("artifact")
                        )
                        row = await get_artifact_lineage_head(session, str(lineage))
                        followed[document.deliverable_id][str(lineage)] = (
                            row.artifact_id if row is not None else ""
                        )
                    if row is not None:
                        sources[row.artifact_id] = row
                        searched_by[row.artifact_id].add(document.deliverable_id)
        if len(sources) > PURPOSE_CHECK_MAX_SOURCES:
            raise PurposeCheckUnavailable("too many data sources declare this purpose")
        verdict = PurposeVerdict(checked=frozenset(checked), followed=dict(followed))
        if not sources:
            return replace(verdict, used={key: frozenset(value) for key, value in used.items()})
        rich_data = self._rich_data
        if rich_data is None:
            raise PurposeCheckUnavailable("the data evaluation runtime is not available")
        for source_id, row in sources.items():
            wanted = sorted(
                {needle for doc in searched_by[source_id] for needle in needles_by_document[doc]}
            )
            try:
                found = await rich_data.sources_containing([row], wanted)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise PurposeCheckUnavailable("a data source could not be searched") from exc
            for needle in found:
                used[needle].update(searched_by[source_id])
        return replace(verdict, used={key: frozenset(value) for key, value in used.items()})
