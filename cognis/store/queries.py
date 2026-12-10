"""Reusable async query helpers for Cognis DB."""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

import sqlalchemy as sa
from sqlalchemy import String, and_, case, delete, func, or_, select, update
from sqlalchemy import event as sa_event
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import flag_modified

from cognis.artifacts.store import sanitize_artifact_filename
from cognis.core.agent_direct import agent_direct_context_ref
from cognis.models.agent import strip_retired_execution_settings
from cognis.models.deliverable import (
    ArtifactRevisionError,
    DeliverableRevisionError,
    RichPayloadValidationError,
    normalize_required_rich_payload,
    rich_export_metadata,
    rich_render_metadata,
)
from cognis.models.session import INTERNAL_CHILD_DELEGATION_MODES, ConversationLineage
from cognis.ownership import SYSTEM_USER_EMAIL
from cognis.store.content_liveness import (
    artifact_has_newer_live_revision,
    artifact_in_lineage,
    artifact_live_clause,
    artifact_mirror_is_readable,
    artifact_mirror_readable_clause,
    artifact_row_is_live,
    deliverable_has_newer_live_revision,
    deliverable_in_lineage,
    deliverable_live_clause,
    deliverable_readable_clause,
)
from cognis.store.deliverable_storage import (
    attach_deliverable_payload,
    store_deliverable_payload,
)
from cognis.store.direct_turns import NONTERMINAL_STATUSES, DirectTurnAdmissionRejected
from cognis.store.models import (
    DELIVERABLE_LIVE_STATUSES,
    RECORDING_CHILD_PURPOSES,
    SUPERSEDED_DRAFT_STATUS,
    Agent,
    AgentGrantRow,
    AgentSecondaryBinding,
    ApiKey,
    ArtifactRecordRow,
    BrowserSession,
    ChannelAccountRow,
    ChannelContact,
    ChannelDeliveryOutboxRow,
    ChannelDeliveryReceiptRow,
    ChannelObservedTargetRow,
    ChannelPairingRequest,
    ChannelRecipientIntentRow,
    ChatAttachmentRow,
    ChatClientTransactionRow,
    Conversation,
    ConversationTodo,
    CredentialRow,
    DeliverableRow,
    DirectTurnRequestRow,
    ExecutorRow,
    KnowledgebaseArtifactRow,
    KnowledgebaseChunkRow,
    KnowledgebaseGrantRow,
    KnowledgebaseIndexJobRow,
    KnowledgebaseRow,
    LLMProvider,
    LLMProviderAuthSession,
    ManagedChannelBinding,
    ManagedConversationLink,
    ManagedConversationSignal,
    MCPOAuthTokenRow,
    MCPOAuthTransactionRow,
    MCPServerRow,
    ModelRouting,
    NativeSession,
    NotificationRow,
    ProjectGrantRow,
    ProjectRow,
    ProjectSourceRow,
    ProjectWorkflowRow,
    Schedule,
    Secret,
    Session,
    SessionTodo,
    Setting,
    SkillAssetRow,
    SkillRow,
    SkillVersionRow,
    StepRun,
    SystemAgentOverride,
    SystemWorkflowOverride,
    Task,
    TaskCommentRow,
    TaskDependency,
    ToolClassificationOverrideRow,
    ToolClassificationRow,
    TtsCacheRow,
    User,
    UserUiState,
    WorkflowRow,
    executor_observed_tool_names,
    executor_observed_tools_deferred,
)

logger = logging.getLogger(__name__)

# Aliases are immutable and reusable; building a fresh alias of the wide session
# table costs about a millisecond on every call of the hot read paths below.
_ORIGIN_SESSION = aliased(Session)
_ACTIVE_SESSION = aliased(Session)

_DELIVERABLE_CLEANUP_REGISTERED = "_deliverable_cleanup_registered"
_DELIVERABLE_DELETE_AFTER_COMMIT = "_deliverable_delete_after_commit"
_DELIVERABLE_DELETE_AFTER_ROLLBACK = "_deliverable_delete_after_rollback"
_SIDEBAR_METADATA_REVISION_KEY = "sidebar.metadata_revision"


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _rowcount(result: sa.Result[Any]) -> int:
    """Return the affected-row count for a data mutation."""

    return int(cast(CursorResult[Any], result).rowcount or 0)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _queue_deliverable_payload_delete(
    session: AsyncSession,
    artifact_store: Any,
    *,
    namespace: str,
    object_id: str,
    when: str,
) -> None:
    sync_session = session.sync_session
    if not sync_session.info.get(_DELIVERABLE_CLEANUP_REGISTERED):

        def _delete_objects(entries: list[tuple[Any, str, str]]) -> None:
            for store, ns, obj_id in entries:
                try:
                    store.delete_object(ns, obj_id)
                except Exception:
                    logger.warning(
                        "deliverable storage cleanup failed",
                        extra={"extra_data": {"namespace": ns, "object_id": obj_id}},
                        exc_info=True,
                    )

        def _after_commit(committed_session: Any) -> None:
            entries = committed_session.info.pop(_DELIVERABLE_DELETE_AFTER_COMMIT, [])
            committed_session.info.pop(_DELIVERABLE_DELETE_AFTER_ROLLBACK, None)
            committed_session.info[_DELIVERABLE_CLEANUP_REGISTERED] = False
            _delete_objects(entries)

        def _after_rollback(rolled_back_session: Any) -> None:
            entries = rolled_back_session.info.pop(_DELIVERABLE_DELETE_AFTER_ROLLBACK, [])
            rolled_back_session.info.pop(_DELIVERABLE_DELETE_AFTER_COMMIT, None)
            rolled_back_session.info[_DELIVERABLE_CLEANUP_REGISTERED] = False
            _delete_objects(entries)

        sa_event.listen(sync_session, "after_commit", _after_commit, once=True)
        sa_event.listen(sync_session, "after_rollback", _after_rollback, once=True)
        sync_session.info[_DELIVERABLE_CLEANUP_REGISTERED] = True

    key = (
        _DELIVERABLE_DELETE_AFTER_COMMIT if when == "commit" else _DELIVERABLE_DELETE_AFTER_ROLLBACK
    )
    sync_session.info.setdefault(key, []).append((artifact_store, namespace, object_id))


class _UnsetValue:
    pass


_UNSET = _UnsetValue()

AuthCacheInvalidator = Callable[[str, str], None]
_AUTH_CACHE_INVALIDATORS: list[AuthCacheInvalidator] = []


def register_auth_cache_invalidator(callback: AuthCacheInvalidator) -> None:
    """Register an in-process auth cache invalidation hook."""

    if callback not in _AUTH_CACHE_INVALIDATORS:
        _AUTH_CACHE_INVALIDATORS.append(callback)


def _notify_auth_cache_invalidated(kind: str, identifier: str) -> None:
    """Notify middleware caches about auth mutations.

    This is deliberately best-effort and in-process only. External processes
    rely on the middleware's short TTL bound for stale positive cache entries.
    """

    for callback in list(_AUTH_CACHE_INVALIDATORS):
        callback(kind, identifier)


def _shared_owner_clause(column: Any) -> Any:
    return sa.or_(column == SYSTEM_USER_EMAIL, column.is_(None))


def _not_internal_child_clause() -> sa.ColumnElement[bool]:
    return sa.or_(
        Session.delegation_mode.is_(None),
        Session.delegation_mode.not_in(INTERNAL_CHILD_DELEGATION_MODES),
    )


def _exclude_agent_direct_clause() -> sa.ColumnElement[bool]:
    return sa.or_(
        Conversation.context_type != "web",
        sa.and_(
            sa.or_(
                Conversation.context_ref.is_(None),
                Conversation.context_ref.not_like("web:agent_direct:%"),
            ),
            sa.or_(
                Conversation.context_data.is_(None),
                Conversation.context_data["kind"].as_string().is_(None),
                Conversation.context_data["kind"].as_string() != "agent_direct",
            ),
        ),
    )


def _agent_direct_clause(user_email: str, agent_id: str) -> sa.ColumnElement[bool]:
    return sa.or_(
        sa.and_(
            Conversation.context_type == "web",
            Conversation.context_ref == agent_direct_context_ref(user_email, agent_id),
        ),
        sa.and_(
            Conversation.context_type == "web",
            Conversation.context_data["kind"].as_string() == "agent_direct",
        ),
    )


def _task_control_clause() -> sa.ColumnElement[bool]:
    return cast(
        sa.ColumnElement[bool],
        Conversation.context_data["kind"].as_string() == "task_control",
    )


def _exclude_task_control_clause() -> sa.ColumnElement[bool]:
    return sa.or_(
        Conversation.context_data.is_(None),
        Conversation.context_data["kind"].as_string().is_(None),
        Conversation.context_data["kind"].as_string() != "task_control",
    )


# Chat list channels that include web conversations of a kind, listed apart from
# ordinary web topics: Document chat holds only document chats; Tasks holds task
# execution conversations (context type "task") and task chats.
DOCUMENT_CHAT_CHANNEL = "document_chat"
TASKS_CHANNEL = "task"
_KIND_CHANNELS = {DOCUMENT_CHAT_CHANNEL: "document_chat", TASKS_CHANNEL: "task_control"}


def _channel_clause(values: list[str]) -> sa.ColumnElement[bool]:
    """Conversations in any of the selected chat list channels."""
    kind = Conversation.context_data["kind"].as_string()
    context_types = [value for value in values if value != DOCUMENT_CHAT_CHANNEL]
    parts: list[sa.ColumnElement[bool]] = [
        kind == _KIND_CHANNELS[value] for value in values if value in _KIND_CHANNELS
    ]
    if context_types:
        parts.append(
            sa.and_(
                Conversation.context_type.in_(context_types),
                sa.or_(
                    Conversation.context_data.is_(None),
                    kind.is_(None),
                    kind.not_in(tuple(_KIND_CHANNELS.values())),
                ),
            )
        )
    return sa.or_(*parts)


def topic_conversation_clause() -> sa.ColumnElement[bool]:
    """Ordinary web topics, matching the default Dashboard conversation scope."""
    kind = sa.func.lower(
        sa.func.trim(sa.func.coalesce(Conversation.context_data["kind"].as_string(), ""))
    )
    ref = sa.func.coalesce(Conversation.context_ref, "")
    managed_target = sa.exists(
        sa.select(ManagedConversationLink.link_id).where(
            ManagedConversationLink.target_conversation_id == Conversation.conversation_id,
            ManagedConversationLink.user_email == Conversation.user_email,
        )
    )
    return sa.and_(
        sa.func.lower(sa.func.trim(Conversation.context_type)) == "web",
        kind.not_in(
            (
                "agent_direct",
                "main",
                "channel",
                "external",
                "task_control",
                "document_chat",
                "agent_work",
                "managed_agent_conversation",
            )
        ),
        ~ref.startswith("web:agent_direct:"),
        ~sa.and_(ref.startswith("web:user:"), ref.endswith(":default")),
        ~managed_target,
    )


def conversation_waiting_candidate_clause(user_email: str) -> sa.ColumnElement[bool]:
    """Select unread/actionable candidates before history pagination, not runtime eligibility."""
    unread = sa.and_(
        Conversation.last_message_at.is_not(None),
        sa.or_(
            Conversation.last_read_at.is_(None),
            Conversation.last_message_at > Conversation.last_read_at,
        ),
    )
    pending = sa.exists(
        sa.select(NotificationRow.notification_id).where(
            NotificationRow.user_email == user_email,
            NotificationRow.conversation_id == Conversation.conversation_id,
            NotificationRow.status == "pending",
            NotificationRow.notification_type.in_(
                ("escalation", "gate", "step_question", "credential_request", "auth_challenge")
            ),
        )
    )
    kind = Conversation.context_data["kind"].as_string()
    # Readers drive document chats; they are never the owner's open work.
    not_document_chat = sa.or_(
        Conversation.context_data.is_(None), kind.is_(None), kind != "document_chat"
    )
    return sa.and_(sa.or_(unread, pending), not_document_chat)


def conversation_list_filters(
    user_email: str,
    *,
    context_type: str | None = None,
    context_types: list[str] | None = None,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    status: str = "active",
    project_id: str | None = None,
    include_agent_direct: bool = True,
    include_task_execution: bool = True,
) -> list[Any]:
    """Build owner-scoped conversation eligibility shared by lists and summaries."""
    from cognis.store.hook_visibility import internal_hook_conversation_clause

    filters: list[Any] = [
        Conversation.user_email == user_email,
        ~internal_hook_conversation_clause(),
    ]
    if status == "task":
        filters.extend([Conversation.status == "active", _task_control_clause()])
    elif status == "active":
        filters.append(Conversation.status == "active")
    elif status == "archived":
        filters.append(Conversation.status == "archived")
    elif status == "starred":
        filters.extend(
            [
                Conversation.starred_at.is_not(None),
                Conversation.status == "active",
            ]
        )
    elif status == "all":
        filters.append(Conversation.status != "deleted")
    elif status != "all":
        raise ValueError(f"Unsupported conversation status filter: {status}")
    context_values = sorted({value for value in [context_type, *(context_types or [])] if value})
    # Task chats appear only when asked for (the Tasks channel or the legacy task
    # status): unfiltered lists such as the dashboard never show them.
    if status != "task" and TASKS_CHANNEL not in context_values:
        filters.append(_exclude_task_control_clause())
    if not include_task_execution:
        filters.append(Conversation.context_type != "task")
    agent_values = sorted({value for value in [agent_id, *(agent_ids or [])] if value})
    if context_values:
        filters.append(_channel_clause(context_values))
    if len(agent_values) == 1:
        filters.append(Conversation.agent_id == agent_values[0])
    elif len(agent_values) > 1:
        filters.append(Conversation.agent_id.in_(agent_values))
    if project_id is not None:
        filters.append(Conversation.project_id == project_id)
    if not include_agent_direct:
        filters.append(_exclude_agent_direct_clause())
    return filters


def _conversation_scope_filters(
    user_email: str,
    *,
    context_type: str | None = None,
    context_types: list[str] | None = None,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    project_id: str | None = None,
    include_agent_direct: bool = True,
    status: str = "active",
    include_internal: bool = False,
) -> list[Any]:
    from cognis.store.hook_visibility import internal_hook_conversation_clause

    filters: list[Any] = [Conversation.user_email == user_email]
    if not include_internal:
        filters.append(~internal_hook_conversation_clause())
    context_values = sorted({value for value in [context_type, *(context_types or [])] if value})
    if status == "task":
        filters.append(_task_control_clause())
    elif TASKS_CHANNEL not in context_values:
        filters.append(_exclude_task_control_clause())
    agent_values = sorted({value for value in [agent_id, *(agent_ids or [])] if value})
    if context_values:
        filters.append(_channel_clause(context_values))
    if len(agent_values) == 1:
        filters.append(Conversation.agent_id == agent_values[0])
    elif len(agent_values) > 1:
        filters.append(Conversation.agent_id.in_(agent_values))
    if project_id is not None:
        filters.append(Conversation.project_id == project_id)
    if not include_agent_direct:
        filters.append(_exclude_agent_direct_clause())
    return filters


def _conversation_status_clause(status: str) -> sa.ColumnElement[bool]:
    if status == "task":
        return Conversation.status == "active"
    if status == "active":
        return Conversation.status == "active"
    if status == "archived":
        return Conversation.status == "archived"
    if status == "starred":
        return sa.and_(Conversation.starred_at.is_not(None), Conversation.status == "active")
    if status == "all":
        return Conversation.status != "deleted"
    raise ValueError(f"Unsupported conversation status filter: {status}")


def tool_classification_scope(owner_email: str | None) -> str:
    """Return the persistence scope for tool classifications."""

    return owner_email or "__global__"


# --- Users ---


async def get_user(session: AsyncSession, email: str) -> User | None:
    """Get a user by email."""
    result = await session.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def create_user(
    session: AsyncSession,
    email: str,
    name: str | None,
    password_hash: str,
    role: str = "user",
    avatar_image_id: str | None = None,
) -> User:
    """Create a new user."""
    user = User(
        email=email,
        name=name,
        password_hash=password_hash,
        role=role,
        avatar_image_id=avatar_image_id,
    )
    session.add(user)
    await session.flush()
    return user


async def count_users(session: AsyncSession) -> int:
    """Count total users (excluding system users)."""
    result = await session.execute(select(User).where(User.role != "system"))
    return len(result.scalars().all())


async def update_user_password(session: AsyncSession, email: str, password_hash: str) -> bool:
    """Update a user's password hash. Returns True if user found."""
    user = await get_user(session, email)
    if user is None:
        return False
    user.password_hash = password_hash
    await session.flush()
    return True


async def list_users(
    session: AsyncSession,
    *,
    include_disabled: bool = False,
    limit: int = 100,
) -> list[User]:
    """List all users, optionally including disabled ones. Excludes system users."""
    query = (
        select(User)
        .where(User.role != "system")
        .order_by(User.created_at.desc(), User.email.asc())
        .limit(limit)
    )
    if not include_disabled:
        query = query.where(User.is_active.is_(True))
    result = await session.execute(query)
    return list(result.scalars().all())


async def get_active_user(session: AsyncSession, email: str) -> User | None:
    """Return a user that may receive access: existing, enabled and not a system user.

    Every share, grant and identity-mapping mutation targets only such users.
    """
    user = await get_user(session, email)
    if user is None or not user.is_active or user.role == "system":
        return None
    return user


async def disabled_user_emails(session: AsyncSession, emails: Iterable[str | None]) -> set[str]:
    """Return which of ``emails`` belong to disabled accounts, for identity display."""
    wanted = {email for email in emails if email}
    if not wanted:
        return set()
    rows = await session.scalars(
        select(User.email).where(User.email.in_(wanted), User.is_active.is_(False))
    )
    return set(rows)


async def update_user(
    session: AsyncSession,
    email: str,
    *,
    name: str | None = None,
    role: str | None = None,
    password_hash: str | None = None,
    avatar_image_id: str | None | object = _UNSET,
) -> User | None:
    """Update mutable user fields. Returns updated user or None if not found.

    ``avatar_image_id=None`` clears the avatar; omit it to keep the current one.
    """
    user = await get_user(session, email)
    if user is None:
        return None
    if name is not None:
        user.name = name
    if role is not None:
        user.role = role
    if password_hash is not None:
        user.password_hash = password_hash
    if avatar_image_id is not _UNSET:
        user.avatar_image_id = cast(str | None, avatar_image_id)
    user.updated_at = _utcnow()
    await session.flush()
    return user


async def disable_user(
    session: AsyncSession,
    email: str,
    disabled_by: str,
) -> User | None:
    """Disable a user (soft delete). Returns updated user or None."""
    user = await get_user(session, email)
    if user is None:
        return None
    user.is_active = False
    user.disabled_at = _utcnow()
    user.disabled_by = disabled_by
    user.updated_at = _utcnow()
    await session.flush()
    _notify_auth_cache_invalidated("user", email)
    return user


async def lock_user(session: AsyncSession, email: str) -> User | None:
    """Read a user under a row lock that serializes account state changes."""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE; take its writer lock before reading.
        await session.execute(
            update(User).where(User.email == email).values(is_active=User.is_active)
        )
    user: User | None = await session.scalar(
        select(User)
        .where(User.email == email)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return user


async def enable_user(session: AsyncSession, email: str) -> User | None:
    """Re-enable a disabled user. Returns updated user or None."""
    # A concurrent delete-user-data purge either finishes first (the user is
    # gone, None) or waits for this re-enable and then refuses.
    user = await lock_user(session, email)
    if user is None:
        return None
    user.is_active = True
    user.disabled_at = None
    user.disabled_by = None
    user.updated_at = _utcnow()
    await session.flush()
    _notify_auth_cache_invalidated("user", email)
    return user


async def update_user_last_login(session: AsyncSession, email: str) -> None:
    """Update the last_login_at timestamp for a user."""
    user = await get_user(session, email)
    if user is not None:
        user.last_login_at = _utcnow()
        await session.flush()


async def count_admins(session: AsyncSession) -> int:
    """Count active admin users."""
    result = await session.execute(
        select(sa.func.count())
        .select_from(User)
        .where(User.role == "admin", User.is_active.is_(True))
    )
    return result.scalar_one()


# --- API Keys ---


async def get_api_key(session: AsyncSession, key_id: str) -> ApiKey | None:
    """Get an API key by key_id."""
    result = await session.execute(select(ApiKey).where(ApiKey.key_id == key_id))
    return result.scalar_one_or_none()


async def create_api_key(
    session: AsyncSession,
    user_email: str,
    key_hash: str,
    name: str,
    scopes: dict[str, object] | None = None,
    key_id: str | None = None,
) -> ApiKey:
    """Create a new API key record."""
    key_id = key_id or f"ck{uuid.uuid4().hex[:16]}"
    api_key = ApiKey(
        key_id=key_id,
        user_email=user_email,
        key_hash=key_hash,
        name=name,
        scopes=scopes,
    )
    session.add(api_key)
    await session.flush()
    return api_key


async def list_api_keys(session: AsyncSession, user_email: str) -> list[ApiKey]:
    """List API keys for a user (metadata only)."""
    result = await session.execute(
        select(ApiKey)
        .where(ApiKey.user_email == user_email)
        .order_by(ApiKey.created_at.desc(), ApiKey.key_id.asc())
    )
    return list(result.scalars().all())


async def delete_api_key(session: AsyncSession, key_id: str, user_email: str) -> bool:
    """Delete one API key belonging to a user."""

    result = await session.execute(
        delete(ApiKey).where(ApiKey.key_id == key_id, ApiKey.user_email == user_email)
    )
    await session.flush()
    deleted = int(getattr(result, "rowcount", 0) or 0) > 0
    if deleted:
        _notify_auth_cache_invalidated("api_key", key_id)
    return deleted


async def touch_api_key_last_used(
    session: AsyncSession, key_id: str, when: datetime | None = None
) -> bool:
    """Update the last-used timestamp for an API key."""

    record = await get_api_key(session, key_id)
    if record is None:
        return False
    record.last_used_at = when or _utcnow()
    await session.flush()
    return True


def hash_browser_session_token(token: str) -> str:
    """Hash an opaque browser session token before persisting it."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_native_refresh_token(token: str) -> str:
    """Hash an opaque native refresh token before persisting it."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NativeSessionRotation:
    """Typed result of an opaque native refresh-token rotation."""

    status: Literal["rotated", "replay", "stale", "invalid"]
    session: NativeSession | None = None
    refresh_token: str | None = None


async def create_native_session(
    session: AsyncSession,
    *,
    user_email: str,
    expires_at: datetime,
    auth_version: int,
    family_id: str | None = None,
) -> tuple[NativeSession, str]:
    """Create a native refresh session and return its credential once."""

    raw_token = secrets.token_urlsafe(48)
    row = NativeSession(
        session_id=f"ns_{uuid.uuid4().hex}",
        family_id=family_id or f"nf_{uuid.uuid4().hex}",
        user_email=user_email,
        token_hash=hash_native_refresh_token(raw_token),
        auth_version=auth_version,
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    return row, raw_token


async def rotate_native_session(
    session: AsyncSession,
    *,
    refresh_token: str,
    expires_at: datetime,
    now: datetime | None = None,
) -> NativeSessionRotation:
    """Atomically consume a refresh credential and replace its session."""

    consumed_at = now or _utcnow()
    token_hash = hash_native_refresh_token(refresh_token)
    current_auth_version = (
        select(User.auth_version).where(User.email == NativeSession.user_email).scalar_subquery()
    )
    consumed_id = await session.scalar(
        update(NativeSession)
        .where(
            NativeSession.token_hash == token_hash,
            NativeSession.revoked_at.is_(None),
            NativeSession.expires_at > consumed_at,
            NativeSession.auth_version == current_auth_version,
        )
        .values(revoked_at=consumed_at)
        # ORM synchronization also requests the primary key. Mixing its
        # implicit RETURNING columns with explicit ones can mis-map the row.
        .returning(NativeSession.session_id)
    )
    if consumed_id is None:
        known = (
            await session.execute(
                select(
                    NativeSession.family_id,
                    NativeSession.user_email,
                    NativeSession.auth_version,
                    NativeSession.revoked_at,
                    NativeSession.expires_at,
                ).where(NativeSession.token_hash == token_hash)
            )
        ).one_or_none()
        if known is not None and known.revoked_at is None:
            user_auth_version = await session.scalar(
                select(User.auth_version).where(User.email == known.user_email)
            )
            if user_auth_version is not None and known.auth_version != user_auth_version:
                await session.execute(
                    update(NativeSession)
                    .where(
                        NativeSession.family_id == known.family_id,
                        NativeSession.revoked_at.is_(None),
                    )
                    .values(revoked_at=consumed_at)
                )
                return NativeSessionRotation(status="stale")
        if known is not None and known.revoked_at is not None:
            await session.execute(
                update(NativeSession)
                .where(
                    NativeSession.family_id == known.family_id,
                    NativeSession.revoked_at.is_(None),
                )
                .values(revoked_at=consumed_at)
            )
            return NativeSessionRotation(status="replay")
        return NativeSessionRotation(status="invalid")
    consumed = (
        await session.execute(
            select(
                NativeSession.user_email, NativeSession.family_id, NativeSession.auth_version
            ).where(NativeSession.session_id == consumed_id)
        )
    ).one()
    replacement, raw_token = await create_native_session(
        session,
        user_email=consumed.user_email,
        expires_at=expires_at,
        auth_version=consumed.auth_version,
        family_id=consumed.family_id,
    )
    return NativeSessionRotation(
        status="rotated",
        session=replacement,
        refresh_token=raw_token,
    )


async def revoke_native_session_by_token(session: AsyncSession, refresh_token: str) -> bool:
    """Revoke the full native session family identified by an opaque credential."""

    family_id = (
        await session.execute(
            select(NativeSession.family_id).where(
                NativeSession.token_hash == hash_native_refresh_token(refresh_token)
            )
        )
    ).scalar_one_or_none()
    if family_id is None:
        return False
    await session.execute(
        update(NativeSession)
        .where(
            NativeSession.family_id == family_id,
            NativeSession.revoked_at.is_(None),
        )
        .values(revoked_at=_utcnow())
    )
    return True


async def consume_native_session(
    session: AsyncSession, *, refresh_token: str, user_email: str
) -> bool:
    """Spend a live native refresh credential of ``user_email`` and revoke its family.

    The conditional update is the single-use claim: of concurrent callers exactly one
    sees the row. A foreign, expired, revoked or stale credential claims nothing.
    """

    now = _utcnow()
    current_auth_version = (
        select(User.auth_version).where(User.email == NativeSession.user_email).scalar_subquery()
    )
    family_id = (
        await session.execute(
            update(NativeSession)
            .where(
                NativeSession.token_hash == hash_native_refresh_token(refresh_token),
                NativeSession.user_email == user_email,
                NativeSession.revoked_at.is_(None),
                NativeSession.expires_at > now,
                NativeSession.auth_version == current_auth_version,
            )
            .values(revoked_at=now)
            .returning(NativeSession.family_id)
        )
    ).scalar_one_or_none()
    if family_id is None:
        return False
    await session.execute(
        update(NativeSession)
        .where(NativeSession.family_id == family_id, NativeSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return True


async def create_browser_session(
    session: AsyncSession,
    *,
    user_email: str,
    expires_at: datetime,
    auth_version: int,
    user_agent: str | None = None,
) -> tuple[BrowserSession, str]:
    """Create a new opaque browser session and return the raw token once."""

    raw_token = secrets.token_urlsafe(32)
    row = BrowserSession(
        session_id=f"bs_{uuid.uuid4().hex}",
        user_email=user_email,
        token_hash=hash_browser_session_token(raw_token),
        auth_version=auth_version,
        user_agent=user_agent,
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    return row, raw_token


async def get_browser_session_by_token(session: AsyncSession, token: str) -> BrowserSession | None:
    """Look up a browser session from an opaque session token."""

    token_hash = hash_browser_session_token(token)
    result = await session.execute(
        select(BrowserSession)
        .join(User, User.email == BrowserSession.user_email)
        .where(
            BrowserSession.token_hash == token_hash,
            BrowserSession.auth_version == User.auth_version,
        )
    )
    return result.scalar_one_or_none()


async def revoke_browser_session(session: AsyncSession, session_id: str) -> bool:
    """Revoke one browser session by ID."""

    row = await session.get(BrowserSession, session_id)
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = _utcnow()
    row.updated_at = _utcnow()
    await session.flush()
    return True


async def revoke_browser_session_by_token(session: AsyncSession, token: str) -> bool:
    """Revoke one browser session by opaque token."""

    row = await get_browser_session_by_token(session, token)
    if row is None:
        return False
    return await revoke_browser_session(session, row.session_id)


async def touch_browser_session(
    session: AsyncSession,
    session_row: BrowserSession,
    *,
    expires_at: datetime | None = None,
) -> BrowserSession:
    """Update last-used metadata for a browser session."""

    session_row.last_used_at = _utcnow()
    session_row.updated_at = _utcnow()
    if expires_at is not None:
        session_row.expires_at = expires_at
    await session.flush()
    return session_row


# --- User UI state ---


async def get_user_ui_state(
    session: AsyncSession,
    user_email: str,
    key: str,
) -> UserUiState | None:
    result = await session.execute(
        select(UserUiState).where(
            UserUiState.user_email == user_email,
            UserUiState.key == key,
        )
    )
    return result.scalar_one_or_none()


async def get_user_ui_state_value(
    session: AsyncSession,
    user_email: str,
    key: str,
) -> dict[str, Any] | None:
    row = await get_user_ui_state(session, user_email, key)
    return dict(row.value or {}) if row is not None else None


async def upsert_user_ui_state(
    session: AsyncSession,
    user_email: str,
    key: str,
    value: dict[str, Any] | None,
) -> UserUiState:
    now = _utcnow()
    normalized_value = dict(value or {})
    dialect_name = session.get_bind().dialect.name
    if dialect_name in {"postgresql", "sqlite"}:
        stmt: Any = (
            postgresql_insert(UserUiState)
            if dialect_name == "postgresql"
            else sqlite_insert(UserUiState)
        )

        stmt = (
            stmt.values(
                user_email=user_email,
                key=key,
                value=normalized_value,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["user_email", "key"],
                set_={
                    "value": normalized_value,
                    "updated_at": now,
                },
            )
            .returning(UserUiState)
        )
        result = await session.execute(stmt)
        row = cast(UserUiState, result.scalar_one())
        await session.flush()
        return row

    existing = await get_user_ui_state(session, user_email, key)
    if existing is not None:
        existing.value = normalized_value
        existing.updated_at = now
        await session.flush()
        return existing
    row = UserUiState(
        user_email=user_email,
        key=key,
        value=normalized_value,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    return row


async def _touch_sidebar_metadata_revision(session: AsyncSession, user_email: str | None) -> None:
    if not user_email:
        return
    now = _utcnow()
    await upsert_user_ui_state(
        session,
        user_email,
        _SIDEBAR_METADATA_REVISION_KEY,
        {"updated_at": now.isoformat()},
    )


async def touch_sidebar_metadata_revision(session: AsyncSession, user_email: str) -> None:
    """Invalidate native client identity projections without granting agent access."""
    await _touch_sidebar_metadata_revision(session, user_email)


# --- Settings ---


async def get_setting(session: AsyncSession, key: str) -> Setting | None:
    """Get a setting by key."""
    result = await session.execute(select(Setting).where(Setting.key == key))
    return result.scalar_one_or_none()


async def get_setting_value(session: AsyncSession, key: str, default: object = None) -> object:
    """Get a setting's value, returning default if not found."""
    setting = await get_setting(session, key)
    if setting is None:
        return default
    return setting.value


def _dialect_insert_do_nothing(
    session: AsyncSession,
    table: sa.Table,
    values: dict[str, Any],
    *,
    index_elements: list[str],
) -> Any:
    dialect_name = session.get_bind().dialect.name
    statement: Any
    if dialect_name == "postgresql":
        statement = postgresql_insert(table)
    elif dialect_name == "sqlite":
        statement = sqlite_insert(table)
    else:
        raise RuntimeError(f"Unsupported database dialect for conflict-safe insert: {dialect_name}")
    return statement.values(**values).on_conflict_do_nothing(index_elements=index_elements)


async def insert_row_if_absent(
    session: AsyncSession,
    table: sa.Table,
    values: dict[str, Any],
    *,
    index_elements: list[str],
) -> bool:
    """Insert one row without racing another controller inserting the same key."""
    result = await session.execute(
        _dialect_insert_do_nothing(
            session,
            table,
            values,
            index_elements=index_elements,
        )
    )
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def upsert_setting(
    session: AsyncSession,
    key: str,
    value: object,
    category: str,
    updated_by: str | None = None,
) -> Setting:
    """Create or update a setting atomically across controller replicas."""
    now = datetime.now(UTC)
    dialect_name = session.get_bind().dialect.name
    insert_statement: Any
    if dialect_name == "postgresql":
        insert_statement = postgresql_insert(Setting)
    elif dialect_name == "sqlite":
        insert_statement = sqlite_insert(Setting)
    else:
        raise RuntimeError(f"Unsupported database dialect for setting upsert: {dialect_name}")
    insert_statement = insert_statement.values(
        key=key,
        value=value,
        category=category,
        updated_by=updated_by,
        updated_at=now,
    )
    await session.execute(
        insert_statement.on_conflict_do_update(
            index_elements=[Setting.key],
            set_={
                "value": value,
                "updated_by": updated_by,
                "updated_at": now,
            },
        )
    )
    await session.flush()
    session.expire_all()
    setting = await get_setting(session, key)
    assert setting is not None
    return setting


async def list_settings(session: AsyncSession) -> list[Setting]:
    """List all settings."""
    result = await session.execute(select(Setting))
    return list(result.scalars().all())


async def delete_setting(session: AsyncSession, key: str) -> bool:
    """Delete a setting by key."""

    result = await session.execute(delete(Setting).where(Setting.key == key))
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


# --- LLM Providers ---


def _visible_llm_provider_clause(user_email: str | None) -> Any:
    if user_email is None or user_email == SYSTEM_USER_EMAIL:
        return _shared_owner_clause(LLMProvider.owner_email)
    return sa.or_(
        LLMProvider.owner_email == user_email, _shared_owner_clause(LLMProvider.owner_email)
    )


async def list_llm_providers(
    session: AsyncSession,
    acting_user_email: str | None = None,
    *,
    include_inactive: bool = False,
) -> list[LLMProvider]:
    """List all LLM provider configurations."""
    stmt = select(LLMProvider)
    if not include_inactive:
        stmt = stmt.where(LLMProvider.status == "active")
    if acting_user_email is not None:
        stmt = stmt.where(_visible_llm_provider_clause(acting_user_email))
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def create_llm_provider(
    session: AsyncSession,
    *,
    provider_id: str,
    display_name: str,
    location: str,
    backend: str,
    config: dict[str, Any],
    owner_email: str = SYSTEM_USER_EMAIL,
    status: str = "active",
) -> LLMProvider:
    """Create a new LLM provider row."""
    row = LLMProvider(
        provider_id=provider_id,
        display_name=display_name,
        location=location,
        backend=backend,
        owner_email=owner_email,
        config=config,
        status=status,
    )
    session.add(row)
    await session.flush()
    return row


async def update_llm_provider(
    session: AsyncSession,
    provider_id: str,
    *,
    display_name: str | None = None,
    location: str | None = None,
    backend: str | None = None,
    owner_email: str | None = None,
    config: dict[str, Any] | None = None,
    status: str | None = None,
) -> bool:
    """Update an LLM provider row."""
    row = await get_llm_provider(session, provider_id)
    if row is None:
        return False
    if display_name is not None:
        row.display_name = display_name
    if location is not None:
        row.location = location
    if backend is not None:
        row.backend = backend
    if owner_email is not None:
        row.owner_email = owner_email
    if config is not None:
        row.config = config
    if status is not None:
        row.status = status
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def delete_llm_provider(session: AsyncSession, provider_id: str) -> bool:
    """Delete an LLM provider row."""
    result = await session.execute(
        delete(LLMProvider).where(LLMProvider.provider_id == provider_id)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


# --- Agents ---


async def list_active_agents_summary(
    session: AsyncSession, owner_email: str
) -> list[dict[str, str | None]]:
    """List safe agent metadata for tool responses."""

    visible = await session.execute(
        _visible_agents_statement(owner_email)
        .with_only_columns(Agent.agent_id, Agent.name, Agent.description, Agent.status)
        .where(Agent.status == "active")
    )
    return [
        {
            "agent_id": row.agent_id,
            "name": row.name,
            "description": row.description,
            "status": row.status,
        }
        for row in visible.unique()
    ]


async def get_agent(session: AsyncSession, agent_id: str) -> Agent | None:
    """Get an agent by ID."""

    result = await session.execute(select(Agent).where(Agent.agent_id == agent_id))
    return result.scalar_one_or_none()


async def list_agents(session: AsyncSession, owner_email: str | None = None) -> list[Agent]:
    """List agents, optionally filtered by owner."""
    query = select(Agent).order_by(Agent.updated_at.desc(), Agent.agent_id.asc())
    if owner_email is not None:
        query = query.where(Agent.owner_email == owner_email)
    result = await session.execute(query)
    return list(result.scalars().all())


@dataclass(frozen=True)
class AgentReadinessSnapshot:
    """Owner-scoped configuration inputs, never an editor/runtime definition."""

    owner_email: str
    name: str
    status: str
    agent_type: str
    execution: dict[str, Any] | None
    llm_config: dict[str, Any] | None


async def list_agent_readiness_snapshots(
    session: AsyncSession, owner_email: str
) -> list[AgentReadinessSnapshot]:
    """Load only the agent fields needed by diagnostics and configuration checks."""
    result = await session.execute(
        select(
            Agent.owner_email,
            Agent.name,
            Agent.status,
            Agent.agent_type,
            Agent.execution,
            Agent.llm_config,
        )
        .where(Agent.owner_email == owner_email)
        .order_by(Agent.updated_at.desc(), Agent.agent_id.asc())
    )
    return [AgentReadinessSnapshot(*row) for row in result]


async def list_visible_agents(
    session: AsyncSession,
    user_email: str,
) -> list[tuple[Agent, AgentGrantRow | None]]:
    """List agents visible to a user (owned + actively shared)."""

    owned = await list_agents(session, owner_email=user_email)
    shared_result = await session.execute(
        select(Agent, AgentGrantRow)
        .join(AgentGrantRow, AgentGrantRow.agent_id == Agent.agent_id)
        .where(AgentGrantRow.grantee_type == "user")
        .where(AgentGrantRow.grantee_user_email == user_email)
        .where(AgentGrantRow.revoked_at.is_(None))
        .order_by(Agent.updated_at.desc(), Agent.agent_id.asc())
    )
    rows: list[tuple[Agent, AgentGrantRow | None]] = [(row, None) for row in owned]
    seen = {row.agent_id for row in owned}
    for agent_row, grant_row in shared_result.all():
        if agent_row.agent_id in seen:
            continue
        rows.append((agent_row, grant_row))
        seen.add(agent_row.agent_id)
    return rows


def visible_agent_ids(user_email: str) -> Any:
    """Select directly usable agents without hydrating their definitions."""
    return _visible_agents_statement(user_email).with_only_columns(Agent.agent_id).order_by(None)


def _visible_agents_statement(user_email: str) -> Any:
    """One live visibility query, with owned agents first as in the public list."""
    return (
        select(Agent, AgentGrantRow)
        .outerjoin(
            AgentGrantRow,
            sa.and_(
                AgentGrantRow.agent_id == Agent.agent_id,
                Agent.owner_email != user_email,
                AgentGrantRow.grantee_type == "user",
                AgentGrantRow.grantee_user_email == user_email,
                AgentGrantRow.revoked_at.is_(None),
            ),
        )
        .where(sa.or_(Agent.owner_email == user_email, AgentGrantRow.grant_id.is_not(None)))
        .order_by(
            sa.case((Agent.owner_email == user_email, 0), else_=1),
            Agent.updated_at.desc(),
            Agent.agent_id.asc(),
        )
    )


async def get_active_agent_grant(
    session: AsyncSession,
    agent_id: str,
    grantee_user_email: str,
) -> AgentGrantRow | None:
    """Return the active user grant for an agent and grantee email."""

    result = await session.execute(
        select(AgentGrantRow)
        .where(AgentGrantRow.agent_id == agent_id)
        .where(AgentGrantRow.grantee_type == "user")
        .where(AgentGrantRow.grantee_user_email == grantee_user_email)
        .where(AgentGrantRow.revoked_at.is_(None))
        .order_by(AgentGrantRow.granted_at.desc(), AgentGrantRow.grant_id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def list_agent_grants(session: AsyncSession, agent_id: str) -> list[AgentGrantRow]:
    """List active grants for an agent."""

    result = await session.execute(
        select(AgentGrantRow)
        .where(AgentGrantRow.agent_id == agent_id)
        .where(AgentGrantRow.revoked_at.is_(None))
        .order_by(AgentGrantRow.granted_at.desc(), AgentGrantRow.grant_id.asc())
    )
    return list(result.scalars().all())


async def get_agent_grant_for_user(
    session: AsyncSession,
    agent_id: str,
    grantee_user_email: str,
) -> AgentGrantRow | None:
    """Return the latest grant row for a user principal, including revoked grants."""

    result = await session.execute(
        select(AgentGrantRow)
        .where(AgentGrantRow.agent_id == agent_id)
        .where(AgentGrantRow.grantee_type == "user")
        .where(AgentGrantRow.grantee_user_email == grantee_user_email)
        .order_by(AgentGrantRow.granted_at.desc(), AgentGrantRow.grant_id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_agent_grant(session: AsyncSession, grant_id: str) -> AgentGrantRow | None:
    """Get a grant by ID."""

    result = await session.execute(select(AgentGrantRow).where(AgentGrantRow.grant_id == grant_id))
    return result.scalar_one_or_none()


async def create_agent_grant(
    session: AsyncSession,
    *,
    agent_id: str,
    grantee_user_email: str,
    executor_scope: str,
    granted_by: str,
    note: str | None = None,
) -> AgentGrantRow:
    """Create an agent-sharing grant."""

    row = AgentGrantRow(
        grant_id=f"grant_{uuid.uuid4().hex[:12]}",
        agent_id=agent_id,
        grantee_type="user",
        grantee_user_email=grantee_user_email,
        permission="use",
        executor_scope=executor_scope,
        granted_by=granted_by,
        note=note,
    )
    session.add(row)
    await session.flush()
    await _touch_sidebar_metadata_revision(session, row.grantee_user_email)
    return row


async def update_agent_grant(
    session: AsyncSession,
    grant_id: str,
    *,
    executor_scope: str | None = None,
    note: str | None = None,
    grantee_overrides: dict[str, Any] | None | object = _UNSET,
    revoked_at: datetime | None | object = _UNSET,
    granted_at: datetime | None | object = _UNSET,
    granted_by: str | None | object = _UNSET,
) -> AgentGrantRow | None:
    """Update mutable fields on an agent-sharing grant."""

    row = await get_agent_grant(session, grant_id)
    if row is None:
        return None
    if executor_scope is not None:
        row.executor_scope = executor_scope
    if note is not None:
        row.note = note
    if grantee_overrides is not _UNSET:
        row.grantee_overrides = cast(dict[str, Any] | None, grantee_overrides)
    if revoked_at is not _UNSET:
        row.revoked_at = cast(datetime | None, revoked_at)
    if granted_at is not _UNSET:
        if granted_at is None:
            raise ValueError("granted_at cannot be cleared")
        row.granted_at = cast(datetime, granted_at)
    if granted_by is not _UNSET:
        if granted_by is None:
            raise ValueError("granted_by cannot be cleared")
        row.granted_by = cast(str, granted_by)
    await session.flush()
    await _touch_sidebar_metadata_revision(session, row.grantee_user_email)
    return row


async def revoke_agent_grant(session: AsyncSession, grant_id: str) -> AgentGrantRow | None:
    """Soft-revoke an agent-sharing grant."""

    row = await get_agent_grant(session, grant_id)
    if row is None:
        return None
    row.revoked_at = datetime.now(UTC)
    await session.flush()
    await _touch_sidebar_metadata_revision(session, row.grantee_user_email)
    return row


async def create_agent(
    session: AsyncSession,
    *,
    agent_id: str,
    owner_email: str,
    name: str,
    display_name: str | None = None,
    description: str | None = None,
    system_prompt: str | None = None,
    personality: dict[str, Any] | None = None,
    skills: dict[str, Any] | None = None,
    tools: dict[str, Any] | None = None,
    permissions: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    capabilities: dict[str, Any] | None = None,
    agent_profiles: dict[str, Any] | None = None,
    default_agent_profile_id: str | None = None,
    execution: dict[str, Any] | None = None,
    avatar_url: str | None = None,
    avatar_image_id: str | None = None,
    agent_type: str = "primary",
    status: str = "draft",
) -> Agent:
    """Create an agent row."""
    row = Agent(
        agent_id=agent_id,
        owner_email=owner_email,
        name=name,
        display_name=display_name,
        description=description,
        system_prompt=system_prompt,
        personality=personality,
        skills=skills,
        tools=tools,
        permissions=permissions,
        llm_config=llm_config,
        capabilities=capabilities,
        agent_profiles=agent_profiles,
        default_agent_profile_id=default_agent_profile_id,
        execution=strip_retired_execution_settings(execution),
        avatar_url=avatar_url,
        avatar_image_id=avatar_image_id,
        agent_type=agent_type,
        status=status,
    )
    session.add(row)
    await session.flush()
    if agent_type == "primary":
        from cognis.store.app_channels import app_channel_id

        await create_channel_account(
            session,
            account_id=app_channel_id(owner_email, agent_id),
            user_email=owner_email,
            agent_id=agent_id,
            channel_type="web",
            display_name="Cognis app",
        )
    return row


async def update_agent(
    session: AsyncSession,
    agent_id: str,
    *,
    updates: dict[str, Any],
) -> bool:
    """Update mutable agent fields."""
    row = await get_agent(session, agent_id)
    if row is None:
        return False
    nullable_fields = {
        "display_name",
        "description",
        "system_prompt",
        "personality",
        "skills",
        "tools",
        "permissions",
        "llm_config",
        "capabilities",
        "agent_profiles",
        "default_agent_profile_id",
        "execution",
        "avatar_image_id",
    }
    for field_name, value in updates.items():
        if hasattr(row, field_name) and (value is not None or field_name in nullable_fields):
            if field_name == "execution":
                value = strip_retired_execution_settings(value)
            setattr(row, field_name, value)
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def update_agent_if_updated_at(
    session: AsyncSession,
    agent_id: str,
    *,
    expected_updated_at: datetime,
    updates: dict[str, Any],
) -> bool:
    """Atomically update an agent only when its revision has not changed."""

    values = {
        field_name: value for field_name, value in updates.items() if hasattr(Agent, field_name)
    }
    if "execution" in values:
        values["execution"] = strip_retired_execution_settings(values["execution"])
    values["updated_at"] = datetime.now(UTC)
    result = await session.execute(
        update(Agent)
        .where(Agent.agent_id == agent_id, Agent.updated_at == expected_updated_at)
        .values(**values)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def set_agent_status(session: AsyncSession, agent_id: str, status: str) -> bool:
    """Update an agent's lifecycle status."""
    row = await get_agent(session, agent_id)
    if row is None:
        return False
    row.status = status
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def get_system_agent_override(
    session: AsyncSession, *, owner_email: str, agent_id: str, for_update: bool = False
) -> SystemAgentOverride | None:
    """Return the per-user override for a shipped system agent.

    ``for_update`` locks the row until the caller's transaction ends.
    """

    query = select(SystemAgentOverride).where(
        SystemAgentOverride.owner_email == owner_email,
        SystemAgentOverride.agent_id == agent_id,
    )
    if for_update:
        query = query.with_for_update()
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def list_system_agent_overrides(
    session: AsyncSession, *, owner_email: str
) -> list[SystemAgentOverride]:
    """List all system-agent overrides for a user."""

    result = await session.execute(
        select(SystemAgentOverride).where(SystemAgentOverride.owner_email == owner_email)
    )
    return list(result.scalars().all())


async def upsert_system_agent_override(
    session: AsyncSession,
    *,
    owner_email: str,
    agent_id: str,
    disabled: bool | None = None,
    llm_config_override: dict[str, Any] | None = None,
    skills_override: dict[str, Any] | None = None,
    tools_override: dict[str, Any] | None = None,
    permissions_override: dict[str, Any] | None = None,
    execution_override: dict[str, Any] | None = None,
    agent_profiles_override: dict[str, Any] | None = None,
    default_agent_profile_id_override: str | None = None,
    create_only: bool = False,
) -> SystemAgentOverride:
    """Create or update a per-user system-agent override row.

    ``create_only`` always inserts, so a concurrent first insert fails on the
    owner/agent unique constraint instead of silently updating another row.
    """

    row = (
        None
        if create_only
        else await get_system_agent_override(session, owner_email=owner_email, agent_id=agent_id)
    )
    if row is None:
        row = SystemAgentOverride(
            override_id=f"sao_{uuid.uuid4().hex[:12]}",
            owner_email=owner_email,
            agent_id=agent_id,
        )
        session.add(row)
    if disabled is not None:
        row.disabled = disabled
    row.llm_config_override = llm_config_override
    row.skills_override = skills_override
    row.tools_override = tools_override
    row.permissions_override = permissions_override
    row.execution_override = execution_override
    row.agent_profiles_override = agent_profiles_override
    row.default_agent_profile_id_override = default_agent_profile_id_override
    row.updated_at = _utcnow()
    await session.flush()
    await _touch_sidebar_metadata_revision(session, owner_email)
    return row


async def delete_system_agent_override(
    session: AsyncSession, *, owner_email: str, agent_id: str
) -> bool:
    """Delete a per-user system-agent override row."""

    result = await session.execute(
        delete(SystemAgentOverride).where(
            SystemAgentOverride.owner_email == owner_email,
            SystemAgentOverride.agent_id == agent_id,
        )
    )
    await session.flush()
    deleted = int(getattr(result, "rowcount", 0) or 0) > 0
    if deleted:
        await _touch_sidebar_metadata_revision(session, owner_email)
    return deleted


async def list_secondary_bindings(session: AsyncSession, primary_agent_id: str) -> list[str]:
    """List secondary agent IDs bound to a primary agent."""
    result = await session.execute(
        select(AgentSecondaryBinding.secondary_agent_id).where(
            AgentSecondaryBinding.primary_agent_id == primary_agent_id
        )
    )
    return [row[0] for row in result.all()]


async def set_secondary_bindings(
    session: AsyncSession, primary_agent_id: str, secondary_agent_ids: list[str]
) -> None:
    """Replace all secondary agent bindings for a primary agent."""
    from sqlalchemy import delete

    await session.execute(
        delete(AgentSecondaryBinding).where(
            AgentSecondaryBinding.primary_agent_id == primary_agent_id
        )
    )
    for secondary_id in secondary_agent_ids:
        session.add(
            AgentSecondaryBinding(
                primary_agent_id=primary_agent_id,
                secondary_agent_id=secondary_id,
            )
        )
    await session.flush()


async def add_secondary_binding(
    session: AsyncSession, primary_agent_id: str, secondary_agent_id: str
) -> bool:
    """Add a single secondary agent binding. Returns False if already exists."""
    existing = await session.execute(
        select(AgentSecondaryBinding).where(
            AgentSecondaryBinding.primary_agent_id == primary_agent_id,
            AgentSecondaryBinding.secondary_agent_id == secondary_agent_id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        return False
    session.add(
        AgentSecondaryBinding(
            primary_agent_id=primary_agent_id,
            secondary_agent_id=secondary_agent_id,
        )
    )
    await session.flush()
    return True


async def remove_secondary_binding(
    session: AsyncSession, primary_agent_id: str, secondary_agent_id: str
) -> bool:
    """Remove a single secondary agent binding. Returns False if not found."""
    from sqlalchemy import delete

    result = await session.execute(
        delete(AgentSecondaryBinding).where(
            AgentSecondaryBinding.primary_agent_id == primary_agent_id,
            AgentSecondaryBinding.secondary_agent_id == secondary_agent_id,
        )
    )
    return _rowcount(result) > 0


async def get_llm_provider(session: AsyncSession, provider_id: str) -> LLMProvider | None:
    """Get an LLM provider by ID."""
    result = await session.execute(
        select(LLMProvider).where(LLMProvider.provider_id == provider_id)
    )
    return result.scalar_one_or_none()


async def get_visible_llm_provider(
    session: AsyncSession, provider_id: str, acting_user_email: str | None
) -> LLMProvider | None:
    """Get a provider only if it is visible to the acting user."""

    stmt = select(LLMProvider).where(
        LLMProvider.provider_id == provider_id,
    )
    if acting_user_email is not None:
        stmt = stmt.where(_visible_llm_provider_clause(acting_user_email))
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


# --- Conversations ---


async def create_project(
    session: AsyncSession,
    *,
    owner_email: str,
    name: str,
    description: str | None = None,
    instructions: str | None = None,
    default_workflow_id: str | None = None,
    avatar_image_id: str | None = None,
    avatar_url: str | None = None,
    metadata: dict[str, object] | None = None,
    project_id: str | None = None,
) -> ProjectRow:
    row = ProjectRow(
        project_id=project_id or f"proj_{uuid.uuid4().hex}",
        owner_email=owner_email,
        name=name,
        description=description,
        instructions=instructions,
        default_workflow_id=default_workflow_id,
        avatar_image_id=avatar_image_id,
        avatar_url=avatar_url,
        metadata_json=metadata or {},
    )
    session.add(row)
    await session.flush()
    return row


async def get_project(session: AsyncSession, project_id: str) -> ProjectRow | None:
    result = await session.execute(select(ProjectRow).where(ProjectRow.project_id == project_id))
    return result.scalar_one_or_none()


async def list_projects_for_user(
    session: AsyncSession,
    user_email: str,
    *,
    status: str | None = "active",
    query: str | None = None,
) -> list[ProjectRow]:
    grant_project_ids = select(ProjectGrantRow.project_id).where(
        ProjectGrantRow.grantee_type == "user",
        ProjectGrantRow.grantee_user_email == user_email,
        ProjectGrantRow.revoked_at.is_(None),
    )
    stmt = select(ProjectRow).where(
        sa.or_(ProjectRow.owner_email == user_email, ProjectRow.project_id.in_(grant_project_ids))
    )
    if status and status != "all":
        stmt = stmt.where(ProjectRow.status == status)
    if query:
        pattern = f"%{query}%"
        stmt = stmt.where(
            sa.or_(ProjectRow.name.ilike(pattern), ProjectRow.description.ilike(pattern))
        )
    result = await session.execute(
        stmt.order_by(ProjectRow.updated_at.desc(), ProjectRow.name.asc())
    )
    return list(result.scalars().all())


async def update_project(
    session: AsyncSession, project_id: str, **fields: Any
) -> ProjectRow | None:
    row = await get_project(session, project_id)
    if row is None:
        return None
    allowed = {
        "name",
        "description",
        "instructions",
        "default_workflow_id",
        "avatar_image_id",
        "avatar_url",
        "status",
    }
    for key, value in fields.items():
        if key == "metadata":
            row.metadata_json = value
        elif key in allowed:
            setattr(row, key, value)
    row.updated_at = _utcnow()
    await session.flush()
    return row


async def create_project_source(
    session: AsyncSession,
    *,
    project_id: str,
    name: str,
    local_path: str | None = None,
    remote_url: str | None = None,
    default_branch: str | None = None,
    credential_ref: str | None = None,
    instructions: str | None = None,
    metadata: dict[str, object] | None = None,
    source_id: str | None = None,
) -> ProjectSourceRow:
    row = ProjectSourceRow(
        source_id=source_id or f"psrc_{uuid.uuid4().hex}",
        project_id=project_id,
        name=name,
        local_path=local_path,
        remote_url=remote_url,
        default_branch=default_branch,
        credential_ref=credential_ref,
        instructions=instructions,
        metadata_json=metadata or {},
    )
    session.add(row)
    await session.flush()
    return row


async def list_project_sources(session: AsyncSession, project_id: str) -> list[ProjectSourceRow]:
    result = await session.execute(
        select(ProjectSourceRow)
        .where(ProjectSourceRow.project_id == project_id)
        .order_by(ProjectSourceRow.name.asc())
    )
    return list(result.scalars().all())


async def get_project_source(session: AsyncSession, source_id: str) -> ProjectSourceRow | None:
    result = await session.execute(
        select(ProjectSourceRow).where(ProjectSourceRow.source_id == source_id)
    )
    return result.scalar_one_or_none()


async def update_project_source(
    session: AsyncSession, source_id: str, **fields: Any
) -> ProjectSourceRow | None:
    row = await get_project_source(session, source_id)
    if row is None:
        return None
    for key, value in fields.items():
        if key == "metadata":
            row.metadata_json = value
        elif key in {
            "name",
            "local_path",
            "remote_url",
            "default_branch",
            "credential_ref",
            "instructions",
        }:
            setattr(row, key, value)
    row.updated_at = _utcnow()
    await session.flush()
    return row


async def delete_project_source(session: AsyncSession, source_id: str) -> bool:
    result = await session.execute(
        delete(ProjectSourceRow).where(ProjectSourceRow.source_id == source_id)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def attach_project_workflow(
    session: AsyncSession, project_id: str, workflow_id: str
) -> ProjectWorkflowRow:
    row = await session.get(
        ProjectWorkflowRow, {"project_id": project_id, "workflow_id": workflow_id}
    )
    if row is not None:
        return row
    row = ProjectWorkflowRow(project_id=project_id, workflow_id=workflow_id)
    session.add(row)
    await session.flush()
    return row


async def detach_project_workflow(session: AsyncSession, project_id: str, workflow_id: str) -> bool:
    result = await session.execute(
        delete(ProjectWorkflowRow).where(
            ProjectWorkflowRow.project_id == project_id,
            ProjectWorkflowRow.workflow_id == workflow_id,
        )
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def list_project_workflow_ids(session: AsyncSession, project_id: str) -> list[str]:
    result = await session.execute(
        select(ProjectWorkflowRow.workflow_id).where(ProjectWorkflowRow.project_id == project_id)
    )
    return [str(item) for item in result.scalars().all()]


async def list_bound_workflow_ids(session: AsyncSession) -> set[str]:
    result = await session.execute(select(ProjectWorkflowRow.workflow_id).distinct())
    return {str(item) for item in result.scalars().all()}


async def create_project_grant(
    session: AsyncSession,
    *,
    project_id: str,
    granted_by: str,
    grantee_type: str = "user",
    grantee_user_email: str | None = None,
    grantee_group_id: str | None = None,
    permission: str = "use",
    note: str | None = None,
) -> ProjectGrantRow:
    row = ProjectGrantRow(
        grant_id=f"pgrant_{uuid.uuid4().hex}",
        project_id=project_id,
        grantee_type=grantee_type,
        grantee_user_email=grantee_user_email,
        grantee_group_id=grantee_group_id,
        permission=permission,
        granted_by=granted_by,
        note=note,
    )
    session.add(row)
    await session.flush()
    return row


async def get_active_project_grant(
    session: AsyncSession,
    project_id: str,
    user_email: str,
) -> ProjectGrantRow | None:
    result = await session.execute(
        select(ProjectGrantRow).where(
            ProjectGrantRow.project_id == project_id,
            ProjectGrantRow.grantee_type == "user",
            ProjectGrantRow.grantee_user_email == user_email,
            ProjectGrantRow.revoked_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def list_project_grants(session: AsyncSession, project_id: str) -> list[ProjectGrantRow]:
    result = await session.execute(
        select(ProjectGrantRow)
        .where(ProjectGrantRow.project_id == project_id)
        .order_by(ProjectGrantRow.granted_at.desc())
    )
    return list(result.scalars().all())


async def get_project_grant(session: AsyncSession, grant_id: str) -> ProjectGrantRow | None:
    return await session.get(ProjectGrantRow, grant_id)


async def revoke_project_grant(session: AsyncSession, grant_id: str) -> bool:
    row = await session.get(ProjectGrantRow, grant_id)
    if row is None:
        return False
    row.revoked_at = _utcnow()
    await session.flush()
    return True


async def create_conversation(
    session: AsyncSession,
    user_email: str,
    agent_id: str,
    context_type: str,
    *,
    agent_profile_id: str | None = None,
    title: str | None = None,
    title_source: str = "unset",
    context_ref: str | None = None,
    context_data: dict[str, object] | None = None,
    memory_labels: dict[str, object] | None = None,
    conversation_id: str | None = None,
    project_id: str | None = None,
    visibility: str | None = None,
) -> Conversation:
    """Create a new conversation row without trusted lineage.

    A chat created in a project is shared with it unless ``visibility`` says
    otherwise.
    """

    if visibility is None:
        visibility = "project" if project_id else "private"

    from cognis.channels.constants import CHANNEL_TOOL_CONVERSATION_PREFIX

    if conversation_id and conversation_id.startswith(CHANNEL_TOOL_CONVERSATION_PREFIX):
        raise ValueError("Conversation ID uses a reserved internal namespace")
    now = _utcnow()
    conversation = Conversation(
        conversation_id=conversation_id or f"conv_{uuid.uuid4().hex}",
        user_email=user_email,
        agent_id=agent_id,
        agent_profile_id=agent_profile_id,
        title=title,
        title_source=title_source,
        context_type=context_type,
        context_ref=context_ref,
        project_id=project_id,
        visibility=visibility,
        context_data=context_data,
        lineage_kind=None,
        fork_source_conversation_id=None,
        fork_source_session_id=None,
        lineage_task_id=None,
        lineage_step_run_id=None,
        memory_labels=memory_labels,
        last_message_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def create_lineage_conversation(
    session: AsyncSession,
    user_email: str,
    agent_id: str,
    context_type: str,
    *,
    lineage: ConversationLineage,
    agent_profile_id: str | None = None,
    title: str | None = None,
    title_source: str = "unset",
    context_ref: str | None = None,
    context_data: dict[str, object] | None = None,
    memory_labels: dict[str, object] | None = None,
    conversation_id: str | None = None,
    project_id: str | None = None,
    visibility: str | None = None,
) -> Conversation:
    """Validate and create one canonical typed lineage edge in this transaction."""

    # Conversation precedes session, including implicit session FK locks in
    # concurrent TODO persistence. Refresh any identity-map entries after waiting.
    source_conversation = (
        await session.scalars(
            select(Conversation)
            .where(
                Conversation.conversation_id == lineage.source_conversation_id,
                Conversation.user_email == user_email,
                Conversation.status != "deleted",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    source_session = (
        await session.scalars(
            select(Session)
            .where(
                Session.session_id == lineage.source_session_id,
                Session.user_email == user_email,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if (
        source_session is None
        or source_conversation is None
        or source_session.conversation_id != source_conversation.conversation_id
    ):
        raise PermissionError("Conversation lineage source is not authorized")

    if lineage.kind != "conversation":
        task = (
            await session.scalars(
                select(Task)
                .where(
                    Task.task_id == lineage.task_id,
                    Task.created_by == user_email,
                )
                .with_for_update()
            )
        ).one_or_none()
        step = (
            await session.scalars(
                select(StepRun)
                .where(
                    StepRun.step_run_id == lineage.step_run_id,
                    StepRun.task_id == lineage.task_id,
                    StepRun.session_id == lineage.source_session_id,
                    StepRun.conversation_id == lineage.source_conversation_id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if task is None or step is None:
            raise PermissionError("Task lineage source is not authorized")

    now = _utcnow()
    conversation = Conversation(
        conversation_id=conversation_id or f"conv_{uuid.uuid4().hex}",
        user_email=user_email,
        agent_id=agent_id,
        agent_profile_id=agent_profile_id,
        title=title,
        title_source=title_source,
        context_type=context_type,
        context_ref=context_ref,
        project_id=project_id,
        # Forks keep the source's sharing choice unless the caller overrides it.
        visibility=visibility or source_conversation.visibility,
        context_data=context_data,
        lineage_kind=lineage.kind,
        fork_source_conversation_id=(
            lineage.source_conversation_id if lineage.kind == "conversation" else None
        ),
        fork_source_session_id=lineage.source_session_id,
        lineage_task_id=lineage.task_id,
        lineage_step_run_id=lineage.step_run_id,
        memory_labels=memory_labels,
        last_message_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def get_conversation(session: AsyncSession, conversation_id: str) -> Conversation | None:
    """Get a conversation by ID."""

    result = await session.execute(
        select(Conversation).where(Conversation.conversation_id == conversation_id)
    )
    return result.scalar_one_or_none()


async def get_conversation_for_update(
    session: AsyncSession, conversation_id: str
) -> Conversation | None:
    """Return and lock one conversation for a transaction-scoped mutation."""

    result = await session.execute(
        select(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .with_for_update()
    )
    return result.scalar_one_or_none()


async def list_conversations_with_goal_status(
    session: AsyncSession, *, user_email: str, statuses: list[str]
) -> list[Conversation]:
    """Return the user's active conversations whose ``/goal`` record has a listed status.

    Not capped: expiry is checked by the caller, and a cap applied first could
    hide unexpired goals behind expired ones.
    """

    result = await session.execute(
        select(Conversation)
        .where(Conversation.user_email == user_email)
        .where(Conversation.status == "active")
        .where(Conversation.context_data[("goal", "status")].as_string().in_(statuses))
        .order_by(Conversation.updated_at.desc())
    )
    return list(result.scalars().all())


async def get_chat_client_transaction(
    session: AsyncSession,
    *,
    conversation_id: str,
    principal_id: str,
    client_txn_id: str,
    operation: str,
) -> ChatClientTransactionRow | None:
    """Return a Chat v2 client transaction by its idempotency key."""

    result = await session.execute(
        select(ChatClientTransactionRow).where(
            ChatClientTransactionRow.conversation_id == conversation_id,
            ChatClientTransactionRow.principal_id == principal_id,
            ChatClientTransactionRow.client_txn_id == client_txn_id,
            ChatClientTransactionRow.operation == operation,
        )
    )
    return result.scalar_one_or_none()


async def claim_chat_client_transaction(
    session: AsyncSession,
    *,
    conversation_id: str,
    principal_id: str,
    client_txn_id: str,
    operation: str,
    payload_hash: str,
) -> tuple[ChatClientTransactionRow, bool]:
    """Claim a Chat v2 client transaction before executing side effects.

    Returns ``(row, created)``. A duplicate concurrent claim rolls back the
    failed INSERT and returns the already-existing row.
    """

    row = ChatClientTransactionRow(
        conversation_id=conversation_id,
        principal_id=principal_id,
        client_txn_id=client_txn_id,
        operation=operation,
        payload_hash=payload_hash,
        status="pending",
    )
    session.add(row)
    try:
        await session.flush()
        return row, True
    except IntegrityError:
        await session.rollback()
        existing = await get_chat_client_transaction(
            session,
            conversation_id=conversation_id,
            principal_id=principal_id,
            client_txn_id=client_txn_id,
            operation=operation,
        )
        if existing is None:
            raise
        return existing, False


async def complete_chat_client_transaction(
    session: AsyncSession,
    row: ChatClientTransactionRow,
    *,
    status: str,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> ChatClientTransactionRow:
    """Persist the final visible result for a Chat v2 client transaction."""

    row.status = status
    row.result = result
    row.error = error
    row.updated_at = _utcnow()
    row.completed_at = row.updated_at
    await session.flush()
    return row


async def get_conversation_channel_route(
    session: AsyncSession,
    conversation_id: str,
) -> tuple[str, str, str, str | None, str] | None:
    """Resolve stored channel routing metadata for a conversation.

    Returns ``(channel_type, account_id, chat_id, thread_id, user_email)``
    or ``None`` when the conversation is not channel-bound.
    """

    row = await get_conversation(session, conversation_id)
    if row is None or row.context_type in {"web", "api"}:
        return None

    platform_data = row.context_data or {}
    channel_type = platform_data.get("channel_type")
    account_id = platform_data.get("account_id")
    chat_id = platform_data.get("chat_id")
    thread_id = platform_data.get("thread_id")

    if not all([channel_type, account_id, chat_id]):
        if row.context_ref and ":" in row.context_ref:
            parts = row.context_ref.split(":", 3)
            if len(parts) >= 3:
                channel_type = parts[0]
                account_id = parts[1]
                chat_id = parts[2]
                thread_id = parts[3] if len(parts) > 3 else None
            else:
                return None
        else:
            return None

    return (
        str(channel_type),
        str(account_id),
        str(chat_id),
        str(thread_id) if thread_id else None,
        row.user_email,
    )


AUTO_RECAP_ENABLED_STATE_KEY = "chat.auto_recap_enabled"


async def list_recent_web_recap_candidates(
    session: AsyncSession,
    *,
    since: datetime,
    until: datetime,
    limit: int = 200,
    offset: int = 0,
) -> list[tuple[str, datetime, datetime | None]]:
    """Find recently settled web chats with auto-recap enabled.

    The auto-recap toggle timestamp guards against backfilling chats that
    were already idle when enabled. Content/marker checks remain in Intaris.
    """
    recap_enablement = aliased(UserUiState)
    rows = await session.execute(
        select(
            Conversation.conversation_id,
            Conversation.last_message_at,
            recap_enablement.updated_at,
        )
        .outerjoin(
            UserUiState,
            (Conversation.user_email == UserUiState.user_email)
            & (UserUiState.key == "ui.preferences"),
        )
        .outerjoin(
            recap_enablement,
            (Conversation.user_email == recap_enablement.user_email)
            & (recap_enablement.key == AUTO_RECAP_ENABLED_STATE_KEY),
        )
        .where(
            Conversation.status == "active",
            Conversation.context_type == "web",
            Conversation.active_session_id.is_not(None),
            Conversation.last_message_at >= since,
            Conversation.last_message_at <= until,
            func.coalesce(UserUiState.value["chat"]["auto_recap"].as_boolean(), True).is_(True),
        )
        .order_by(Conversation.last_message_at.desc(), Conversation.conversation_id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [
        (conversation_id, activity_at, enabled_at)
        for conversation_id, activity_at, enabled_at in rows
    ]


async def list_conversations(
    session: AsyncSession,
    user_email: str,
    *,
    context_type: str | None = None,
    context_types: list[str] | None = None,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    status: str = "active",
    project_id: str | None = None,
    include_agent_direct: bool = True,
    cursor_id: str | None = None,
    changed_since: datetime | None = None,
    title_query: str | None = None,
    waiting_candidates: bool = False,
    topic_only: bool = False,
    include_shared: bool = False,
    limit: int | None = None,
) -> list[Conversation]:
    """List conversations for a user, optionally filtered by context type and agent.

    Ordered by the latest accepted conversation activity. Conversations with
    no messages fall back to creation time and deterministic ID ordering.
    When ``cursor_id`` and ``limit`` are provided, pagination is applied in SQL
    before hydration so callers can avoid loading the full conversation set.
    """
    ordering_activity = (
        sa.func.coalesce(Conversation.last_message_at, Conversation.created_at)
        if waiting_candidates
        else Conversation.last_message_at
    )
    filters = conversation_list_filters(
        user_email,
        context_type=context_type,
        context_types=context_types,
        agent_id=agent_id,
        agent_ids=agent_ids,
        status=status,
        project_id=project_id,
        include_agent_direct=include_agent_direct,
        include_task_execution=not waiting_candidates,
    )
    if waiting_candidates:
        filters.append(conversation_waiting_candidate_clause(user_email))
    if include_shared and not waiting_candidates and status not in ("starred", "task"):
        from cognis.store.project_queries import shared_conversation_clause

        filters[0] = sa.or_(
            Conversation.user_email == user_email, shared_conversation_clause(user_email)
        )
    if topic_only:
        filters.append(topic_conversation_clause())
    query = (
        select(Conversation)
        .where(*filters)
        .order_by(
            ordering_activity.desc(),
            Conversation.created_at.desc(),
            Conversation.conversation_id.asc(),
        )
    )
    normalized_title_query = (title_query or "").strip()
    if normalized_title_query:
        display_title = sa.func.coalesce(
            sa.func.nullif(sa.func.trim(Conversation.title), ""),
            "Untitled conversation",
        )
        query = query.where(
            sa.or_(
                display_title.icontains(normalized_title_query, autoescape=True),
                Conversation.conversation_id.icontains(normalized_title_query, autoescape=True),
                Conversation.agent_id.icontains(normalized_title_query, autoescape=True),
            )
        )
    if changed_since is not None:
        query = query.where(Conversation.updated_at > changed_since)

    if cursor_id:
        cursor_result = await session.execute(
            select(
                Conversation.conversation_id,
                ordering_activity.label("ordering_activity"),
                Conversation.created_at,
            ).where(*filters, Conversation.conversation_id == cursor_id)
        )
        cursor_row = cursor_result.one_or_none()
        if include_shared and cursor_row is None:
            # Do not restart at page one after membership/visibility revocation.
            return []
        if cursor_row is not None:
            _cursor_id, cursor_activity, cursor_created_at = cursor_row
            query = query.where(
                sa.or_(
                    ordering_activity < cursor_activity,
                    sa.and_(
                        ordering_activity == cursor_activity,
                        Conversation.created_at < cursor_created_at,
                    ),
                    sa.and_(
                        ordering_activity == cursor_activity,
                        Conversation.created_at == cursor_created_at,
                        Conversation.conversation_id > cursor_id,
                    ),
                )
            )

    if limit is not None:
        query = query.limit(limit)

    result = await session.execute(query)
    return list(result.scalars().all())


async def list_sidebar_tombstone_conversation_ids(
    session: AsyncSession,
    user_email: str,
    *,
    changed_since: datetime,
    context_type: str | None = None,
    context_types: list[str] | None = None,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    status: str = "active",
    project_id: str | None = None,
    include_agent_direct: bool = False,
) -> list[str]:
    """Return conversations changed since a sidebar cursor but no longer visible."""
    from cognis.store.hook_visibility import internal_hook_conversation_clause

    filters = _conversation_scope_filters(
        user_email,
        context_type=context_type,
        context_types=context_types,
        agent_id=agent_id,
        agent_ids=agent_ids,
        project_id=project_id,
        include_agent_direct=include_agent_direct,
        status=status,
        include_internal=True,
    )
    visible_clause = _conversation_status_clause(status)
    result = await session.execute(
        select(Conversation.conversation_id)
        .where(*filters)
        .where(
            sa.or_(
                sa.and_(Conversation.updated_at > changed_since, sa.not_(visible_clause)),
                internal_hook_conversation_clause(),
            )
        )
        .order_by(Conversation.updated_at.asc(), Conversation.conversation_id.asc())
    )
    return [str(conversation_id) for conversation_id in result.scalars().all()]


async def list_conversation_context_types(
    session: AsyncSession,
    user_email: str,
    *,
    status: str = "active",
    include_agent_direct: bool = False,
) -> list[str]:
    """Return distinct conversation context types for sidebar filter projection."""

    filters = conversation_list_filters(
        user_email,
        status=status,
        include_agent_direct=include_agent_direct,
    )

    result = await session.execute(
        select(Conversation.context_type)
        .where(*filters)
        .distinct()
        .order_by(Conversation.context_type.asc())
    )
    return [
        str(context_type).lower()
        for context_type in result.scalars().all()
        if context_type is not None
    ]


async def list_sessions_by_ids(
    session: AsyncSession,
    session_ids: list[str],
) -> dict[str, Session]:
    """Return session rows keyed by session ID."""

    ids = sorted({session_id for session_id in session_ids if session_id})
    if not ids:
        return {}
    result = await session.execute(select(Session).where(Session.session_id.in_(ids)))
    return {row.session_id: row for row in result.scalars().all()}


async def list_pending_notification_types_by_conversation(
    session: AsyncSession,
    user_email: str,
    conversation_ids: list[str],
) -> dict[str, list[str]]:
    """Return pending notification types keyed by conversation ID."""

    ids = sorted({conversation_id for conversation_id in conversation_ids if conversation_id})
    if not ids:
        return {}
    result = await session.execute(
        select(NotificationRow)
        .where(NotificationRow.user_email == user_email)
        .where(NotificationRow.conversation_id.in_(ids))
        .where(NotificationRow.status == "pending")
        .where(NotificationRow.notification_type != "agent_question")
        .order_by(NotificationRow.created_at.asc(), NotificationRow.notification_id.asc())
    )
    pending: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}
    from cognis.store.notification_expiry import notification_is_expired

    now = datetime.now(UTC)
    for row in result.scalars():
        if notification_is_expired(row, now=now):
            continue
        conversation_id, notification_type = row.conversation_id, row.notification_type
        type_seen = seen.setdefault(conversation_id, set())
        if notification_type in type_seen:
            continue
        type_seen.add(notification_type)
        pending.setdefault(conversation_id, []).append(notification_type)
    return pending


async def get_latest_active_conversation_for_agent(
    session: AsyncSession,
    user_email: str,
    agent_id: str,
    *,
    context_type: str | None = None,
    include_agent_direct: bool = False,
) -> Conversation | None:
    """Return the most recent active conversation for one user/agent pair.

    When *context_type* is provided the query is further narrowed to
    conversations with a matching ``context_type`` column.
    """

    ordering_activity = Conversation.last_message_at
    query = (
        select(Conversation)
        .where(Conversation.user_email == user_email)
        .where(Conversation.agent_id == agent_id)
        .where(Conversation.status == "active")
    )
    if context_type is not None:
        query = query.where(Conversation.context_type == context_type)
    if not include_agent_direct:
        query = query.where(_exclude_agent_direct_clause())
    query = query.order_by(
        ordering_activity.desc(),
        Conversation.created_at.desc(),
        Conversation.conversation_id.asc(),
    ).limit(1)
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def get_agent_direct_conversation(
    session: AsyncSession,
    user_email: str,
    agent_id: str,
) -> Conversation | None:
    """Return the active sticky web direct chat for one user/agent pair."""

    has_sessions = (
        select(sa.literal(1))
        .where(Session.conversation_id == Conversation.conversation_id)
        .limit(1)
        .exists()
    )
    result = await session.execute(
        select(Conversation)
        .where(Conversation.user_email == user_email)
        .where(Conversation.agent_id == agent_id)
        .where(Conversation.status == "active")
        .where(_agent_direct_clause(user_email, agent_id))
        .order_by(
            case((has_sessions, 1), else_=0).desc(),
            sa.func.coalesce(
                Conversation.last_message_at, Conversation.updated_at, Conversation.created_at
            ).desc(),
            Conversation.created_at.desc(),
            Conversation.conversation_id.asc(),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def list_agent_direct_conversations(
    session: AsyncSession,
    user_email: str,
    agent_ids: list[str],
) -> dict[str, Conversation]:
    """Return the active sticky web direct chat for each requested agent."""

    ids = sorted({agent_id for agent_id in agent_ids if agent_id})
    if not ids:
        return {}

    has_sessions = (
        select(sa.literal(1))
        .where(Session.conversation_id == Conversation.conversation_id)
        .limit(1)
        .exists()
    )
    ranked = (
        select(
            Conversation.conversation_id.label("conversation_id"),
            sa.func.row_number()
            .over(
                partition_by=Conversation.agent_id,
                order_by=(
                    case((has_sessions, 1), else_=0).desc(),
                    Conversation.last_message_at.desc(),
                    Conversation.updated_at.desc(),
                    Conversation.created_at.desc(),
                    Conversation.conversation_id.asc(),
                ),
            )
            .label("rank"),
        )
        .where(Conversation.user_email == user_email)
        .where(Conversation.agent_id.in_(ids))
        .where(Conversation.status == "active")
        .where(
            sa.or_(
                Conversation.context_ref.in_(
                    [agent_direct_context_ref(user_email, agent_id) for agent_id in ids]
                ),
                sa.and_(
                    Conversation.context_type == "web",
                    Conversation.context_data["kind"].as_string() == "agent_direct",
                ),
            )
        )
        .subquery()
    )
    result = await session.execute(
        select(Conversation)
        .join(ranked, ranked.c.conversation_id == Conversation.conversation_id)
        .where(ranked.c.rank == 1)
    )
    return {row.agent_id: row for row in result.scalars().all()}


async def list_agent_direct_chat_rows(
    session: AsyncSession,
    user_email: str,
    *,
    agent_ids: list[str] | None = None,
    changed_since: datetime | None = None,
) -> list[tuple[Agent, Conversation]]:
    """Return visible direct chats and agents without scanning all visible agents."""

    ids = sorted({agent_id for agent_id in (agent_ids or []) if agent_id})
    has_sessions = (
        select(sa.literal(1))
        .where(Session.conversation_id == Conversation.conversation_id)
        .limit(1)
        .exists()
    )
    ranked_query = select(
        Conversation.conversation_id.label("conversation_id"),
        sa.func.row_number()
        .over(
            partition_by=Conversation.agent_id,
            order_by=(
                case((has_sessions, 1), else_=0).desc(),
                Conversation.last_message_at.desc(),
                Conversation.updated_at.desc(),
                Conversation.created_at.desc(),
                Conversation.conversation_id.asc(),
            ),
        )
        .label("rank"),
    ).where(
        Conversation.user_email == user_email,
        Conversation.status == "active",
        Conversation.context_type == "web",
        sa.or_(
            Conversation.context_data["kind"].as_string() == "agent_direct",
            Conversation.context_ref
            == sa.literal(f"web:agent_direct:{user_email}:") + Conversation.agent_id,
        ),
    )
    if ids:
        ranked_query = ranked_query.where(Conversation.agent_id.in_(ids))
    ranked = ranked_query.subquery()
    visible_grant = (
        select(sa.literal(1))
        .where(
            AgentGrantRow.agent_id == Agent.agent_id,
            AgentGrantRow.grantee_type == "user",
            AgentGrantRow.grantee_user_email == user_email,
            AgentGrantRow.revoked_at.is_(None),
        )
        .exists()
    )
    query = (
        select(Agent, Conversation)
        .join(ranked, ranked.c.conversation_id == Conversation.conversation_id)
        .join(Agent, Agent.agent_id == Conversation.agent_id)
        .where(
            ranked.c.rank == 1,
            Agent.agent_type == "primary",
            Agent.status == "active",
            sa.or_(Agent.owner_email == user_email, visible_grant),
        )
    )
    if changed_since is not None:
        query = query.where(Conversation.updated_at > changed_since)
    result = await session.execute(query)
    return [(agent, conversation) for agent, conversation in result.all()]


async def sidebar_background_work_changed_since(
    session: AsyncSession,
    *,
    user_email: str,
    changed_since: datetime,
) -> bool:
    """Return whether any source backing background work changed after a cursor."""

    changed = sa.union_all(
        select(sa.literal(1)).where(
            ManagedConversationLink.user_email == user_email,
            ManagedConversationLink.updated_at > changed_since,
        ),
        select(sa.literal(1))
        .select_from(DirectTurnRequestRow)
        .join(
            ManagedConversationLink,
            ManagedConversationLink.target_conversation_id == DirectTurnRequestRow.conversation_id,
        )
        .where(
            ManagedConversationLink.user_email == user_email,
            DirectTurnRequestRow.updated_at > changed_since,
        ),
        select(sa.literal(1)).where(
            Session.user_email == user_email,
            Session.parent_session_id.is_not(None),
            Session.updated_at > changed_since,
            _not_internal_child_clause(),
        ),
        select(sa.literal(1))
        .select_from(Conversation)
        .join(
            ManagedConversationLink,
            ManagedConversationLink.target_conversation_id == Conversation.conversation_id,
        )
        .where(
            ManagedConversationLink.user_email == user_email,
            Conversation.updated_at > changed_since,
        ),
        select(sa.literal(1))
        .select_from(ConversationTodo)
        .join(Conversation, Conversation.conversation_id == ConversationTodo.conversation_id)
        .where(
            Conversation.user_email == user_email,
            ConversationTodo.updated_at > changed_since,
        ),
        select(sa.literal(1))
        .select_from(SessionTodo)
        .join(Session, Session.session_id == SessionTodo.session_id)
        .where(
            Session.user_email == user_email,
            SessionTodo.updated_at > changed_since,
        ),
    ).limit(1)
    return (await session.execute(changed)).first() is not None


async def sidebar_metadata_changed_since(
    session: AsyncSession,
    *,
    user_email: str,
    changed_since: datetime,
    status: str,
) -> bool:
    """Return whether omitted sidebar agent or context metadata may be stale."""

    active_grant = (
        select(sa.literal(1))
        .where(
            AgentGrantRow.agent_id == Agent.agent_id,
            AgentGrantRow.grantee_type == "user",
            AgentGrantRow.grantee_user_email == user_email,
            AgentGrantRow.revoked_at.is_(None),
        )
        .exists()
    )
    context_scope = _conversation_scope_filters(
        user_email,
        status=status,
        include_agent_direct=False,
    )
    context_visible = _conversation_status_clause(status)
    changed = sa.union_all(
        select(sa.literal(1)).where(
            Agent.updated_at > changed_since,
            sa.or_(Agent.owner_email == user_email, active_grant),
        ),
        select(sa.literal(1)).where(
            AgentGrantRow.grantee_type == "user",
            AgentGrantRow.grantee_user_email == user_email,
            sa.or_(
                AgentGrantRow.granted_at > changed_since,
                AgentGrantRow.revoked_at > changed_since,
            ),
        ),
        select(sa.literal(1)).where(
            SystemAgentOverride.owner_email == user_email,
            SystemAgentOverride.updated_at > changed_since,
        ),
        select(sa.literal(1)).where(
            UserUiState.user_email == user_email,
            UserUiState.key == _SIDEBAR_METADATA_REVISION_KEY,
            UserUiState.updated_at > changed_since,
        ),
        select(sa.literal(1)).where(
            *conversation_list_filters(
                user_email,
                status=status,
                include_agent_direct=False,
            ),
            Conversation.created_at > changed_since,
        ),
        select(sa.literal(1)).where(
            *context_scope,
            Conversation.updated_at > changed_since,
            sa.not_(context_visible),
        ),
    ).limit(1)
    return (await session.execute(changed)).first() is not None


async def create_managed_conversation_link(
    session: AsyncSession,
    *,
    link_id: str | None = None,
    user_email: str,
    controller_agent_id: str,
    controller_conversation_id: str,
    controller_session_id: str,
    target_agent_id: str,
    target_conversation_id: str,
    target_session_id: str,
    title: str,
    target_agent_profile_id: str | None = None,
    parent_link_id: str | None = None,
    root_link_id: str | None = None,
    depth: int = 1,
    depth_limit: int = 1,
    turn_state: str = "idle",
    active_turn_id: str | None = None,
    notify_on_completion: bool = False,
    handoff_state: str | None = None,
    handoff_target_turn_id: str | None = None,
    handoff_controller_session_id: str | None = None,
    handoff_controller_turn_id: str | None = None,
    handoff_tool_call_id: str | None = None,
    kind: str = "agent",
    completion_policy: str = "turn",
    owner_epoch: int = 1,
    creation_policy_snapshot: dict[str, Any] | None = None,
) -> ManagedConversationLink:
    """Create a durable controller-to-target managed conversation link."""

    if parent_link_id is not None:
        parent = await get_managed_conversation_link(
            session,
            parent_link_id,
            user_email=user_email,
            for_update=True,
        )
        if parent is None or int(parent.depth or 1) >= int(parent.depth_limit or 1):
            raise ValueError("Maximum managed-conversation depth reached.")
        if (
            controller_agent_id != parent.target_agent_id
            or controller_conversation_id != parent.target_conversation_id
        ):
            raise ValueError("Nested managed-conversation controller does not own the parent link.")
        ancestry = await get_managed_conversation_ancestry(session, parent, user_email=user_email)
        ancestor_agent_ids = {item.target_agent_id for item in ancestry}
        ancestor_agent_ids.add(ancestry[-1].controller_agent_id)
        if target_agent_id in ancestor_agent_ids:
            raise ValueError("Target agent already appears in managed ancestry.")
        expected_root = parent.root_link_id or parent.link_id
        if root_link_id != expected_root or depth != int(parent.depth or 1) + 1:
            raise ValueError("Managed-conversation lineage is inconsistent.")
        if depth_limit != int(parent.depth_limit or 1):
            raise ValueError("Managed-conversation depth limit is inconsistent.")
    elif depth != 1 or root_link_id is not None or depth_limit not in {1, 2}:
        raise ValueError("Root managed-conversation lineage is inconsistent.")

    row = ManagedConversationLink(
        **({"link_id": link_id} if link_id is not None else {}),
        user_email=user_email,
        controller_agent_id=controller_agent_id,
        controller_conversation_id=controller_conversation_id,
        controller_session_id=controller_session_id,
        target_agent_id=target_agent_id,
        target_agent_profile_id=target_agent_profile_id,
        parent_link_id=parent_link_id,
        root_link_id=root_link_id,
        depth=depth,
        depth_limit=depth_limit,
        target_conversation_id=target_conversation_id,
        target_session_id=target_session_id,
        title=title,
        kind=kind,
        completion_policy=completion_policy,
        owner_epoch=owner_epoch,
        creation_policy_snapshot=creation_policy_snapshot,
        conversation_state="open",
        turn_state=turn_state,
        active_turn_id=active_turn_id,
        notify_on_completion=notify_on_completion,
        handoff_state=handoff_state,
        handoff_target_turn_id=handoff_target_turn_id,
        handoff_controller_session_id=handoff_controller_session_id,
        handoff_controller_turn_id=handoff_controller_turn_id,
        handoff_tool_call_id=handoff_tool_call_id,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    if row.root_link_id is None:
        row.root_link_id = row.link_id
        await session.flush()
        await session.refresh(row)
    return row


async def get_managed_conversation_ancestry(
    session: AsyncSession,
    link: ManagedConversationLink,
    *,
    user_email: str,
    max_hops: int = 2,
) -> list[ManagedConversationLink]:
    """Return the link and its parents, rejecting malformed or cross-user lineage."""

    if link.depth < 1 or not link.root_link_id:
        raise ValueError("Managed conversation lineage is invalid.")
    ancestry = [link]
    visited = {link.link_id}
    current = link
    for _ in range(max_hops):
        if current.parent_link_id is None:
            break
        parent = await get_managed_conversation_link(
            session, current.parent_link_id, user_email=user_email
        )
        if parent is None or parent.link_id in visited:
            raise ValueError("Managed conversation lineage is invalid.")
        if (
            parent.target_conversation_id != current.controller_conversation_id
            or parent.target_agent_id != current.controller_agent_id
            or parent.root_link_id != current.root_link_id
            or parent.depth != current.depth - 1
        ):
            raise ValueError("Managed conversation lineage is invalid.")
        ancestry.append(parent)
        visited.add(parent.link_id)
        current = parent
    if current.parent_link_id is not None:
        raise ValueError("Managed conversation lineage exceeds the supported depth.")
    if current.depth != 1 or current.root_link_id != current.link_id or link.depth != len(ancestry):
        raise ValueError("Managed conversation lineage is invalid.")
    return ancestry


async def get_managed_conversation_link(
    session: AsyncSession,
    link_id: str,
    *,
    user_email: str | None = None,
    for_update: bool = False,
) -> ManagedConversationLink | None:
    """Return a managed conversation link by ID."""

    query = select(ManagedConversationLink).where(ManagedConversationLink.link_id == link_id)
    if user_email is not None:
        query = query.where(ManagedConversationLink.user_email == user_email)
    if for_update:
        query = query.with_for_update()
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def resolve_managed_conversation_target_id(
    session: AsyncSession,
    reference: str,
    *,
    user_email: str,
) -> str:
    """Return the target conversation ID for a link ID or target conversation ID.

    A reference that is not a link ID of this user is returned unchanged, so the
    caller's target-conversation lookup and ownership check decide whether it exists.
    """

    link = await get_managed_conversation_link(session, reference, user_email=user_email)
    return link.target_conversation_id if link is not None else reference


async def get_managed_conversation_link_for_target(
    session: AsyncSession,
    target_conversation_id: str,
    *,
    user_email: str | None = None,
) -> ManagedConversationLink | None:
    """Return the latest managed conversation link for a target conversation."""

    query = (
        select(ManagedConversationLink)
        .where(ManagedConversationLink.target_conversation_id == target_conversation_id)
        .order_by(ManagedConversationLink.created_at.desc(), ManagedConversationLink.link_id.asc())
        .limit(1)
    )
    if user_email is not None:
        query = query.where(ManagedConversationLink.user_email == user_email)
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def list_managed_conversation_links_for_targets(
    session: AsyncSession,
    target_conversation_ids: list[str],
    *,
    user_email: str | None = None,
) -> dict[str, ManagedConversationLink]:
    """Return managed conversation links keyed by target conversation ID."""

    ids = sorted(
        {conversation_id for conversation_id in target_conversation_ids if conversation_id}
    )
    if not ids:
        return {}
    query = select(ManagedConversationLink).where(
        ManagedConversationLink.target_conversation_id.in_(ids)
    )
    if user_email is not None:
        query = query.where(ManagedConversationLink.user_email == user_email)
    result = await session.execute(
        query.order_by(
            ManagedConversationLink.target_conversation_id.asc(),
            ManagedConversationLink.created_at.desc(),
            ManagedConversationLink.link_id.asc(),
        )
    )
    links: dict[str, ManagedConversationLink] = {}
    for row in result.scalars().all():
        links.setdefault(row.target_conversation_id, row)
    return links


async def list_managed_conversation_links(
    session: AsyncSession,
    *,
    user_email: str,
    controller_agent_id: str | None = None,
    controller_conversation_id: str | None = None,
    controller_session_id: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    limit: int = 25,
) -> list[ManagedConversationLink]:
    """List managed conversation links for one user."""

    query = select(ManagedConversationLink).where(ManagedConversationLink.user_email == user_email)
    if controller_agent_id is not None:
        query = query.where(ManagedConversationLink.controller_agent_id == controller_agent_id)
    if controller_conversation_id is not None:
        query = query.where(
            ManagedConversationLink.controller_conversation_id == controller_conversation_id
        )
    if controller_session_id is not None:
        # A controller step session keeps the links it created before compaction.
        query = query.where(
            ManagedConversationLink.controller_session_id.in_(
                await compaction_session_lineage(session, controller_session_id)
            )
        )
    if kind is not None:
        query = query.where(ManagedConversationLink.kind == kind)
    if status is not None and status != "all":
        query = query.where(
            sa.or_(
                ManagedConversationLink.conversation_state == status,
                ManagedConversationLink.turn_state == status,
            )
        )
    query = query.order_by(
        ManagedConversationLink.updated_at.desc(),
        ManagedConversationLink.created_at.desc(),
    ).limit(max(1, min(limit, 100)))
    result = await session.execute(query)
    return list(result.scalars().all())


async def list_active_managed_conversation_links_for_controller_session(
    session: AsyncSession,
    *,
    user_email: str,
    controller_session_id: str,
) -> list[ManagedConversationLink]:
    """Return managed child turns that still block one controller session.

    The session may be named by a record bound before a compaction; links
    created anywhere in its compaction lineage count.
    """

    lineage = await compaction_session_lineage(
        session, await latest_compaction_successor(session, controller_session_id)
    )
    result = await session.execute(
        select(ManagedConversationLink)
        .where(
            ManagedConversationLink.user_email == user_email,
            ManagedConversationLink.controller_session_id.in_(lineage),
            ManagedConversationLink.conversation_state == "open",
            sa.or_(
                ManagedConversationLink.turn_state.in_(("queued", "running")),
                ManagedConversationLink.active_turn_id.is_not(None),
            ),
        )
        .order_by(
            ManagedConversationLink.updated_at.asc(),
            ManagedConversationLink.created_at.asc(),
        )
    )
    return list(result.scalars().all())


async def list_managed_conversation_links_in_active_scope(
    session: AsyncSession,
    *,
    user_email: str,
    controller_conversation_id: str,
    status: str | None = None,
    limit: int = 25,
) -> list[ManagedConversationLink]:
    """List managed links whose controller origin is in the active activity scope."""

    origin_session = _ORIGIN_SESSION
    active_session = _ACTIVE_SESSION
    query = (
        select(ManagedConversationLink)
        .join(
            Conversation,
            Conversation.conversation_id == ManagedConversationLink.controller_conversation_id,
        )
        .join(
            origin_session,
            origin_session.session_id == ManagedConversationLink.controller_session_id,
        )
        .join(active_session, active_session.session_id == Conversation.active_session_id)
        .where(
            ManagedConversationLink.user_email == user_email,
            ManagedConversationLink.controller_conversation_id == controller_conversation_id,
            origin_session.activity_scope_id == active_session.activity_scope_id,
        )
    )
    if status is not None and status != "all":
        query = query.where(
            sa.or_(
                ManagedConversationLink.conversation_state == status,
                ManagedConversationLink.turn_state == status,
            )
        )
    result = await session.execute(
        query.order_by(
            ManagedConversationLink.updated_at.desc(),
            ManagedConversationLink.created_at.desc(),
        ).limit(max(1, min(limit, 100)))
    )
    return list(result.scalars().all())


async def get_managed_channel_binding_for_link(
    session: AsyncSession,
    link_id: str,
    *,
    for_update: bool = False,
) -> ManagedChannelBinding | None:
    """Return the channel binding for one managed link."""

    query = select(ManagedChannelBinding).where(ManagedChannelBinding.link_id == link_id)
    if for_update:
        query = query.with_for_update()
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def get_managed_channel_binding_for_target(
    session: AsyncSession,
    target_conversation_id: str,
    *,
    for_update: bool = False,
) -> ManagedChannelBinding | None:
    """Return the channel binding for one managed target conversation."""

    binding_id = (
        await session.execute(
            select(ManagedChannelBinding.binding_id)
            .join(
                ManagedConversationLink,
                ManagedConversationLink.link_id == ManagedChannelBinding.link_id,
            )
            .where(
                ManagedConversationLink.target_conversation_id == target_conversation_id,
                ManagedConversationLink.kind == "channel",
            )
        )
    ).scalar_one_or_none()
    if binding_id is None:
        return None
    query = select(ManagedChannelBinding).where(ManagedChannelBinding.binding_id == binding_id)
    if for_update:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


async def take_managed_channel_ownership(
    session: AsyncSession,
    *,
    target_conversation_id: str,
    user_email: str,
    expected_owner_epoch: int,
    controller_agent_id: str,
    controller_conversation_id: str,
    controller_session_id: str,
) -> ManagedConversationLink | None:
    """Transfer idle or waiting channel control with an epoch-fenced CAS."""

    binding_id = (
        await session.execute(
            select(ManagedChannelBinding.binding_id)
            .join(
                ManagedConversationLink,
                ManagedConversationLink.link_id == ManagedChannelBinding.link_id,
            )
            .where(
                ManagedConversationLink.target_conversation_id == target_conversation_id,
                ManagedConversationLink.user_email == user_email,
                ManagedConversationLink.kind == "channel",
            )
        )
    ).scalar_one_or_none()
    if binding_id is None:
        return None
    binding = await session.get(ManagedChannelBinding, binding_id, with_for_update=True)
    if binding is None:
        return None
    link = await get_managed_conversation_link(
        session, binding.link_id, user_email=user_email, for_update=True
    )
    if link is None or link.kind != "channel":
        return None
    now = _utcnow()
    if (
        binding.state not in {"waiting_external", "waiting_controller"}
        or binding.active_route_key is None
        or _as_utc(binding.expires_at) <= now
    ):
        return None
    if (
        binding.delivery_lease_token
        and binding.delivery_lease_expires_at
        and _as_utc(binding.delivery_lease_expires_at) > now
    ):
        return None
    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link.link_id,
            ManagedConversationLink.user_email == user_email,
            ManagedConversationLink.kind == "channel",
            ManagedConversationLink.owner_epoch == expected_owner_epoch,
            ManagedConversationLink.conversation_state == "open",
            ManagedConversationLink.turn_state.in_(("idle", "waiting_controller")),
        )
        .values(
            controller_agent_id=controller_agent_id,
            controller_conversation_id=controller_conversation_id,
            controller_session_id=controller_session_id,
            owner_epoch=ManagedConversationLink.owner_epoch + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    await session.flush()
    if _rowcount(result) != 1:
        return None
    from cognis.store.work_live_invalidation import invalidate_live_work_explicit

    await invalidate_live_work_explicit(
        session,
        session_ids={
            link.controller_session_id,
            link.target_session_id,
            controller_session_id,
        },
        conversation_ids={
            link.controller_conversation_id,
            link.target_conversation_id,
            controller_conversation_id,
        },
    )
    await session.refresh(link)
    if link.turn_state == "waiting_controller":
        await session.execute(
            update(ManagedConversationSignal)
            .where(
                ManagedConversationSignal.link_id == link.link_id,
                ManagedConversationSignal.owner_epoch == expected_owner_epoch,
                ManagedConversationSignal.state == "waiting_controller",
            )
            .values(owner_epoch=link.owner_epoch)
        )
    pending_notifications = list(
        (
            await session.execute(
                select(NotificationRow).where(
                    NotificationRow.user_email == user_email,
                    NotificationRow.status == "pending",
                    NotificationRow.notification_type.in_(
                        (
                            "managed_conversation_signal",
                            "managed_conversation_completed",
                        )
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    for notification in pending_notifications:
        payload = dict(notification.payload or {})
        if payload.get("link_id") != link.link_id:
            continue
        notification.conversation_id = controller_conversation_id
        notification.session_id = controller_session_id
        payload["owner_epoch"] = link.owner_epoch
        notification.payload = payload
    await session.flush()
    return link


async def create_managed_conversation_signal(
    session: AsyncSession,
    *,
    link_id: str,
    owner_epoch: int,
    message: str,
    wait: bool,
    source_turn_id: str,
    kind: str = "explicit",
) -> ManagedConversationSignal:
    """Persist a child signal and move a waiting child to its durable hold state."""

    binding = await get_managed_channel_binding_for_link(session, link_id, for_update=True)
    if binding is None:
        raise ValueError("Managed channel binding is unavailable.")
    link = await get_managed_conversation_link(session, link_id, for_update=True)
    if (
        link is None
        or link.kind != "channel"
        or link.conversation_state != "open"
        or link.owner_epoch != owner_epoch
    ):
        raise ValueError("Managed channel ownership changed.")
    existing_source = (
        await session.execute(
            select(ManagedConversationSignal)
            .where(
                ManagedConversationSignal.link_id == link_id,
                ManagedConversationSignal.owner_epoch == owner_epoch,
                ManagedConversationSignal.source_turn_id == source_turn_id,
                ManagedConversationSignal.kind == kind,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if existing_source is not None:
        return existing_source
    if wait:
        existing = await session.execute(
            select(ManagedConversationSignal.signal_id)
            .where(
                ManagedConversationSignal.link_id == link_id,
                ManagedConversationSignal.owner_epoch == owner_epoch,
                ManagedConversationSignal.state == "waiting_controller",
            )
            .with_for_update()
        )
        if existing.scalar_one_or_none() is not None:
            raise ValueError("Managed channel is already waiting for its controller.")
    signal = ManagedConversationSignal(
        signal_id=f"mcsig_{uuid.uuid4().hex[:24]}",
        link_id=link_id,
        owner_epoch=owner_epoch,
        source_turn_id=source_turn_id,
        kind=kind,
        message=message,
        wait=wait,
        state="waiting_controller" if wait else "notified",
        memory_eligible=False,
    )
    session.add(signal)
    notification = NotificationRow(
        notification_id=f"notif_signal_{signal.signal_id}",
        notification_type="managed_conversation_signal",
        user_email=link.user_email,
        conversation_id=link.controller_conversation_id,
        session_id=link.controller_session_id,
        payload={
            "signal_id": signal.signal_id,
            "link_id": link.link_id,
            "message": message,
            "wait": wait,
            "owner_epoch": owner_epoch,
            "source_turn_id": source_turn_id,
            "memory_eligible": False,
        },
        status="pending",
        created_at=datetime.now(UTC),
    )
    session.add(notification)
    if wait:
        link.turn_state = "waiting_controller"
        link.notify_on_completion = False
        binding.state = "waiting_controller"
        binding.version += 1
        binding.updated_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(signal)
    return signal


async def consume_waiting_managed_conversation_signal(
    session: AsyncSession,
    *,
    link_id: str,
    owner_epoch: int,
    resume_request_id: str,
    resume_turn_id: str,
) -> ManagedConversationSignal | None:
    """Consume the current controller wait under the ownership fence."""

    binding = await get_managed_channel_binding_for_link(session, link_id, for_update=True)
    if binding is None:
        return None
    link = await get_managed_conversation_link(session, link_id, for_update=True)
    if link is None or link.owner_epoch != owner_epoch:
        raise ValueError("Managed channel ownership changed.")
    now = datetime.now(UTC)
    if (
        link.kind != "channel"
        or link.conversation_state != "open"
        or link.turn_state != "waiting_controller"
        or binding.state != "waiting_controller"
        or binding.active_route_key is None
        or _as_utc(binding.expires_at) <= now
    ):
        return None
    result = await session.execute(
        select(ManagedConversationSignal)
        .where(
            ManagedConversationSignal.link_id == link_id,
            ManagedConversationSignal.owner_epoch == owner_epoch,
            ManagedConversationSignal.state == "waiting_controller",
        )
        .order_by(ManagedConversationSignal.created_at.asc())
        .with_for_update()
    )
    signal = result.scalar_one_or_none()
    if signal is None:
        return None
    if (
        binding.delivery_lease_token
        and binding.delivery_lease_expires_at
        and _as_utc(binding.delivery_lease_expires_at) > now
    ):
        return None
    signal.state = "resuming"
    signal.resume_request_id = resume_request_id
    signal.resume_turn_id = resume_turn_id
    signal.resume_prepared_at = now
    signal.resume_admitted_at = None
    signal.resume_terminal_status = None
    link.turn_state = "running"
    link.active_turn_id = resume_turn_id
    link.updated_at = now
    binding.state = "processing"
    binding.version += 1
    binding.updated_at = now
    await session.flush()
    return signal


async def settle_managed_conversation_signal_resume(
    session: AsyncSession,
    *,
    signal_id: str,
    succeeded: bool,
    expected_resume_request_id: str | None = None,
    expected_resume_turn_id: str | None = None,
    expected_binding_version: int | None = None,
) -> ManagedConversationSignal | None:
    """Commit or compensate one reserved controller resume."""

    signal_link_id = (
        await session.execute(
            select(ManagedConversationSignal.link_id).where(
                ManagedConversationSignal.signal_id == signal_id
            )
        )
    ).scalar_one_or_none()
    if signal_link_id is None:
        return None
    binding = await get_managed_channel_binding_for_link(session, signal_link_id, for_update=True)
    if binding is None:
        return None
    link = await get_managed_conversation_link(session, signal_link_id, for_update=True)
    signal_query = select(ManagedConversationSignal).where(
        ManagedConversationSignal.signal_id == signal_id,
        ManagedConversationSignal.state == "resuming",
    )
    if expected_resume_request_id is not None:
        signal_query = signal_query.where(
            ManagedConversationSignal.resume_request_id == expected_resume_request_id
        )
    if expected_resume_turn_id is not None:
        signal_query = signal_query.where(
            ManagedConversationSignal.resume_turn_id == expected_resume_turn_id
        )
    result = await session.execute(signal_query.with_for_update())
    signal = result.scalar_one_or_none()
    if signal is None:
        return None
    now = datetime.now(UTC)
    if not succeeded and link is not None:
        receipt = await get_managed_controller_turn_receipt(
            session,
            link=link,
            turn_id=signal.resume_turn_id,
            request_id=signal.resume_request_id,
        )
        succeeded = receipt is not None
    if not succeeded and (
        link is None
        or link.kind != "channel"
        or link.conversation_state != "open"
        or link.owner_epoch != signal.owner_epoch
        or link.active_turn_id != signal.resume_turn_id
        or binding.state != "processing"
        or binding.active_route_key is None
        or _as_utc(binding.expires_at) <= now
        or (expected_binding_version is not None and binding.version != expected_binding_version)
    ):
        return None
    if succeeded:
        signal.state = "consumed"
        signal.consumed_at = now
        signal.resume_admitted_at = now
        signal.resume_terminal_status = "admitted"
    else:
        signal.state = "waiting_controller"
        signal.consumed_at = None
        if link is not None:
            link.turn_state = "waiting_controller"
            link.active_turn_id = None
            link.updated_at = now
        binding.state = "waiting_controller"
        binding.version += 1
        binding.updated_at = now
    await session.flush()
    return signal


async def get_managed_controller_turn_receipt(
    session: AsyncSession,
    *,
    link: ManagedConversationLink,
    turn_id: str | None,
    request_id: str | None = None,
) -> DirectTurnRequestRow | None:
    """Read durable admission under the caller's binding/link lock, including terminal requests."""
    if turn_id is None:
        return None
    query = select(DirectTurnRequestRow).where(
        DirectTurnRequestRow.conversation_id == link.target_conversation_id,
        DirectTurnRequestRow.user_id == link.user_email,
        DirectTurnRequestRow.turn_id == turn_id,
    )
    if request_id is not None:
        query = query.where(DirectTurnRequestRow.request_id == request_id)
    return (await session.execute(query)).scalar_one_or_none()


async def abort_managed_channel_controller_turn(
    session: AsyncSession,
    *,
    binding_id: str,
    owner_epoch: int,
    turn_id: str,
    binding_version: int | None = None,
) -> bool:
    """Atomically compensate a definitely unadmitted reservation, never a terminal/newer turn."""
    binding = (
        await session.execute(
            select(ManagedChannelBinding)
            .where(ManagedChannelBinding.binding_id == binding_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if binding is None:
        return False
    link = await get_managed_conversation_link(session, binding.link_id, for_update=True)
    if (
        link is None
        or link.kind != "channel"
        or link.owner_epoch != owner_epoch
        or link.conversation_state != "open"
        or link.active_turn_id != turn_id
        or binding.state != "processing"
        or binding.active_route_key is None
        or (binding_version is not None and binding.version != binding_version)
    ):
        return False
    if await get_managed_controller_turn_receipt(session, link=link, turn_id=turn_id):
        return False
    signal = (
        await session.execute(
            select(ManagedConversationSignal)
            .where(
                ManagedConversationSignal.link_id == link.link_id,
                ManagedConversationSignal.owner_epoch == owner_epoch,
                ManagedConversationSignal.state == "resuming",
                ManagedConversationSignal.resume_turn_id == turn_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if signal is not None:
        return (
            await settle_managed_conversation_signal_resume(
                session,
                signal_id=signal.signal_id,
                succeeded=False,
                expected_resume_request_id=signal.resume_request_id,
                expected_resume_turn_id=turn_id,
                expected_binding_version=binding_version,
            )
            is not None
        )
    now = datetime.now(UTC)
    link.turn_state = "idle"
    link.active_turn_id = None
    link.updated_at = now
    binding.state = "waiting_external"
    binding.version += 1
    binding.updated_at = now
    await session.flush()
    return True


async def validate_managed_conversation_signal_resume_admission(
    session: AsyncSession,
    *,
    signal_id: str,
    link_id: str,
    owner_epoch: int,
    resume_request_id: str,
    resume_turn_id: str,
) -> bool:
    """Validate a prepared resume in the durable-request insert transaction."""

    binding = await get_managed_channel_binding_for_link(session, link_id, for_update=True)
    if binding is None:
        return False
    link = await get_managed_conversation_link(session, link_id, for_update=True)
    if (
        link is None
        or link.kind != "channel"
        or link.owner_epoch != owner_epoch
        or link.conversation_state != "open"
        or link.turn_state != "running"
        or link.active_turn_id != resume_turn_id
        or binding.state != "processing"
        or binding.active_route_key is None
        or _as_utc(binding.expires_at) <= datetime.now(UTC)
        or (
            binding.delivery_lease_token is not None
            and binding.delivery_lease_expires_at is not None
            and _as_utc(binding.delivery_lease_expires_at) > datetime.now(UTC)
        )
    ):
        return False
    signal = (
        await session.execute(
            select(ManagedConversationSignal)
            .where(
                ManagedConversationSignal.signal_id == signal_id,
                ManagedConversationSignal.link_id == link_id,
                ManagedConversationSignal.owner_epoch == owner_epoch,
                ManagedConversationSignal.state == "resuming",
                ManagedConversationSignal.resume_request_id == resume_request_id,
                ManagedConversationSignal.resume_turn_id == resume_turn_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    return signal is not None


async def complete_managed_channel_conversation(
    session: AsyncSession,
    *,
    link_id: str,
    owner_epoch: int,
    status: str,
    summary: str | None,
) -> ManagedConversationLink | None:
    """Explicitly terminate a channel-managed conversation."""

    if status not in {"completed", "cancelled", "failed"}:
        raise ValueError("Unsupported managed completion status.")
    now = datetime.now(UTC)
    binding = await get_managed_channel_binding_for_link(session, link_id, for_update=True)
    if binding is None:
        return None
    if binding.state == "delivery_pending":
        return None
    if (
        binding.delivery_lease_token
        and binding.delivery_lease_expires_at
        and _as_utc(binding.delivery_lease_expires_at) > now
    ):
        return None
    link = await get_managed_conversation_link(session, link_id, for_update=True)
    if (
        link is None
        or link.kind != "channel"
        or link.owner_epoch != owner_epoch
        or link.conversation_state != "open"
    ):
        return None
    binding.state = status
    binding.active_route_key = None
    binding.version += 1
    binding.terminal_at = now
    binding.last_error = summary if status == "failed" else None
    binding.updated_at = now
    link.conversation_state = status
    link.turn_state = status
    link.active_turn_id = None
    link.notify_on_completion = False
    link.last_result_summary = summary
    link.last_error = summary if status == "failed" else None
    link.completed_at = now
    link.updated_at = now
    await persist_managed_terminal_notification(session, link=link, status=status)
    await session.flush()
    return link


async def request_managed_channel_completion(
    session: AsyncSession,
    *,
    link_id: str,
    owner_epoch: int,
    source_turn_id: str,
    status: str,
    summary: str | None,
) -> ManagedConversationLink | None:
    """Persist a child completion request until its final is delivered."""

    if status not in {"completed", "cancelled", "failed"}:
        raise ValueError("Unsupported managed completion status.")
    binding = await get_managed_channel_binding_for_link(session, link_id, for_update=True)
    link = await get_managed_conversation_link(session, link_id, for_update=True)
    if (
        binding is None
        or link is None
        or link.kind != "channel"
        or link.owner_epoch != owner_epoch
        or link.conversation_state != "open"
        or link.active_turn_id != source_turn_id
        or link.turn_state != "running"
        or binding.state != "processing"
        or binding.active_route_key is None
    ):
        return None
    metadata = dict(link.control_metadata) if isinstance(link.control_metadata, dict) else {}
    metadata["channel_completion_request"] = {
        "source_turn_id": source_turn_id,
        "status": status,
        "summary": summary,
    }
    link.control_metadata = metadata
    link.notify_on_completion = True
    link.updated_at = datetime.now(UTC)
    await session.flush()
    return link


async def persist_managed_terminal_notification(
    session: AsyncSession,
    *,
    link: ManagedConversationLink,
    status: str,
) -> NotificationRow:
    """Persist exactly one controller notification with the terminal mutation."""

    notification_id = f"notif_managed_{link.link_id}_{link.owner_epoch}"
    existing = await session.get(NotificationRow, notification_id)
    if existing is not None:
        return existing
    row = NotificationRow(
        notification_id=notification_id,
        notification_type="managed_conversation_completed",
        user_email=link.user_email,
        conversation_id=link.controller_conversation_id,
        session_id=link.controller_session_id,
        payload={
            "link_id": link.link_id,
            "conversation_id": link.target_conversation_id,
            "status": status,
            "owner_epoch": link.owner_epoch,
            "memory_eligible": False,
        },
        status="pending",
        created_at=datetime.now(UTC),
    )
    session.add(row)
    await session.flush()
    return row


async def list_open_managed_conversation_links(
    session: AsyncSession,
    *,
    user_email: str,
    limit: int = 201,
    controller_conversation_id: str | None = None,
) -> list[ManagedConversationLink]:
    """Return bounded, currently open managed conversations for one user."""

    origin_session = _ORIGIN_SESSION
    active_session = _ACTIVE_SESSION
    result = await session.execute(
        select(ManagedConversationLink)
        .join(
            Conversation,
            Conversation.conversation_id == ManagedConversationLink.controller_conversation_id,
        )
        .join(
            origin_session,
            origin_session.session_id == ManagedConversationLink.controller_session_id,
        )
        .join(active_session, active_session.session_id == Conversation.active_session_id)
        .where(
            ManagedConversationLink.user_email == user_email,
            ManagedConversationLink.conversation_state == "open",
            *(
                [ManagedConversationLink.controller_conversation_id == controller_conversation_id]
                if controller_conversation_id is not None
                else []
            ),
            origin_session.activity_scope_id == active_session.activity_scope_id,
        )
        .order_by(
            ManagedConversationLink.updated_at.desc(),
            ManagedConversationLink.created_at.desc(),
        )
        .limit(max(1, min(limit, 501)))
    )
    return list(result.scalars().all())


async def list_inactive_managed_conversation_links(
    session: AsyncSession,
    *,
    older_than: datetime,
    limit: int = 100,
) -> list[ManagedConversationLink]:
    """Return non-closed managed conversation links inactive before ``older_than``."""

    capped_limit = max(1, min(int(limit), 1000))
    result = await session.execute(
        select(ManagedConversationLink)
        .where(
            ManagedConversationLink.conversation_state != "closed",
            ManagedConversationLink.kind != "channel",
            ManagedConversationLink.updated_at < older_than,
        )
        .order_by(ManagedConversationLink.updated_at.asc())
        .limit(capped_limit)
    )
    return list(result.scalars().all())


async def get_inactive_managed_conversation_link(
    session: AsyncSession,
    link_id: str,
    *,
    older_than: datetime,
) -> ManagedConversationLink | None:
    """Return one non-closed inactive managed conversation link if still stale."""

    result = await session.execute(
        select(ManagedConversationLink).where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.conversation_state != "closed",
            ManagedConversationLink.updated_at < older_than,
        )
    )
    return result.scalar_one_or_none()


async def close_managed_conversation_link_for_retention(
    session: AsyncSession,
    link_id: str,
    *,
    reason: str,
    closed_at: datetime | None = None,
    older_than: datetime | None = None,
    expected_active_turn_id: str | None = None,
) -> ManagedConversationLink | None:
    """Close a managed conversation link during retention cleanup."""

    row = await get_managed_conversation_link(session, link_id)
    if row is None or row.conversation_state == "closed":
        return row
    if older_than is not None:
        row_updated_at = row.updated_at
        if row_updated_at.tzinfo is None:
            row_updated_at = row_updated_at.replace(tzinfo=UTC)
        cutoff = older_than
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=UTC)
        if row_updated_at >= cutoff:
            return None
    if expected_active_turn_id is not None and row.active_turn_id not in {
        None,
        expected_active_turn_id,
    }:
        return None
    now = closed_at or datetime.now(UTC)
    row.conversation_state = "closed"
    row.turn_state = "idle"
    row.active_turn_id = None
    row.notify_on_completion = False
    row.last_error = reason
    row.closed_at = now
    row.updated_at = now
    await session.flush()
    return row


async def update_managed_conversation_link(
    session: AsyncSession,
    link_id: str,
    *,
    conversation_state: str | None = None,
    turn_state: str | None = None,
    target_session_id: str | None | _UnsetValue = _UNSET,
    active_turn_id: str | None | _UnsetValue = _UNSET,
    clear_active_turn_id: bool = False,
    notify_on_completion: bool | None = None,
    last_result_summary: str | None | _UnsetValue = _UNSET,
    last_result_turn_id: str | None | _UnsetValue = _UNSET,
    last_error: str | None | _UnsetValue = _UNSET,
    control_metadata: dict[str, Any] | None | _UnsetValue = _UNSET,
    completed_at: datetime | None | _UnsetValue = _UNSET,
    completed: bool = False,
    clear_completed: bool = False,
    closed: bool = False,
    preserve_terminal_state: bool = False,
    expected_active_turn_id: str | None = None,
) -> ManagedConversationLink | None:
    """Update managed conversation lifecycle state."""

    if preserve_terminal_state:
        existing_link = (
            await get_managed_conversation_link(session, link_id, for_update=True)
            if target_session_id is not None
            else None
        )
        now = datetime.now(UTC)
        values: dict[str, Any] = {"updated_at": now}
        if conversation_state is not None:
            values["conversation_state"] = conversation_state
        if turn_state is not None:
            values["turn_state"] = turn_state
        if target_session_id is not None:
            values["target_session_id"] = target_session_id
        if active_turn_id is not None:
            values["active_turn_id"] = active_turn_id
        if clear_active_turn_id:
            values["active_turn_id"] = None
        if notify_on_completion is not None:
            values["notify_on_completion"] = notify_on_completion
        if last_result_summary is not _UNSET:
            values["last_result_summary"] = last_result_summary
        if last_error is not _UNSET:
            values["last_error"] = last_error
        if control_metadata is not None:
            values["control_metadata"] = control_metadata
        if completed:
            values["completed_at"] = now
        elif clear_completed:
            values["completed_at"] = None
        if closed:
            values["closed_at"] = now
        statement = update(ManagedConversationLink).where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.conversation_state.not_in(("completed", "closed")),
        )
        if expected_active_turn_id is not None:
            statement = statement.where(
                ManagedConversationLink.active_turn_id == expected_active_turn_id
            )
        result = await session.execute(
            statement.values(**values).execution_options(synchronize_session=False)
        )
        await session.flush()
        if not _rowcount(result):
            return None
        if existing_link is not None:
            from cognis.store.work_live_invalidation import (
                invalidate_live_work_explicit,
            )

            await invalidate_live_work_explicit(
                session,
                session_ids={
                    existing_link.controller_session_id,
                    existing_link.target_session_id,
                    cast(str, target_session_id),
                },
                conversation_ids={
                    existing_link.controller_conversation_id,
                    existing_link.target_conversation_id,
                },
            )
        return await get_managed_conversation_link(session, link_id)

    row = await get_managed_conversation_link(session, link_id)
    if row is None:
        return None
    if conversation_state is not None:
        row.conversation_state = conversation_state
    if turn_state is not None:
        row.turn_state = turn_state
    if not isinstance(target_session_id, _UnsetValue):
        row.target_session_id = target_session_id
    if clear_active_turn_id:
        row.active_turn_id = None
    elif not isinstance(active_turn_id, _UnsetValue):
        row.active_turn_id = active_turn_id
    if notify_on_completion is not None:
        row.notify_on_completion = notify_on_completion
    if not isinstance(last_result_summary, _UnsetValue):
        row.last_result_summary = last_result_summary
    if not isinstance(last_result_turn_id, _UnsetValue):
        row.last_result_turn_id = last_result_turn_id
    if not isinstance(last_error, _UnsetValue):
        row.last_error = last_error
    if not isinstance(control_metadata, _UnsetValue):
        row.control_metadata = control_metadata
    if not isinstance(completed_at, _UnsetValue):
        row.completed_at = completed_at
    if completed:
        row.completed_at = datetime.now(UTC)
    elif clear_completed:
        row.completed_at = None
    if closed:
        row.closed_at = datetime.now(UTC)
    row.updated_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(row)
    return row


async def arm_managed_conversation_notification_if_active(
    session: AsyncSession,
    link_id: str,
) -> bool:
    """Arm timeout handoff only while the managed turn is still active.

    The conditional update closes the race where a joined wait observed a
    running link, the child completed, and the waiter then stranded
    ``notify_on_completion=True`` on the terminal row.
    """

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.conversation_state == "open",
            (
                ManagedConversationLink.turn_state.in_(("queued", "running"))
                | ManagedConversationLink.active_turn_id.is_not(None)
            ),
        )
        .values(notify_on_completion=True, updated_at=datetime.now(UTC))
    )
    await session.flush()
    return bool(_rowcount(result))


async def set_managed_conversation_turn_control(
    session: AsyncSession,
    link_id: str,
    *,
    expected_active_turn_id: str,
    notify_on_completion: bool,
    last_error: str | None,
    control_metadata: dict[str, Any] | None,
) -> bool:
    """Write stop attribution only while ``expected_active_turn_id`` is still active.

    Settlement clears ``active_turn_id`` with the same conditional pattern, so a
    turn that already settled is never re-marked.
    """

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.conversation_state == "open",
            ManagedConversationLink.active_turn_id == expected_active_turn_id,
        )
        .values(
            notify_on_completion=notify_on_completion,
            last_error=last_error,
            control_metadata=control_metadata,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    await session.flush()
    return bool(_rowcount(result))


async def begin_managed_conversation_join_handoff(
    session: AsyncSession,
    link_id: str,
    *,
    target_turn_id: str,
    controller_session_id: str,
    controller_turn_id: str,
    tool_call_id: str,
) -> ManagedConversationLink | None:
    """Atomically transfer one active managed turn to a joined parent tool call."""

    matching_pending_handoff = sa.and_(
        ManagedConversationLink.handoff_state == "pending",
        ManagedConversationLink.handoff_target_turn_id == target_turn_id,
        ManagedConversationLink.handoff_controller_session_id == controller_session_id,
        ManagedConversationLink.handoff_controller_turn_id == controller_turn_id,
        ManagedConversationLink.handoff_tool_call_id == tool_call_id,
    )
    rejoinable_active_turn = sa.and_(
        ManagedConversationLink.active_turn_id == target_turn_id,
        sa.or_(
            ManagedConversationLink.handoff_state.is_(None),
            ManagedConversationLink.handoff_state == "acknowledged",
            matching_pending_handoff,
        ),
    )
    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            sa.or_(
                rejoinable_active_turn,
                sa.and_(
                    ManagedConversationLink.last_result_turn_id == target_turn_id,
                    matching_pending_handoff,
                ),
            ),
        )
        .values(
            notify_on_completion=False,
            handoff_state="pending",
            handoff_target_turn_id=target_turn_id,
            handoff_controller_session_id=controller_session_id,
            handoff_controller_turn_id=controller_turn_id,
            handoff_tool_call_id=tool_call_id,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if int(getattr(result, "rowcount", 0) or 0) != 1:
        return None
    session.expire_all()
    return await get_managed_conversation_link(session, link_id)


async def acknowledge_managed_conversation_join_handoff(
    session: AsyncSession,
    link_id: str,
    *,
    target_turn_id: str,
    controller_session_id: str,
    controller_turn_id: str,
    tool_call_id: str,
) -> str | None:
    """Acknowledge a joined result after its parent tool_result is durable."""

    predicate = (
        ManagedConversationLink.link_id == link_id,
        ManagedConversationLink.handoff_target_turn_id == target_turn_id,
        ManagedConversationLink.handoff_controller_session_id == controller_session_id,
        ManagedConversationLink.handoff_controller_turn_id == controller_turn_id,
        ManagedConversationLink.handoff_tool_call_id == tool_call_id,
    )
    await session.execute(
        update(ManagedConversationLink)
        .where(*predicate, ManagedConversationLink.handoff_state == "pending")
        .values(
            handoff_state="acknowledged",
            notify_on_completion=False,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(select(ManagedConversationLink.handoff_state).where(*predicate))
    return result.scalar_one_or_none()


async def claim_managed_conversation_join_handoff(
    session: AsyncSession,
    link_id: str,
    *,
    target_turn_id: str,
    controller_session_id: str,
    controller_turn_id: str,
    tool_call_id: str,
) -> ManagedConversationLink | None:
    """Claim fallback ownership iff the exact joined handoff is still pending."""

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.handoff_state == "pending",
            ManagedConversationLink.handoff_target_turn_id == target_turn_id,
            ManagedConversationLink.handoff_controller_session_id == controller_session_id,
            ManagedConversationLink.handoff_controller_turn_id == controller_turn_id,
            ManagedConversationLink.handoff_tool_call_id == tool_call_id,
        )
        .values(
            handoff_state="fallback_claimed",
            notify_on_completion=True,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if int(getattr(result, "rowcount", 0) or 0) != 1:
        return None
    session.expire_all()
    return await get_managed_conversation_link(session, link_id)


async def clear_claimed_managed_conversation_join_notification(
    session: AsyncSession,
    link_id: str,
    *,
    target_turn_id: str,
) -> bool:
    """Clear notification ownership after its deterministic intent is durable."""

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.handoff_state == "fallback_claimed",
            ManagedConversationLink.handoff_target_turn_id == target_turn_id,
            ManagedConversationLink.notify_on_completion.is_(True),
        )
        .values(notify_on_completion=False, updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def list_pending_managed_conversation_join_handoffs(
    session: AsyncSession,
    *,
    controller_session_id: str | None = None,
    controller_turn_id: str | None = None,
) -> list[ManagedConversationLink]:
    """List joined handoffs still needing acknowledgement or fallback delivery."""

    statement = select(ManagedConversationLink).where(
        sa.or_(
            ManagedConversationLink.handoff_state == "pending",
            sa.and_(
                ManagedConversationLink.handoff_state == "fallback_claimed",
                ManagedConversationLink.notify_on_completion.is_(True),
            ),
        )
    )
    if controller_session_id is not None:
        statement = statement.where(
            ManagedConversationLink.handoff_controller_session_id == controller_session_id
        )
    if controller_turn_id is not None:
        statement = statement.where(
            ManagedConversationLink.handoff_controller_turn_id == controller_turn_id
        )
    result = await session.execute(
        statement.order_by(
            ManagedConversationLink.updated_at.asc(),
            ManagedConversationLink.link_id.asc(),
        )
    )
    return list(result.scalars().all())


async def settle_managed_conversation_link(
    session: AsyncSession,
    link_id: str,
    *,
    expected_active_turn_id: str,
    conversation_state: str,
    turn_state: str,
    target_session_id: str,
    last_result_summary: str | None,
    last_error: str | None,
    clear_active_turn_id: bool,
    clear_notify_on_completion: bool,
    completed: bool,
) -> bool:
    """Atomically settle a managed link only for its currently admitted turn."""

    if not expected_active_turn_id:
        return False
    existing_link = await get_managed_conversation_link(session, link_id, for_update=True)
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "conversation_state": conversation_state,
        "turn_state": turn_state,
        "target_session_id": target_session_id,
        "active_turn_id": None if clear_active_turn_id else expected_active_turn_id,
        "last_result_summary": last_result_summary,
        "last_result_turn_id": expected_active_turn_id,
        "last_error": last_error,
        "completed_at": now if completed else None,
        "updated_at": now,
    }
    if clear_notify_on_completion:
        values["notify_on_completion"] = False
    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.active_turn_id == expected_active_turn_id,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    changed = int(getattr(result, "rowcount", 0) or 0) == 1
    if changed and existing_link is not None:
        from cognis.store.work_live_invalidation import invalidate_live_work_explicit

        await invalidate_live_work_explicit(
            session,
            session_ids={
                existing_link.controller_session_id,
                existing_link.target_session_id,
                target_session_id,
            },
            conversation_ids={
                existing_link.controller_conversation_id,
                existing_link.target_conversation_id,
            },
        )
    return changed


async def advance_managed_conversation_continuation(
    session: AsyncSession,
    target_conversation_id: str,
    *,
    predecessor_turn_id: str,
    successor_turn_id: str,
    reason: str,
) -> ManagedConversationLink | None:
    """Atomically advance one managed logical request to its physical successor."""

    result = await session.execute(
        select(ManagedConversationLink)
        .where(ManagedConversationLink.target_conversation_id == target_conversation_id)
        .with_for_update()
    )
    link = result.scalar_one_or_none()
    if link is None:
        return None
    if link.active_turn_id == successor_turn_id:
        return link
    if (
        link.conversation_state != "open"
        or link.turn_state not in {"queued", "running"}
        or link.active_turn_id != predecessor_turn_id
        or (
            link.handoff_target_turn_id is not None
            and link.handoff_target_turn_id != predecessor_turn_id
        )
    ):
        return None

    control_metadata = (
        dict(link.control_metadata) if isinstance(link.control_metadata, dict) else {}
    )
    logical_turn_id = str(control_metadata.get("logical_turn_id") or predecessor_turn_id)
    physical_turn_ids = [
        str(value)
        for value in control_metadata.get("physical_turn_ids", [])
        if isinstance(value, str)
    ]
    for turn_id in (predecessor_turn_id, successor_turn_id):
        if turn_id not in physical_turn_ids:
            physical_turn_ids.append(turn_id)
    control_metadata.update(
        {
            "logical_turn_id": logical_turn_id,
            "physical_turn_ids": physical_turn_ids,
            "continuation_predecessor_turn_id": predecessor_turn_id,
            "continuation_successor_turn_id": successor_turn_id,
            "continuation_reason": reason,
        }
    )
    link.turn_state = "running"
    link.active_turn_id = successor_turn_id
    if link.handoff_target_turn_id == predecessor_turn_id:
        link.handoff_target_turn_id = successor_turn_id
    link.last_result_summary = None
    link.last_result_turn_id = None
    link.last_error = None
    link.completed_at = None
    link.control_metadata = control_metadata
    link.updated_at = datetime.now(UTC)
    await session.flush()
    return link


async def admit_managed_conversation_turn(
    session: AsyncSession,
    link_id: str,
    *,
    turn_id: str,
    created: bool = True,
    turn_state: str,
    notify_on_completion: bool,
    control_metadata: dict[str, Any] | None,
    handoff_state: str | None = None,
    handoff_controller_session_id: str | None = None,
    handoff_controller_turn_id: str | None = None,
    handoff_tool_call_id: str | None = None,
) -> ManagedConversationLink | None:
    """Atomically reset lifecycle state for one managed turn admission.

    A link can represent at most one queued controller admission. Re-admitting
    the same ID is idempotent for scheduler retries, while a different queued
    ID is rejected instead of silently orphaning the earlier turn.
    Closed channel routes cannot reopen; ordinary managed-agent restart semantics remain unchanged.
    """

    if not created:
        link = await get_managed_conversation_link(session, link_id)
        if link is None or link.active_turn_id != turn_id:
            return None
        return link

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            sa.or_(
                ManagedConversationLink.kind != "channel",
                ManagedConversationLink.conversation_state == "open",
            ),
            sa.or_(
                ManagedConversationLink.active_turn_id.is_(None),
                ManagedConversationLink.active_turn_id == turn_id,
            ),
            sa.or_(
                ManagedConversationLink.handoff_state.is_(None),
                ManagedConversationLink.handoff_state == "acknowledged",
                sa.and_(
                    ManagedConversationLink.handoff_state == "fallback_claimed",
                    ManagedConversationLink.notify_on_completion.is_(False),
                ),
                ManagedConversationLink.active_turn_id == turn_id,
            ),
        )
        .values(
            conversation_state="open",
            turn_state=turn_state,
            active_turn_id=turn_id,
            notify_on_completion=notify_on_completion,
            handoff_state=handoff_state,
            handoff_target_turn_id=turn_id if handoff_state is not None else None,
            handoff_controller_session_id=handoff_controller_session_id,
            handoff_controller_turn_id=handoff_controller_turn_id,
            handoff_tool_call_id=handoff_tool_call_id,
            last_result_summary=None,
            last_result_turn_id=None,
            last_error=None,
            completed_at=None,
            control_metadata=control_metadata,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if int(getattr(result, "rowcount", 0) or 0) != 1:
        return None
    return (
        await session.execute(
            select(ManagedConversationLink)
            .where(ManagedConversationLink.link_id == link_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def admit_managed_conversation_direct_turn(
    session: AsyncSession,
    link_id: str,
    *,
    request: DirectTurnRequestRow,
    created: bool,
    turn_state: str,
    notify_on_completion: bool,
    control_metadata: dict[str, Any] | None,
    handoff_state: str | None = None,
    handoff_controller_session_id: str | None = None,
    handoff_controller_turn_id: str | None = None,
    handoff_tool_call_id: str | None = None,
) -> ManagedConversationLink:
    """Atomically bind one durable direct-turn admission to a managed link."""

    has_competing_request = bool(
        await session.scalar(
            select(
                sa.exists().where(
                    DirectTurnRequestRow.conversation_id == request.conversation_id,
                    DirectTurnRequestRow.request_id != request.request_id,
                    DirectTurnRequestRow.turn_id != request.turn_id,
                    DirectTurnRequestRow.status.in_(
                        [status.value for status in NONTERMINAL_STATUSES]
                    ),
                )
            )
        )
    )
    if has_competing_request:
        raise DirectTurnAdmissionRejected(
            "managed conversation has another nonterminal direct turn"
        )
    admitted = await admit_managed_conversation_turn(
        session,
        link_id,
        turn_id=request.turn_id,
        created=created,
        turn_state=turn_state,
        notify_on_completion=notify_on_completion,
        control_metadata=control_metadata,
        handoff_state=handoff_state,
        handoff_controller_session_id=handoff_controller_session_id,
        handoff_controller_turn_id=handoff_controller_turn_id,
        handoff_tool_call_id=handoff_tool_call_id,
    )
    if admitted is None:
        raise DirectTurnAdmissionRejected("managed conversation admission fence changed")
    return admitted


async def mark_managed_conversation_turn_running(
    session: AsyncSession,
    target_conversation_id: str,
    *,
    turn_id: str,
    target_session_id: str,
) -> bool:
    """Mirror scheduler launch without overwriting a newer queued admission."""

    existing_links = list(
        (
            await session.scalars(
                select(ManagedConversationLink).where(
                    ManagedConversationLink.target_conversation_id == target_conversation_id
                )
            )
        ).all()
    )
    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.target_conversation_id == target_conversation_id,
            sa.or_(
                ManagedConversationLink.kind != "channel",
                ManagedConversationLink.conversation_state == "open",
            ),
            sa.or_(
                ManagedConversationLink.active_turn_id.is_(None),
                ManagedConversationLink.active_turn_id == turn_id,
                sa.and_(
                    ManagedConversationLink.turn_state == "running",
                    ManagedConversationLink.active_turn_id.is_not(None),
                    ManagedConversationLink.last_result_turn_id
                    == ManagedConversationLink.active_turn_id,
                ),
            ),
        )
        .values(
            conversation_state="open",
            turn_state="running",
            target_session_id=target_session_id,
            active_turn_id=turn_id,
            last_result_summary=None,
            last_result_turn_id=None,
            last_error=None,
            completed_at=None,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    changed = int(getattr(result, "rowcount", 0) or 0) == 1
    if changed:
        from cognis.store.work_live_invalidation import invalidate_live_work_explicit

        await invalidate_live_work_explicit(
            session,
            session_ids={
                target_session_id,
                *(link.controller_session_id for link in existing_links),
                *(link.target_session_id for link in existing_links),
            },
            conversation_ids={
                target_conversation_id,
                *(link.controller_conversation_id for link in existing_links),
            },
        )
    return changed


async def assign_managed_conversation_recovery_turn_id(
    session: AsyncSession,
    link_id: str,
    *,
    recovery_turn_id: str,
) -> bool:
    """Backfill correlation for a legacy interrupted managed notification."""

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.active_turn_id.is_(None),
            ManagedConversationLink.turn_state == "interrupted",
            ManagedConversationLink.notify_on_completion.is_(True),
        )
        .values(
            active_turn_id=recovery_turn_id,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def settle_completed_fallback_managed_conversation_turn(
    session: AsyncSession,
    link_id: str,
    *,
    target_turn_id: str,
) -> bool:
    """Atomically settle a restart-cleared fallback handoff for its original child turn."""

    result = await session.execute(
        update(ManagedConversationLink)
        .where(
            ManagedConversationLink.link_id == link_id,
            ManagedConversationLink.conversation_state == "open",
            ManagedConversationLink.turn_state == "interrupted",
            ManagedConversationLink.active_turn_id.is_(None),
            ManagedConversationLink.notify_on_completion.is_(True),
            ManagedConversationLink.handoff_state == "fallback_claimed",
            ManagedConversationLink.handoff_target_turn_id == target_turn_id,
        )
        .values(
            conversation_state="completed",
            turn_state="completed",
            active_turn_id=None,
            last_result_summary="Managed turn completed after controller restart.",
            last_result_turn_id=target_turn_id,
            last_error=None,
            completed_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def initialize_conversation_title(
    session: AsyncSession,
    conversation_id: str,
    *,
    title: str,
    title_source: str = "cognis",
) -> bool:
    """Initialize an unset title atomically, preserving concurrent manual edits."""
    result = await session.execute(
        update(Conversation)
        .where(
            Conversation.conversation_id == conversation_id,
            Conversation.title_source == "unset",
            func.trim(func.coalesce(Conversation.title, "")) == "",
            Conversation.status != "deleted",
        )
        .values(title=title, title_source=title_source, updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def update_conversation(
    session: AsyncSession,
    conversation_id: str,
    *,
    title: str | None = None,
    title_source: str | None = None,
    project_id: str | None = None,
    agent_profile_id: str | None = None,
) -> bool:
    """Update mutable conversation fields."""
    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    if title is not None:
        row.title = title
    if title_source is not None:
        row.title_source = title_source
    if project_id is not None:
        row.project_id = project_id
    if agent_profile_id is not None:
        row.agent_profile_id = agent_profile_id
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def set_conversation_agent_profile_id(
    session: AsyncSession,
    conversation_id: str,
    agent_profile_id: str | None,
) -> bool:
    """Persist the selected runtime profile for a conversation."""

    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    row.agent_profile_id = agent_profile_id
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def update_conversation_context_data(
    session: AsyncSession,
    conversation_id: str,
    *,
    context_data: dict[str, object],
) -> bool:
    """Replace conversation context_data with the provided payload."""

    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    row.context_data = dict(context_data)
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def mark_conversation_agent_direct(
    session: AsyncSession,
    conversation_id: str,
    *,
    user_email: str,
    agent_id: str,
) -> bool:
    """Mark an existing web conversation as the sticky direct chat."""

    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    existing = await get_agent_direct_conversation(session, user_email, agent_id)
    if existing is not None and existing.conversation_id != conversation_id:
        existing.status = "archived"
        existing.updated_at = datetime.now(UTC)
    context_data = dict(row.context_data or {})
    context_data["kind"] = "agent_direct"
    row.context_type = "web"
    row.context_ref = agent_direct_context_ref(user_email, agent_id)
    row.context_data = context_data
    row.title_source = "agent_direct"
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


HISTORY_REBASE_CONTEXT_KEY = "history_rebase"


async def set_conversation_history_rebase_metadata(
    session: AsyncSession,
    conversation_id: str,
    metadata: dict[str, object],
) -> bool:
    """Set redo metadata while preserving unrelated conversation context data."""

    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    context_data = dict(row.context_data or {})
    context_data[HISTORY_REBASE_CONTEXT_KEY] = dict(metadata)
    row.context_data = context_data
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def clear_conversation_history_rebase_metadata(
    session: AsyncSession,
    conversation_id: str,
) -> bool:
    """Clear redo metadata while preserving unrelated conversation context data."""

    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    context_data = dict(row.context_data or {})
    if HISTORY_REBASE_CONTEXT_KEY not in context_data:
        return True
    context_data.pop(HISTORY_REBASE_CONTEXT_KEY, None)
    row.context_data = context_data
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def mark_conversation_read(session: AsyncSession, conversation_id: str) -> bool:
    """Set last_read_at to now for unread tracking."""
    row = await get_conversation(session, conversation_id)
    if row is None:
        return False
    row.last_read_at = datetime.now(UTC)
    row.updated_at = row.last_read_at
    await session.flush()
    return True


async def update_conversation_active_session(
    session: AsyncSession, conversation_id: str, active_session_id: str | None
) -> bool:
    """Set the active session ID for a conversation."""

    conversation = await get_conversation(session, conversation_id)
    if conversation is None:
        return False
    previous_active_session_id = conversation.active_session_id
    await session.execute(
        update(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .values(
            active_session_id=active_session_id,
            updated_at=datetime.now(UTC),
        )
        .execution_options(skip_live_work_invalidation=True)
    )
    if active_session_id:
        from cognis.api.chat_v2.work_projection_eager import initialize_session_work_projection

        session_row = await session.get(Session, active_session_id)
        if session_row is not None:
            await initialize_session_work_projection(session, session_row)
    if previous_active_session_id is not None and previous_active_session_id != active_session_id:
        if active_session_id is None:
            from cognis.store.work_live_invalidation import (
                invalidate_live_work_explicit,
            )

            await invalidate_live_work_explicit(
                session,
                session_ids={previous_active_session_id},
                conversation_ids={conversation_id},
            )
        else:
            from cognis.store.work_live_invalidation import (
                invalidate_live_work_explicit,
            )

            await invalidate_live_work_explicit(
                session,
                session_ids={previous_active_session_id},
                conversation_ids={conversation_id},
            )
    return True


async def compare_and_set_conversation_active_session(
    session: AsyncSession,
    conversation_id: str,
    *,
    expected_session_id: str,
    active_session_id: str,
) -> bool:
    """Replace the active root session only when the expected root is still active."""

    result = await session.execute(
        update(Conversation)
        .where(
            Conversation.conversation_id == conversation_id,
            Conversation.active_session_id == expected_session_id,
        )
        .values(
            active_session_id=active_session_id,
            updated_at=datetime.now(UTC),
        )
        .execution_options(skip_live_work_invalidation=True)
    )
    changed = int(getattr(result, "rowcount", 0) or 0) > 0
    if changed:
        from cognis.api.chat_v2.work_projection_eager import initialize_session_work_projection
        from cognis.store.work_live_invalidation import (
            invalidate_live_work_explicit,
        )

        await invalidate_live_work_explicit(
            session,
            session_ids={expected_session_id},
            conversation_ids={conversation_id},
        )
        session_row = await session.get(Session, active_session_id)
        if session_row is not None:
            await initialize_session_work_projection(session, session_row)
    return changed


async def get_latest_root_session_for_conversation(
    session: AsyncSession,
    conversation_id: str,
) -> Session | None:
    """Return the newest root session for a conversation.

    Used when an archived conversation no longer has an active session pointer but
    still needs its readable history bootstrapped from the most recent root-session
    lineage.
    """

    result = await session.execute(
        select(Session)
        .where(
            Session.conversation_id == conversation_id,
            Session.parent_session_id.is_(None),
        )
        .order_by(Session.started_at.desc(), Session.session_id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def update_conversation_active_session_if_unset(
    session: AsyncSession,
    conversation_id: str,
    active_session_id: str,
) -> bool:
    """Set the active session only when it is currently unset."""

    result = await session.execute(
        update(Conversation)
        .where(
            Conversation.conversation_id == conversation_id,
            Conversation.active_session_id.is_(None),
        )
        .values(
            active_session_id=active_session_id,
            updated_at=datetime.now(UTC),
        )
        .execution_options(skip_live_work_invalidation=True)
    )
    changed = bool(_rowcount(result))
    if changed:
        from cognis.api.chat_v2.work_projection_eager import initialize_session_work_projection
        from cognis.store.work_live_invalidation import (
            invalidate_live_work_explicit,
        )

        await invalidate_live_work_explicit(
            session,
            conversation_ids={conversation_id},
        )
        session_row = await session.get(Session, active_session_id)
        if session_row is not None:
            await initialize_session_work_projection(session, session_row)
    return changed


async def set_conversation_active_executor(
    session: AsyncSession,
    conversation_id: str,
    active_executor_id: str | None,
    *,
    assigned_at: datetime | None = None,
    expires_at: datetime | None = None,
    source: str | None = None,
    unavailable_since: datetime | None = None,
) -> bool:
    """Set the conversation-level active executor ID (Stage 36).

    Used by the ``switch_executor`` controller tool, the ``/executor``
    slash command, and the controller's one-time initial pick when the
    conversation first needs an executor.
    """

    timestamp = assigned_at or datetime.now(UTC)
    values: dict[str, Any] = {
        "active_executor_id": active_executor_id,
        "active_executor_assigned_at": timestamp if active_executor_id else None,
        "active_executor_expires_at": expires_at if active_executor_id else None,
        "active_executor_source": source if active_executor_id else None,
        "active_executor_unavailable_since": unavailable_since if active_executor_id else None,
        "active_executor_generation": Conversation.active_executor_generation + 1,
        "updated_at": timestamp,
    }
    result = await session.execute(
        update(Conversation).where(Conversation.conversation_id == conversation_id).values(**values)
    )
    await session.flush()
    return bool(_rowcount(result))


async def initialize_conversation_active_executor(
    session: AsyncSession,
    conversation_id: str,
    active_executor_id: str,
    *,
    assigned_at: datetime | None = None,
    expires_at: datetime | None = None,
    source: str = "initial",
) -> bool:
    """Set the active executor only if it is currently unset (Stage 36).

    The controller is allowed to make exactly one such initial pick per
    conversation. After that, only ``switch_executor`` / ``/executor``
    may change the binding.
    """

    timestamp = assigned_at or datetime.now(UTC)
    result = await session.execute(
        update(Conversation)
        .where(
            Conversation.conversation_id == conversation_id,
            Conversation.active_executor_id.is_(None),
        )
        .values(
            active_executor_id=active_executor_id,
            active_executor_assigned_at=timestamp,
            active_executor_expires_at=expires_at,
            active_executor_source=source,
            active_executor_generation=Conversation.active_executor_generation + 1,
            updated_at=timestamp,
        )
    )
    return bool(_rowcount(result))


async def initialize_task_and_conversation_active_executor(
    session: AsyncSession,
    *,
    task_id: str,
    conversation_id: str,
    active_executor_id: str,
    assigned_at: datetime | None = None,
    source: str = "initial",
) -> bool:
    """Atomically seed the authoritative task pin and its conversation projection.

    The task CAS is the single winner. A losing concurrent caller only projects
    the already authoritative task value and never overwrites it.
    """
    timestamp = assigned_at or datetime.now(UTC)
    conversation = await session.scalar(
        select(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .with_for_update()
    )
    if conversation is None:
        return False
    task_result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id, Task.active_executor_id.is_(None))
        .values(
            active_executor_id=active_executor_id,
            active_executor_assigned_at=timestamp,
            active_executor_expires_at=None,
            active_executor_source=source,
            active_executor_generation=Task.active_executor_generation + 1,
            updated_at=timestamp,
        )
    )
    task = await get_task(session, task_id)
    if task is None:
        return False
    chosen = task.active_executor_id
    if not chosen:
        return False
    task_generation = int(task.active_executor_generation or 0)
    conversation_result = await session.execute(
        update(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .values(
            active_executor_id=chosen,
            active_executor_assigned_at=task.active_executor_assigned_at,
            active_executor_expires_at=task.active_executor_expires_at,
            active_executor_source=task.active_executor_source,
            active_executor_generation=task_generation,
            active_executor_unavailable_since=task.active_executor_unavailable_since,
            updated_at=timestamp,
        )
    )
    if _rowcount(conversation_result) != 1:
        raise RuntimeError("Task executor pin projection lost its locked conversation")
    await session.flush()
    return bool(_rowcount(task_result))


async def switch_task_and_conversation_active_executor(
    session: AsyncSession,
    *,
    task_id: str,
    conversation_id: str,
    active_executor_id: str,
    assigned_at: datetime | None = None,
    expires_at: datetime | None = None,
    source: str = "switch",
) -> tuple[bool, int]:
    """Atomically switch task authority and exact conversation projection."""
    timestamp = assigned_at or datetime.now(UTC)
    conversation = await session.scalar(
        select(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .with_for_update()
    )
    if conversation is None:
        return False, 0
    task_result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            active_executor_id=active_executor_id,
            active_executor_assigned_at=timestamp,
            active_executor_expires_at=expires_at,
            active_executor_source=source,
            active_executor_unavailable_since=None,
            active_executor_generation=Task.active_executor_generation + 1,
            updated_at=timestamp,
        )
    )
    if not _rowcount(task_result):
        return False, 0
    task = await get_task(session, task_id)
    if task is None:
        return False, 0
    generation = int(task.active_executor_generation or 0)
    conversation_result = await session.execute(
        update(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .values(
            active_executor_id=task.active_executor_id,
            active_executor_assigned_at=task.active_executor_assigned_at,
            active_executor_expires_at=task.active_executor_expires_at,
            active_executor_source=task.active_executor_source,
            active_executor_unavailable_since=task.active_executor_unavailable_since,
            active_executor_generation=generation,
            updated_at=timestamp,
        )
    )
    if not _rowcount(conversation_result):
        return False, generation
    await session.flush()
    return True, generation


async def cas_executor_failover(
    session: AsyncSession,
    *,
    conversation_id: str | None,
    task_id: str | None,
    expected_executor_id: str,
    new_executor_id: str,
    expected_generation: int,
    reason: str,
    unavailable_since: datetime | None = None,
    failover_source: str = "selector_primary",
) -> tuple[bool, int, str | None]:
    """CAS the authoritative pin and related conversation projection atomically."""
    from cognis.store.models import ExecutorPinNoticeOutboxRow, ExecutorPinTransitionRow

    timestamp = datetime.now(UTC)
    locked_conversation = None
    if task_id:
        if not conversation_id:
            return False, expected_generation, None
        locked_conversation = await session.scalar(
            select(Conversation)
            .where(Conversation.conversation_id == conversation_id)
            .with_for_update()
        )
        if locked_conversation is None:
            return False, expected_generation, None
    if task_id:
        result = await session.execute(
            update(Task)
            .where(
                Task.task_id == task_id,
                Task.active_executor_id == expected_executor_id,
                Task.active_executor_generation == expected_generation,
            )
            .values(
                active_executor_id=new_executor_id,
                active_executor_assigned_at=timestamp,
                active_executor_expires_at=None,
                active_executor_source=failover_source,
                active_executor_unavailable_since=None,
                active_executor_generation=Task.active_executor_generation + 1,
                updated_at=timestamp,
            )
        )
        if not _rowcount(result):
            return False, expected_generation, None
        generation = expected_generation + 1
    elif conversation_id:
        result = await session.execute(
            update(Conversation)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.active_executor_id == expected_executor_id,
                Conversation.active_executor_generation == expected_generation,
            )
            .values(
                active_executor_id=new_executor_id,
                active_executor_assigned_at=timestamp,
                active_executor_expires_at=None,
                active_executor_source=failover_source,
                active_executor_unavailable_since=None,
                active_executor_generation=Conversation.active_executor_generation + 1,
                updated_at=timestamp,
            )
        )
        if not _rowcount(result):
            return False, expected_generation, None
        generation = expected_generation + 1
    else:
        return False, expected_generation, None

    if conversation_id and task_id:
        projection_result = await session.execute(
            update(Conversation)
            .where(Conversation.conversation_id == conversation_id)
            .values(
                active_executor_id=new_executor_id,
                active_executor_assigned_at=timestamp,
                active_executor_expires_at=None,
                active_executor_source=failover_source,
                active_executor_generation=generation,
                active_executor_unavailable_since=None,
                updated_at=timestamp,
            )
        )
        if _rowcount(projection_result) != 1:
            raise RuntimeError("Executor failover projection lost its locked conversation")
    authority_id = task_id if task_id is not None else conversation_id
    transition_id = f"epin_{authority_id}_{generation}"
    notice_id = f"executor_failover:{authority_id}:{generation}"
    state_caveat = "The controller did not replay any in-flight, accepted-unknown, or partially delivered operation."
    payload = {
        "event": "system_notice",
        "type": "system_notice",
        "kind": "executor_failover",
        "notice_id": notice_id,
        "old_executor_id": expected_executor_id,
        "new_executor_id": new_executor_id,
        "reason": reason,
        "state_caveat": state_caveat,
        "replay_claim": False,
        "message": (
            f"Executor changed from '{expected_executor_id}' to '{new_executor_id}': "
            f"{reason}. {state_caveat}"
        ),
    }
    payload["text"] = payload["message"]
    session.add(
        ExecutorPinTransitionRow(
            transition_id=transition_id,
            scope_type="task" if task_id else "conversation",
            scope_id=task_id or conversation_id,
            generation=generation,
            old_executor_id=expected_executor_id,
            new_executor_id=new_executor_id,
            reason=reason,
            state_caveat=state_caveat,
            notice_id=notice_id,
        )
    )
    await session.flush()
    if conversation_id:
        conversation = locked_conversation or await get_conversation(session, conversation_id)
        active = (
            await session.get(Session, conversation.active_session_id)
            if conversation is not None and conversation.active_session_id
            else None
        )
        intaris_session_id = getattr(active, "intaris_session_id", None)
        user_email = getattr(active, "user_email", None)
        agent_id = getattr(active, "agent_id", None)
        idempotency_key = f"{intaris_session_id or conversation_id}:executor_failover:{notice_id}"
        payload["session_id"] = intaris_session_id or conversation_id
        payload["idempotency_key"] = idempotency_key
        payload["user_email"] = user_email
        payload["agent_id"] = agent_id
        session.add(
            ExecutorPinNoticeOutboxRow(
                outbox_id=f"epout_{conversation_id}_{generation}",
                transition_id=transition_id,
                conversation_id=conversation_id,
                intaris_session_id=intaris_session_id,
                idempotency_key=idempotency_key,
                user_email=user_email,
                agent_id=agent_id,
                payload=payload,
            )
        )
    await session.flush()
    return True, generation, notice_id


async def canonicalize_executor_pin_source(
    session: AsyncSession,
    *,
    conversation_id: str | None,
    task_id: str | None,
    expected_executor_id: str,
    expected_generation: int,
    source: str,
) -> bool:
    """Canonicalize legacy provenance under the authoritative pin CAS."""
    if task_id and not conversation_id:
        return False

    def legacy(column: Any) -> Any:
        return column.is_(None) | (column == "initial")

    if task_id:
        conversation = await session.scalar(
            select(Conversation)
            .where(Conversation.conversation_id == conversation_id)
            .with_for_update()
        )
        if conversation is None:
            return False
        task_result = await session.execute(
            update(Task)
            .where(
                Task.task_id == task_id,
                Task.active_executor_id == expected_executor_id,
                Task.active_executor_generation == expected_generation,
                legacy(Task.active_executor_source),
            )
            .values(active_executor_source=source)
        )
        if not _rowcount(task_result):
            return False
        projection = await session.execute(
            update(Conversation)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.active_executor_id == expected_executor_id,
                Conversation.active_executor_generation == expected_generation,
            )
            .values(active_executor_source=source)
        )
        if _rowcount(projection) != 1:
            raise RuntimeError("Executor provenance projection lost its locked conversation")
        await session.flush()
        return True
    if conversation_id:
        result = await session.execute(
            update(Conversation)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.active_executor_id == expected_executor_id,
                Conversation.active_executor_generation == expected_generation,
                legacy(Conversation.active_executor_source),
            )
            .values(active_executor_source=source)
        )
        await session.flush()
        return bool(_rowcount(result))
    return False


async def mark_executor_unavailable(
    session: AsyncSession,
    *,
    conversation_id: str | None,
    task_id: str | None,
    expected_executor_id: str,
    expected_generation: int,
    observed_at: datetime | None = None,
) -> tuple[bool, datetime | None]:
    """Persist the first unavailable observation without changing the pin."""
    if observed_at is None:
        from cognis.store.coordination import database_now

        observed_at = await database_now(session)
    if task_id and conversation_id:
        # All task+conversation pin mutations lock conversation first.  Keep the
        # projection in a savepoint so a stale/missing projection cannot leave
        # the authoritative task row changed in the caller's transaction.
        class _ProjectionFailed(RuntimeError):
            pass

        try:
            async with session.begin_nested():
                conversation = await session.scalar(
                    select(Conversation)
                    .where(Conversation.conversation_id == conversation_id)
                    .with_for_update()
                )
                if conversation is None:
                    return False, None
                result = await session.execute(
                    update(Task)
                    .where(
                        Task.task_id == task_id,
                        Task.active_executor_id == expected_executor_id,
                        Task.active_executor_generation == expected_generation,
                        Task.active_executor_unavailable_since.is_(None),
                    )
                    .values(active_executor_unavailable_since=observed_at, updated_at=observed_at)
                )
                if not _rowcount(result):
                    winning_timestamp = await session.scalar(
                        select(Task.active_executor_unavailable_since).where(
                            Task.task_id == task_id
                        )
                    )
                    return False, winning_timestamp
                projection = await session.execute(
                    update(Conversation)
                    .where(
                        Conversation.conversation_id == conversation_id,
                        Conversation.active_executor_id == expected_executor_id,
                        Conversation.active_executor_generation == expected_generation,
                        Conversation.active_executor_unavailable_since.is_(None),
                    )
                    .values(
                        active_executor_unavailable_since=observed_at,
                        updated_at=observed_at,
                    )
                )
                if _rowcount(projection) != 1:
                    raise _ProjectionFailed
                await session.flush()
        except _ProjectionFailed:
            winning_timestamp = await session.scalar(
                select(Task.active_executor_unavailable_since).where(Task.task_id == task_id)
            )
            return False, winning_timestamp
        winning_timestamp = await session.scalar(
            select(Task.active_executor_unavailable_since).where(Task.task_id == task_id)
        )
        return True, winning_timestamp
    if task_id:
        result = await session.execute(
            update(Task)
            .where(
                Task.task_id == task_id,
                Task.active_executor_id == expected_executor_id,
                Task.active_executor_generation == expected_generation,
                Task.active_executor_unavailable_since.is_(None),
            )
            .values(active_executor_unavailable_since=observed_at, updated_at=observed_at)
        )
        await session.flush()
        if _rowcount(result):
            winning_timestamp = await session.scalar(
                select(Task.active_executor_unavailable_since).where(Task.task_id == task_id)
            )
            return True, winning_timestamp
        winning_timestamp = await session.scalar(
            select(Task.active_executor_unavailable_since).where(Task.task_id == task_id)
        )
        return False, winning_timestamp
    if conversation_id:
        result = await session.execute(
            update(Conversation)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.active_executor_id == expected_executor_id,
                Conversation.active_executor_generation == expected_generation,
                Conversation.active_executor_unavailable_since.is_(None),
            )
            .values(active_executor_unavailable_since=observed_at, updated_at=observed_at)
        )
        await session.flush()
        if _rowcount(result):
            winning_timestamp = await session.scalar(
                select(Conversation.active_executor_unavailable_since).where(
                    Conversation.conversation_id == conversation_id
                )
            )
            return True, winning_timestamp
        winning_timestamp = await session.scalar(
            select(Conversation.active_executor_unavailable_since).where(
                Conversation.conversation_id == conversation_id
            )
        )
        return False, winning_timestamp
    return False, None


async def clear_executor_unavailable(
    session: AsyncSession,
    *,
    conversation_id: str | None,
    task_id: str | None,
    expected_executor_id: str,
    expected_generation: int,
) -> bool:
    """Clear an unavailable marker after same-ID reconnect."""
    if task_id:
        result = await session.execute(
            update(Task)
            .where(
                Task.task_id == task_id,
                Task.active_executor_id == expected_executor_id,
                Task.active_executor_generation == expected_generation,
            )
            .values(active_executor_unavailable_since=None)
        )
        if _rowcount(result) and conversation_id:
            await session.execute(
                update(Conversation)
                .where(
                    Conversation.conversation_id == conversation_id,
                    Conversation.active_executor_id == expected_executor_id,
                    Conversation.active_executor_generation == expected_generation,
                )
                .values(
                    active_executor_unavailable_since=None,
                    active_executor_generation=expected_generation,
                )
            )
        await session.flush()
        return bool(_rowcount(result))
    if conversation_id:
        result = await session.execute(
            update(Conversation)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.active_executor_id == expected_executor_id,
                Conversation.active_executor_generation == expected_generation,
            )
            .values(active_executor_unavailable_since=None)
        )
        await session.flush()
        return bool(_rowcount(result))
    return False


async def reset_conversation_active_executor(
    session: AsyncSession,
    conversation_id: str,
) -> bool:
    """Clear the active executor pin and lifecycle metadata for a conversation."""

    return await set_conversation_active_executor(session, conversation_id, None)


async def touch_conversation(
    session: AsyncSession, conversation_id: str, when: datetime | None = None
) -> bool:
    """Update conversation timestamps after activity."""

    conversation = await get_conversation(session, conversation_id)
    if conversation is None:
        return False
    timestamp = when or datetime.now(UTC)
    conversation.last_message_at = timestamp
    conversation.updated_at = timestamp
    await session.flush()
    return True


async def mark_conversation_unread(
    session: AsyncSession, conversation_id: str, when: datetime | None = None
) -> bool:
    """Mark a conversation as unread by advancing its activity timestamp."""

    conversation = await get_conversation(session, conversation_id)
    if conversation is None:
        return False
    timestamp = when or datetime.now(UTC)
    conversation.last_message_at = timestamp
    conversation.updated_at = timestamp
    await session.flush()
    return True


async def set_conversation_status(session: AsyncSession, conversation_id: str, status: str) -> bool:
    """Set conversation lifecycle status."""

    conversation = await get_conversation(session, conversation_id)
    if conversation is None:
        return False
    conversation.status = status
    conversation.updated_at = datetime.now(UTC)
    if status == "deleted":
        from cognis.store.models import DocumentDraftRow

        await session.execute(
            delete(DocumentDraftRow).where(DocumentDraftRow.conversation_id == conversation_id)
        )
    await session.flush()
    return True


async def list_conversation_sessions(
    session: AsyncSession,
    conversation_id: str,
    *,
    parent_session_id: str | None = None,
    parent_only: bool | None = None,
    root_only: bool = False,
    statuses: list[str] | None = None,
    order: str = "asc",
    limit: int | None = None,
    include_internal: bool = False,
) -> list[Session]:
    """List sessions for a conversation with optional bounded filters."""

    stmt = select(Session).where(Session.conversation_id == conversation_id)
    if not include_internal:
        stmt = stmt.where(_not_internal_child_clause())
    if parent_session_id is not None:
        stmt = stmt.where(Session.parent_session_id == parent_session_id)
    elif parent_only is True:
        stmt = stmt.where(Session.parent_session_id.is_not(None))
    elif root_only:
        stmt = stmt.where(Session.parent_session_id.is_(None))
    if statuses:
        stmt = stmt.where(Session.status.in_(statuses))
    if order == "desc":
        stmt = stmt.order_by(Session.started_at.desc(), Session.session_id.desc())
    else:
        stmt = stmt.order_by(Session.started_at, Session.session_id)
    if limit is not None:
        stmt = stmt.limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_child_session_continuation_chain(
    session: AsyncSession,
    session_id: str,
    *,
    max_depth: int = 1000,
    include_root: bool = False,
) -> tuple[list[Session], bool]:
    """Return a bounded rotation lane, optionally including workflow roots."""

    first = await session.get(Session, session_id)
    if first is None or (first.parent_session_id is None and not include_root):
        return ([first] if first is not None else []), False

    rows = await list_conversation_sessions(
        session,
        first.conversation_id,
        parent_session_id=first.parent_session_id,
        root_only=first.parent_session_id is None,
        include_internal=True,
    )
    lane_rows = {
        row.session_id: row
        for row in rows
        if row.user_email == first.user_email
        and row.activity_scope_id == first.activity_scope_id
        and row.agent_id == first.agent_id
        and row.delegation_mode == first.delegation_mode
        and row.delegation_task == first.delegation_task
    }
    if max_depth < 1:
        return [first], True

    visited = {first.session_id}
    current = first
    predecessors: list[Session] = []
    invalid_lineage = False
    while current.previous_session_id is not None:
        predecessor = lane_rows.get(current.previous_session_id)
        if predecessor is None:
            # A predecessor outside this activity scope is an intentional
            # lineage boundary. Any other missing or incompatible predecessor
            # would silently omit history, so make the scoped route fail closed.
            prior = await session.get(Session, current.previous_session_id)
            is_scope_boundary = prior is not None and (
                prior.conversation_id == first.conversation_id
                and prior.parent_session_id == first.parent_session_id
                and prior.user_email == first.user_email
                and prior.agent_id == first.agent_id
                and prior.delegation_mode == first.delegation_mode
                and prior.delegation_task == first.delegation_task
                and prior.activity_scope_id != first.activity_scope_id
            )
            if not is_scope_boundary:
                invalid_lineage = True
            break
        if predecessor.session_id in visited:
            invalid_lineage = True
            break
        if len(predecessors) + 1 >= max_depth:
            invalid_lineage = True
            break
        predecessors.append(predecessor)
        visited.add(predecessor.session_id)
        current = predecessor

    successors_by_previous: dict[str, list[Session]] = {}
    for row in lane_rows.values():
        if row.previous_session_id is not None:
            successors_by_previous.setdefault(row.previous_session_id, []).append(row)

    current = predecessors[-1] if predecessors else first
    chain = [current]
    forward_visited = {current.session_id}
    while True:
        successors = successors_by_previous.get(current.session_id, [])
        if not successors:
            break
        if len(successors) != 1:
            invalid_lineage = True
            break
        successor = successors[0]
        if successor.session_id in forward_visited:
            invalid_lineage = True
            break
        if len(chain) >= max_depth:
            invalid_lineage = True
            break
        chain.append(successor)
        forward_visited.add(successor.session_id)
        current = successor

    if first.session_id not in forward_visited:
        invalid_lineage = True
    return chain, invalid_lineage


async def list_active_delegation_sessions(
    session: AsyncSession,
    *,
    user_email: str,
    limit: int = 201,
    controller_conversation_id: str | None = None,
) -> list[Session]:
    """Return bounded active child sessions across the user's conversations."""

    # Scope lookup needs two columns, not an ORM alias and its full proxy graph.
    active_scope = select(Session.session_id, Session.activity_scope_id).subquery()
    result = await session.execute(
        select(Session)
        .join(Conversation, Conversation.conversation_id == Session.conversation_id)
        .join(active_scope, active_scope.c.session_id == Conversation.active_session_id)
        .where(
            Session.user_email == user_email,
            Session.parent_session_id.is_not(None),
            Session.status == "active",
            _not_internal_child_clause(),
            *(
                [Session.conversation_id == controller_conversation_id]
                if controller_conversation_id is not None
                else []
            ),
            Session.activity_scope_id == active_scope.c.activity_scope_id,
        )
        .order_by(Session.updated_at.desc(), Session.started_at.desc())
        .limit(max(1, min(limit, 501)))
    )
    return list(result.scalars().all())


async def list_delegation_sessions_in_active_scope(
    session: AsyncSession,
    *,
    user_email: str,
    controller_conversation_id: str,
    limit: int = 100,
) -> list[Session]:
    """List delegated sessions in the controller conversation's active scope."""

    active_scope = select(Session.session_id, Session.activity_scope_id).subquery()
    result = await session.execute(
        select(Session)
        .join(
            Conversation,
            and_(
                Conversation.conversation_id == controller_conversation_id,
                Conversation.active_session_id.is_not(None),
            ),
        )
        .join(active_scope, active_scope.c.session_id == Conversation.active_session_id)
        .where(
            Session.user_email == user_email,
            Session.conversation_id == controller_conversation_id,
            Session.parent_session_id.is_not(None),
            Session.activity_scope_id == active_scope.c.activity_scope_id,
            _not_internal_child_clause(),
        )
        .order_by(Session.updated_at.desc(), Session.started_at.desc())
        .limit(max(1, min(limit, 100)))
    )
    return list(result.scalars().all())


async def list_conversation_intaris_session_ids(
    session: AsyncSession, conversation_id: str
) -> list[str]:
    """Return Intaris session identifiers for all sessions in one conversation."""

    rows = await list_conversation_sessions(session, conversation_id)
    return [row.intaris_session_id or row.session_id for row in rows]


async def list_sessions_by_intaris_session_ids(
    session: AsyncSession,
    session_ids: list[str],
) -> list[Session]:
    """Resolve Intaris search session IDs back to Cognis session rows."""

    ids = [item for item in dict.fromkeys(session_ids) if item]
    if not ids:
        return []
    result = await session.execute(
        select(Session)
        .where(sa.or_(Session.intaris_session_id.in_(ids), Session.session_id.in_(ids)))
        .order_by(Session.started_at, Session.session_id)
    )
    return list(result.scalars().all())


async def get_root_session_chain(
    session: AsyncSession,
    conversation_id: str,
    active_session_id: str,
    *,
    max_depth: int = 1000,
) -> tuple[list[Session], bool]:
    """Walk the root-session lineage backwards via ``previous_session_id``.

    Returns ``(chain, truncated)`` where *chain* is a list of session
    rows ordered oldest-first (the active session is last) and
    *truncated* is ``True`` when the lineage exceeded *max_depth*.
    Only follows root sessions (``parent_session_id IS NULL``).
    Uses a visited set for cycle detection.
    """

    chain: list[Session] = []
    visited: set[str] = set()
    current_id: str | None = active_session_id
    truncated = False

    while current_id and len(chain) < max_depth:
        if current_id in visited:
            break
        visited.add(current_id)
        row = await get_session_row(session, current_id)
        if row is None:
            break
        if row.conversation_id != conversation_id:
            break
        # Only follow root sessions (skip delegation sub-sessions)
        if row.parent_session_id is not None:
            break
        chain.append(row)
        current_id = row.previous_session_id

    if current_id and current_id not in visited:
        truncated = True

    chain.reverse()
    return chain, truncated


async def get_root_session_chain_page(
    session: AsyncSession,
    conversation_id: str,
    active_session_id: str,
    *,
    before_session_id: str | None = None,
    max_depth: int = 1000,
) -> tuple[list[Session], bool]:
    """Return root-session lineage up to an optional upper-bound session.

    The returned chain is oldest-first and excludes ``before_session_id``.
    This supports latest-first history pages without loading session events
    from the whole lineage.
    """

    chain: list[Session] = []
    visited: set[str] = set()
    current_id: str | None = active_session_id
    truncated = False
    include_current = before_session_id is None

    while current_id and len(chain) < max_depth:
        if current_id in visited:
            break
        visited.add(current_id)
        row = await get_session_row(session, current_id)
        if row is None:
            break
        if row.conversation_id != conversation_id:
            break
        if row.parent_session_id is not None:
            break
        if before_session_id is not None and row.session_id == before_session_id:
            include_current = True
        if include_current:
            chain.append(row)
        current_id = row.previous_session_id

    if current_id and current_id not in visited:
        truncated = True

    chain.reverse()
    return chain, truncated


async def delete_conversation(session: AsyncSession, conversation_id: str) -> int:
    """Hard-delete a conversation row."""

    from cognis.store.models import DocumentDraftRow

    await session.execute(
        delete(DocumentDraftRow).where(DocumentDraftRow.conversation_id == conversation_id)
    )
    result = await session.execute(
        delete(Conversation).where(Conversation.conversation_id == conversation_id)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0)


# --- Sessions ---


async def create_session(
    session: AsyncSession,
    conversation_id: str,
    user_email: str,
    agent_id: str,
    *,
    agent_profile_id: str | None = None,
    model_override: str | None = None,
    model_override_provider_id: str | None = None,
    reasoning_effort_override: str | None = None,
    fast_mode_override: bool | None = None,
    runtime_override_revision: int = 0,
    parent_session_id: str | None = None,
    previous_session_id: str | None = None,
    source_session_id: str | None = None,
    delegation_mode: str | None = None,
    delegation_task: str | None = None,
    delegation_metadata: dict[str, Any] | None = None,
    status: str = "active",
    intaris_session_id: str | None = None,
    mnemory_session_id: str | None = None,
    session_id: str | None = None,
    activity_scope_id: str | None = None,
) -> Session:
    """Create a new session row."""

    resolved_session_id = session_id or f"sess_{uuid.uuid4().hex}"
    artifact_scope_id = resolved_session_id
    if previous_session_id:
        previous = await session.get(Session, previous_session_id)
        if (
            previous is not None
            and previous.user_email == user_email
            and previous.agent_id == agent_id
            and previous.conversation_id == conversation_id
            and previous.parent_session_id == parent_session_id
        ):
            artifact_scope_id = previous.artifact_scope_id or previous.session_id
    session_row = Session(
        session_id=resolved_session_id,
        artifact_scope_id=artifact_scope_id,
        activity_scope_id=activity_scope_id or resolved_session_id,
        conversation_id=conversation_id,
        parent_session_id=parent_session_id,
        previous_session_id=previous_session_id,
        source_session_id=source_session_id,
        user_email=user_email,
        agent_id=agent_id,
        agent_profile_id=agent_profile_id,
        model_override=model_override,
        model_override_provider_id=model_override_provider_id,
        reasoning_effort_override=reasoning_effort_override,
        fast_mode_override=fast_mode_override,
        runtime_override_revision=runtime_override_revision,
        delegation_mode=delegation_mode,
        delegation_task=delegation_task,
        delegation_metadata=delegation_metadata or {},
        status=status,
        intaris_session_id=intaris_session_id,
        mnemory_session_id=mnemory_session_id,
    )
    session.add(session_row)
    await session.flush()
    if source_session_id:
        from cognis.core.artifact_entitlements import inherit_session_content

        await session.run_sync(inherit_session_content, session_row)
    if session_row.intaris_session_id:
        from cognis.api.chat_v2.work_projection_eager import (
            initialize_session_work_projection,
        )

        await initialize_session_work_projection(session, session_row)
    return session_row


async def set_session_agent_profile_id(
    session: AsyncSession,
    session_id: str,
    agent_profile_id: str | None,
) -> bool:
    """Persist the selected runtime profile for a session."""

    session_row = await get_session_row(session, session_id)
    if session_row is None:
        return False
    session_row.agent_profile_id = agent_profile_id
    session_row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def get_session_row(session: AsyncSession, session_id: str) -> Session | None:
    """Get a session row by ID."""

    result = await session.execute(select(Session).where(Session.session_id == session_id))
    return result.scalar_one_or_none()


async def get_session_for_update(session: AsyncSession, session_id: str) -> Session | None:
    """Get and lock a session row for a lifecycle transition."""

    result = await session.execute(
        select(Session).where(Session.session_id == session_id).with_for_update()
    )
    return result.scalar_one_or_none()


async def get_latest_active_session_for_conversation(
    session: AsyncSession,
    conversation_id: str,
) -> Session | None:
    """Get the most recent active/idle session for a conversation.

    Used for task result delivery as a fallback when the conversation's
    ``active_session_id`` field is not yet populated.
    """
    result = await session.execute(
        select(Session)
        .where(
            Session.conversation_id == conversation_id,
            Session.status.in_(["active", "idle"]),
            Session.parent_session_id.is_(None),
        )
        .order_by(Session.started_at.desc(), Session.session_id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_active_activity_scope_id(
    session: AsyncSession,
    conversation_id: str,
) -> str | None:
    """Return the active activity scope for a conversation, or fail closed."""

    result = await session.execute(
        select(Session.activity_scope_id)
        .join(Conversation, Conversation.active_session_id == Session.session_id)
        .where(Conversation.conversation_id == conversation_id)
        .limit(1)
    )
    value = result.scalar_one_or_none()
    return str(value) if value else None


async def list_activity_scope_ids_by_session(
    session: AsyncSession,
    session_ids: list[str],
) -> dict[str, str]:
    """Resolve activity scopes for multiple origin sessions in one query."""

    ids = sorted({session_id for session_id in session_ids if session_id})
    if not ids:
        return {}
    result = await session.execute(
        select(Session.session_id, Session.activity_scope_id).where(Session.session_id.in_(ids))
    )
    return {
        str(session_id): str(activity_scope_id)
        for session_id, activity_scope_id in result.all()
        if activity_scope_id
    }


async def origin_session_is_in_active_scope(
    session: AsyncSession,
    *,
    conversation_id: str,
    origin_session_id: str | None,
) -> bool:
    """Return whether an origin session belongs to the current activity scope."""

    if not origin_session_id:
        return False
    active_session = _ACTIVE_SESSION
    result = await session.execute(
        select(Session.session_id)
        .join(
            Conversation,
            and_(
                Conversation.conversation_id == conversation_id,
                Conversation.active_session_id.is_not(None),
            ),
        )
        .join(active_session, active_session.session_id == Conversation.active_session_id)
        .where(
            Session.session_id == origin_session_id,
            Session.activity_scope_id == active_session.activity_scope_id,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


_COMPACTION_LINEAGE_LIMIT = 64


async def compaction_session_lineage(session: AsyncSession, session_id: str) -> list[str]:
    """Return ``session_id`` and the sessions it continues by compaction, newest first.

    Compaction rotation keeps the conversation and replaces the session. Each
    step back must reach a predecessor of the same conversation, person and
    agent that ended as ``compacted`` and whose only successor is the session
    walked from. A reset, a new step attempt or an ambiguous chain ends it.
    """
    lineage = [session_id]
    current = await session.get(Session, session_id)
    for _ in range(_COMPACTION_LINEAGE_LIMIT):
        if current is None or not current.previous_session_id:
            break
        previous = await session.get(Session, current.previous_session_id)
        if (
            previous is None
            or previous.session_id in lineage
            or previous.conversation_id != current.conversation_id
            or previous.user_email != current.user_email
            or previous.agent_id != current.agent_id
            or previous.completion_reason != "compacted"
        ):
            break
        successors = await session.scalars(
            select(Session.session_id)
            .where(Session.previous_session_id == previous.session_id)
            .limit(2)
        )
        if list(successors) != [current.session_id]:
            break
        lineage.append(previous.session_id)
        current = previous
    return lineage


async def latest_compaction_successor(session: AsyncSession, session_id: str) -> str:
    """Return the newest session that continues ``session_id`` by compaction.

    The forward counterpart of ``compaction_session_lineage``: records bound
    to a session before a mid-turn compaction (a step run, for example) still
    name the predecessor.
    """
    current = await session.get(Session, session_id)
    seen = {session_id}
    for _ in range(_COMPACTION_LINEAGE_LIMIT):
        if current is None or current.completion_reason != "compacted":
            break
        successors = list(
            await session.scalars(
                select(Session).where(Session.previous_session_id == current.session_id).limit(2)
            )
        )
        if len(successors) != 1:
            break
        successor = successors[0]
        if (
            successor.session_id in seen
            or successor.conversation_id != current.conversation_id
            or successor.user_email != current.user_email
            or successor.agent_id != current.agent_id
        ):
            break
        seen.add(successor.session_id)
        current = successor
    return current.session_id if current is not None else session_id


def _normalize_session_todo_items(todos: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize controller-owned TODO rows before persistence."""

    if not isinstance(todos, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in todos:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        status = item.get("status")
        priority = item.get("priority")
        normalized.append(
            {
                "content": content,
                "status": status if isinstance(status, str) and status else "pending",
                **({"priority": priority} if isinstance(priority, str) and priority else {}),
            }
        )
    return normalized


async def _lock_todo_replacement(session: AsyncSession, scope: str, identifier: str) -> None:
    """Serialize PostgreSQL TODO full-replacements for one TODO owner.

    The replace helpers intentionally use DELETE + INSERT to preserve full
    replacement semantics. Under PostgreSQL concurrent transactions can both
    miss the other transaction's uncommitted DELETE/INSERT state and collide on
    the composite primary key. A transaction-scoped advisory lock keeps those
    replacements ordered without changing SQLite/local behavior.
    """

    bind = session.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name != "postgresql":
        return
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"todo-replace:{scope}:{identifier}"},
    )


async def lock_conversation_activity_scope(
    session: AsyncSession,
    conversation_id: str,
) -> None:
    """Serialize provenance reads with conversation activity-scope transitions."""

    await _lock_todo_replacement(session, "conversation", conversation_id)


async def list_session_todos(
    session: AsyncSession,
    session_id: str,
) -> list[dict[str, Any]]:
    """Return authoritative TODO state for a session."""

    result = await session.execute(
        select(SessionTodo)
        .where(SessionTodo.session_id == session_id)
        .order_by(SessionTodo.position.asc())
    )
    todos: list[dict[str, Any]] = []
    for row in result.scalars().all():
        item: dict[str, Any] = {
            "content": row.content,
            "status": row.status,
        }
        if row.priority:
            item["priority"] = row.priority
        todos.append(item)
    return todos


async def list_session_todos_by_session(
    session: AsyncSession,
    session_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """Return authoritative TODO state for multiple sessions in one query."""

    ids = sorted({session_id for session_id in session_ids if session_id})
    if not ids:
        return {}
    result = await session.execute(
        select(SessionTodo)
        .where(SessionTodo.session_id.in_(ids))
        .order_by(SessionTodo.session_id.asc(), SessionTodo.position.asc())
    )
    todos_by_session: dict[str, list[dict[str, Any]]] = {session_id: [] for session_id in ids}
    for row in result.scalars().all():
        item: dict[str, Any] = {"content": row.content, "status": row.status}
        if row.priority:
            item["priority"] = row.priority
        todos_by_session[row.session_id].append(item)
    return todos_by_session


async def list_conversation_todos(
    session: AsyncSession,
    conversation_id: str,
) -> list[dict[str, Any]]:
    """Return authoritative TODO state for a conversation."""

    result = await session.execute(
        select(ConversationTodo)
        .where(ConversationTodo.conversation_id == conversation_id)
        .order_by(ConversationTodo.position.asc())
    )
    todos: list[dict[str, Any]] = []
    for row in result.scalars().all():
        item: dict[str, Any] = {
            "content": row.content,
            "status": row.status,
        }
        if row.priority:
            item["priority"] = row.priority
        todos.append(item)
    return todos


async def list_conversation_todos_by_conversation(
    session: AsyncSession,
    conversation_ids: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """Return authoritative TODO state for many conversations in one query."""

    ids = sorted({conversation_id for conversation_id in conversation_ids if conversation_id})
    if not ids:
        return {}
    result = await session.execute(
        select(ConversationTodo)
        .where(ConversationTodo.conversation_id.in_(ids))
        .order_by(ConversationTodo.conversation_id.asc(), ConversationTodo.position.asc())
    )
    todos: dict[str, list[dict[str, Any]]] = {}
    for row in result.scalars().all():
        item: dict[str, Any] = {
            "content": row.content,
            "status": row.status,
        }
        if row.priority:
            item["priority"] = row.priority
        todos.setdefault(row.conversation_id, []).append(item)
    return todos


async def replace_session_todos(
    session: AsyncSession,
    session_id: str,
    todos: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Atomically replace session-scoped TODO state.

    An empty list is an explicit clear, matching OpenCode's TODO semantics.
    The returned list is the normalized persisted shape.
    """

    normalized = _normalize_session_todo_items(todos)
    await _lock_todo_replacement(session, "session", session_id)
    now = datetime.now(UTC)
    await session.execute(delete(SessionTodo).where(SessionTodo.session_id == session_id))
    if normalized:
        session.add_all(
            SessionTodo(
                session_id=session_id,
                position=position,
                content=item["content"],
                status=item["status"],
                priority=item.get("priority"),
                created_at=now,
                updated_at=now,
            )
            for position, item in enumerate(normalized)
        )
    await session.execute(
        update(Session).where(Session.session_id == session_id).values(updated_at=now)
    )
    await session.flush()
    return normalized


async def replace_conversation_todos(
    session: AsyncSession,
    conversation_id: str,
    todos: list[dict[str, Any]] | None,
    *,
    source_session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Atomically replace conversation-scoped TODO state.

    An empty list is an explicit clear, matching OpenCode's TODO semantics.
    The returned list is the normalized persisted shape.
    """

    normalized = _normalize_session_todo_items(todos)
    await _lock_todo_replacement(session, "conversation", conversation_id)
    if source_session_id is not None and not await origin_session_is_in_active_scope(
        session,
        conversation_id=conversation_id,
        origin_session_id=source_session_id,
    ):
        return normalized
    now = datetime.now(UTC)
    await session.execute(
        delete(ConversationTodo).where(ConversationTodo.conversation_id == conversation_id)
    )
    if normalized:
        session.add_all(
            ConversationTodo(
                conversation_id=conversation_id,
                position=position,
                content=item["content"],
                status=item["status"],
                priority=item.get("priority"),
                created_at=now,
                updated_at=now,
            )
            for position, item in enumerate(normalized)
        )
    await session.execute(
        update(Conversation)
        .where(Conversation.conversation_id == conversation_id)
        .values(updated_at=now)
    )
    await session.flush()
    return normalized


async def copy_session_todos(
    session: AsyncSession,
    *,
    source_session_id: str,
    target_session_id: str,
) -> list[dict[str, Any]]:
    """Copy authoritative TODO state between sessions."""

    todos = await list_session_todos(session, source_session_id)
    return await replace_session_todos(session, target_session_id, todos)


async def set_session_intaris_session_id(
    session: AsyncSession, session_id: str, intaris_session_id: str
) -> bool:
    """Persist Intaris correlation ID for a session."""

    session_row = await get_session_row(session, session_id)
    if session_row is None:
        return False
    session_row.intaris_session_id = intaris_session_id
    session_row.updated_at = datetime.now(UTC)
    await session.flush()
    from cognis.api.chat_v2.work_projection_eager import initialize_session_work_projection

    await initialize_session_work_projection(session, session_row)
    return True


async def set_session_mnemory_session_id(
    session: AsyncSession, session_id: str, mnemory_session_id: str
) -> bool:
    """Persist Mnemory correlation ID for a session."""

    session_row = await get_session_row(session, session_id)
    if session_row is None:
        return False
    session_row.mnemory_session_id = mnemory_session_id
    session_row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def set_session_status(
    session: AsyncSession,
    session_id: str,
    status: str,
    *,
    idle_since: datetime | None = None,
    completed_at: datetime | None = None,
    result_summary: str | None = None,
    result_content: str | None = None,
    completion_reason: str | None = None,
    allowed_from: set[str] | frozenset[str] | None = None,
) -> bool:
    """Update session lifecycle state and timestamps."""

    session_row = await get_session_for_update(session, session_id)
    if session_row is None:
        return False
    if session_row.status in {"completed", "failed", "cancelled", "terminated"}:
        return False
    if allowed_from is not None and session_row.status not in allowed_from:
        return False
    session_row.status = status
    session_row.idle_since = idle_since
    session_row.completed_at = completed_at
    if result_summary is not None:
        session_row.result_summary = result_summary
    if result_content is not None:
        session_row.result_content = result_content
    if completion_reason is not None:
        session_row.completion_reason = completion_reason
    session_row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def update_session_status(
    session: AsyncSession,
    session_id: str,
    status: str,
    *,
    idle_since: datetime | None = None,
    completed_at: datetime | None = None,
    result_summary: str | None = None,
    result_content: str | None = None,
    completion_reason: str | None = None,
) -> bool:
    """Backward-compatible alias for updating session lifecycle state."""

    return await set_session_status(
        session,
        session_id,
        status,
        idle_since=idle_since,
        completed_at=completed_at,
        result_summary=result_summary,
        result_content=result_content,
        completion_reason=completion_reason,
    )


async def set_session_idle(
    session: AsyncSession, session_id: str, idle_since: datetime | None = None
) -> bool:
    """Mark a session idle."""

    return await set_session_status(
        session,
        session_id,
        "idle",
        idle_since=idle_since or datetime.now(UTC),
        allowed_from={"active", "idle"},
    )


async def set_session_active(session: AsyncSession, session_id: str) -> bool:
    """Mark a session active again after it was idle."""

    return await set_session_status(
        session,
        session_id,
        "active",
        allowed_from={"active", "idle"},
    )


async def list_child_sessions(session: AsyncSession, parent_session_id: str) -> list[Session]:
    """List all direct child sessions for a parent session."""

    result = await session.execute(
        select(Session)
        .where(Session.parent_session_id == parent_session_id)
        .where(_not_internal_child_clause())
        .order_by(Session.started_at, Session.session_id)
    )
    return list(result.scalars().all())


async def list_stale_active_sessions(
    session: AsyncSession, updated_before: datetime
) -> list[Session]:
    """List active sessions that have not been updated recently."""

    result = await session.execute(
        select(Session)
        .where(Session.status == "active")
        .where(Session.updated_at < updated_before)
        .order_by(Session.updated_at, Session.session_id)
    )
    return list(result.scalars().all())


async def delete_sessions_for_conversation(session: AsyncSession, conversation_id: str) -> int:
    """Hard-delete all sessions for a conversation."""

    result = await session.execute(
        delete(Session).where(Session.conversation_id == conversation_id)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0)


# --- Secrets ---


async def get_secret(
    session: AsyncSession,
    user_email: str,
    name: str,
    scope: str = "user",
    agent_id: str | None = None,
) -> Secret | None:
    """Get a secret by user, name, scope, and optional agent_id."""
    query = select(Secret).where(
        Secret.user_email == user_email,
        Secret.name == name,
        Secret.scope == scope,
    )
    if agent_id is not None:
        query = query.where(Secret.agent_id == agent_id)
    else:
        query = query.where(Secret.agent_id.is_(None))
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def list_secrets(session: AsyncSession, user_email: str) -> list[Secret]:
    """List secrets for a user (metadata only, no decrypted values)."""
    result = await session.execute(select(Secret).where(Secret.user_email == user_email))
    return list(result.scalars().all())


async def get_credential_row(
    session: AsyncSession, user_email: str, credential_id: str
) -> CredentialRow | None:
    result = await session.execute(
        select(CredentialRow).where(
            CredentialRow.user_email == user_email,
            CredentialRow.credential_id == credential_id,
        )
    )
    return result.scalar_one_or_none()


async def list_credential_rows(session: AsyncSession, user_email: str) -> list[CredentialRow]:
    result = await session.execute(
        select(CredentialRow)
        .where(CredentialRow.user_email == user_email)
        .order_by(CredentialRow.label, CredentialRow.credential_id)
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


async def _initial_task_visibility(
    session: AsyncSession, project_id: str | None, source_session_id: str | None
) -> str:
    """Project tasks are project-visible unless spawned from a private conversation.

    A task created from a private conversation stays private so project
    sharing never widens what the author chose to keep private.
    """

    if not project_id:
        return "private"
    if source_session_id:
        result = await session.execute(
            select(Conversation.visibility)
            .join(Session, Session.conversation_id == Conversation.conversation_id)
            .where(Session.session_id == source_session_id)
            .limit(1)
        )
        source_visibility = result.scalar_one_or_none()
        if source_visibility == "private":
            return "private"
    return "project"


async def create_task(
    session: AsyncSession,
    *,
    created_by: str,
    agent_id: str,
    title: str,
    agent_profile_id: str | None = None,
    description: str = "",
    expected_output: str | None = None,
    status: str = "draft",
    priority: int = 0,
    created_by_agent_id: str | None = None,
    creation_origin: str | None = None,
    configured_by_agent_id: str | None = None,
    source_type: str = "api",
    source_ref: str | None = None,
    source_session_id: str | None = None,
    delivery_mode: str = "preferred_channel",
    delivery_target: str | None = None,
    completion_mode_family: str = "auto",
    allow_silent_completion: bool = False,
    on_finish_instructions: str | None = None,
    interaction_mode_override: str | None = None,
    step_profile_id: str | None = None,
    escalation_timeout_seconds: int | None = None,
    session_policy: dict[str, Any] | None = None,
    workflow_id: str | None = None,
    project_id: str | None = None,
    workspace_root: str | None = None,
    working_directory: str | None = None,
    workflow_state: dict[str, object] | None = None,
    queue_name: str = "default",
    scheduled_for: datetime | None = None,
    task_id: str | None = None,
) -> Task:
    """Create a new task."""
    from cognis.models.task import TaskDelivery, validate_task_delivery
    from cognis.models.workflow import CompletionDeliveryPolicy

    validate_task_delivery(
        TaskDelivery(mode=delivery_mode, target=delivery_target),
        CompletionDeliveryPolicy(
            completion_mode_family=completion_mode_family,
            allow_silent_completion=allow_silent_completion,
            on_finish_instructions=on_finish_instructions,
        ),
    )
    if working_directory and not workspace_root:
        workspace_root = working_directory
    if workspace_root and not working_directory:
        working_directory = workspace_root
    _validate_task_execution_paths(workspace_root, working_directory)
    row = Task(
        task_id=task_id or f"task_{uuid.uuid4().hex}",
        title=title,
        description=description,
        expected_output=expected_output,
        status=status,
        priority=priority,
        created_by=created_by,
        agent_id=agent_id,
        agent_profile_id=agent_profile_id,
        created_by_agent_id=created_by_agent_id,
        creation_origin=creation_origin,
        configured_by_agent_id=configured_by_agent_id,
        source_type=source_type,
        source_ref=source_ref,
        source_session_id=source_session_id,
        delivery_mode=delivery_mode,
        delivery_target=delivery_target,
        completion_mode_family=completion_mode_family,
        allow_silent_completion=allow_silent_completion,
        on_finish_instructions=on_finish_instructions,
        interaction_mode_override=interaction_mode_override,
        step_profile_id=step_profile_id,
        escalation_timeout_seconds=escalation_timeout_seconds,
        session_policy=session_policy,
        workflow_id=workflow_id,
        project_id=project_id,
        visibility=await _initial_task_visibility(session, project_id, source_session_id),
        workspace_root=workspace_root,
        working_directory=working_directory,
        workflow_state=workflow_state,
        queue_name=queue_name,
        scheduled_for=scheduled_for,
    )
    session.add(row)
    await session.flush()
    return row


def _validate_task_execution_paths(
    workspace_root: str | None, working_directory: str | None
) -> None:
    if not workspace_root or not working_directory:
        return
    root = Path(os.path.realpath(os.path.expanduser(workspace_root)))
    cwd = Path(os.path.realpath(os.path.expanduser(working_directory)))
    try:
        cwd.relative_to(root)
    except ValueError as exc:
        raise ValueError("working_directory must be equal to or inside workspace_root") from exc


async def get_task(session: AsyncSession, task_id: str) -> Task | None:
    """Get a task by ID."""
    result = await session.execute(select(Task).where(Task.task_id == task_id))
    return result.scalar_one_or_none()


async def count_tasks_by_source(
    session: AsyncSession, *, created_by: str, source_type: str, source_ref: str
) -> int:
    """Count an owner's tasks created from one source, in any status."""
    result = await session.execute(
        select(func.count())
        .select_from(Task)
        .where(
            Task.created_by == created_by,
            Task.source_type == source_type,
            Task.source_ref == source_ref,
        )
    )
    return int(result.scalar_one())


async def get_task_by_control_conversation_id(
    session: AsyncSession,
    conversation_id: str,
) -> Task | None:
    """Get the task that owns a persistent control conversation."""
    result = await session.execute(
        select(Task).where(Task.control_conversation_id == conversation_id).limit(1)
    )
    return result.scalar_one_or_none()


async def claim_task_control_conversation(
    session: AsyncSession,
    task_id: str,
    conversation_id: str,
) -> bool:
    """Atomically claim creation of a task's single control conversation."""

    result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id, Task.control_conversation_id.is_(None))
        .values(
            control_conversation_id=conversation_id,
            control_conversation_claimed_at=_utcnow(),
            updated_at=_utcnow(),
        )
    )
    await session.flush()
    if int(getattr(result, "rowcount", 0) or 0) == 1:
        from cognis.store.work_live_invalidation import invalidate_live_work_explicit

        await invalidate_live_work_explicit(
            session,
            conversation_ids={conversation_id},
            task_ids={task_id},
        )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def clear_task_control_conversation_claim(
    session: AsyncSession,
    task_id: str,
    conversation_id: str,
) -> bool:
    """Release a failed creator's claim without disturbing a newer winner."""

    result = await session.execute(
        update(Task)
        .where(
            Task.task_id == task_id,
            Task.control_conversation_id == conversation_id,
        )
        .values(
            control_conversation_id=None,
            control_conversation_claimed_at=None,
            updated_at=_utcnow(),
        )
    )
    await session.flush()
    if int(getattr(result, "rowcount", 0) or 0) == 1:
        from cognis.store.work_live_invalidation import invalidate_live_work_explicit

        await invalidate_live_work_explicit(
            session,
            conversation_ids={conversation_id},
            task_ids={task_id},
        )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def clear_stale_task_control_conversation_claim(
    session: AsyncSession,
    task_id: str,
    conversation_id: str,
    *,
    claimed_before: datetime,
) -> bool:
    """Atomically release a control-chat claim only while its lease remains stale."""

    result = await session.execute(
        update(Task)
        .where(
            Task.task_id == task_id,
            Task.control_conversation_id == conversation_id,
            Task.control_conversation_claimed_at.is_not(None),
            Task.control_conversation_claimed_at < claimed_before,
        )
        .values(
            control_conversation_id=None,
            control_conversation_claimed_at=None,
            updated_at=_utcnow(),
        )
    )
    await session.flush()
    if int(getattr(result, "rowcount", 0) or 0) == 1:
        from cognis.store.work_live_invalidation import invalidate_live_work_explicit

        await invalidate_live_work_explicit(
            session,
            conversation_ids={conversation_id},
            task_ids={task_id},
        )
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def mark_task_control_conversation_ready(
    session: AsyncSession,
    task_id: str,
    conversation_id: str,
) -> bool:
    """Clear the creator lease once the linked conversation is durable."""

    result = await session.execute(
        update(Task)
        .where(
            Task.task_id == task_id,
            Task.control_conversation_id == conversation_id,
            Task.control_conversation_claimed_at.is_not(None),
        )
        .values(control_conversation_claimed_at=None, updated_at=_utcnow())
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def get_task_for_update(session: AsyncSession, task_id: str) -> Task | None:
    """Read and lock a task row for a cross-field invariant update."""

    result = await session.execute(select(Task).where(Task.task_id == task_id).with_for_update())
    return result.scalar_one_or_none()


async def assert_task_attempt_current(
    session: AsyncSession,
    task_id: str,
    expected_attempt: int,
) -> bool:
    """Lock the task row and verify an optimistic task-control attempt."""

    result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id, Task.attempt_number == expected_attempt)
        .values(updated_at=Task.updated_at)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def set_task_active_executor(
    session: AsyncSession,
    task_id: str,
    active_executor_id: str | None,
    *,
    assigned_at: datetime | None = None,
    expires_at: datetime | None = None,
    source: str | None = None,
    unavailable_since: datetime | None = None,
) -> bool:
    """Set the task-level active executor ID (Stage 36).

    Used by the ``switch_executor`` controller tool and the ``/executor``
    slash command when invoked from a task-step conversation, so the
    binding carries forward to subsequent steps of the same task.
    """

    timestamp = assigned_at or datetime.now(UTC)
    result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            active_executor_id=active_executor_id,
            active_executor_assigned_at=timestamp if active_executor_id else None,
            active_executor_expires_at=expires_at if active_executor_id else None,
            active_executor_source=source if active_executor_id else None,
            active_executor_unavailable_since=unavailable_since if active_executor_id else None,
            active_executor_generation=Task.active_executor_generation + 1,
            updated_at=timestamp,
        )
    )
    await session.flush()
    return bool(_rowcount(result))


async def initialize_task_active_executor(
    session: AsyncSession,
    task_id: str,
    active_executor_id: str,
    *,
    assigned_at: datetime | None = None,
    expires_at: datetime | None = None,
    source: str = "initial",
) -> bool:
    """Set the task active executor only if it is currently unset (Stage 36).

    The controller is allowed to make exactly one such initial pick per task.
    After that, only ``switch_executor`` / ``/executor`` may change it.
    """

    timestamp = assigned_at or datetime.now(UTC)
    result = await session.execute(
        update(Task)
        .where(
            Task.task_id == task_id,
            Task.active_executor_id.is_(None),
        )
        .values(
            active_executor_id=active_executor_id,
            active_executor_assigned_at=timestamp,
            active_executor_expires_at=expires_at,
            active_executor_source=source,
            active_executor_generation=Task.active_executor_generation + 1,
            updated_at=timestamp,
        )
    )
    return bool(_rowcount(result))


async def create_task_comment(
    session: AsyncSession,
    *,
    task_id: str,
    author_email: str,
    body: str,
    intent: str = "record_only",
    noop: bool = True,
    target_step: str | None = None,
    attempt_number: int = 1,
    metadata: dict[str, object] | None = None,
) -> TaskCommentRow:
    row = TaskCommentRow(
        comment_id=f"tcmt_{uuid.uuid4().hex}",
        task_id=task_id,
        author_email=author_email,
        body=body,
        intent=intent,
        noop=noop,
        target_step=target_step,
        attempt_number=attempt_number,
        metadata_json=metadata or {},
    )
    session.add(row)
    await session.flush()
    return row


async def list_task_comments(session: AsyncSession, task_id: str) -> list[TaskCommentRow]:
    result = await session.execute(
        select(TaskCommentRow)
        .where(TaskCommentRow.task_id == task_id)
        .order_by(TaskCommentRow.created_at.asc(), TaskCommentRow.comment_id.asc())
    )
    return list(result.scalars().all())


async def claim_pending_context_task_comments(
    session: AsyncSession,
    *,
    task_id: str,
    step_name: str,
    attempt_number: int,
    step_run_id: str | None,
    reason: str,
) -> list[TaskCommentRow]:
    """Claim pending context-only task comments for live workflow-step injection."""

    result = await session.execute(
        select(TaskCommentRow)
        .where(
            TaskCommentRow.task_id == task_id,
            TaskCommentRow.intent == "context_only",
            TaskCommentRow.applied.is_(False),
            TaskCommentRow.attempt_number == attempt_number,
            sa.or_(
                TaskCommentRow.target_step.is_(None),
                TaskCommentRow.target_step == "",
                TaskCommentRow.target_step == step_name,
            ),
        )
        .order_by(TaskCommentRow.created_at.asc(), TaskCommentRow.comment_id.asc())
    )
    rows = list(result.scalars().all())
    claimed_at = _utcnow()
    claimed: list[TaskCommentRow] = []
    for row in rows:
        metadata = dict(row.metadata_json or {})
        metadata.update(
            {
                "applied_at": claimed_at.isoformat(),
                "applied_reason": reason,
                "applied_step": step_name,
            }
        )
        if step_run_id:
            metadata["applied_step_run_id"] = step_run_id
        claim_result = await session.execute(
            update(TaskCommentRow)
            .where(
                TaskCommentRow.comment_id == row.comment_id,
                TaskCommentRow.applied.is_(False),
            )
            .values(
                applied=True,
                metadata_json=metadata,
                updated_at=claimed_at,
            )
        )
        if int(getattr(claim_result, "rowcount", 0) or 0) <= 0:
            continue
        row.applied = True
        row.metadata_json = metadata
        row.updated_at = claimed_at
        claimed.append(row)
    await session.flush()
    return claimed


async def list_pending_context_task_comments(
    session: AsyncSession,
    *,
    task_id: str,
    step_name: str,
    attempt_number: int,
) -> list[TaskCommentRow]:
    """List unapplied context comments for persistence by the active task owner."""

    result = await session.execute(
        select(TaskCommentRow)
        .where(
            TaskCommentRow.task_id == task_id,
            TaskCommentRow.intent == "context_only",
            TaskCommentRow.applied.is_(False),
            TaskCommentRow.attempt_number == attempt_number,
            sa.or_(
                TaskCommentRow.target_step.is_(None),
                TaskCommentRow.target_step == "",
                TaskCommentRow.target_step == step_name,
            ),
        )
        .order_by(TaskCommentRow.created_at.asc(), TaskCommentRow.comment_id.asc())
    )
    return list(result.scalars().all())


async def mark_context_task_comment_applied(
    session: AsyncSession,
    *,
    comment_id: str,
    step_name: str,
    step_run_id: str | None,
    reason: str,
) -> bool:
    """Acknowledge one context comment after its session event is durable."""

    applied_at = _utcnow()
    row = await get_task_comment(session, comment_id)
    if row is None or row.applied:
        return row is not None
    metadata = dict(row.metadata_json or {})
    metadata.update(
        {
            "applied_at": applied_at.isoformat(),
            "applied_reason": reason,
            "applied_step": step_name,
        }
    )
    if step_run_id:
        metadata["applied_step_run_id"] = step_run_id
    result = await session.execute(
        update(TaskCommentRow)
        .where(
            TaskCommentRow.comment_id == comment_id,
            TaskCommentRow.applied.is_(False),
        )
        .values(
            applied=True,
            metadata_json=metadata,
            updated_at=applied_at,
        )
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def get_task_comment(session: AsyncSession, comment_id: str) -> TaskCommentRow | None:
    result = await session.execute(
        select(TaskCommentRow).where(TaskCommentRow.comment_id == comment_id)
    )
    return result.scalar_one_or_none()


async def update_task_comment(
    session: AsyncSession,
    comment_id: str,
    **fields: Any,
) -> TaskCommentRow | None:
    row = await get_task_comment(session, comment_id)
    if row is None:
        return None
    for key, value in fields.items():
        if key == "metadata":
            row.metadata_json = value
        elif key in {"body", "intent", "noop", "target_step", "applied"}:
            setattr(row, key, value)
    row.updated_at = _utcnow()
    await session.flush()
    return row


async def update_task_status(
    session: AsyncSession,
    task_id: str,
    status: str,
    *,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    result_summary: str | None = None,
    result_data: dict[str, object] | None = None,
    applied_completion_mode: str | None = None,
    applied_completion_reason: str | None = None,
    delivery_mode: str | None = None,
    expected_attempt: int | None = None,
    expected_status: str | None = None,
    expected_pause_id: str | None = None,
) -> bool:
    """Update task status and optional lifecycle fields.

    Uses compare-and-swap: only updates if current status allows transition.
    """
    valid_transitions: dict[str, set[str]] = {
        "draft": {"queued", "cancelled"},
        "queued": {"ready", "cancelled"},
        "ready": {"running", "cancelled"},
        "running": {"queued", "paused", "completed", "failed", "cancelled"},
        "paused": {"queued", "running", "cancelled"},
        "failed": {"running"},
    }
    allowed_from = [k for k, v in valid_transitions.items() if status in v]
    if not allowed_from:
        return False

    values: dict[str, object] = {"status": status}
    if started_at is not None:
        values["started_at"] = started_at
    if completed_at is not None:
        values["completed_at"] = completed_at
    if result_summary is not None:
        values["result_summary"] = result_summary
    if result_data is not None:
        # Fenced dispatch and progress metadata cannot be resurrected or
        # overwritten by an older in-memory business result snapshot.
        current = await session.get(Task, task_id, with_for_update=True, populate_existing=True)
        current_data = (current.result_data or {}) if current is not None else {}
        execution_recovery = current_data.get("execution_recovery")
        tool_progress = current_data.get("last_tool_progress_at")
        data = {
            key: value
            for key, value in result_data.items()
            if key not in {"execution_recovery", "last_tool_progress_at"}
        }
        if execution_recovery:
            data["execution_recovery"] = execution_recovery
        if isinstance(tool_progress, str):
            data["last_tool_progress_at"] = tool_progress
        values["result_data"] = data
    if applied_completion_mode is not None:
        values["applied_completion_mode"] = applied_completion_mode
    if applied_completion_reason is not None:
        values["applied_completion_reason"] = applied_completion_reason
    if delivery_mode is not None:
        values["delivery_mode"] = delivery_mode

    predicates = [Task.task_id == task_id, Task.status.in_(allowed_from)]
    if expected_status is not None:
        predicates.append(Task.status == expected_status)
    if expected_pause_id is not None:
        predicates.append(
            Task.workflow_state["pending_pause_payload"]["pause_id"].as_string()
            == expected_pause_id
        )
    if expected_attempt is not None:
        predicates.append(Task.attempt_number == expected_attempt)
    stmt = update(Task).where(*predicates).values(**values)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def defer_running_task(
    session: AsyncSession,
    task_id: str,
    *,
    scheduled_for: datetime,
    workflow_state: dict[str, object] | None = None,
    result_summary: str | None = None,
) -> bool:
    """Move a running task back to the ready queue for a scheduled retry."""

    values: dict[str, object] = {
        "status": "ready",
        "scheduled_for": scheduled_for,
    }
    if workflow_state is not None:
        values["workflow_state"] = workflow_state
    if result_summary is not None:
        values["result_summary"] = result_summary

    stmt = update(Task).where(Task.task_id == task_id, Task.status == "running").values(**values)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def pause_running_task_for_infrastructure(
    session: AsyncSession,
    task_id: str,
    *,
    workflow_state: dict[str, object],
    result_summary: str,
) -> bool:
    """Pause one running task and its active step runs in one transaction."""
    now = datetime.now(UTC)
    result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id, Task.status == "running")
        .values(
            status="paused",
            workflow_state=workflow_state,
            result_summary=result_summary,
            updated_at=now,
        )
    )
    if not getattr(result, "rowcount", 0):
        return False
    await session.execute(
        update(StepRun)
        .where(
            StepRun.task_id == task_id,
            StepRun.status.in_(["pending", "running", "evaluating"]),
        )
        .values(status="paused", updated_at=now)
    )
    await session.flush()
    return True


async def update_task_workflow_state(
    session: AsyncSession,
    task_id: str,
    workflow_state: dict[str, object],
    *,
    expected_version: int | None = None,
) -> bool:
    """Persist workflow state after a step transition.

    When *expected_version* is provided, the update uses optimistic
    concurrency in the UPDATE predicate, not a read-then-write check.
    Returns ``False`` if the version
    has been changed by another writer (stale write detected).
    """
    predicates = [Task.task_id == task_id]
    if expected_version is not None:
        predicates.append(
            func.coalesce(Task.workflow_state["version"].as_integer(), 0) == expected_version - 1
        )
    stmt = update(Task).where(*predicates).values(workflow_state=workflow_state)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def update_task_fields(
    session: AsyncSession,
    task_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    expected_output: str | None = None,
    priority: int | None = None,
    workflow_id: str | None = None,
    project_id: str | None = None,
    session_policy: dict[str, Any] | None = None,
    escalation_timeout_seconds: int | None = None,
    clear_escalation_timeout_seconds: bool = False,
    clear_workflow_id: bool = False,
    clear_project_id: bool = False,
    delivery_mode: str | None = None,
    delivery_target: str | None = None,
    clear_delivery_target: bool = False,
    completion_mode_family: str | None = None,
    allow_silent_completion: bool | None = None,
    on_finish_instructions: str | None = None,
    clear_on_finish_instructions: bool = False,
    creation_origin: str | None = None,
    configured_by_agent_id: str | None = None,
    expected_workflow_id: str | None = None,
    check_workflow_id: bool = False,
) -> bool:
    """Update mutable task fields.  Only allowed for draft/queued tasks.

    Pass ``clear_workflow_id=True`` / ``clear_project_id=True`` to explicitly
    set the corresponding column to ``NULL``. With ``check_workflow_id`` the
    update applies only while the task still runs ``expected_workflow_id``, so a
    decision made from an earlier read never lands on a concurrently replaced
    workflow.
    """
    values: dict[str, object] = {}
    outcome_values: dict[str, Any] = {
        key: value
        for key, value in {
            "delivery_mode": delivery_mode,
            "delivery_target": delivery_target,
            "completion_mode_family": completion_mode_family,
            "allow_silent_completion": allow_silent_completion,
            "on_finish_instructions": on_finish_instructions,
        }.items()
        if value is not None
    }
    if clear_delivery_target:
        outcome_values["delivery_target"] = None
    if clear_on_finish_instructions:
        outcome_values["on_finish_instructions"] = None
    if outcome_values:
        from cognis.models.task import TaskDelivery, validate_task_delivery
        from cognis.models.workflow import CompletionDeliveryPolicy

        row = await get_task(session, task_id)
        if row is None:
            return False
        validate_task_delivery(
            TaskDelivery(
                mode=outcome_values.get("delivery_mode", row.delivery_mode),
                target=outcome_values.get("delivery_target", row.delivery_target),
            ),
            CompletionDeliveryPolicy(
                completion_mode_family=outcome_values.get(
                    "completion_mode_family", row.completion_mode_family
                ),
                allow_silent_completion=outcome_values.get(
                    "allow_silent_completion", row.allow_silent_completion
                ),
                on_finish_instructions=outcome_values.get(
                    "on_finish_instructions", row.on_finish_instructions
                ),
            ),
        )
        values.update(outcome_values)
    if title is not None:
        values["title"] = title
    if description is not None:
        values["description"] = description
    if expected_output is not None:
        values["expected_output"] = expected_output
    if priority is not None:
        values["priority"] = priority
    if workflow_id is not None:
        values["workflow_id"] = workflow_id
    elif clear_workflow_id:
        values["workflow_id"] = None
    if creation_origin is not None:
        values["creation_origin"] = creation_origin
        values["configured_by_agent_id"] = configured_by_agent_id
    if project_id is not None:
        values["project_id"] = project_id
    elif clear_project_id:
        values["project_id"] = None
    if session_policy is not None:
        values["session_policy"] = session_policy
    if escalation_timeout_seconds is not None:
        values["escalation_timeout_seconds"] = escalation_timeout_seconds
    elif clear_escalation_timeout_seconds:
        values["escalation_timeout_seconds"] = None
    if not values:
        return False
    stmt = update(Task).where(Task.task_id == task_id, Task.status.in_(["draft", "queued"]))
    if check_workflow_id:
        stmt = stmt.where(
            Task.workflow_id.is_(None)
            if expected_workflow_id is None
            else Task.workflow_id == expected_workflow_id
        )
    result = await session.execute(stmt.values(**values))
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def update_task_execution_paths(
    session: AsyncSession,
    task_id: str,
    *,
    workspace_root: str | None,
    working_directory: str | None,
) -> bool:
    """Persist resolved execution paths for any task lifecycle state."""

    if working_directory and not workspace_root:
        workspace_root = working_directory
    if workspace_root and not working_directory:
        working_directory = workspace_root
    _validate_task_execution_paths(workspace_root, working_directory)
    result = await session.execute(
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            workspace_root=workspace_root,
            working_directory=working_directory,
            updated_at=_utcnow(),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def list_tasks_for_agent(
    session: AsyncSession,
    agent_id: str,
    *,
    statuses: list[str] | None = None,
    limit: int = 50,
    deliverable_id: str | None = None,
    action: str | None = None,
    created_by: str | None = None,
    schedule_id: str | None = None,
    project_id: str | None = None,
) -> list[Task]:
    """List tasks owned by or created from a specific agent.

    Optionally filters by task status and owner. With ``schedule_id`` it lists
    the tasks that schedule created instead, newest first, whichever agent ran
    them.
    """
    if schedule_id:
        query = (
            select(Task)
            .where(Task.source_type == "scheduler", Task.source_ref == schedule_id)
            .order_by(Task.created_at.desc())
            .limit(limit)
        )
    else:
        query = (
            select(Task)
            .where(sa.or_(Task.agent_id == agent_id, Task.created_by_agent_id == agent_id))
            .order_by(Task.priority.desc(), Task.created_at.desc())
            .limit(limit)
        )
    if created_by is not None:
        query = query.where(Task.created_by == created_by)
    if project_id:
        query = query.where(Task.project_id == project_id)
    if deliverable_id or action:
        from cognis.store.models import DeliverableActionRun

        query = query.join(DeliverableActionRun, DeliverableActionRun.task_id == Task.task_id)
        if deliverable_id:
            document = await get_deliverable(session, deliverable_id)
            if document is None:
                return []
            query = query.where(DeliverableActionRun.lineage_id == document.lineage_id)
        if action:
            query = query.where(DeliverableActionRun.action == action)
    else:
        query = query.where(Task.queue_name != "actions")
    if statuses:
        query = query.where(Task.status.in_(statuses))
    result = await session.execute(query)
    return list(result.scalars().all())


async def list_active_tasks_by_source_conversation(
    session: AsyncSession,
    *,
    created_by: str,
    limit: int = 100,
    controller_conversation_id: str | None = None,
) -> list[Task]:
    """List non-terminal tasks that originated from a conversation."""

    result = await session.execute(
        select(Task)
        .where(
            Task.created_by == created_by,
            Task.source_type.in_(["agent", "chat"]),
            Task.source_ref.is_not(None),
            Task.source_session_id.is_not(None),
            Task.status.in_(["draft", "queued", "ready", "running", "paused"]),
            *(
                [Task.source_ref == controller_conversation_id]
                if controller_conversation_id is not None
                else []
            ),
        )
        .order_by(Task.updated_at.desc(), Task.created_at.desc(), Task.task_id.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def list_tasks_by_status(
    session: AsyncSession,
    statuses: list[str],
    *,
    agent_id: str | None = None,
    queue_name: str | None = None,
    limit: int = 100,
) -> list[Task]:
    """List tasks matching the given statuses, ordered by priority DESC, created_at ASC."""
    query = (
        select(Task)
        .where(Task.status.in_(statuses))
        .order_by(Task.priority.desc(), Task.created_at.asc())
        .limit(limit)
    )
    if agent_id is not None:
        query = query.where(Task.agent_id == agent_id)
    if queue_name is not None:
        query = query.where(Task.queue_name == queue_name)
    result = await session.execute(query)
    return list(result.scalars().all())


async def pick_ready_task(
    session: AsyncSession,
    *,
    queue_name: str = "default",
) -> Task | None:
    """Atomically pick the highest priority ready task using compare-and-swap.

    Returns the task if successfully transitioned to 'running', None otherwise.
    """
    now = _utcnow()

    # Find the best candidate
    query = (
        select(Task.task_id)
        .where(
            Task.status == "ready",
            Task.queue_name == queue_name,
            sa.or_(Task.scheduled_for.is_(None), Task.scheduled_for <= now),
        )
        .order_by(Task.priority.desc(), Task.created_at.asc())
        .limit(1)
    )
    result = await session.execute(query)
    candidate_id = result.scalar_one_or_none()
    if candidate_id is None:
        return None

    # CAS: only transition if still ready
    stmt = (
        update(Task)
        .where(Task.task_id == candidate_id, Task.status == "ready")
        .values(status="running", started_at=now)
    )
    cas_result = await session.execute(stmt)
    if int(getattr(cas_result, "rowcount", 0) or 0) == 0:
        return None  # Another coroutine picked it

    # Fetch the updated row
    fetch_result = await session.execute(select(Task).where(Task.task_id == candidate_id))
    return fetch_result.scalar_one_or_none()


async def count_active_steps(
    session: AsyncSession,
    *,
    agent_id: str | None = None,
) -> int:
    """Count running step_runs, optionally filtered by agent."""
    query = select(sa.func.count()).select_from(StepRun).where(StepRun.status == "running")
    if agent_id is not None:
        query = query.where(StepRun.agent_id == agent_id)
    result = await session.execute(query)
    return result.scalar_one()


async def list_stale_running_tasks(
    session: AsyncSession,
    updated_before: datetime,
) -> list[Task]:
    """Find tasks stuck in running state for recovery."""
    result = await session.execute(
        select(Task).where(Task.status == "running", Task.updated_at < updated_before)
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# Task Dependencies
# ---------------------------------------------------------------------------


async def add_task_dependency(
    session: AsyncSession,
    task_id: str,
    depends_on: str,
    *,
    required: bool = True,
) -> TaskDependency:
    """Add a dependency edge. Raises ValueError on cycle detection."""
    if task_id == depends_on:
        raise ValueError("Task cannot depend on itself")

    # DFS cycle detection: check if depends_on can reach task_id
    if await _would_create_cycle(session, task_id=depends_on, target=task_id):
        raise ValueError(f"Adding dependency {task_id} -> {depends_on} would create a cycle")

    row = TaskDependency(task_id=task_id, depends_on=depends_on, required=required)
    session.add(row)
    await session.flush()
    return row


async def _would_create_cycle(
    session: AsyncSession,
    *,
    task_id: str,
    target: str,
) -> bool:
    """DFS check: can task_id reach target through existing dependencies?"""
    visited: set[str] = set()
    stack = [task_id]
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current in visited:
            continue
        visited.add(current)
        result = await session.execute(
            select(TaskDependency.depends_on).where(TaskDependency.task_id == current)
        )
        for (dep_id,) in result:
            stack.append(dep_id)
    return False


async def remove_task_dependency(
    session: AsyncSession,
    task_id: str,
    depends_on: str,
) -> bool:
    """Remove a dependency edge."""
    stmt = delete(TaskDependency).where(
        TaskDependency.task_id == task_id,
        TaskDependency.depends_on == depends_on,
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def get_task_dependencies(
    session: AsyncSession,
    task_id: str,
) -> list[TaskDependency]:
    """Get all dependencies for a task."""
    result = await session.execute(select(TaskDependency).where(TaskDependency.task_id == task_id))
    return list(result.scalars().all())


async def get_unmet_dependencies(
    session: AsyncSession,
    task_id: str,
    *,
    required_only: bool = True,
) -> list[TaskDependency]:
    """Get dependencies where the depended-on task is NOT completed.

    When required_only=True (default), only required dependencies block
    the task from becoming ready. Optional dependencies are ignored.
    """
    query = (
        select(TaskDependency)
        .join(Task, Task.task_id == TaskDependency.depends_on)
        .where(TaskDependency.task_id == task_id, Task.status != "completed")
    )
    if required_only:
        query = query.where(TaskDependency.required.is_(True))
    result = await session.execute(query)
    return list(result.scalars().all())


async def get_dependent_tasks(
    session: AsyncSession,
    completed_task_id: str,
) -> list[str]:
    """Get task IDs that depend on the given task."""
    result = await session.execute(
        select(TaskDependency.task_id).where(TaskDependency.depends_on == completed_task_id)
    )
    return [row[0] for row in result]


# ---------------------------------------------------------------------------
# Deliverables
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _NewDeliverableLineage:
    lineage_id: str
    revision: int
    supersedes_deliverable_id: str | None
    target_title: str | None = None
    # A revision keeps its lineage's project; ``None`` means "decide by context".
    inherit_project: bool = False
    project_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeliverableLineageSummary:
    """Live-revision facts for one deliverable lineage."""

    lineage_id: str
    latest_deliverable_id: str
    latest_revision: int
    revision_count: int


def deliverable_lineage_key(row: DeliverableRow) -> str:
    """Return the lineage key, treating an unset lineage as the row itself."""

    return row.lineage_id or row.deliverable_id


def _is_live_supersedes_conflict(exc: IntegrityError) -> bool:
    message = str(getattr(exc, "orig", exc))
    return (
        "uq_deliverables_live_supersedes" in message
        or "deliverables.supersedes_deliverable_id" in message
    )


async def _resolve_new_deliverable_lineage(
    session: AsyncSession,
    *,
    deliverable_id: str,
    supersedes_deliverable_id: str | None,
    replaced_drafts: list[DeliverableRow],
) -> _NewDeliverableLineage:
    """Decide lineage fields for a new deliverable row.

    Replacing a draft of the same step output is not a new revision: the new
    draft inherits the replaced draft's lineage position. An explicit target in
    another scope must be the live head of its lineage.
    """

    replaced_ids = {draft.deliverable_id for draft in replaced_drafts}
    if supersedes_deliverable_id is not None and supersedes_deliverable_id not in replaced_ids:
        target = await session.scalar(
            select(DeliverableRow)
            .where(DeliverableRow.deliverable_id == supersedes_deliverable_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if target is None:
            raise DeliverableRevisionError(
                "supersedes_not_found",
                "The deliverable to supersede was not found or is not accessible.",
            )
        lineage_id = deliverable_lineage_key(target)
        if target.status not in DELIVERABLE_LIVE_STATUSES:
            head = await get_deliverable_lineage_head(session, lineage_id)
            raise DeliverableRevisionError(
                "supersedes_not_active",
                "The deliverable to supersede is a rejected or replaced draft. "
                "Supersede the latest revision instead.",
                latest_deliverable_id=head.deliverable_id if head is not None else None,
                latest_revision=head.revision if head is not None else None,
            )
        successor = await session.scalar(
            select(DeliverableRow.deliverable_id)
            .where(
                DeliverableRow.supersedes_deliverable_id == target.deliverable_id,
                DeliverableRow.status.in_(DELIVERABLE_LIVE_STATUSES),
                DeliverableRow.deliverable_id.not_in(replaced_ids or {""}),
            )
            .limit(1)
        )
        head = await get_deliverable_lineage_head(session, lineage_id)
        if successor is not None or (
            head is not None
            and head.deliverable_id != target.deliverable_id
            and head.deliverable_id not in replaced_ids
        ):
            raise DeliverableRevisionError(
                "supersedes_not_latest",
                "Document lineage changed. Re-read the current head before writing.",
                latest_deliverable_id=head.deliverable_id if head is not None else None,
                latest_revision=head.revision if head is not None else None,
            )
        return _NewDeliverableLineage(
            lineage_id=lineage_id,
            revision=int(target.revision or 1) + 1,
            supersedes_deliverable_id=target.deliverable_id,
            target_title=target.title,
            inherit_project=True,
            project_id=target.project_id,
        )
    if replaced_drafts:
        draft = max(replaced_drafts, key=lambda item: item.version)
        return _NewDeliverableLineage(
            lineage_id=deliverable_lineage_key(draft),
            revision=int(draft.revision or 1),
            supersedes_deliverable_id=draft.supersedes_deliverable_id,
            inherit_project=True,
            project_id=draft.project_id,
        )
    return _NewDeliverableLineage(
        lineage_id=deliverable_id,
        revision=1,
        supersedes_deliverable_id=None,
    )


async def complete_revision_conflict(
    session: AsyncSession,
    error: DeliverableRevisionError,
) -> DeliverableRevisionError:
    """Roll back a lost revision race and attach the committed lineage head."""

    if error.latest_deliverable_id is not None or error.lineage_id is None:
        return error
    await session.rollback()
    head = await get_deliverable_lineage_head(session, error.lineage_id)
    if head is not None:
        error.latest_deliverable_id = head.deliverable_id
        error.latest_revision = head.revision
    return error


async def _drafts_with_live_successor(
    session: AsyncSession,
    drafts: list[DeliverableRow],
) -> dict[str, str]:
    """Map replaceable drafts that have a live successor to their lineage IDs."""

    if not drafts:
        return {}
    draft_ids = [draft.deliverable_id for draft in drafts]
    rows = await session.scalars(
        select(DeliverableRow.supersedes_deliverable_id).where(
            DeliverableRow.supersedes_deliverable_id.in_(draft_ids),
            DeliverableRow.status.in_(DELIVERABLE_LIVE_STATUSES),
            DeliverableRow.deliverable_id.not_in(draft_ids),
        )
    )
    successors = {str(item) for item in rows.all()}
    return {
        draft.deliverable_id: deliverable_lineage_key(draft)
        for draft in drafts
        if draft.deliverable_id in successors
    }


async def get_deliverable_lineage_head(
    session: AsyncSession,
    lineage_id: str,
) -> DeliverableRow | None:
    """Return the live revision with the highest revision number in a lineage."""

    return cast(
        DeliverableRow | None,
        await session.scalar(
            select(DeliverableRow)
            .where(deliverable_in_lineage(lineage_id), deliverable_live_clause())
            .order_by(DeliverableRow.revision.desc(), DeliverableRow.created_at.desc())
            .limit(1)
        ),
    )


async def list_deliverable_lineage(
    session: AsyncSession,
    lineage_id: str,
) -> list[DeliverableRow]:
    """List live revisions of a lineage, newest revision first."""

    result = await session.scalars(
        select(DeliverableRow)
        .where(deliverable_in_lineage(lineage_id), deliverable_live_clause())
        .order_by(DeliverableRow.revision.desc(), DeliverableRow.created_at.desc())
    )
    return list(result.all())


async def get_deliverable_lineage_summary(
    session: AsyncSession,
    row: DeliverableRow,
) -> DeliverableLineageSummary:
    """Summarize the live revisions of the lineage that contains ``row``."""

    return (await get_deliverable_lineage_summaries(session, [row]))[row.deliverable_id]


async def get_deliverable_lineage_summaries(
    session: AsyncSession, rows: Sequence[DeliverableRow]
) -> dict[str, DeliverableLineageSummary]:
    """Read live lineage heads and counts in one query for a document page."""
    if not rows:
        return {}
    lineage_ids = {deliverable_lineage_key(row) for row in rows}
    live = (
        select(
            DeliverableRow.lineage_id,
            DeliverableRow.deliverable_id,
            DeliverableRow.revision,
            func.count().over(partition_by=DeliverableRow.lineage_id).label("revision_count"),
            func.row_number()
            .over(
                partition_by=DeliverableRow.lineage_id,
                order_by=(DeliverableRow.revision.desc(), DeliverableRow.created_at.desc()),
            )
            .label("position"),
        )
        .where(
            DeliverableRow.lineage_id.in_(lineage_ids),
            DeliverableRow.status.in_(DELIVERABLE_LIVE_STATUSES),
        )
        .subquery()
    )
    heads = {
        head.lineage_id: head
        for head in (await session.execute(select(live).where(live.c.position == 1))).all()
    }
    summaries = {}
    for row in rows:
        lineage_id = deliverable_lineage_key(row)
        head = heads.get(lineage_id)
        summaries[row.deliverable_id] = DeliverableLineageSummary(
            lineage_id=lineage_id,
            latest_deliverable_id=head.deliverable_id if head else row.deliverable_id,
            latest_revision=int((head.revision if head else row.revision) or 1),
            revision_count=int(head.revision_count) if head else 1,
        )
    return summaries


async def create_deliverable(
    session: AsyncSession,
    *,
    step_run_id: str | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
    content: str,
    format: str = "markdown",
    title: str | None = None,
    target: str | None = None,
    outputs: dict[str, Any] | None = None,
    rich: dict[str, Any] | None = None,
    deliverable_id: str | None = None,
    attempt_number: int | None = None,
    artifact_store: Any | None = None,
    media_owner_email: str | None = None,
    media_accessor_conversation_id: str | None = None,
    media_accessor_agent_id: str | None = None,
    published_owner_email: str | None = None,
    supersedes_deliverable_id: str | None = None,
    project_id: str | None = None,
) -> DeliverableRow:
    """Create a new versioned deliverable for a step or conversation scope.

    ``supersedes_deliverable_id`` makes the new row the next revision of that
    deliverable's lineage. Callers own access authorization for the target;
    this function enforces linear history and keeps the target payload.
    """

    if bool(step_run_id) == bool(conversation_id):
        raise ValueError("deliverable must have exactly one owner scope")
    if artifact_store is None:
        raise ValueError("deliverable storage requires an artifact store")
    retained_media: list[str] = []
    if format == "rich":
        rich_payload, validation_warnings = normalize_required_rich_payload(rich)
        from cognis.core.deliverable_media import authorize_rich_media, rich_payload_has_media

        if rich_payload_has_media(rich_payload) or "media_manifest" in rich_payload:
            if conversation_id is not None:
                creator = await get_conversation(session, conversation_id)
                media_owner_email = media_owner_email or (
                    creator.user_email if creator is not None else None
                )
                media_accessor_conversation_id = media_accessor_conversation_id or conversation_id
                media_accessor_agent_id = media_accessor_agent_id or (
                    creator.agent_id if creator is not None else None
                )
            if (
                not media_owner_email
                or not media_accessor_conversation_id
                or not media_accessor_agent_id
            ):
                raise RichPayloadValidationError(
                    reason="missing_rich_media_access_context",
                    path="$.blocks[*].media.ref",
                    expected="authenticated owner and authoring conversation/agent context",
                )
            # Retained below, once the reference index holds its lineage locks:
            # updating media rows first would take row locks before lineage locks.
            rich_payload, retained_media = await authorize_rich_media(
                session,
                artifact_store,
                rich_payload,
                owner_email=media_owner_email,
                accessor_conversation_id=media_accessor_conversation_id,
                accessor_agent_id=media_accessor_agent_id,
                retain=False,
                base_revision_id=supersedes_deliverable_id,
            )
    else:
        rich_payload, validation_warnings = None, []
    render_metadata = rich_render_metadata(rich_payload, validation_warnings)
    export_metadata = rich_export_metadata(rich_payload)

    if step_run_id is not None:
        version_where = DeliverableRow.step_run_id == step_run_id
    else:
        version_where = sa.and_(
            DeliverableRow.conversation_id == conversation_id,
            DeliverableRow.session_id == session_id,
            DeliverableRow.turn_id == turn_id,
        )

    version_result = await session.execute(
        select(sa.func.max(DeliverableRow.version)).where(version_where)
    )
    next_version = int(version_result.scalar_one_or_none() or 0) + 1
    if attempt_number is None and step_run_id is not None:
        step_run = await session.get(StepRun, step_run_id)
        attempt_number = getattr(step_run, "attempt_number", 1) if step_run is not None else 1
    if attempt_number is None:
        attempt_number = 1

    # Workflow writes revise one step output; direct-chat writes create
    # independent outputs whose returned references must remain readable.
    supersession_where = sa.and_(version_where, sa.literal(step_run_id is not None))
    if supersedes_deliverable_id is not None:
        # An explicitly named revision is immutable history, even in this step.
        supersession_where = sa.false()
    # Sharing changes and all revision writers serialize on immutable lineage
    # roots, before draft/target row locks, so revocation includes new revisions.
    from cognis.store.document_locks import lock_document_lineages

    roots = list(
        await session.scalars(
            select(
                sa.func.coalesce(DeliverableRow.lineage_id, DeliverableRow.deliverable_id)
            ).where(
                sa.or_(
                    DeliverableRow.deliverable_id == supersedes_deliverable_id,
                    sa.and_(
                        supersession_where, DeliverableRow.status.in_(["buffered", "approved"])
                    ),
                )
            )
        )
    )
    await lock_document_lineages(session, DeliverableRow, roots)
    # Row locks serialize draft replacement with a revision that targets the
    # same draft (see _resolve_new_deliverable_lineage); both re-check after
    # acquiring the lock. SQLite serializes writers and ignores FOR UPDATE.
    superseded_result = await session.execute(
        select(DeliverableRow)
        .where(
            supersession_where,
            DeliverableRow.status.in_(["buffered", "approved"]),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    superseded_rows = list(superseded_result.scalars().all())
    # A draft that already has a live revision elsewhere is part of revision
    # history: it must not be replaced, and its payload must survive.
    protected_ids = await _drafts_with_live_successor(session, superseded_rows)
    if protected_ids:
        superseded_rows = [
            row for row in superseded_rows if row.deliverable_id not in protected_ids
        ]
        if supersedes_deliverable_id is None:
            protected = next(iter(protected_ids))
            head = await get_deliverable_lineage_head(session, protected_ids[protected])
            raise DeliverableRevisionError(
                "supersedes_not_latest",
                "This output already has a newer revision. Pass supersedes with the "
                "latest revision to revise it.",
                latest_deliverable_id=head.deliverable_id if head is not None else None,
                latest_revision=head.revision if head is not None else None,
            )

    row_deliverable_id = deliverable_id or f"dlv_{uuid.uuid4().hex}"
    if supersedes_deliverable_id is None and any(
        row.supersedes_deliverable_id is not None or row.revision > 1 for row in superseded_rows
    ):
        current = max(superseded_rows, key=lambda row: row.revision)
        head = await get_deliverable_lineage_head(session, deliverable_lineage_key(current))
        raise DeliverableRevisionError(
            "supersedes_required",
            "Pass supersedes with the current head to continue this document lineage.",
            latest_deliverable_id=head.deliverable_id if head else None,
            latest_revision=head.revision if head else None,
            lineage_id=deliverable_lineage_key(current),
        )
    lineage = await _resolve_new_deliverable_lineage(
        session,
        deliverable_id=row_deliverable_id,
        supersedes_deliverable_id=supersedes_deliverable_id,
        replaced_drafts=superseded_rows,
    )
    if lineage.target_title is not None and not title:
        title = lineage.target_title
    stored = await store_deliverable_payload(
        artifact_store,
        deliverable_id=row_deliverable_id,
        content=content,
        format=format,
        rich_payload=rich_payload,
        outputs=outputs,
    )
    _queue_deliverable_payload_delete(
        session,
        artifact_store,
        namespace=stored.namespace,
        object_id=stored.object_id,
        when="rollback",
    )

    if superseded_rows:
        # A replaced draft keeps its payload (and any artifact mirror sharing its
        # object prefix): another document, comment or job may use it. The Trash
        # sweep releases it once nothing does.
        await session.execute(
            update(DeliverableRow)
            .where(
                DeliverableRow.deliverable_id.in_(
                    [old_row.deliverable_id for old_row in superseded_rows]
                ),
                DeliverableRow.status.in_(["buffered", "approved"]),
            )
            .values(status=SUPERSEDED_DRAFT_STATUS, updated_at=_utcnow())
        )

    content_owner_email = published_owner_email
    content_owner_agent_id = None
    if step_run_id is not None:
        from cognis.core.content_refs import task_for_step_run

        owning_task = await task_for_step_run(session, step_run_id)
        if owning_task is not None:
            content_owner_email = owning_task.created_by
            content_owner_agent_id = owning_task.agent_id
    elif conversation_id is not None:
        creator = await get_conversation(session, conversation_id)
        if creator is not None:
            content_owner_email = creator.user_email
            content_owner_agent_id = creator.agent_id
        if session_id is not None:
            creator_session = await session.get(Session, session_id)
            if creator_session is not None and creator_session.user_email == content_owner_email:
                content_owner_agent_id = creator_session.agent_id
    author_email = media_owner_email or content_owner_email
    author_agent_id = media_accessor_agent_id or content_owner_agent_id
    if session_id:
        author_session = await session.get(Session, session_id)
        if author_session is not None and author_session.user_email == author_email:
            author_agent_id = author_session.agent_id
    if lineage.inherit_project:
        root = await get_deliverable(session, lineage.lineage_id)
        if root is not None:
            content_owner_email = root.owner_email
            content_owner_agent_id = root.owner_agent_id
    row = DeliverableRow(
        deliverable_id=row_deliverable_id,
        owner_email=content_owner_email,
        owner_agent_id=content_owner_agent_id,
        author_email=author_email,
        author_agent_id=author_agent_id,
        step_run_id=step_run_id,
        conversation_id=conversation_id,
        session_id=session_id,
        turn_id=turn_id,
        version=next_version,
        attempt_number=attempt_number,
        lineage_id=lineage.lineage_id,
        revision=lineage.revision,
        supersedes_deliverable_id=lineage.supersedes_deliverable_id,
        # Revisions and draft replacements keep the lineage project; a new
        # lineage takes the project resolved by the caller.
        project_id=lineage.project_id if lineage.inherit_project else project_id,
        storage_namespace=stored.namespace,
        storage_object_id=stored.object_id,
        content_key=stored.content.key,
        content_mime=stored.content.mime,
        content_size=stored.content.size or 0,
        content_hash=stored.content.hash,
        format=format,
        title=title,
        target=target,
        rich_key=stored.rich.key,
        rich_size=stored.rich.size,
        rich_hash=stored.rich.hash,
        outputs_key=stored.outputs.key,
        outputs_mime=stored.outputs.mime,
        outputs_size=stored.outputs.size,
        outputs_hash=stored.outputs.hash,
        stored_bytes=stored.stored_bytes,
        validation_warnings=validation_warnings,
        render_metadata=render_metadata,
        export_metadata=export_metadata,
        status="buffered",
    )
    attach_deliverable_payload(
        row,
        content=content,
        rich_payload=rich_payload,
        outputs=outputs,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        if lineage.supersedes_deliverable_id is not None and _is_live_supersedes_conflict(exc):
            # The failed transaction cannot be queried, and a savepoint would
            # fire the payload-cleanup commit hooks early. The transaction owner
            # completes the error with complete_revision_conflict().
            raise DeliverableRevisionError(
                "supersedes_not_latest",
                "Another revision superseded this deliverable concurrently. "
                "Supersede the latest revision instead.",
                lineage_id=lineage.lineage_id,
            ) from exc
        raise
    from cognis.core.artifact_entitlements import (
        initialize_content_owner,
        register_content_entitlements,
    )
    from cognis.core.content_references import record_deliverable_references

    # Media authorized above must not have expired or been deleted meanwhile.
    await record_deliverable_references(session, row, required=retained_media)
    if retained_media and media_accessor_conversation_id:
        # Re-home retained media to the deliverable's conversation (see
        # authorize_rich_media).
        await mark_artifacts_attached(
            session,
            retained_media,
            conversation_id=media_accessor_conversation_id,
            message_role="assistant",
        )
    if not lineage.inherit_project:
        await session.run_sync(initialize_content_owner, row)
    await session.run_sync(register_content_entitlements, row)
    if published_owner_email is not None:
        extension = {
            "markdown": ".md",
            "plain": ".txt",
            "html": ".html",
            "rich": ".md",
        }.get(format, ".txt")
        filename = sanitize_artifact_filename(
            str(title or row.deliverable_id),
            default=row.deliverable_id,
        )
        if not filename.lower().endswith(extension):
            filename = f"{filename}{extension}"
        await create_artifact_record(
            session,
            artifact_id=row.deliverable_id,
            namespace=row.storage_namespace,
            object_id=row.storage_object_id,
            filename=filename,
            owner_email=row.owner_email,
            owner_agent_id=content_owner_agent_id,
            author_email=row.author_email,
            author_agent_id=row.author_agent_id,
            purpose="conversation_deliverable",
            kind="file",
            mime_type=row.content_mime,
            size_bytes=row.content_size,
            status="attached",
            expires_at=None,
            conversation_id=conversation_id,
            session_id=session_id,
            message_role="assistant",
            project_id=row.project_id,
        )
    return row


async def list_deliverables_for_conversation_scope(
    session: AsyncSession,
    *,
    conversation_id: str,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> list[DeliverableRow]:
    """List deliverables for a conversation/session/turn scope, newest first."""

    predicates: list[Any] = [DeliverableRow.conversation_id == conversation_id]
    if session_id is not None:
        predicates.append(DeliverableRow.session_id == session_id)
    if turn_id is not None:
        predicates.append(DeliverableRow.turn_id == turn_id)
    result = await session.execute(
        select(DeliverableRow)
        .where(*predicates)
        .order_by(DeliverableRow.created_at.desc(), DeliverableRow.version.desc())
    )
    return list(result.scalars().all())


async def get_accessible_conversation_deliverable(
    session: AsyncSession,
    deliverable_id: str,
    user_email: str,
) -> DeliverableRow | None:
    """Return a conversation-scoped deliverable only for its conversation owner."""

    result = await session.execute(
        select(DeliverableRow)
        .join(Conversation, Conversation.conversation_id == DeliverableRow.conversation_id)
        .where(
            DeliverableRow.deliverable_id == deliverable_id,
            DeliverableRow.step_run_id.is_(None),
            Conversation.user_email == user_email,
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_deliverable(session: AsyncSession, deliverable_id: str) -> DeliverableRow | None:
    """Get a deliverable by ID."""

    result = await session.execute(
        select(DeliverableRow).where(DeliverableRow.deliverable_id == deliverable_id)
    )
    return result.scalar_one_or_none()


async def list_deliverables_for_step_run(
    session: AsyncSession,
    step_run_id: str,
) -> list[DeliverableRow]:
    """List deliverable versions for a step run, newest first."""

    result = await session.execute(
        select(DeliverableRow)
        .where(DeliverableRow.step_run_id == step_run_id, deliverable_readable_clause())
        .order_by(DeliverableRow.version.desc(), DeliverableRow.created_at.desc())
    )
    return list(result.scalars().all())


async def get_latest_active_deliverable_for_step_run(
    session: AsyncSession,
    step_run_id: str,
) -> DeliverableRow | None:
    """Return the latest non-rejected, non-superseded deliverable for a step run."""

    result = await session.execute(
        select(DeliverableRow)
        .where(
            DeliverableRow.step_run_id == step_run_id,
            deliverable_live_clause(),
        )
        .order_by(DeliverableRow.version.desc(), DeliverableRow.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def update_deliverable_status(
    session: AsyncSession,
    deliverable_id: str,
    *,
    status: str,
    evaluator_feedback: str | None | object = _UNSET,
    from_statuses: Sequence[str] | None = None,
) -> bool:
    """Update a deliverable lifecycle state.

    ``from_statuses`` restricts the transition to rows currently in one of
    those statuses; the return value is False when the row is in another one.
    """

    values: dict[str, object] = {"status": status, "updated_at": _utcnow()}
    if evaluator_feedback is not _UNSET:
        values["evaluator_feedback"] = evaluator_feedback
    stmt = update(DeliverableRow).where(DeliverableRow.deliverable_id == deliverable_id)
    if from_statuses is not None:
        stmt = stmt.where(DeliverableRow.status.in_(list(from_statuses)))
    result = await session.execute(stmt.values(**values))
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def get_latest_approved_deliverable_for_step_run(
    session: AsyncSession,
    step_run_id: str,
) -> DeliverableRow | None:
    """Return the latest approved deliverable for a step run."""

    result = await session.execute(
        select(DeliverableRow)
        .where(
            DeliverableRow.step_run_id == step_run_id,
            DeliverableRow.status == "approved",
        )
        .order_by(DeliverableRow.version.desc(), DeliverableRow.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_latest_rejected_deliverable_for_step_run(
    session: AsyncSession,
    step_run_id: str,
) -> DeliverableRow | None:
    """Return the latest rejected deliverable for a step run."""

    result = await session.execute(
        select(DeliverableRow)
        .where(
            DeliverableRow.step_run_id == step_run_id,
            DeliverableRow.status == "rejected",
        )
        .order_by(DeliverableRow.version.desc(), DeliverableRow.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# Step Runs
# ---------------------------------------------------------------------------


async def create_step_run(
    session: AsyncSession,
    *,
    task_id: str,
    step_name: str,
    step_type: str,
    agent_id: str,
    agent_profile_id: str | None = None,
    attempt: int = 1,
    attempt_number: int = 1,
    step_run_id: str | None = None,
    conversation_id: str | None = None,
    workspace_root: str | None = None,
    working_directory: str | None = None,
    deliverable_id: str | None = None,
    require_deliverable: bool | None = None,
    runtime_info: dict[str, object] | None = None,
    status: str = "pending",
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
) -> StepRun:
    """Create a new step run record."""
    row = StepRun(
        step_run_id=step_run_id or f"sr_{uuid.uuid4().hex}",
        task_id=task_id,
        step_name=step_name,
        step_type=step_type,
        agent_id=agent_id,
        agent_profile_id=agent_profile_id,
        attempt=attempt,
        attempt_number=attempt_number,
        workspace_root=workspace_root,
        working_directory=working_directory,
        conversation_id=conversation_id,
        deliverable_id=deliverable_id,
        require_deliverable=require_deliverable,
        runtime_info=runtime_info,
        status=status,
        started_at=started_at,
        completed_at=completed_at,
    )
    session.add(row)
    await session.flush()
    from cognis.api.chat_v2.work_projection_eager import initialize_step_work_projection

    await initialize_step_work_projection(session, row)
    return row


_VALID_STEP_RUN_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"running", "cancelled"},
    "running": {
        "evaluating",
        "approved",
        "rejected",
        "failed",
        "skipped",
        "paused",
        "cancelled",
    },
    "evaluating": {"approved", "rejected", "failed"},
    "approved": {"running"},
    "rejected": {"running"},  # retry
    "paused": {"running", "cancelled"},
    "failed": {"running"},  # retry
    "skipped": set(),  # deterministic terminal skip
    "cancelled": set(),  # terminal
}


async def update_step_run(
    session: AsyncSession,
    step_run_id: str,
    *,
    status: str | None = None,
    attempt: int | object = _UNSET,
    agent_profile_id: str | None | object = _UNSET,
    conversation_id: str | None | object = _UNSET,
    session_id: str | None | object = _UNSET,
    intaris_session_id: str | None | object = _UNSET,
    workspace_root: str | None | object = _UNSET,
    working_directory: str | None | object = _UNSET,
    deliverable_id: str | None | object = _UNSET,
    require_deliverable: bool | None | object = _UNSET,
    output: dict[str, object] | None | object = _UNSET,
    evaluation: dict[str, object] | None | object = _UNSET,
    todos: list[dict[str, object]] | None | object = _UNSET,
    runtime_info: dict[str, object] | None | object = _UNSET,
    started_at: datetime | None | object = _UNSET,
    completed_at: datetime | None | object = _UNSET,
) -> bool:
    """Update step run fields.

    When *status* is provided, the update uses a CAS guard to enforce
    valid state transitions.  Invalid transitions are silently rejected
    (returns ``False``).
    """
    previous = (
        await session.get(StepRun, step_run_id)
        if session_id is not _UNSET or conversation_id is not _UNSET
        else None
    )
    previous_session_id = previous.session_id if previous is not None else None
    previous_conversation_id = previous.conversation_id if previous is not None else None
    previous_task_id = previous.task_id if previous is not None else None
    values: dict[str, object] = {}
    if status is not None:
        values["status"] = status
    if attempt is not _UNSET:
        values["attempt"] = attempt
    if agent_profile_id is not _UNSET:
        values["agent_profile_id"] = agent_profile_id
    if conversation_id is not _UNSET:
        values["conversation_id"] = conversation_id
    if session_id is not _UNSET:
        values["session_id"] = session_id
    if intaris_session_id is not _UNSET:
        values["intaris_session_id"] = intaris_session_id
    if workspace_root is not _UNSET:
        values["workspace_root"] = workspace_root
    if working_directory is not _UNSET:
        values["working_directory"] = working_directory
    if deliverable_id is not _UNSET:
        values["deliverable_id"] = deliverable_id
    if require_deliverable is not _UNSET:
        values["require_deliverable"] = require_deliverable
    if output is not _UNSET:
        values["output"] = output
    if evaluation is not _UNSET:
        values["evaluation"] = evaluation
    if todos is not _UNSET:
        values["todos"] = todos
    if runtime_info is not _UNSET:
        values["runtime_info"] = runtime_info
    if started_at is not _UNSET:
        values["started_at"] = started_at
    if completed_at is not _UNSET:
        values["completed_at"] = completed_at
    if not values:
        return False

    # When updating status, enforce valid transitions via CAS
    if status is not None:
        allowed_from = [k for k, v in _VALID_STEP_RUN_TRANSITIONS.items() if status in v]
        if allowed_from:
            stmt = (
                update(StepRun)
                .where(StepRun.step_run_id == step_run_id, StepRun.status.in_(allowed_from))
                .values(**values)
            )
        else:
            # No valid source states — this is a terminal state, reject
            return False
    else:
        stmt = update(StepRun).where(StepRun.step_run_id == step_run_id).values(**values)

    if previous is not None:
        stmt = stmt.execution_options(skip_live_work_invalidation=True)
    result = await session.execute(stmt)
    changed = int(getattr(result, "rowcount", 0) or 0) > 0
    if changed and previous is not None:
        assigned_session_id = cast(str | None, session_id) if session_id is not _UNSET else None
        assigned_conversation_id = (
            cast(str | None, conversation_id) if conversation_id is not _UNSET else None
        )
        additive_attachment = (
            previous_session_id is None
            and assigned_session_id is not None
            and previous_conversation_id in {None, assigned_conversation_id}
        )
        if additive_attachment:
            from cognis.store.work_live_invalidation import (
                invalidate_live_work_explicit,
            )

            await invalidate_live_work_explicit(
                session,
                task_ids={previous_task_id} if previous_task_id else set(),
                step_run_ids={step_run_id},
            )
        else:
            from cognis.store.work_live_invalidation import (
                invalidate_live_work_explicit,
            )

            await invalidate_live_work_explicit(
                session,
                session_ids={previous_session_id, assigned_session_id},
                conversation_ids={
                    previous_conversation_id,
                    assigned_conversation_id,
                },
                task_ids={previous_task_id} if previous_task_id else set(),
            )
    return changed


async def list_step_runs_for_task(
    session: AsyncSession,
    task_id: str,
) -> list[StepRun]:
    """List all step runs for a task, ordered by started_at."""
    result = await session.execute(
        select(StepRun)
        .where(StepRun.task_id == task_id)
        .order_by(StepRun.started_at.asc(), StepRun.step_run_id.asc())
    )
    return list(result.scalars().all())


async def list_step_runs_for_task_projection(
    session: AsyncSession,
    task_id: str,
) -> list[Any]:
    """List bounded step-run fields used by the polling-friendly task projection."""

    result = await session.execute(
        select(
            StepRun.step_run_id,
            StepRun.step_name,
            StepRun.status,
            StepRun.attempt,
            StepRun.attempt_number,
            StepRun.superseded_by_step_run_id,
            StepRun.conversation_id,
            StepRun.session_id,
            StepRun.intaris_session_id,
            StepRun.deliverable_id,
            StepRun.started_at,
            StepRun.completed_at,
            StepRun.updated_at,
            StepRun.output.is_not(None).label("has_output"),
            StepRun.output["summary"].as_string().label("output_summary"),
            StepRun.output["error"].as_string().label("output_error"),
            StepRun.runtime_info["execution_kind"].as_string().label("execution_kind"),
            StepRun.runtime_info["deterministic_substate"]
            .as_string()
            .label("deterministic_substate"),
            StepRun.runtime_info["recovery_state"].as_string().label("recovery_state"),
            StepRun.runtime_info["tool_name"].as_string().label("tool_name"),
            StepRun.runtime_info["selected_branch"].as_string().label("selected_branch"),
            StepRun.runtime_info["selected_target"].as_string().label("selected_target"),
            StepRun.runtime_info["condition"].label("condition"),
            StepRun.runtime_info["render"].label("render"),
            StepRun.todos.label("todos"),
        )
        .where(StepRun.task_id == task_id)
        .order_by(StepRun.started_at.asc(), StepRun.step_run_id.asc())
    )
    return list(result.all())


async def list_step_run_history(
    session: AsyncSession,
    task_id: str,
    step_name: str,
) -> list[StepRun]:
    """List all attempts for one task step."""

    result = await session.execute(
        select(StepRun)
        .where(StepRun.task_id == task_id, StepRun.step_name == step_name)
        .order_by(StepRun.attempt_number.asc(), StepRun.attempt.asc(), StepRun.started_at.asc())
    )
    return list(result.scalars().all())


async def supersede_step_runs_for_revision(
    session: AsyncSession,
    task_id: str,
    step_names: list[str],
    *,
    before_attempt_number: int,
) -> int:
    """Mark historical step runs superseded when a human revision rewinds a task."""

    if not step_names:
        return 0
    result = await session.execute(
        update(StepRun)
        .where(
            StepRun.task_id == task_id,
            StepRun.step_name.in_(step_names),
            StepRun.attempt_number < before_attempt_number,
            StepRun.status.in_(
                ["pending", "running", "evaluating", "approved", "rejected", "paused", "failed"]
            ),
        )
        .values(status="superseded", updated_at=_utcnow())
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def get_step_run(session: AsyncSession, step_run_id: str) -> StepRun | None:
    """Get a step run by ID."""
    result = await session.execute(select(StepRun).where(StepRun.step_run_id == step_run_id))
    return result.scalar_one_or_none()


async def get_latest_step_run_for_task_step(
    session: AsyncSession,
    task_id: str,
    step_name: str,
    *,
    attempt_number: int | None = None,
    current_revision_only: bool = False,
    eligible_statuses: set[str] | None = None,
) -> StepRun | None:
    """Return the most recent step run for a given task and step name.

    Ordered by ``attempt`` descending with deterministic tiebreakers
    (``started_at``, ``step_run_id``) so the latest attempt is returned
    even when duplicate attempt numbers exist.
    Used by the workflow engine to reuse a prior session on retry.
    """
    stmt = select(StepRun).where(StepRun.task_id == task_id, StepRun.step_name == step_name)
    if attempt_number is not None:
        stmt = stmt.where(StepRun.attempt_number == attempt_number)
    if current_revision_only:
        stmt = stmt.where(StepRun.superseded_by_step_run_id.is_(None))
    if eligible_statuses is not None:
        stmt = stmt.where(StepRun.status.in_(sorted(eligible_statuses)))
    result = await session.execute(
        stmt.order_by(
            StepRun.attempt_number.desc(),
            StepRun.attempt.desc(),
            StepRun.started_at.desc(),
            StepRun.step_run_id.desc(),
        ).limit(1)
    )
    return result.scalar_one_or_none()


async def get_latest_approved_step_run_for_task_step(
    session: AsyncSession,
    task_id: str,
    step_name: str,
    *,
    attempt_number: int,
) -> StepRun | None:
    """Return the current approved source run for session continuity.

    Historical task attempts and superseded revision rows are never eligible.
    """

    result = await session.execute(
        select(StepRun)
        .where(
            StepRun.task_id == task_id,
            StepRun.step_name == step_name,
            StepRun.attempt_number == attempt_number,
            StepRun.status == "approved",
            StepRun.superseded_by_step_run_id.is_(None),
        )
        .order_by(
            StepRun.attempt.desc(),
            StepRun.started_at.desc(),
            StepRun.step_run_id.desc(),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def fail_running_step_runs_for_task(
    session: AsyncSession,
    task_id: str,
    completed_at: datetime,
    *,
    final_status: str = "failed",
) -> int:
    """Finalize all active step runs for a task.

    Used by recovery/cancellation paths where a task should stop owning any
    in-flight or paused step-run rows.
    """
    stmt = (
        update(StepRun)
        .where(
            StepRun.task_id == task_id,
            StepRun.status.in_(["pending", "running", "evaluating", "paused"]),
        )
        .values(status=final_status, completed_at=completed_at)
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def fail_orphaned_running_step_runs(
    session: AsyncSession,
    completed_at: datetime,
    *,
    final_status: str = "failed",
) -> int:
    """Finalize non-terminal step runs whose parent task is already terminal.

    Covers every non-terminal ``StepRun`` status (``running``, ``paused``,
    ``evaluating``, ``pending``) so a terminal task can never leave active
    step run rows behind to saturate queue capacity. Cancellation
    semantics are preserved: step runs under a ``cancelled`` parent are
    marked ``cancelled`` regardless of ``final_status``.
    """

    terminal_parent_statuses = ["failed", "completed", "cancelled"]
    non_terminal_step_statuses = ["running", "paused", "evaluating", "pending"]
    parent_status = select(Task.status).where(Task.task_id == StepRun.task_id).scalar_subquery()
    stmt = (
        update(StepRun)
        .where(
            StepRun.status.in_(non_terminal_step_statuses),
            StepRun.task_id.in_(
                select(Task.task_id).where(Task.status.in_(terminal_parent_statuses))
            ),
        )
        .values(
            status=sa.case(
                (parent_status == "cancelled", "cancelled"),
                else_=final_status,
            ),
            completed_at=completed_at,
        )
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------


async def create_workflow(
    session: AsyncSession,
    *,
    workflow_id: str,
    name: str,
    definition: dict[str, object],
    description: str = "",
    version: int = 1,
    is_system: bool = False,
    owner_email: str | None = None,
    lifecycle: str = "persistent",
    archived_at: datetime | None = None,
) -> WorkflowRow:
    """Create a workflow record."""
    await _hold_workflow_references(session, definition)
    row = WorkflowRow(
        workflow_id=workflow_id,
        name=name,
        description=description,
        version=version,
        definition=definition,
        is_system=is_system,
        owner_email=owner_email,
        lifecycle=lifecycle,
        archived_at=archived_at,
    )
    session.add(row)
    await session.flush()
    return row


async def get_workflow(
    session: AsyncSession, workflow_id: str, *, for_update: bool = False
) -> WorkflowRow | None:
    """Get a workflow by ID, optionally locking the row for a read-modify-write."""
    query = select(WorkflowRow).where(WorkflowRow.workflow_id == workflow_id)
    if for_update:
        query = query.with_for_update()
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def list_workflows(
    session: AsyncSession,
    *,
    owner_email: str | None = None,
    include_system: bool = True,
    include_ephemeral: bool = False,
) -> list[WorkflowRow]:
    """List workflows, optionally filtered by owner."""
    query = select(WorkflowRow).order_by(WorkflowRow.name.asc())
    conditions: list[Any] = []
    if include_system:
        conditions.append(WorkflowRow.is_system.is_(True))
    if owner_email is not None:
        conditions.append(WorkflowRow.owner_email == owner_email)
    if conditions:
        query = query.where(sa.or_(*conditions))
    if not include_ephemeral:
        query = query.where(
            WorkflowRow.lifecycle == "persistent", WorkflowRow.archived_at.is_(None)
        )
    result = await session.execute(query)
    return list(result.scalars().all())


async def update_workflow(
    session: AsyncSession,
    workflow_id: str,
    *,
    updates: dict[str, Any],
) -> bool:
    """Update a workflow row."""
    new_definition = updates.get("definition")
    statement = select(WorkflowRow).where(WorkflowRow.workflow_id == workflow_id)
    if new_definition is not None:
        # Compared with the stored definition under the row lock, so an ID another
        # save just removed is held again rather than taken as already named.
        statement = statement.with_for_update().execution_options(populate_existing=True)
    row = await session.scalar(statement)
    if row is None:
        return False
    if new_definition is not None:
        await _hold_workflow_references(session, new_definition, row.definition)
    for field_name, value in updates.items():
        if hasattr(row, field_name) and value is not None:
            setattr(row, field_name, value)
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def _hold_workflow_references(
    session: AsyncSession, definition: Any, previous: Any = None
) -> None:
    """Content a workflow names by literal ID is in use: hold what this save adds.

    A literal ID is content only when a revision or a document carries it; IDs
    the definition already named are held by it already.
    """
    from cognis.core.content_references import literal_content_ids
    from cognis.store.document_locks import ContentUnavailableError, hold_content

    named = literal_content_ids(definition) - literal_content_ids(previous)
    if not named:
        return
    revisions = set(
        await session.scalars(
            select(ArtifactRecordRow.artifact_id).where(ArtifactRecordRow.artifact_id.in_(named))
        )
    ) | set(
        await session.scalars(
            select(DeliverableRow.deliverable_id).where(DeliverableRow.deliverable_id.in_(named))
        )
    )
    documents: set[str] = set()
    for lineage_column in (ArtifactRecordRow.lineage_id, DeliverableRow.lineage_id):
        documents |= {
            str(ref)
            for ref in await session.scalars(
                select(lineage_column).where(lineage_column.in_(named - revisions)).distinct()
            )
        }
    if gone := await hold_content(session, exact=revisions, lineages=documents):
        raise ContentUnavailableError(gone)


async def delete_workflow(session: AsyncSession, workflow_id: str) -> bool:
    """Delete a workflow row."""
    result = await session.execute(
        delete(WorkflowRow).where(WorkflowRow.workflow_id == workflow_id)
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def get_system_workflow_override(
    session: AsyncSession, *, owner_email: str, workflow_id: str
) -> SystemWorkflowOverride | None:
    """Return the per-user override for a shipped system workflow."""

    result = await session.execute(
        select(SystemWorkflowOverride).where(
            SystemWorkflowOverride.owner_email == owner_email,
            SystemWorkflowOverride.workflow_id == workflow_id,
        )
    )
    return result.scalar_one_or_none()


async def list_system_workflow_overrides(
    session: AsyncSession, *, owner_email: str
) -> list[SystemWorkflowOverride]:
    """List all system-workflow overrides for a user."""

    result = await session.execute(
        select(SystemWorkflowOverride).where(SystemWorkflowOverride.owner_email == owner_email)
    )
    return list(result.scalars().all())


async def upsert_system_workflow_override(
    session: AsyncSession,
    *,
    owner_email: str,
    workflow_id: str,
    disabled: bool | None = None,
    step_overrides: dict[str, Any] | None = None,
) -> SystemWorkflowOverride:
    """Create or update a per-user system-workflow override row."""

    row = await get_system_workflow_override(
        session, owner_email=owner_email, workflow_id=workflow_id
    )
    if row is None:
        row = SystemWorkflowOverride(
            override_id=f"swo_{uuid.uuid4().hex[:12]}",
            owner_email=owner_email,
            workflow_id=workflow_id,
        )
        session.add(row)
    if disabled is not None:
        row.disabled = disabled
    row.step_overrides = step_overrides
    row.updated_at = _utcnow()
    await session.flush()
    return row


async def delete_system_workflow_override(
    session: AsyncSession, *, owner_email: str, workflow_id: str
) -> bool:
    """Delete a per-user system-workflow override row."""

    result = await session.execute(
        delete(SystemWorkflowOverride).where(
            SystemWorkflowOverride.owner_email == owner_email,
            SystemWorkflowOverride.workflow_id == workflow_id,
        )
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def list_model_routing(
    session: AsyncSession, owner_email: str | None = None
) -> list[ModelRouting]:
    """List all model routing rows."""
    stmt = select(ModelRouting)
    if owner_email is not None:
        stmt = stmt.where(ModelRouting.owner_email == owner_email)
    result = await session.execute(
        stmt.order_by(ModelRouting.owner_email.asc(), ModelRouting.task_type.asc())
    )
    return list(result.scalars().all())


async def get_model_routing(
    session: AsyncSession, task_type: str, owner_email: str = SYSTEM_USER_EMAIL
) -> ModelRouting | None:
    """Get a model routing row by task type."""
    result = await session.execute(
        select(ModelRouting).where(
            ModelRouting.task_type == task_type,
            ModelRouting.owner_email == owner_email,
        )
    )
    return result.scalar_one_or_none()


async def upsert_model_routing(
    session: AsyncSession,
    *,
    task_type: str,
    provider_id: str | None,
    model: str,
    owner_email: str = SYSTEM_USER_EMAIL,
    config: dict[str, Any] | None = None,
) -> ModelRouting:
    """Create or update a model routing row."""
    existing = await get_model_routing(session, task_type, owner_email)
    if existing is not None:
        existing.provider_id = provider_id
        existing.model = model
        existing.config = config
        existing.updated_at = datetime.now(UTC)
        await session.flush()
        return existing
    row = ModelRouting(
        route_id=f"route_{uuid.uuid4().hex[:12]}",
        task_type=task_type,
        owner_email=owner_email,
        provider_id=provider_id,
        model=model,
        config=config,
    )
    session.add(row)
    await session.flush()
    return row


async def delete_model_routing(
    session: AsyncSession, task_type: str, owner_email: str = SYSTEM_USER_EMAIL
) -> bool:
    """Delete a model routing row."""
    result = await session.execute(
        delete(ModelRouting).where(
            ModelRouting.task_type == task_type,
            ModelRouting.owner_email == owner_email,
        )
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def create_llm_provider_auth_session(
    session: AsyncSession,
    *,
    setup_id: str,
    provider_id: str,
    owner_email: str,
    actor_email: str,
    executor_id: str | None,
    credential_id: str,
    expires_at: datetime,
    status_payload: dict[str, Any] | None = None,
) -> LLMProviderAuthSession:
    row = LLMProviderAuthSession(
        setup_id=setup_id,
        provider_id=provider_id,
        owner_email=owner_email,
        actor_email=actor_email,
        executor_id=executor_id,
        state="awaiting_user",
        credential_id=credential_id,
        expires_at=expires_at,
        status_payload=status_payload or {},
    )
    session.add(row)
    await session.flush()
    return row


async def get_active_llm_provider_auth_session(
    session: AsyncSession, provider_id: str, owner_email: str
) -> LLMProviderAuthSession | None:
    result = await session.execute(
        select(LLMProviderAuthSession)
        .where(
            LLMProviderAuthSession.provider_id == provider_id,
            LLMProviderAuthSession.owner_email == owner_email,
            LLMProviderAuthSession.state.in_(
                [
                    "created",
                    "executor_starting",
                    "awaiting_user",
                    "authorizing",
                    "code_submitted",
                ]
            ),
        )
        .order_by(LLMProviderAuthSession.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_llm_provider_auth_session(
    session: AsyncSession, setup_id: str
) -> LLMProviderAuthSession | None:
    return await session.get(LLMProviderAuthSession, setup_id)


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------


async def create_schedule(
    session: AsyncSession,
    *,
    schedule_id: str | None = None,
    name: str,
    description: str | None = None,
    schedule_type: str = "cron",
    cron_expr: str | None = None,
    interval_seconds: int | None = None,
    one_shot_at: datetime | None = None,
    timezone: str = "UTC",
    agent_id: str,
    agent_profile_id: str | None = None,
    workflow_id: str | None = None,
    project_id: str | None = None,
    skill_id: str | None = None,
    task_template: dict[str, object],
    enabled: bool = True,
    max_concurrent_runs: int = 1,
    delete_after_run: bool = False,
    retry_failed_tasks: bool = False,
    fail_paused_task_on_next_fire: bool = True,
    completion_mode_family: str = "auto",
    allow_silent_completion: bool = False,
    on_finish_instructions: str | None = None,
    interaction_mode_override: str | None = "none",
    step_profile_id: str | None = None,
    next_fire_at: datetime | None = None,
    created_by: str,
    creation_origin: str | None = None,
    configured_by_agent_id: str | None = None,
    precheck: bool = False,
    trigger_lineages: list[str] | None = None,
) -> Schedule:
    """Create a schedule record."""
    from cognis.models.task import TaskDelivery, validate_task_delivery
    from cognis.models.workflow import CompletionDeliveryPolicy

    validate_task_delivery(
        TaskDelivery.model_validate(task_template.get("delivery") or {}),
        CompletionDeliveryPolicy(
            completion_mode_family=completion_mode_family,
            allow_silent_completion=allow_silent_completion,
            on_finish_instructions=on_finish_instructions,
        ),
    )
    row = Schedule(
        schedule_id=schedule_id or f"sched_{uuid.uuid4().hex}",
        name=name,
        description=description,
        schedule_type=schedule_type,
        cron_expr=cron_expr,
        interval_seconds=interval_seconds,
        one_shot_at=one_shot_at,
        timezone=timezone,
        agent_id=agent_id,
        agent_profile_id=agent_profile_id,
        workflow_id=workflow_id,
        project_id=project_id,
        skill_id=skill_id,
        task_template=task_template,
        enabled=enabled,
        max_concurrent_runs=max_concurrent_runs,
        delete_after_run=delete_after_run,
        retry_failed_tasks=retry_failed_tasks,
        fail_paused_task_on_next_fire=fail_paused_task_on_next_fire,
        completion_mode_family=completion_mode_family,
        allow_silent_completion=allow_silent_completion,
        on_finish_instructions=on_finish_instructions,
        interaction_mode_override=interaction_mode_override,
        step_profile_id=step_profile_id,
        next_fire_at=next_fire_at,
        created_by=created_by,
        creation_origin=creation_origin,
        configured_by_agent_id=configured_by_agent_id,
        precheck=precheck,
        trigger_lineages=trigger_lineages,
    )
    await _hold_trigger_lineages(session, trigger_lineages)
    session.add(row)
    await session.flush()
    return row


async def _hold_trigger_lineages(session: AsyncSession, lineages: list[str] | None) -> None:
    """A trigger uses its document: hold it against Trash until this write commits."""
    from cognis.store.document_locks import ContentUnavailableError, hold_content

    if lineages and (gone := await hold_content(session, lineages=lineages)):
        raise ContentUnavailableError(gone)


async def get_schedule(session: AsyncSession, schedule_id: str) -> Schedule | None:
    """Get a schedule by ID."""
    result = await session.execute(select(Schedule).where(Schedule.schedule_id == schedule_id))
    return result.scalar_one_or_none()


async def list_schedules(
    session: AsyncSession,
    *,
    created_by: str | None = None,
    enabled: bool | None = None,
    schedule_type: str | None = None,
    agent_id: str | None = None,
    project_id: str | None = None,
) -> list[Schedule]:
    """List schedules with optional filters."""
    stmt = select(Schedule).order_by(Schedule.name)
    if created_by is not None:
        stmt = stmt.where(Schedule.created_by == created_by)
    if enabled is not None:
        stmt = stmt.where(Schedule.enabled == enabled)
    if schedule_type is not None:
        stmt = stmt.where(Schedule.schedule_type == schedule_type)
    if agent_id is not None:
        stmt = stmt.where(Schedule.agent_id == agent_id)
    if project_id is not None:
        stmt = stmt.where(Schedule.project_id == project_id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def update_schedule(
    session: AsyncSession,
    schedule_id: str,
    **fields: Any,
) -> Schedule | None:
    """Update mutable fields on a schedule. Returns the updated row or None."""
    row = await get_schedule(session, schedule_id)
    if row is None:
        return None
    from cognis.models.task import TaskDelivery, validate_task_delivery
    from cognis.models.workflow import CompletionDeliveryPolicy

    template = fields.get("task_template", row.task_template) or {}
    validate_task_delivery(
        TaskDelivery.model_validate(template.get("delivery") or {}),
        CompletionDeliveryPolicy(
            completion_mode_family=fields.get("completion_mode_family", row.completion_mode_family),
            allow_silent_completion=fields.get(
                "allow_silent_completion", row.allow_silent_completion
            ),
            on_finish_instructions=fields.get("on_finish_instructions", row.on_finish_instructions),
        ),
    )
    allowed = {
        "name",
        "description",
        "schedule_type",
        "cron_expr",
        "interval_seconds",
        "one_shot_at",
        "timezone",
        "agent_id",
        "agent_profile_id",
        "workflow_id",
        "project_id",
        "skill_id",
        "task_template",
        "enabled",
        "max_concurrent_runs",
        "delete_after_run",
        "retry_failed_tasks",
        "fail_paused_task_on_next_fire",
        "completion_mode_family",
        "allow_silent_completion",
        "on_finish_instructions",
        "interaction_mode_override",
        "step_profile_id",
        "next_fire_at",
        "disabled_reason",
        "consecutive_errors",
        "creation_origin",
        "configured_by_agent_id",
        "precheck",
        "trigger_lineages",
        "recheck_requested_at",
        "consecutive_check_errors",
    }
    if "trigger_lineages" in fields:
        await _hold_trigger_lineages(session, fields["trigger_lineages"])
    for key, value in fields.items():
        if key in allowed:
            setattr(row, key, value)
    if "next_fire_at" in fields:
        # Written even when it equals the loaded value: the scheduler may have
        # moved it since, and the edit's timing must carry its own next fire.
        flag_modified(row, "next_fire_at")
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return row


async def delete_schedule(session: AsyncSession, schedule_id: str) -> bool:
    """Delete a schedule by ID."""
    result = await session.execute(delete(Schedule).where(Schedule.schedule_id == schedule_id))
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


def schedule_recheck_ready() -> sa.ColumnElement[bool]:
    """A requested precheck may run now (apart from a running task of the schedule).

    A one-shot fires only at its time, and a failed check keeps its retry
    backoff; their requests wait for that fire, which clears them.
    """
    return and_(
        Schedule.precheck.is_(True),
        Schedule.recheck_requested_at.isnot(None),
        Schedule.schedule_type != "one_shot",
        Schedule.consecutive_check_errors == 0,
    )


async def list_due_schedules(session: AsyncSession, now: datetime) -> list[Schedule]:
    """Return enabled schedules due at *now*: their next fire, or a requested precheck."""
    stmt = (
        select(Schedule)
        .where(
            Schedule.enabled.is_(True),
            or_(
                and_(Schedule.next_fire_at.isnot(None), Schedule.next_fire_at <= now),
                schedule_recheck_ready(),
            ),
        )
        .order_by(Schedule.next_fire_at)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def update_schedule_fire_state(
    session: AsyncSession,
    schedule_id: str,
    *,
    last_fired_at: datetime,
    next_fire_at: datetime | None,
    last_run_status: str,
    consecutive_errors: int,
    disabled_reason: str | None | _UnsetValue = _UNSET,
    last_terminal_task_id: str | None | _UnsetValue = _UNSET,
    enabled: bool | None = None,
) -> None:
    """Atomically update schedule state after a fire attempt."""
    values: dict[str, Any] = {
        "last_fired_at": last_fired_at,
        "next_fire_at": next_fire_at,
        "last_run_status": last_run_status,
        "consecutive_errors": consecutive_errors,
        "updated_at": datetime.now(UTC),
    }
    if disabled_reason is not _UNSET:
        values["disabled_reason"] = disabled_reason
    if last_terminal_task_id is not _UNSET:
        values["last_terminal_task_id"] = last_terminal_task_id
    if enabled is not None:
        values["enabled"] = enabled
    await session.execute(
        update(Schedule).where(Schedule.schedule_id == schedule_id).values(**values)
    )
    await session.flush()


async def count_active_tasks_for_schedule(session: AsyncSession, schedule_id: str) -> int:
    """Count running/queued/ready tasks created by a specific schedule."""
    result = await session.execute(
        select(sa.func.count())
        .select_from(Task)
        .where(
            Task.source_type == "scheduler",
            Task.source_ref == schedule_id,
            Task.status.in_(["queued", "ready", "running", "paused"]),
        )
    )
    return int(result.scalar_one())


async def count_active_schedules_for_project(
    session: AsyncSession,
    project_id: str,
    *,
    created_by: str | None = None,
) -> int:
    """Count currently active schedules bound to a project."""
    stmt = (
        select(sa.func.count())
        .select_from(Schedule)
        .where(
            Schedule.project_id == project_id,
            Schedule.enabled.is_(True),
            Schedule.next_fire_at.isnot(None),
        )
    )
    if created_by is not None:
        stmt = stmt.where(Schedule.created_by == created_by)
    result = await session.execute(stmt)
    return int(result.scalar_one())


async def get_latest_schedule_task_runs(
    session: AsyncSession,
    schedule_ids: list[str],
    *,
    created_by: str,
) -> dict[str, tuple[str, datetime | None]]:
    """Return the newest scheduler-created task status per schedule."""
    if not schedule_ids:
        return {}

    ranked_runs = (
        select(
            Task.source_ref.label("schedule_id"),
            Task.status.label("status"),
            Task.created_at.label("created_at"),
            sa.func.row_number()
            .over(
                partition_by=Task.source_ref,
                order_by=(Task.created_at.desc(), Task.task_id.desc()),
            )
            .label("row_number"),
        )
        .where(
            Task.source_type == "scheduler",
            Task.source_ref.in_(schedule_ids),
            Task.created_by == created_by,
        )
        .subquery()
    )

    result = await session.execute(
        select(
            ranked_runs.c.schedule_id,
            ranked_runs.c.status,
            ranked_runs.c.created_at,
        ).where(ranked_runs.c.row_number == 1)
    )
    return {
        str(schedule_id): (str(status), created_at)
        for schedule_id, status, created_at in result.all()
        if schedule_id is not None and status is not None
    }


# --- Skills ---


async def list_skills(session: AsyncSession, owner_email: str | None = None) -> list[SkillRow]:
    """List all skills, optionally filtered by owner."""
    stmt = select(SkillRow).order_by(SkillRow.name)
    if owner_email is not None:
        stmt = stmt.where(
            sa.or_(SkillRow.owner_email == owner_email, SkillRow.owner_email.is_(None))
        )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_skill(session: AsyncSession, skill_id: str) -> SkillRow | None:
    """Get a skill by ID."""
    result = await session.execute(select(SkillRow).where(SkillRow.skill_id == skill_id))
    return result.scalar_one_or_none()


async def create_skill(
    session: AsyncSession,
    *,
    skill_id: str | None = None,
    name: str,
    description: str | None = None,
    instructions: str,
    tools: list[dict[str, Any]] | dict[str, Any] | None = None,
    linked_tool_ids: list[str] | None = None,
    prompt_templates: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    auto_load: bool = False,
    is_system: bool = False,
    source: str = "db",
    owner_email: str | None = None,
) -> SkillRow:
    """Create a skill record."""
    row = SkillRow(
        skill_id=skill_id or f"skill_{uuid.uuid4().hex[:12]}",
        name=name,
        description=description,
        instructions=instructions,
        tools=tools,
        linked_tool_ids=linked_tool_ids,
        prompt_templates=prompt_templates,
        tags=tags,
        auto_load=auto_load,
        is_system=is_system,
        source=source,
        owner_email=owner_email,
    )
    session.add(row)
    await session.flush()
    return row


async def update_skill(
    session: AsyncSession,
    skill_id: str,
    *,
    owner_email: str | None = None,
    **kwargs: Any,
) -> SkillRow | None:
    """Update a skill by ID.

    When ``owner_email`` is provided, only skills owned by that user or
    with ``source='db'``/``source='imported'`` can be updated.  Global
    skills (owner_email is None) cannot be mutated by non-owners.
    """
    if owner_email is not None:
        row = await get_skill_scoped(session, skill_id, owner_email=owner_email)
    else:
        row = await get_skill(session, skill_id)
    if row is None:
        return None
    if row.source not in ("db", "imported"):
        raise ValueError("Cannot update read-only skills")
    if row.is_system:
        raise ValueError("Cannot modify system skills directly")
    # Prevent non-owners from mutating global skills
    if owner_email is not None and row.owner_email is None:
        raise ValueError("Cannot modify global skills")
    for key, value in kwargs.items():
        if hasattr(row, key) and key != "owner_email":
            setattr(row, key, value)
    await session.flush()
    return row


async def reset_skill_to_defaults(
    session: AsyncSession,
    skill_id: str,
    *,
    name: str,
    description: str | None,
    instructions: str,
    tools: list[dict[str, Any]] | None,
    linked_tool_ids: list[str] | None,
    prompt_templates: dict[str, Any] | None,
    tags: list[str] | None,
    auto_load: bool,
) -> SkillRow | None:
    """Reset a system skill row to canonical default content."""

    row = await get_skill(session, skill_id)
    if row is None:
        return None
    row.name = name
    row.description = description
    row.instructions = instructions
    row.tools = tools
    row.linked_tool_ids = linked_tool_ids
    row.prompt_templates = prompt_templates
    row.tags = tags
    row.auto_load = auto_load
    row.is_system = True
    await session.flush()
    return row


async def delete_skill(
    session: AsyncSession, skill_id: str, *, owner_email: str | None = None
) -> bool:
    """Delete a skill by ID.

    Only DB-managed or imported skills can be deleted.  When
    ``owner_email`` is provided, global skills (owner_email is None)
    cannot be deleted by non-owners.
    """
    if owner_email is not None:
        row = await get_skill_scoped(session, skill_id, owner_email=owner_email)
    else:
        row = await get_skill(session, skill_id)
    if row is None:
        return False
    if row.source not in ("db", "imported"):
        raise ValueError("Cannot delete read-only skills")
    if row.is_system:
        raise ValueError("Cannot delete system skills")
    if owner_email is not None and row.owner_email is None:
        raise ValueError("Cannot delete global skills")
    await session.execute(delete(SkillRow).where(SkillRow.skill_id == skill_id))
    return True


async def get_skill_scoped(
    session: AsyncSession, skill_id: str, *, owner_email: str | None = None
) -> SkillRow | None:
    """Get a skill by ID with owner scoping.

    Returns the skill only if it belongs to the given owner or is global
    (owner_email is None).  This fixes the original unscoped get_skill.
    """
    stmt = select(SkillRow).where(SkillRow.skill_id == skill_id)
    if owner_email is not None:
        stmt = stmt.where(
            sa.or_(SkillRow.owner_email == owner_email, SkillRow.owner_email.is_(None))
        )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


# --- Skill Versions ---


async def create_skill_version(
    session: AsyncSession,
    *,
    version_id: str | None = None,
    skill_id: str,
    version_number: int,
    content_hash: str,
    instructions: str,
    tools: list[dict[str, Any]] | None = None,
    linked_tool_ids: list[str] | None = None,
    prompt_templates: dict[str, Any] | None = None,
    secret_placeholders: list[str] | None = None,
    steps: list[dict[str, Any]] | None = None,
    decomposition_source_hash: str | None = None,
    source_url: str | None = None,
    resolved_url: str | None = None,
    commit_sha: str | None = None,
    import_checksum: str | None = None,
    imported_at: Any | None = None,
    import_format: str | None = None,
    asset_manifest: list[dict[str, Any]] | None = None,
    schema_version: int = 1,
) -> SkillVersionRow:
    """Create an immutable skill version record."""
    row = SkillVersionRow(
        version_id=version_id or f"sv_{uuid.uuid4().hex[:12]}",
        skill_id=skill_id,
        version_number=version_number,
        content_hash=content_hash,
        schema_version=schema_version,
        instructions=instructions,
        tools=tools,
        linked_tool_ids=linked_tool_ids,
        prompt_templates=prompt_templates,
        secret_placeholders=secret_placeholders,
        steps=steps,
        decomposition_source_hash=decomposition_source_hash,
        source_url=source_url,
        resolved_url=resolved_url,
        commit_sha=commit_sha,
        import_checksum=import_checksum,
        imported_at=imported_at,
        import_format=import_format,
        asset_manifest=asset_manifest,
    )
    session.add(row)
    await session.flush()
    return row


async def get_skill_version(session: AsyncSession, version_id: str) -> SkillVersionRow | None:
    """Get a skill version by ID."""
    result = await session.execute(
        select(SkillVersionRow).where(SkillVersionRow.version_id == version_id)
    )
    return result.scalar_one_or_none()


async def list_skill_versions(session: AsyncSession, skill_id: str) -> list[SkillVersionRow]:
    """List all versions of a skill, ordered by version number descending."""
    result = await session.execute(
        select(SkillVersionRow)
        .where(SkillVersionRow.skill_id == skill_id)
        .order_by(SkillVersionRow.version_number.desc())
    )
    return list(result.scalars().all())


async def get_next_version_number(session: AsyncSession, skill_id: str) -> int:
    """Get the next version number for a skill.

    Locks the parent skill row (FOR UPDATE) to serialize concurrent
    version creation.  This works on both SQLite (no-op lock) and
    PostgreSQL (row-level lock).
    """
    # Lock the parent skill row to serialize concurrent version writes
    await session.execute(select(SkillRow).where(SkillRow.skill_id == skill_id).with_for_update())
    result = await session.execute(
        select(sa.func.max(SkillVersionRow.version_number)).where(
            SkillVersionRow.skill_id == skill_id
        )
    )
    current_max = result.scalar_one_or_none()
    return (current_max or 0) + 1


async def set_current_version(session: AsyncSession, skill_id: str, version_id: str) -> bool:
    """Set the current version of a skill (atomic publish)."""
    result = await session.execute(
        update(SkillRow).where(SkillRow.skill_id == skill_id).values(current_version_id=version_id)
    )
    return _rowcount(result) > 0


async def set_current_version_if_matches(
    session: AsyncSession,
    skill_id: str,
    *,
    expected_version_id: str,
    version_id: str,
) -> bool:
    """Publish a version only if the observed current version is still current."""

    result = await session.execute(
        update(SkillRow)
        .where(
            SkillRow.skill_id == skill_id,
            SkillRow.current_version_id == expected_version_id,
        )
        .values(current_version_id=version_id)
    )
    return _rowcount(result) > 0


# --- Skill Assets ---


async def create_skill_asset(
    session: AsyncSession,
    *,
    asset_id: str | None = None,
    skill_version_id: str,
    filename: str,
    artifact_namespace: str = "skills",
    artifact_object_id: str,
    content_hash: str,
    size_bytes: int = 0,
    content_type: str = "application/octet-stream",
) -> SkillAssetRow:
    """Create a skill asset record linked to the artifact store."""
    row = SkillAssetRow(
        asset_id=asset_id or f"sa_{uuid.uuid4().hex[:12]}",
        skill_version_id=skill_version_id,
        filename=filename,
        artifact_namespace=artifact_namespace,
        artifact_object_id=artifact_object_id,
        content_hash=content_hash,
        size_bytes=size_bytes,
        content_type=content_type,
    )
    session.add(row)
    await session.flush()
    return row


async def list_skill_assets(session: AsyncSession, skill_version_id: str) -> list[SkillAssetRow]:
    """List all assets for a skill version."""
    return await list_skill_assets_for_versions(session, [skill_version_id])


async def list_skill_assets_for_versions(
    session: AsyncSession, skill_version_ids: list[str]
) -> list[SkillAssetRow]:
    """List assets for already-visible skill versions, ordered within each version."""
    if not skill_version_ids:
        return []
    result = await session.execute(
        select(SkillAssetRow)
        .where(SkillAssetRow.skill_version_id.in_(skill_version_ids))
        .order_by(SkillAssetRow.skill_version_id.asc(), SkillAssetRow.filename.asc())
    )
    return list(result.scalars().all())


async def get_skill_asset(session: AsyncSession, asset_id: str) -> SkillAssetRow | None:
    """Get a skill asset by ID."""

    result = await session.execute(select(SkillAssetRow).where(SkillAssetRow.asset_id == asset_id))
    return result.scalar_one_or_none()


async def get_skill_asset_by_artifact_object(
    session: AsyncSession,
    *,
    artifact_namespace: str,
    artifact_object_id: str,
    filename: str,
) -> SkillAssetRow | None:
    """Get a skill asset by its artifact-store object reference."""

    result = await session.execute(
        select(SkillAssetRow)
        .where(
            SkillAssetRow.artifact_namespace == artifact_namespace,
            SkillAssetRow.artifact_object_id == artifact_object_id,
            SkillAssetRow.filename == filename,
        )
        .order_by(SkillAssetRow.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


# --- Executors ---


async def list_executors(
    session: AsyncSession,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
    for_update: bool = False,
    defer_observed_tools: bool = False,
    executor_ids: list[str] | None = None,
) -> list[ExecutorRow]:
    """List all executor configurations.

    ``defer_observed_tools=True`` returns rows without the ``observed_tools``
    payload; callers that need it for one selected row can
    ``await session.refresh(row, attribute_names=["observed_tools"])``.
    """
    stmt = select(ExecutorRow).order_by(ExecutorRow.name)
    if executor_ids is not None:
        stmt = stmt.where(ExecutorRow.executor_id.in_(executor_ids))
    if defer_observed_tools:
        stmt = stmt.options(executor_observed_tools_deferred())
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    ExecutorRow.owner_email == owner_email,
                    _shared_owner_clause(ExecutorRow.owner_email),
                )
            )
        else:
            stmt = stmt.where(ExecutorRow.owner_email == owner_email)
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def executor_ids_with_observed_tools(
    session: AsyncSession, executor_ids: list[str]
) -> set[str]:
    """Return executors that report a non-empty tool catalog, without loading the catalog."""

    if not executor_ids:
        return set()
    catalog = sa.cast(ExecutorRow.observed_tools, sa.String)
    result = await session.execute(
        select(ExecutorRow.executor_id).where(
            ExecutorRow.executor_id.in_(executor_ids),
            ExecutorRow.observed_tools.is_not(None),
            catalog.not_in(["null", "[]"]),
        )
    )
    return set(result.scalars().all())


async def repair_executor_observed_tool_names(
    session: AsyncSession,
    executor_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> list[str] | None:
    """Return the executor's tool names, storing them first if they were cleared.

    A release that does not maintain the names clears them by rewriting the
    catalog (see store/executor_tool_names_schema.py). The names are stored only
    if they are still NULL and the revision is the one read, so a catalog
    written in between, which always bumps it, is never paired with names of
    the catalog read here; that holds on SQLite too, which ignores the row lock
    PostgreSQL also takes. The catalog itself is not written, so the
    stale-names trigger does not fire. ``owner_email`` limits the read to the executors ``list_executors``
    shows; an executor outside it yields ``None``.
    """

    stmt = (
        select(
            ExecutorRow.observed_tools,
            ExecutorRow.observed_tool_names,
            ExecutorRow.observed_tool_names_revision,
        )
        .where(ExecutorRow.executor_id == executor_id)
        .with_for_update()
    )
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    ExecutorRow.owner_email == owner_email,
                    _shared_owner_clause(ExecutorRow.owner_email),
                )
            )
        else:
            stmt = stmt.where(ExecutorRow.owner_email == owner_email)
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return None
    catalog, stored, revision = row
    if stored is not None:
        return list(stored)
    names = executor_observed_tool_names(catalog)
    if names is not None:
        await session.execute(
            update(ExecutorRow)
            .where(
                ExecutorRow.executor_id == executor_id,
                ExecutorRow.observed_tool_names.is_(None),
                ExecutorRow.observed_tool_names_revision == revision,
            )
            # A derived observation is not a configuration edit.
            .values(observed_tool_names=names, updated_at=ExecutorRow.updated_at)
        )
    return names


async def list_active_websocket_executors(
    session: AsyncSession,
    *,
    for_update: bool = False,
) -> list[ExecutorRow]:
    """List active websocket executors whose global runtime config can be refreshed."""

    stmt = (
        select(ExecutorRow)
        .where(
            ExecutorRow.executor_type == "websocket",
            ExecutorRow.status == "active",
        )
        .order_by(ExecutorRow.executor_id)
        .options(executor_observed_tools_deferred())
    )
    if for_update:
        stmt = stmt.with_for_update()
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_websocket_executors_for_mcp_server(
    session: AsyncSession,
    server_id: str,
    *,
    for_update: bool = False,
) -> list[ExecutorRow]:
    """List websocket executors whose config references an MCP server."""

    rows = await list_executors(
        session,
        for_update=for_update,
        defer_observed_tools=True,
    )
    result = []
    for row in rows:
        if row.executor_type != "websocket":
            continue
        config = row.config if isinstance(row.config, dict) else {}
        server_ids = config.get("mcp_server_ids")
        if isinstance(server_ids, list) and server_id in server_ids:
            result.append(row)
    return result


async def get_executor_row(
    session: AsyncSession,
    executor_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
    defer_observed_tools: bool = False,
    for_update: bool = False,
) -> ExecutorRow | None:
    """Get an executor by ID (see ``list_executors`` for ``defer_observed_tools``).

    ``for_update`` locks the row so a precondition check and the following
    write see no concurrent configuration change.
    """
    stmt = select(ExecutorRow).where(ExecutorRow.executor_id == executor_id)
    if for_update:
        stmt = stmt.with_for_update()
    if defer_observed_tools:
        stmt = stmt.options(executor_observed_tools_deferred())
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    ExecutorRow.owner_email == owner_email,
                    _shared_owner_clause(ExecutorRow.owner_email),
                )
            )
        else:
            stmt = stmt.where(ExecutorRow.owner_email == owner_email)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_default_executor(
    session: AsyncSession,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> ExecutorRow | None:
    """Get the default executor (is_default=True)."""
    stmt = select(ExecutorRow).where(ExecutorRow.is_default.is_(True)).limit(1)
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    ExecutorRow.owner_email == owner_email,
                    _shared_owner_clause(ExecutorRow.owner_email),
                )
            )
        else:
            stmt = stmt.where(ExecutorRow.owner_email == owner_email)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def create_executor(
    session: AsyncSession,
    *,
    executor_id: str | None = None,
    name: str,
    executor_type: str = "in_process",
    labels: dict[str, Any] | None = None,
    enabled_tools: list[str] | None = None,
    enabled_tool_groups: list[str] | None = None,
    config: dict[str, Any] | None = None,
    is_default: bool = False,
    owner_email: str | None = None,
    shared: bool = False,
) -> ExecutorRow:
    """Create an executor configuration."""
    row = ExecutorRow(
        executor_id=executor_id or f"exec_{uuid.uuid4().hex[:12]}",
        name=name,
        executor_type=executor_type,
        labels=labels,
        enabled_tools=enabled_tools or [],
        enabled_tool_groups=enabled_tool_groups or [],
        config=config,
        is_default=is_default,
        owner_email=SYSTEM_USER_EMAIL if shared else owner_email,
    )
    session.add(row)
    await session.flush()
    return row


async def update_executor(
    session: AsyncSession,
    executor_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
    **kwargs: Any,
) -> ExecutorRow | None:
    """Update an executor by ID."""
    row = await get_executor_row(
        session,
        executor_id,
        owner_email=owner_email,
        include_shared=include_shared,
    )
    if row is None:
        return None
    if "shared" in kwargs:
        shared = bool(kwargs.pop("shared"))
        row.owner_email = SYSTEM_USER_EMAIL if shared else owner_email
    for key, value in kwargs.items():
        if hasattr(row, key):
            setattr(row, key, value)
    await session.flush()
    return row


async def delete_executor(
    session: AsyncSession,
    executor_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> bool:
    """Delete an executor by ID."""
    row = await get_executor_row(
        session,
        executor_id,
        owner_email=owner_email,
        include_shared=include_shared,
    )
    if row is None:
        return False
    stmt = delete(ExecutorRow).where(ExecutorRow.executor_id == executor_id)
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    ExecutorRow.owner_email == owner_email,
                    _shared_owner_clause(ExecutorRow.owner_email),
                )
            )
        else:
            stmt = stmt.where(ExecutorRow.owner_email == owner_email)
    await session.execute(stmt)
    return True


async def update_executor_runtime_state(
    session: AsyncSession,
    executor_id: str,
    *,
    desired_config_version: int | None = None,
    applied_config_version: int | None = None,
    observed_tools: list[dict[str, Any]] | None = None,
    runtime_metadata: dict[str, Any] | None = None,
    last_observed_at: datetime | None = None,
    runtime_state: str | None = None,
) -> ExecutorRow | None:
    row = await get_executor_row(session, executor_id)
    if row is None:
        return None
    if desired_config_version is not None:
        row.desired_config_version = desired_config_version
    if applied_config_version is not None:
        row.applied_config_version = applied_config_version
    if observed_tools is not None:
        row.observed_tools = observed_tools
        # Same UPDATE as the catalog; the revision tells the stale-names trigger
        # that this writer kept the names current.
        row.observed_tool_names = executor_observed_tool_names(observed_tools)
        row.observed_tool_names_revision = ExecutorRow.observed_tool_names_revision + 1
        # Values equal to stale loaded ones would otherwise be left out of the
        # UPDATE, pairing this catalog with another writer's names.
        flag_modified(row, "observed_tools")
        flag_modified(row, "observed_tool_names")
    if runtime_metadata is not None:
        row.runtime_metadata = runtime_metadata
    if last_observed_at is not None:
        row.last_observed_at = last_observed_at
    if runtime_state is not None:
        row.runtime_state = runtime_state
    if not session.is_modified(row):
        return row
    # Runtime observations are not configuration edits. Setting updated_at to
    # its own current database value suppresses onupdate without writing back
    # the possibly stale loaded value, so management compare-and-swap on
    # updated_at only conflicts with real configuration changes.
    row.updated_at = ExecutorRow.updated_at
    await session.flush()
    await session.refresh(row, ["updated_at", "observed_tool_names_revision"])
    return row


async def normalize_executor_desired_config_version(
    session: AsyncSession,
    executor_id: str,
    *,
    minimum_version: int = 1,
) -> bool:
    """Atomically raise a legacy executor desired generation to the minimum."""

    result = await session.execute(
        update(ExecutorRow)
        .where(
            ExecutorRow.executor_id == executor_id,
            ExecutorRow.desired_config_version < minimum_version,
        )
        .values(desired_config_version=minimum_version, updated_at=ExecutorRow.updated_at)
        .execution_options(synchronize_session=False)
    )
    await session.flush()
    return bool(getattr(result, "rowcount", 0))


async def bump_executor_reconfigure_generation(
    session: AsyncSession,
    executor_id: str,
    *,
    runtime_state: str,
) -> bool:
    """Atomically increment an executor config generation for reconfiguration."""

    result = await session.execute(
        update(ExecutorRow)
        .where(ExecutorRow.executor_id == executor_id)
        .values(
            desired_config_version=sa.func.coalesce(
                ExecutorRow.desired_config_version,
                0,
            )
            + 1,
            runtime_state=runtime_state,
            # A runtime generation is not a configuration edit; see
            # update_executor_runtime_state.
            updated_at=ExecutorRow.updated_at,
        )
        .execution_options(synchronize_session=False)
    )
    await session.flush()
    return bool(getattr(result, "rowcount", 0))


async def get_tool_classification_rows(
    session: AsyncSession,
    *,
    scope_key: str,
    tool_ids: list[str],
) -> list[ToolClassificationRow]:
    """Load persisted tool classifications for a scope and tool ids."""

    if not tool_ids:
        return []
    result = await session.execute(
        select(ToolClassificationRow).where(
            ToolClassificationRow.scope_key == scope_key,
            ToolClassificationRow.tool_id.in_(tool_ids),
        )
    )
    return list(result.scalars().all())


async def get_tool_classification_override_rows(
    session: AsyncSession,
    *,
    scope_key: str,
    tool_ids: list[str],
) -> list[ToolClassificationOverrideRow]:
    """Load manual tool classification overrides for a scope and tool ids."""

    if not tool_ids:
        return []
    result = await session.execute(
        select(ToolClassificationOverrideRow).where(
            ToolClassificationOverrideRow.scope_key == scope_key,
            ToolClassificationOverrideRow.tool_id.in_(tool_ids),
        )
    )
    return list(result.scalars().all())


async def upsert_tool_classification(
    session: AsyncSession,
    *,
    scope_key: str,
    owner_email: str | None,
    tool_id: str,
    source_type: str,
    fingerprint: str,
    tool_payload: dict[str, Any],
    category: str | None = None,
    capabilities: list[str] | None = None,
    classification_source: str | None = None,
    classification_confidence: float | None = None,
    status: str = "pending",
    attempts: int | None = None,
    next_retry_at: datetime | None = None,
    last_attempt_at: datetime | None = None,
    last_error: str | None = None,
) -> ToolClassificationRow:
    """Create or update persisted tool classification state."""

    dialect_name = session.get_bind().dialect.name
    if dialect_name in {"postgresql", "sqlite"}:
        stmt: Any = (
            postgresql_insert(ToolClassificationRow)
            if dialect_name == "postgresql"
            else sqlite_insert(ToolClassificationRow)
        )

        now = _utcnow()
        insert_values: dict[str, Any] = {
            "classification_id": f"tc_{uuid.uuid4().hex}",
            "scope_key": scope_key,
            "owner_email": owner_email,
            "tool_id": tool_id,
            "source_type": source_type,
            "fingerprint": fingerprint,
            "tool_payload": tool_payload,
            "status": status,
            "category": category,
            "capabilities": capabilities,
            "classification_source": classification_source,
            "classification_confidence": classification_confidence,
            "attempts": attempts or 0,
            "next_retry_at": next_retry_at,
            "last_attempt_at": last_attempt_at,
            "last_error": last_error,
            "updated_at": now,
        }
        update_values: dict[str, Any] = {
            "owner_email": owner_email,
            "source_type": source_type,
            "fingerprint": fingerprint,
            "tool_payload": tool_payload,
            "status": status,
            "category": category,
            "capabilities": capabilities,
            "classification_source": classification_source,
            "classification_confidence": classification_confidence,
            "last_error": last_error,
            "updated_at": now,
        }
        if attempts is not None:
            update_values["attempts"] = attempts
        if next_retry_at is not None or status == "ready":
            update_values["next_retry_at"] = next_retry_at
        if last_attempt_at is not None or status == "pending":
            update_values["last_attempt_at"] = last_attempt_at

        stmt = (
            stmt.values(**insert_values)
            .on_conflict_do_update(
                index_elements=["scope_key", "tool_id"],
                set_=update_values,
            )
            .returning(ToolClassificationRow)
        )
        result = await session.execute(stmt)
        row = cast(ToolClassificationRow, result.scalar_one())
        await session.flush()
        return row

    select_result = await session.execute(
        select(ToolClassificationRow).where(
            ToolClassificationRow.scope_key == scope_key,
            ToolClassificationRow.tool_id == tool_id,
        )
    )
    existing_row = select_result.scalar_one_or_none()
    if existing_row is None:
        new_row = ToolClassificationRow(
            classification_id=f"tc_{uuid.uuid4().hex}",
            scope_key=scope_key,
            owner_email=owner_email,
            tool_id=tool_id,
            source_type=source_type,
            fingerprint=fingerprint,
            tool_payload=tool_payload,
            status=status,
            category=category,
            capabilities=capabilities,
            classification_source=classification_source,
            classification_confidence=classification_confidence,
            attempts=attempts or 0,
            next_retry_at=next_retry_at,
            last_attempt_at=last_attempt_at,
            last_error=last_error,
        )
        session.add(new_row)
        await session.flush()
        return new_row

    existing_row.owner_email = owner_email
    existing_row.source_type = source_type
    existing_row.fingerprint = fingerprint
    existing_row.tool_payload = tool_payload
    existing_row.status = status
    existing_row.category = category
    existing_row.capabilities = capabilities
    existing_row.classification_source = classification_source
    existing_row.classification_confidence = classification_confidence
    if attempts is not None:
        existing_row.attempts = attempts
    if next_retry_at is not None or status == "ready":
        existing_row.next_retry_at = next_retry_at
    if last_attempt_at is not None or status == "pending":
        existing_row.last_attempt_at = last_attempt_at
    existing_row.last_error = last_error
    existing_row.updated_at = _utcnow()
    await session.flush()
    return existing_row


async def upsert_tool_classification_override(
    session: AsyncSession,
    *,
    scope_key: str,
    owner_email: str | None,
    tool_id: str,
    profile_group: str,
    capabilities: list[str],
) -> ToolClassificationOverrideRow:
    """Create or update a manual tool classification override."""

    result = await session.execute(
        select(ToolClassificationOverrideRow).where(
            ToolClassificationOverrideRow.scope_key == scope_key,
            ToolClassificationOverrideRow.tool_id == tool_id,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = ToolClassificationOverrideRow(
            override_id=f"tco_{uuid.uuid4().hex}",
            scope_key=scope_key,
            owner_email=owner_email,
            tool_id=tool_id,
            profile_group=profile_group,
            capabilities=capabilities,
        )
        session.add(row)
        await session.flush()
        return row
    row.owner_email = owner_email
    row.profile_group = profile_group
    row.capabilities = capabilities
    row.updated_at = _utcnow()
    await session.flush()
    return row


async def delete_tool_classification_override(
    session: AsyncSession,
    *,
    scope_key: str,
    tool_id: str,
) -> bool:
    """Delete a manual tool classification override."""

    result = await session.execute(
        delete(ToolClassificationOverrideRow).where(
            ToolClassificationOverrideRow.scope_key == scope_key,
            ToolClassificationOverrideRow.tool_id == tool_id,
        )
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def ensure_default_executor(session: AsyncSession) -> ExecutorRow:
    """Ensure a default in-process executor exists. Create one if missing."""
    existing = await get_default_executor(session)
    if existing is not None:
        return existing
    now = datetime.now(UTC)
    await insert_row_if_absent(
        session,
        cast(sa.Table, ExecutorRow.__table__),
        {
            "executor_id": "default_inprocess",
            "name": "Local (in-process)",
            "executor_type": "in_process",
            "enabled_tools": [],
            "enabled_tool_groups": [],
            "status": "active",
            "desired_config_version": 0,
            "applied_config_version": 0,
            "runtime_state": "offline",
            "token_version": 0,
            "is_default": True,
            "owner_email": SYSTEM_USER_EMAIL,
            "created_at": now,
            "updated_at": now,
        },
        index_elements=["executor_id"],
    )
    row = await get_executor_row(session, "default_inprocess")
    assert row is not None
    return row


# --- MCP Servers ---


async def list_mcp_servers(
    session: AsyncSession,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> list[MCPServerRow]:
    """List all MCP server configurations."""
    stmt = select(MCPServerRow).order_by(MCPServerRow.name)
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    MCPServerRow.owner_email == owner_email,
                    MCPServerRow.owner_email == SYSTEM_USER_EMAIL,
                )
            )
        else:
            stmt = stmt.where(MCPServerRow.owner_email == owner_email)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_mcp_server(
    session: AsyncSession,
    server_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> MCPServerRow | None:
    """Get an MCP server by ID."""
    stmt = select(MCPServerRow).where(MCPServerRow.server_id == server_id)
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    MCPServerRow.owner_email == owner_email,
                    MCPServerRow.owner_email == SYSTEM_USER_EMAIL,
                )
            )
        else:
            stmt = stmt.where(MCPServerRow.owner_email == owner_email)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def create_mcp_server(
    session: AsyncSession,
    *,
    server_id: str | None = None,
    name: str,
    transport: str = "stdio",
    command: str | None = None,
    url: str | None = None,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    auth_config: dict[str, Any] | None = None,
    timeout_seconds: int = 30,
    description: str | None = None,
    owner_email: str,
    status: str = "active",
    shared: bool = False,
) -> MCPServerRow:
    """Create an MCP server configuration."""
    row = MCPServerRow(
        server_id=server_id or f"mcp_{uuid.uuid4().hex[:12]}",
        name=name,
        transport=transport,
        command=command,
        url=url,
        args=args or [],
        env=env or {},
        headers=headers or {},
        auth_config=auth_config,
        timeout_seconds=timeout_seconds,
        description=description,
        owner_email=SYSTEM_USER_EMAIL if shared else owner_email,
        status=status,
    )
    session.add(row)
    await session.flush()
    return row


def mcp_oauth_resource_key(resource: str | None) -> str:
    """Normalize nullable OAuth resource into a deterministic uniqueness key."""

    return (resource or "").strip()


async def get_mcp_oauth_token(
    session: AsyncSession,
    *,
    user_email: str,
    mcp_server_id: str,
    issuer: str,
    resource: str | None,
) -> MCPOAuthTokenRow | None:
    result = await session.execute(
        select(MCPOAuthTokenRow).where(
            MCPOAuthTokenRow.user_email == user_email,
            MCPOAuthTokenRow.mcp_server_id == mcp_server_id,
            MCPOAuthTokenRow.issuer == issuer,
            MCPOAuthTokenRow.resource_key == mcp_oauth_resource_key(resource),
        )
    )
    return result.scalar_one_or_none()


async def get_mcp_oauth_token_for_server(
    session: AsyncSession,
    *,
    user_email: str,
    mcp_server_id: str,
) -> MCPOAuthTokenRow | None:
    result = await session.execute(
        select(MCPOAuthTokenRow)
        .where(
            MCPOAuthTokenRow.user_email == user_email,
            MCPOAuthTokenRow.mcp_server_id == mcp_server_id,
        )
        .order_by(
            case((MCPOAuthTokenRow.status == "active", 0), else_=1),
            MCPOAuthTokenRow.updated_at.desc(),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def list_due_mcp_oauth_tokens(
    session: AsyncSession,
    *,
    refresh_before: datetime,
    now: datetime,
    limit: int = 100,
) -> list[MCPOAuthTokenRow]:
    """List active OAuth tokens due for proactive refresh without locking them."""

    result = await session.execute(
        select(MCPOAuthTokenRow)
        .where(
            MCPOAuthTokenRow.status == "active",
            MCPOAuthTokenRow.expires_at.is_not(None),
            MCPOAuthTokenRow.expires_at <= refresh_before,
            sa.or_(
                MCPOAuthTokenRow.next_refresh_attempt_at.is_(None),
                MCPOAuthTokenRow.next_refresh_attempt_at <= now,
            ),
        )
        .order_by(MCPOAuthTokenRow.expires_at.asc())
        .limit(max(1, min(limit, 1000)))
    )
    return list(result.scalars().all())


async def upsert_mcp_oauth_token(
    session: AsyncSession,
    *,
    user_email: str,
    mcp_server_id: str,
    issuer: str,
    resource: str | None,
    client_id: str | None,
    scopes: list[str],
    token_type: str,
    expires_at: datetime | None,
    encrypted_payload: bytes,
    status: str = "active",
) -> MCPOAuthTokenRow:
    row = await get_mcp_oauth_token(
        session,
        user_email=user_email,
        mcp_server_id=mcp_server_id,
        issuer=issuer,
        resource=resource,
    )
    if row is None:
        row = MCPOAuthTokenRow(
            token_id=f"mcptok_{uuid.uuid4().hex[:12]}",
            user_email=user_email,
            mcp_server_id=mcp_server_id,
            issuer=issuer,
            resource=resource,
            resource_key=mcp_oauth_resource_key(resource),
            client_id=client_id,
            scopes=scopes,
            token_type=token_type or "Bearer",
            expires_at=expires_at,
            status=status,
            encrypted_payload=encrypted_payload,
        )
        session.add(row)
    else:
        row.client_id = client_id
        row.scopes = scopes
        row.token_type = token_type or "Bearer"
        row.expires_at = expires_at
        row.status = status
        row.encrypted_payload = encrypted_payload
        row.version = int(row.version or 0) + 1
        row.refresh_failure_count = 0
        row.next_refresh_attempt_at = None
        row.last_refresh_error_code = None
        row.last_refresh_error_description = None
        row.last_refresh_error_at = None
        row.updated_at = _utcnow()
    await session.flush()
    return row


async def mark_mcp_oauth_token_status(
    session: AsyncSession,
    *,
    token_id: str,
    status: str,
) -> None:
    row = await session.get(MCPOAuthTokenRow, token_id)
    if row is not None:
        row.status = status
        row.updated_at = _utcnow()
        await session.flush()


async def get_mcp_oauth_transaction(
    session: AsyncSession,
    transaction_id: str,
) -> MCPOAuthTransactionRow | None:
    return await session.get(MCPOAuthTransactionRow, transaction_id)


async def claim_pending_mcp_oauth_transaction(
    session: AsyncSession,
    transaction_id: str,
    *,
    status: str,
    from_status: str = "pending",
) -> bool:
    """Atomically move an OAuth transaction from ``from_status`` to ``status``.

    Returns False when another callback, poll, or newer attempt already moved it.
    """
    result = await session.execute(
        update(MCPOAuthTransactionRow)
        .where(
            MCPOAuthTransactionRow.transaction_id == transaction_id,
            MCPOAuthTransactionRow.status == from_status,
        )
        .values(status=status)
        .execution_options(synchronize_session="fetch")
    )
    return _rowcount(result) == 1


async def fail_unfinished_mcp_oauth_transactions(
    session: AsyncSession,
    *,
    user_email: str,
    mcp_server_id: str,
    error_code: str,
    error_description: str,
) -> list[str]:
    """Fail every unfinished authorization attempt for one user and server.

    Callers that fail old attempts and then insert a new one (or revoke the
    token) in the same transaction are serialized per server, so the most
    recent start always wins. PostgreSQL serializes on the server row with
    ``FOR NO KEY UPDATE``, which does not block the foreign-key check of a
    concurrent first token insert. SQLite ignores row locks; there the
    unconditional UPDATE below takes the database write lock before reading.
    """
    await session.execute(
        select(MCPServerRow.server_id)
        .where(MCPServerRow.server_id == mcp_server_id)
        .with_for_update(key_share=True)
    )
    failed = (
        (
            await session.execute(
                update(MCPOAuthTransactionRow)
                .where(
                    MCPOAuthTransactionRow.user_email == user_email,
                    MCPOAuthTransactionRow.mcp_server_id == mcp_server_id,
                    MCPOAuthTransactionRow.status.in_(("pending", "exchanging")),
                )
                .values(
                    status="failed",
                    terminal_cleanup_required=True,
                    error_code=error_code,
                    error_description=error_description,
                )
                .returning(MCPOAuthTransactionRow.transaction_id)
                .execution_options(synchronize_session="fetch")
            )
        )
        .scalars()
        .all()
    )
    return list(failed)


async def list_pending_mcp_oauth_transactions(
    session: AsyncSession,
    *,
    user_email: str | None = None,
    mcp_server_id: str | None = None,
) -> list[MCPOAuthTransactionRow]:
    stmt = select(MCPOAuthTransactionRow).where(
        MCPOAuthTransactionRow.status == "pending",
        MCPOAuthTransactionRow.expires_at > _utcnow(),
    )
    if user_email is not None:
        stmt = stmt.where(MCPOAuthTransactionRow.user_email == user_email)
    if mcp_server_id is not None:
        stmt = stmt.where(MCPOAuthTransactionRow.mcp_server_id == mcp_server_id)
    result = await session.execute(stmt.order_by(MCPOAuthTransactionRow.created_at.desc()))
    return list(result.scalars().all())


async def list_mcp_oauth_transactions_pending_terminal_cleanup(
    session: AsyncSession,
) -> list[MCPOAuthTransactionRow]:
    stmt = (
        select(MCPOAuthTransactionRow)
        .where(MCPOAuthTransactionRow.status.in_(("completed", "failed")))
        .where(MCPOAuthTransactionRow.terminal_cleanup_required.is_(True))
        .where(
            # Completion is the reconfigure terminal marker; failed attempts
            # complete without ever applying a generation bump.
            sa.or_(
                MCPOAuthTransactionRow.terminal_notification_resolved_at.is_(None),
                MCPOAuthTransactionRow.terminal_reconfigure_completed_at.is_(None),
            )
        )
        .order_by(MCPOAuthTransactionRow.updated_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def create_mcp_oauth_transaction(
    session: AsyncSession,
    *,
    transaction_id: str,
    user_email: str,
    mcp_server_id: str,
    issuer: str,
    authorization_server: str,
    resource: str | None,
    scopes: list[str],
    redirect_uri: str,
    client_id: str,
    code_challenge: str,
    state_hash: str,
    encrypted_payload: bytes,
    expires_at: datetime,
    task_id: str | None = None,
    step_name: str | None = None,
    step_run_id: str | None = None,
    session_id: str | None = None,
    conversation_id: str | None = None,
    notification_id: str | None = None,
) -> MCPOAuthTransactionRow:
    row = MCPOAuthTransactionRow(
        transaction_id=transaction_id,
        user_email=user_email,
        mcp_server_id=mcp_server_id,
        issuer=issuer,
        authorization_server=authorization_server,
        resource=resource,
        resource_key=mcp_oauth_resource_key(resource),
        scopes=scopes,
        redirect_uri=redirect_uri,
        client_id=client_id,
        code_challenge=code_challenge,
        state_hash=state_hash,
        encrypted_payload=encrypted_payload,
        expires_at=expires_at,
        task_id=task_id,
        step_name=step_name,
        step_run_id=step_run_id,
        session_id=session_id,
        conversation_id=conversation_id,
        notification_id=notification_id,
    )
    session.add(row)
    await session.flush()
    return row


async def update_mcp_server(
    session: AsyncSession,
    server_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
    **kwargs: Any,
) -> MCPServerRow | None:
    """Update an MCP server by ID."""
    row = await get_mcp_server(
        session,
        server_id,
        owner_email=owner_email,
        include_shared=include_shared,
    )
    if row is None:
        return None
    if "shared" in kwargs:
        shared = bool(kwargs.pop("shared"))
        row.owner_email = SYSTEM_USER_EMAIL if shared else owner_email or row.owner_email
    for key, value in kwargs.items():
        if hasattr(row, key):
            setattr(row, key, value)
    await session.flush()
    return row


async def delete_mcp_server(
    session: AsyncSession,
    server_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> bool:
    """Delete an MCP server by ID."""
    row = await get_mcp_server(
        session,
        server_id,
        owner_email=owner_email,
        include_shared=include_shared,
    )
    if row is None:
        return False
    stmt = delete(MCPServerRow).where(MCPServerRow.server_id == server_id)
    if owner_email is not None:
        if include_shared:
            stmt = stmt.where(
                sa.or_(
                    MCPServerRow.owner_email == owner_email,
                    MCPServerRow.owner_email == SYSTEM_USER_EMAIL,
                )
            )
        else:
            stmt = stmt.where(MCPServerRow.owner_email == owner_email)
    await session.execute(stmt)
    return True


async def mcp_server_referenced_by_executors(
    session: AsyncSession,
    server_id: str,
    *,
    owner_email: str | None = None,
    include_shared: bool = False,
) -> list[str]:
    """Return executor IDs that reference this MCP server in their config."""
    from cognis.models.tool import MCP_SERVER_IDS_KEY

    executors = await list_executors(
        session,
        owner_email=owner_email,
        include_shared=include_shared,
        defer_observed_tools=True,
    )
    referencing: list[str] = []
    for ex in executors:
        config = ex.config or {}
        ids = config.get(MCP_SERVER_IDS_KEY, [])
        if isinstance(ids, list) and server_id in ids:
            referencing.append(ex.executor_id)
    return referencing


# --- Channel Accounts ---


async def list_channel_accounts(
    session: AsyncSession,
    *,
    enabled_only: bool = False,
    user_email: str | None = None,
) -> list[ChannelAccountRow]:
    """List channel accounts with optional filters."""
    stmt = select(ChannelAccountRow).order_by(ChannelAccountRow.created_at.desc())
    if enabled_only:
        stmt = stmt.where(ChannelAccountRow.enabled.is_(True))
    if user_email:
        stmt = stmt.where(ChannelAccountRow.user_email == user_email)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_channel_account(
    session: AsyncSession,
    account_id: str,
) -> ChannelAccountRow | None:
    """Get a channel account by ID."""
    result = await session.execute(
        select(ChannelAccountRow).where(ChannelAccountRow.account_id == account_id)
    )
    return result.scalar_one_or_none()


async def create_channel_account(
    session: AsyncSession,
    *,
    account_id: str | None = None,
    channel_type: str,
    display_name: str,
    agent_id: str,
    user_email: str,
    config: dict[str, Any] | None = None,
    credential_refs: dict[str, str] | None = None,
    default_conversation_id: str | None = None,
    default_agent_profile_id: str | None = None,
    allow_new_conversations: bool = True,
    preferred_for_task_delivery: bool = False,
    adapter_location: str = "controller",
    executor_id: str | None = None,
    allowed_senders: list[str] | None = None,
    dm_policy: str = "pairing",
    group_policy: str = "pairing",
    webhook_secret: str | None = None,
) -> ChannelAccountRow:
    """Create a new channel account."""
    if preferred_for_task_delivery:
        await session.execute(
            update(ChannelAccountRow)
            .where(ChannelAccountRow.user_email == user_email)
            .where(ChannelAccountRow.agent_id == agent_id)
            .values(preferred_for_task_delivery=False)
        )
    row = ChannelAccountRow(
        account_id=account_id or f"ch_{uuid.uuid4().hex[:12]}",
        channel_type=channel_type,
        display_name=display_name,
        agent_id=agent_id,
        user_email=user_email,
        config=config or {},
        credential_refs=credential_refs or {},
        default_conversation_id=default_conversation_id,
        default_agent_profile_id=default_agent_profile_id,
        allow_new_conversations=allow_new_conversations,
        preferred_for_task_delivery=preferred_for_task_delivery,
        adapter_location=adapter_location,
        executor_id=executor_id,
        allowed_senders=allowed_senders or [],
        dm_policy=dm_policy,
        group_policy=group_policy,
        webhook_secret=webhook_secret,
    )
    session.add(row)
    await session.flush()
    if channel_type == "web":
        from cognis.store.app_channels import ensure_app_channel_preference

        await ensure_app_channel_preference(session, user_email=user_email, agent_id=agent_id)
        await session.refresh(row)
    return row


async def update_channel_account(
    session: AsyncSession,
    account_id: str,
    **kwargs: Any,
) -> ChannelAccountRow | None:
    """Update a channel account."""
    row = await get_channel_account(session, account_id)
    if row is None:
        return None
    if row.channel_type == "web" and set(kwargs) - {"preferred_for_task_delivery"}:
        raise ValueError("The built-in app channel only supports channel preference updates")
    previous_owner = row.user_email
    previous_agent_id = row.agent_id
    next_user_email = str(kwargs.get("user_email") or row.user_email)
    next_agent_id = str(kwargs.get("agent_id") or row.agent_id)
    if kwargs.get("preferred_for_task_delivery", row.preferred_for_task_delivery) is True:
        await session.execute(
            update(ChannelAccountRow)
            .where(ChannelAccountRow.user_email == next_user_email)
            .where(ChannelAccountRow.agent_id == next_agent_id)
            .where(ChannelAccountRow.account_id != account_id)
            .values(preferred_for_task_delivery=False)
        )
    for key, value in kwargs.items():
        if hasattr(row, key):
            setattr(row, key, value)
    await session.flush()
    if row.channel_type == "web":
        from cognis.store.app_channels import ensure_app_channel_preference

        await ensure_app_channel_preference(
            session, user_email=row.user_email, agent_id=row.agent_id
        )
        await session.refresh(row)
    elif (previous_owner, previous_agent_id) != (row.user_email, row.agent_id):
        from cognis.store.app_channels import ensure_app_channel_preference

        await ensure_app_channel_preference(
            session, user_email=previous_owner, agent_id=previous_agent_id
        )
    return row


async def get_preferred_channel_account_for_agent(
    session: AsyncSession,
    *,
    user_email: str,
    agent_id: str,
) -> ChannelAccountRow | None:
    """Return the agent's preferred enabled messaging channel."""

    result = await session.execute(
        select(ChannelAccountRow)
        .where(ChannelAccountRow.user_email == user_email)
        .where(ChannelAccountRow.agent_id == agent_id)
        .where(ChannelAccountRow.enabled.is_(True))
        .where(ChannelAccountRow.preferred_for_task_delivery.is_(True))
        .order_by(ChannelAccountRow.updated_at.desc(), ChannelAccountRow.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_latest_active_conversation_for_channel_account(
    session: AsyncSession,
    *,
    user_email: str,
    agent_id: str,
    account_id: str,
    prefer_unthreaded: bool = False,
) -> Conversation | None:
    """Return the latest active conversation bound to a channel account."""

    latest_activity = case(
        (Conversation.last_message_at.is_(None), Conversation.updated_at),
        (Conversation.updated_at > Conversation.last_message_at, Conversation.updated_at),
        else_=Conversation.last_message_at,
    )
    result = await session.execute(
        select(Conversation)
        .where(Conversation.user_email == user_email)
        .where(Conversation.agent_id == agent_id)
        .where(Conversation.status == "active")
        .where(Conversation.context_type.notin_(["web", "api"]))
        .order_by(latest_activity.desc(), Conversation.updated_at.desc())
    )
    fallback: Conversation | None = None
    for conversation in result.scalars().all():
        platform_data = conversation.context_data or {}
        if platform_data.get("kind") == "project_task_results":
            continue
        matched = False
        if str(platform_data.get("account_id") or "") == account_id:
            matched = True
        else:
            context_ref = conversation.context_ref or ""
            parts = context_ref.split(":", 3)
            matched = len(parts) >= 3 and parts[1] == account_id
        if not matched:
            continue
        if not prefer_unthreaded:
            return conversation
        if fallback is None:
            fallback = conversation
        if "thread_id" in platform_data:
            thread_id = platform_data.get("thread_id")
        else:
            context_ref = conversation.context_ref or ""
            parts = context_ref.split(":", 3)
            thread_id = parts[3] if len(parts) >= 4 else None
        if not thread_id:
            return conversation
    return fallback


async def delete_channel_account(
    session: AsyncSession,
    account_id: str,
) -> bool:
    """Delete a channel account."""
    row = await get_channel_account(session, account_id)
    if row is None:
        return False
    if row.channel_type == "web":
        raise ValueError("The built-in app channel cannot be deleted")
    await session.delete(row)
    await session.flush()
    from cognis.store.app_channels import ensure_app_channel_preference

    await ensure_app_channel_preference(session, user_email=row.user_email, agent_id=row.agent_id)
    return True


async def get_latest_active_conversation_for_context(
    session: AsyncSession,
    *,
    user_email: str,
    agent_id: str,
    context_ref: str,
) -> Conversation | None:
    """Find the latest active conversation matching a context ref."""
    result = await session.execute(
        select(Conversation)
        .where(
            Conversation.user_email == user_email,
            Conversation.agent_id == agent_id,
            Conversation.context_ref == context_ref,
            Conversation.status == "active",
        )
        .order_by(Conversation.updated_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


# --- Channel Contacts ---


async def get_channel_contact(
    session: AsyncSession,
    channel_type: str,
    sender_id: str,
) -> ChannelContact | None:
    """Look up a channel contact by platform identity."""
    result = await session.execute(
        select(ChannelContact).where(
            ChannelContact.channel_type == channel_type,
            ChannelContact.sender_id == sender_id,
        )
    )
    return result.scalar_one_or_none()


async def create_channel_contact(
    session: AsyncSession,
    *,
    channel_type: str,
    sender_id: str,
    user_email: str,
    display_name: str | None = None,
    verified: bool = False,
) -> ChannelContact:
    """Create a new channel contact mapping."""
    row = ChannelContact(
        contact_id=f"cc_{uuid.uuid4().hex[:12]}",
        channel_type=channel_type,
        sender_id=sender_id,
        user_email=user_email,
        display_name=display_name,
        verified=verified,
    )
    session.add(row)
    await session.flush()
    return row


async def list_channel_contacts(
    session: AsyncSession,
    user_email: str | None = None,
) -> list[ChannelContact]:
    """List channel contacts."""
    stmt = select(ChannelContact).order_by(ChannelContact.created_at.desc())
    if user_email:
        stmt = stmt.where(ChannelContact.user_email == user_email)
    result = await session.execute(stmt)
    return list(result.scalars().all())


# --- Channel observed targets ---


async def get_channel_recipient_intent(
    session: AsyncSession, intent_id: str
) -> ChannelRecipientIntentRow | None:
    return await session.get(ChannelRecipientIntentRow, intent_id)


async def claim_channel_recipient_intent(
    session: AsyncSession,
    *,
    intent_id: str,
    lease_token: str,
    lease_expires_at: datetime,
    side_effect_certainty: str,
) -> ChannelRecipientIntentRow | None:
    """Claim one recipient resolution attempt with an expiring lease."""

    now = _utcnow()
    result = await session.execute(
        update(ChannelRecipientIntentRow)
        .where(
            ChannelRecipientIntentRow.intent_id == intent_id,
            or_(
                ChannelRecipientIntentRow.resolution_state == "pending",
                and_(
                    ChannelRecipientIntentRow.resolution_state == "resolving",
                    ChannelRecipientIntentRow.resolution_lease_expires_at <= now,
                ),
            ),
        )
        .values(
            resolution_state="resolving",
            resolution_lease_token=lease_token,
            resolution_lease_expires_at=lease_expires_at,
            attempt_count=ChannelRecipientIntentRow.attempt_count + 1,
            side_effect_certainty=side_effect_certainty,
            updated_at=now,
        )
    )
    if not getattr(result, "rowcount", 0):
        return None
    return await get_channel_recipient_intent(session, intent_id)


async def promote_channel_recipient_target_on_receipt(
    session: AsyncSession,
    *,
    delivery_id: str,
) -> ChannelObservedTargetRow | None:
    """Promote a resolved recipient only after its first durable receipt."""

    delivery = await session.get(ChannelDeliveryOutboxRow, delivery_id)
    if (
        delivery is None
        or delivery.source_type != "channel_recipient"
        or int(delivery.completed_chunk_count or 0) < 1
    ):
        return None
    intent = await session.get(ChannelRecipientIntentRow, delivery.source_id)
    if intent is None or intent.resolved_route_json is None:
        return None
    route = intent.resolved_route_json
    direct_participant_address_kinds = {
        "signal_e164",
        "signal_uuid",
        "whatsapp_e164",
        "discord_user_id",
        "slack_user_id",
        "matrix_user_id",
        "irc_nick",
        "google_workspace_user",
        "imessage_handle",
    }
    sender_id = (
        intent.normalized_address
        if str(route.get("chat_kind") or "direct") == "direct"
        and intent.address_kind in direct_participant_address_kinds
        else None
    )
    target = await upsert_channel_observed_target(
        session,
        user_email=delivery.user_email,
        account_id=delivery.account_id,
        channel_type=delivery.channel_type,
        chat_id=delivery.chat_id,
        thread_id=delivery.thread_id,
        sender_id=sender_id,
        chat_kind=str(route.get("chat_kind") or "direct"),
        display_name=(
            route.get("display_name") if isinstance(route.get("display_name"), str) else None
        ),
    )
    intent.resolution_state = "promoted"
    return target


async def upsert_channel_observed_target(
    session: AsyncSession,
    *,
    user_email: str,
    account_id: str,
    channel_type: str,
    chat_id: str,
    thread_id: str | None = None,
    sender_id: str | None = None,
    chat_kind: str,
    display_name: str | None,
) -> ChannelObservedTargetRow:
    """Record a target after inbound observation or acknowledged outbound contact."""

    result = await session.execute(
        select(ChannelObservedTargetRow)
        .where(
            ChannelObservedTargetRow.account_id == account_id,
            ChannelObservedTargetRow.chat_id == chat_id,
        )
        .with_for_update()
    )
    row = result.scalar_one_or_none()
    now = _utcnow()
    if row is None:
        stable = hashlib.sha256(f"{account_id}:{chat_id}".encode()).hexdigest()[:24]
        row = ChannelObservedTargetRow(
            target_id=f"cht_{stable}",
            user_email=user_email,
            account_id=account_id,
            channel_type=channel_type,
            chat_id=chat_id,
            thread_id=thread_id,
            sender_id=sender_id,
            chat_kind=chat_kind,
            display_name=display_name,
            last_observed_at=now,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            row = (
                await session.execute(
                    select(ChannelObservedTargetRow).where(
                        ChannelObservedTargetRow.account_id == account_id,
                        ChannelObservedTargetRow.chat_id == chat_id,
                    )
                )
            ).scalar_one()
            row.user_email = user_email
            row.channel_type = channel_type
            row.chat_kind = chat_kind
            row.thread_id = thread_id or row.thread_id
            row.sender_id = sender_id or row.sender_id
            row.display_name = display_name or row.display_name
            row.last_observed_at = now
            row.updated_at = now
    else:
        row.user_email = user_email
        row.channel_type = channel_type
        row.chat_kind = chat_kind
        row.thread_id = thread_id or row.thread_id
        row.sender_id = sender_id or row.sender_id
        row.display_name = display_name or row.display_name
        row.last_observed_at = now
        row.updated_at = now
    await session.flush()
    return row


async def list_channel_observed_targets(
    session: AsyncSession,
    *,
    user_email: str,
    account_ids: list[str],
) -> list[ChannelObservedTargetRow]:
    if not account_ids:
        return []
    result = await session.execute(
        select(ChannelObservedTargetRow)
        .where(
            ChannelObservedTargetRow.user_email == user_email,
            ChannelObservedTargetRow.account_id.in_(account_ids),
        )
        .order_by(ChannelObservedTargetRow.last_observed_at.desc())
    )
    return list(result.scalars().all())


async def get_channel_observed_target(
    session: AsyncSession,
    *,
    user_email: str,
    account_id: str,
    chat_id: str,
) -> ChannelObservedTargetRow | None:
    result = await session.execute(
        select(ChannelObservedTargetRow).where(
            ChannelObservedTargetRow.user_email == user_email,
            ChannelObservedTargetRow.account_id == account_id,
            ChannelObservedTargetRow.chat_id == chat_id,
        )
    )
    return result.scalar_one_or_none()


# --- Channel Pairing Requests ---


async def get_pending_pairing_request_for_sender(
    session: AsyncSession,
    *,
    account_id: str,
    channel_type: str,
    sender_id: str,
    now: datetime | None = None,
) -> ChannelPairingRequest | None:
    """Return the active pending pairing request for a sender, if any."""
    current_time = now or _utcnow()
    result = await session.execute(
        select(ChannelPairingRequest)
        .where(
            ChannelPairingRequest.account_id == account_id,
            ChannelPairingRequest.channel_type == channel_type,
            ChannelPairingRequest.sender_id == sender_id,
            ChannelPairingRequest.status == "pending",
            ChannelPairingRequest.expires_at > current_time,
        )
        .order_by(ChannelPairingRequest.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def count_recent_pairing_requests(
    session: AsyncSession,
    *,
    account_id: str,
    channel_type: str,
    sender_id: str,
    since: datetime,
) -> int:
    """Count recent pairing requests for rate limiting."""
    result = await session.execute(
        select(sa.func.count(ChannelPairingRequest.request_id)).where(
            ChannelPairingRequest.account_id == account_id,
            ChannelPairingRequest.channel_type == channel_type,
            ChannelPairingRequest.sender_id == sender_id,
            ChannelPairingRequest.created_at >= since,
        )
    )
    return int(result.scalar() or 0)


async def create_pairing_request(
    session: AsyncSession,
    *,
    owner_email: str,
    account_id: str,
    channel_type: str,
    sender_id: str,
    sender_name: str | None,
    chat_id: str,
    chat_name: str | None,
    code: str,
    expires_at: datetime,
) -> ChannelPairingRequest:
    """Create a new pairing challenge."""
    row = ChannelPairingRequest(
        request_id=f"cpr_{uuid.uuid4().hex[:12]}",
        owner_email=owner_email,
        account_id=account_id,
        channel_type=channel_type,
        sender_id=sender_id,
        sender_name=sender_name,
        chat_id=chat_id,
        chat_name=chat_name,
        code=code,
        status="pending",
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    return row


async def list_pairing_requests(
    session: AsyncSession,
    *,
    owner_email: str,
    statuses: list[str] | None = None,
) -> list[ChannelPairingRequest]:
    """List pairing requests for a Cognis user."""
    stmt = select(ChannelPairingRequest).where(ChannelPairingRequest.owner_email == owner_email)
    if statuses:
        stmt = stmt.where(ChannelPairingRequest.status.in_(statuses))
    stmt = stmt.order_by(ChannelPairingRequest.created_at.desc())
    result = await session.execute(stmt)
    return list(result.scalars().all())


# --- Artifacts ---


async def create_artifact_record(
    session: AsyncSession,
    *,
    artifact_id: str,
    namespace: str,
    object_id: str,
    filename: str,
    owner_email: str | None,
    purpose: str,
    kind: str,
    mime_type: str,
    size_bytes: int,
    stored_bytes: int | None = None,
    status: str = "temporary",
    expires_at: datetime | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    message_role: str | None = None,
    content_hash: str | None = None,
    source_tool_call_id: str | None = None,
    source_anchor: str | None = None,
    anchor_manifest: dict[str, Any] | None = None,
    owner_agent_id: str | None | _UnsetValue = _UNSET,
    author_email: str | None = None,
    author_agent_id: str | None = None,
    lineage_id: str | None = None,
    revision: int = 1,
    supersedes_artifact_id: str | None = None,
    project_id: str | None = None,
) -> ArtifactRecordRow:
    """Create artifact metadata; infer the owning agent only when it is omitted."""

    infer_owner = isinstance(owner_agent_id, _UnsetValue)
    if isinstance(owner_agent_id, _UnsetValue):
        owner_agent_id = None
        if session_id is not None:
            creator_session = await session.get(Session, session_id)
            if creator_session is not None and creator_session.user_email == owner_email:
                owner_agent_id = creator_session.agent_id
        if owner_agent_id is None and conversation_id is not None:
            creator = await get_conversation(session, conversation_id)
            if creator is not None and creator.user_email == owner_email:
                owner_agent_id = creator.agent_id
    row = ArtifactRecordRow(
        artifact_id=artifact_id,
        namespace=namespace,
        object_id=object_id,
        filename=filename,
        owner_email=owner_email,
        owner_agent_id=owner_agent_id,
        author_email=author_email or owner_email,
        author_agent_id=author_agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
        message_role=message_role,
        purpose=purpose,
        kind=kind,
        mime_type=mime_type,
        size_bytes=size_bytes,
        stored_bytes=stored_bytes,
        status=status,
        expires_at=expires_at,
        content_hash=content_hash,
        source_tool_call_id=source_tool_call_id,
        source_anchor=source_anchor,
        anchor_manifest=anchor_manifest,
        lineage_id=lineage_id or artifact_id,
        revision=revision,
        supersedes_artifact_id=supersedes_artifact_id,
        project_id=project_id,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        if supersedes_artifact_id is not None and "supersedes_artifact_id" in (
            str(getattr(exc, "orig", "")) + str(exc)
        ):
            # The transaction owner rolls back and reports the committed head
            # with complete_artifact_revision_conflict().
            raise ArtifactRevisionError(
                "supersedes_not_latest",
                "Another revision superseded this artifact concurrently. "
                "Supersede the latest revision instead.",
                lineage_id=row.lineage_id,
            ) from exc
        raise
    from cognis.core.artifact_entitlements import (
        initialize_content_owner,
        register_content_entitlements,
    )

    if supersedes_artifact_id is None and (
        infer_owner or (owner_agent_id is not None and owner_agent_id.startswith("system:"))
    ):
        await session.run_sync(initialize_content_owner, row)
    await session.run_sync(register_content_entitlements, row)
    return row


async def get_artifact_lineage_head(
    session: AsyncSession, lineage_id: str
) -> ArtifactRecordRow | None:
    """Return the live revision with the highest revision number in a lineage."""

    return cast(
        ArtifactRecordRow | None,
        await session.scalar(
            select(ArtifactRecordRow)
            .where(artifact_in_lineage(lineage_id), artifact_live_clause())
            .order_by(ArtifactRecordRow.revision.desc(), ArtifactRecordRow.created_at.desc())
            .limit(1)
        ),
    )


async def list_artifact_lineage(
    session: AsyncSession, lineage_id: str, *, access_predicate: Any = None
) -> list[ArtifactRecordRow]:
    """List live revisions of an artifact lineage, newest first."""

    stmt = select(ArtifactRecordRow).where(artifact_in_lineage(lineage_id), artifact_live_clause())
    if access_predicate is not None:
        stmt = stmt.where(access_predicate)
    result = await session.scalars(
        stmt.order_by(ArtifactRecordRow.revision.desc(), ArtifactRecordRow.created_at.desc())
    )
    return list(result.all())


@dataclass(frozen=True, slots=True)
class ArtifactLineageSummary:
    """Live-revision facts for one artifact lineage."""

    lineage_id: str
    latest_artifact_id: str
    latest_revision: int
    revision_count: int


async def get_artifact_lineage_summary(
    session: AsyncSession, row: ArtifactRecordRow
) -> ArtifactLineageSummary:
    """Summarize the live revisions of the lineage that contains ``row``."""

    lineage_id = row.lineage_id or row.artifact_id
    count = await session.scalar(
        select(func.count()).where(
            ArtifactRecordRow.lineage_id == lineage_id, artifact_live_clause()
        )
    )
    head = await get_artifact_lineage_head(session, lineage_id) if count else None
    if head is None:
        return ArtifactLineageSummary(lineage_id, row.artifact_id, int(row.revision or 1), 1)
    return ArtifactLineageSummary(
        lineage_id, head.artifact_id, int(head.revision or 1), int(count or 1)
    )


@dataclass(frozen=True, slots=True)
class NewArtifactLineage:
    """Lineage fields for the next revision of an artifact."""

    lineage_id: str
    revision: int
    supersedes_artifact_id: str
    project_id: str | None


async def lock_artifact_revision_target(
    session: AsyncSession, supersedes_artifact_id: str
) -> NewArtifactLineage:
    """Lock a revision target and require it to be the live head of its lineage.

    The row lock serializes revision writers on PostgreSQL; the partial unique
    index ``uq_artifacts_live_supersedes`` is the backstop. Callers own access
    authorization for the target.
    """

    from cognis.store.document_locks import lock_document_lineages

    root = await session.scalar(
        select(sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id)).where(
            ArtifactRecordRow.artifact_id == supersedes_artifact_id
        )
    )
    await lock_document_lineages(session, ArtifactRecordRow, [root] if root else [])
    target = await session.scalar(
        select(ArtifactRecordRow)
        .where(ArtifactRecordRow.artifact_id == supersedes_artifact_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target is None:
        raise ArtifactRevisionError(
            "supersedes_not_found",
            "The artifact to supersede was not found or is not accessible.",
        )
    lineage_id = target.lineage_id or target.artifact_id
    head = await get_artifact_lineage_head(session, lineage_id)
    if not artifact_row_is_live(target):
        raise ArtifactRevisionError(
            "supersedes_not_active",
            "The artifact to supersede was deleted. Supersede the latest revision instead.",
            latest_artifact_id=head.artifact_id if head is not None else None,
            latest_revision=head.revision if head is not None else None,
        )
    successor = await session.scalar(
        select(ArtifactRecordRow.artifact_id)
        .where(
            ArtifactRecordRow.supersedes_artifact_id == target.artifact_id,
            artifact_live_clause(),
        )
        .limit(1)
    )
    # A deleted intermediate revision must not reopen an older revision: the
    # target has to be the live head itself.
    if successor is not None or (head is not None and head.artifact_id != target.artifact_id):
        raise ArtifactRevisionError(
            "supersedes_not_latest",
            "Document lineage changed. Re-read the current head before writing.",
            latest_artifact_id=head.artifact_id if head is not None else None,
            latest_revision=head.revision if head is not None else None,
        )
    return NewArtifactLineage(
        lineage_id=lineage_id,
        revision=int(target.revision or 1) + 1,
        supersedes_artifact_id=target.artifact_id,
        project_id=target.project_id,
    )


async def complete_artifact_revision_conflict(
    session: AsyncSession, error: ArtifactRevisionError
) -> ArtifactRevisionError:
    """Roll back a lost revision race and attach the committed lineage head."""

    if error.latest_deliverable_id is not None or error.lineage_id is None:
        return error
    await session.rollback()
    head = await get_artifact_lineage_head(session, error.lineage_id)
    if head is not None:
        error.latest_deliverable_id = head.artifact_id
        error.latest_revision = head.revision
    return error


async def get_artifact_record(session: AsyncSession, artifact_id: str) -> ArtifactRecordRow | None:
    result = await session.execute(
        select(ArtifactRecordRow).where(ArtifactRecordRow.artifact_id == artifact_id)
    )
    return result.scalar_one_or_none()


async def get_artifact_records(
    session: AsyncSession,
    artifact_ids: list[str],
) -> list[ArtifactRecordRow]:
    if not artifact_ids:
        return []
    result = await session.execute(
        select(ArtifactRecordRow).where(ArtifactRecordRow.artifact_id.in_(artifact_ids))
    )
    return list(result.scalars().all())


def _artifact_discovery_stmt(
    *,
    owner_email: str,
    kind: str | None = None,
    purpose: str | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    project_ids: Sequence[str] = (),
    project_id: str | None = None,
) -> sa.Select[tuple[ArtifactRecordRow]]:
    # Own records, plus documents of projects the caller may access. The
    # caller's access predicate still decides each row.
    scope = ArtifactRecordRow.owner_email == owner_email
    if project_ids:
        scope = sa.or_(scope, ArtifactRecordRow.project_id.in_(list(project_ids)))
    stmt = select(ArtifactRecordRow).where(
        scope,
        artifact_live_clause(),
        sa.or_(ArtifactRecordRow.expires_at.is_(None), ArtifactRecordRow.expires_at > _utcnow()),
        # Discovery shows only the latest revision of a lineage; older
        # revisions stay readable by exact art_/dlv_ reference. A deliverable's
        # mirror artifact is listed only while that deliverable is the live head.
        ~sa.exists().where(
            DeliverableRow.deliverable_id == ArtifactRecordRow.artifact_id,
            sa.or_(~deliverable_live_clause(), deliverable_has_newer_live_revision()),
        ),
        ~artifact_has_newer_live_revision(),
    )
    if project_id is not None:
        stmt = stmt.where(ArtifactRecordRow.project_id == project_id)
    if kind is not None:
        stmt = stmt.where(ArtifactRecordRow.kind == kind)
    if purpose is not None:
        stmt = stmt.where(ArtifactRecordRow.purpose == purpose)
    if conversation_id is not None:
        stmt = stmt.where(ArtifactRecordRow.conversation_id == conversation_id)
    if session_id is not None:
        stmt = stmt.where(ArtifactRecordRow.session_id == session_id)
    if created_after is not None:
        stmt = stmt.where(ArtifactRecordRow.created_at >= created_after)
    if created_before is not None:
        stmt = stmt.where(ArtifactRecordRow.created_at <= created_before)
    return stmt


async def list_recent_artifact_records(
    session: AsyncSession,
    *,
    owner_email: str,
    limit: int = 10,
    kind: str | None = None,
    purpose: str | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    access_predicate: Any = None,
    project_ids: Sequence[str] = (),
    project_id: str | None = None,
) -> list[ArtifactRecordRow]:
    result = await session.execute(
        _artifact_discovery_stmt(
            owner_email=owner_email,
            kind=kind,
            purpose=purpose,
            conversation_id=conversation_id,
            session_id=session_id,
            project_ids=project_ids,
            project_id=project_id,
        )
        .where(access_predicate if access_predicate is not None else sa.true())
        .order_by(ArtifactRecordRow.created_at.desc(), ArtifactRecordRow.artifact_id.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def search_artifact_records(
    session: AsyncSession,
    *,
    owner_email: str,
    query: str | None = None,
    limit: int = 10,
    kind: str | None = None,
    purpose: str | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    access_predicate: Any = None,
    project_ids: Sequence[str] = (),
    project_id: str | None = None,
) -> list[ArtifactRecordRow]:
    stmt = _artifact_discovery_stmt(
        owner_email=owner_email,
        kind=kind,
        purpose=purpose,
        conversation_id=conversation_id,
        session_id=session_id,
        project_ids=project_ids,
        project_id=project_id,
        created_after=created_after,
        created_before=created_before,
    )
    normalized_query = " ".join((query or "").strip().lower().split())
    if access_predicate is not None:
        stmt = stmt.where(access_predicate)
    if normalized_query:
        for token in normalized_query.split():
            pattern = f"%{token}%"
            stmt = stmt.where(
                sa.or_(
                    sa.func.lower(ArtifactRecordRow.filename).like(pattern),
                    sa.func.lower(ArtifactRecordRow.artifact_id).like(pattern),
                    sa.func.lower(ArtifactRecordRow.purpose).like(pattern),
                )
            )
    result = await session.execute(
        stmt.order_by(
            ArtifactRecordRow.created_at.desc(), ArtifactRecordRow.artifact_id.desc()
        ).limit(limit)
    )
    return list(result.scalars().all())


async def discover_task_deliverables(
    session: AsyncSession,
    *,
    owner_email: str,
    access_predicate: Any,
    project_ids: Sequence[str] = (),
    project_id: str | None = None,
    query: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    limit: int = 10,
) -> list[DeliverableRow]:
    """Discover the latest revision of readable task deliverables.

    Conversation deliverables are discovered through their artifact records.
    """

    scope = DeliverableRow.owner_email == owner_email
    if project_ids:
        scope = sa.or_(scope, DeliverableRow.project_id.in_(list(project_ids)))
    stmt = select(DeliverableRow).where(
        scope,
        access_predicate,
        DeliverableRow.step_run_id.is_not(None),
        deliverable_live_clause(),
        ~deliverable_has_newer_live_revision(),
    )
    if project_id is not None:
        stmt = stmt.where(DeliverableRow.project_id == project_id)
    if created_after is not None:
        stmt = stmt.where(DeliverableRow.created_at >= created_after)
    if created_before is not None:
        stmt = stmt.where(DeliverableRow.created_at <= created_before)
    for token in " ".join((query or "").strip().lower().split()).split():
        pattern = f"%{token}%"
        stmt = stmt.where(
            sa.or_(
                sa.func.lower(sa.func.coalesce(DeliverableRow.title, "")).like(pattern),
                sa.func.lower(DeliverableRow.deliverable_id).like(pattern),
            )
        )
    result = await session.scalars(
        stmt.order_by(DeliverableRow.created_at.desc(), DeliverableRow.deliverable_id.desc()).limit(
            limit
        )
    )
    return list(result.all())


async def find_tool_artifact_record(
    session: AsyncSession,
    *,
    owner_email: str,
    conversation_id: str,
    source_tool_call_id: str,
    source_anchor: str,
) -> ArtifactRecordRow | None:
    # Tool artifact refs are lazy aliases to saved tool output anchors. We avoid
    # one DB row per discovered candidate; only first access creates a regular
    # artifact. Existing artifact columns carry the stable source identity:
    # purpose=tool_artifact with explicit source identity. content_hash is
    # reserved for byte integrity. Call IDs are not unique across
    # conversations, so an artifact is reused only in the conversation that
    # materialized it.
    stmt = (
        select(ArtifactRecordRow)
        .where(
            ArtifactRecordRow.owner_email == owner_email,
            ArtifactRecordRow.conversation_id == conversation_id,
            artifact_live_clause(),
            ArtifactRecordRow.purpose == "tool_artifact",
            ArtifactRecordRow.source_tool_call_id == source_tool_call_id,
            ArtifactRecordRow.source_anchor == source_anchor,
            sa.or_(
                ArtifactRecordRow.expires_at.is_(None), ArtifactRecordRow.expires_at > _utcnow()
            ),
        )
        .order_by(ArtifactRecordRow.created_at.desc(), ArtifactRecordRow.artifact_id.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


_TOOL_OUTPUT_LINEAGE_DEPTH = 16


async def _tool_output_lineage(
    session: AsyncSession, conversation_id: str
) -> tuple[str, list[str]] | None:
    """Owner and conversations whose tool outputs a conversation may read.

    A conversation reads its own outputs and those of the conversations it was
    forked from (directly or from one of their sessions), as long as they have
    the same owner. Delegated children and rotated sessions share their
    parent's conversation, so they need no walk.
    """

    current = await session.get(Conversation, conversation_id)
    if current is None:
        return None
    owner = current.user_email
    lineage = [current.conversation_id]
    for _ in range(_TOOL_OUTPUT_LINEAGE_DEPTH):
        source_id = current.fork_source_conversation_id
        if source_id is None and current.fork_source_session_id is not None:
            source_session = await session.get(Session, current.fork_source_session_id)
            source_id = source_session.conversation_id if source_session is not None else None
        if source_id is None or source_id in lineage:
            break
        source = await session.get(Conversation, source_id)
        if source is None or source.user_email != owner:
            break
        lineage.append(source.conversation_id)
        current = source
    return owner, lineage


async def find_saved_tool_output(
    session: AsyncSession, *, source_tool_call_id: str, conversation_id: str
) -> ArtifactRecordRow | None:
    """Find the newest full output a conversation may read for a tool call.

    Providers can reuse call IDs, so the lookup is limited to outputs its owner
    saved in the conversation's lineage (see ``_tool_output_lineage``); the
    caller passes a conversation it has already authorized.

    The row is returned even when it expired or was tombstoned, so the caller
    can tell a removed output from one never saved; an older save of the same
    call must not stand in for it.
    """

    scope = await _tool_output_lineage(session, conversation_id)
    if scope is None:
        return None
    owner_email, conversation_ids = scope
    stmt = (
        select(ArtifactRecordRow)
        .where(
            ArtifactRecordRow.source_tool_call_id == source_tool_call_id,
            ArtifactRecordRow.purpose == "tool_output",
            ArtifactRecordRow.owner_email == owner_email,
            ArtifactRecordRow.conversation_id.in_(conversation_ids),
        )
        .order_by(ArtifactRecordRow.created_at.desc(), ArtifactRecordRow.artifact_id.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def mark_artifacts_attached(
    session: AsyncSession,
    artifact_ids: list[str],
    *,
    owner_email: str | None = None,
    conversation_id: str,
    session_id: str | None = None,
    message_role: str = "user",
) -> int:
    if not artifact_ids:
        return 0
    creator = await get_conversation(session, conversation_id)
    if creator is None or (owner_email is not None and creator.user_email != owner_email):
        return 0
    from cognis.store.models import ArtifactGrantRow

    # Derived recording content is attached only through its recording (D21).
    rows = await get_artifact_records(session, artifact_ids)
    artifact_ids = [r.artifact_id for r in rows if r.purpose not in RECORDING_CHILD_PURPOSES]
    if not artifact_ids:
        return 0
    rows = [r for r in rows if r.artifact_id in artifact_ids]
    # Reusing content must not move its ownership or erase its original provenance.
    for row in rows:
        if row.owner_email != creator.user_email or not artifact_row_is_live(row):
            continue
        if row.owner_agent_id is None and row.status == "temporary":
            row.owner_agent_id = creator.agent_id
            row.conversation_id = conversation_id
            row.session_id = session_id
        elif row.owner_agent_id != creator.agent_id and message_role == "user":
            key = dict(
                owner_email=creator.user_email,
                content_ref=row.artifact_id,
                agent_id=creator.agent_id,
                source="input",
            )
            if await session.get(ArtifactGrantRow, key) is None:
                session.add(ArtifactGrantRow(**key))
    stmt = update(ArtifactRecordRow).where(
        ArtifactRecordRow.artifact_id.in_(artifact_ids),
        artifact_live_clause(),
    )
    if owner_email is not None:
        stmt = stmt.where(ArtifactRecordRow.owner_email == owner_email)
    attached = list(
        (
            await session.execute(
                stmt.values(
                    status="attached",
                    message_role=message_role,
                    expires_at=None,
                ).returning(ArtifactRecordRow.artifact_id)
            )
        ).scalars()
    )
    if message_role == "user":
        # Recorded under the row lock just taken: a Trash of the file waits for this
        # message and then finds the chat using it, whichever chat the file came from.
        await record_chat_attachments(session, conversation_id, attached)
    return len(attached)


async def record_chat_attachments(
    session: AsyncSession, conversation_id: str, artifact_ids: Iterable[str]
) -> int:
    """Record that a chat shows these files in its history; returns the new rows.

    The one writer of ``chat_attachments``. The file rows are share-locked until
    the caller commits (the writer transaction on SQLite), so a Trash of a file
    (which locks it FOR UPDATE) either commits first or waits and then finds this
    use. A file already in Trash is recorded too: restoring it keeps it in use, and
    purging waits while a chat shows it. Files that no longer exist and chats that
    were deleted are skipped; recorded pairs stay as they are.
    """
    from cognis.store.document_locks import lock_content_rows

    ids = sorted(set(artifact_ids))
    if not ids:
        return 0
    live = await session.scalar(
        select(Conversation.conversation_id)
        .where(Conversation.conversation_id == conversation_id, Conversation.status != "deleted")
        .with_for_update(read=True, key_share=True)
    )
    if live is None:
        return 0
    await lock_content_rows(session, ArtifactRecordRow, ids, shared=True)
    existing = list(
        await session.scalars(
            select(ArtifactRecordRow.artifact_id)
            .where(ArtifactRecordRow.artifact_id.in_(ids))
            .order_by(ArtifactRecordRow.artifact_id)
        )
    )
    recorded = 0
    for artifact_id in existing:
        recorded += await insert_row_if_absent(
            session,
            cast(sa.Table, ChatAttachmentRow.__table__),
            {
                "conversation_id": conversation_id,
                "artifact_id": artifact_id,
                "created_at": _utcnow(),
            },
            index_elements=["conversation_id", "artifact_id"],
        )
    return recorded


async def list_expired_temporary_artifacts(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 200,
) -> list[ArtifactRecordRow]:
    result = await session.execute(
        select(ArtifactRecordRow)
        .where(
            ArtifactRecordRow.status == "temporary",
            ArtifactRecordRow.expires_at.is_not(None),
            ArtifactRecordRow.expires_at <= now,
        )
        .order_by(ArtifactRecordRow.expires_at.asc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def claim_artifact_cleanup(
    session: AsyncSession, row: ArtifactRecordRow, *, now: datetime
) -> bool:
    """Tombstone an expired temporary artifact before external deletion.

    Attachment and cleanup compete in this conditional update. The committed
    tombstone is irreversible; storage failure leaves it for a later pass.
    Attached artifacts are never swept: they outlive their owner row and
    conversation and are deleted only explicitly.
    """
    if row.status != "temporary":
        return False
    eligible = sa.and_(
        ArtifactRecordRow.status == "temporary",
        ArtifactRecordRow.expires_at <= now,
    )
    result = await session.execute(
        update(ArtifactRecordRow)
        .where(ArtifactRecordRow.artifact_id == row.artifact_id, eligible)
        .values(status="deleted", deleted_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(result) == 1


async def mark_artifact_deleted(session: AsyncSession, artifact_id: str) -> bool:
    result = await session.execute(
        update(ArtifactRecordRow)
        .where(ArtifactRecordRow.artifact_id == artifact_id)
        .values(status="deleted", deleted_at=_utcnow(), updated_at=_utcnow())
    )
    if _rowcount(result) != 1:
        return False
    await mark_knowledgebase_artifact_removed(session, artifact_id=artifact_id)
    await session.flush()
    return True


async def delete_artifact_record(session: AsyncSession, artifact_id: str) -> bool:
    result = await session.execute(
        update(ArtifactRecordRow)
        .where(ArtifactRecordRow.artifact_id == artifact_id)
        .values(status="deleted", deleted_at=_utcnow(), updated_at=_utcnow())
    )
    if _rowcount(result) != 1:
        return False
    await mark_knowledgebase_artifact_removed(session, artifact_id=artifact_id)
    row = await get_artifact_record(session, artifact_id)
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    return True


# --- Knowledgebases ---


def _kb_id() -> str:
    return f"kb_{uuid.uuid4().hex[:16]}"


def _kb_artifact_id() -> str:
    return f"kba_{uuid.uuid4().hex[:16]}"


def _kb_job_id() -> str:
    return f"kbj_{uuid.uuid4().hex[:16]}"


async def _cancel_knowledgebase_jobs(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    kb_artifact_id: str | None = None,
) -> None:
    predicate = (
        KnowledgebaseIndexJobRow.knowledgebase_id == knowledgebase_id
    ) & KnowledgebaseIndexJobRow.status.in_(["queued", "running"])
    predicate &= KnowledgebaseIndexJobRow.job_type != "delete_stale_vectors"
    if kb_artifact_id is not None:
        predicate &= KnowledgebaseIndexJobRow.kb_artifact_id == kb_artifact_id
    rows = list(
        (await session.execute(select(KnowledgebaseIndexJobRow).where(predicate))).scalars().all()
    )
    now = _utcnow()
    for job in rows:
        job.status = "cancelled"
        job.error = "superseded_by_lifecycle_change"
        job.completed_at = now
        job.updated_at = now


async def _lock_active_knowledgebase(session: AsyncSession, *, knowledgebase_id: str) -> bool:
    result = await session.execute(
        update(KnowledgebaseRow)
        .where(
            KnowledgebaseRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseRow.status == "active",
        )
        .values(updated_at=KnowledgebaseRow.updated_at)
    )
    return _rowcount(result) == 1


async def lock_knowledgebase_share_transition(
    session: AsyncSession, *, knowledgebase_id: str
) -> bool:
    """Serialize a share's prior-state read, grant mutation, and inbox entry."""
    return await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id)


async def lock_resource_share_transition(
    session: AsyncSession, *, resource_type: Literal["agent", "project"], resource_id: str
) -> bool:
    """Lock before reading grants, including absent grants, until caller commit.

    A no-op parent write serializes on both PostgreSQL and SQLite. All sharing
    transports use this before deciding whether a transition needs a notice.
    """
    if resource_type == "agent":
        statement = (
            update(Agent).where(Agent.agent_id == resource_id).values(updated_at=Agent.updated_at)
        )
    else:
        statement = (
            update(ProjectRow)
            .where(ProjectRow.project_id == resource_id)
            .values(updated_at=ProjectRow.updated_at)
        )
    return _rowcount(await session.execute(statement)) == 1


async def _advance_attachment_generation(
    session: AsyncSession, attachment: KnowledgebaseArtifactRow
) -> int:
    result = await session.execute(
        update(KnowledgebaseArtifactRow)
        .where(KnowledgebaseArtifactRow.kb_artifact_id == attachment.kb_artifact_id)
        .values(
            desired_generation=KnowledgebaseArtifactRow.desired_generation + 1,
            updated_at=_utcnow(),
        )
    )
    if _rowcount(result) != 1:
        raise RuntimeError("knowledgebase attachment disappeared during generation allocation")
    await session.refresh(attachment)
    return attachment.desired_generation


async def _remove_knowledgebase_agent_projections(
    session: AsyncSession, *, owner_email: str, knowledgebase_id: str
) -> None:
    for agent in await list_agents(session, owner_email=owner_email):
        permissions = dict(agent.permissions or {})
        allowed = list(permissions.get("allowed_knowledgebases") or [])
        filtered = [value for value in allowed if value != knowledgebase_id]
        if filtered == allowed:
            continue
        permissions["allowed_knowledgebases"] = filtered
        agent.permissions = permissions
        flag_modified(agent, "permissions")
        agent.updated_at = datetime.now(UTC)


async def mark_knowledgebase_artifact_removed(
    session: AsyncSession, *, artifact_id: str
) -> list[KnowledgebaseArtifactRow]:
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            (KnowledgebaseArtifactRow.artifact_id == artifact_id)
            | (KnowledgebaseArtifactRow.pending_artifact_id == artifact_id),
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
    )
    rows = list(result.scalars().all())
    for row in rows:
        await _advance_attachment_generation(session, row)
        await _cancel_knowledgebase_jobs(
            session, knowledgebase_id=row.knowledgebase_id, kb_artifact_id=row.kb_artifact_id
        )
        pending_only = row.pending_artifact_id == artifact_id and row.artifact_id != artifact_id
        if pending_only and row.active_generation > 0:
            row.pending_artifact_id = None
            row.pending_source_hash = None
            row.status = "indexed"
            row.stale_at = None
            row.last_error = "pending_canonical_artifact_removed"
            continue
        row.status = "removed"
        row.removed_at = _utcnow()
        row.last_error = "canonical_artifact_removed"
        row.pending_artifact_id = None
        row.pending_source_hash = None
        job = await enqueue_knowledgebase_job(
            session,
            knowledgebase_id=row.knowledgebase_id,
            kb_artifact_id=row.kb_artifact_id,
            artifact_id=artifact_id,
            job_type="delete_artifact_index",
            generation=row.desired_generation,
            priority=5,
        )
        row.last_job_id = job.job_id
    await session.flush()
    return rows


async def create_knowledgebase(
    session: AsyncSession,
    *,
    owner_email: str,
    name: str,
    description: str | None = None,
    metadata_schema: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
) -> KnowledgebaseRow:
    row = KnowledgebaseRow(
        knowledgebase_id=_kb_id(),
        owner_email=owner_email,
        name=name,
        description=description,
        metadata_schema=metadata_schema or {},
        settings=settings or {},
    )
    session.add(row)
    await session.flush()
    return row


async def delete_knowledgebase(
    session: AsyncSession, *, owner_email: str, knowledgebase_id: str
) -> bool:
    row = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if row is None:
        return False
    row.status = "deleted"
    row.deleted_at = _utcnow()
    await _cancel_knowledgebase_jobs(session, knowledgebase_id=knowledgebase_id)
    attachments = await list_knowledgebase_artifacts(session, knowledgebase_id=knowledgebase_id)
    for attachment in attachments:
        await _advance_attachment_generation(session, attachment)
        attachment.status = "removed"
        attachment.removed_at = _utcnow()
        attachment.pending_artifact_id = None
        attachment.pending_source_hash = None
        job = await enqueue_knowledgebase_job(
            session,
            knowledgebase_id=knowledgebase_id,
            kb_artifact_id=attachment.kb_artifact_id,
            artifact_id=attachment.artifact_id,
            job_type="delete_artifact_index",
            generation=attachment.desired_generation,
            priority=5,
        )
        attachment.last_job_id = job.job_id
    await _remove_knowledgebase_agent_projections(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    await session.flush()
    return True


async def update_knowledgebase(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    updates: dict[str, Any],
) -> KnowledgebaseRow | None:
    row = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if row is None:
        return None
    if row.status == "archived" and (
        set(updates) != {"status"} or str(updates["status"]) != "active"
    ):
        raise ValueError("archived knowledgebase only allows reactivation or deletion")
    previous_status = row.status
    if "name" in updates:
        row.name = updates["name"]
    if "description" in updates:
        row.description = updates["description"]
    if "metadata_schema" in updates:
        row.metadata_schema = updates["metadata_schema"] or {}
    if "settings" in updates:
        row.settings = updates["settings"] or {}
    if "status" in updates:
        status = str(updates["status"])
        if status == "deleted":
            raise ValueError("Use delete_knowledgebase for deletion")
        row.status = status
        row.archived_at = _utcnow() if status == "archived" else None
        if status == "archived":
            await _cancel_knowledgebase_jobs(session, knowledgebase_id=knowledgebase_id)
            for attachment in await list_knowledgebase_artifacts(
                session, knowledgebase_id=knowledgebase_id
            ):
                if attachment.status in {"detached", "removed"}:
                    continue
                await _advance_attachment_generation(session, attachment)
                if attachment.pending_artifact_id is not None:
                    attachment.status = "stale" if attachment.active_generation > 0 else "failed"
                    attachment.last_error = "indexing_cancelled_by_archive"
                    attachment.stale_at = _utcnow() if attachment.active_generation > 0 else None
                elif attachment.active_generation > 0:
                    attachment.status = "indexed"
        elif status == "active" and previous_status == "archived":
            for attachment in await list_knowledgebase_artifacts(
                session, knowledgebase_id=knowledgebase_id
            ):
                if (
                    attachment.status in {"detached", "removed"}
                    or attachment.pending_artifact_id is None
                ):
                    continue
                await _advance_attachment_generation(session, attachment)
                attachment.status = "queued"
                attachment.last_error = None
                job = await enqueue_knowledgebase_job(
                    session,
                    knowledgebase_id=knowledgebase_id,
                    kb_artifact_id=attachment.kb_artifact_id,
                    artifact_id=attachment.pending_artifact_id,
                    job_type=(
                        "reindex_artifact" if attachment.active_generation > 0 else "index_artifact"
                    ),
                    generation=attachment.desired_generation,
                )
                attachment.last_job_id = job.job_id
    await session.flush()
    return row


async def list_knowledgebases(session: AsyncSession, *, owner_email: str) -> list[KnowledgebaseRow]:
    result = await session.execute(
        select(KnowledgebaseRow)
        .where(KnowledgebaseRow.owner_email == owner_email, KnowledgebaseRow.status != "deleted")
        .order_by(KnowledgebaseRow.created_at.desc())
    )
    return list(result.scalars().all())


async def get_active_knowledgebase_grant(
    session: AsyncSession, knowledgebase_id: str, user_email: str
) -> KnowledgebaseGrantRow | None:
    return (
        await session.execute(
            select(KnowledgebaseGrantRow).where(
                KnowledgebaseGrantRow.knowledgebase_id == knowledgebase_id,
                KnowledgebaseGrantRow.grantee_user_email == user_email,
                KnowledgebaseGrantRow.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def list_knowledgebases_for_user(
    session: AsyncSession, user_email: str
) -> list[KnowledgebaseRow]:
    from cognis.store.project_knowledge import readable_project_knowledge_ids

    granted = select(KnowledgebaseGrantRow.knowledgebase_id).where(
        KnowledgebaseGrantRow.grantee_user_email == user_email,
        KnowledgebaseGrantRow.revoked_at.is_(None),
    )
    result = await session.execute(
        select(KnowledgebaseRow)
        .where(
            KnowledgebaseRow.status != "deleted",
            sa.or_(
                KnowledgebaseRow.owner_email == user_email,
                KnowledgebaseRow.knowledgebase_id.in_(granted),
                KnowledgebaseRow.knowledgebase_id.in_(readable_project_knowledge_ids(user_email)),
            ),
        )
        .order_by(KnowledgebaseRow.name.asc(), KnowledgebaseRow.knowledgebase_id.asc())
    )
    return list(result.scalars().all())


async def list_knowledgebase_grants(
    session: AsyncSession, knowledgebase_id: str
) -> list[KnowledgebaseGrantRow]:
    result = await session.execute(
        select(KnowledgebaseGrantRow)
        .where(
            KnowledgebaseGrantRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseGrantRow.revoked_at.is_(None),
        )
        .order_by(KnowledgebaseGrantRow.grantee_user_email.asc())
    )
    return list(result.scalars().all())


async def upsert_knowledgebase_grant(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    grantee_user_email: str,
    granted_by: str,
    note: str | None = None,
) -> KnowledgebaseGrantRow:
    if not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id):
        raise ValueError("knowledgebase is not active")
    existing = await get_active_knowledgebase_grant(session, knowledgebase_id, grantee_user_email)
    if existing is not None:
        existing.note = note
        return existing
    row = KnowledgebaseGrantRow(
        grant_id=f"kbgrant_{uuid.uuid4().hex}",
        knowledgebase_id=knowledgebase_id,
        grantee_user_email=grantee_user_email,
        permission="view",
        granted_by=granted_by,
        note=note,
    )
    session.add(row)
    await session.flush()
    return row


async def revoke_knowledgebase_grant(
    session: AsyncSession, *, knowledgebase_id: str, grantee_user_email: str
) -> bool:
    if not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id):
        return False
    row = await get_active_knowledgebase_grant(session, knowledgebase_id, grantee_user_email)
    if row is None:
        return False
    row.revoked_at = _utcnow()
    await session.flush()
    return True


async def list_knowledgebase_share_candidates(
    session: AsyncSession, *, owner_email: str, query: str, limit: int = 20
) -> list[User]:
    statement = select(User).where(
        User.email != owner_email,
        User.is_active.is_(True),
        User.role != "system",
    )
    statement = statement.where(
        sa.or_(
            User.email.icontains(query, autoescape=True),
            User.name.icontains(query, autoescape=True),
        )
    )
    result = await session.execute(statement.order_by(User.email.asc()).limit(limit))
    return list(result.scalars().all())


async def list_knowledgebases_by_ids(
    session: AsyncSession, *, owner_email: str, knowledgebase_ids: list[str]
) -> list[KnowledgebaseRow]:
    if not knowledgebase_ids:
        return []
    result = await session.execute(
        select(KnowledgebaseRow)
        .where(
            KnowledgebaseRow.owner_email == owner_email,
            KnowledgebaseRow.knowledgebase_id.in_(knowledgebase_ids),
            KnowledgebaseRow.status != "deleted",
        )
        .order_by(KnowledgebaseRow.created_at.desc())
    )
    return list(result.scalars().all())


async def get_knowledgebase(
    session: AsyncSession, *, owner_email: str, knowledgebase_id: str
) -> KnowledgebaseRow | None:
    result = await session.execute(
        select(KnowledgebaseRow).where(
            KnowledgebaseRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseRow.owner_email == owner_email,
            KnowledgebaseRow.status != "deleted",
        )
    )
    return result.scalar_one_or_none()


async def get_deleted_knowledgebase_for_owner(
    session: AsyncSession, *, owner_email: str, knowledgebase_id: str
) -> KnowledgebaseRow | None:
    result = await session.execute(
        select(KnowledgebaseRow).where(
            KnowledgebaseRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseRow.owner_email == owner_email,
            KnowledgebaseRow.status == "deleted",
        )
    )
    return result.scalar_one_or_none()


async def get_knowledgebase_by_id(
    session: AsyncSession, *, knowledgebase_id: str
) -> KnowledgebaseRow | None:
    result = await session.execute(
        select(KnowledgebaseRow).where(
            KnowledgebaseRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseRow.status != "deleted",
        )
    )
    return result.scalar_one_or_none()


async def assign_knowledgebase_to_agent(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    agent_id: str,
) -> bool:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    agent = await get_agent(session, agent_id)
    if (
        kb is None
        or kb.status != "active"
        or agent is None
        or agent.owner_email != owner_email
        or not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id)
    ):
        return False
    permissions = dict(agent.permissions or {})
    allowed = list(permissions.get("allowed_knowledgebases") or [])
    if knowledgebase_id not in allowed:
        allowed.append(knowledgebase_id)
    permissions["allowed_knowledgebases"] = allowed
    agent.permissions = permissions
    flag_modified(agent, "permissions")
    agent.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def unassign_knowledgebase_from_agent(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    agent_id: str,
) -> bool:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    agent = await get_agent(session, agent_id)
    if (
        kb is None
        or kb.status != "active"
        or agent is None
        or agent.owner_email != owner_email
        or not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id)
    ):
        return False
    permissions = dict(agent.permissions or {})
    allowed = [
        value
        for value in permissions.get("allowed_knowledgebases") or []
        if value != knowledgebase_id
    ]
    permissions["allowed_knowledgebases"] = allowed
    agent.permissions = permissions
    flag_modified(agent, "permissions")
    agent.updated_at = datetime.now(UTC)
    await session.flush()
    return True


async def list_knowledgebase_agent_assignments(
    session: AsyncSession, *, owner_email: str, knowledgebase_id: str
) -> list[str] | None:
    if (
        await get_knowledgebase(session, owner_email=owner_email, knowledgebase_id=knowledgebase_id)
        is None
    ):
        return None
    agents = await list_agents(session, owner_email=owner_email)
    assigned: list[str] = []
    for agent in agents:
        permissions = agent.permissions or {}
        if knowledgebase_id in (permissions.get("allowed_knowledgebases") or []):
            assigned.append(agent.agent_id)
    return assigned


async def enqueue_knowledgebase_job(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    job_type: str,
    kb_artifact_id: str | None = None,
    artifact_id: str | None = None,
    generation: int = 0,
    priority: int = 100,
    diagnostics: dict[str, Any] | None = None,
) -> KnowledgebaseIndexJobRow:
    if kb_artifact_id is not None:
        existing = (
            await session.execute(
                select(KnowledgebaseIndexJobRow).where(
                    KnowledgebaseIndexJobRow.kb_artifact_id == kb_artifact_id,
                    KnowledgebaseIndexJobRow.generation == generation,
                    KnowledgebaseIndexJobRow.job_type == job_type,
                    KnowledgebaseIndexJobRow.status.in_(["queued", "running"]),
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
    job_id = _kb_job_id()
    now = _utcnow()
    values = {
        "job_id": job_id,
        "knowledgebase_id": knowledgebase_id,
        "kb_artifact_id": kb_artifact_id,
        "artifact_id": artifact_id,
        "generation": generation,
        "job_type": job_type,
        "status": "queued",
        "priority": priority,
        "attempts": 0,
        "diagnostics": diagnostics,
        "chunks_indexed": 0,
        "chunks_deleted": 0,
        "queued_at": now,
        "updated_at": now,
    }
    dialect_name = session.get_bind().dialect.name
    if dialect_name in {"postgresql", "sqlite"}:
        insert_fn = postgresql_insert if dialect_name == "postgresql" else sqlite_insert
        await session.execute(
            insert_fn(KnowledgebaseIndexJobRow).values(**values).on_conflict_do_nothing()
        )
        created = await session.get(KnowledgebaseIndexJobRow, job_id)
        if created is not None:
            return created
        existing = (
            await session.execute(
                select(KnowledgebaseIndexJobRow).where(
                    KnowledgebaseIndexJobRow.kb_artifact_id == kb_artifact_id,
                    KnowledgebaseIndexJobRow.generation == generation,
                    KnowledgebaseIndexJobRow.job_type == job_type,
                    KnowledgebaseIndexJobRow.status.in_(["queued", "running"]),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            raise RuntimeError("knowledgebase job conflict resolved without a live job")
        return existing
    job = KnowledgebaseIndexJobRow(**values)
    session.add(job)
    await session.flush()
    return job


async def attach_artifact_to_knowledgebase(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    artifact_id: str,
    source_path: str | None = None,
    metadata: dict[str, Any] | None = None,
    metadata_provided: bool = True,
) -> KnowledgebaseArtifactRow | None:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    artifact = await get_artifact_record(session, artifact_id)
    if (
        kb is None
        or kb.status != "active"
        or artifact is None
        or artifact.owner_email != owner_email
        or not artifact_row_is_live(artifact)
        or not await artifact_mirror_is_readable(session, artifact)
        # Derived recording content is resolved only through its recording (D21).
        or artifact.purpose in RECORDING_CHILD_PURPOSES
    ):
        return None
    if not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id):
        return None
    artifact_update = await session.execute(
        update(ArtifactRecordRow)
        .where(
            ArtifactRecordRow.artifact_id == artifact_id,
            artifact_live_clause(),
        )
        .values(status="attached", expires_at=None, updated_at=_utcnow())
    )
    if _rowcount(artifact_update) != 1:
        return None
    await session.refresh(artifact)
    source_path = source_path.strip() if source_path and source_path.strip() else None
    identity_filter = (
        KnowledgebaseArtifactRow.source_path == source_path
        if source_path is not None
        else (
            (KnowledgebaseArtifactRow.artifact_id == artifact_id)
            | (KnowledgebaseArtifactRow.pending_artifact_id == artifact_id)
        )
    )
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            identity_filter,
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
    )
    existing = result.scalar_one_or_none()
    if existing is not None:
        await _advance_attachment_generation(session, existing)
        await _cancel_knowledgebase_jobs(
            session,
            knowledgebase_id=knowledgebase_id,
            kb_artifact_id=existing.kb_artifact_id,
        )
        existing.status = "queued"
        existing.source_path = source_path or existing.source_path
        existing.pending_artifact_id = artifact_id
        existing.pending_source_hash = artifact.content_hash
        if metadata_provided:
            existing.metadata_json = metadata or {}
            flag_modified(existing, "metadata_json")
        existing.last_error = None
        existing.stale_at = _utcnow() if existing.active_generation > 0 else None
        job = await enqueue_knowledgebase_job(
            session,
            knowledgebase_id=knowledgebase_id,
            kb_artifact_id=existing.kb_artifact_id,
            artifact_id=artifact_id,
            job_type="reindex_artifact",
            generation=existing.desired_generation,
        )
        existing.last_job_id = job.job_id
        await session.flush()
        return existing
    row = KnowledgebaseArtifactRow(
        kb_artifact_id=_kb_artifact_id(),
        knowledgebase_id=knowledgebase_id,
        source_path=source_path,
        artifact_id=None,
        pending_artifact_id=artifact_id,
        pending_source_hash=artifact.content_hash,
        active_generation=0,
        desired_generation=1,
        status="queued",
        source_hash=artifact.content_hash,
        source_size_bytes=artifact.size_bytes,
        source_mime_type=artifact.mime_type,
        source_filename=artifact.filename,
        metadata_json=metadata or {},
    )
    session.add(row)
    await session.flush()
    job = await enqueue_knowledgebase_job(
        session,
        knowledgebase_id=knowledgebase_id,
        kb_artifact_id=row.kb_artifact_id,
        artifact_id=artifact_id,
        job_type="index_artifact",
        generation=row.desired_generation,
    )
    row.last_job_id = job.job_id
    await session.flush()
    return row


async def list_knowledgebase_artifacts(
    session: AsyncSession, *, knowledgebase_id: str
) -> list[KnowledgebaseArtifactRow]:
    result = await session.execute(
        select(KnowledgebaseArtifactRow)
        .where(KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id)
        .order_by(KnowledgebaseArtifactRow.attached_at.desc())
    )
    return list(result.scalars().all())


async def list_active_knowledgebase_facet_documents_bounded(
    session: AsyncSession, *, knowledgebase_id: str, limit: int
) -> list[tuple[KnowledgebaseArtifactRow, ArtifactRecordRow | None]]:
    result = await session.execute(
        select(KnowledgebaseArtifactRow, ArtifactRecordRow)
        .outerjoin(
            ArtifactRecordRow,
            ArtifactRecordRow.artifact_id == KnowledgebaseArtifactRow.artifact_id,
        )
        .where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseArtifactRow.active_generation > 0,
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
        .order_by(KnowledgebaseArtifactRow.kb_artifact_id.asc())
        .limit(limit + 1)
    )
    return [(row, artifact) for row, artifact in result.all()]


async def list_knowledgebase_documents_page(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    status: str | None,
    path_prefix: str | None,
    query_text: str | None,
    sort: str,
    direction: str,
    cursor_key: tuple[str, str] | None,
    limit: int,
) -> list[KnowledgebaseArtifactRow]:
    query = select(KnowledgebaseArtifactRow).where(
        KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id
    )
    if status is not None:
        query = query.where(KnowledgebaseArtifactRow.status == status)
    else:
        query = query.where(KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]))
    if path_prefix is not None:
        query = query.where(
            KnowledgebaseArtifactRow.source_path.startswith(path_prefix, autoescape=True)
        )
    if query_text:
        query = query.where(
            or_(
                KnowledgebaseArtifactRow.source_path.icontains(query_text, autoescape=True),
                KnowledgebaseArtifactRow.source_filename.icontains(query_text, autoescape=True),
                sa.cast(KnowledgebaseArtifactRow.metadata_json, String).icontains(
                    query_text, autoescape=True
                ),
            )
        )
    sort_column = (
        func.coalesce(KnowledgebaseArtifactRow.source_path, "")
        if sort == "path"
        else KnowledgebaseArtifactRow.updated_at
    )
    if cursor_key is not None:
        cursor_value_raw, cursor_id = cursor_key
        cursor_value: Any = (
            cursor_value_raw if sort == "path" else datetime.fromisoformat(cursor_value_raw)
        )
        if direction == "asc":
            query = query.where(
                or_(
                    sort_column > cursor_value,
                    and_(
                        sort_column == cursor_value,
                        KnowledgebaseArtifactRow.kb_artifact_id > cursor_id,
                    ),
                )
            )
        else:
            query = query.where(
                or_(
                    sort_column < cursor_value,
                    and_(
                        sort_column == cursor_value,
                        KnowledgebaseArtifactRow.kb_artifact_id < cursor_id,
                    ),
                )
            )
    ordering = (
        (sort_column.asc(), KnowledgebaseArtifactRow.kb_artifact_id.asc())
        if direction == "asc"
        else (sort_column.desc(), KnowledgebaseArtifactRow.kb_artifact_id.desc())
    )
    result = await session.execute(query.order_by(*ordering).limit(limit + 1))
    return list(result.scalars().all())


async def get_knowledgebase_artifact(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    kb_artifact_id: str,
) -> KnowledgebaseArtifactRow | None:
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseArtifactRow.kb_artifact_id == kb_artifact_id,
        )
    )
    return result.scalar_one_or_none()


async def get_live_knowledgebase_artifact_by_source_path(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    source_path: str,
) -> KnowledgebaseArtifactRow | None:
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseArtifactRow.source_path == source_path,
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
    )
    return result.scalar_one_or_none()


async def resolve_knowledgebase_ingest_conflict(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    source_path: str,
    content_hash: str,
    metadata: dict[str, Any] | None,
    conflict_policy: str,
) -> tuple[str, str, KnowledgebaseArtifactRow | None] | None:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if (
        kb is None
        or kb.status != "active"
        or not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id)
    ):
        return None
    existing = await get_live_knowledgebase_artifact_by_source_path(
        session,
        knowledgebase_id=knowledgebase_id,
        source_path=source_path,
    )
    if existing is None:
        return "created", source_path, None
    if content_hash in {existing.source_hash, existing.pending_source_hash}:
        if metadata is None or dict(existing.metadata_json or {}) == metadata:
            return "unchanged", source_path, existing
        return "updated", source_path, existing
    if conflict_policy == "skip":
        return "skipped", source_path, existing
    if conflict_policy == "replace":
        return "updated", source_path, existing
    used_paths = set(
        (
            await session.execute(
                select(KnowledgebaseArtifactRow.source_path).where(
                    KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
                    KnowledgebaseArtifactRow.source_path.is_not(None),
                    KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
                )
            )
        ).scalars()
    )
    path = PurePosixPath(source_path)
    parent = f"{path.parent.as_posix()}/" if path.parent.as_posix() != "." else ""
    index = 2
    while True:
        candidate = f"{parent}{path.stem} ({index}){path.suffix}"
        if candidate not in used_paths:
            return "created", candidate, None
        index += 1


async def update_knowledgebase_artifact_metadata(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    kb_artifact_id: str,
    source_path: str | None,
    metadata: dict[str, Any] | None,
    update_source_path: bool,
    update_metadata: bool,
) -> KnowledgebaseArtifactRow | None:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if (
        kb is None
        or kb.status != "active"
        or not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id)
    ):
        return None
    row = await get_knowledgebase_artifact(
        session,
        knowledgebase_id=knowledgebase_id,
        kb_artifact_id=kb_artifact_id,
    )
    if row is None or row.status in {"detached", "removed"}:
        return None
    changed = False
    if update_source_path and row.source_path != source_path:
        if source_path is not None:
            conflict = await get_live_knowledgebase_artifact_by_source_path(
                session,
                knowledgebase_id=knowledgebase_id,
                source_path=source_path,
            )
            if conflict is not None and conflict.kb_artifact_id != kb_artifact_id:
                raise ValueError("source path is already used by another document")
        row.source_path = source_path
        changed = True
    if update_metadata and dict(row.metadata_json or {}) != dict(metadata or {}):
        row.metadata_json = dict(metadata or {})
        flag_modified(row, "metadata_json")
        changed = True
    if not changed:
        return row
    target_artifact_id = row.pending_artifact_id or row.artifact_id
    if target_artifact_id is None:
        return None
    await _advance_attachment_generation(session, row)
    await _cancel_knowledgebase_jobs(
        session, knowledgebase_id=knowledgebase_id, kb_artifact_id=kb_artifact_id
    )
    row.status = "queued"
    row.last_error = None
    row.pending_artifact_id = target_artifact_id
    row.pending_source_hash = row.pending_source_hash or row.source_hash
    row.stale_at = _utcnow() if row.active_generation > 0 else None
    job = await enqueue_knowledgebase_job(
        session,
        knowledgebase_id=knowledgebase_id,
        kb_artifact_id=kb_artifact_id,
        artifact_id=target_artifact_id,
        job_type="reindex_artifact" if row.active_generation > 0 else "index_artifact",
        generation=row.desired_generation,
    )
    row.last_job_id = job.job_id
    await session.flush()
    return row


async def detach_knowledgebase_artifact(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    artifact_id: str,
) -> KnowledgebaseArtifactRow | None:
    if (
        kb := await get_knowledgebase(
            session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
        )
    ) is None or kb.status != "active":
        return None
    if not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id):
        return None
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            (KnowledgebaseArtifactRow.artifact_id == artifact_id)
            | (KnowledgebaseArtifactRow.pending_artifact_id == artifact_id),
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    await _advance_attachment_generation(session, row)
    row.status = "detached"
    row.removed_at = _utcnow()
    row.pending_artifact_id = None
    row.pending_source_hash = None
    await _cancel_knowledgebase_jobs(
        session, knowledgebase_id=knowledgebase_id, kb_artifact_id=row.kb_artifact_id
    )
    job = await enqueue_knowledgebase_job(
        session,
        knowledgebase_id=knowledgebase_id,
        kb_artifact_id=row.kb_artifact_id,
        artifact_id=row.artifact_id or artifact_id,
        job_type="delete_artifact_index",
        generation=row.desired_generation,
        priority=10,
    )
    row.last_job_id = job.job_id
    await session.flush()
    return row


async def list_knowledgebase_jobs(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    job_types: set[str] | None = None,
    statuses: set[str] | None = None,
    limit: int = 100,
) -> list[KnowledgebaseIndexJobRow]:
    query = select(KnowledgebaseIndexJobRow).where(
        KnowledgebaseIndexJobRow.knowledgebase_id == knowledgebase_id
    )
    if job_types is not None:
        query = query.where(KnowledgebaseIndexJobRow.job_type.in_(job_types))
    if statuses is not None:
        query = query.where(KnowledgebaseIndexJobRow.status.in_(statuses))
    result = await session.execute(
        query.order_by(KnowledgebaseIndexJobRow.queued_at.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def get_knowledgebase_job(
    session: AsyncSession, *, knowledgebase_id: str, job_id: str
) -> KnowledgebaseIndexJobRow | None:
    result = await session.execute(
        select(KnowledgebaseIndexJobRow).where(
            KnowledgebaseIndexJobRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseIndexJobRow.job_id == job_id,
        )
    )
    return result.scalar_one_or_none()


async def cancel_knowledgebase_job(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    job_id: str,
) -> KnowledgebaseIndexJobRow | None:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if kb is None or kb.status != "active":
        return None
    now = _utcnow()
    result = await session.execute(
        update(KnowledgebaseIndexJobRow)
        .where(
            KnowledgebaseIndexJobRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseIndexJobRow.job_id == job_id,
            KnowledgebaseIndexJobRow.status == "queued",
        )
        .values(
            status="cancelled",
            error="cancelled_by_user",
            completed_at=now,
            updated_at=now,
        )
        .returning(KnowledgebaseIndexJobRow.job_id)
    )
    if result.scalar_one_or_none() is None:
        return None
    job = await get_knowledgebase_job(session, knowledgebase_id=knowledgebase_id, job_id=job_id)
    if job is None:
        return None
    if job.kb_artifact_id is not None:
        attachment = await get_knowledgebase_artifact(
            session,
            knowledgebase_id=knowledgebase_id,
            kb_artifact_id=job.kb_artifact_id,
        )
        if (
            attachment is not None
            and attachment.last_job_id == job.job_id
            and attachment.status not in {"detached", "removed"}
        ):
            attachment.status = "stale" if attachment.active_generation > 0 else "failed"
            attachment.last_error = "indexing_cancelled_by_user"
    await session.flush()
    return job


async def enqueue_knowledgebase_artifact_reindex(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    artifact_id: str,
) -> KnowledgebaseIndexJobRow | None:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if kb is None or kb.status != "active":
        return None
    if not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id):
        return None
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            (KnowledgebaseArtifactRow.artifact_id == artifact_id)
            | (KnowledgebaseArtifactRow.pending_artifact_id == artifact_id),
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
    )
    row = result.scalar_one_or_none()
    if row is None or (row.artifact_id is None and row.pending_artifact_id is None):
        return None
    target_artifact_id = row.pending_artifact_id or row.artifact_id
    await _advance_attachment_generation(session, row)
    await _cancel_knowledgebase_jobs(
        session, knowledgebase_id=knowledgebase_id, kb_artifact_id=row.kb_artifact_id
    )
    row.status = "queued"
    row.last_error = None
    row.pending_artifact_id = target_artifact_id
    row.pending_source_hash = row.pending_source_hash or row.source_hash
    row.stale_at = _utcnow() if row.active_generation > 0 else None
    job = await enqueue_knowledgebase_job(
        session,
        knowledgebase_id=knowledgebase_id,
        kb_artifact_id=row.kb_artifact_id,
        artifact_id=target_artifact_id,
        job_type="reindex_artifact",
        generation=row.desired_generation,
    )
    row.last_job_id = job.job_id
    await session.flush()
    return job


async def enqueue_knowledgebase_reindex(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
) -> list[KnowledgebaseIndexJobRow] | None:
    kb = await get_knowledgebase(
        session, owner_email=owner_email, knowledgebase_id=knowledgebase_id
    )
    if kb is None or kb.status != "active":
        return None
    if not await _lock_active_knowledgebase(session, knowledgebase_id=knowledgebase_id):
        return None
    result = await session.execute(
        select(KnowledgebaseArtifactRow).where(
            KnowledgebaseArtifactRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
        )
    )
    jobs: list[KnowledgebaseIndexJobRow] = []
    for row in result.scalars().all():
        target_artifact_id = row.pending_artifact_id or row.artifact_id
        if target_artifact_id is None:
            continue
        await _advance_attachment_generation(session, row)
        await _cancel_knowledgebase_jobs(
            session, knowledgebase_id=knowledgebase_id, kb_artifact_id=row.kb_artifact_id
        )
        row.status = "queued"
        row.last_error = None
        row.pending_artifact_id = target_artifact_id
        row.pending_source_hash = row.pending_source_hash or row.source_hash
        row.stale_at = _utcnow() if row.active_generation > 0 else None
        job = await enqueue_knowledgebase_job(
            session,
            knowledgebase_id=knowledgebase_id,
            kb_artifact_id=row.kb_artifact_id,
            artifact_id=target_artifact_id,
            job_type="reindex_artifact",
            generation=row.desired_generation,
        )
        row.last_job_id = job.job_id
        jobs.append(job)
    await session.flush()
    return jobs


async def enqueue_retry_knowledgebase_job(
    session: AsyncSession,
    *,
    owner_email: str,
    knowledgebase_id: str,
    job_id: str,
) -> KnowledgebaseIndexJobRow | None:
    job = await get_knowledgebase_job(session, knowledgebase_id=knowledgebase_id, job_id=job_id)
    if job is None or job.status not in {"failed", "cancelled"}:
        return None
    kb = (
        await session.execute(
            select(KnowledgebaseRow).where(
                KnowledgebaseRow.knowledgebase_id == knowledgebase_id,
                KnowledgebaseRow.owner_email == owner_email,
            )
        )
    ).scalar_one_or_none()
    if kb is None:
        return None
    cleanup_job = job.job_type in {"delete_artifact_index", "delete_stale_vectors"}
    if kb.status != "active" and not cleanup_job:
        return None
    if kb.status == "active" and not await _lock_active_knowledgebase(
        session, knowledgebase_id=knowledgebase_id
    ):
        return None
    if job.kb_artifact_id is not None:
        attachment = (
            await session.execute(
                select(KnowledgebaseArtifactRow).where(
                    KnowledgebaseArtifactRow.kb_artifact_id == job.kb_artifact_id
                )
            )
        ).scalar_one_or_none()
        if job.job_type == "delete_stale_vectors" and attachment is not None:
            new_job = await enqueue_knowledgebase_job(
                session,
                knowledgebase_id=knowledgebase_id,
                kb_artifact_id=job.kb_artifact_id,
                artifact_id=job.artifact_id,
                job_type=job.job_type,
                generation=job.generation,
                priority=job.priority,
                diagnostics=dict(job.diagnostics or {}),
            )
        elif (
            attachment is not None
            and job.job_type == "delete_artifact_index"
            and attachment.status in {"detached", "removed"}
        ):
            await _advance_attachment_generation(session, attachment)
            new_job = await enqueue_knowledgebase_job(
                session,
                knowledgebase_id=knowledgebase_id,
                kb_artifact_id=job.kb_artifact_id,
                artifact_id=job.artifact_id,
                job_type=job.job_type,
                generation=attachment.desired_generation,
                priority=job.priority,
            )
            attachment.last_job_id = new_job.job_id
        elif attachment is not None and attachment.status not in {"detached", "removed"}:
            from cognis.store.document_locks import hold_content

            # The job's file may be one the source no longer uses: re-adding it as
            # the source must not race a Trash of it.
            if job.artifact_id is not None and await hold_content(session, exact=[job.artifact_id]):
                return None
            await _advance_attachment_generation(session, attachment)
            await _cancel_knowledgebase_jobs(
                session,
                knowledgebase_id=knowledgebase_id,
                kb_artifact_id=attachment.kb_artifact_id,
            )
            attachment.status = "queued"
            attachment.last_error = None
            attachment.pending_artifact_id = job.artifact_id
            attachment.pending_source_hash = (
                attachment.pending_source_hash or attachment.source_hash
            )
            new_job = await enqueue_knowledgebase_job(
                session,
                knowledgebase_id=knowledgebase_id,
                kb_artifact_id=job.kb_artifact_id,
                artifact_id=job.artifact_id,
                job_type=job.job_type,
                generation=attachment.desired_generation,
                priority=job.priority,
            )
            attachment.last_job_id = new_job.job_id
        else:
            return None
    else:
        return None
    await session.flush()
    return new_job


async def list_knowledgebase_job_claim_candidates(
    session: AsyncSession, *, limit: int = 20
) -> list[KnowledgebaseIndexJobRow]:
    """Return ordered candidates for per-job distributed lease acquisition.

    Distributed ownership is established by the indexer's per-job coordination
    lease before this row is mutated.
    """
    result = await session.execute(
        select(KnowledgebaseIndexJobRow)
        .where(KnowledgebaseIndexJobRow.status.in_(["queued", "running"]))
        .order_by(
            case((KnowledgebaseIndexJobRow.status == "queued", 0), else_=1),
            KnowledgebaseIndexJobRow.priority.asc(),
            KnowledgebaseIndexJobRow.queued_at.asc(),
        )
        .limit(limit)
    )
    return list(result.scalars().all())


async def delete_knowledgebase_chunks(
    session: AsyncSession, *, kb_artifact_id: str, generation: int | None = None
) -> list[str]:
    predicate = KnowledgebaseChunkRow.kb_artifact_id == kb_artifact_id
    if generation is not None:
        predicate = predicate & (KnowledgebaseChunkRow.generation == generation)
    result = await session.execute(select(KnowledgebaseChunkRow.vector_id).where(predicate))
    vector_ids = [value for value in result.scalars().all() if value]
    await session.execute(delete(KnowledgebaseChunkRow).where(predicate))
    await session.flush()
    return vector_ids


async def insert_knowledgebase_chunks(
    session: AsyncSession,
    *,
    rows: list[KnowledgebaseChunkRow],
) -> None:
    session.add_all(rows)
    await session.flush()


def _knowledgebase_chunk_source_live() -> Any:
    """Indexed text is readable only while its source artifact is live."""
    return sa.exists().where(
        ArtifactRecordRow.artifact_id == KnowledgebaseChunkRow.artifact_id,
        artifact_live_clause(),
        artifact_mirror_readable_clause(),
    )


async def list_knowledgebase_chunks(
    session: AsyncSession,
    *,
    knowledgebase_id: str,
    kb_artifact_id: str | None = None,
    generation: int | None = None,
) -> list[KnowledgebaseChunkRow]:
    query = (
        select(KnowledgebaseChunkRow)
        .join(
            KnowledgebaseArtifactRow,
            KnowledgebaseArtifactRow.kb_artifact_id == KnowledgebaseChunkRow.kb_artifact_id,
        )
        .where(
            KnowledgebaseChunkRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseChunkRow.generation == KnowledgebaseArtifactRow.active_generation,
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
            _knowledgebase_chunk_source_live(),
        )
    )
    if kb_artifact_id is not None:
        query = query.where(KnowledgebaseChunkRow.kb_artifact_id == kb_artifact_id)
    if generation is not None:
        query = query.where(KnowledgebaseChunkRow.generation == generation)
    result = await session.execute(query)
    return list(result.scalars().all())


async def get_knowledgebase_chunk(
    session: AsyncSession, *, knowledgebase_id: str, chunk_id: str
) -> KnowledgebaseChunkRow | None:
    result = await session.execute(
        select(KnowledgebaseChunkRow)
        .join(
            KnowledgebaseArtifactRow,
            KnowledgebaseArtifactRow.kb_artifact_id == KnowledgebaseChunkRow.kb_artifact_id,
        )
        .where(
            KnowledgebaseChunkRow.knowledgebase_id == knowledgebase_id,
            KnowledgebaseChunkRow.chunk_id == chunk_id,
            KnowledgebaseChunkRow.generation == KnowledgebaseArtifactRow.active_generation,
            KnowledgebaseArtifactRow.status.not_in(["detached", "removed"]),
            _knowledgebase_chunk_source_live(),
        )
    )
    return result.scalar_one_or_none()


async def get_pairing_request_by_code(
    session: AsyncSession,
    *,
    owner_email: str | None,
    code: str,
) -> ChannelPairingRequest | None:
    """Look up a pairing request by owner and code."""
    stmt = select(ChannelPairingRequest).where(ChannelPairingRequest.code == code)
    if owner_email is not None:
        stmt = stmt.where(ChannelPairingRequest.owner_email == owner_email)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def increment_pairing_request_attempts(
    session: AsyncSession,
    request_id: str,
) -> ChannelPairingRequest | None:
    """Increment redemption attempts for a pairing request."""
    result = await session.execute(
        select(ChannelPairingRequest).where(ChannelPairingRequest.request_id == request_id)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    row.attempts += 1
    await session.flush()
    return row


async def complete_pairing_request(
    session: AsyncSession,
    request_id: str,
) -> ChannelPairingRequest | None:
    """Mark a pairing request as completed."""
    result = await session.execute(
        select(ChannelPairingRequest).where(ChannelPairingRequest.request_id == request_id)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    row.status = "completed"
    row.completed_at = _utcnow()
    await session.flush()
    return row


async def reject_pairing_request(
    session: AsyncSession,
    *,
    owner_email: str,
    request_id: str,
) -> ChannelPairingRequest | None:
    """Reject a pairing request owned by the user."""
    result = await session.execute(
        select(ChannelPairingRequest).where(
            ChannelPairingRequest.request_id == request_id,
            ChannelPairingRequest.owner_email == owner_email,
            ChannelPairingRequest.status == "pending",
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    row.status = "rejected"
    row.completed_at = _utcnow()
    await session.flush()
    return row


# --- Channel delivery outbox ---


async def create_channel_delivery_outbox(
    session: AsyncSession,
    *,
    delivery_id: str,
    user_email: str,
    conversation_id: str,
    session_id: str | None,
    source_type: str,
    source_id: str | None,
    channel_type: str,
    account_id: str,
    chat_id: str,
    thread_id: str | None,
    fallback_text: str | None,
    attachments: list[dict[str, Any]] | None = None,
    deliverable_id: str | None = None,
    next_attempt_at: datetime | None = None,
    managed_binding_id: str | None = None,
    managed_binding_version: int | None = None,
    managed_owner_epoch: int | None = None,
) -> ChannelDeliveryOutboxRow:
    row = ChannelDeliveryOutboxRow(
        delivery_id=delivery_id,
        user_email=user_email,
        conversation_id=conversation_id,
        session_id=session_id,
        source_type=source_type,
        source_id=source_id,
        channel_type=channel_type,
        account_id=account_id,
        chat_id=chat_id,
        thread_id=thread_id,
        fallback_text=fallback_text,
        attachments_json=attachments,
        deliverable_id=deliverable_id,
        status="pending",
        next_attempt_at=next_attempt_at,
        managed_binding_id=managed_binding_id,
        managed_binding_version=managed_binding_version,
        managed_owner_epoch=managed_owner_epoch,
    )
    session.add(row)
    await session.flush()
    return row


async def create_or_get_channel_delivery_outbox(
    session: AsyncSession,
    **kwargs: Any,
) -> tuple[ChannelDeliveryOutboxRow, bool]:
    """Atomically create an outbox row or return its concurrent equivalent."""

    delivery_id = str(kwargs["delivery_id"])
    try:
        async with session.begin_nested():
            row = await create_channel_delivery_outbox(session, **kwargs)
        return row, True
    except IntegrityError:
        existing = await get_channel_delivery_outbox(session, delivery_id)
        if existing is None:
            raise
        return existing, False


async def reuse_direct_turn_terminal_delivery(
    session: AsyncSession,
    *,
    grace_delivery_id: str,
    conversation_id: str,
    turn_id: str,
) -> ChannelDeliveryOutboxRow | None:
    """Keep completion and error events on the existing fenced terminal owner."""
    grace_row = await get_channel_delivery_outbox(session, grace_delivery_id)
    if grace_row is not None and grace_row.conversation_id != conversation_id:
        raise ValueError("follow-up delivery conversation mismatch")
    # A notification turn can adopt a participant's channel route mid-turn.
    # Its fenced direct terminal row then owns the answer, including retries.
    direct_terminal = await session.scalar(
        select(ChannelDeliveryOutboxRow)
        .join(
            DirectTurnRequestRow,
            DirectTurnRequestRow.request_id == ChannelDeliveryOutboxRow.direct_turn_request_id,
        )
        .where(
            DirectTurnRequestRow.conversation_id == conversation_id,
            DirectTurnRequestRow.turn_id == turn_id,
            ChannelDeliveryOutboxRow.delivery_id.in_(
                [
                    "direct-turn:" + DirectTurnRequestRow.request_id + ":final",
                    "direct-turn:" + DirectTurnRequestRow.request_id + ":error",
                ]
            ),
        )
    )
    if direct_terminal is not None:
        await suppress_unsent_channel_delivery_outbox(
            session,
            delivery_id=grace_delivery_id,
            reason="fenced direct turn owns the terminal reply",
        )
    return direct_terminal


async def ensure_follow_up_result_delivery(
    session: AsyncSession,
    *,
    grace_delivery_id: str,
    conversation_id: str,
    session_id: str | None,
    turn_id: str,
    final_content: str | None,
    attachments: list[dict[str, Any]] | None,
    deliverable_id: str | None,
) -> ChannelDeliveryOutboxRow | None:
    """Create the durable terminal phase for a channel-bound follow-up."""
    direct_terminal = await reuse_direct_turn_terminal_delivery(
        session,
        grace_delivery_id=grace_delivery_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
    )
    if direct_terminal is not None:
        return direct_terminal
    grace_row = await get_channel_delivery_outbox(session, grace_delivery_id)
    project_result = (
        grace_row is not None and grace_row.source_type == "project_task_result_follow_up"
    )
    source_type = "project_task_result_reply" if project_result else "follow_up_result"
    # Keep both the originating grant/route fence and the terminal-turn identity.
    source_id = f"{grace_delivery_id}:{turn_id}" if project_result else turn_id
    stable_key = hashlib.sha256(f"{source_type}:{grace_delivery_id}".encode()).hexdigest()[:20]
    result_delivery_id = f"cdel_{stable_key}"
    route: tuple[str, str, str, str | None, str] | None
    if grace_row is not None:
        if grace_row.conversation_id != conversation_id:
            raise ValueError("follow-up delivery conversation mismatch")
        route = (
            grace_row.channel_type,
            grace_row.account_id,
            grace_row.chat_id,
            grace_row.thread_id,
            grace_row.user_email,
        )
    else:
        route = await get_conversation_channel_route(session, conversation_id)
        if route is None:
            return None

    channel_type, account_id, chat_id, thread_id, user_email = route
    row, created = await create_or_get_channel_delivery_outbox(
        session,
        delivery_id=result_delivery_id,
        user_email=user_email,
        conversation_id=conversation_id,
        session_id=session_id,
        source_type=source_type,
        source_id=source_id,
        channel_type=channel_type,
        account_id=account_id,
        chat_id=chat_id,
        thread_id=thread_id,
        fallback_text=final_content,
        attachments=attachments,
        deliverable_id=deliverable_id,
        next_attempt_at=_utcnow(),
    )
    if not created and (
        row.conversation_id != conversation_id
        or row.source_type != source_type
        or row.source_id != source_id
        or row.channel_type != channel_type
        or row.account_id != account_id
        or row.chat_id != chat_id
        or row.thread_id != thread_id
    ):
        raise ValueError("stale or conflicting follow-up result delivery")
    if grace_row is not None:
        await suppress_unsent_channel_delivery_outbox(
            session,
            delivery_id=grace_delivery_id,
            reason="terminal follow-up result became available before grace delivery",
        )
    return row


async def get_channel_delivery_outbox(
    session: AsyncSession,
    delivery_id: str,
) -> ChannelDeliveryOutboxRow | None:
    return await session.get(ChannelDeliveryOutboxRow, delivery_id)


async def set_channel_delivery_attachments(
    session: AsyncSession,
    *,
    delivery_id: str,
    attachments: list[dict[str, Any]],
) -> bool:
    """Persist attachment references before a retryable delivery attempt."""

    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status.in_(["pending", "failed"]),
        )
        .values(attachments_json=attachments, updated_at=_utcnow())
    )
    return bool(getattr(result, "rowcount", 0))


async def has_channel_delivery_outbox_for_source(
    session: AsyncSession,
    *,
    conversation_id: str,
    source_type: str,
    source_id: str,
) -> bool:
    result = await session.execute(
        select(ChannelDeliveryOutboxRow.delivery_id).where(
            ChannelDeliveryOutboxRow.conversation_id == conversation_id,
            ChannelDeliveryOutboxRow.source_type == source_type,
            ChannelDeliveryOutboxRow.source_id == source_id,
            ChannelDeliveryOutboxRow.status != "suppressed",
        )
    )
    return result.scalar_one_or_none() is not None


async def get_channel_delivery_outbox_for_source(
    session: AsyncSession,
    *,
    conversation_id: str,
    source_type: str,
    source_id: str,
) -> ChannelDeliveryOutboxRow | None:
    result = await session.execute(
        select(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.conversation_id == conversation_id,
            ChannelDeliveryOutboxRow.source_type == source_type,
            ChannelDeliveryOutboxRow.source_id == source_id,
            ChannelDeliveryOutboxRow.status != "suppressed",
        )
        .order_by(ChannelDeliveryOutboxRow.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def claim_channel_delivery_outbox(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    lease_expires_at: datetime,
    ignore_next_attempt: bool = False,
) -> ChannelDeliveryOutboxRow | None:
    due_clause: sa.ColumnElement[bool] = sa.true()
    if not ignore_next_attempt:
        due_clause = sa.or_(
            ChannelDeliveryOutboxRow.next_attempt_at.is_(None),
            ChannelDeliveryOutboxRow.next_attempt_at <= _utcnow(),
        )
    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status.in_(["pending", "failed"]),
            due_clause,
        )
        .values(
            status="sending",
            lease_token=lease_token,
            lease_expires_at=lease_expires_at,
            updated_at=_utcnow(),
        )
    )
    if not getattr(result, "rowcount", 0):
        return None
    return await get_channel_delivery_outbox(session, delivery_id)


async def mark_channel_delivery_sent(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    require_complete_chunks: bool = False,
) -> bool:
    conditions = [
        ChannelDeliveryOutboxRow.delivery_id == delivery_id,
        ChannelDeliveryOutboxRow.status == "sending",
        ChannelDeliveryOutboxRow.lease_token == lease_token,
    ]
    if require_complete_chunks:
        conditions.extend(
            [
                ChannelDeliveryOutboxRow.projected_chunk_count.is_not(None),
                ChannelDeliveryOutboxRow.completed_chunk_count
                == ChannelDeliveryOutboxRow.projected_chunk_count,
            ]
        )
    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(*conditions)
        .values(
            status="sent",
            sent_at=_utcnow(),
            lease_token=None,
            lease_expires_at=None,
            inflight_chunk_index=None,
            inflight_idempotent=None,
            last_error=None,
            updated_at=_utcnow(),
        )
    )
    return bool(getattr(result, "rowcount", 0))


async def mark_channel_delivery_chunk_sent(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    completed_chunk_count: int,
    projected_chunk_count: int,
    projection_digest: str,
    lease_expires_at: datetime,
    receipt: dict[str, Any] | None = None,
) -> bool:
    """Persist resumable multipart progress under the active delivery lease."""

    row = (
        await session.execute(
            select(ChannelDeliveryOutboxRow)
            .where(
                ChannelDeliveryOutboxRow.delivery_id == delivery_id,
                ChannelDeliveryOutboxRow.status == "sending",
                ChannelDeliveryOutboxRow.lease_token == lease_token,
                ChannelDeliveryOutboxRow.completed_chunk_count < completed_chunk_count,
                ChannelDeliveryOutboxRow.inflight_chunk_index == completed_chunk_count - 1,
                sa.or_(
                    ChannelDeliveryOutboxRow.projection_digest.is_(None),
                    ChannelDeliveryOutboxRow.projection_digest == projection_digest,
                ),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    row.completed_chunk_count = completed_chunk_count
    row.projected_chunk_count = projected_chunk_count
    row.projection_digest = projection_digest
    row.inflight_chunk_index = None
    row.inflight_idempotent = None
    row.lease_expires_at = lease_expires_at
    row.updated_at = _utcnow()
    persisted_receipt = receipt or {
        "chunk_index": completed_chunk_count - 1,
        "content": "",
        "sent_at": _utcnow().isoformat(),
        "external_message_id": None,
        "attachments_delivered": False,
    }
    row.delivery_receipts_json = [*(row.delivery_receipts_json or []), persisted_receipt]
    delivered_at = datetime.fromisoformat(str(persisted_receipt["sent_at"]))
    row.first_delivered_at = row.first_delivered_at or delivered_at
    row.last_delivered_at = delivered_at
    session.add(
        ChannelDeliveryReceiptRow(
            delivery_id=delivery_id,
            chunk_index=int(persisted_receipt["chunk_index"]),
            sent_at=delivered_at,
            content=str(persisted_receipt.get("content") or ""),
            external_message_id=(
                str(persisted_receipt["external_message_id"])
                if persisted_receipt.get("external_message_id") is not None
                else None
            ),
            attachments_json=(
                persisted_receipt.get("attachments")
                if isinstance(persisted_receipt.get("attachments"), list)
                else None
            ),
            created_at=_utcnow(),
        )
    )
    return True


async def mark_channel_delivery_chunk_inflight(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    chunk_index: int,
    projected_chunk_count: int,
    projection_digest: str,
    idempotent: bool,
    lease_expires_at: datetime,
) -> bool:
    """Persist the uncertain external-send boundary before invoking an adapter."""

    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_token == lease_token,
            ChannelDeliveryOutboxRow.completed_chunk_count == chunk_index,
            sa.or_(
                ChannelDeliveryOutboxRow.projected_chunk_count.is_(None),
                ChannelDeliveryOutboxRow.projected_chunk_count == projected_chunk_count,
            ),
            sa.or_(
                ChannelDeliveryOutboxRow.projection_digest.is_(None),
                ChannelDeliveryOutboxRow.projection_digest == projection_digest,
            ),
            sa.or_(
                ChannelDeliveryOutboxRow.inflight_chunk_index.is_(None),
                ChannelDeliveryOutboxRow.inflight_chunk_index == chunk_index,
            ),
        )
        .values(
            projected_chunk_count=projected_chunk_count,
            projection_digest=projection_digest,
            inflight_chunk_index=chunk_index,
            inflight_idempotent=idempotent,
            lease_expires_at=lease_expires_at,
            updated_at=_utcnow(),
        )
    )
    return bool(getattr(result, "rowcount", 0))


async def renew_channel_delivery_lease(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    lease_expires_at: datetime,
) -> bool:
    """Renew an active multipart delivery lease without changing progress."""

    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_token == lease_token,
        )
        .values(
            lease_expires_at=lease_expires_at,
            updated_at=_utcnow(),
        )
    )
    return bool(getattr(result, "rowcount", 0))


async def recover_stale_channel_delivery(
    session: AsyncSession,
    *,
    delivery_id: str,
    observed_lease_token: str,
    observed_lease_expires_at: datetime,
    observed_inflight_chunk_index: int | None,
    observed_inflight_idempotent: bool | None,
    now: datetime,
) -> str | None:
    """Atomically recover only the exact stale state observed by the caller."""

    target_status = (
        "uncertain"
        if observed_inflight_chunk_index is not None and observed_inflight_idempotent is not True
        else "failed"
    )
    inflight_index_clause = (
        ChannelDeliveryOutboxRow.inflight_chunk_index.is_(None)
        if observed_inflight_chunk_index is None
        else ChannelDeliveryOutboxRow.inflight_chunk_index == observed_inflight_chunk_index
    )
    inflight_idempotent_clause = (
        ChannelDeliveryOutboxRow.inflight_idempotent.is_(None)
        if observed_inflight_idempotent is None
        else ChannelDeliveryOutboxRow.inflight_idempotent.is_(observed_inflight_idempotent)
    )
    values: dict[str, Any] = {
        "status": target_status,
        "lease_token": None,
        "lease_expires_at": None,
        "last_error": (
            "stale_non_idempotent_send"
            if target_status == "uncertain"
            else "stale_sending_recovered"
        ),
        "attempt_count": ChannelDeliveryOutboxRow.attempt_count + 1,
        "updated_at": _utcnow(),
    }
    if target_status == "failed":
        values["next_attempt_at"] = now

    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_token == observed_lease_token,
            ChannelDeliveryOutboxRow.lease_expires_at == observed_lease_expires_at,
            ChannelDeliveryOutboxRow.lease_expires_at <= now,
            inflight_index_clause,
            inflight_idempotent_clause,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return target_status if getattr(result, "rowcount", 0) else None


async def mark_channel_delivery_failed(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    last_error: str | None,
    next_attempt_at: datetime,
) -> bool:
    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_token == lease_token,
        )
        .values(
            status="failed",
            attempt_count=ChannelDeliveryOutboxRow.attempt_count + 1,
            last_error=last_error,
            next_attempt_at=next_attempt_at,
            lease_token=None,
            lease_expires_at=None,
            updated_at=_utcnow(),
        )
    )
    return bool(getattr(result, "rowcount", 0))


async def mark_channel_delivery_permanent_failure(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    last_error: str,
) -> bool:
    """Suppress one permanent delivery result under its exact active lease."""

    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_token == lease_token,
        )
        .values(
            status="suppressed",
            attempt_count=ChannelDeliveryOutboxRow.attempt_count + 1,
            lease_token=None,
            lease_expires_at=None,
            last_error=last_error,
            updated_at=_utcnow(),
        )
    )
    return bool(getattr(result, "rowcount", 0))


async def mark_channel_delivery_uncertain(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_token: str,
    last_error: str,
) -> bool:
    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_token == lease_token,
        )
        .values(
            status="uncertain",
            attempt_count=ChannelDeliveryOutboxRow.attempt_count + 1,
            lease_token=None,
            lease_expires_at=None,
            last_error=last_error,
            updated_at=_utcnow(),
        )
    )
    return bool(getattr(result, "rowcount", 0))


async def suppress_channel_delivery_outbox(
    session: AsyncSession,
    *,
    delivery_ids: list[str],
    reason: str | None = None,
) -> int:
    if not delivery_ids:
        return 0
    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id.in_(delivery_ids),
            ChannelDeliveryOutboxRow.status.in_(["pending", "failed", "sending"]),
        )
        .values(
            status="suppressed",
            lease_token=None,
            lease_expires_at=None,
            last_error=reason,
            updated_at=_utcnow(),
        )
    )
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0)


async def suppress_unsent_channel_delivery_outbox(
    session: AsyncSession,
    *,
    delivery_id: str,
    reason: str,
) -> bool:
    """Suppress a grace delivery only while no external send is in flight."""

    result = await session.execute(
        update(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.delivery_id == delivery_id,
            ChannelDeliveryOutboxRow.status.in_(["pending", "failed"]),
        )
        .values(
            status="suppressed",
            lease_token=None,
            lease_expires_at=None,
            last_error=reason,
            updated_at=_utcnow(),
        )
    )
    await session.flush()
    return bool(getattr(result, "rowcount", 0))


async def list_channel_delivery_outbox_due(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 100,
) -> list[ChannelDeliveryOutboxRow]:
    result = await session.execute(
        select(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.status.in_(["pending", "failed"]),
            sa.or_(
                ChannelDeliveryOutboxRow.next_attempt_at.is_(None),
                ChannelDeliveryOutboxRow.next_attempt_at <= now,
            ),
        )
        .order_by(ChannelDeliveryOutboxRow.created_at.asc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def list_channel_delivery_outbox_stale_sending(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 100,
) -> list[ChannelDeliveryOutboxRow]:
    result = await session.execute(
        select(ChannelDeliveryOutboxRow)
        .where(
            ChannelDeliveryOutboxRow.status == "sending",
            ChannelDeliveryOutboxRow.lease_expires_at.is_not(None),
            ChannelDeliveryOutboxRow.lease_expires_at <= now,
        )
        .order_by(ChannelDeliveryOutboxRow.updated_at.asc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def expire_stale_pairing_requests(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    """Expire all pending pairing requests past their deadline."""
    current_time = now or _utcnow()
    result = await session.execute(
        update(ChannelPairingRequest)
        .where(
            ChannelPairingRequest.status == "pending",
            ChannelPairingRequest.expires_at <= current_time,
        )
        .values(status="expired")
    )
    return _rowcount(result)


# --- TTS cache ---


async def get_tts_cache_entry(
    session: AsyncSession,
    *,
    message_id: str,
    voice: str,
    model: str,
) -> TtsCacheRow | None:
    """Look up a cached TTS audio entry by ``(message_id, voice, model)``."""
    result = await session.execute(
        select(TtsCacheRow).where(
            TtsCacheRow.message_id == message_id,
            TtsCacheRow.voice == voice,
            TtsCacheRow.model == model,
        )
    )
    return result.scalar_one_or_none()


async def insert_tts_cache_entry(
    session: AsyncSession,
    *,
    message_id: str,
    voice: str,
    model: str,
    artifact_id: str,
    artifact_filename: str,
    content_type: str,
    owner_email: str | None,
    duration_seconds: float | None,
    size_bytes: int,
) -> TtsCacheRow:
    """Insert (or replace) a TTS cache row."""
    existing = await get_tts_cache_entry(session, message_id=message_id, voice=voice, model=model)
    if existing is not None:
        existing.artifact_id = artifact_id
        existing.artifact_filename = artifact_filename
        existing.content_type = content_type
        existing.owner_email = owner_email
        existing.duration_seconds = duration_seconds
        existing.size_bytes = size_bytes
        existing.created_at = _utcnow()
        await session.flush()
        return existing
    row = TtsCacheRow(
        message_id=message_id,
        voice=voice,
        model=model,
        artifact_id=artifact_id,
        artifact_filename=artifact_filename,
        content_type=content_type,
        owner_email=owner_email,
        duration_seconds=duration_seconds,
        size_bytes=size_bytes,
    )
    session.add(row)
    await session.flush()
    return row


async def delete_expired_tts_cache_entries(
    session: AsyncSession,
    *,
    older_than: datetime,
) -> list[TtsCacheRow]:
    """Return cache rows older than ``older_than`` and delete them.

    The artifact rows themselves are removed by the caller — this just
    returns the cache metadata so the artifact store can clean up the
    underlying blobs.
    """
    result = await session.execute(select(TtsCacheRow).where(TtsCacheRow.created_at < older_than))
    rows = list(result.scalars().all())
    for row in rows:
        await session.delete(row)
    await session.flush()
    return rows
