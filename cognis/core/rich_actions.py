"""Deliverable action admission, owner execution and retained run audit."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import Table, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts.preview import classify_artifact_preview, supports_artifact_view
from cognis.artifacts.store import ArtifactStore
from cognis.core.cluster_signals import (
    ClusterSignalKind,
    ClusterSignalScope,
    ClusterSignalService,
)
from cognis.core.content_access import note_content_access
from cognis.core.evaluation_runtime import EvaluationError
from cognis.core.events import Event, EventBus, EventType
from cognis.core.feedback.primitives import Actor, FeedbackError, digest, encode
from cognis.core.feedback.service import FeedbackService
from cognis.core.image_variants import heif_to_jpeg, is_heif
from cognis.core.project_access import resolve_project_role_by_id
from cognis.core.rich_data import RichDataService
from cognis.core.staged_attachments import stage_attachment
from cognis.core.task_queue import TaskQueue
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.models import feedback as feedback_dto
from cognis.models.rich_actions import (
    ACTION_ADAPTER,
    ACTION_GUEST_FILE_MAX_BYTES,
    ActionDefinition,
    ActionFileRef,
    ActionRunRequest,
    ActionRunResponse,
    ActionRunsResponse,
    ActionStepResponse,
    FileInput,
    InlineActionWorkflow,
    unmet_require_any,
)
from cognis.models.rich_data import SourceRevision
from cognis.models.task import TaskDelivery
from cognis.models.workflow import (
    CompletionDeliveryPolicy,
    CompletionModeFamily,
    DeliverableActionContext,
    Workflow,
    WorkflowState,
    canonical_workflow_digest,
    pin_effective_workflow,
)
from cognis.rendering.render_worker import RenderWorkerError
from cognis.store.content_liveness import deliverable_row_is_readable
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.feedback_models import FeedbackSubmissionRow
from cognis.store.models import (
    Agent,
    ArtifactRecordRow,
    Conversation,
    DeliverableActionRun,
    DeliverableRow,
    Session,
    StepRun,
    Task,
    WorkflowRow,
)
from cognis.store.queries import (
    get_deliverable,
    get_deliverable_lineage_head,
    insert_row_if_absent,
)

logger = logging.getLogger(__name__)

# A one-click request identical to a run admitted this recently joins that run.
ONE_CLICK_DEBOUNCE = timedelta(seconds=5)
_TERMINAL_RUN = frozenset({"completed", "failed", "cancelled"})


class _Joined(Exception):
    """Admission found an earlier run that answers this one-click request."""

    def __init__(self, run_id: str, kind: Literal["in_flight", "debounced", "unchanged"]):
        super().__init__(run_id)
        self.run_id, self.kind = run_id, kind


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def resolve_action_workflow(
    registry: WorkflowRegistry,
    definition: ActionDefinition,
    *,
    owner: str,
    action_name: str,
    origin: str,
) -> Workflow | None:
    """Resolve only the document owner's registry and the normal workflow contract."""
    if definition.chat is not None:
        return None
    if isinstance(definition.workflow, InlineActionWorkflow):
        workflow = Workflow(
            workflow_id="wf_action_"
            + digest(encode([owner, definition.model_dump(mode="json")]))[:32],
            name=definition.label,
            owner_email=owner,
            lifecycle="ephemeral",
            steps=definition.workflow.steps,
        )
    else:
        assert isinstance(definition.workflow, str)
        registered = await registry.get(definition.workflow, owner_email=owner)
        if registered is None:
            raise ValueError(f"Action {action_name!r}: workflow is not available to the owner")
        workflow = registered
    if origin != "owner_configured" and any(step.type == "program" for step in workflow.steps):
        raise ValueError("Agent-composed actions cannot introduce program steps")
    return workflow


async def lock_act_authority(
    db: AsyncSession, actor: Actor, lineage_id: str, project_ids: list[str | None]
) -> None:
    """Hold a reader's act permission and the lineage head until this transaction ends.

    Revisions and email-grant changes lock the lineage root; project grant
    changes lock their project row (lock_resource_share_transition); share and
    guest changes write their own rows. All are locked here, root first.
    ``project_ids`` names every project that can grant access: the feedback
    subject's (which authorization reads) and the document's.
    """
    from cognis.store.document_locks import lock_document_lineages
    from cognis.store.feedback_models import FeedbackGuestSessionRow, FeedbackShareRow
    from cognis.store.models import ProjectRow

    await lock_document_lineages(db, DeliverableRow, [lineage_id])
    if actor.user_email:
        for project_id in sorted({project for project in project_ids if project}):
            await db.get(ProjectRow, project_id, with_for_update=True, populate_existing=True)
    if actor.share_id:
        await db.get(FeedbackShareRow, actor.share_id, with_for_update=True, populate_existing=True)
    if actor.guest_session_id:
        await db.get(
            FeedbackGuestSessionRow,
            actor.guest_session_id,
            with_for_update=True,
            populate_existing=True,
        )


def action_identity(actor: Actor) -> str:
    """Use the audit representation without changing feedback's actor identity."""
    return f"user:{actor.user_email}" if actor.user_email else f"guest:{actor.guest_session_id}"


def action_run_id(actor: Actor, lineage: str, action: str, key: str) -> str:
    """Use the same identity for staging and admission."""
    return "run_" + digest(encode([lineage, action, action_identity(actor), key]))[:32]


def file_binding(actor: Actor, run_id: str, revision: str, name: str) -> str:
    return digest(encode([run_id, revision, name, actor.share_id, actor.guest_session_id]))


def file_size_limit(actor: Actor, definition: FileInput) -> int:
    return (
        min(definition.max_bytes, ACTION_GUEST_FILE_MAX_BYTES)
        if actor.share_id
        else definition.max_bytes
    )


def file_mime_allowed(field: FileInput, mime: str) -> bool:
    return not field.accept or any(
        mime == pattern or (pattern.endswith("/*") and mime.startswith(pattern[:-1]))
        for pattern in field.accept
    )


class RichActions:
    """One admission boundary shared by authenticated and public action routes."""

    def __init__(
        self,
        *,
        factory: async_sessionmaker[Any],
        store: ArtifactStore,
        feedback: FeedbackService,
        data: RichDataService,
        queue: TaskQueue,
        registry: WorkflowRegistry,
        bus: EventBus,
        cluster: ClusterSignalService,
    ) -> None:
        self.factory, self.store, self.feedback = factory, store, feedback
        self.data, self.queue, self.registry, self.bus = data, queue, registry, bus
        self.cluster = cluster

    async def start(self) -> None:
        """Observe canonical terminal transitions; reads reconcile missed notifications."""
        for kind in self._event_types():
            self.bus.subscribe(kind, self._task_event)

    async def close(self) -> None:
        """Release only this service's subscribers."""
        for kind in self._event_types():
            self.bus.unsubscribe(kind, self._task_event)

    @staticmethod
    def _event_types() -> tuple[EventType, ...]:
        return (
            EventType.TASK_STARTED,
            EventType.TASK_COMPLETED,
            EventType.TASK_FAILED,
            EventType.TASK_CANCELLED,
            EventType.TASK_PAUSED,
            EventType.STEP_STARTED,
            EventType.STEP_COMPLETED,
            EventType.STEP_FAILED,
            EventType.STEP_PAUSED,
            EventType.SESSION_COMPLETED,
            EventType.SESSION_FAILED,
        )

    async def subject(self, actor: Actor, deliverable_id: str) -> str:
        """Resolve a signed-in document view through the existing source owner."""
        resolved = await self.feedback.sources.resolve(
            actor,
            feedback_dto.ResolveSourceRequest(
                source=feedback_dto.DocumentSourceRef(kind="document", content_ref=deliverable_id),
                context=feedback_dto.StandaloneFeedbackContext(kind="standalone"),
            ),
        )
        return resolved.subject_id

    async def read(
        self, actor: Actor, subject_id: str, *, act: bool = False
    ) -> tuple[
        Any,
        DeliverableRow,
        Literal["owner", "grant", "project", "link"],
        feedback_dto.FeedbackCapabilities,
    ]:
        async with self.factory() as db:
            subject, caps = await self.feedback.sources.authorize(
                db, actor, subject_id, "act" if act else "read"
            )
            if subject.lineage_id is None or subject.source.get("kind") != "document":
                raise FeedbackError(404, "not_found", "Deliverable not found")
            head = await get_deliverable_lineage_head(db, subject.lineage_id)
            if head is None:
                raise FeedbackError(404, "not_found", "Deliverable not found")
            if actor.share_id:
                surface: Literal["owner", "grant", "project", "link"] = "link"
            elif actor.user_email == subject.owner_email:
                surface = "owner"
            else:
                _, membership = await resolve_project_role_by_id(
                    db, subject.project_id, actor.user_email or ""
                )
                surface = "project" if membership.role is not None else "grant"
        return subject, head, surface, caps

    async def run(
        self,
        actor: Actor,
        subject_id: str,
        viewed_id: str,
        action_name: str,
        request: ActionRunRequest,
        admits: Callable[[DeliverableRow], bool] | None = None,
        authorize: Callable[[AsyncSession, str], Awaitable[None]] | None = None,
    ) -> ActionRunResponse:
        """Admit once, before dispatch, with no caller authority over owner execution.

        ``admits`` lets a caller add a policy over the exact revision that admission
        then requires to still be the lineage head (the document chat's own action list).
        ``authorize`` rechecks a caller's own authority over that head inside the
        admission transaction (an agent's write access), raising FeedbackError to refuse.
        """
        if len(encode(request.model_dump(mode="json"))) > 32_000:
            raise FeedbackError(422, "inputs_too_large", "Action inputs exceed the size limit")
        subject, head, surface, _ = await self.read(actor, subject_id, act=True)
        run_id = action_run_id(actor, subject.lineage_id, action_name, request.idempotency_key)
        async with self.factory() as db:
            existing = await db.get(DeliverableActionRun, run_id)
            viewed = await get_deliverable(db, viewed_id)
        if existing:
            if existing.submission_id and existing.status in {"pending", "queued"}:
                await self.feedback.submissions.dispatch(
                    Actor.user(subject.owner_email),
                    existing.submission_id,
                )
            return await self.get(actor, subject_id, run_id)
        if (
            viewed is None
            or viewed.lineage_id != head.lineage_id
            or not deliverable_row_is_readable(viewed)
        ):
            raise FeedbackError(404, "not_found", "Deliverable not found")
        await hydrate_deliverable_payload(head, self.store)
        if admits is not None and not admits(head):
            raise FeedbackError(403, "action_not_declared", "This action is not available here")
        if viewed.deliverable_id != head.deliverable_id:
            await hydrate_deliverable_payload(viewed, self.store)
            previous = (viewed.rich_payload or {}).get("actions", {}).get(action_name)
            current = (head.rich_payload or {}).get("actions", {}).get(action_name)
            if previous is None or previous != current:
                raise FeedbackError(
                    409,
                    "action_changed",
                    "This action changed; reload the document",
                    details={"latest_deliverable_id": head.deliverable_id},
                )
        actions = ACTION_ADAPTER.validate_python((head.rich_payload or {}).get("actions", {}))
        definition = actions.get(action_name)
        if definition is None:
            raise FeedbackError(404, "not_found", "Action not found")
        origin = str((head.render_metadata or {}).get("actions_origin", "agent_composed"))
        try:
            workflow = await resolve_action_workflow(
                self.registry,
                definition,
                owner=subject.owner_email,
                action_name=action_name,
                origin=origin,
            )
        except ValueError as exc:
            raise FeedbackError(
                409, "action_unavailable", "The action workflow is unavailable"
            ) from exc
        if not head.owner_agent_id:
            raise FeedbackError(409, "missing_owner_agent", "The document has no execution agent")
        try:
            evaluated = await self.data.evaluate(
                head, request.params, strict=True, action=action_name, inputs=request.inputs
            )
        except EvaluationError as exc:
            raise FeedbackError(
                422, "invalid_inputs", "Action inputs or parameters are invalid"
            ) from exc
        assert evaluated.inputs is not None
        missing = unmet_require_any(definition, evaluated.inputs)
        if missing is not None:
            raise FeedbackError(
                422, "missing_inputs", f"Provide at least one of: {', '.join(missing)}."
            )
        files: list[ArtifactRecordRow] = []
        try:
            async with self.factory() as db:
                for name, field in definition.inputs.items():
                    if not isinstance(field, FileInput):
                        continue
                    refs = []
                    for artifact_id in evaluated.inputs[name]:
                        row = await db.get(ArtifactRecordRow, artifact_id)
                        self._validate_file(
                            row,
                            actor,
                            run_id,
                            head.deliverable_id,
                            name,
                            field,
                            subject.owner_email,
                        )
                        assert row is not None
                        files.append(row)
                        refs.append(
                            ActionFileRef(
                                artifact_id=row.artifact_id,
                                filename=row.filename,
                                mime_type=row.mime_type,
                                size_bytes=row.size_bytes,
                            ).model_dump()
                        )
                    evaluated.inputs[name] = refs
        except FeedbackError:
            async with self.factory() as db:
                winner = await db.get(DeliverableActionRun, run_id)
            if winner is not None:
                return await self.get(actor, subject_id, run_id)
            raise
        context = DeliverableActionContext(
            run_id=run_id,
            triggered_by=action_identity(actor),
            deliverable_id=head.deliverable_id,
            action=action_name,
            surface=surface,
            inputs=evaluated.inputs,
            params=evaluated.params,
            sources={name: ref.artifact_id for name, ref in evaluated.source_vector.items()},
        )
        reuse_digest = (
            canonical_workflow_digest(workflow)
            if definition.idempotent and not definition.confirm_in_view and workflow is not None
            else None
        )
        if not definition.confirm_in_view:
            # A chat run's audit status follows its receipt only when read; refresh the
            # caller's unsettled ones (receipt reads stay outside admission) so a
            # finished run is not joined as in flight.
            async with self.factory() as db:
                unsettled = (
                    await db.scalars(
                        select(DeliverableActionRun).where(
                            DeliverableActionRun.lineage_id == head.lineage_id,
                            DeliverableActionRun.action == action_name,
                            DeliverableActionRun.triggered_by == context.triggered_by,
                            DeliverableActionRun.task_id.is_(None),
                            DeliverableActionRun.status.not_in(_TERMINAL_RUN),
                        )
                    )
                ).all()
            for pending in unsettled:
                await self._sync(pending)

        async def admit(
            db: AsyncSession,
            task_id: str | None,
            submission_id: str | None,
            conversation_id: str | None = None,
        ) -> None:
            # Execution creation owns this audit and its rate bucket in one
            # transaction; stable task/packet identity is the only duplicate ledger.
            # The locks make the head and permission checks hold until commit.
            await lock_act_authority(
                db, actor, subject.lineage_id, [subject.project_id, head.project_id]
            )
            await self.feedback.sources.authorize(db, actor, subject_id, "act")
            latest = await get_deliverable_lineage_head(db, subject.lineage_id)
            if latest is None or latest.deliverable_id != head.deliverable_id:
                raise FeedbackError(
                    409,
                    "action_changed",
                    "The document changed; reload before running",
                    details={"latest_deliverable_id": latest.deliverable_id if latest else None},
                )
            if authorize is not None:
                await authorize(db, head.deliverable_id)
            if not definition.confirm_in_view:
                # Under the lineage lock, so identical concurrent requests serialize here.
                await self._join_identical(db, head, context, evaluated.source_vector, reuse_digest)
            # Adoption competes with expiry cleanup through the same conditional
            # update. Run/task creation owns commit, so rejection releases every file.
            for row in files:
                adopted = await db.scalar(
                    update(ArtifactRecordRow)
                    .where(
                        ArtifactRecordRow.artifact_id == row.artifact_id,
                        ArtifactRecordRow.status == "temporary",
                        ArtifactRecordRow.purpose == "action_input",
                        ArtifactRecordRow.source_anchor == row.source_anchor,
                        ArtifactRecordRow.expires_at > datetime.now(UTC),
                        ArtifactRecordRow.content_hash == row.content_hash,
                    )
                    .values(
                        status="attached",
                        expires_at=None,
                        source_anchor=f"{run_id}:{row.source_anchor}",
                        owner_email=subject.owner_email,
                        owner_agent_id=head.owner_agent_id,
                        conversation_id=conversation_id or head.conversation_id,
                        project_id=head.project_id,
                        message_role="user",
                    )
                    .returning(ArtifactRecordRow.artifact_id)
                )
                if adopted is None:
                    raise FeedbackError(
                        409, "upload_unavailable", "An action upload expired or was already used"
                    )
            db.add(
                DeliverableActionRun(
                    run_id=run_id,
                    lineage_id=head.lineage_id,
                    deliverable_id=head.deliverable_id,
                    action=action_name,
                    triggered_by=action_identity(actor),
                    surface=surface,
                    share_id=actor.share_id,
                    guest_label=actor.label
                    if actor.guest_session_id and actor.user_email is None
                    else None,
                    inputs=context.inputs,
                    params=context.params,
                    status="queued",
                    task_id=task_id,
                    submission_id=submission_id,
                )
            )
            await self.feedback.public.rate(
                actor,
                f"action:{subject.lineage_id}:{action_name}",
                min(definition.limit_per_minute or 6, 4)
                if actor.share_id
                else definition.limit_per_minute or 6,
                db=db,
            )
            await db.flush()

        try:
            if workflow is not None:
                await self._workflow(
                    run_id,
                    head,
                    subject.owner_email,
                    workflow,
                    origin,
                    context,
                    definition.label,
                    admit,
                )
            else:
                assert definition.chat is not None
                await self._chat(run_id, subject.owner_email, head, definition, context, admit)
        except _Joined as joined:
            # Nothing was created: the transaction that found the earlier run rolled back.
            response = await self.get(actor, subject_id, joined.run_id)
            return response.model_copy(update={"joined": joined.kind})
        except (IntegrityError, FeedbackError) as exc:
            if isinstance(exc, FeedbackError) and exc.code not in {
                "idempotency_conflict",
                "upload_unavailable",
            }:
                raise
            # A concurrent retry can lose the task/submission PK race. The execution
            # pointer is committed with creation, so only that exact winner is reused.
            async with self.factory() as db:
                winner = await db.get(DeliverableActionRun, run_id)
                if winner is None or not (winner.task_id or winner.submission_id):
                    raise
        await self._changed(run_id)
        return await self.get(actor, subject_id, run_id)

    @staticmethod
    async def _join_identical(
        db: AsyncSession,
        head: DeliverableRow,
        context: DeliverableActionContext,
        sources: dict[str, SourceRevision],
        reuse_digest: str | None,
    ) -> None:
        """Raise _Joined when an earlier run by the same caller answers this request.

        Identical means the same action, inputs and evaluated params. A queued or
        running identical run is joined; one admitted within the debounce window is
        joined whatever its outcome. Only an opted-in workflow may reuse the
        latest completed run, and only if its pinned definition, inputs, params,
        and document and source revisions still qualify.
        """
        mine = (
            DeliverableActionRun.lineage_id == head.lineage_id,
            DeliverableActionRun.action == context.action,
            DeliverableActionRun.triggered_by == context.triggered_by,
        )
        now = datetime.now(UTC)
        # Unsettled rows (the row status lags its task) and the debounce window,
        # however many other runs the caller started meanwhile.
        candidates = (
            await db.scalars(
                select(DeliverableActionRun).where(
                    *mine,
                    DeliverableActionRun.status.not_in(_TERMINAL_RUN)
                    | (DeliverableActionRun.created_at >= now - ONE_CLICK_DEBOUNCE),
                )
            )
        ).all()
        for row in sorted(candidates, key=lambda item: _aware(item.created_at), reverse=True):
            if row.inputs != context.inputs or row.params != context.params:
                continue
            task = await db.get(Task, row.task_id) if row.task_id else None
            submission = (
                await db.get(FeedbackSubmissionRow, row.submission_id)
                if task is None and row.submission_id
                else None
            )
            # A chat run whose submission was rejected never runs, whatever its audit says.
            rejected = submission is not None and submission.delivery == "rejected"
            status = task.status if task is not None else row.status
            if status not in _TERMINAL_RUN and not rejected:
                raise _Joined(row.run_id, "in_flight")
            if _aware(row.created_at) >= now - ONE_CLICK_DEBOUNCE:
                raise _Joined(row.run_id, "debounced")
        if reuse_digest is None:
            return
        # Compare with what actually ran, not the current definition under the same ID.
        completed = (
            await db.execute(
                select(
                    DeliverableActionRun,
                    Task.workflow_state["effective_workflow_digest"].as_string(),
                )
                .join(Task, Task.task_id == DeliverableActionRun.task_id)
                .where(*mine, Task.status == "completed")
                .order_by(DeliverableActionRun.created_at.desc())
                .limit(1)
            )
        ).one_or_none()
        if completed is None:
            return
        latest, pinned_digest = completed
        if (
            pinned_digest != reuse_digest
            or latest.inputs != context.inputs
            or latest.params != context.params
        ):
            return
        # A revision created shortly before admission may have committed after the
        # run read its sources, so the run did not necessarily see it.
        admitted = _aware(latest.created_at) - ONE_CLICK_DEBOUNCE
        own_sessions = select(StepRun.session_id).where(
            StepRun.task_id == latest.task_id, StepRun.session_id.is_not(None)
        )
        newer_document = await db.scalar(
            select(DeliverableRow.deliverable_id)
            .where(
                DeliverableRow.lineage_id == head.lineage_id,
                DeliverableRow.deliverable_id != latest.deliverable_id,
                DeliverableRow.created_at > admitted,
                DeliverableRow.session_id.is_(None)
                | DeliverableRow.session_id.not_in(own_sessions),
            )
            .limit(1)
        )
        if newer_document is not None:
            return
        lineages = {source.lineage_id for source in sources.values()}
        if lineages:
            newer = await db.scalar(
                select(ArtifactRecordRow.artifact_id)
                .where(
                    (ArtifactRecordRow.lineage_id.in_(lineages))
                    | (ArtifactRecordRow.artifact_id.in_(lineages)),
                    ArtifactRecordRow.created_at > admitted,
                    ArtifactRecordRow.session_id.is_(None)
                    | ArtifactRecordRow.session_id.not_in(own_sessions),
                )
                .limit(1)
            )
            if newer is not None:
                return
        raise _Joined(latest.run_id, "unchanged")

    async def upload(
        self,
        actor: Actor,
        subject_id: str,
        viewed_id: str,
        action: str,
        name: str,
        key: str,
        filename: str,
        mime: str,
        size: int,
        chunks: AsyncIterator[bytes],
        slot: int = 0,
    ) -> ActionFileRef:
        """Stage bounded bytes under current action permission and submission identity."""
        from cognis.artifacts.store import sanitize_artifact_filename

        if not 1 <= len(key) <= 128:
            raise FeedbackError(422, "invalid_key", "Invalid idempotency key")
        subject, head, _, _ = await self.read(actor, subject_id, act=True)
        if head.deliverable_id != viewed_id:
            raise FeedbackError(409, "action_changed", "Reload the document before uploading")
        await hydrate_deliverable_payload(head, self.store)
        definition = ACTION_ADAPTER.validate_python(
            (head.rich_payload or {}).get("actions", {})
        ).get(action)
        field = definition.inputs.get(name) if definition else None
        if not isinstance(field, FileInput):
            raise FeedbackError(422, "invalid_input", "File input not found")
        assert definition is not None
        if not 0 <= slot < field.max_files:
            raise FeedbackError(422, "too_many_files", "File slot exceeds the input limit")
        mime = mime.split(";", 1)[0].strip().lower()
        # HEIF photos are stored as JPEG, so an input that takes JPEG takes them whatever
        # type the browser declared; their bytes decide below.
        converts = file_mime_allowed(field, "image/jpeg")
        if not (converts or file_mime_allowed(field, mime)):
            raise FeedbackError(422, "invalid_mime", "This file type is not accepted")
        limit = file_size_limit(actor, field)
        if size < 1 or size > limit:
            raise FeedbackError(413, "file_too_large", f"File must be between 1 and {limit} bytes")
        run_id = action_run_id(actor, subject.lineage_id, action, key)
        binding = file_binding(actor, run_id, viewed_id, name)
        artifact_id = "art_" + digest(encode([binding, slot]))[:32]
        async with self.factory() as db:
            previous = await db.get(ArtifactRecordRow, artifact_id)
        if previous is not None:
            if not previous.content_hash:
                raise FeedbackError(
                    409, "upload_in_progress", "Upload is still in progress. Try again."
                )
            if previous.status == "attached":
                run = await self.get(actor, subject_id, run_id)
                if any(
                    isinstance(value, list)
                    and any(
                        isinstance(item, dict) and item.get("artifact_id") == artifact_id
                        for item in value
                    )
                    for value in run.inputs.values()
                ):
                    return ActionFileRef(
                        artifact_id=previous.artifact_id,
                        filename=previous.filename,
                        mime_type=previous.mime_type,
                        size_bytes=previous.size_bytes,
                    )
            self._validate_file(
                previous, actor, run_id, viewed_id, name, field, subject.owner_email
            )
            return ActionFileRef(
                artifact_id=previous.artifact_id,
                filename=previous.filename,
                mime_type=previous.mime_type,
                size_bytes=previous.size_bytes,
            )
        await self.feedback.public.rate(
            actor,
            f"action:{subject.lineage_id}:{action}",
            min(definition.limit_per_minute or 6, 4)
            if actor.share_id
            else definition.limit_per_minute or 6,
        )
        total = 0
        # The first bytes tell a HEIF photo apart whatever type the browser declared.
        prefix = b""
        async for chunk in chunks:
            prefix += chunk
            if len(prefix) >= 12:
                break

        async def bounded() -> AsyncIterator[bytes]:
            nonlocal total

            async def received() -> AsyncIterator[bytes]:
                if prefix:
                    yield prefix
                async for chunk in chunks:
                    yield chunk

            async for chunk in received():
                total += len(chunk)
                if total > limit:
                    raise FeedbackError(413, "file_too_large", f"File exceeds {limit} bytes")
                yield chunk
            if not total:
                raise FeedbackError(422, "empty_file", "File is empty")

        upload: AsyncIterator[bytes] = bounded()
        heif = converts and is_heif(prefix)
        if not heif and not file_mime_allowed(field, mime):
            raise FeedbackError(422, "invalid_mime", "This file type is not accepted")
        if heif:
            original = b"".join([chunk async for chunk in upload])
            try:
                converted = await heif_to_jpeg(original)
            except (TimeoutError, RenderWorkerError) as exc:
                logger.info(
                    "Action upload HEIF conversion failed: action=%s input=%s error=%s",
                    action,
                    name,
                    getattr(exc, "category", type(exc).__name__),
                )
                raise FeedbackError(
                    422, "invalid_image", "The photo could not be converted to JPEG"
                ) from exc
            del original
            if len(converted) > limit:
                raise FeedbackError(413, "file_too_large", f"File exceeds {limit} bytes")

            async def single() -> AsyncIterator[bytes]:
                yield converted

            upload, mime, size = single(), "image/jpeg", len(converted)
            filename = (filename.rsplit(".", 1)[0] if "." in filename else filename) + ".jpg"

        async def validate_image(row: ArtifactRecordRow) -> None:
            if not mime.startswith("image/"):
                return
            from PIL import Image, UnidentifiedImageError

            content, _ = await self.store.async_load(row.namespace, row.object_id, row.filename)

            def verify_image() -> None:
                with Image.open(io.BytesIO(content)) as image:
                    # iPhone photos with an HDR gain map are MPO: a JPEG with extra images.
                    actual = {Image.MIME.get(image.format or "")}
                    if image.format == "MPO":
                        actual.add("image/jpeg")
                    if mime not in actual:
                        raise ValueError("Image MIME does not match its bytes")
                    image.verify()

            try:
                await asyncio.to_thread(verify_image)
            except (
                UnidentifiedImageError,
                OSError,
                ValueError,
                Image.DecompressionBombError,
            ) as exc:
                raise FeedbackError(
                    422, "invalid_mime", "The file is not a valid image of this type"
                ) from exc

        try:
            row = await stage_attachment(
                factory=self.factory,
                store=self.store,
                artifact_id=artifact_id,
                filename=sanitize_artifact_filename(filename, default="attachment"),
                mime_type=mime,
                kind="image" if mime.startswith("image/") else "file",
                size_bytes=size,
                chunks=upload,
                owner_email=subject.owner_email,
                author_email=actor.user_email,
                purpose="action_input",
                binding=binding,
                validate=validate_image,
            )
        except IntegrityError as exc:
            raise FeedbackError(
                409, "upload_in_progress", "Upload is still in progress. Try again."
            ) from exc
        return ActionFileRef(
            artifact_id=row.artifact_id,
            filename=row.filename,
            mime_type=row.mime_type,
            size_bytes=row.size_bytes,
        )

    async def file_url(
        self, actor: Actor, subject_id: str, run_id: str, artifact_id: str
    ) -> dict[str, str]:
        """Expose only an input of a run the caller can currently read."""
        run = await self.get(actor, subject_id, run_id)
        if not any(
            isinstance(value, list)
            and any(
                isinstance(item, dict) and item.get("artifact_id") == artifact_id for item in value
            )
            for value in run.inputs.values()
        ):
            raise FeedbackError(404, "not_found", "Action file not found")
        async with self.factory() as db:
            row = await db.get(ArtifactRecordRow, artifact_id)
        if row is None or row.purpose != "action_input" or row.status != "attached":
            raise FeedbackError(404, "not_found", "Action file not found")
        # Signed URLs count when issued; fetching them records nothing.
        note_content_access("artifact", row.artifact_id, "public" if actor.share_id else "person")
        return {
            "url": self.store.get_public_url(
                row.namespace,
                row.object_id,
                row.filename,
                ttl_seconds=300,
                mode="view"
                if classify_artifact_preview(row.filename, row.mime_type) == "image"
                and supports_artifact_view(row.filename, row.mime_type)
                else "download",
            )
        }

    @staticmethod
    def _validate_file(
        row: ArtifactRecordRow | None,
        actor: Actor,
        run_id: str,
        revision: str,
        name: str,
        field: FileInput,
        owner: str,
    ) -> None:
        if (
            row is None
            or row.status != "temporary"
            or row.purpose != "action_input"
            or row.source_anchor != file_binding(actor, run_id, revision, name)
            or row.owner_email != owner
            or not row.content_hash
            or row.expires_at is None
            or row.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)
            or row.size_bytes > file_size_limit(actor, field)
            or not file_mime_allowed(field, row.mime_type)
        ):
            raise FeedbackError(422, "invalid_upload", "Invalid or expired action upload")

    async def _workflow(
        self,
        run_id: str,
        head: DeliverableRow,
        owner: str,
        workflow: Workflow,
        origin: str,
        context: DeliverableActionContext,
        label: str,
        admit: Callable[[AsyncSession, str | None, str | None], Awaitable[None]],
    ) -> None:
        async with self.factory() as db:
            run = await db.get(DeliverableActionRun, run_id)
            if run is not None and run.task_id:
                return
        state = pin_effective_workflow(WorkflowState(action_context=context), workflow)
        assert head.owner_agent_id is not None

        async def attach(db: AsyncSession, task: Task) -> None:
            if workflow.lifecycle == "ephemeral":
                await insert_row_if_absent(
                    db,
                    cast(Table, WorkflowRow.__table__),
                    {
                        "workflow_id": workflow.workflow_id,
                        "name": workflow.name,
                        "owner_email": owner,
                        "lifecycle": "ephemeral",
                        "definition": workflow.model_dump(mode="json", exclude_none=True),
                    },
                    index_elements=["workflow_id"],
                )
            task.workflow_state = state.model_dump(mode="json")
            await admit(db, task.task_id, None)

        await self.queue.submit(
            task_id="task_" + run_id.removeprefix("run_"),
            created_by=owner,
            agent_id=head.owner_agent_id,
            creation_origin=origin,
            title=label,
            description=f"Run the published deliverable action: {label}",
            source_type="deliverable_action",
            source_ref=run_id,
            queue_name="actions",
            project_id=head.project_id,
            workflow_id=workflow.workflow_id,
            interaction_mode_override="step_requests",
            delivery=TaskDelivery(mode="silent"),
            completion_delivery=CompletionDeliveryPolicy(
                completion_mode_family=CompletionModeFamily.DIRECT,
                allow_silent_completion=True,
            ),
            creation_participant=attach,
        )

    async def _chat(
        self,
        run_id: str,
        owner: str,
        head: DeliverableRow,
        definition: ActionDefinition,
        context: DeliverableActionContext,
        admit: Callable[[AsyncSession, str | None, str | None, str | None], Awaitable[None]],
    ) -> None:
        assert head.owner_agent_id is not None
        # One conversation per lineage, action and caller. Earlier runs link it through
        # their submission; conversations that published the lineage are never targets.
        producers = select(DeliverableRow.conversation_id).where(
            DeliverableRow.lineage_id == head.lineage_id,
            DeliverableRow.conversation_id.is_not(None),
        )
        async with self.factory() as db:
            reusable = await db.scalar(
                select(Conversation.conversation_id)
                .join(
                    FeedbackSubmissionRow,
                    FeedbackSubmissionRow.destination_conversation_id
                    == Conversation.conversation_id,
                )
                .join(
                    DeliverableActionRun,
                    DeliverableActionRun.submission_id == FeedbackSubmissionRow.submission_id,
                )
                .where(
                    DeliverableActionRun.lineage_id == head.lineage_id,
                    DeliverableActionRun.action == context.action,
                    DeliverableActionRun.triggered_by == context.triggered_by,
                    Conversation.user_email == owner,
                    Conversation.agent_id == head.owner_agent_id,
                    Conversation.status == "active",
                    Conversation.conversation_id.not_in(producers),
                    Conversation.project_id == head.project_id
                    if head.project_id
                    else Conversation.project_id.is_(None),
                )
                .order_by(DeliverableActionRun.created_at.desc())
                .limit(1)
            )
        destination: feedback_dto.ConversationDestination | feedback_dto.NewFollowupDestination
        if reusable is not None:
            destination = feedback_dto.ConversationDestination(
                kind="existing_followup", conversation_id=reusable
            )
        else:
            destination = feedback_dto.NewFollowupDestination(
                kind="new_followup",
                agent_id=head.owner_agent_id,
                project_id=head.project_id,
                title=f"{head.title or 'Deliverable'} · {definition.label}"[:200],
            )

        async def attach(db: AsyncSession, submission: FeedbackSubmissionRow) -> None:
            await admit(db, None, submission.submission_id, submission.destination_conversation_id)

        receipt = await self.feedback.submissions.prepare_action(
            owner=owner,
            agent_id=head.owner_agent_id,
            deliverable_id=head.deliverable_id,
            destination=destination,
            run_id=run_id,
            instruction=definition.chat or "",
            context=context.model_dump(mode="json"),
            creation_participant=attach,
        )
        await self.feedback.submissions.dispatch(
            Actor.user(owner),
            receipt.submission_id,
        )

    async def get(self, actor: Actor, subject_id: str, run_id: str) -> ActionRunResponse:
        """Read one run under current document access and reconcile canonical state."""
        subject, _, _, _ = await self.read(actor, subject_id)
        async with self.factory() as db:
            row = await db.get(DeliverableActionRun, run_id)
            if (
                row is None
                or row.lineage_id != subject.lineage_id
                or (
                    (actor.share_id is not None or actor.user_email != subject.owner_email)
                    and row.triggered_by != action_identity(actor)
                )
            ):
                raise FeedbackError(404, "not_found", "Action run not found")
        return self._visible(actor, subject.owner_email, await self._sync(row))

    @staticmethod
    def _visible(actor: Actor, owner: str, run: ActionRunResponse) -> ActionRunResponse:
        # Action conversations are private to the document owner; other callers keep
        # their run status and summary without a link they could not open.
        if actor.share_id is None and actor.user_email == owner:
            return run
        return run.model_copy(update={"conversation_id": None})

    async def list(self, actor: Actor, subject_id: str) -> ActionRunsResponse:
        """List retained audits without granting access to other owner tasks."""
        subject, head, _, caps = await self.read(actor, subject_id)
        async with self.factory() as db:
            agent = await db.get(Agent, head.owner_agent_id) if head.owner_agent_id else None
            query = select(DeliverableActionRun).where(
                DeliverableActionRun.lineage_id == subject.lineage_id
            )
            if actor.share_id is not None or actor.user_email != subject.owner_email:
                query = query.where(DeliverableActionRun.triggered_by == action_identity(actor))
            rows = (
                await db.scalars(
                    query.order_by(
                        DeliverableActionRun.created_at.desc(), DeliverableActionRun.run_id
                    ).limit(100)
                )
            ).all()
        return ActionRunsResponse(
            items=[
                self._visible(actor, subject.owner_email, await self._sync(row)) for row in rows
            ],
            agent_name=(agent.display_name or agent.name) if agent else None,
            can_act=caps.act,
            can_inspect=actor.share_id is None and actor.user_email == subject.owner_email,
        )

    async def _sync(self, row: DeliverableActionRun) -> ActionRunResponse:
        receipt = None
        conversation_id = None
        steps: list[ActionStepResponse] = []
        owner_attention = None
        error_source = None
        if row.submission_id:
            async with self.factory() as db:
                submission = await db.get(FeedbackSubmissionRow, row.submission_id)
            if submission is not None:
                conversation_id = submission.destination_conversation_id
                receipt = await self.feedback.submissions.receipt(
                    Actor.user(submission.sender_email), row.submission_id
                )
        # Audit locks cover metadata only; receipt/event-store work stays outside.
        async with self.factory() as db:
            current = await db.scalar(
                select(DeliverableActionRun)
                .where(DeliverableActionRun.run_id == row.run_id)
                .with_for_update()
            )
            assert current is not None
            row = current
            if row.task_id:
                task = await db.get(Task, row.task_id)
                if task is not None:
                    row.status = {"pending": "queued", "ready": "queued"}.get(
                        task.status, task.status
                    )
                    state = WorkflowState.model_validate(task.workflow_state or {})
                    if task.status == "completed":
                        row.outcome_summary = (task.result_summary or "Action completed.")[:2048]
                    elif task.status == "failed":
                        row.error = (
                            "Action execution failed. The owner can inspect the run for details."
                        )
                    owner_attention = state.pending_pause_type
                    recorded = (
                        await db.scalars(
                            select(StepRun)
                            .where(
                                StepRun.task_id == task.task_id,
                                StepRun.attempt_number == task.attempt_number,
                            )
                            .order_by(StepRun.started_at)
                        )
                    ).all()
                    definitions = (state.effective_workflow_definition or {}).get("steps", [])
                    if task.status == "failed" and 0 <= state.current_step_index < len(definitions):
                        failed_name = definitions[state.current_step_index]["name"]
                        failed = next(
                            (step for step in reversed(recorded) if step.step_name == failed_name),
                            None,
                        )
                        info = (
                            (failed.runtime_info or {})
                            if failed is not None and failed.status == "failed"
                            else {}
                        )
                        head = info.get("revision_conflict_head")
                        if isinstance(head, str) and re.fullmatch(
                            r"(?:art|dlv)_[0-9a-f]{32}", head
                        ):
                            row.error = (
                                f"Source revision conflict. Latest head: {head}. "
                                "Refresh and run again."
                            )
                        elif isinstance(info.get("sql_user_error"), str):
                            # The document's own check refused the change; its bounded
                            # error() text is what every reader of the run sees.
                            row.error = info["sql_user_error"]
                            error_source = "document"
                    statuses = {step.step_name: step.status for step in recorded}
                    steps = [
                        ActionStepResponse(
                            name=step["name"],
                            type=step["type"],
                            status=statuses.get(
                                step["name"],
                                "skipped" if step["name"] in state.skipped_steps else "pending",
                            ),
                        )
                        for step in definitions
                    ]
            elif receipt is not None and row.status not in {"completed", "failed", "cancelled"}:
                row.status = {
                    "complete": "completed",
                    "canceled": "cancelled",
                    "rejected": "failed",
                    "retryable_error": "failed",
                    "irrecoverable_error": "failed",
                }.get(str(receipt.work), str(receipt.work))
                if row.status == "completed":
                    row.outcome_summary = "Action completed."
            if row.status in {"completed", "failed", "cancelled"}:
                row.completed_at = row.completed_at or datetime.now(UTC)
            else:
                row.completed_at = None
            response = ActionRunResponse.model_validate(row, from_attributes=True).model_copy(
                update={
                    "steps": steps,
                    "owner_attention": owner_attention,
                    "conversation_id": conversation_id,
                    "error_source": error_source,
                }
            )
            await db.commit()
        return response

    async def _task_event(self, event: Event) -> None:
        async with self.factory() as db:
            query = select(DeliverableActionRun)
            if event.data.get("task_id"):
                query = query.where(DeliverableActionRun.task_id == event.data["task_id"])
            elif event.data.get("session_id"):
                query = (
                    query.join(
                        FeedbackSubmissionRow,
                        DeliverableActionRun.submission_id == FeedbackSubmissionRow.submission_id,
                    )
                    .join(
                        Session,
                        Session.conversation_id
                        == FeedbackSubmissionRow.destination_conversation_id,
                    )
                    .where(
                        Session.session_id == event.data["session_id"],
                        DeliverableActionRun.status.not_in(["completed", "failed", "cancelled"]),
                    )
                )
            else:
                return
            rows = (await db.scalars(query)).all()
        for row in rows:
            await self._sync(row)
            await self._changed(row.run_id, revision=str(event.timestamp))

    async def _changed(self, run_id: str, *, revision: str | None = None) -> None:
        async with self.factory() as db:
            row = await db.get(DeliverableActionRun, run_id)
        if row is not None:
            watermark = f"{row.run_id}:{revision or row.status}"
            scope = ClusterSignalScope(lineage_id=row.lineage_id)
            await self.bus.publish(
                Event(
                    type=EventType.CLUSTER_SCOPE_INVALIDATED,
                    data={
                        "kind": ClusterSignalKind.ACTION_RUN_CHANGED,
                        "scope": scope.model_dump(exclude_none=True),
                        "revision": watermark,
                    },
                )
            )
            await self.cluster.publish(
                ClusterSignalKind.ACTION_RUN_CHANGED,
                scope=scope,
                revision=watermark,
            )
