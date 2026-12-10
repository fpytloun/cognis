"""Conversation and session lifecycle management."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import os
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.core.agent_direct import AGENT_DIRECT_KIND, agent_direct_context_ref
from cognis.core.agent_registry import SYSTEM_AGENTS
from cognis.core.canonical_history import read_complete_history
from cognis.core.delegate_configuration import (
    DELEGATE_CONFIGURATION_KEY,
    DelegateConfiguration,
    delegated_configuration,
)
from cognis.core.events import Event, EventBus, EventType
from cognis.core.followups import FollowUpPolicy
from cognis.core.immutable_prefix import (
    PREFIX_EVENT_TYPES,
    ImmutablePrefixEntry,
    build_context_snapshot_event,
    build_prefix_message_events,
)
from cognis.core.initial_profile_selection import (
    SELECTION_KEY,
    ProfileSelectionMode,
    initial_profile_metadata,
    initial_profile_pending,
)
from cognis.core.session_cache import CachedEvent, drop_prompt_token_calibration_if_oversized
from cognis.core.session_event_types import INTARIS_APPENDABLE_EVENT_TYPES
from cognis.core.session_fork import fork_session_events
from cognis.logging import get_logger
from cognis.models.agent import AgentDefinition
from cognis.models.session import (
    INTERNAL_CHILD_DELEGATION_MODES,
    TERMINAL_STATES,
    ConversationContext,
    ConversationLineage,
    ConversationModel,
    SessionEvent,
    SessionModel,
    SessionStatus,
    SessionTransition,
    with_session_events_turn_id,
)
from cognis.models.workflow import merge_session_policies
from cognis.runtime_context import (
    current_effective_working_directory,
    current_executor_environment,
    current_runtime_access_context,
    current_workspace_root,
    scoped_runtime_context,
)
from cognis.store import queries
from cognis.store.coordination import DatabaseLeaseStore, Lease
from cognis.store.models import Session as SessionRow

SessionCreationParticipant = Callable[[AsyncSession, SessionRow, bool], Awaitable[None]]

logger = get_logger(__name__)


class SessionRotationConflictError(RuntimeError):
    """The conversation root changed before a root rotation could commit."""


def _agent_direct_title(agent: AgentDefinition) -> str:
    """Return the stable visible title for an agent direct chat."""

    return (agent.display_name or agent.name or agent.agent_id).strip() or agent.agent_id


_WHITESPACE_RE = re.compile(r"\s+")
_MAX_INTENTION_LENGTH = 500
_MAX_STATUS_REASON_LENGTH = 500
_USABLE_REDO_SESSION_STATUSES = {SessionStatus.ACTIVE, SessionStatus.IDLE}


def _hash_log_value(value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


@dataclass(slots=True)
class HistoryRebaseResult:
    """Result of same-conversation history undo/redo."""

    operation: str
    session: SessionModel
    previous_session: SessionModel
    undo_available: bool
    redo_available: bool
    message: str


# Cognis → Intaris session status mapping.  Intaris does not have
# ``failed`` or ``cancelled``; both map to ``terminated`` with a
# machine-readable ``status_reason`` prefix.
_INTARIS_STATUS_MAP: dict[str, str] = {
    "active": "active",
    "idle": "idle",
    "completed": "completed",
    "suspended": "suspended",
    "terminated": "terminated",
    "failed": "terminated",
    "cancelled": "terminated",
}


def _map_cognis_to_intaris_status(
    cognis_status: str,
    *,
    completion_reason: str | None = None,
    result_summary: str | None = None,
    reason: str | None = None,
) -> tuple[str, str | None]:
    """Map a Cognis session status to an Intaris status + status_reason.

    Returns ``(intaris_status, status_reason)``.  The ``status_reason``
    is always bounded to ``_MAX_STATUS_REASON_LENGTH`` characters and
    uses machine-readable prefixes — never raw user/model content.
    """

    intaris_status = _INTARIS_STATUS_MAP.get(cognis_status, cognis_status)

    status_reason: str | None = None
    if cognis_status in ("failed", "cancelled"):
        status_reason = f"source_status={cognis_status}"
    elif cognis_status == "completed" and completion_reason:
        status_reason = f"completion_reason={completion_reason}"
    elif reason:
        status_reason = reason

    if status_reason and len(status_reason) > _MAX_STATUS_REASON_LENGTH:
        status_reason = status_reason[:_MAX_STATUS_REASON_LENGTH]

    return intaris_status, status_reason


def _normalize_intention(value: str | None, fallback: str = "Conversation") -> str:
    """Normalize a session intention to Intaris-safe length and whitespace."""

    collapsed = _WHITESPACE_RE.sub(" ", (value or "").strip())
    resolved = collapsed or fallback
    if len(resolved) <= _MAX_INTENTION_LENGTH:
        return resolved
    return resolved[: _MAX_INTENTION_LENGTH - 3].rstrip() + "..."


def _resolve_runtime_workdir() -> str | None:
    """Pick the most specific working directory from the runtime context vars."""

    workdir = current_effective_working_directory.get() or current_workspace_root.get()
    if isinstance(workdir, str) and workdir.strip():
        return workdir
    environment = current_executor_environment.get()
    cwd = getattr(environment, "cwd", None)
    if isinstance(cwd, str) and cwd.strip():
        return cwd
    home = getattr(environment, "home", None)
    if isinstance(home, str) and home.strip():
        return home
    return None


def executor_home_from_workspace_root(workspace_root: str | None) -> str | None:
    """Best-effort executor home inference from a known executor workspace path."""

    if isinstance(workspace_root, str):
        marker = "/src/"
        marker_index = workspace_root.find(marker)
        if marker_index > 0:
            return workspace_root[:marker_index]
    return None


def _resolve_executor_home() -> str | None:
    """Return the active executor home directory from runtime context, if known."""

    environment = current_executor_environment.get()
    home = getattr(environment, "home", None)
    if isinstance(home, str) and home.strip():
        return home
    return executor_home_from_workspace_root(current_workspace_root.get())


def _expand_executor_user_path(value: str, executor_home: str | None = None) -> str:
    if not executor_home or not (value == "~" or value.startswith("~/")):
        return value
    return f"{executor_home.rstrip('/')}{value[1:]}"


def _normalize_executor_path(value: str | None, *, executor_home: str | None = None) -> str | None:
    """Return an executor-visible absolute path for Intaris session policy."""

    if not isinstance(value, str) or not value.strip():
        return None
    stripped = _expand_executor_user_path(value.strip(), executor_home=executor_home)
    try:
        expanded = os.path.expandvars(stripped)
        if expanded == "~" or expanded.startswith("~/"):
            return expanded
        return os.path.realpath(expanded)
    except OSError:
        return stripped


async def _project_source_paths(db_session: AsyncSession, project_id: str | None) -> list[str]:
    """Return local_path entries from a project's sources, if any."""

    if not project_id:
        return []
    try:
        sources = await queries.list_project_sources(db_session, project_id)
    except Exception:
        # Best-effort: missing/unreadable project sources should not block
        # session creation. Intaris path policy enforcement still works
        # without project sources, just less broadly.
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for source in sources:
        local_path = (source.local_path or "").strip()
        if not local_path or local_path in seen:
            continue
        paths.append(local_path)
        seen.add(local_path)
    return paths


def _intaris_session_details(
    working_directory: str | None,
    *,
    source: str = "cognis",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the ``details`` payload for ``guardrails.create_session``.

    Including ``working_directory`` enables Intaris's classifier path
    policy: in-project reads fast-path through the read-only allowlist
    instead of falling through to the LLM evaluation path.
    """

    details: dict[str, Any] = {"source": source}
    if working_directory:
        details["working_directory"] = working_directory
    if extra:
        for key, value in extra.items():
            if value is not None:
                details[key] = value
    return details


def _derive_intaris_source_label(
    working_directory: str | None,
    *,
    project_paths: list[str],
    executor_home: str | None = None,
    fallback: str = "cognis",
) -> str:
    """Use the matching project source basename for Intaris display details."""

    executor_home = executor_home or _resolve_executor_home()
    normalized_workdir = _normalize_executor_path(working_directory, executor_home=executor_home)
    if not normalized_workdir:
        return fallback
    for project_path in project_paths:
        normalized_project_path = _normalize_executor_path(
            project_path, executor_home=executor_home
        )
        if normalized_project_path and (
            normalized_workdir == normalized_project_path
            or normalized_workdir.startswith(f"{normalized_project_path}/")
        ):
            return normalized_project_path.rstrip("/").rsplit("/", 1)[-1] or fallback
    return fallback


def _intaris_session_policy(
    working_directory: str | None,
    *,
    project_paths: list[str] | None = None,
    additional_allowed_paths: list[str] | None = None,
    executor_home: str | None = None,
    executor_tmpdir: str | None = None,
    interaction_mode: str | None = None,
    session_policy: dict[str, Any] | None = None,
    agent: AgentDefinition | None = None,
    conversation_data: dict[str, Any] | None = None,
    inherited_evaluation: str | None = None,
    delegation_mode: str | None = None,
) -> dict[str, Any]:
    """Build the ``policy`` payload for ``guardrails.create_session``.

    ``allow_paths`` widens the in-project boundary so that read tools targeting
    the executor-visible working directory, common scratch directories, or any
    configured project source remain on Intaris's fast path. Do not add
    controller-local paths here; remote executors have a different filesystem
    namespace.
    """

    executor_home = executor_home or _resolve_executor_home()
    paths: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str | None) -> None:
        path = _normalize_executor_path(raw_path, executor_home=executor_home)
        if not path:
            return
        pattern = f"{path.rstrip('/')}/*"
        if pattern not in seen:
            paths.append(pattern)
            seen.add(pattern)

    _add("/tmp")
    _add("/private/tmp")
    _add("/var/tmp")
    _add(executor_tmpdir)
    if executor_home:
        _add(executor_home)
        _add(f"{executor_home.rstrip('/')}/.local/share/cognis")
    _add(working_directory)
    for raw_path in project_paths or []:
        _add(raw_path)
    for raw_path in additional_allowed_paths or []:
        _add(raw_path)

    policy: dict[str, Any] = {"allow_paths": paths} if paths else {}
    from cognis.core.intaris_policy import approvals_unattended

    runtime_access = current_runtime_access_context.get()
    task_interaction_mode_override = (
        runtime_access.interaction_mode_override if runtime_access is not None else None
    )
    if approvals_unattended(interaction_mode, agent, task_interaction_mode_override):
        interaction_mode = "none"
    if interaction_mode:
        policy["interaction_mode"] = interaction_mode
        if interaction_mode == "none":
            policy["judge"] = {
                "allowed_decisions": ["approve", "deny"],
                "on_uncertain": "deny",
                "allow_human_escalation": False,
            }
    if session_policy is None and runtime_access is not None:
        session_policy = runtime_access.session_policy
    policy.update(merge_session_policies(session_policy))
    if inherited_evaluation is not None:
        # Intaris inherits the parent's activated allowances. Ambient task
        # clauses are not independent authorization for a delegated child.
        policy.pop("allow_policies", None)
    if isinstance(conversation_data, dict) and "managed_session_policy" in conversation_data:
        # Managed roots are an independent configuration boundary, even when
        # the target and controller have the same agent identity.
        policy.pop("intaris_evaluation", None)
    from cognis.models.intaris_policy import DEFAULT_INTARIS_EVALUATION

    evaluation = (
        inherited_evaluation
        or policy.pop("intaris_evaluation", None)
        or (
            agent.capabilities.intaris_evaluation
            if agent is not None
            else DEFAULT_INTARIS_EVALUATION
        )
    )
    policy.pop("intaris_evaluation", None)
    policy["evaluation_policy_version"] = "legacy" if evaluation == "legacy" else "hybrid_v1"
    if evaluation != "legacy":
        policy["profile"] = evaluation
    maximum = agent.capabilities.maximum_outcome if agent is not None else None
    if (
        isinstance(conversation_data, dict)
        and conversation_data.get("maximum_outcome_override") == "approve"
    ):
        maximum = "approve"
    # Explicit null clears a previously configured ceiling in an existing
    # Intaris session; omission would retain its stale value.
    if agent is not None or maximum is not None:
        policy["maximum_outcome"] = maximum
    if agent is not None and agent.capabilities.minimum_outcome is not None:
        policy["minimum_outcome"] = agent.capabilities.minimum_outcome
    if delegation_mode == "hook":
        # A hook runs its own configured task after the source turn; Intaris
        # must not judge its intention against the source's. Inherited policy
        # restrictions still bind it.
        policy["parent_alignment"] = "independent"
    return policy


def _intaris_session_context(
    working_directory: str | None,
    *,
    project_paths: list[str],
    interaction_mode: str | None = None,
    session_policy: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    executor_home = _resolve_executor_home()
    policy = _intaris_session_policy(
        working_directory,
        project_paths=project_paths,
        executor_home=executor_home,
        executor_tmpdir=getattr(current_executor_environment.get(), "tmpdir", None),
        interaction_mode=interaction_mode,
        session_policy=session_policy,
    )
    source_label = _derive_intaris_source_label(
        working_directory,
        project_paths=project_paths,
        executor_home=executor_home,
    )
    return policy, source_label


def _explicit_profile_for_fork(
    source_session: SessionModel,
    source_conversation: ConversationModel,
    *,
    target_agent_id: str,
) -> str | None:
    """Preserve only an explicit profile owned by the fork target agent."""

    if source_session.agent_id != target_agent_id:
        return None
    if source_session.agent_profile_id:
        return source_session.agent_profile_id
    if source_conversation.agent_id == target_agent_id:
        return source_conversation.agent_profile_id
    return None


class SessionManager:
    """Manage conversation/session metadata and external session correlation."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        providers: Any,
        session_cache: Any,
        event_bus: EventBus | None = None,
        session_lock: Any = None,
    ) -> None:
        self.session_factory = session_factory
        self.providers = providers
        self.session_cache = session_cache
        self.event_bus = event_bus
        self.session_lock = session_lock
        self._lease_store = DatabaseLeaseStore(session_factory)

    async def _evict_session_state(self, session_id: str) -> None:
        await self.session_cache.evict(session_id)
        if self.session_lock is not None:
            self.session_lock.evict(session_id)

    async def _delegated_evaluation(self, parent: SessionModel) -> str:
        """Read the effective parent mode without copying grants or bounds."""
        async with self.session_factory() as db_session:
            parent_agent = await self._require_agent(db_session, parent.agent_id)
        remote = await self.providers.guardrails.get_session(
            parent.intaris_session_id or parent.session_id,
            user_email=parent.user_email,
            agent_id=parent.agent_id,
            agent_owner_email=parent_agent.owner_email,
        )
        policy = remote.policy or {}
        version = policy.get("evaluation_policy_version", "legacy")
        if version == "legacy":
            return "legacy"
        if version == "hybrid_v1" and policy.get("profile") in {
            "strict",
            "balanced",
            "bounded_autonomy",
        }:
            return str(policy["profile"])
        raise ValueError("Parent has an unsupported Intaris evaluation policy")

    async def effective_session_agent(
        self, session: SessionModel, agent: AgentDefinition
    ) -> AgentDefinition:
        """Apply persisted delegate configuration without changing runtime identity."""
        configuration = delegated_configuration(session.delegation_metadata)
        if configuration is not None:
            return configuration.apply(agent)
        # Pre-snapshot delegates reconstruct configuration from their owning
        # parent. New children persist the snapshot before external provisioning.
        if session.parent_session_id and session.delegation_mode in {
            "delegate_sync",
            "delegate_async",
        }:
            async with self.session_factory() as db_session:
                parent_row = await queries.get_session_row(db_session, session.parent_session_id)
                if parent_row is None or parent_row.user_email != session.user_email:
                    raise ValueError("Delegated configuration parent is unavailable")
                parent = _to_session_model(parent_row)
                parent_agent = await self._require_agent(db_session, parent.agent_id)
                conversation = await queries.get_conversation(db_session, parent.conversation_id)
            parent_agent = await self.effective_session_agent(parent, parent_agent)
            return DelegateConfiguration.capture(parent_agent, parent, conversation).apply(agent)
        return agent

    async def set_conversation_yolo(
        self, conversation: ConversationModel, session: SessionModel, *, enabled: bool
    ) -> None:
        """Synchronize the active Intaris policy before persisting a conversation override."""
        async with self.session_factory() as db_session:
            agent = await self._require_agent(db_session, session.agent_id)
            row = await queries.get_conversation(db_session, conversation.conversation_id)
            if row is None or row.active_session_id != session.session_id:
                raise RuntimeError("Active conversation session changed")
            previous_data = dict(row.context_data or {})
            project_paths = await _project_source_paths(db_session, row.project_id)
        if not agent.capabilities.guardrails_enabled:
            raise ValueError("Yolo requires the Intaris guardrails backend")
        intaris_id = session.intaris_session_id or session.session_id
        remote = await self.providers.guardrails.get_session(
            intaris_id,
            user_email=session.user_email,
            agent_id=session.agent_id,
            agent_owner_email=agent.owner_email,
        )
        previous_policy = dict(remote.policy or {})
        updated_data = dict(previous_data)
        if enabled:
            updated_data["maximum_outcome_override"] = "approve"
        else:
            updated_data.pop("maximum_outcome_override", None)

        def policy_for(data: dict[str, Any]) -> dict[str, Any]:
            policy = dict(previous_policy)
            policy.pop("maximum_outcome", None)
            maximum = _intaris_session_policy(
                _resolve_runtime_workdir(),
                project_paths=project_paths,
                agent=agent,
                conversation_data=data,
            ).get("maximum_outcome")
            policy["maximum_outcome"] = maximum
            return policy

        update = self.providers.guardrails.update_session_policy
        await update(
            intaris_id,
            agent_id=session.agent_id,
            user_id=session.user_email,
            agent_owner_email=agent.owner_email,
            details=remote.details,
            policy=policy_for(updated_data),
        )
        try:
            async with self.session_factory() as db_session:
                row = await queries.get_conversation_for_update(
                    db_session, conversation.conversation_id
                )
                if row is None or row.active_session_id != session.session_id:
                    raise RuntimeError("Active conversation session changed")
                current_data = dict(row.context_data or {})
                if enabled:
                    current_data["maximum_outcome_override"] = "approve"
                else:
                    current_data.pop("maximum_outcome_override", None)
                await queries.update_conversation_context_data(
                    db_session, conversation.conversation_id, context_data=current_data
                )
                await db_session.commit()
        except Exception:
            await update(
                intaris_id,
                agent_id=session.agent_id,
                user_id=session.user_email,
                agent_owner_email=agent.owner_email,
                details=remote.details,
                policy=previous_policy,
            )
            raise
        conversation.context.platform_data = current_data

    async def refresh_intaris_session_policy(
        self,
        session: SessionModel,
        *,
        session_policy_override: dict[str, Any] | None = None,
        additional_allowed_paths: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Refresh runtime policy and return it only after provider acknowledgement."""

        workdir = _resolve_runtime_workdir()
        async with self.session_factory() as db_session:
            agent = await self._require_agent(db_session, session.agent_id)
            conversation = await queries.get_conversation(db_session, session.conversation_id)
            project_id = await self._lookup_conversation_project_id(
                db_session, session.conversation_id
            )
            project_paths = await _project_source_paths(db_session, project_id)
        agent = await self.effective_session_agent(session, agent)
        inherited_evaluation = None
        if session.parent_session_id:
            async with self.session_factory() as db_session:
                parent_row = await queries.get_session_row(db_session, session.parent_session_id)
                if parent_row is None or parent_row.user_email != session.user_email:
                    raise ValueError("Delegated policy parent is unavailable")
                parent = _to_session_model(parent_row)
            inherited_evaluation = await self._delegated_evaluation(parent)
        runtime_access = current_runtime_access_context.get()
        session_policy = session_policy_override
        if session_policy is None and runtime_access and runtime_access.session_policy:
            session_policy = runtime_access.session_policy
        new_policy = _intaris_session_policy(
            workdir,
            project_paths=project_paths,
            additional_allowed_paths=additional_allowed_paths,
            interaction_mode=runtime_access.interaction_mode if runtime_access else None,
            session_policy=session_policy,
            agent=agent,
            conversation_data=conversation.context_data if conversation is not None else None,
            inherited_evaluation=inherited_evaluation,
            delegation_mode=session.delegation_mode,
        )
        # Evaluation profiles and outcome bounds are policy even without
        # filesystem access or an interaction-mode override.
        if not new_policy:
            return None
        intaris_session_id = session.intaris_session_id or session.session_id
        if hasattr(self.providers.guardrails, "update_session_policy"):
            from cognis.core.policy_acknowledgements import (
                policy_acknowledgement,
            )

            request: dict[str, Any] = {
                "agent_id": session.agent_id,
                "user_id": session.user_email,
                "details": _intaris_session_details(workdir),
                "policy": new_policy,
                "analytics_enabled": agent.capabilities.analytics_enabled,
                "guardrails_enabled": agent.capabilities.guardrails_enabled,
            }
            try:
                with policy_acknowledgement(intaris_session_id, request) as acknowledgement:
                    if acknowledgement.policy is not None:
                        return acknowledgement.policy
                    acknowledged_policy = await self.providers.guardrails.update_session_policy(
                        intaris_session_id,
                        **request,
                    )
                    result = (
                        acknowledged_policy if isinstance(acknowledged_policy, dict) else new_policy
                    )
                    acknowledgement.acknowledge(result)
                    return result
            except Exception:
                logger.warning(
                    "session: failed to refresh Intaris session policy",
                    extra={"extra_data": {"session_id": session.session_id}},
                    exc_info=True,
                )
                raise
        raise ValueError("Guardrails provider cannot acknowledge session configuration")

    async def create_conversation(
        self,
        *,
        user_email: str,
        agent_id: str,
        context: ConversationContext,
        agent_profile_id: str | None = None,
        agent_profile_mode: ProfileSelectionMode | None = None,
        title: str | None = None,
        title_source: str = "unset",
        conversation_id: str | None = None,
        project_id: str | None = None,
        visibility: str | None = None,
    ) -> ConversationModel:
        """Create a conversation without creating a root session."""

        async with self.session_factory() as db_session:
            try:
                agent = await self._require_agent(db_session, agent_id)
                context_data = {
                    **context.platform_data,
                    SELECTION_KEY: initial_profile_metadata(
                        agent, agent_profile_id, agent_profile_mode
                    ),
                }
                conversation = await queries.create_conversation(
                    db_session,
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_profile_id=agent_profile_id,
                    context_type=context.type,
                    title=title,
                    title_source=title_source,
                    context_ref=context.ref,
                    context_data=context_data,
                    memory_labels=dict(context.memory_labels),
                    conversation_id=conversation_id,
                    project_id=project_id,
                    visibility=visibility,
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        return _to_conversation_model(conversation)

    async def get_or_create_agent_direct_conversation(
        self,
        *,
        user_email: str,
        agent_id: str,
        agent_profile_id: str | None = None,
        agent_profile_explicit: bool = False,
        agent_profile_mode: ProfileSelectionMode | None = None,
    ) -> ConversationModel:
        """Return the sticky web direct chat for a user/agent pair."""

        context_ref = agent_direct_context_ref(user_email, agent_id)
        for attempt in range(2):
            async with self.session_factory() as db_session:
                agent = await self._require_agent(db_session, agent_id)
                direct_title = _agent_direct_title(agent)
                existing = await queries.get_agent_direct_conversation(
                    db_session,
                    user_email,
                    agent_id,
                )
                if existing is not None:
                    if agent_profile_explicit and initial_profile_pending(existing.context_data):
                        existing.context_data = {
                            **(existing.context_data or {}),
                            SELECTION_KEY: initial_profile_metadata(
                                agent, agent_profile_id, "default"
                            ),
                        }
                        await db_session.commit()
                    if existing.context_ref != context_ref:
                        if not await queries.mark_conversation_agent_direct(
                            db_session,
                            existing.conversation_id,
                            user_email=user_email,
                            agent_id=agent_id,
                        ):
                            raise RuntimeError("Failed to mark agent direct conversation")
                        await db_session.commit()
                        existing = await queries.get_agent_direct_conversation(
                            db_session,
                            user_email,
                            agent_id,
                        )
                        if existing is None:
                            raise RuntimeError("Failed to canonicalize agent direct conversation")
                    existing_title = (existing.title or "").strip()
                    if existing_title != direct_title and existing.title_source in {
                        "unset",
                        "agent_direct",
                        "intaris",
                    }:
                        await queries.update_conversation(
                            db_session,
                            existing.conversation_id,
                            title=direct_title,
                            title_source="agent_direct",
                        )
                        await db_session.commit()
                        existing = await queries.get_agent_direct_conversation(
                            db_session,
                            user_email,
                            agent_id,
                        )
                        if existing is None:
                            raise RuntimeError("Failed to reload agent direct conversation")
                    if agent_profile_explicit and existing.agent_profile_id != agent_profile_id:
                        await queries.set_conversation_agent_profile_id(
                            db_session,
                            existing.conversation_id,
                            agent_profile_id,
                        )
                        await db_session.commit()
                        existing = await queries.get_agent_direct_conversation(
                            db_session,
                            user_email,
                            agent_id,
                        )
                        if existing is None:
                            raise RuntimeError("Failed to reload agent direct conversation")
                    return _to_conversation_model(existing)
                try:
                    conversation = await queries.create_conversation(
                        db_session,
                        user_email=user_email,
                        agent_id=agent_id,
                        agent_profile_id=agent_profile_id,
                        context_type="web",
                        title=direct_title,
                        title_source="agent_direct",
                        context_ref=context_ref,
                        context_data={
                            "kind": AGENT_DIRECT_KIND,
                            SELECTION_KEY: initial_profile_metadata(
                                agent, agent_profile_id, agent_profile_mode
                            ),
                        },
                        memory_labels={},
                    )
                    await db_session.commit()
                    return _to_conversation_model(conversation)
                except Exception:
                    await db_session.rollback()
                    if attempt == 0:
                        continue
                    raise
        async with self.session_factory() as db_session:
            existing = await queries.get_agent_direct_conversation(
                db_session,
                user_email,
                agent_id,
            )
            if existing is not None:
                return _to_conversation_model(existing)
        raise RuntimeError("Failed to create or load agent direct conversation")

    async def create_root_session(
        self,
        *,
        conversation_id: str,
        user_email: str,
        agent_id: str,
        intention: str,
        agent_profile_id: str | None = None,
        session_id: str | None = None,
        previous_session_id: str | None = None,
    ) -> SessionModel:
        """Create a root session and corresponding Intaris session."""

        normalized_intention = _normalize_intention(intention)

        logger.info(
            "session: creating root session",
            extra={
                "extra_data": {
                    "conversation_id": conversation_id,
                    "agent_id": agent_id,
                    "user_email": user_email,
                }
            },
        )
        async with self.session_factory() as db_session:
            try:
                agent = await self._require_agent(db_session, agent_id)
                session_row = await queries.create_session(
                    db_session,
                    conversation_id=conversation_id,
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_profile_id=agent_profile_id,
                    session_id=session_id,
                    previous_session_id=previous_session_id,
                )
                project_id = await self._lookup_conversation_project_id(db_session, conversation_id)
                project_paths = await _project_source_paths(db_session, project_id)
                conversation = await queries.get_conversation(db_session, conversation_id)
                workdir = _resolve_runtime_workdir()
                runtime_access = current_runtime_access_context.get()
                with scoped_runtime_context(
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_owner_email=agent.owner_email,
                ):
                    await self.providers.guardrails.create_session(
                        session_id=session_row.session_id,
                        intention=normalized_intention,
                        agent_id=agent_id,
                        user_id=user_email,
                        analytics_enabled=agent.capabilities.analytics_enabled,
                        guardrails_enabled=agent.capabilities.guardrails_enabled,
                        details=_intaris_session_details(workdir),
                        policy=_intaris_session_policy(
                            workdir,
                            project_paths=project_paths,
                            session_policy=(
                                runtime_access.session_policy if runtime_access else None
                            ),
                            agent=agent,
                            conversation_data=conversation.context_data
                            if conversation is not None
                            else None,
                        ),
                    )
                await queries.set_session_intaris_session_id(
                    db_session, session_row.session_id, session_row.session_id
                )
                await queries.update_conversation_active_session(
                    db_session, conversation_id, session_row.session_id
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        session_row.intaris_session_id = session_row.session_id
        logger.info(
            "session: root session created",
            extra={
                "extra_data": {
                    "session_id": session_row.session_id,
                    "conversation_id": conversation_id,
                    "agent_id": agent_id,
                }
            },
        )
        return _to_session_model(session_row)

    async def ensure_root_session(
        self,
        *,
        conversation_id: str,
        user_email: str,
        agent_id: str,
        intention: str,
    ) -> SessionModel:
        """Create exactly one active root session for a conversation."""

        normalized_intention = _normalize_intention(intention)
        async with self.session_factory() as db_session:
            from cognis.core.app_contact_access import app_contact_binding_id

            conversation_row = await queries.get_conversation(db_session, conversation_id)
            if conversation_row is not None and app_contact_binding_id(conversation_row):
                raise ValueError("App contact projections cannot own agent execution sessions")
            session_row = None
            try:
                agent = await self._require_agent(db_session, agent_id)
                session_row = await queries.create_session(
                    db_session,
                    conversation_id=conversation_id,
                    user_email=user_email,
                    agent_id=agent_id,
                )
                project_id = await self._lookup_conversation_project_id(db_session, conversation_id)
                project_paths = await _project_source_paths(db_session, project_id)
                conversation = await queries.get_conversation(db_session, conversation_id)
                workdir = _resolve_runtime_workdir()
                runtime_access = current_runtime_access_context.get()
                session_policy = runtime_access.session_policy if runtime_access else None
                source_label = _derive_intaris_source_label(
                    workdir,
                    project_paths=project_paths,
                )
                with scoped_runtime_context(
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_owner_email=agent.owner_email,
                ):
                    await self.providers.guardrails.create_session(
                        session_id=session_row.session_id,
                        intention=normalized_intention,
                        agent_id=agent_id,
                        user_id=user_email,
                        analytics_enabled=agent.capabilities.analytics_enabled,
                        guardrails_enabled=agent.capabilities.guardrails_enabled,
                        details=_intaris_session_details(workdir, source=source_label),
                        policy=_intaris_session_policy(
                            workdir,
                            project_paths=project_paths,
                            session_policy=session_policy,
                            agent=agent,
                            conversation_data=conversation.context_data
                            if conversation is not None
                            else None,
                        ),
                    )
                await queries.set_session_intaris_session_id(
                    db_session, session_row.session_id, session_row.session_id
                )
                claimed = await queries.update_conversation_active_session_if_unset(
                    db_session, conversation_id, session_row.session_id
                )
                if not claimed:
                    winner = await queries.get_conversation(db_session, conversation_id)
                    if winner is not None:
                        # A losing UPDATE can still synchronize the cached pointer.
                        await db_session.refresh(winner, ["active_session_id"])
                    active_session_id = winner.active_session_id if winner is not None else None
                    await db_session.delete(session_row)
                    await db_session.commit()
                    if active_session_id is None:
                        raise RuntimeError("Lost root-session bootstrap race without winner")
                    winner_row = await queries.get_session_row(db_session, active_session_id)
                    if winner_row is None:
                        raise RuntimeError("Active root session missing after bootstrap race")
                    return _to_session_model(winner_row)
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        if session_row is None:
            raise RuntimeError("Root session bootstrap failed")
        session_row.intaris_session_id = session_row.session_id
        return _to_session_model(session_row)

    async def create_conversation_with_root_session(
        self,
        *,
        user_email: str,
        agent_id: str,
        context: ConversationContext,
        agent_profile_id: str | None = None,
        agent_profile_mode: ProfileSelectionMode | None = "default",
        title: str | None = None,
        title_source: str = "unset",
        intention: str | None = None,
        initial_active_executor_id: str | None = None,
        initial_active_executor_assigned_at: datetime | None = None,
        initial_active_executor_expires_at: datetime | None = None,
        initial_active_executor_source: str | None = None,
        initial_active_executor_generation: int = 0,
        project_id: str | None = None,
        admission_guard: Any | None = None,
        conversation_id: str | None = None,
        lineage: ConversationLineage | None = None,
        activity_scope_id: str | None = None,
    ) -> tuple[ConversationModel, SessionModel]:
        """Create a conversation and root session atomically.

        Stage 36: when ``initial_active_executor_id`` is provided, it is
        copied into the new conversation's ``active_executor_id`` so the
        conversation starts already pinned. Used by the workflow engine to
        propagate the task-level pin into each step conversation.
        """

        async with self.session_factory() as db_session:
            try:
                if admission_guard is not None and not await admission_guard(db_session):
                    raise PermissionError("Conversation admission ownership changed")
                agent = await self._require_agent(db_session, agent_id)
                create_conversation = (
                    queries.create_lineage_conversation
                    if lineage is not None
                    else queries.create_conversation
                )
                lineage_kwargs: dict[str, Any] = {"lineage": lineage} if lineage is not None else {}
                conversation = await create_conversation(
                    db_session,
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_profile_id=agent_profile_id,
                    context_type=context.type,
                    title=title,
                    title_source=title_source,
                    context_ref=context.ref,
                    context_data={
                        **context.platform_data,
                        SELECTION_KEY: initial_profile_metadata(
                            agent, agent_profile_id, agent_profile_mode
                        ),
                    },
                    memory_labels=dict(context.memory_labels),
                    project_id=project_id,
                    conversation_id=conversation_id,
                    **lineage_kwargs,
                )
                # Stage 36: seed the conversation's active_executor_id from
                # the task-level pin (if provided). The runtime factory
                # treats the conversation pin as authoritative, so this
                # carries the agent's prior choice into the new step.
                if initial_active_executor_id:
                    conversation.active_executor_id = initial_active_executor_id
                    conversation.active_executor_assigned_at = initial_active_executor_assigned_at
                    conversation.active_executor_expires_at = initial_active_executor_expires_at
                    conversation.active_executor_source = initial_active_executor_source
                    conversation.active_executor_generation = initial_active_executor_generation
                session_row = await queries.create_session(
                    db_session,
                    conversation_id=conversation.conversation_id,
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_profile_id=agent_profile_id,
                    source_session_id=lineage.source_session_id if lineage else None,
                    activity_scope_id=activity_scope_id,
                )
                resolved_intention = _normalize_intention(
                    intention or self._build_root_intention(agent, title)
                )
                conversation_project_id = getattr(conversation, "project_id", None)
                project_paths = await _project_source_paths(db_session, conversation_project_id)
                workdir = _resolve_runtime_workdir()
                runtime_access = current_runtime_access_context.get()
                session_policy = runtime_access.session_policy if runtime_access else None
                source_label = _derive_intaris_source_label(
                    workdir,
                    project_paths=project_paths,
                )
                with scoped_runtime_context(
                    user_email=user_email,
                    agent_id=agent_id,
                    agent_owner_email=agent.owner_email,
                ):
                    await self.providers.guardrails.create_session(
                        session_id=session_row.session_id,
                        intention=resolved_intention,
                        agent_id=agent_id,
                        user_id=user_email,
                        analytics_enabled=agent.capabilities.analytics_enabled,
                        guardrails_enabled=agent.capabilities.guardrails_enabled,
                        details=_intaris_session_details(workdir, source=source_label),
                        policy=_intaris_session_policy(
                            workdir,
                            project_paths=project_paths,
                            session_policy=session_policy,
                            agent=agent,
                            conversation_data=conversation.context_data,
                        ),
                    )
                await queries.set_session_intaris_session_id(
                    db_session, session_row.session_id, session_row.session_id
                )
                await queries.update_conversation_active_session(
                    db_session, conversation.conversation_id, session_row.session_id
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        conversation.active_session_id = session_row.session_id
        session_row.intaris_session_id = session_row.session_id
        return _to_conversation_model(conversation), _to_session_model(session_row)

    async def fork_into_new_conversation(
        self,
        *,
        source_session: SessionModel,
        source_conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str,
        title: str | None = None,
        intention: str | None = None,
        context: ConversationContext | None = None,
        extra_prefix_entries: list[ImmutablePrefixEntry] | None = None,
        extra_history_events: list[SessionEvent] | None = None,
        snapshot_extras: dict[str, Any] | None = None,
        max_source_seq: int | None = None,
        event_filter: Any | None = None,
        admission_guard: Any | None = None,
        lineage: ConversationLineage | None = None,
        conversation_id: str | None = None,
    ) -> tuple[ConversationModel, SessionModel, bool]:
        """Fork a source session into a new web conversation."""

        fork_context = context or ConversationContext(
            type="web",
            ref=None,
            platform_data={
                "forked_from": "conversation",
                "forked_from_conversation_id": source_conversation.conversation_id,
                "forked_from_session_id": source_session.session_id,
            },
            memory_labels=dict(source_conversation.context.memory_labels),
        )
        fork_title = title or (
            f"Fork: {source_conversation.title}" if source_conversation.title else "Forked chat"
        )
        explicit_profile_id = _explicit_profile_for_fork(
            source_session,
            source_conversation,
            target_agent_id=agent.agent_id,
        )
        canonical_lineage = lineage or ConversationLineage(
            kind="conversation",
            source_conversation_id=source_conversation.conversation_id,
            source_session_id=source_session.session_id,
        )
        if (
            canonical_lineage.source_conversation_id != source_conversation.conversation_id
            or canonical_lineage.source_session_id != source_session.session_id
        ):
            raise ValueError("Lineage source does not match the fork source")
        conversation, session = await self.create_conversation_with_root_session(
            user_email=user_email,
            conversation_id=conversation_id,
            agent_id=agent.agent_id,
            agent_profile_id=explicit_profile_id,
            context=fork_context,
            title=fork_title,
            title_source="manual",
            intention=intention or source_session.result_summary or fork_title,
            admission_guard=admission_guard,
            lineage=canonical_lineage,
            # A fork inherits conversational context, not source activity.
            # The new root session becomes the new activity scope.
            activity_scope_id=None,
        )
        copied = await fork_session_events(
            providers=self.providers,
            session_cache=self.session_cache,
            session_factory=self.session_factory,
            source_cognis_session_id=source_session.session_id,
            source_intaris_session_id=source_session.intaris_session_id
            or source_session.session_id,
            target_session=session,
            source_label="conversation_fork",
            snapshot_source="fork",
            snapshot_extras={
                "forked_from_conversation_id": source_conversation.conversation_id,
                "forked_from_session_id": source_session.session_id,
                **(snapshot_extras or {}),
            },
            extra_prefix_entries=extra_prefix_entries,
            extra_history_events=extra_history_events,
            max_source_seq=max_source_seq,
            event_filter=(
                _fork_context_event
                if event_filter is None
                else lambda event: _fork_context_event(event) and event_filter(event)
            ),
        )
        return conversation, session, copied

    async def fork_active_turn_checkpoint_into_new_conversation(
        self,
        *,
        source_session: SessionModel,
        source_conversation: ConversationModel,
        agent: AgentDefinition,
        user_email: str,
        active_turn_id: str | None,
        title: str | None = None,
        intention: str | None = None,
        context: ConversationContext | None = None,
        snapshot_extras: dict[str, Any] | None = None,
    ) -> tuple[ConversationModel, SessionModel, bool]:
        """Fork a session while a turn is active, excluding that in-flight turn."""

        if not active_turn_id:
            raise ValueError("active_turn_id is required for active-turn checkpoint fork")

        events = await self._read_history_events(source_session)
        active_turn_event_seqs = [
            event.seq for event in events if event.data.get("turn_id") == active_turn_id
        ]
        max_source_seq = min(active_turn_event_seqs) - 1 if active_turn_event_seqs else None

        def is_completed_checkpoint_event(event: CachedEvent) -> bool:
            return event.data.get("turn_id") != active_turn_id

        return await self.fork_into_new_conversation(
            source_session=source_session,
            source_conversation=source_conversation,
            agent=agent,
            user_email=user_email,
            title=title,
            intention=intention,
            context=context,
            snapshot_extras={
                "checkpoint": "last_completed_turn",
                "excluded_active_turn_id": active_turn_id,
                **(snapshot_extras or {}),
            },
            max_source_seq=max_source_seq,
            event_filter=is_completed_checkpoint_event,
        )

    async def undo_last_turn(
        self,
        *,
        conversation: ConversationModel,
        current_session: SessionModel,
        is_slash_command_message: Any,
        intention: str | None = None,
    ) -> HistoryRebaseResult | None:
        """Create a same-conversation root session that excludes the last user turn."""

        events = await self._read_history_events(current_session)
        undo_event = self._find_last_real_user_event(events, is_slash_command_message)
        if undo_event is None:
            return None

        cutoff_seq, cutoff_turn_id = self._undo_cutoff(events, undo_event)
        retained_events = [
            event
            for event in events
            if event.type not in PREFIX_EVENT_TYPES and event.seq < cutoff_seq
        ]
        retained_max_seq = max((event.seq for event in retained_events), default=0)

        new_session = await self._create_history_rebase_session(
            current_session=current_session,
            intention=intention or current_session.result_summary or "Undo conversation history",
        )
        copied = await fork_session_events(
            providers=self.providers,
            session_cache=self.session_cache,
            session_factory=self.session_factory,
            source_cognis_session_id=current_session.session_id,
            source_intaris_session_id=current_session.intaris_session_id
            or current_session.session_id,
            target_session=new_session,
            source_label="history_undo",
            snapshot_source="undo",
            snapshot_extras={
                "operation": "undo",
                "undo_of_session_id": current_session.session_id,
                "undo_cutoff_seq": cutoff_seq,
                "undo_cutoff_turn_id": cutoff_turn_id,
            },
            max_source_seq=retained_max_seq,
            event_filter=lambda event: (
                event.type not in PREFIX_EVENT_TYPES and event.seq < cutoff_seq
            ),
            record_source="cognis:undo",
        )
        if retained_events and not copied:
            raise RuntimeError("Could not copy retained history into undo session")

        metadata = {
            "operation": "undo",
            "redo_session_id": current_session.session_id,
            "undo_session_id": new_session.session_id,
            "undo_of_session_id": current_session.session_id,
            "undo_cutoff_seq": cutoff_seq,
            "undo_cutoff_turn_id": cutoff_turn_id,
            "created_at": datetime.now(UTC).isoformat(),
        }
        async with self.session_factory() as db_session:
            try:
                locked_conversation = await queries.get_conversation_for_update(
                    db_session, conversation.conversation_id
                )
                if (
                    locked_conversation is None
                    or locked_conversation.active_session_id != current_session.session_id
                ):
                    raise RuntimeError("Active session changed during history rebase activation")
                source_row = await queries.get_session_for_update(
                    db_session, current_session.session_id
                )
                target_row = await queries.get_session_for_update(
                    db_session, new_session.session_id
                )
                if source_row is None or target_row is None:
                    raise RuntimeError("Session disappeared during history rebase activation")
                for field in (
                    "agent_profile_id",
                    "model_override",
                    "model_override_provider_id",
                    "reasoning_effort_override",
                    "fast_mode_override",
                    "runtime_override_revision",
                ):
                    setattr(target_row, field, getattr(source_row, field))
                new_session = _to_session_model(target_row)
                await queries.update_conversation_active_session(
                    db_session, conversation.conversation_id, new_session.session_id
                )
                await queries.set_conversation_history_rebase_metadata(
                    db_session, conversation.conversation_id, metadata
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        return HistoryRebaseResult(
            operation="undo",
            session=new_session,
            previous_session=current_session,
            undo_available=bool(retained_events),
            redo_available=True,
            message="Undid last turn.",
        )

    async def redo_last_undo(
        self,
        *,
        conversation: ConversationModel,
        current_session: SessionModel,
    ) -> HistoryRebaseResult | None:
        """Restore the saved redo session when the undo branch has not diverged."""

        metadata = dict((conversation.context.platform_data or {}).get("history_rebase") or {})
        redo_session_id = metadata.get("redo_session_id")
        undo_session_id = metadata.get("undo_session_id")
        if not isinstance(redo_session_id, str) or undo_session_id != current_session.session_id:
            await self.clear_history_redo_metadata(conversation.conversation_id)
            return None

        async with self.session_factory() as db_session:
            try:
                redo_row = await queries.get_session_row(db_session, redo_session_id)
                if (
                    redo_row is None
                    or redo_row.conversation_id != conversation.conversation_id
                    or redo_row.user_email != conversation.user_email
                    or redo_row.status not in _USABLE_REDO_SESSION_STATUSES
                ):
                    await queries.clear_conversation_history_rebase_metadata(
                        db_session, conversation.conversation_id
                    )
                    await db_session.commit()
                    return None
                await queries.update_conversation_active_session(
                    db_session, conversation.conversation_id, redo_session_id
                )
                await queries.clear_conversation_history_rebase_metadata(
                    db_session, conversation.conversation_id
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        return HistoryRebaseResult(
            operation="redo",
            session=_to_session_model(redo_row),
            previous_session=current_session,
            undo_available=True,
            redo_available=False,
            message="Redid last turn.",
        )

    async def clear_history_redo_metadata(self, conversation_id: str) -> None:
        """Best-effort clear of stale redo metadata."""

        async with self.session_factory() as db_session:
            try:
                await queries.clear_conversation_history_rebase_metadata(
                    db_session, conversation_id
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

    async def _create_history_rebase_session(
        self,
        *,
        current_session: SessionModel,
        intention: str,
    ) -> SessionModel:
        # Intaris creation precedes row locks; activation reconciles runtime state again.
        async with self.session_factory() as db_session:
            agent = await self._require_agent(db_session, current_session.agent_id)
            conversation = await queries.get_conversation(
                db_session, current_session.conversation_id
            )
            project_id = await self._lookup_conversation_project_id(
                db_session, current_session.conversation_id
            )
            project_paths = await _project_source_paths(db_session, project_id)
        remote = await self.providers.guardrails.get_session(
            current_session.intaris_session_id or current_session.session_id,
            user_email=current_session.user_email,
            agent_id=current_session.agent_id,
            agent_owner_email=agent.owner_email,
        )
        session_id = f"sess_{uuid.uuid4().hex}"
        workdir = _resolve_runtime_workdir()
        with scoped_runtime_context(
            user_email=current_session.user_email,
            agent_id=current_session.agent_id,
            agent_owner_email=agent.owner_email,
        ):
            await self.providers.guardrails.create_session(
                session_id=session_id,
                intention=_normalize_intention(intention),
                agent_id=current_session.agent_id,
                user_id=current_session.user_email,
                analytics_enabled=remote.analytics_enabled,
                guardrails_enabled=remote.guardrails_enabled,
                details=_intaris_session_details(workdir, source="cognis:undo"),
                policy=_intaris_session_policy(
                    workdir,
                    project_paths=project_paths,
                    agent=agent,
                    conversation_data=conversation.context_data
                    if conversation is not None
                    else None,
                ),
            )
        async with self.session_factory() as db_session:
            try:
                conversation_row = await queries.get_conversation_for_update(
                    db_session, current_session.conversation_id
                )
                if (
                    conversation_row is None
                    or conversation_row.active_session_id != current_session.session_id
                ):
                    raise RuntimeError("Active session changed during history rebase")
                source_row = await queries.get_session_for_update(
                    db_session, current_session.session_id
                )
                if source_row is None:
                    raise RuntimeError("Source session disappeared during history rebase")
                source = _to_session_model(source_row)
                session_row = await queries.create_session(
                    db_session,
                    session_id=session_id,
                    intaris_session_id=session_id,
                    conversation_id=source.conversation_id,
                    user_email=source.user_email,
                    agent_id=source.agent_id,
                    agent_profile_id=source.agent_profile_id,
                    model_override=source.model_override,
                    model_override_provider_id=source.model_override_provider_id,
                    reasoning_effort_override=source.reasoning_effort_override,
                    fast_mode_override=source.fast_mode_override,
                    runtime_override_revision=source.runtime_override_revision,
                    previous_session_id=None,
                    mnemory_session_id=None,
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        session_row.intaris_session_id = session_row.session_id
        return _to_session_model(session_row)

    async def _read_history_events(
        self,
        session: SessionModel,
        *,
        after_seq: int = 0,
        limit: int = 0,
        last_n: int | None = None,
    ) -> list[CachedEvent]:
        event_read = await read_complete_history(
            self.providers.guardrails,
            session.intaris_session_id or session.session_id,
            after_seq=after_seq,
        )
        fetched_events: list[CachedEvent] = []
        for raw_event in sorted(event_read.events, key=lambda event: int(event.get("seq", 0) or 0)):
            fetched_events.append(
                CachedEvent(
                    seq=int(raw_event.get("seq", 0) or 0),
                    type=str(raw_event.get("type") or ""),
                    data=dict(raw_event.get("data") or {}),
                    source=raw_event.get("source"),
                    ts=raw_event.get("ts"),
                )
            )
        if last_n is not None:
            return fetched_events[-last_n:]
        return fetched_events[:limit] if limit else fetched_events

    @staticmethod
    def _find_last_real_user_event(
        events: list[CachedEvent],
        is_slash_command_message: Any,
    ) -> CachedEvent | None:
        for event in reversed(events):
            if event.type != "user_message":
                continue
            content = event.data.get("content")
            if isinstance(content, str) and is_slash_command_message(content):
                continue
            return event
        return None

    @staticmethod
    def _undo_cutoff(events: list[CachedEvent], undo_event: CachedEvent) -> tuple[int, str | None]:
        raw_turn_id = undo_event.data.get("turn_id")
        turn_id = raw_turn_id if isinstance(raw_turn_id, str) and raw_turn_id else None
        if turn_id:
            turn_event_seqs = [
                event.seq for event in events if event.data.get("turn_id") == turn_id
            ]
            if turn_event_seqs:
                return min(turn_event_seqs), turn_id
        return undo_event.seq, turn_id

    async def create_child_session(
        self,
        parent_session: SessionModel,
        *,
        mode: str,
        task_description: str,
        agent_id: str,
        effective_agent_id: str,
        agent_profile_id: str | None = None,
        expected_output: str | None = None,
        constraints: dict[str, Any] | None = None,
        delegation_metadata: dict[str, Any] | None = None,
        intention: str | None = None,
        workspace_root: str | None = None,
        working_directory: str | None = None,
        session_id: str | None = None,
        creation_participant: SessionCreationParticipant | None = None,
        parent_agent: AgentDefinition | None = None,
        model_override: str | None = None,
        model_override_provider_id: str | None = None,
        reasoning_effort_override: str | None = None,
        fast_mode_override: bool | None = None,
    ) -> SessionModel:
        """Create a delegated child session and corresponding Intaris session.

        The runtime overrides seed a new child's own inference selection, for
        example a forked child's pinned source target; a resumed reservation
        keeps the selection it was created with.
        """

        inherited_evaluation = None
        if parent_session:
            # Built-in specialists are execution roles, not separately configured
            # policy owners. Read the parent's effective mode before opening
            # the child-creation transaction. Access grants remain separate;
            # Intaris still composes and enforces the parent's current bounds.
            inherited_evaluation = await self._delegated_evaluation(parent_session)

        async with self.session_factory() as db_session:
            configuration_agent = parent_agent or await self._require_agent(
                db_session, parent_session.agent_id
            )
            parent_conversation = await queries.get_conversation(
                db_session, parent_session.conversation_id
            )
        configuration_agent = await self.effective_session_agent(
            parent_session, configuration_agent
        )
        configuration = DelegateConfiguration.capture(
            configuration_agent, parent_session, parent_conversation
        )
        delegation_metadata = dict(delegation_metadata or {})
        delegation_metadata[DELEGATE_CONFIGURATION_KEY] = configuration.model_dump(mode="json")

        async with self.session_factory() as db_session:
            try:
                child_agent = await self._require_agent(db_session, agent_id)
                from cognis.core.task_execution import assert_task_execution_fence

                # Use the recovery/finalization lock order: task, then child.
                # Release the transaction before provisioning in Intaris.
                await assert_task_execution_fence(db_session)
                if delegation_metadata.get("task_call"):
                    import hashlib
                    import json

                    delegation_metadata["task_child_agent_fingerprint"] = hashlib.sha256(
                        json.dumps(child_agent.model_dump(mode="json"), sort_keys=True).encode()
                    ).hexdigest()
                child_agent = configuration.apply(child_agent)
                conversation = await queries.get_conversation(
                    db_session, parent_session.conversation_id
                )
                session_row = (
                    await queries.get_session_row(db_session, session_id) if session_id else None
                )
                created = session_row is None
                if session_row is not None:
                    # Execution adds runtime observations and may switch profiles.
                    # Neither changes the provisioned child's reservation identity.
                    reservation_metadata = dict(session_row.delegation_metadata or {})
                    reservation_metadata.pop("execution_runtime", None)
                    reservation_metadata.pop("task_runtime_fingerprint", None)
                    reservation_metadata.pop("task_execution_turn_id", None)
                    reservation_metadata.pop("task_continuation", None)
                    stored_configuration = reservation_metadata.pop(
                        DELEGATE_CONFIGURATION_KEY, None
                    )
                    expected_metadata = dict(delegation_metadata)
                    expected_metadata.pop(DELEGATE_CONFIGURATION_KEY, None)
                    if (
                        session_row.conversation_id != parent_session.conversation_id
                        or session_row.parent_session_id != parent_session.session_id
                        or session_row.user_email != parent_session.user_email
                        or session_row.agent_id != agent_id
                        or (
                            not session_row.intaris_session_id
                            and session_row.agent_profile_id != agent_profile_id
                        )
                        or session_row.delegation_mode != mode
                        or reservation_metadata != expected_metadata
                    ):
                        raise ValueError("Child reservation identity mismatch")
                    if stored_configuration is not None:
                        configuration = DelegateConfiguration.model_validate(stored_configuration)
                        child_agent = configuration.apply(child_agent)
                        delegation_metadata[DELEGATE_CONFIGURATION_KEY] = stored_configuration
                    else:
                        session_row.delegation_metadata = delegation_metadata
                    if session_row.intaris_session_id:
                        if creation_participant is not None:
                            await creation_participant(db_session, session_row, False)
                        await db_session.commit()
                        return _to_session_model(session_row)
                else:
                    session_row = await queries.create_session(
                        db_session,
                        conversation_id=parent_session.conversation_id,
                        user_email=parent_session.user_email,
                        agent_id=agent_id,
                        agent_profile_id=agent_profile_id,
                        model_override=model_override,
                        model_override_provider_id=model_override_provider_id,
                        reasoning_effort_override=reasoning_effort_override,
                        fast_mode_override=fast_mode_override,
                        parent_session_id=parent_session.session_id,
                        activity_scope_id=parent_session.activity_scope_id,
                        delegation_mode=mode,
                        delegation_task=task_description,
                        delegation_metadata=delegation_metadata,
                        session_id=session_id,
                    )
                import json

                from cognis.core.artifact_sharing import grant_referenced_inputs

                await grant_referenced_inputs(
                    db_session,
                    owner_email=parent_session.user_email,
                    source_agent_id=parent_session.agent_id,
                    source_session_id=parent_session.session_id,
                    source_conversation_id=parent_session.conversation_id,
                    target_session_id=session_row.session_id,
                    text="\n".join(
                        (
                            task_description,
                            expected_output or "",
                            json.dumps(constraints or {}),
                            json.dumps(delegation_metadata or {}),
                        )
                    ),
                )
                resolved_intention = _normalize_intention(
                    intention or self._build_child_intention(child_agent, task_description)
                )
                project_id = await self._lookup_conversation_project_id(
                    db_session, parent_session.conversation_id
                )
                project_paths = await _project_source_paths(db_session, project_id)
                workdir = working_directory or workspace_root
                child_details = _intaris_session_details(
                    workdir,
                    extra={
                        "delegated_by_agent": parent_session.agent_id,
                        "effective_agent_id": effective_agent_id,
                        "agent_profile_id": agent_profile_id,
                        "task_description": task_description,
                        "expected_output": expected_output,
                        "constraints": constraints or {},
                        "delegation_metadata": delegation_metadata or {},
                    },
                )
                child_policy = _intaris_session_policy(
                    workdir,
                    project_paths=project_paths,
                    agent=child_agent,
                    inherited_evaluation=inherited_evaluation,
                    delegation_mode=mode,
                    conversation_data=conversation.context_data
                    if conversation is not None
                    else None,
                )
                if creation_participant is not None:
                    await creation_participant(db_session, session_row, created)
                reserved = _to_session_model(session_row)
                child_agent_owner = child_agent.owner_email
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        # Commit the reservation and explicit authority before external provisioning.
        try:
            with scoped_runtime_context(
                user_email=parent_session.user_email,
                agent_id=parent_session.agent_id,
                agent_owner_email=child_agent_owner,
            ):
                await self.providers.guardrails.create_session(
                    session_id=reserved.session_id,
                    intention=resolved_intention,
                    agent_id=agent_id,
                    user_id=parent_session.user_email,
                    parent_session_id=parent_session.intaris_session_id
                    or parent_session.session_id,
                    details=child_details,
                    policy=child_policy,
                    analytics_enabled=child_agent.capabilities.analytics_enabled,
                    guardrails_enabled=child_agent.capabilities.guardrails_enabled,
                )
        except BaseException:
            # Caller-reserved IDs retain their existing reconciliation path.
            if created and session_id is None:
                with contextlib.suppress(Exception):
                    await self.mark_failed(
                        reserved.session_id, result_summary="Child provisioning failed"
                    )
            raise
        async with self.session_factory() as db_session:
            await queries.set_session_intaris_session_id(
                db_session, reserved.session_id, reserved.session_id
            )
            await db_session.commit()
        return reserved.model_copy(update={"intaris_session_id": reserved.session_id})

    async def attach_mnemory_session(self, session_id: str, mnemory_session_id: str) -> bool:
        """Persist the first Mnemory session ID for a Cognis session."""

        if not mnemory_session_id.strip():
            return False
        async with self.session_factory() as db_session:
            try:
                updated = await queries.set_session_mnemory_session_id(
                    db_session, session_id, mnemory_session_id
                )
                await db_session.commit()
                return updated
            except Exception:
                await db_session.rollback()
                raise

    async def _sync_intaris_status(
        self,
        session_id: str,
        cognis_status: str,
        *,
        user_email: str | None = None,
        completion_reason: str | None = None,
        result_summary: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Best-effort sync of session status to Intaris.

        This is the ONLY place that calls the Intaris status-update
        provider method.  Failures are logged at warning level and
        never raised — Intaris unavailability must not block Cognis
        session transitions.
        """

        intaris_status, status_reason = _map_cognis_to_intaris_status(
            cognis_status,
            completion_reason=completion_reason,
            result_summary=result_summary,
            reason=reason,
        )

        resolved_user_email = user_email
        target_session_id = session_id
        agent_id: str | None = None
        agent_owner_email: str | None = None
        try:
            async with self.session_factory() as db_session:
                session_row = await queries.get_session_row(db_session, session_id)
                if session_row is not None:
                    resolved_user_email = session_row.user_email
                    target_session_id = session_row.intaris_session_id or session_row.session_id
                    agent_id = session_row.agent_id
                    agent_row = await queries.get_agent(db_session, agent_id)
                    system_agent = SYSTEM_AGENTS.get(agent_id)
                    agent_owner_email = (
                        agent_row.owner_email
                        if agent_row is not None
                        else system_agent.owner_email
                        if system_agent is not None
                        else None
                    )
            if resolved_user_email is None or agent_id is None or agent_owner_email is None:
                raise RuntimeError("Session identity is unavailable for Intaris status sync")
            with scoped_runtime_context(
                user_email=resolved_user_email,
                agent_id=agent_id,
                agent_owner_email=agent_owner_email,
            ):
                await self.providers.guardrails.update_session_status(
                    target_session_id,
                    intaris_status,
                    status_reason,
                    user_email=resolved_user_email,
                )
        except Exception:
            logger.warning(
                "session: failed to sync status to Intaris",
                extra={
                    "extra_data": {
                        "session_id": session_id,
                        "target_session_id": target_session_id,
                        "uses_intaris_session_id": target_session_id != session_id,
                        "cognis_status": cognis_status,
                        "intaris_status": intaris_status,
                        "has_user_email": bool(resolved_user_email),
                        "user_email_hash": _hash_log_value(resolved_user_email),
                    }
                },
                exc_info=True,
            )

    async def mark_idle(self, session_id: str) -> bool:
        """Mark a session idle and evict any warm cache entry."""

        async with self.session_factory() as db_session:
            try:
                updated = await queries.set_session_idle(db_session, session_id)
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        await self._evict_session_state(session_id)
        if updated:
            await self._sync_intaris_status(session_id, "idle")
        return updated

    async def mark_active(self, session_id: str) -> bool:
        """Mark a session active again when a new turn starts."""

        async with self.session_factory() as db_session:
            try:
                updated = await queries.set_session_active(db_session, session_id)
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        if updated:
            await self._sync_intaris_status(session_id, "active")
        return updated

    async def resolve_reserved_child_continuation(self, original: SessionModel) -> SessionModel:
        """Follow only a single, scope-preserving physical child rotation chain."""
        from sqlalchemy import select

        from cognis.core.task_recovery_errors import TaskRecoveryBlocked
        from cognis.store.models import Session as SessionRow

        current = original
        seen = {original.session_id}
        async with self.session_factory() as db:
            for _ in range(128):
                successors = list(
                    (
                        await db.execute(
                            select(SessionRow)
                            .where(SessionRow.previous_session_id == current.session_id)
                            .limit(2)
                        )
                    ).scalars()
                )
                if not successors:
                    return current
                if len(successors) != 1:
                    raise TaskRecoveryBlocked("Delegated child continuation is ambiguous.")
                successor = _to_session_model(successors[0])
                if (
                    successor.session_id in seen
                    or successor.user_email != original.user_email
                    or successor.agent_id != original.agent_id
                    or successor.parent_session_id != original.parent_session_id
                    or successor.conversation_id != original.conversation_id
                    or successor.delegation_metadata.get("task_call")
                    != original.delegation_metadata.get("task_call")
                    or successor.delegation_metadata.get("delegate_configuration")
                    != original.delegation_metadata.get("delegate_configuration")
                ):
                    raise TaskRecoveryBlocked("Delegated child continuation scope does not match.")
                current = successor
                seen.add(current.session_id)
        raise TaskRecoveryBlocked("Delegated child continuation chain exceeds recovery bounds.")

    async def mark_completed(
        self,
        session_id: str,
        result_summary: str | None = None,
        result_content: str | None = None,
        completion_reason: str | None = None,
    ) -> bool:
        """Mark a session completed and evict cache state."""

        async with self.session_factory() as db_session:
            try:
                from cognis.core.task_execution import assert_task_execution_fence

                await assert_task_execution_fence(db_session)
                updated = await queries.set_session_status(
                    db_session,
                    session_id,
                    SessionStatus.COMPLETED,
                    completed_at=datetime.now(UTC),
                    result_summary=result_summary,
                    result_content=result_content,
                    completion_reason=completion_reason,
                    allowed_from={"active", "idle", "suspended"},
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        await self._evict_session_state(session_id)
        if updated:
            await self._sync_intaris_status(
                session_id,
                "completed",
                completion_reason=completion_reason,
                result_summary=result_summary,
            )
        return updated

    async def mark_failed(
        self,
        session_id: str,
        result_summary: str | None = None,
        result_content: str | None = None,
    ) -> bool:
        """Mark a session failed and evict cache state."""

        async with self.session_factory() as db_session:
            try:
                from cognis.core.task_execution import assert_task_execution_fence

                await assert_task_execution_fence(db_session)
                updated = await queries.set_session_status(
                    db_session,
                    session_id,
                    SessionStatus.FAILED,
                    completed_at=datetime.now(UTC),
                    result_summary=result_summary,
                    result_content=result_content,
                    allowed_from={"active", "idle", "suspended"},
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        await self._evict_session_state(session_id)
        if updated:
            await self._sync_intaris_status(session_id, "failed")
        return updated

    async def mark_cancelled(self, session_id: str, result_summary: str | None = None) -> bool:
        """Mark a session cancelled and evict cache state."""

        async with self.session_factory() as db_session:
            try:
                updated = await queries.set_session_status(
                    db_session,
                    session_id,
                    SessionStatus.CANCELLED,
                    completed_at=datetime.now(UTC),
                    result_summary=result_summary,
                    allowed_from={"active", "idle", "suspended"},
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        await self._evict_session_state(session_id)
        if updated:
            await self._sync_intaris_status(session_id, "cancelled")
        return updated

    async def mark_suspended(self, session_id: str, reason: str | None = None) -> bool:
        """Mark a session suspended (e.g., safety concern from Intaris)."""

        async with self.session_factory() as db_session:
            try:
                updated = await queries.set_session_status(
                    db_session,
                    session_id,
                    SessionStatus.SUSPENDED,
                    result_summary=reason,
                    allowed_from={"active", "idle", "suspended"},
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        if updated:
            await self._sync_intaris_status(session_id, "suspended", reason=reason)
        return updated

    async def mark_terminated(self, session_id: str, reason: str | None = None) -> bool:
        """Mark a session terminated (hard-kill by user or system)."""

        async with self.session_factory() as db_session:
            try:
                updated = await queries.set_session_status(
                    db_session,
                    session_id,
                    SessionStatus.TERMINATED,
                    completed_at=datetime.now(UTC),
                    result_summary=reason,
                    allowed_from={"active", "idle", "suspended"},
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise
        await self._evict_session_state(session_id)
        if updated:
            await self._sync_intaris_status(session_id, "terminated", reason=reason)
        return updated

    async def rotate_session(
        self,
        *,
        conversation_id: str,
        current_session: SessionModel,
        intention: str,
        completion_reason: str = "compacted",
        transition: SessionTransition = SessionTransition.COMPACT,
        compaction_summary: str | None = None,
        compaction_summary_event_data: dict[str, Any] | None = None,
        tail_events: list[Any] | None = None,
        fences: Sequence[Lease] = (),
    ) -> SessionModel:
        """Create a successor in the current session lane.

        ``fences`` are leases (direct-turn fence, compaction lease) that must
        still be held by the caller for the rotation to commit. They are
        checked ``FOR UPDATE`` inside the rotation transaction, so a takeover
        between the caller's entry check and the commit surfaces as
        ``SessionRotationConflictError`` instead of a second rotation.

        Root successors advance the conversation's active-session pointer.
        Child successors retain the same parent and delegation identity and
        never change that pointer. The new session starts with
        ``mnemory_session_id=None`` so the first recall creates a fresh
        Mnemory session and reconstructs the full immutable prefix
        (core memories + instructions) from scratch.  This intentionally
        resets Mnemory-side deduplication — the old session's
        ``known_memory_ids`` are stale after compaction anyway.
        """

        logger.info(
            "session: rotating session",
            extra={
                "extra_data": {
                    "conversation_id": conversation_id,
                    "old_session_id": current_session.session_id,
                    "completion_reason": completion_reason,
                    "transition": transition.value,
                    "parent_session_id": current_session.parent_session_id,
                }
            },
        )

        get_prefix_entries = getattr(self.session_cache, "get_prefix_entries", None)
        prefix_entries = (
            get_prefix_entries(current_session.session_id) if callable(get_prefix_entries) else []
        )
        durable_summary_events: list[SessionEvent] = []
        summary_result: Any | None = None

        # Read durable preferences before rotation locks. Failure leaves the old
        # lane intact; explicit false must never be replaced by agent defaults.
        async with self.session_factory() as db_session:
            source_agent = await self._require_agent(db_session, current_session.agent_id)
        source_agent = await self.effective_session_agent(current_session, source_agent)
        remote = await self.providers.guardrails.get_session(
            current_session.intaris_session_id or current_session.session_id,
            user_email=current_session.user_email,
            agent_id=current_session.agent_id,
            agent_owner_email=source_agent.owner_email,
        )
        inherited_evaluation = None
        if current_session.parent_session_id:
            inherited_evaluation = await self._delegated_evaluation(current_session)
        if (
            transition is SessionTransition.COMPACT
            and remote.intention
            and remote.intention.strip()
        ):
            intention = remote.intention

        async with self.session_factory() as db_session:
            try:
                if current_session.parent_session_id is None:
                    conversation = await queries.get_conversation_for_update(
                        db_session, conversation_id
                    )
                    if (
                        conversation is None
                        or conversation.active_session_id != current_session.session_id
                    ):
                        raise SessionRotationConflictError(
                            "Conversation active session changed during root rotation"
                        )
                else:
                    conversation = await queries.get_conversation(db_session, conversation_id)
                source_session = await queries.get_session_for_update(
                    db_session,
                    current_session.session_id,
                )
                if source_session is None or source_session.status in TERMINAL_STATES:
                    raise SessionRotationConflictError(
                        "Cannot rotate a terminal or missing session"
                    )
                authoritative_session = _to_session_model(source_session)

                # 1. Create a successor in the same lane (fresh Mnemory session — the
                #    first recall will create a new Mnemory session and
                #    reconstruct the full immutable prefix from scratch)
                new_session_row = await queries.create_session(
                    db_session,
                    conversation_id=conversation_id,
                    user_email=current_session.user_email,
                    agent_id=current_session.agent_id,
                    agent_profile_id=authoritative_session.agent_profile_id,
                    model_override=(
                        authoritative_session.model_override
                        if transition is SessionTransition.COMPACT
                        else None
                    ),
                    model_override_provider_id=(
                        authoritative_session.model_override_provider_id
                        if transition is SessionTransition.COMPACT
                        else None
                    ),
                    reasoning_effort_override=(
                        authoritative_session.reasoning_effort_override
                        if transition is SessionTransition.COMPACT
                        else None
                    ),
                    fast_mode_override=(
                        authoritative_session.fast_mode_override
                        if transition is SessionTransition.COMPACT
                        else None
                    ),
                    runtime_override_revision=(
                        authoritative_session.runtime_override_revision
                        if transition is SessionTransition.COMPACT
                        else 0
                    ),
                    parent_session_id=current_session.parent_session_id,
                    previous_session_id=current_session.session_id,
                    delegation_mode=current_session.delegation_mode,
                    delegation_task=current_session.delegation_task,
                    delegation_metadata=dict(current_session.delegation_metadata),
                    mnemory_session_id=None,
                    activity_scope_id=(
                        current_session.activity_scope_id
                        if transition is SessionTransition.COMPACT
                        else None
                    ),
                )
                if transition is SessionTransition.COMPACT:
                    await queries.copy_session_todos(
                        db_session,
                        source_session_id=current_session.session_id,
                        target_session_id=new_session_row.session_id,
                    )
                else:
                    await queries.replace_conversation_todos(
                        db_session,
                        conversation_id,
                        [],
                        source_session_id=current_session.session_id,
                    )
                    await queries.replace_session_todos(
                        db_session,
                        new_session_row.session_id,
                        [],
                    )

                # 2. Create Intaris session for the new root
                project_id = await self._lookup_conversation_project_id(db_session, conversation_id)
                project_paths = await _project_source_paths(db_session, project_id)
                workdir = _resolve_runtime_workdir()
                agent = source_agent
                agent_owner_email = agent.owner_email
                with scoped_runtime_context(
                    user_email=current_session.user_email,
                    agent_id=current_session.agent_id,
                    agent_owner_email=agent_owner_email,
                ):
                    await self.providers.guardrails.create_session(
                        session_id=new_session_row.session_id,
                        intention=_normalize_intention(intention),
                        agent_id=current_session.agent_id,
                        user_id=current_session.user_email,
                        analytics_enabled=remote.analytics_enabled,
                        guardrails_enabled=remote.guardrails_enabled,
                        parent_session_id=current_session.parent_session_id,
                        details=_intaris_session_details(workdir),
                        policy=_intaris_session_policy(
                            workdir,
                            project_paths=project_paths,
                            agent=agent,
                            inherited_evaluation=inherited_evaluation,
                            conversation_data=conversation.context_data
                            if conversation is not None
                            else None,
                            delegation_mode=current_session.delegation_mode,
                        ),
                    )

                await queries.set_session_intaris_session_id(
                    db_session, new_session_row.session_id, new_session_row.session_id
                )

                summary_event_data = dict(compaction_summary_event_data or {})
                summary_event_data.update(
                    {
                        "summary": compaction_summary,
                        "session_id": new_session_row.session_id,
                        "source_session_id": current_session.session_id,
                    }
                )
                summary_event_data.setdefault("method", "rotation")
                summary_event_data.setdefault("marker_role", "context_seed")
                summary_event_data.setdefault("timeline_visible", True)
                summary_event_data.setdefault("trigger", completion_reason)
                durable_summary_events = (
                    with_session_events_turn_id(
                        [
                            SessionEvent(
                                type="compaction_summary",
                                data=summary_event_data,
                            )
                        ],
                        None,
                    )
                    if transition is not SessionTransition.RESET and compaction_summary
                    else []
                )

                # 3. Seed the Intaris stream before Cognis points the
                #    conversation at the new session.  A created Intaris session
                #    may not have a readable event stream until at least one
                #    event is appended; activating the Cognis session before
                #    this succeeds makes /fork and history reads fail with
                #    "event stream not found".
                seed_events = with_session_events_turn_id(
                    [
                        SessionEvent(
                            type="lifecycle",
                            data={
                                "event": "session_rotated",
                                "marker_role": "context_seed",
                                "timeline_visible": False,
                                "previous_session_id": current_session.session_id,
                                "completion_reason": completion_reason,
                            },
                        )
                    ],
                    None,
                )
                with scoped_runtime_context(
                    user_email=current_session.user_email,
                    agent_id=current_session.agent_id,
                    agent_owner_email=agent_owner_email,
                ):
                    seed_result = await self.providers.guardrails.record_events(
                        session_id=new_session_row.session_id,
                        events=seed_events,
                        source="cognis",
                        idempotency_key=f"{new_session_row.session_id}:rotation_seed",
                        retry_missing_session=True,
                        user_email=current_session.user_email,
                        agent_id=current_session.agent_id,
                        agent_owner_email=agent_owner_email,
                    )
                if not seed_result.ok:
                    raise RuntimeError("Could not seed rotated Intaris session stream")
                if durable_summary_events:
                    with scoped_runtime_context(
                        user_email=current_session.user_email,
                        agent_id=current_session.agent_id,
                        agent_owner_email=agent_owner_email,
                    ):
                        summary_result = await self.providers.guardrails.record_events(
                            session_id=new_session_row.session_id,
                            events=durable_summary_events,
                            source="cognis",
                            idempotency_key=(
                                f"{new_session_row.session_id}:compaction_summary:rotation"
                            ),
                            retry_missing_session=True,
                            user_email=current_session.user_email,
                            agent_id=current_session.agent_id,
                            agent_owner_email=agent_owner_email,
                        )
                    if not summary_result.ok:
                        raise RuntimeError("Could not seed rotated compaction summary")

                # 4. Mark current session completed.  Do this only after the
                #    replacement session has a durable Intaris stream so the
                #    conversation cannot be left pointing at an unreadable
                #    active session.
                # NOTE: result_summary is metadata only — no LLM-generated content
                # in the Cognis DB. The actual compaction summary lives in Intaris.
                transitioned = await queries.set_session_status(
                    db_session,
                    current_session.session_id,
                    SessionStatus.COMPLETED,
                    completed_at=datetime.now(UTC),
                    result_summary=f"Rotated ({completion_reason})",
                    completion_reason=completion_reason,
                )
                if not transitioned:
                    raise SessionRotationConflictError("Session became terminal during rotation")

                for fence in fences:
                    if not await self._lease_store.is_current_in_session(db_session, fence):
                        raise SessionRotationConflictError(
                            f"Ownership lease {fence.resource_key} lost during rotation"
                        )

                # 5. Only root-lane rotation advances the conversation pointer.
                #    Compare-and-set prevents a stale concurrent rotation from
                #    replacing a newer root.
                if current_session.parent_session_id is None:
                    advanced = await queries.compare_and_set_conversation_active_session(
                        db_session,
                        conversation_id,
                        expected_session_id=current_session.session_id,
                        active_session_id=new_session_row.session_id,
                    )
                    if not advanced:
                        raise SessionRotationConflictError(
                            "Conversation active session changed during root rotation"
                        )

                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        # Evict old session cache
        await self._evict_session_state(current_session.session_id)

        # Sync old session status to Intaris (best-effort)
        await self._sync_intaris_status(
            current_session.session_id,
            "completed",
            user_email=current_session.user_email,
            completion_reason=completion_reason,
        )

        new_session_row.intaris_session_id = new_session_row.session_id
        new_session = _to_session_model(new_session_row)
        try:
            append_recorded_events = getattr(self.session_cache, "append_recorded_events", None)
            if callable(append_recorded_events):
                await append_recorded_events(new_session, seed_events, seed_result)
        except Exception:
            logger.warning(
                "session: failed to cache rotated session seed event",
                extra={"extra_data": {"session_id": new_session.session_id}},
                exc_info=True,
            )
        rotated_prefix: list[ImmutablePrefixEntry] = [
            entry for entry in prefix_entries if entry.source != "compaction_summary"
        ]
        if transition is not SessionTransition.RESET and compaction_summary:
            rotated_prefix.append(
                ImmutablePrefixEntry(
                    role="developer",
                    source="compaction_summary",
                    content=compaction_summary,
                )
            )
        try:
            with scoped_runtime_context(
                user_email=current_session.user_email,
                agent_id=current_session.agent_id,
                agent_owner_email=agent_owner_email,
            ):
                if rotated_prefix:
                    message_events = with_session_events_turn_id(
                        build_prefix_message_events(rotated_prefix),
                        None,
                    )
                    append_result = await self.providers.guardrails.record_events(
                        session_id=new_session.intaris_session_id or new_session.session_id,
                        events=message_events,
                        source="cognis",
                        idempotency_key=f"{new_session.session_id}:immutable_prefix:compaction:messages",
                        retry_missing_session=True,
                        user_email=current_session.user_email,
                        agent_id=current_session.agent_id,
                        agent_owner_email=agent_owner_email,
                    )
                    if append_result.ok:
                        resolved_entries = [
                            ImmutablePrefixEntry(
                                role=entry.role,
                                source=entry.source,
                                content=entry.content,
                                seq=append_result.first_seq + index,
                            )
                            for index, entry in enumerate(rotated_prefix)
                        ]
                        snapshot_event = build_context_snapshot_event(
                            resolved_entries,
                            snapshot_source="compaction",
                            extras={"parent_session_id": current_session.session_id},
                        )
                        snapshot_events = with_session_events_turn_id([snapshot_event], None)
                        snapshot_result = await self.providers.guardrails.record_events(
                            session_id=new_session.intaris_session_id or new_session.session_id,
                            events=snapshot_events,
                            source="cognis",
                            idempotency_key=f"{new_session.session_id}:immutable_prefix:compaction:snapshot",
                            retry_missing_session=True,
                            user_email=current_session.user_email,
                            agent_id=current_session.agent_id,
                            agent_owner_email=agent_owner_email,
                        )
                        if snapshot_result.ok:
                            append_recorded_events = getattr(
                                self.session_cache, "append_recorded_events", None
                            )
                            if callable(append_recorded_events):
                                await append_recorded_events(
                                    new_session, message_events, append_result
                                )
                                await append_recorded_events(
                                    new_session, snapshot_events, snapshot_result
                                )
                            store_prefix_snapshot = getattr(
                                self.session_cache, "store_prefix_snapshot", None
                            )
                            if callable(store_prefix_snapshot):
                                await store_prefix_snapshot(
                                    new_session.session_id,
                                    resolved_entries,
                                    snapshot_seq=snapshot_result.last_seq,
                                    snapshot_source="compaction",
                                )
                        else:
                            logger.warning(
                                "session: failed to persist compaction snapshot event",
                                extra={"extra_data": {"session_id": new_session.session_id}},
                            )
                    else:
                        logger.warning(
                            "session: failed to persist compaction prefix messages",
                            extra={"extra_data": {"session_id": new_session.session_id}},
                        )
        except Exception:
            logger.warning(
                "session: failed to persist rotated compaction seed events",
                extra={"extra_data": {"session_id": new_session.session_id}},
                exc_info=True,
            )
        if durable_summary_events and summary_result is not None and summary_result.ok:
            append_recorded_events = getattr(self.session_cache, "append_recorded_events", None)
            if callable(append_recorded_events):
                await append_recorded_events(new_session, durable_summary_events, summary_result)

        if transition is not SessionTransition.RESET and tail_events:
            await self._seed_rotated_tail_events(
                new_session,
                tail_events=tail_events,
                previous_session_id=current_session.session_id,
            )

        logger.info(
            "session: rotation completed",
            extra={
                "extra_data": {
                    "conversation_id": conversation_id,
                    "old_session_id": current_session.session_id,
                    "new_session_id": new_session.session_id,
                }
            },
        )
        return new_session

    async def _seed_rotated_tail_events(
        self,
        new_session: SessionModel,
        *,
        tail_events: list[Any],
        previous_session_id: str,
    ) -> None:
        """Copy recent un-compacted events into the rotated session."""

        from cognis.core.compaction.projection import (
            carried_event_sequence_map,
            rebased_decision_groups,
            remap_projection_event_decisions,
        )
        from cognis.core.context_projection import projection_decision_batches

        session_id = new_session.intaris_session_id or new_session.session_id
        cloned_events: list[SessionEvent] = []
        cloned_source_seqs: list[int | None] = []
        projection_decisions: list[Any] = []
        skipped_event_types: dict[str, int] = {}
        for event in tail_events:
            event_type = getattr(event, "type", None)
            data = getattr(event, "data", None)
            if not isinstance(event_type, str) or not isinstance(data, dict):
                continue
            if event_type not in INTARIS_APPENDABLE_EVENT_TYPES:
                skipped_event_types[event_type] = skipped_event_types.get(event_type, 0) + 1
                continue
            if event_type == "lifecycle" and data.get("event") == "conversation_recap":
                continue
            if event_type == "lifecycle" and data.get("event") == "context_projection":
                decisions = data.get("decisions")
                if isinstance(decisions, list):
                    if data.get("compaction_tail") is True:
                        decisions = remap_projection_event_decisions(
                            decisions,
                            carried_event_sequence_map(tail_events, data.get("source_session_id")),
                        )
                    projection_decisions.extend(decisions)
                continue
            cloned_data = copy.deepcopy(data)
            cloned_data.setdefault("compaction_tail", True)
            cloned_data.setdefault("source_session_id", previous_session_id)
            source_seq = getattr(event, "seq", None)
            if isinstance(source_seq, int):
                cloned_data.setdefault("source_seq", source_seq)
            drop_prompt_token_calibration_if_oversized(cloned_data)
            cloned_events.append(SessionEvent(type=event_type, data=cloned_data))
            cloned_source_seqs.append(source_seq if isinstance(source_seq, int) else None)
        if skipped_event_types:
            logger.info(
                "session: skipped non-appendable compaction tail events",
                extra={
                    "extra_data": {
                        "session_id": new_session.session_id,
                        "skipped_count": sum(skipped_event_types.values()),
                        "skipped_types": dict(sorted(skipped_event_types.items())),
                    }
                },
            )
        if not cloned_events:
            return
        batch_size = 1000
        batches = [
            cloned_events[index : index + batch_size]
            for index in range(0, len(cloned_events), batch_size)
        ]
        sequence_map: dict[int, int] = {}
        try:
            with scoped_runtime_context(
                user_email=new_session.user_email,
                agent_id=new_session.agent_id,
            ):
                for batch_index, batch_events in enumerate(batches):
                    idempotency_key = (
                        f"{new_session.session_id}:compaction_tail:{previous_session_id}"
                    )
                    if len(batches) > 1:
                        idempotency_key = f"{idempotency_key}:batch:{batch_index + 1}"
                    append_result = await self.providers.guardrails.record_events(
                        session_id=session_id,
                        events=batch_events,
                        source="cognis",
                        idempotency_key=idempotency_key,
                        retry_missing_session=True,
                        user_email=new_session.user_email,
                        agent_id=new_session.agent_id,
                    )
                    append_recorded_events = getattr(
                        self.session_cache, "append_recorded_events", None
                    )
                    if not append_result.ok or append_result.count != len(batch_events):
                        raise RuntimeError("Failed to seed rotated tail events")
                    sequence_map.update(
                        {
                            source_seq: append_result.first_seq + index
                            for index, source_seq in enumerate(
                                cloned_source_seqs[
                                    batch_index * batch_size : (batch_index + 1) * batch_size
                                ]
                            )
                            if source_seq is not None
                        }
                    )
                    if append_result.ok and callable(append_recorded_events):
                        await append_recorded_events(new_session, batch_events, append_result)

                # Intaris assigns destination sequences. Publish these rules only
                # after every copied target has a confirmed destination identity.
                remapped = rebased_decision_groups(projection_decisions, sequence_map)
                for batch_index, projection_data in enumerate(
                    projection_decision_batches(remapped)
                ):
                    projection_events = [
                        SessionEvent(
                            type="lifecycle",
                            data=projection_data,
                        )
                    ]
                    append_result = await self.providers.guardrails.record_events(
                        session_id=session_id,
                        events=projection_events,
                        source="cognis",
                        idempotency_key=(
                            f"{new_session.session_id}:compaction_tail_projection:"
                            f"{previous_session_id}:batch:{batch_index + 1}"
                        ),
                        retry_missing_session=True,
                        user_email=new_session.user_email,
                        agent_id=new_session.agent_id,
                    )
                    if not append_result.ok or append_result.count != len(projection_events):
                        raise RuntimeError("Failed to seed rotated projection decisions")
                    if callable(append_recorded_events):
                        await append_recorded_events(new_session, projection_events, append_result)
        except Exception as exc:
            extra_data: dict[str, Any] = {"session_id": new_session.session_id}
            if isinstance(exc, httpx.HTTPStatusError):
                extra_data["response_status_code"] = exc.response.status_code
                extra_data["response_body"] = exc.response.text[:1000]
            logger.warning(
                "session: failed to seed compaction tail events",
                extra={"extra_data": extra_data},
                exc_info=True,
            )

    async def recover_stale_sessions(self, stale_after_seconds: int = 300) -> list[str]:
        """Mark stale active sessions idle on controller startup."""

        updated_before = datetime.now(UTC) - timedelta(seconds=stale_after_seconds)
        recovered_ids: list[str] = []
        recovered_child_sessions: list[Any] = []
        recovered_rows: dict[str, Any] = {}
        async with self.session_factory() as db_session:
            try:
                stale_sessions = await queries.list_stale_active_sessions(
                    db_session, updated_before
                )
                for stale_session in stale_sessions:
                    if stale_session.parent_session_id is not None:
                        continue
                    if stale_session.session_id in recovered_ids:
                        continue
                    await queries.set_session_idle(
                        db_session,
                        stale_session.session_id,
                        idle_since=datetime.now(UTC),
                    )
                    recovered_ids.append(stale_session.session_id)
                    recovered_rows[stale_session.session_id] = stale_session
                    child_ids = await self._fail_active_descendants(
                        db_session,
                        parent_session_id=stale_session.session_id,
                        completed_at=datetime.now(UTC),
                        recovered_children=recovered_child_sessions,
                    )
                    recovered_ids.extend(child_ids)
                    recovered_rows.update(
                        {
                            child.session_id: child
                            for child in recovered_child_sessions
                            if child.session_id in child_ids
                        }
                    )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        # Local recovery is authoritative. Recording the explanatory Intaris
        # event is best-effort and must not roll back recovered rows or abort
        # controller startup when a source session rejects further appends.
        for recovered_id in recovered_ids:
            recovered_row = recovered_rows[recovered_id]
            target_session_id = recovered_row.intaris_session_id or recovered_id
            notice_id = f"{target_session_id}:session-recovered:controller_restart"
            try:
                with scoped_runtime_context(
                    user_email=recovered_row.user_email,
                    agent_id=recovered_row.agent_id,
                ):
                    append_result = await self.providers.guardrails.record_events(
                        session_id=target_session_id,
                        events=[
                            SessionEvent(
                                type="lifecycle",
                                data={
                                    "event": "session_recovered",
                                    "notice_id": notice_id,
                                    "session_id": recovered_id,
                                    "title": "Controller restarted",
                                    "message": (
                                        "The controller restarted while this session was active. "
                                        "Saved work is preserved; resume the session if needed."
                                    ),
                                    "reason": "controller_restart",
                                },
                            )
                        ],
                        source="cognis",
                        idempotency_key=notice_id,
                        retry_missing_session=True,
                        user_email=recovered_row.user_email,
                        agent_id=recovered_row.agent_id,
                    )
                    if not getattr(append_result, "ok", False):
                        raise RuntimeError(
                            f"Intaris rejected recovery event for session {recovered_id}"
                        )
            except Exception as exc:
                extra_data: dict[str, Any] = {
                    "session_id": recovered_id,
                    "target_session_id": target_session_id,
                }
                if isinstance(exc, httpx.HTTPStatusError):
                    extra_data["response_status_code"] = exc.response.status_code
                    extra_data["response_body"] = exc.response.text[:1000]
                logger.warning(
                    "session: failed to record recovery event",
                    extra={"extra_data": extra_data},
                    exc_info=True,
                )

        for recovered_id in recovered_ids:
            await self._evict_session_state(recovered_id)
        # Re-read committed rows so recursively recovered descendants are synced too.
        for recovered_id in recovered_ids:
            await self._sync_intaris_status(
                recovered_id,
                "idle"
                if recovered_id
                in {row.session_id for row in stale_sessions if row.parent_session_id is None}
                else "failed",
            )
        if recovered_ids:
            logger.info(
                "Recovered stale sessions",
                extra={"extra_data": {"recovered_count": len(recovered_ids)}},
            )
            if self.event_bus is not None:
                for recovered_id in recovered_ids:
                    await self.event_bus.publish(
                        Event(
                            type=EventType.SESSION_RECOVERED,
                            data={
                                "session_id": recovered_id,
                                "title": "Controller restarted",
                                "message": (
                                    "The controller restarted while this session was active. "
                                    "Saved work is preserved; resume the session if needed."
                                ),
                                "reason": "controller_restart",
                            },
                        )
                    )
                follow_up_policy = FollowUpPolicy()
                for child_session in recovered_child_sessions:
                    if str(getattr(child_session, "delegation_mode", "")) not in {
                        "delegate_async",
                        "delegate",
                    }:
                        continue
                    follow_up = follow_up_policy.build_delegation_follow_up(
                        conversation_id=child_session.conversation_id,
                        child_session_id=child_session.session_id,
                        status="failed",
                        result_summary="Background delegation stopped because the controller restarted.",
                    )
                    await self.event_bus.publish(
                        Event(
                            type=EventType.FOLLOW_UP_TURN_REQUESTED,
                            data={
                                "conversation_id": child_session.conversation_id,
                                "origin_session_id": child_session.parent_session_id,
                                "follow_up": follow_up.model_dump(mode="json"),
                                "channel_deliverable": False,
                                "delivery_id": None,
                                "delivery_fallback_text": None,
                            },
                        )
                    )
        return recovered_ids

    async def archive_conversation(self, conversation_id: str) -> bool:
        """Archive a conversation and complete its sessions."""

        return await self._close_conversation(conversation_id, conversation_status="archived")

    async def soft_delete_conversation(self, conversation_id: str) -> bool:
        """Soft-delete a conversation and complete its sessions."""

        return await self._close_conversation(conversation_id, conversation_status="deleted")

    async def purge_conversation(self, conversation_id: str) -> bool:
        """Hard-delete Cognis metadata for a conversation.

        Note: Intaris event-store purge is intentionally deferred until a verified
        delete-session provider contract exists.
        """

        async with self.session_factory() as db_session:
            try:
                sessions = await queries.list_conversation_sessions(db_session, conversation_id)
                deleted_sessions = await queries.delete_sessions_for_conversation(
                    db_session, conversation_id
                )
                deleted_conversations = await queries.delete_conversation(
                    db_session, conversation_id
                )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        if deleted_sessions or deleted_conversations:
            for session_row in sessions:
                await self._evict_session_state(session_row.session_id)
        return deleted_conversations > 0

    async def _close_conversation(self, conversation_id: str, conversation_status: str) -> bool:
        async with self.session_factory() as db_session:
            try:
                conversation = await queries.get_conversation(db_session, conversation_id)
                if conversation is None:
                    return False
                sessions = await queries.list_conversation_sessions(db_session, conversation_id)
                sessions_to_sync = [
                    session_row
                    for session_row in sessions
                    if session_row.status
                    not in {
                        SessionStatus.COMPLETED,
                        SessionStatus.FAILED,
                        SessionStatus.CANCELLED,
                        SessionStatus.TERMINATED,
                    }
                ]
                await queries.set_conversation_status(
                    db_session, conversation_id, conversation_status
                )
                await queries.update_conversation_active_session(db_session, conversation_id, None)
                for session_row in sessions:
                    if session_row.status in {
                        SessionStatus.COMPLETED,
                        SessionStatus.FAILED,
                        SessionStatus.CANCELLED,
                        SessionStatus.TERMINATED,
                    }:
                        continue
                    await queries.set_session_status(
                        db_session,
                        session_row.session_id,
                        SessionStatus.COMPLETED,
                        completed_at=datetime.now(UTC),
                        result_summary=f"conversation {conversation_status}",
                        completion_reason=f"conversation_{conversation_status}",
                    )
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

        for session_row in sessions:
            await self._evict_session_state(session_row.session_id)
        for session_row in sessions_to_sync:
            await self._sync_intaris_status(
                session_row.session_id,
                "completed",
                completion_reason=f"conversation_{conversation_status}",
            )
        return True

    async def _lookup_conversation_project_id(
        self, db_session: AsyncSession, conversation_id: str | None
    ) -> str | None:
        """Return the project_id for a conversation, if one is bound."""

        if not conversation_id:
            return None
        try:
            row = await queries.get_conversation(db_session, conversation_id)
        except Exception:
            return None
        return getattr(row, "project_id", None) if row is not None else None

    async def _require_agent(self, db_session: AsyncSession, agent_id: str) -> AgentDefinition:
        # System agents are Python constants, not in DB
        from cognis.core.agent_registry import SYSTEM_AGENTS

        if agent_id in SYSTEM_AGENTS:
            return SYSTEM_AGENTS[agent_id]

        agent_row = await queries.get_agent(db_session, agent_id)
        if agent_row is None:
            raise ValueError(f"Unknown agent: {agent_id}")
        return AgentDefinition(
            agent_id=agent_row.agent_id,
            owner_email=agent_row.owner_email,
            name=agent_row.name,
            display_name=agent_row.display_name,
            description=agent_row.description,
            system_prompt=agent_row.system_prompt,
            personality=agent_row.personality,
            skills=agent_row.skills,
            tools=agent_row.tools,
            permissions=agent_row.permissions,
            llm_config=agent_row.llm_config,
            capabilities=agent_row.capabilities,
            agent_profiles=agent_row.agent_profiles,
            default_agent_profile_id=agent_row.default_agent_profile_id,
            execution=agent_row.execution,
            avatar_url=agent_row.avatar_url,
            avatar_image_id=getattr(agent_row, "avatar_image_id", None),
            status=agent_row.status,
            created_at=agent_row.created_at,
            updated_at=agent_row.updated_at,
        )

    def _build_root_intention(self, agent: AgentDefinition, title: str | None) -> str:
        return f"Conversation with {agent.name}"

    def _build_child_intention(self, agent: AgentDefinition, task_description: str) -> str:
        description_prefix = f"{agent.name}: " if agent.name else ""
        return f"{description_prefix}{task_description}".strip()

    async def _fail_active_descendants(
        self,
        db_session: AsyncSession,
        *,
        parent_session_id: str,
        completed_at: datetime,
        recovered_children: list[Any] | None = None,
    ) -> list[str]:
        recovered_ids: list[str] = []
        child_sessions = await queries.list_child_sessions(db_session, parent_session_id)
        for child_session in child_sessions:
            if child_session.delegation_mode in INTERNAL_CHILD_DELEGATION_MODES:
                # HookRuntime and SideThreadService own fenced interruption.
                continue
            if child_session.status == "active":
                await queries.set_session_status(
                    db_session,
                    child_session.session_id,
                    "failed",
                    completed_at=completed_at,
                    result_summary="controller restart; parent recovered",
                )
                recovered_ids.append(child_session.session_id)
                if recovered_children is not None:
                    recovered_children.append(child_session)
            recovered_ids.extend(
                await self._fail_active_descendants(
                    db_session,
                    parent_session_id=child_session.session_id,
                    completed_at=completed_at,
                    recovered_children=recovered_children,
                )
            )
        return recovered_ids


def _to_conversation_model(row: Any) -> ConversationModel:
    return ConversationModel(
        conversation_id=row.conversation_id,
        user_email=row.user_email,
        agent_id=row.agent_id,
        agent_profile_id=getattr(row, "agent_profile_id", None),
        step_profile_id=getattr(row, "step_profile_id", None),
        title=row.title,
        title_source=getattr(row, "title_source", "unset") or "unset",
        context=ConversationContext(
            type=row.context_type,
            ref=row.context_ref,
            platform_data=row.context_data or {},
            memory_labels=row.memory_labels or {},
        ),
        project_id=getattr(row, "project_id", None),
        visibility=str(getattr(row, "visibility", None) or "private"),
        active_session_id=row.active_session_id,
        active_executor_id=getattr(row, "active_executor_id", None),
        active_executor_assigned_at=getattr(row, "active_executor_assigned_at", None),
        active_executor_expires_at=getattr(row, "active_executor_expires_at", None),
        active_executor_source=getattr(row, "active_executor_source", None),
        starred_at=getattr(row, "starred_at", None),
        status=row.status,
        last_message_at=row.last_message_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


_FORK_ACTIVITY_EVENT_TYPES = {
    "artifact",
    "assistant_deliverable",
    "background_job",
    "background_job_update",
    "todo_state",
    "tool_call",
    "tool_output_chunk",
    "tool_progress",
    "tool_result",
    "tool_result_chunk",
}


def _fork_context_event(event: CachedEvent) -> bool:
    """Keep conversational history while resetting fork-local activity."""

    return event.type not in _FORK_ACTIVITY_EVENT_TYPES


def _to_session_model(row: Any) -> SessionModel:
    return SessionModel(
        session_id=row.session_id,
        activity_scope_id=getattr(row, "activity_scope_id", None) or row.session_id,
        conversation_id=row.conversation_id,
        parent_session_id=row.parent_session_id,
        previous_session_id=getattr(row, "previous_session_id", None),
        source_session_id=getattr(row, "source_session_id", None),
        user_email=row.user_email,
        agent_id=row.agent_id,
        agent_profile_id=getattr(row, "agent_profile_id", None),
        model_override=getattr(row, "model_override", None),
        model_override_provider_id=getattr(row, "model_override_provider_id", None),
        reasoning_effort_override=getattr(row, "reasoning_effort_override", None),
        fast_mode_override=getattr(row, "fast_mode_override", None),
        runtime_override_revision=int(getattr(row, "runtime_override_revision", 0) or 0),
        delegation_mode=row.delegation_mode,
        delegation_task=row.delegation_task,
        delegation_metadata=dict(getattr(row, "delegation_metadata", None) or {}),
        status=row.status,
        completion_reason=getattr(row, "completion_reason", None),
        intaris_session_id=row.intaris_session_id,
        mnemory_session_id=row.mnemory_session_id,
        started_at=row.started_at,
        idle_since=row.idle_since,
        completed_at=row.completed_at,
        result_summary=row.result_summary,
        result_content=getattr(row, "result_content", None),
        updated_at=row.updated_at,
    )
