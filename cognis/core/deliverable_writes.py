"""Canonical deliverable persistence, independent of turn presentation.

The caller owns cancellation and presentation. This operation owns one write
transaction (scope lock before lineage lock), the feedback link and commit.
Staged writes lock the existing transfer before the lineage and consume it in
that transaction; transfer-derived deliverable IDs reconcile uncertain commits.
Existing query hooks own object-storage rollback cleanup. No write presents or
retries itself, and legacy stored payloads retain their read compatibility.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from typing import Any

from cognis.core.artifact_revisions import (
    ArtifactRevisionView,
    ArtifactWriteParticipant,
    ContentActor,
)
from cognis.core.content_projects import lock_document_scope, resolve_new_content_project_id
from cognis.core.content_refs import authorize_supersedes_target
from cognis.core.daily_brief_contract import CURRENT_DAILY_BRIEF_CONTRACT_VERSION
from cognis.core.deliverable_authoring import (
    ResolvedDeliverableAuthoring,
    resolve_deliverable_authoring,
    rich_action_for_presentation,
)
from cognis.models.deliverable import DeliverableRevisionError, RichPayloadValidationError
from cognis.store.models import ArtifactRecordRow, DeliverableRow
from cognis.store.queries import complete_revision_conflict, create_deliverable, update_step_run

logger = logging.getLogger(__name__)


class DeliverablePersistenceError(RuntimeError):
    """Persistence/backend failure after deterministic deliverable validation."""


async def _check_chat_declaration(
    session_factory: Any,
    actor: ContentActor,
    authoring: ResolvedDeliverableAuthoring,
    raw: dict[str, Any],
) -> None:
    """A chat may name only agents the owner can use and existing hard step profiles."""
    from cognis.core.project_access import resolve_agent_use_grant
    from cognis.core.step_profiles import StepProfileRegistry, StepProfileUnavailableError
    from cognis.models.document_chat import ChatDeclaration
    from cognis.store.models import Agent

    declaration = ChatDeclaration.model_validate(raw)
    registry = await StepProfileRegistry.from_session_factory(session_factory)
    try:
        registry.require_definition(declaration.step_profile, "document chat", hard=True)
    except StepProfileUnavailableError as exc:
        raise RichPayloadValidationError(
            reason="invalid_rich_chat_target",
            path="$.chat.step_profile",
            expected="An existing hard step profile, for example system:document-chat",
        ) from exc
    async with session_factory() as db:
        base = (
            await authorize_supersedes_target(
                db,
                authoring.supersedes,
                user_email=actor.user_email,
                accessor_conversation_id=actor.conversation_id,
                accessor_agent_id=actor.agent_id,
                accessor_session_id=actor.session_id,
            )
            if authoring.supersedes
            else None
        )
        owner = base.owner_email if base is not None else actor.user_email
        project_id = base.project_id if base is not None else authoring.project_id
        # "producer" is the lineage's owner agent, which answers the chat at run time.
        agent_id = (
            (base.owner_agent_id if base is not None else actor.agent_id)
            if declaration.agent == "producer"
            else declaration.agent
        )
        agent = await db.get(Agent, agent_id) if agent_id else None
        usable = (
            owner is not None
            and agent is not None
            and agent.status == "active"
            and (
                agent.owner_email == owner
                or await resolve_agent_use_grant(
                    db, agent_id=agent.agent_id, user_email=owner, project_id=project_id
                )
                is not None
            )
        )
    if not usable:
        raise RichPayloadValidationError(
            reason="invalid_rich_chat_target",
            path="$.chat.agent",
            expected="producer or an active agent the document owner can use",
        )


async def write_deliverable_document(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    turn_id: str | None,
    step_run_id: str | None,
    authoring: ResolvedDeliverableAuthoring,
    execution_fence: Any = None,
    feedback_agents: Any = None,
    allow_comments: bool = False,
    daily_brief_contract_fingerprint: str | None = None,
    daily_brief_contract_version: int | None = None,
    deliverable_id: str | None = None,
    staged: Any = None,
    transaction_participant: ArtifactWriteParticipant | None = None,
    silent: bool = False,
) -> DeliverableRow:
    """Persist one revision without changing step context or presenting it."""
    from cognis import json_codec as json
    from cognis.core.document_drafts import reject_draft_references
    from cognis.core.feedback.authoring import prepare_result_write

    reject_draft_references(authoring.content.encode())
    if authoring.rich is not None:
        reject_draft_references(json.dumps(authoring.rich).encode())

    if actor.conversation_id is None:
        raise DeliverableRevisionError(
            "invalid_context", "Deliverable writes require a conversation."
        )
    persisted_authoring = authoring
    feedback_write = None
    if feedback_agents is not None:
        feedback_scope = await feedback_agents.scope(actor.session_id, turn_id)
        await feedback_agents.before_write(feedback_scope, authoring.supersedes)
        feedback_write = await prepare_result_write(feedback_agents, feedback_scope)
    if authoring.source_artifact_id is not None:
        presentation = (
            authoring.rich.get("metadata", {}).get("presentation")
            if authoring.rich is not None
            else None
        )
        persisted_authoring = await resolve_deliverable_authoring(
            {
                "action": rich_action_for_presentation(presentation),
                "payload_artifact": {"artifact_id": authoring.source_artifact_id},
                **({"supersedes": authoring.supersedes} if authoring.supersedes else {}),
            },
            session_factory=session_factory,
            artifact_store=artifact_store,
            owner_email=actor.user_email,
            conversation_id=actor.conversation_id,
            agent_id=actor.agent_id,
            expected_artifact_id=authoring.source_artifact_id,
            expected_digest=authoring.source_digest,
        )
    actions_origin = "agent_composed"
    if persisted_authoring.rich and persisted_authoring.rich.get("actions"):
        from cognis.core.rich_actions import resolve_action_workflow
        from cognis.core.workflow_registry import WorkflowRegistry
        from cognis.models.rich_actions import ACTION_ADAPTER
        from cognis.store.queries import get_agent

        async with session_factory() as db:
            base = (
                await authorize_supersedes_target(
                    db,
                    authoring.supersedes,
                    user_email=actor.user_email,
                    accessor_conversation_id=actor.conversation_id,
                    accessor_agent_id=actor.agent_id,
                    accessor_session_id=actor.session_id,
                )
                if authoring.supersedes
                else None
            )
            owner = base.owner_email if base is not None else actor.user_email
            author_agent = await get_agent(db, actor.agent_id) if actor.agent_id else None
        if owner is None:
            raise RichPayloadValidationError(
                reason="invalid_rich_action_target",
                path="$.actions",
                expected="Actions require a document owner",
            )
        if (author_agent and author_agent.owner_email == owner) or (
            actor.agent_id is None and actor.user_email == owner
        ):
            actions_origin = "owner_configured"
        registry = WorkflowRegistry(session_factory)
        try:
            for name, action in ACTION_ADAPTER.validate_python(
                persisted_authoring.rich["actions"]
            ).items():
                await resolve_action_workflow(
                    registry, action, owner=owner, action_name=name, origin=actions_origin
                )
        except ValueError as exc:
            raise RichPayloadValidationError(
                reason="invalid_rich_action_target", path="$.actions", expected=str(exc)
            ) from exc
    if persisted_authoring.rich and persisted_authoring.rich.get("chat"):
        await _check_chat_declaration(
            session_factory, actor, authoring, persisted_authoring.rich["chat"]
        )
    async with session_factory() as db_session:
        try:
            if execution_fence is not None and step_run_id is not None:
                await execution_fence.assert_current(db_session)
            # Sharing and lineage changes use the same lock order.
            await lock_document_scope(db_session, actor.conversation_id)
            if deliverable_id is not None and staged is None:
                from cognis.store.queries import get_deliverable

                previous = await get_deliverable(db_session, deliverable_id)
                if previous is not None:
                    return previous
            if staged is not None:
                from cognis.core.binary_transfers import lock_transfer_publication
                from cognis.store.queries import get_deliverable

                assert deliverable_id is not None
                upload = await lock_transfer_publication(
                    db_session, staged, owner_email=actor.user_email, session_id=actor.session_id
                )
                if upload.state == "consumed":
                    previous = await get_deliverable(db_session, deliverable_id)
                    if previous is None:
                        raise DeliverableRevisionError(
                            "invalid_transfer", "Published transfer is unavailable."
                        )
                    if transaction_participant is not None:
                        await transaction_participant(db_session, previous.deliverable_id, False)
                    return previous
                upload.state = "consumed"
            revision_target = None
            if authoring.supersedes is not None:
                revision_target = await authorize_supersedes_target(
                    db_session,
                    authoring.supersedes,
                    user_email=actor.user_email,
                    accessor_conversation_id=actor.conversation_id,
                    accessor_agent_id=actor.agent_id,
                    accessor_session_id=actor.session_id,
                    lock=True,
                )
                if silent and revision_target.step_run_id is not None:
                    raise DeliverableRevisionError(
                        "step_owned_deliverable",
                        "Artifact writes cannot revise a workflow step output.",
                    )
                if allow_comments and (
                    revision_target.owner_email != actor.user_email
                    or revision_target.owner_agent_id != actor.agent_id
                ):
                    raise DeliverableRevisionError(
                        "sharing_not_allowed", "Only the owner may publish a comment link."
                    )
            if (
                revision_target is not None
                and authoring.project_id is not None
                and authoring.project_id != revision_target.project_id
            ):
                raise DeliverableRevisionError(
                    "project_not_writable", "A revision keeps its document's project."
                )
            document_project_id = (
                revision_target.project_id
                if revision_target is not None
                else await resolve_new_content_project_id(
                    db_session,
                    user_email=actor.user_email,
                    agent_id=actor.agent_id,
                    conversation_id=actor.conversation_id,
                    session_id=actor.session_id,
                    requested_project_id=authoring.project_id,
                )
            )
            row = await create_deliverable(
                db_session,
                step_run_id=step_run_id,
                conversation_id=actor.conversation_id if step_run_id is None else None,
                session_id=actor.session_id if step_run_id is None else None,
                turn_id=turn_id if step_run_id is None else None,
                content=persisted_authoring.content,
                format=persisted_authoring.format,
                title=persisted_authoring.title,
                target=None,
                outputs=persisted_authoring.outputs,
                rich=persisted_authoring.rich,
                artifact_store=artifact_store,
                media_owner_email=actor.user_email,
                media_accessor_conversation_id=actor.conversation_id,
                media_accessor_agent_id=actor.agent_id,
                published_owner_email=actor.user_email if step_run_id is None else None,
                supersedes_deliverable_id=authoring.supersedes,
                project_id=document_project_id,
                deliverable_id=deliverable_id,
            )
            if daily_brief_contract_fingerprint is not None:
                render_metadata = dict(row.render_metadata or {})
                render_metadata["daily_brief_contract"] = {
                    "version": daily_brief_contract_version or CURRENT_DAILY_BRIEF_CONTRACT_VERSION,
                    "validated_payload_fingerprint": daily_brief_contract_fingerprint,
                }
                row.render_metadata = render_metadata
            if persisted_authoring.rich and persisted_authoring.rich.get("actions"):
                row.render_metadata = {
                    **(row.render_metadata or {}),
                    "actions_origin": actions_origin,
                }
            chat = persisted_authoring.rich.get("chat") if persisted_authoring.rich else None
            if isinstance(chat, dict):
                from cognis.core.document_chat_policy import CHAT_STEP_PROFILE_KEY
                from cognis.models.document_chat import ChatDeclaration

                # Lets step-profile deletion find the document's live chat profile.
                row.render_metadata = {
                    **(row.render_metadata or {}),
                    CHAT_STEP_PROFILE_KEY: ChatDeclaration.model_validate(chat).step_profile,
                }
            if step_run_id is not None:
                await update_step_run(db_session, step_run_id, deliverable_id=row.deliverable_id)
            if feedback_write is not None:
                await feedback_write(db_session, row.deliverable_id, True)
            if transaction_participant is not None:
                await transaction_participant(db_session, row.deliverable_id, True)
            await db_session.commit()
        except RichPayloadValidationError:
            raise
        except DeliverableRevisionError as exc:
            raise await complete_revision_conflict(db_session, exc) from None
        except Exception as exc:
            logger.error(
                "Deliverable persistence failed",
                extra={
                    "extra_data": {
                        "operation": "write_deliverable",
                        "session_id": actor.session_id,
                        "turn_id": turn_id,
                        "step_run_id": step_run_id,
                        "error_type": type(exc).__name__,
                        "error_code": getattr(getattr(exc, "orig", None), "sqlite_errorname", None),
                    }
                },
            )
            raise DeliverablePersistenceError(f"{type(exc).__name__}: {str(exc)[:500]}") from exc
    return row


async def write_deliverable_source(
    *,
    session_factory: Any,
    artifact_store: Any,
    actor: ContentActor,
    content: bytes | None,
    mime_type: str,
    supersedes: str | None,
    project_id: str | None,
    staged: Any,
    transaction_participant: ArtifactWriteParticipant | None,
    agent_ids: list[str] | None,
    document_id: str | None = None,
) -> tuple[ArtifactRecordRow, ArtifactRevisionView]:
    """Adapt an artifact source write to canonical, silent deliverable persistence."""
    from cognis import json_codec as json
    from cognis.core.artifact_revisions import validate_document_content
    from cognis.core.binary_transfers import lock_transfer_publication
    from cognis.models.deliverable import ArtifactRevisionError
    from cognis.store.queries import get_artifact_record, get_deliverable_lineage_summary

    if agent_ids is not None:
        raise ArtifactRevisionError("sharing_not_allowed", "Use document sharing for deliverables.")
    if actor.conversation_id is None:
        raise ArtifactRevisionError("invalid_context", "Deliverable writes require a conversation.")
    identity = (
        "dlv_" + uuid.uuid5(uuid.NAMESPACE_URL, "cognis:rich-transfer:" + staged.transfer_id).hex
        if staged is not None
        else document_id
    )

    async def result(row: DeliverableRow) -> tuple[ArtifactRecordRow, ArtifactRevisionView]:
        from cognis.core.rich_composition import composition_hints
        from cognis.store.deliverable_storage import hydrate_deliverable_payload

        await hydrate_deliverable_payload(row, artifact_store)
        async with session_factory() as db_session:
            record = await get_artifact_record(db_session, row.deliverable_id)
            if record is None:
                raise RuntimeError("Deliverable publication record is unavailable.")
            summary = await get_deliverable_lineage_summary(db_session, row)
        return record, ArtifactRevisionView(
            artifact_id=row.deliverable_id,
            lineage_id=summary.lineage_id,
            revision=int(row.revision or 1),
            supersedes_artifact_id=row.supersedes_deliverable_id,
            latest_artifact_id=summary.latest_deliverable_id,
            latest_revision=summary.latest_revision,
            revision_count=summary.revision_count,
            is_latest=summary.latest_deliverable_id == row.deliverable_id,
            project_id=row.project_id,
            author_email=row.author_email,
            author_agent_id=row.author_agent_id,
            composition_hints=composition_hints(row.rich_payload),
        )

    if staged is not None:
        from cognis.store.queries import get_deliverable

        assert identity is not None
        async with session_factory() as db_session:
            upload = await lock_transfer_publication(
                db_session,
                staged,
                owner_email=actor.user_email,
                session_id=actor.session_id,
            )
            if upload.state == "consumed":
                previous = await get_deliverable(db_session, identity)
                if previous is None:
                    raise ArtifactRevisionError(
                        "invalid_transfer", "Published transfer is unavailable."
                    )
                if transaction_participant is not None:
                    await transaction_participant(db_session, previous.deliverable_id, False)
                db_session.expunge(previous)
                await db_session.rollback()
            else:
                previous = None
        if previous is not None:
            return await result(previous)
        content, _ = await artifact_store.async_load(
            staged.namespace, staged.artifact_id, staged.filename
        )
        if (
            len(content) != staged.size_bytes
            or hashlib.sha256(content).hexdigest() != staged.sha256
        ):
            raise ArtifactRevisionError(
                "invalid_transfer", "Transfer content integrity check failed."
            )
    if content is None:
        raise ValueError("Deliverable source content is required")
    base = None
    if supersedes:
        async with session_factory() as db_session:
            base = await authorize_supersedes_target(
                db_session,
                supersedes,
                user_email=actor.user_email,
                accessor_conversation_id=actor.conversation_id,
                accessor_agent_id=actor.agent_id,
                accessor_session_id=actor.session_id,
            )
            if base.step_run_id is not None:
                raise DeliverableRevisionError(
                    "step_owned_deliverable",
                    "Artifact writes cannot revise a workflow step output.",
                )
    if (base is not None and base.format == "rich") or mime_type.split(";", 1)[
        0
    ] == "application/vnd.cognis.rich+json":
        validate_document_content(content, "application/json")
        arguments = {"action": "rich", "payload": json.loads(content.decode("utf-8"))}
    else:
        assert base is not None
        arguments = {
            "content": content.decode("utf-8"),
            "format": base.format,
            "title": base.title,
        }
    if supersedes is not None:
        arguments["supersedes"] = supersedes
    if project_id is not None:
        arguments["project_id"] = project_id
    authoring = await resolve_deliverable_authoring(
        arguments,
        session_factory=session_factory,
        artifact_store=artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=session_factory,
        artifact_store=artifact_store,
        actor=actor,
        turn_id=staged.transfer_id if staged is not None else uuid.uuid4().hex,
        step_run_id=None,
        authoring=authoring,
        deliverable_id=identity,
        staged=staged,
        transaction_participant=transaction_participant,
        silent=True,
    )
    return await result(row)
