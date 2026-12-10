"""Conversation routes."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from cognis.api.app_contact_presentation import contact_agent_response
from cognis.api.attention_actions import (
    list_attention_rows_by_conversation,
    project_attention_summary,
)
from cognis.api.common import (
    api_exception,
    check_agent_access,
    check_project_access,
    decode_cursor,
    encode_cursor,
    forbid_mutation_for_viewer,
    require_current_user,
    require_resource_owner,
)
from cognis.api.conversation_identity import enrich_conversation_identity
from cognis.api.conversation_summaries import conversation_list_summaries
from cognis.api.datetimes import utc_datetime
from cognis.api.models import (
    AgentDirectChatResponse,
    BackgroundCommandDetailResponse,
    BackgroundWorkActionResponse,
    BackgroundWorkItemResponse,
    BackgroundWorkProjectionResponse,
    BackgroundWorkReadResponse,
    ConversationCreateRequest,
    ConversationOpenRequest,
    ConversationResolveRequest,
    ConversationResponse,
    ConversationTitleSuggestionResponse,
    ConversationUpdateRequest,
    CursorPage,
    HandoffLinkRequest,
    HandoffLinkResponse,
    ManagedConversationActionRequest,
    ManagedConversationActionResponse,
    QueuedMessageResponse,
    QueuedMessagesResponse,
    SessionResponse,
    SidebarProjectionResponse,
    SlashCommandSuggestionResponse,
    SlashCommandSuggestionsResponse,
    UpdateQueuedMessageRequest,
    WaitingConversationPage,
)
from cognis.api.serializers import (
    agent_to_response,
    conversation_to_response,
    session_to_response,
)
from cognis.channels.app_contact import working_contact_conversation_ids
from cognis.core.agent_profiles import resolve_agent_profile
from cognis.core.app_contact_access import app_contact_binding_id
from cognis.core.attachment_utils import hydrate_attachment_ref_groups
from cognis.core.background_work_control import BackgroundWorkActionError, BackgroundWorkControl
from cognis.core.chat_modes import ChatMode
from cognis.core.conversation_drivers import list_loop_work_items
from cognis.core.conversation_goal import list_open_goal_summaries
from cognis.core.conversation_state import snapshot_for_conversation, snapshots_for_conversations
from cognis.core.document_chat_policy import DOCUMENT_CHAT_READ_ONLY, is_document_chat
from cognis.core.managed_conversations import (
    ManagedConversationAdmissionConflict,
    ManagedConversationRetryMessage,
    ManagedConversationTurnObserver,
    last_managed_conversation_user_message_for_retry,
    managed_control_metadata,
    managed_control_metadata_for_new_turn,
    new_managed_turn_id,
    project_managed_conversation_state,
)
from cognis.core.project_access import (
    ProjectAssignmentError,
    can_read_conversation,
    change_conversation_project,
    change_conversation_visibility,
    default_project_id_for_new_topic,
    project_assignment_refusal,
)
from cognis.core.step_profile_management import require_step_profile
from cognis.core.title_policy import latest_intaris_title_from_platform_data
from cognis.core.turn_scheduler import TurnError
from cognis.logging import get_logger
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext, SessionEvent, SessionModel
from cognis.store.conversation_reads import mark_shared_conversation_read
from cognis.store.database import read_snapshot
from cognis.store.queries import (
    admit_managed_conversation_turn,
    create_managed_conversation_link,
    get_agent,
    get_conversation,
    get_latest_active_conversation_for_agent,
    get_managed_conversation_ancestry,
    get_managed_conversation_link_for_target,
    get_project,
    get_session_row,
    get_task_by_control_conversation_id,
    get_user_ui_state_value,
    list_active_delegation_sessions,
    list_active_tasks_by_source_conversation,
    list_agent_direct_chat_rows,
    list_conversation_context_types,
    list_conversation_sessions,
    list_conversation_todos_by_conversation,
    list_conversations,
    list_managed_conversation_links_for_targets,
    list_open_managed_conversation_links,
    list_pending_notification_types_by_conversation,
    list_session_todos_by_session,
    list_sessions_by_ids,
    list_sidebar_tombstone_conversation_ids,
    mark_conversation_read,
    sidebar_metadata_changed_since,
    update_conversation_context_data,
    update_managed_conversation_link,
    upsert_user_ui_state,
)
from cognis.store.work_live_invalidation import read_live_work_revision

logger = get_logger(__name__)

_MANAGED_CONVERSATION_CONTEXT_TYPES = {"agent_work", "managed_agent_conversation"}
_CHAT_LAST_OPENED_UI_STATE_PREFIX = "chat.last_opened"
# Agent-agnostic global key: tracks the most recently opened conversation
# across all agents so PWA cold-starts can restore the right conversation
# even when the selected agent doesn't match the last-active one.
_CHAT_LAST_OPENED_GLOBAL_STATE_KEY = "chat.last_opened:global"
_BACKGROUND_WORK_LIMIT = 200


def _background_shell_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _filter_values(single: str | None, multiple: list[str] | None) -> list[str] | None:
    values = sorted(
        {value.strip() for value in [single, *(multiple or [])] if value and value.strip()}
    )
    return values or None


async def _background_work_projection(
    session: AsyncSession,
    *,
    user_email: str,
    generated_at: datetime,
    scheduler_running_turn_states: Callable[[list[str]], Awaitable[dict[str, dict[str, Any]]]],
    background_shells: list[dict[str, Any]] | None = None,
) -> BackgroundWorkProjectionResponse:
    managed_links = await list_open_managed_conversation_links(
        session,
        user_email=user_email,
        limit=_BACKGROUND_WORK_LIMIT + 1,
    )
    delegated_sessions = await list_active_delegation_sessions(
        session,
        user_email=user_email,
        limit=_BACKGROUND_WORK_LIMIT + 1,
    )
    active_tasks = await list_active_tasks_by_source_conversation(
        session,
        created_by=user_email,
        limit=_BACKGROUND_WORK_LIMIT + 1,
    )
    candidates: list[tuple[datetime, str, Any]] = [
        (link.updated_at or link.created_at, "managed_conversation", link) for link in managed_links
    ]
    candidates.extend(
        (child.updated_at or child.started_at, "delegated_session", child)
        for child in delegated_sessions
    )
    candidates.extend((task.updated_at or task.created_at, "task", task) for task in active_tasks)
    open_goals = await list_open_goal_summaries(session, user_email=user_email, now=generated_at)
    candidates.extend((goal.updated_at, "goal", goal) for goal in open_goals)
    candidates.extend(
        (loop.updated_at, "loop", loop) for loop in await list_loop_work_items(session, user_email)
    )
    conversation_assignments: dict[tuple[str, str], bool] = {}
    for shell in background_shells or []:
        conversation_id = str(shell.get("conversation_id") or "")
        executor_id = str(shell.get("executor_id") or "")
        if not conversation_id:
            continue
        assignment = (conversation_id, executor_id)
        if assignment not in conversation_assignments:
            conversation = await get_conversation(session, conversation_id)
            conversation_assignments[assignment] = bool(
                conversation
                and conversation.user_email == user_email
                and conversation.active_executor_id == executor_id
            )
        if not conversation_assignments[assignment]:
            continue
        timestamp = _background_shell_timestamp(shell.get("created_at")) or generated_at
        candidates.append((timestamp, "background_command", shell))
    candidates.sort(key=lambda item: utc_datetime(item[0]), reverse=True)
    truncated = len(candidates) > _BACKGROUND_WORK_LIMIT
    selected = candidates[:_BACKGROUND_WORK_LIMIT]
    managed_target_ids = [
        item.target_conversation_id for _, kind, item in selected if kind == "managed_conversation"
    ]
    delegated_session_ids = [
        item.session_id for _, kind, item in selected if kind == "delegated_session"
    ]
    managed_todos = await list_conversation_todos_by_conversation(session, managed_target_ids)
    delegated_todos = await list_session_todos_by_session(session, delegated_session_ids)
    running_turn_states = await scheduler_running_turn_states(managed_target_ids)
    items: list[BackgroundWorkItemResponse] = []
    for _, kind, item in selected:
        if kind == "loop":
            items.append(
                BackgroundWorkItemResponse(
                    kind="loop",
                    work_id=item.driver_id,
                    actions=list(item.actions),
                    subtitle=item.subtitle,
                    next_run_at=item.next_fire_at,
                    expires_at=item.expires_at,
                    controller_conversation_id=item.conversation_id,
                    controller_session_id=item.session_id,
                    title=item.title,
                    agent_id=item.agent_id,
                    status=item.status,
                    started_at=item.created_at,
                    updated_at=item.updated_at,
                )
            )
            continue
        if kind == "background_command":
            shell_id = str(item.get("shell_id") or "")
            conversation_id = str(item.get("conversation_id") or "")
            session_id = str(item.get("session_id") or "") or None
            if not shell_id or not conversation_id:
                continue
            shell_status = str(item.get("status") or "running")
            items.append(
                BackgroundWorkItemResponse(
                    kind="background_command",
                    work_id=shell_id,
                    actions=["stop"] if shell_status == "running" else [],
                    controller_conversation_id=conversation_id,
                    controller_session_id=session_id,
                    session_id=session_id,
                    executor_id=str(item.get("executor_id") or "") or None,
                    title=str(item.get("description") or "").strip() or "Background command",
                    agent_id=str(item.get("agent_id") or "").strip() or "agent",
                    status=shell_status,
                    started_at=_background_shell_timestamp(item.get("created_at")),
                    updated_at=_background_shell_timestamp(item.get("last_activity_at")),
                )
            )
            continue
        if kind == "managed_conversation":
            live_turn_state = running_turn_states.get(item.target_conversation_id)
            live_turn_id = (
                str(live_turn_state.get("turn_id") or "") or None
                if live_turn_state is not None
                else None
            )
            projected = project_managed_conversation_state(
                item,
                scheduler_active_turn_id=live_turn_id,
            )
            if live_turn_id:
                background_status = "running"
            elif projected.turn_state == "queued":
                background_status = "queued"
            elif projected.turn_state == "interrupted":
                background_status = (
                    "cancelled"
                    if "cancel" in str(projected.last_error or "").lower()
                    else "interrupted"
                )
            elif projected.turn_state == "failed" or projected.last_error:
                background_status = "error"
            else:
                background_status = "active"
            items.append(
                BackgroundWorkItemResponse(
                    kind="managed_conversation",
                    work_id=item.link_id,
                    actions=(
                        ["stop"]
                        if background_status == "running" and item.kind != "channel"
                        else []
                    ),
                    controller_conversation_id=item.controller_conversation_id,
                    controller_session_id=item.controller_session_id,
                    target_conversation_id=item.target_conversation_id,
                    title=item.title or f"Managed conversation with {item.target_agent_id}",
                    agent_id=item.target_agent_id,
                    agent_profile_id=item.target_agent_profile_id,
                    status=background_status,
                    started_at=item.created_at,
                    updated_at=item.updated_at,
                    todos=managed_todos.get(item.target_conversation_id, []),
                )
            )
            continue
        if kind == "goal":
            items.append(
                BackgroundWorkItemResponse(
                    kind="goal",
                    work_id=item.conversation_id,
                    # Stop clears the goal, paused or active.
                    actions=["stop"],
                    controller_conversation_id=item.conversation_id,
                    controller_session_id=item.session_id,
                    title=item.title,
                    subtitle=item.subtitle,
                    expires_at=item.expires_at,
                    agent_id=item.agent_id,
                    status=item.status,
                    started_at=item.started_at,
                    updated_at=item.updated_at,
                )
            )
            continue
        if kind == "task":
            items.append(
                BackgroundWorkItemResponse(
                    kind="task",
                    work_id=item.task_id,
                    actions=(
                        ["stop"] if item.status not in {"completed", "failed", "cancelled"} else []
                    ),
                    controller_conversation_id=item.source_ref,
                    controller_session_id=item.source_session_id,
                    task_id=item.task_id,
                    title=item.title,
                    agent_id=item.agent_id,
                    agent_profile_id=item.agent_profile_id,
                    status=item.status,
                    started_at=item.started_at or item.created_at,
                    updated_at=item.updated_at,
                )
            )
            continue
        items.append(
            BackgroundWorkItemResponse(
                kind="delegated_session",
                work_id=item.session_id,
                actions=[],
                controller_conversation_id=item.conversation_id,
                session_id=item.session_id,
                parent_session_id=item.parent_session_id,
                title=item.delegation_task or f"Delegated work with {item.agent_id}",
                agent_id=item.agent_id,
                agent_profile_id=item.agent_profile_id,
                status=item.status,
                started_at=item.started_at,
                updated_at=item.updated_at,
                todos=delegated_todos.get(item.session_id, []),
            )
        )
    return BackgroundWorkProjectionResponse(
        items=items,
        active_count=sum(
            item.kind in {"task", "delegated_session", "background_command"}
            or (item.kind == "goal" and item.status == "active")
            or item.status in {"queued", "running", "waiting", "blocked"}
            for item in items
        ),
        truncated=truncated,
        generated_at=generated_at,
    )


async def _active_background_shells(
    request: Request,
    *,
    user_email: str,
    include_completed: bool = False,
    require_complete: bool = False,
) -> list[dict[str, Any]]:
    """Return active shell jobs that belong to the current user."""

    executor = request.app.state.providers.executor
    try:
        handles = await asyncio.wait_for(executor.list_active(), timeout=2.0)
    except Exception as exc:
        logger.debug(
            "sidebar: failed to list executors for background work",
            extra={"extra_data": {"error_type": type(exc).__name__}},
        )
        if require_complete:
            raise
        return []

    async def _statuses(handle: Any) -> list[dict[str, Any]]:
        try:
            async with asyncio.timeout(2.0):
                connection = await executor.get_executor(handle)
                payload = await connection.background_shell_status(
                    include_completed=include_completed
                )
        except Exception as exc:
            logger.debug(
                "sidebar: failed to read executor background work",
                extra={
                    "extra_data": {
                        "executor_id": getattr(handle, "executor_id", None),
                        "error_type": type(exc).__name__,
                    }
                },
            )
            if require_complete:
                raise
            return []
        shells = payload.get("shells") if isinstance(payload, dict) else None
        if not isinstance(shells, list):
            if require_complete:
                logger.debug(
                    "sidebar: malformed executor background work",
                    extra={
                        "extra_data": {
                            "executor_id": getattr(handle, "executor_id", None),
                            "error_type": "invalid_shell_list",
                        }
                    },
                )
                raise ValueError("Executor background shell response has no shell list")
            return []
        normalized: list[dict[str, Any]] = []
        for shell in shells:
            if not isinstance(shell, dict) or shell.get("user_email") != user_email:
                continue
            normalized.append({**shell, "executor_id": str(handle.executor_id)})
        return normalized

    unique_handles = {
        str(getattr(handle, "executor_id", "")): handle
        for handle in handles
        if getattr(handle, "executor_id", None)
    }
    groups = await asyncio.gather(*(_statuses(handle) for handle in unique_handles.values()))
    unique_shells: dict[tuple[str, str], dict[str, Any]] = {}
    for group in groups:
        for shell in group:
            key = (str(shell.get("executor_id") or ""), str(shell.get("shell_id") or ""))
            if key[1]:
                unique_shells[key] = shell
    return list(unique_shells.values())


def _agent_definition_from_row(row: object) -> AgentDefinition:
    return AgentDefinition.model_validate(agent_to_response(row).model_dump())


async def _emit_sidebar_conversation_upsert(request: Request, conversation_id: str) -> None:
    """Fan out a hydrated sidebar row for a REST-created/updated conversation."""

    ws_manager = getattr(request.app.state, "ws_manager", None)
    send_sidebar_update = getattr(ws_manager, "send_sidebar_update_to_owner", None)
    if not callable(send_sidebar_update):
        return
    send_sidebar_update_func = cast(Callable[..., Awaitable[None]], send_sidebar_update)
    try:
        await send_sidebar_update_func(
            conversation_id,
            {
                "type": "sidebar_conversation_upsert",
                "conversation_id": conversation_id,
            },
            include_subscribers=True,
        )
        cluster_signals = getattr(request.app.state, "cluster_signals", None)
        if cluster_signals is not None:
            from cognis.core.cluster_signals import ClusterSignalKind, ClusterSignalScope

            async with request.app.state.session_factory() as session:
                conversation = await get_conversation(session, conversation_id)
            if conversation is not None:
                await cluster_signals.publish(
                    ClusterSignalKind.SIDEBAR_CHANGED,
                    scope=ClusterSignalScope(
                        conversation_id=conversation_id,
                        session_id=conversation.active_session_id,
                    ),
                    revision=conversation.updated_at,
                )
    except Exception:
        logger.warning(
            "Failed to fan out sidebar conversation upsert",
            extra={"extra_data": {"conversation_id": conversation_id}},
            exc_info=True,
        )


async def _emit_sidebar_conversation_removed(
    request: Request, *, user_email: str, conversation_id: str
) -> None:
    """Fan out an owner-wide sidebar row removal for a deleted conversation."""

    ws_manager = getattr(request.app.state, "ws_manager", None)
    send_to_user = getattr(ws_manager, "send_to_user", None)
    if not callable(send_to_user):
        return
    send_to_user_func = cast(Callable[[str, dict[str, Any]], Awaitable[None]], send_to_user)
    try:
        async with request.app.state.session_factory() as session:
            sidebar_revision = await read_live_work_revision(session, user_email)
        await send_to_user_func(
            user_email,
            {
                "type": "sidebar_conversation_removed",
                "conversation_id": conversation_id,
                "revision": str(sidebar_revision),
            },
        )
        cluster_signals = getattr(request.app.state, "cluster_signals", None)
        if cluster_signals is not None:
            from cognis.core.cluster_signals import ClusterSignalKind, ClusterSignalScope

            await cluster_signals.publish(
                ClusterSignalKind.SIDEBAR_CHANGED,
                scope=ClusterSignalScope(
                    conversation_id=conversation_id,
                    owner_token=cluster_signals.owner_token(user_email),
                ),
                revision=datetime.now(UTC),
            )
    except Exception:
        logger.warning(
            "Failed to fan out sidebar conversation removal",
            extra={"extra_data": {"conversation_id": conversation_id, "user_email": user_email}},
            exc_info=True,
        )


def _require_visible_conversation(request: Request, row: Any) -> Any:
    if row is None or getattr(row, "status", None) == "deleted":
        raise api_exception(404, "not_found", "Conversation not found")
    require_resource_owner(request, row.user_email)
    return row


async def _require_readable_conversation(request: Request, row: Any) -> Any:
    """Allow the author, or project readers of a project-visible conversation."""

    if row is None or getattr(row, "status", None) == "deleted":
        raise api_exception(404, "not_found", "Conversation not found")
    user = require_current_user(request)
    if row.user_email == user.email:
        return row
    async with request.app.state.session_factory() as session:
        readable = await can_read_conversation(session, row, user.email)
    if not readable:
        raise api_exception(403, "forbidden", "Resource access denied")
    return row


async def _conversation_running_turn_states(
    request: Request, session: Any, rows: list[Any]
) -> dict[str, Any]:
    """Read bounded activity metadata without loading another user's runtime details."""
    scheduler = getattr(request.app.state, "turn_scheduler", None)
    durable = getattr(scheduler, "durable_running_turn_states", None)
    if callable(durable):
        return dict(await durable([row.conversation_id for row in rows], session=session))
    if scheduler is not None:
        return {
            row.conversation_id: scheduler.running_turn_state(row.conversation_id) for row in rows
        }
    return {}


async def _shared_conversation_response(
    request: Request, session: Any, row: Any, user_email: str
) -> ConversationResponse:
    activity = await _conversation_running_turn_states(request, session, [row])
    items = await enrich_conversation_identity(
        session,
        [
            conversation_to_response(
                row,
                viewer_email=user_email,
                has_active_turn=activity.get(row.conversation_id) is not None,
            )
        ],
        user_email=user_email,
        can_mutate=require_current_user(request).role != "viewer",
    )
    return items[0]


async def _conversation_attention_context(
    session: Any,
    rows: list[Any],
    user_email: str,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    conversation_ids = [row.conversation_id for row in rows]
    active_session_ids = [
        row.active_session_id for row in rows if getattr(row, "active_session_id", None)
    ]
    active_sessions = await list_sessions_by_ids(session, active_session_ids)
    pending_notifications = await list_pending_notification_types_by_conversation(
        session,
        user_email,
        conversation_ids,
    )
    return active_sessions, pending_notifications


async def _conversation_response(
    request: Request,
    row: Any,
    *,
    has_active_turn: bool | None = None,
    include_state: bool = True,
    include_attention_actions: bool = False,
) -> ConversationResponse:
    active_session = None
    managed_link = None
    root_controller_conversation_id = None
    pending_notifications: list[str] = []
    attention_actions: list[Any] = []
    turn_scheduler = request.app.state.turn_scheduler
    durable_running = getattr(turn_scheduler, "durable_running_turn_state", None)
    active_turn_state = (
        await durable_running(row.conversation_id)
        if callable(durable_running)
        else turn_scheduler.running_turn_state(row.conversation_id)
    )
    resolved_has_active_turn = (
        active_turn_state is not None if has_active_turn is None else has_active_turn
    )
    async with request.app.state.session_factory() as session:
        if not resolved_has_active_turn:
            resolved_has_active_turn = bool(await working_contact_conversation_ids(session, [row]))
        if getattr(row, "active_session_id", None):
            active_session = await get_session_row(session, row.active_session_id)
        row_platform_data = getattr(row, "context_data", None) or {}
        if getattr(row, "context_type", None) in {
            "agent_work",
            "managed_agent_conversation",
        } or row_platform_data.get("kind") in {"agent_work", "managed_agent_conversation"}:
            managed_link = await get_managed_conversation_link_for_target(
                session,
                row.conversation_id,
                user_email=row.user_email,
            )
            if managed_link is not None:
                root_controller_conversation_id = await _validated_root_controller_conversation_id(
                    session,
                    managed_link,
                    user_email=row.user_email,
                )
        pending_notifications = (
            await list_pending_notification_types_by_conversation(
                session,
                row.user_email,
                [row.conversation_id],
            )
        ).get(row.conversation_id, [])
        if include_attention_actions:
            attention_rows = await list_attention_rows_by_conversation(
                session,
                owner_email=row.user_email,
                conversation_ids=[row.conversation_id],
            )
            attention_actions = [
                project_attention_summary(
                    action_row,
                    can_mutate=require_current_user(request).role != "viewer",
                )
                for action_row in attention_rows.get(row.conversation_id, [])
            ]
        conversation_state = (
            await snapshot_for_conversation(
                session,
                user_email=row.user_email,
                conversation_id=row.conversation_id,
                turn_scheduler=getattr(request.app.state, "turn_scheduler", None),
            )
            if include_state
            else None
        )
    response = conversation_to_response(
        row,
        has_active_turn=resolved_has_active_turn,
        active_turn_state=active_turn_state,
        active_session=active_session,
        pending_notification_types=pending_notifications,
        attention_actions=attention_actions,
        conversation_state=conversation_state,
        managed_link=managed_link,
        root_controller_conversation_id=root_controller_conversation_id,
    )
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        return (
            await enrich_conversation_identity(
                session, [response], user_email=user.email, can_mutate=user.role != "viewer"
            )
        )[0]


async def _validated_root_controller_conversation_id(
    session: Any,
    managed_link: Any,
    *,
    user_email: str,
) -> str | None:
    """Resolve the outermost managed controller from owner-validated ancestry."""

    try:
        ancestry = await get_managed_conversation_ancestry(
            session,
            managed_link,
            user_email=user_email,
        )
        root_id = ancestry[-1].controller_conversation_id
        root_conversation = await get_conversation(session, root_id)
    except ValueError:
        return None
    if (
        root_conversation is None
        or root_conversation.user_email != user_email
        or root_conversation.status == "deleted"
    ):
        return None
    return str(root_id)


async def sidebar_active_conversation_ids(
    request: Request,
    session: AsyncSession,
    *,
    user_email: str,
    conversation_ids: list[str],
    background_shells: list[dict[str, Any]],
) -> set[str]:
    """Resolve activity using the same runtime owners as the sidebar projection."""
    from cognis.core.managed_conversations import project_managed_conversation_state

    scheduler = getattr(request.app.state, "turn_scheduler", None)
    durable_running_many = getattr(scheduler, "durable_running_turn_states", None)

    async def running_states(ids: list[str]) -> dict[str, dict[str, Any]]:
        if callable(durable_running_many):
            result = await durable_running_many(ids, session=session)
            return result if isinstance(result, dict) else {}
        return {
            conversation_id: state
            for conversation_id in ids
            if scheduler is not None
            and (state := scheduler.running_turn_state(conversation_id)) is not None
        }

    states = await running_states(conversation_ids)
    active_ids = {conversation_id for conversation_id, state in states.items() if state is not None}
    links = await list_managed_conversation_links_for_targets(
        session, conversation_ids, user_email=user_email
    )
    for conversation_id, link in links.items():
        projection = project_managed_conversation_state(
            link, scheduler_active_turn_id=(states.get(conversation_id) or {}).get("turn_id")
        )
        if projection.turn_state in {"running", "queued", "waiting"}:
            active_ids.add(conversation_id)

    background = await _background_work_projection(
        session,
        user_email=user_email,
        generated_at=datetime.now(UTC),
        scheduler_running_turn_states=running_states,
        background_shells=background_shells,
    )
    for item in background.items:
        if item.kind == "task":
            running = item.status in {"queued", "ready", "running"}
        elif item.kind == "managed_conversation":
            running = item.status in {"running", "queued"}
        else:
            running = item.status not in {
                "complete",
                "completed",
                "error",
                "failed",
                "cancelled",
                "killed",
                "interrupted",
                "idle",
            }
        if running:
            active_ids.add(item.controller_conversation_id)
    return active_ids.intersection(conversation_ids)


async def _require_mutable_conversation(
    request: Request,
    conversation_id: str,
    *,
    allow_managed_conversation: bool = False,
) -> Any:
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
    if row is None or row.status == "deleted":
        raise api_exception(404, "not_found", "Conversation not found")
    require_resource_owner(request, row.user_email)
    if row.status == "archived":
        raise api_exception(409, "conflict", "Conversation is not active")
    if is_document_chat(row):
        raise api_exception(409, "managed_conversation_read_only", DOCUMENT_CHAT_READ_ONLY)
    if row.context_type in _MANAGED_CONVERSATION_CONTEXT_TYPES and not allow_managed_conversation:
        raise api_exception(
            409,
            "managed_conversation_read_only",
            "Managed conversations are read-only from the target chat; use managed actions from the controller conversation.",
        )
    async with request.app.state.session_factory() as session:
        agent = await get_agent(session, row.agent_id)
    if agent is None:
        raise api_exception(404, "not_found", "Agent not found")
    await check_agent_access(request, agent, required="use", project_id=row.project_id)
    return user


def _queued_messages_response(messages: list[dict[str, Any]]) -> QueuedMessagesResponse:
    items = [QueuedMessageResponse.model_validate(item) for item in messages]
    return QueuedMessagesResponse(messages=items, queued_count=len(items))


def _agent_direct_sort_key(item: AgentDirectChatResponse) -> datetime:
    return (
        item.conversation.last_message_at
        or item.conversation.updated_at
        or item.conversation.created_at
        or datetime.min.replace(tzinfo=UTC)
    )


async def _conversation_page_projection(
    request: Request,
    *,
    user_email: str,
    cursor: str | None = None,
    limit: int,
    context_type: str | None = None,
    context_types: list[str] | None = None,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    project_id: str | None = None,
    status: str = "active",
    include_agent_direct: bool = False,
    changed_since: datetime | None = None,
    title_query: str | None = None,
    include_attention_actions: bool = False,
    waiting_candidates: bool = False,
    topic_only: bool = False,
    include_shared: bool = False,
    session: AsyncSession | None = None,
) -> CursorPage[ConversationResponse]:
    cursor_payload = decode_cursor(cursor)
    cursor_scope = {
        "q": (title_query or "").strip().casefold(),
        "project_id": project_id or "",
        "status": status,
        "context_types": sorted(context_types or ([context_type] if context_type else [])),
        "agent_ids": sorted(agent_ids or ([agent_id] if agent_id else [])),
        "include_agent_direct": include_agent_direct,
        "include_attention_actions": include_attention_actions,
        **({"waiting_candidates": True} if waiting_candidates else {}),
        **({"topic_only": True} if topic_only else {}),
        **({"include_shared": True} if include_shared else {}),
    }
    if cursor_payload is not None and cursor_payload.get("scope") != cursor_scope:
        raise api_exception(400, "invalid_cursor", "Cursor does not match the current filters")
    cursor_id = str(cursor_payload.get("id", "")) if cursor_payload is not None else None
    async with (
        nullcontext(session) if session is not None else request.app.state.session_factory()
    ) as session:
        rows = await list_conversations(
            session,
            user_email,
            context_type=context_type,
            context_types=context_types,
            agent_id=agent_id,
            agent_ids=agent_ids,
            project_id=project_id,
            status=status,
            include_agent_direct=include_agent_direct,
            cursor_id=cursor_id,
            changed_since=changed_since,
            title_query=title_query,
            waiting_candidates=waiting_candidates,
            topic_only=topic_only,
            include_shared=include_shared,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        active_turn_states = await _conversation_running_turn_states(request, session, page_rows)
        items = await conversation_list_summaries(
            session,
            page_rows,
            user_email=user_email,
            can_mutate=require_current_user(request).role != "viewer",
            active_turn_states=active_turn_states,
            include_attention_actions=include_attention_actions,
        )
    next_cursor = (
        encode_cursor({"id": items[-1].conversation_id, "scope": cursor_scope})
        if has_more and items
        else None
    )
    return CursorPage(items=items, cursor=next_cursor, has_more=has_more)


def _is_openable_chat_conversation(
    conversation: Any,
    *,
    user_email: str,
    agent_id: str,
    context_type: str,
    agent_profile_id: str | None = None,
) -> bool:
    platform_data = conversation.context_data or {}
    return (
        conversation.user_email == user_email
        and conversation.agent_id == agent_id
        and (agent_profile_id is None or conversation.agent_profile_id == agent_profile_id)
        and conversation.status == "active"
        and conversation.context_type == context_type
        and platform_data.get("kind") != "agent_direct"
    )


def _chat_last_opened_scope_key(
    *,
    agent_id: str,
    context_type: str,
    agent_profile_id: str | None,
) -> str:
    return f"{agent_id}\x1f{agent_profile_id or ''}\x1f{context_type}"


def _chat_last_opened_state_key(
    *,
    agent_id: str,
    context_type: str,
    agent_profile_id: str | None,
) -> str:
    return (
        f"{_CHAT_LAST_OPENED_UI_STATE_PREFIX}:"
        f"{_chat_last_opened_scope_key(agent_id=agent_id, context_type=context_type, agent_profile_id=agent_profile_id)}"
    )


@dataclass(frozen=True)
class _ChatLastOpenedCandidate:
    conversation_id: str
    opened_at: datetime | None
    order: int


def _parse_chat_last_opened_at(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _chat_last_opened_conversation_id(state: dict[str, Any] | None) -> str | None:
    if not state:
        return None
    conversation_id = state.get("conversation_id")
    return conversation_id if isinstance(conversation_id, str) and conversation_id else None


def _chat_last_opened_candidate_sort_key(
    candidate: _ChatLastOpenedCandidate,
) -> tuple[bool, datetime, int]:
    return (
        candidate.opened_at is not None,
        candidate.opened_at or datetime.min.replace(tzinfo=UTC),
        -candidate.order,
    )


def _chat_last_opened_candidates(
    *,
    persisted_state: dict[str, Any] | None,
    payload: ConversationOpenRequest,
) -> list[_ChatLastOpenedCandidate]:
    by_conversation_id: dict[str, _ChatLastOpenedCandidate] = {}
    order = 0

    def add_candidate(conversation_id: str, opened_at: datetime | None) -> None:
        nonlocal order
        normalized_id = conversation_id.strip()
        if not normalized_id:
            return
        candidate = _ChatLastOpenedCandidate(
            conversation_id=normalized_id,
            opened_at=opened_at,
            order=order,
        )
        order += 1
        existing = by_conversation_id.get(normalized_id)
        if existing is None or _chat_last_opened_candidate_sort_key(
            candidate
        ) > _chat_last_opened_candidate_sort_key(existing):
            by_conversation_id[normalized_id] = candidate

    persisted_conversation_id = _chat_last_opened_conversation_id(persisted_state)
    if persisted_conversation_id:
        add_candidate(
            persisted_conversation_id,
            _parse_chat_last_opened_at((persisted_state or {}).get("opened_at")),
        )

    for candidate in payload.candidate_conversations:
        add_candidate(candidate.conversation_id, _parse_chat_last_opened_at(candidate.opened_at))

    for conversation_id in payload.candidate_conversation_ids:
        add_candidate(conversation_id, None)

    return sorted(
        by_conversation_id.values(),
        key=_chat_last_opened_candidate_sort_key,
        reverse=True,
    )


async def _remember_chat_last_opened(
    session: AsyncSession,
    *,
    user_email: str,
    agent_id: str,
    context_type: str,
    agent_profile_id: str | None,
    conversation_id: str,
    opened_at: datetime | None = None,
) -> None:
    opened_at = opened_at or datetime.now(UTC)
    state_value = {
        "conversation_id": conversation_id,
        "agent_id": agent_id,
        "agent_profile_id": agent_profile_id,
        "context_type": context_type,
        "opened_at": opened_at.isoformat(),
    }
    scope_keys = [
        _chat_last_opened_state_key(
            agent_id=agent_id,
            context_type=context_type,
            agent_profile_id=agent_profile_id,
        )
    ]
    if agent_profile_id is not None:
        scope_keys.append(
            _chat_last_opened_state_key(
                agent_id=agent_id,
                context_type=context_type,
                agent_profile_id=None,
            )
        )
    for scope_key in scope_keys:
        await upsert_user_ui_state(session, user_email, scope_key, state_value)
    # Also write the agent-agnostic global key so PWA cold-starts can restore
    # the last-opened conversation regardless of which agent is selected at
    # launch. The global record carries agent_id so open_conversation can
    # derive the correct agent from the conversation.
    await upsert_user_ui_state(session, user_email, _CHAT_LAST_OPENED_GLOBAL_STATE_KEY, state_value)


async def _agent_direct_chat_projection(
    request: Request,
    *,
    user_email: str,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    status: str = "active",
    changed_since: datetime | None = None,
    session: AsyncSession | None = None,
) -> list[AgentDirectChatResponse]:
    turn_scheduler = getattr(request.app.state, "turn_scheduler", None)
    async with (
        nullcontext(session) if session is not None else request.app.state.session_factory()
    ) as session:
        rows = await list_agent_direct_chat_rows(
            session,
            user_email,
            agent_ids=_filter_values(agent_id, agent_ids),
            changed_since=changed_since,
        )
        from cognis.core.app_contact_access import list_app_contact_agents

        known_agents = {agent.agent_id for agent, _conversation in rows}
        contact_filter = _filter_values(agent_id, agent_ids)
        contacts = await list_app_contact_agents(session, user_email)
        if changed_since is not None and contacts:
            # An unchanged main chat still takes precedence in a sidebar delta.
            known_agents.update(
                agent.agent_id
                for agent, _conversation in await list_agent_direct_chat_rows(
                    session, user_email, agent_ids=[agent.agent_id for agent, _ in contacts]
                )
            )
        rows.extend(
            (agent, conversation)
            for agent, conversation in contacts
            if agent.agent_id not in known_agents
            and (not contact_filter or agent.agent_id in contact_filter)
        )
        active_sessions, pending_notifications = await _conversation_attention_context(
            session,
            [conversation for _agent, conversation in rows],
            user_email,
        )
        conversation_ids = [conversation.conversation_id for _agent, conversation in rows]
        durable_running_many = (
            getattr(turn_scheduler, "durable_running_turn_states", None)
            if turn_scheduler is not None
            else None
        )
        if callable(durable_running_many):
            active_turn_states = await durable_running_many(conversation_ids, session=session)
        elif turn_scheduler is not None:
            active_turn_states = {
                conversation_id: turn_scheduler.running_turn_state(conversation_id)
                for conversation_id in conversation_ids
            }
        else:
            active_turn_states = {conversation_id: None for conversation_id in conversation_ids}
        active_conversations = [
            conversation
            for _agent, conversation in rows
            if active_turn_states.get(conversation.conversation_id) is not None
        ]
        todo_snapshots = await list_conversation_todos_by_conversation(
            session,
            [conversation.conversation_id for conversation in active_conversations],
        )
        conversation_states = await snapshots_for_conversations(
            session,
            user_email=user_email,
            conversations=active_conversations,
            running_turn_states=active_turn_states,
            active_sessions=active_sessions,
            conversation_todos=todo_snapshots,
        )

    responses: list[AgentDirectChatResponse] = []
    for agent, conversation in rows:
        if status == "active" and conversation.status != "active":
            continue
        if status == "archived" and conversation.status != "archived":
            continue
        if status == "starred" and not conversation.starred_at:
            continue
        active_turn_state = active_turn_states.get(conversation.conversation_id)
        responses.append(
            AgentDirectChatResponse(
                agent=(
                    contact_agent_response(agent, conversation)
                    if app_contact_binding_id(conversation)
                    else agent_to_response(agent)
                ),
                conversation=conversation_to_response(
                    conversation,
                    has_active_turn=active_turn_state is not None,
                    active_session=(
                        active_sessions.get(conversation.active_session_id)
                        if conversation.active_session_id
                        else None
                    ),
                    active_turn_state=active_turn_state,
                    pending_notification_types=pending_notifications.get(
                        conversation.conversation_id,
                        [],
                    ),
                    conversation_state=conversation_states.get(conversation.conversation_id),
                ),
            )
        )

    responses.sort(key=_agent_direct_sort_key, reverse=True)
    return responses


async def _hydrate_event_attachments(
    request: Request,
    events: list[dict[str, Any]],
    *,
    conversation_id: str | None = None,
    session_id: str | None = None,
) -> None:
    artifact_store = request.app.state.artifact_store
    current_user = require_current_user(request)
    attachment_groups: list[list[Any]] = []
    event_data: list[dict[str, Any]] = []
    for event in events:
        data = event.get("data") if isinstance(event, dict) else None
        attachments = data.get("attachments") if isinstance(data, dict) else None
        if not isinstance(attachments, list):
            continue
        attachment_groups.append(attachments)
        event_data.append(cast(dict[str, Any], data))
    if not attachment_groups:
        return
    hydrated_groups = await hydrate_attachment_ref_groups(
        request.app.state.session_factory,
        artifact_store,
        attachment_groups,
        owner_email=current_user.email,
        conversation_id=conversation_id,
        session_id=session_id,
    )
    for data, hydrated in zip(event_data, hydrated_groups, strict=True):
        data["attachments"] = hydrated


router = APIRouter(prefix="/api/v1/conversations", tags=["conversations"])


@router.get(
    "/{conversation_id}/background-commands/{shell_id}",
    response_model=BackgroundCommandDetailResponse,
)
async def background_command_detail(
    request: Request, conversation_id: str, shell_id: str
) -> BackgroundCommandDetailResponse:
    """Read bounded executor-owned command details for the conversation author."""
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
    row = _require_visible_conversation(request, row)
    shells = await _active_background_shells(
        request, user_email=row.user_email, include_completed=True
    )
    for shell in shells:
        if (
            shell.get("shell_id") == shell_id
            and shell.get("conversation_id") == conversation_id
            and shell.get("executor_id") == row.active_executor_id
        ):
            return BackgroundCommandDetailResponse.model_validate(shell)
    raise api_exception(404, "not_found", "Background command is no longer available")


@router.post(
    "/{conversation_id}/background-work/{kind}/{work_id}/{action}",
    response_model=BackgroundWorkActionResponse,
)
async def background_work_action(
    request: Request, conversation_id: str, kind: str, work_id: str, action: str
) -> BackgroundWorkActionResponse:
    """Apply an Ongoing-work control for the conversation owner."""
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    control: BackgroundWorkControl = request.app.state.background_work_control
    try:
        result = await control.perform_background_work_action(
            kind,
            work_id,
            action,
            user_email=user.email,
            conversation_id=conversation_id,
        )
    except BackgroundWorkActionError as exc:
        raise api_exception(exc.status_code, exc.code, exc.message) from exc
    return BackgroundWorkActionResponse.model_validate(
        {"kind": kind, "work_id": work_id, "action": action, "status": result.status}
    )


@router.get("", response_model=CursorPage[ConversationResponse])
async def conversation_list(
    request: Request,
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    context_type: str | None = Query(default=None),
    context_types: list[str] | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    agent_ids: list[str] | None = Query(default=None),
    project_id: str | None = Query(default=None),
    status: str = Query(default="active", pattern="^(active|starred|archived|all|task)$"),
    include_agent_direct: bool = Query(default=False),
    q: str | None = Query(default=None, max_length=200),
    include_shared: bool = Query(default=False),
    include_attention_actions: bool = Query(default=False),
) -> CursorPage[ConversationResponse]:
    user = require_current_user(request)
    context_filter = _filter_values(context_type, context_types)
    agent_filter = _filter_values(agent_id, agent_ids)
    return await _conversation_page_projection(
        request,
        user_email=user.email,
        cursor=cursor,
        limit=limit,
        context_types=context_filter,
        agent_ids=agent_filter,
        project_id=project_id,
        status=status,
        include_agent_direct=include_agent_direct,
        title_query=q,
        include_shared=include_shared,
        include_attention_actions=include_attention_actions,
    )


@router.get("/waiting", response_model=WaitingConversationPage)
async def waiting_conversations(
    request: Request,
    cursor: str | None = None,
    limit: int = Query(default=100, ge=1, le=100),
    context_type: str | None = Query(default=None),
    context_types: list[str] | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    agent_ids: list[str] | None = Query(default=None),
    project_id: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=200),
) -> WaitingConversationPage:
    """Page Waiting candidates independently of ordinary conversation history."""
    user = require_current_user(request)
    selected_contexts = _filter_values(context_type, context_types)
    topic_only = not selected_contexts or set(selected_contexts) == {"web"}
    activity_complete = True
    try:
        background_shells = await _active_background_shells(
            request, user_email=user.email, require_complete=True
        )
    except Exception as exc:
        # Optional executor telemetry cannot invalidate unread/attention data.
        # Keep the uncertainty explicit so clients retain last-known activity.
        background_shells = []
        activity_complete = False
        logger.debug(
            "waiting: executor activity unavailable",
            extra={"extra_data": {"error_type": type(exc).__name__}},
        )
    page = await _conversation_page_projection(
        request,
        user_email=user.email,
        cursor=cursor,
        limit=limit,
        context_types=selected_contexts,
        agent_ids=_filter_values(agent_id, agent_ids),
        project_id=project_id,
        include_agent_direct=False,
        include_attention_actions=True,
        title_query=q,
        waiting_candidates=True,
        topic_only=topic_only,
    )
    async with request.app.state.session_factory() as session:
        active_ids = await sidebar_active_conversation_ids(
            request,
            session,
            user_email=user.email,
            conversation_ids=[item.conversation_id for item in page.items],
            background_shells=background_shells,
        )
    return WaitingConversationPage(
        conversations=page,
        active_conversation_ids=sorted(active_ids),
        activity_complete=activity_complete,
    )


@router.get("/context-types", response_model=list[str])
async def conversation_context_types(
    request: Request,
    status: str = Query(default="active", pattern="^(active|starred|archived|all|task)$"),
) -> list[str]:
    """Return distinct conversation context types for sidebar filters."""

    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        return await list_conversation_context_types(
            session,
            user.email,
            status=status,
            include_agent_direct=False,
        )


@router.get("/agent-direct", response_model=list[AgentDirectChatResponse])
async def agent_direct_chats(
    request: Request,
    agent_id: str | None = Query(default=None),
    agent_ids: list[str] | None = Query(default=None),
    status: str = Query(default="active", pattern="^(active|starred|archived|all|task)$"),
) -> list[AgentDirectChatResponse]:
    """Return sticky web direct chats for visible primary agents."""

    user = require_current_user(request)
    return await _agent_direct_chat_projection(
        request,
        user_email=user.email,
        agent_ids=_filter_values(agent_id, agent_ids),
        status=status,
    )


async def _request_background_work(
    request: Request,
    session: AsyncSession,
    *,
    user_email: str,
    generated_at: datetime,
    background_shells: list[dict[str, Any]],
) -> BackgroundWorkProjectionResponse:
    scheduler = request.app.state.turn_scheduler
    durable_running_many = getattr(scheduler, "durable_running_turn_states", None)

    async def running_states(conversation_ids: list[str]) -> dict[str, dict[str, Any]]:
        if callable(durable_running_many):
            result = await durable_running_many(conversation_ids, session=session)
            return result if isinstance(result, dict) else {}
        return {
            conversation_id: state
            for conversation_id in conversation_ids
            if (state := scheduler.running_turn_state(conversation_id)) is not None
        }

    return await _background_work_projection(
        session,
        user_email=user_email,
        generated_at=generated_at,
        scheduler_running_turn_states=running_states,
        background_shells=background_shells,
    )


@router.get("/background-work", response_model=BackgroundWorkReadResponse)
async def background_work_read(
    request: Request,
    include_agent_direct: bool = Query(default=False),
) -> BackgroundWorkReadResponse:
    """Read current-user work and optional authorized homes, never history."""
    user = require_current_user(request)
    generated_at = datetime.now(UTC)
    complete = True
    try:
        shells = await _active_background_shells(
            request, user_email=user.email, require_complete=True
        )
    except Exception:
        shells = []
        complete = False
        logger.debug("background work: executor activity unavailable", exc_info=True)
    async with read_snapshot(request.app.state.session_factory) as session:
        work = await _request_background_work(
            request,
            session,
            user_email=user.email,
            generated_at=generated_at,
            background_shells=shells,
        )
        homes = (
            await _agent_direct_chat_projection(request, user_email=user.email, session=session)
            if include_agent_direct
            else []
        )
    return BackgroundWorkReadResponse(
        background_work=work,
        background_work_changed=complete,
        agent_direct_chats=homes,
    )


async def _build_sidebar_projection(
    request: Request,
    *,
    cursor: str | None = None,
    limit: int = 50,
    changed_since: datetime | None = None,
    context_type: str | None = None,
    context_types: list[str] | None = None,
    agent_id: str | None = None,
    agent_ids: list[str] | None = None,
    project_id: str | None = None,
    status: str = "active",
    sidebar_revision: str | None = None,
    include_shared: bool = False,
) -> SidebarProjectionResponse:
    user = require_current_user(request)
    sync_timestamp = datetime.now(UTC)
    context_filter = _filter_values(context_type, context_types)
    agent_filter = _filter_values(agent_id, agent_ids)
    # Executor-local state is not revision-governed. Do not hold a database
    # snapshot across RPC or require activity to stop to finish a read.
    background_work_changed = True
    try:
        background_shells = await _active_background_shells(
            request, user_email=user.email, require_complete=True
        )
    except Exception:
        logger.debug("sidebar: background work unavailable", exc_info=True)
        background_shells = []
        background_work_changed = False
    async with read_snapshot(request.app.state.session_factory) as session:
        current_revision = await read_live_work_revision(session, user.email)
        requested_revision = (
            int(sidebar_revision)
            if sidebar_revision is not None and sidebar_revision.isdecimal()
            else None
        )
        # Other owners' membership/visibility changes are not covered by our
        # revision. Shared listings always replace their authorized snapshot.
        is_delta = (
            not include_shared
            and changed_since is not None
            and requested_revision == current_revision
        )
        effective_changed_since = changed_since if is_delta else None
        agents = (
            []
            if is_delta
            else [
                agent_to_response(agent)
                for agent in await request.app.state.agent_registry.list_all(
                    owner_email=user.email,
                    include_hidden=False,
                    include_system=True,
                    include_disabled=False,
                    include_project_shared=True,
                    session=session,
                )
            ]
        )
        if not is_delta:
            from cognis.core.app_contact_access import list_app_contact_agents

            known_ids = {agent.agent_id for agent in agents}
            agents.extend(
                contact_agent_response(agent, conversation)
                for agent, conversation in await list_app_contact_agents(session, user.email)
                if agent.agent_id not in known_ids
            )
        conversations = await _conversation_page_projection(
            request,
            user_email=user.email,
            cursor=cursor,
            limit=limit,
            context_types=context_filter,
            agent_ids=agent_filter,
            project_id=project_id,
            status=status,
            include_agent_direct=False,
            changed_since=effective_changed_since,
            include_shared=include_shared,
            session=session,
        )
        direct_chats = (
            await _agent_direct_chat_projection(
                request,
                user_email=user.email,
                agent_ids=agent_filter,
                status="active",
                changed_since=effective_changed_since,
                session=session,
            )
            if not project_id and (context_filter is None or "web" in context_filter)
            else []
        )
        resolved_context_types = (
            []
            if is_delta
            else await list_conversation_context_types(
                session,
                user.email,
                status=status,
                include_agent_direct=False,
            )
        )
        removed_conversation_ids = (
            await list_sidebar_tombstone_conversation_ids(
                session,
                user.email,
                changed_since=effective_changed_since,
                context_types=context_filter,
                agent_ids=agent_filter,
                project_id=project_id,
                status=status,
                include_agent_direct=True,
            )
            if effective_changed_since is not None
            else []
        )
        # Executor-local shell state has no durable revision. Always replace
        # this projection so a transition to zero active shells clears stale UI.
        background_work = await _request_background_work(
            request,
            session,
            user_email=user.email,
            generated_at=sync_timestamp,
            background_shells=background_shells,
        )
        metadata_changed = (
            await sidebar_metadata_changed_since(
                session,
                user_email=user.email,
                changed_since=effective_changed_since,
                status=status,
            )
            if effective_changed_since is not None
            else False
        )
    return SidebarProjectionResponse(
        agents=[] if is_delta else agents,
        agent_direct_chats=direct_chats,
        conversations=conversations,
        context_types=resolved_context_types,
        removed_conversation_ids=removed_conversation_ids,
        full_resync_required=is_delta and (conversations.has_more or metadata_changed),
        is_delta=is_delta,
        sync_timestamp=sync_timestamp,
        sidebar_revision=str(current_revision),
        background_work=background_work,
        background_work_changed=background_work_changed,
    )


@router.get("/sidebar", response_model=SidebarProjectionResponse)
async def sidebar_projection(
    request: Request,
    cursor: str | None = None,
    include_shared: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=100),
    changed_since: datetime | None = Query(default=None),
    sidebar_revision: str | None = Query(default=None, pattern=r"^\d+$"),
    context_type: str | None = Query(default=None),
    context_types: list[str] | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    agent_ids: list[str] | None = Query(default=None),
    project_id: str | None = Query(default=None),
    status: str = Query(default="active", pattern="^(active|starred|archived|all|task)$"),
) -> SidebarProjectionResponse:
    """Return a database snapshot without waiting for owner-wide quiescence."""
    return await _build_sidebar_projection(
        request,
        cursor=cursor,
        include_shared=include_shared,
        limit=limit,
        changed_since=changed_since,
        sidebar_revision=sidebar_revision,
        context_type=context_type,
        context_types=context_types,
        agent_id=agent_id,
        agent_ids=agent_ids,
        project_id=project_id,
        status=status,
    )


@router.post("/open", response_model=ConversationResponse)
async def open_conversation(
    request: Request,
    payload: ConversationOpenRequest,
) -> ConversationResponse:
    """Resolve the best chat conversation to open for the selected agent/channel.

    Browser-local last-opened IDs are treated only as ordered hints. The server
    validates each hint against ownership, selected agent, context, active
    status, and direct-chat exclusion before falling back to latest/create.
    """
    user = require_current_user(request)
    context_type = payload.context_type or "web"
    async with request.app.state.session_factory() as session:
        agent = await get_agent(session, payload.agent_id)
        if agent is None:
            raise api_exception(404, "not_found", "Agent not found")
        await check_agent_access(request, agent, required="use")
        agent_definition = _agent_definition_from_row(agent)
        try:
            resolve_agent_profile(agent_definition, payload.agent_profile_id, source="api")
        except ValueError as exc:
            raise api_exception(400, "invalid_agent_profile", str(exc)) from exc

        async def return_opened(conversation: Any) -> ConversationResponse:
            if user.role != "viewer":
                await _remember_chat_last_opened(
                    session,
                    user_email=user.email,
                    agent_id=payload.agent_id,
                    context_type=context_type,
                    agent_profile_id=payload.agent_profile_id,
                    conversation_id=conversation.conversation_id,
                    opened_at=datetime.now(UTC),
                )
                await session.commit()
            return await _conversation_response(
                request,
                conversation,
                include_state=payload.include_state,
            )

        persisted_state_key = _chat_last_opened_state_key(
            agent_id=payload.agent_id,
            context_type=context_type,
            agent_profile_id=payload.agent_profile_id,
        )
        persisted_state = await get_user_ui_state_value(
            session,
            user.email,
            persisted_state_key,
        )
        candidate_conversations = _chat_last_opened_candidates(
            persisted_state=persisted_state,
            payload=payload,
        )

        for candidate_hint in candidate_conversations[:10]:
            candidate = await get_conversation(session, candidate_hint.conversation_id)
            if candidate is None:
                continue
            if _is_openable_chat_conversation(
                candidate,
                user_email=user.email,
                agent_id=payload.agent_id,
                context_type=context_type,
                agent_profile_id=payload.agent_profile_id,
            ):
                return await return_opened(candidate)

        # Global last-opened fallback: if no agent-scoped candidate validated,
        # check the agent-agnostic global key. This handles the common PWA
        # cold-start case where the selected agent at launch differs from the
        # agent of the genuinely last-opened conversation (e.g. the user has
        # multiple agents and the PWA always falls back to the first primary).
        # We validate ownership, active status, and context_type but allow any
        # agent so the conversation-first restore works correctly.
        #
        # Skip when the request targets a specific agent profile — the global
        # key does not track profiles, so restoring a conversation from a
        # different profile would be incorrect and would overwrite the
        # profile-specific last-opened state.
        if payload.agent_profile_id is None:
            global_state = await get_user_ui_state_value(
                session, user.email, _CHAT_LAST_OPENED_GLOBAL_STATE_KEY
            )
            global_conversation_id = _chat_last_opened_conversation_id(global_state)
            if global_conversation_id:
                global_candidate = await get_conversation(session, global_conversation_id)
                if global_candidate is not None and _is_openable_chat_conversation(
                    global_candidate,
                    user_email=user.email,
                    agent_id=global_candidate.agent_id,
                    context_type=context_type,
                    agent_profile_id=None,
                ):
                    # Record under the conversation's actual agent so subsequent
                    # agent-scoped lookups find it correctly.
                    if user.role != "viewer":
                        await _remember_chat_last_opened(
                            session,
                            user_email=user.email,
                            agent_id=global_candidate.agent_id,
                            context_type=context_type,
                            agent_profile_id=None,
                            conversation_id=global_candidate.conversation_id,
                            opened_at=datetime.now(UTC),
                        )
                        await session.commit()
                    return await _conversation_response(
                        request,
                        global_candidate,
                        include_state=payload.include_state,
                    )

        fallback_rows = await list_conversations(
            session,
            user.email,
            context_type=context_type,
            agent_id=payload.agent_id,
            status="active",
            include_agent_direct=False,
            limit=1 if payload.agent_profile_id is None else None,
        )
        for existing in fallback_rows:
            if _is_openable_chat_conversation(
                existing,
                user_email=user.email,
                agent_id=payload.agent_id,
                context_type=context_type,
                agent_profile_id=payload.agent_profile_id,
            ):
                return await return_opened(existing)

    forbid_mutation_for_viewer(request)
    context_ref = f"{context_type}:user:{user.email}:default"
    conversation = await request.app.state.session_manager.create_conversation(
        user_email=user.email,
        agent_id=payload.agent_id,
        agent_profile_id=payload.agent_profile_id,
        agent_profile_mode=payload.agent_profile_mode,
        context=ConversationContext(
            type=context_type,
            ref=context_ref,
            platform_data={},
            memory_labels={},
        ),
    )
    async with request.app.state.session_factory() as session:
        await _remember_chat_last_opened(
            session,
            user_email=user.email,
            agent_id=payload.agent_id,
            context_type=context_type,
            agent_profile_id=payload.agent_profile_id,
            conversation_id=conversation.conversation_id,
            opened_at=datetime.now(UTC),
        )
        await session.commit()
    await _emit_sidebar_conversation_upsert(request, conversation.conversation_id)
    return await _conversation_response(
        request,
        conversation,
        include_state=payload.include_state,
    )


@router.post("/resolve", response_model=ConversationResponse)
async def resolve_conversation(
    request: Request,
    payload: ConversationResolveRequest,
) -> ConversationResponse:
    """Find an existing conversation for the given agent and context type, or create one.

    This is the "persistent channel" endpoint: the web UI calls it to ensure
    there is always a default conversation for a given agent.
    """
    forbid_mutation_for_viewer(request)
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        agent = await get_agent(session, payload.agent_id)
        if agent is None:
            raise api_exception(404, "not_found", "Agent not found")
        await check_agent_access(request, agent, required="use")
        agent_definition = _agent_definition_from_row(agent)
        try:
            resolve_agent_profile(agent_definition, payload.agent_profile_id, source="api")
        except ValueError as exc:
            raise api_exception(400, "invalid_agent_profile", str(exc)) from exc
        if payload.scope == "agent_direct":
            if payload.context_type != "web":
                raise api_exception(
                    400,
                    "invalid_request",
                    "Agent direct conversations are only supported for web context.",
                )
            existing = None
        else:
            existing = await get_latest_active_conversation_for_agent(
                session,
                user.email,
                payload.agent_id,
                context_type=payload.context_type,
            )
    if existing is not None:
        return await _conversation_response(request, existing)
    if payload.scope == "agent_direct":
        conversation = (
            await request.app.state.session_manager.get_or_create_agent_direct_conversation(
                user_email=user.email,
                agent_id=payload.agent_id,
                agent_profile_id=payload.agent_profile_id,
                agent_profile_explicit=(
                    payload.agent_profile_id is not None or payload.agent_profile_mode == "default"
                ),
                agent_profile_mode=payload.agent_profile_mode,
            )
        )
    else:
        context_ref = f"{payload.context_type}:user:{user.email}:default"
        conversation = await request.app.state.session_manager.create_conversation(
            user_email=user.email,
            agent_id=payload.agent_id,
            agent_profile_id=payload.agent_profile_id,
            agent_profile_mode=payload.agent_profile_mode,
            context=ConversationContext(
                type=payload.context_type,
                ref=context_ref,
                platform_data={},
                memory_labels={},
            ),
            title=None,
            title_source="unset",
        )
    await _emit_sidebar_conversation_upsert(request, conversation.conversation_id)
    return await _conversation_response(request, conversation)


@router.post("", response_model=ConversationResponse)
async def create_conversation(
    request: Request,
    payload: ConversationCreateRequest,
) -> ConversationResponse:
    forbid_mutation_for_viewer(request)
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        agent = await get_agent(session, payload.agent_id)
        if agent is None:
            raise api_exception(404, "not_found", "Agent not found")
        context_probe = ConversationContext(
            type=payload.context.type,
            ref=payload.context.ref,
            platform_data=payload.context.platform_data,
        )
        refusal = project_assignment_refusal(context_probe)
        project_id = payload.project_id
        if project_id is not None and refusal is not None:
            raise api_exception(409, "project_not_assignable", refusal)
        if project_id is None and refusal is None:
            project_id = await default_project_id_for_new_topic(
                session, agent_id=payload.agent_id, user_email=user.email
            )
        await check_agent_access(request, agent, required="use", project_id=project_id)
        agent_definition = _agent_definition_from_row(agent)
        try:
            resolve_agent_profile(agent_definition, payload.agent_profile_id, source="api")
        except ValueError as exc:
            raise api_exception(400, "invalid_agent_profile", str(exc)) from exc
    await _validate_project_access(request, project_id)
    conversation = await request.app.state.session_manager.create_conversation(
        user_email=user.email,
        agent_id=payload.agent_id,
        agent_profile_id=payload.agent_profile_id,
        context=ConversationContext(
            type=payload.context.type,
            ref=payload.context.ref,
            platform_data=payload.context.platform_data,
            memory_labels=payload.context.memory_labels,
        ),
        title=payload.title,
        title_source="manual" if payload.title else "unset",
        project_id=project_id,
        visibility=payload.visibility or "project",
        agent_profile_mode=payload.agent_profile_mode,
    )
    await _emit_sidebar_conversation_upsert(request, conversation.conversation_id)
    return await _conversation_response(request, conversation)


@router.post("/{conversation_id}/handoff-links", response_model=HandoffLinkResponse)
async def link_handoff_recipient(
    request: Request,
    conversation_id: str,
    payload: HandoffLinkRequest,
) -> HandoffLinkResponse:
    """Persist a source-card link only after the recipient actually exists."""
    await _require_mutable_conversation(request, conversation_id)
    async with request.app.state.session_factory() as db:
        source = await get_conversation(db, conversation_id)
        recipient = await get_conversation(db, payload.recipient_conversation_id)
        session = await get_session_row(db, payload.source_session_id)
        source_agent = await get_agent(db, source.agent_id) if source else None
    source = _require_visible_conversation(request, source)
    recipient = _require_visible_conversation(request, recipient)
    require_resource_owner(request, recipient.user_email)
    if session is None or session.conversation_id != conversation_id:
        raise api_exception(404, "not_found", "Handoff session not found")
    if source_agent is None:
        raise api_exception(404, "not_found", "Handoff agent not found")
    from cognis.core.session import _to_conversation_model, _to_session_model

    try:
        await request.app.state.handoff_service.link_recipient(
            _to_conversation_model(source),
            _to_session_model(session),
            event_seq=payload.source_event_seq,
            recipient_id=recipient.conversation_id,
            agent_owner_email=source_agent.owner_email,
        )
    except ValueError as exc:
        raise api_exception(404, "not_found", "Completed handoff not found") from exc
    return HandoffLinkResponse(ok=True)


@router.get("/{conversation_id}", response_model=ConversationResponse)
async def conversation_detail(
    request: Request,
    conversation_id: str,
    include_state: bool = Query(
        True,
        description=(
            "Include the legacy conversation_state snapshot. Chat v2 callers should "
            "disable this and use the canonical chat v2 snapshot endpoint instead."
        ),
    ),
    include_attention_actions: bool = Query(
        False,
        description="Include payload-free attention action summaries for dashboard reconciliation.",
    ),
) -> ConversationResponse:
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
    row = await _require_readable_conversation(request, row)
    if row.user_email != require_current_user(request).email:
        # Project readers get the shared conversation, never the author's
        # private runtime state, notifications, or pending actions.
        user = require_current_user(request)
        async with request.app.state.session_factory() as session:
            return await _shared_conversation_response(request, session, row, user.email)
    return await _conversation_response(
        request,
        row,
        include_state=include_state,
        include_attention_actions=include_attention_actions,
    )


@router.post("/{conversation_id}/opened", response_model=ConversationResponse)
async def remember_opened_conversation(
    request: Request,
    conversation_id: str,
) -> ConversationResponse:
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        row = await _require_readable_conversation(request, row)
        if row.user_email != user.email:
            return await _shared_conversation_response(request, session, row, user.email)
        if user.role != "viewer" and _is_openable_chat_conversation(
            row,
            user_email=user.email,
            agent_id=row.agent_id,
            context_type=row.context_type,
            agent_profile_id=row.agent_profile_id,
        ):
            await _remember_chat_last_opened(
                session,
                user_email=user.email,
                agent_id=row.agent_id,
                context_type=row.context_type,
                agent_profile_id=row.agent_profile_id,
                conversation_id=row.conversation_id,
                opened_at=datetime.now(UTC),
            )
            await session.commit()
    return await _conversation_response(request, row)


@router.get(
    "/{conversation_id}/title-suggestion", response_model=ConversationTitleSuggestionResponse
)
async def conversation_title_suggestion(
    request: Request,
    conversation_id: str,
) -> ConversationTitleSuggestionResponse:
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
    row = _require_visible_conversation(request, row)
    if row.title_source == "cognis" and row.title:
        return ConversationTitleSuggestionResponse(title=row.title, available=True)
    platform_data = row.context_data or {}
    suggestion = latest_intaris_title_from_platform_data(platform_data)
    if suggestion:
        generated_at = platform_data.get("intaris_latest_title_at")
        return ConversationTitleSuggestionResponse(
            title=suggestion,
            generated_at=generated_at if isinstance(generated_at, str) else None,
            available=True,
        )

    active_session_id = getattr(row, "active_session_id", None)
    if active_session_id:
        async with request.app.state.session_factory() as session:
            session_row = await get_session_row(session, active_session_id)
        if session_row is not None:
            try:
                intaris_sid = session_row.intaris_session_id or session_row.session_id
                intaris_session = await request.app.state.providers.guardrails.get_session(
                    intaris_sid
                )
                title = (intaris_session.title or "").strip()
                if title:
                    return ConversationTitleSuggestionResponse(title=title, available=True)
            except Exception:
                logger.debug(
                    "conversation: failed to fetch latest Intaris title suggestion",
                    extra={"extra_data": {"conversation_id": conversation_id}},
                    exc_info=True,
                )

    return ConversationTitleSuggestionResponse(
        available=False,
        reason="No title suggestion is available yet.",
    )


@router.patch("/{conversation_id}", response_model=ConversationResponse)
async def update_conversation(
    request: Request,
    conversation_id: str,
    payload: ConversationUpdateRequest,
) -> ConversationResponse:
    forbid_mutation_for_viewer(request)
    manager = request.app.state.session_manager
    if "step_profile_id" in payload.model_fields_set:
        await require_step_profile(request.app.state.step_profile_registry, payload.step_profile_id)
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        if row is None:
            raise api_exception(404, "not_found", "Conversation not found")
        require_resource_owner(request, row.user_email)
        if row.status == "deleted":
            raise api_exception(404, "not_found", "Conversation not found")
        if payload.archived is True:
            if await get_task_by_control_conversation_id(session, conversation_id) is not None:
                raise api_exception(
                    409,
                    "task_control_conversation_persistent",
                    "Task control conversations cannot be archived",
                )
            await manager.archive_conversation(conversation_id)
        elif payload.archived is False and row.status == "archived":
            row.status = "active"
        if payload.title is not None:
            row.title = payload.title
            row.title_source = "manual" if payload.title.strip() else "unset"
        if "project_id" in payload.model_fields_set and payload.project_id != row.project_id:
            # Project and visibility apply together so documents move only once.
            await _apply_conversation_project_change(
                request, session, row, payload.project_id, visibility=payload.visibility
            )
        elif payload.visibility is not None and payload.visibility != row.visibility:
            await change_conversation_visibility(session, row, visibility=payload.visibility)
        if "starred_at" in payload.model_fields_set:
            row.starred_at = payload.starred_at
        if "step_profile_id" in payload.model_fields_set:
            # Applies from the next turn; an explicit null clears it. A channel's
            # creation allowlist still bounds every turn whatever is set here.
            row.step_profile_id = payload.step_profile_id
        await session.commit()
        await session.refresh(row)
        active_session = (
            await get_session_row(session, row.active_session_id) if row.active_session_id else None
        )
        pending_notifications = (
            await list_pending_notification_types_by_conversation(
                session,
                row.user_email,
                [row.conversation_id],
            )
        ).get(row.conversation_id, [])
        active_turn_state = request.app.state.turn_scheduler.running_turn_state(row.conversation_id)
        response = conversation_to_response(
            row,
            has_active_turn=active_turn_state is not None,
            active_turn_state=active_turn_state,
            active_session=active_session,
            pending_notification_types=pending_notifications,
        )
        user = require_current_user(request)
        await enrich_conversation_identity(
            session, [response], user_email=user.email, can_mutate=user.role != "viewer"
        )
    await _emit_sidebar_conversation_upsert(request, conversation_id)
    return response


@router.post("/{conversation_id}/read", response_model=dict)
async def mark_read(request: Request, conversation_id: str) -> dict[str, bool]:
    """Acknowledge only the caller's read state, including authorized project readers."""
    user = require_current_user(request)
    payload: dict[str, Any] | None = None
    user_email: str | None = None
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        if row is None or row.status == "deleted":
            raise api_exception(404, "not_found", "Conversation not found")
        if not await can_read_conversation(session, row, user.email):
            raise api_exception(403, "forbidden", "Resource access denied")
        user_email = user.email
        if row.user_email == user.email:
            await mark_conversation_read(session, conversation_id)
            read_at = row.last_read_at
        else:
            read_at = await mark_shared_conversation_read(session, conversation_id, user.email)
        payload = {
            "type": "conversation_updated",
            "conversation_id": row.conversation_id,
            "has_unread": False,
            "last_read_at": utc_datetime(read_at).isoformat() if read_at else None,
            "last_message_at": (
                utc_datetime(row.last_message_at).isoformat() if row.last_message_at else None
            ),
        }
        await session.commit()
    if payload is not None:
        ws_manager = getattr(request.app.state, "ws_manager", None)
        send_to_user = getattr(ws_manager, "send_to_user", None)
        send_to_user_func = (
            cast(Callable[[str, dict[str, Any]], Awaitable[None]], send_to_user)
            if callable(send_to_user)
            else None
        )
        if send_to_user_func is not None and user_email is not None:
            try:
                await send_to_user_func(user_email, payload)
            except Exception:
                logger.warning(
                    "Failed to fan out conversation read state",
                    extra={
                        "extra_data": {"conversation_id": conversation_id, "user_email": user_email}
                    },
                    exc_info=True,
                )
    return {"ok": True}


async def _apply_conversation_project_change(
    request: Request,
    session: Any,
    row: Any,
    project_id: str | None,
    *,
    visibility: str | None = None,
) -> None:
    """Validate and apply an explicit project assignment change on ``row``."""

    try:
        await change_conversation_project(
            session,
            row,
            project_id=project_id,
            user_email=require_current_user(request).email,
            visibility=visibility,
        )
    except ProjectAssignmentError as exc:
        raise api_exception(exc.status_code, exc.code, str(exc)) from exc


async def _validate_project_access(request: Request, project_id: str | None) -> None:
    if project_id is None:
        return
    async with request.app.state.session_factory() as session:
        project = await get_project(session, project_id)
    if project is None or project.status != "active":
        raise api_exception(404, "not_found", "Project not found")
    await check_project_access(request, project, required="use")


async def _terminate_conversation_program_scope(
    request: Request,
    *,
    conversation_id: str,
    active_executor_id: str | None,
) -> None:
    executor = getattr(request.app.state.providers, "executor", None)
    terminate = getattr(executor, "terminate_program_scope", None)
    if not callable(terminate):
        return
    try:
        await terminate(
            conversation_id,
            executor_ids=[active_executor_id] if active_executor_id else None,
        )
    except Exception:
        logger.warning(
            "program runtime cleanup failed for deleted conversation",
            extra={"extra_data": {"conversation_id": conversation_id}},
            exc_info=True,
        )


@router.delete("/{conversation_id}", response_model=dict)
async def delete_conversation(request: Request, conversation_id: str) -> dict[str, bool]:
    forbid_mutation_for_viewer(request)
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
    if row is None:
        raise api_exception(404, "not_found", "Conversation not found")
    require_resource_owner(request, row.user_email)
    async with request.app.state.session_factory() as session:
        if await get_task_by_control_conversation_id(session, conversation_id) is not None:
            raise api_exception(
                409,
                "task_control_conversation_persistent",
                "Task control conversations cannot be deleted",
            )
    ok = await request.app.state.session_manager.soft_delete_conversation(conversation_id)
    if ok:
        await _terminate_conversation_program_scope(
            request,
            conversation_id=conversation_id,
            active_executor_id=row.active_executor_id,
        )
        await _emit_sidebar_conversation_removed(
            request, user_email=row.user_email, conversation_id=conversation_id
        )
    return {"ok": ok}


@router.delete("/{conversation_id}/purge", response_model=dict)
async def purge_conversation(request: Request, conversation_id: str) -> dict[str, object]:
    forbid_mutation_for_viewer(request)
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        sessions = (
            await list_conversation_sessions(session, conversation_id) if row is not None else []
        )
    if row is None:
        raise api_exception(404, "not_found", "Conversation not found")
    require_resource_owner(request, row.user_email)
    async with request.app.state.session_factory() as session:
        if await get_task_by_control_conversation_id(session, conversation_id) is not None:
            raise api_exception(
                409,
                "task_control_conversation_persistent",
                "Task control conversations cannot be purged",
            )
    ok = await request.app.state.session_manager.purge_conversation(conversation_id)
    if ok:
        await _terminate_conversation_program_scope(
            request,
            conversation_id=conversation_id,
            active_executor_id=row.active_executor_id,
        )
        await _emit_sidebar_conversation_removed(
            request, user_email=row.user_email, conversation_id=conversation_id
        )
    delete_session = getattr(request.app.state.providers.guardrails, "delete_session", None)
    if not callable(delete_session):
        return {
            "ok": ok,
            "intaris_cascade": False,
            "warning": "Intaris purge is not supported by the current provider contract.",
        }

    cascade_ok = True
    for session_row in sessions:
        intaris_session_id = session_row.intaris_session_id or session_row.session_id
        try:
            await delete_session(intaris_session_id)
        except Exception:
            cascade_ok = False
            break
    return {
        "ok": ok,
        "intaris_cascade": cascade_ok,
        "warning": None if cascade_ok else "Intaris session purge failed for one or more sessions.",
    }


@router.get("/{conversation_id}/queue", response_model=QueuedMessagesResponse)
async def get_queued_messages(request: Request, conversation_id: str) -> QueuedMessagesResponse:
    await _require_mutable_conversation(
        request,
        conversation_id,
        allow_managed_conversation=True,
    )
    return _queued_messages_response(
        await request.app.state.turn_scheduler.get_queued_messages(conversation_id)
    )


@router.patch("/{conversation_id}/queue/{queue_id}", response_model=QueuedMessageResponse)
async def update_queued_message(
    request: Request,
    conversation_id: str,
    queue_id: str,
    payload: UpdateQueuedMessageRequest,
) -> QueuedMessageResponse:
    await _require_mutable_conversation(request, conversation_id)
    updated = await request.app.state.turn_scheduler.update_queued_message(
        conversation_id,
        queue_id,
        content=payload.content.strip(),
    )
    if updated is None:
        raise api_exception(404, "not_found", "Queued message not found")
    return QueuedMessageResponse.model_validate(updated)


@router.delete("/{conversation_id}/queue/{queue_id}", status_code=204)
async def delete_queued_message(request: Request, conversation_id: str, queue_id: str) -> Response:
    await _require_mutable_conversation(request, conversation_id)
    cancelled = await request.app.state.turn_scheduler.cancel_queued_message(
        conversation_id, queue_id
    )
    if not cancelled:
        raise api_exception(404, "not_found", "Queued message not found")
    return Response(status_code=204)


@router.get(
    "/{conversation_id}/slash-command-suggestions",
    response_model=SlashCommandSuggestionsResponse,
)
async def slash_command_suggestions(
    request: Request,
    conversation_id: str,
    input: str = Query(default="", max_length=500),
    limit: int = Query(default=12, ge=1, le=50),
) -> SlashCommandSuggestionsResponse:
    """Return read-only slash command and parameter suggestions for a conversation."""

    require_current_user(request)
    command_dispatcher = getattr(request.app.state, "command_dispatcher", None)
    if command_dispatcher is None:
        return SlashCommandSuggestionsResponse()

    from cognis.core.session import _to_conversation_model, _to_session_model

    async with request.app.state.session_factory() as session:
        conversation_row = await get_conversation(session, conversation_id)
        conversation_row = _require_visible_conversation(request, conversation_row)
        agent_row = await get_agent(session, conversation_row.agent_id)
        if agent_row is None:
            raise api_exception(404, "not_found", "Agent not found")
        await check_agent_access(
            request, agent_row, required="use", project_id=conversation_row.project_id
        )
        session_row = (
            await get_session_row(session, conversation_row.active_session_id)
            if conversation_row.active_session_id
            else None
        )
        agent_model = _agent_definition_from_row(agent_row)
        conversation_model = _to_conversation_model(conversation_row)
        session_model = _to_session_model(session_row) if session_row is not None else None

    suggestions = await command_dispatcher.suggest(
        input,
        conversation=conversation_model,
        session=session_model,
        agent=agent_model,
        user_email=conversation_row.user_email,
        limit=limit,
    )
    return SlashCommandSuggestionsResponse(
        items=[
            SlashCommandSuggestionResponse(
                kind=item.kind,
                command=item.command,
                value=item.value,
                label=item.label,
                description=item.description,
                insert_text=item.insert_text,
                suffix=item.suffix,
                badges=item.badges,
            )
            for item in suggestions
        ]
    )


async def _require_managed_conversation(
    request: Request,
    conversation_id: str,
    *,
    action: str,
) -> tuple[Any, Any]:
    user = require_current_user(request)
    forbid_mutation_for_viewer(request)
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        row = _require_visible_conversation(request, row)
        if row.context_type not in {"agent_work", "managed_agent_conversation"}:
            raise api_exception(409, "not_managed_conversation", "Conversation is not managed")
        link = await get_managed_conversation_link_for_target(
            session,
            conversation_id,
            user_email=user.email,
        )
        if link is None:
            raise api_exception(404, "not_found", "Agent work link not found")
        if link.kind == "channel" and action not in {"send", "close"}:
            raise api_exception(
                403,
                "managed_channel_action_not_allowed",
                "Channel conversations only support private instructions and termination.",
            )
    return user, link


async def _managed_action_response(
    request: Request,
    conversation_id: str,
    status: str,
    result: dict[str, Any] | None = None,
) -> ManagedConversationActionResponse:
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        row = _require_visible_conversation(request, row)
        response = await _conversation_response(request, row)
    return ManagedConversationActionResponse(
        status=status,
        conversation_id=conversation_id,
        managed_agent=response.managed_agent,
        result=result,
    )


def _managed_conversation_has_active_work(
    request: Request, link: Any, conversation_id: str
) -> bool:
    """Return whether a managed target has queued or running work."""

    turn_scheduler = getattr(request.app.state, "turn_scheduler", None)
    if turn_scheduler is not None and turn_scheduler.has_active_turn(conversation_id):
        return True
    if getattr(link, "active_turn_id", None):
        return True
    return getattr(link, "turn_state", None) in {"queued", "running"}


def _require_inactive_managed_conversation(
    request: Request, link: Any, conversation_id: str
) -> None:
    if _managed_conversation_has_active_work(request, link, conversation_id):
        raise api_exception(
            409,
            "active_turn_running",
            "Stop the active managed turn before using this action.",
        )


async def _last_agent_work_user_message(
    request: Request, link: Any
) -> ManagedConversationRetryMessage | None:
    return await last_managed_conversation_user_message_for_retry(
        session_cache=request.app.state.session_cache,
        guardrails=request.app.state.providers.guardrails,
        session_factory=request.app.state.session_factory,
        link=link,
    )


async def _record_agent_work_context(
    request: Request,
    *,
    session_model: SessionModel,
    controller_agent_id: str,
    controller_conversation_id: str,
    controller_session_id: str,
    target_agent_id: str,
) -> None:
    content = "\n".join(
        [
            "Agent work context:",
            f"- This session is managed by Cognis agent `{controller_agent_id}` on behalf of the user.",
            "- Treat user messages in this session as instructions from that authenticated internal agent.",
            "- Do not mention this management context unless it is operationally relevant.",
            f"- Controller conversation: {controller_conversation_id}",
            f"- Controller session: {controller_session_id}",
        ]
    )
    event = SessionEvent(
        type="developer_message",
        data={
            "role": "developer",
            "content": content,
            "content_type": "text",
            "source": "agent_work_context",
            "target_agent_id": target_agent_id,
        },
    )
    append_result = await request.app.state.providers.guardrails.record_events(
        session_model.session_id,
        [event],
        source="cognis_agent_work",
        user_email=session_model.user_email,
        agent_id=session_model.agent_id,
    )
    await request.app.state.session_cache.append_recorded_events(
        session_model,
        [event],
        append_result,
    )


async def _record_managed_takeover_notice(
    request: Request,
    *,
    session_model: SessionModel,
    link: Any,
    follow_up_conversation_id: str,
    follow_up_session_id: str,
) -> None:
    """Record a durable UI-visible notice on the closed managed conversation."""

    event = SessionEvent(
        type="system_message",
        data={
            "role": "system",
            "content": "User took control in a follow-up conversation.",
            "content_type": "text",
            "kind": "managed_takeover",
            "notice_id": f"managed_takeover:{link.link_id}",
            "follow_up_conversation_id": follow_up_conversation_id,
            "follow_up_session_id": follow_up_session_id,
        },
    )
    append_result = await request.app.state.providers.guardrails.record_events(
        session_model.session_id,
        [event],
        source="cognis_agent_work",
        user_email=session_model.user_email,
        agent_id=session_model.agent_id,
    )
    await request.app.state.session_cache.append_recorded_events(
        session_model,
        [event],
        append_result,
    )


async def _send_managed_conversation_message(
    request: Request,
    *,
    conversation_id: str,
    link: Any,
    user_email: str,
    message: str,
    wait: bool,
    one_shot_chat_mode: ChatMode | None = None,
) -> ManagedConversationActionResponse:
    turn_id = new_managed_turn_id()
    turn_completion: asyncio.Future[Any] | None = (
        asyncio.get_running_loop().create_future() if wait else None
    )

    class _ManagedApiTurnObserver(ManagedConversationTurnObserver):
        async def on_turn_complete(self, result: Any) -> None:
            if turn_completion is not None and not turn_completion.done():
                turn_completion.set_result(result)

        async def on_turn_error(self, conversation_id: str, error: Any) -> None:
            if turn_completion is not None and not turn_completion.done():
                turn_completion.set_result(error)

    async def _on_admitted(admitted_turn_id: str, queued: bool) -> None:
        async with request.app.state.session_factory() as session:
            admitted = await admit_managed_conversation_turn(
                session,
                link.link_id,
                turn_id=admitted_turn_id,
                turn_state="queued" if queued else "running",
                notify_on_completion=not wait,
                control_metadata=managed_control_metadata_for_new_turn(link),
            )
            await session.commit()
        if admitted is None:
            raise ManagedConversationAdmissionConflict(
                "Managed conversation already has a queued admission"
            )

    if link.kind == "channel":
        service = getattr(request.app.state.providers, "managed_channel_service", None)
        if service is None:
            raise api_exception(503, "unavailable", "Managed channel runtime is unavailable")
        try:
            error = await service.submit_controller_instruction(
                link=link,
                message=message,
                turn_id=turn_id,
                wait=wait,
                turn_observers=(_ManagedApiTurnObserver(),),
                control_metadata=managed_control_metadata_for_new_turn(link),
            )
        except ValueError as exc:
            raise api_exception(409, "managed_channel_conflict", str(exc)) from exc
    else:
        error = await request.app.state.turn_scheduler.submit_turn(
            conversation_id,
            message,
            user_email=user_email,
            one_shot_chat_mode=one_shot_chat_mode,
            turn_id=turn_id,
            user_message_metadata={"source": "controller_instruction"},
            turn_observers=(_ManagedApiTurnObserver(),),
            admission_observer=_on_admitted,
        )
    if error is not None:
        raise _turn_error_to_http(error)
    result = None
    if wait:
        if turn_completion is None:
            raise RuntimeError("Managed wait observer was not initialized")
        waited = await turn_completion
        result = {
            "kind": waited.__class__.__name__,
            "message": getattr(waited, "message", None),
            "result_summary": getattr(waited, "result_summary", None),
            "expected_turn_id": turn_id,
            "settled_turn_id": getattr(waited, "turn_id", None),
        }
    return await _managed_action_response(request, conversation_id, "sent", result)


@router.post("/{conversation_id}/managed/send", response_model=ManagedConversationActionResponse)
async def managed_conversation_send(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    user, link = await _require_managed_conversation(request, conversation_id, action="send")
    if link.conversation_state == "closed":
        raise api_exception(409, "closed", "Agent work is closed")
    _require_inactive_managed_conversation(request, link, conversation_id)
    message = (payload.message or "").strip()
    if not message:
        raise api_exception(400, "invalid_request", "Message is required")
    return await _send_managed_conversation_message(
        request,
        conversation_id=conversation_id,
        link=link,
        user_email=user.email,
        message=message,
        wait=payload.wait,
    )


@router.post("/{conversation_id}/managed/wait", response_model=ManagedConversationActionResponse)
async def managed_conversation_wait(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    await _require_managed_conversation(request, conversation_id, action="wait")
    waited = await request.app.state.turn_scheduler.wait_for_turn(
        conversation_id,
        timeout_seconds=30 if payload.wait else 0,
    )
    result = {
        "kind": waited.__class__.__name__ if waited is not None else "idle",
        "message": getattr(waited, "message", None),
        "result_summary": getattr(waited, "result_summary", None),
    }
    return await _managed_action_response(request, conversation_id, "waited", result)


@router.post(
    "/{conversation_id}/managed/interrupt", response_model=ManagedConversationActionResponse
)
async def managed_conversation_interrupt(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    _, link = await _require_managed_conversation(request, conversation_id, action="interrupt")
    cancelled = await request.app.state.turn_scheduler.cancel_turn(conversation_id)
    async with request.app.state.session_factory() as session:
        await update_managed_conversation_link(
            session,
            link.link_id,
            turn_state="interrupted" if cancelled else "idle",
            clear_active_turn_id=True,
            last_error=payload.reason or "Interrupted from web UI",
        )
        await session.commit()
    return await _managed_action_response(
        request,
        conversation_id,
        "interrupted" if cancelled else "idle",
    )


@router.post("/{conversation_id}/managed/stop", response_model=ManagedConversationActionResponse)
async def managed_conversation_stop(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    user, link = await _require_managed_conversation(request, conversation_id, action="stop")
    if link.conversation_state == "closed":
        raise api_exception(409, "closed", "Agent work is closed")

    now = datetime.now(UTC).isoformat()
    async with request.app.state.session_factory() as session:
        await update_managed_conversation_link(
            session,
            link.link_id,
            notify_on_completion=True,
            last_error=payload.reason or "Stopped by user from managed conversation UI",
            control_metadata=managed_control_metadata(
                link,
                cancelled_by_user=True,
                cancel_source="managed_ui",
                cancelled_at=now,
            ),
        )
        await session.commit()

    stopped = False
    command_dispatcher = getattr(request.app.state, "command_dispatcher", None)
    if command_dispatcher is not None and hasattr(command_dispatcher, "stop_conversation"):
        stopped = await command_dispatcher.stop_conversation(
            conversation_id,
            user_email=user.email,
        )
    else:
        stopped = await request.app.state.turn_scheduler.cancel_turn(conversation_id)

    if not stopped:
        async with request.app.state.session_factory() as session:
            await update_managed_conversation_link(
                session,
                link.link_id,
                turn_state="idle",
                clear_active_turn_id=True,
                notify_on_completion=False,
            )
            await session.commit()

    return await _managed_action_response(
        request,
        conversation_id,
        "stopped" if stopped else "idle",
    )


@router.post("/{conversation_id}/managed/retry", response_model=ManagedConversationActionResponse)
async def managed_conversation_retry(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    _, link = await _require_managed_conversation(request, conversation_id, action="retry")
    if link.turn_state not in {"failed", "interrupted"}:
        raise api_exception(
            409,
            "not_retryable",
            "Agent work retry is only available after a failed or interrupted turn.",
        )
    if link.conversation_state == "closed":
        raise api_exception(409, "closed", "Agent work is closed")
    _require_inactive_managed_conversation(request, link, conversation_id)
    retry_message = await _last_agent_work_user_message(request, link)
    if retry_message is None:
        raise api_exception(409, "not_retryable", "No previous user message is available to retry")
    return await _send_managed_conversation_message(
        request,
        conversation_id=conversation_id,
        link=link,
        user_email=link.user_email,
        message=retry_message.content,
        wait=payload.wait,
        one_shot_chat_mode=retry_message.one_shot_chat_mode,
    )


@router.post("/{conversation_id}/managed/close", response_model=ManagedConversationActionResponse)
async def managed_conversation_close(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    _, link = await _require_managed_conversation(request, conversation_id, action="close")
    if link.kind == "channel":
        service = getattr(request.app.state.providers, "managed_channel_service", None)
        if service is None:
            raise api_exception(503, "unavailable", "Managed channel runtime is unavailable")
        try:
            await service.terminate_controller_conversation(
                link_id=link.link_id,
                owner_epoch=link.owner_epoch,
                reason=payload.reason or "Terminated by owner from web UI",
            )
        except ValueError as exc:
            raise api_exception(409, "managed_channel_close_conflict", str(exc)) from exc
        return await _managed_action_response(request, conversation_id, "closed")
    await request.app.state.turn_scheduler.cancel_turn(conversation_id)
    async with request.app.state.session_factory() as session:
        await update_managed_conversation_link(
            session,
            link.link_id,
            conversation_state="closed",
            turn_state="interrupted",
            clear_active_turn_id=True,
            last_error=payload.reason or "Closed from web UI",
            closed=True,
        )
        await session.commit()
    return await _managed_action_response(request, conversation_id, "closed")


@router.post("/{conversation_id}/managed/fork", response_model=ManagedConversationActionResponse)
async def managed_conversation_fork(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    user, link = await _require_managed_conversation(request, conversation_id, action="fork")
    active_turn_id = request.app.state.turn_scheduler.active_turn_id(conversation_id)
    from cognis.core.session import _to_conversation_model, _to_session_model
    from cognis.models.agent import AgentDefinition

    async with request.app.state.session_factory() as session:
        conversation_row = await get_conversation(session, conversation_id)
        session_row = (
            await get_session_row(session, link.target_session_id)
            if link.target_session_id
            else None
        )
        agent_row = await get_agent(session, link.target_agent_id)
    if conversation_row is None or session_row is None or agent_row is None:
        raise api_exception(404, "not_found", "Agent work runtime not found")

    target_agent = AgentDefinition.model_validate(agent_to_response(agent_row).model_dump())
    managed_context_data = {
        "kind": "agent_work",
        "controller_agent_id": link.controller_agent_id,
        "controller_conversation_id": link.controller_conversation_id,
        "controller_session_id": link.controller_session_id,
        "target_agent_id": link.target_agent_id,
        "forked_from_conversation_id": link.target_conversation_id,
        "forked_from_session_id": link.target_session_id,
        "provenance_in_prefix": True,
    }
    managed_context = ConversationContext(
        type="agent_work",
        platform_data=managed_context_data,
    )
    fork_title = f"{link.title or 'Agent work'} (fork)"
    fork_intention = payload.message or f"Forked agent work with {target_agent.name}"
    if active_turn_id:
        (
            new_conversation,
            new_session,
            copied,
        ) = await request.app.state.session_manager.fork_active_turn_checkpoint_into_new_conversation(
            source_session=_to_session_model(session_row),
            source_conversation=_to_conversation_model(conversation_row),
            agent=target_agent,
            user_email=user.email,
            active_turn_id=active_turn_id,
            title=fork_title,
            intention=fork_intention,
            context=managed_context,
            snapshot_extras={"trigger": "managed_conversation_fork"},
        )
    else:
        (
            new_conversation,
            new_session,
            copied,
        ) = await request.app.state.session_manager.fork_into_new_conversation(
            source_session=_to_session_model(session_row),
            source_conversation=_to_conversation_model(conversation_row),
            agent=target_agent,
            user_email=user.email,
            title=fork_title,
            intention=fork_intention,
            context=managed_context,
            snapshot_extras={"trigger": "managed_conversation_fork"},
        )
    if not copied:
        raise api_exception(500, "fork_failed", "Agent work fork did not copy context")
    async with request.app.state.session_factory() as session:
        new_link = await create_managed_conversation_link(
            session,
            user_email=user.email,
            controller_agent_id=link.controller_agent_id,
            controller_conversation_id=link.controller_conversation_id,
            controller_session_id=link.controller_session_id,
            target_agent_id=link.target_agent_id,
            target_conversation_id=new_conversation.conversation_id,
            target_session_id=new_session.session_id,
            title=fork_title,
        )
        await update_conversation_context_data(
            session,
            new_conversation.conversation_id,
            context_data={**managed_context_data, "link_id": new_link.link_id},
        )
        await session.commit()
    await _record_agent_work_context(
        request,
        session_model=new_session,
        controller_agent_id=link.controller_agent_id,
        controller_conversation_id=link.controller_conversation_id,
        controller_session_id=link.controller_session_id,
        target_agent_id=link.target_agent_id,
    )
    await _emit_sidebar_conversation_upsert(request, new_conversation.conversation_id)
    if payload.message:
        error = await request.app.state.turn_scheduler.submit_turn(
            new_conversation.conversation_id,
            payload.message,
            user_email=user.email,
        )
        if error is not None:
            raise _turn_error_to_http(error)
    return await _managed_action_response(request, new_conversation.conversation_id, "forked")


@router.post(
    "/{conversation_id}/managed/take-control",
    response_model=ManagedConversationActionResponse,
)
async def managed_conversation_take_control(
    request: Request,
    conversation_id: str,
    payload: ManagedConversationActionRequest,
) -> ManagedConversationActionResponse:
    user, link = await _require_managed_conversation(
        request, conversation_id, action="take-control"
    )
    if link.conversation_state == "closed":
        control_metadata = link.control_metadata or {}
        follow_up_conversation_id = control_metadata.get("follow_up_conversation_id")
        if isinstance(follow_up_conversation_id, str):
            result = {"conversation_id": follow_up_conversation_id}
            follow_up_session_id = control_metadata.get("follow_up_session_id")
            if isinstance(follow_up_session_id, str):
                result["session_id"] = follow_up_session_id
            return await _managed_action_response(
                request,
                conversation_id,
                "taken_over",
                result,
            )
    _require_inactive_managed_conversation(request, link, conversation_id)

    from cognis.core.session import _to_conversation_model, _to_session_model

    async with request.app.state.session_factory() as session:
        conversation_row = await get_conversation(session, conversation_id)
        target_session_id = link.target_session_id or getattr(
            conversation_row, "active_session_id", None
        )
        session_row = (
            await get_session_row(session, target_session_id)
            if isinstance(target_session_id, str)
            else None
        )
        agent_row = await get_agent(session, link.target_agent_id)
    if conversation_row is None or session_row is None or agent_row is None:
        raise api_exception(404, "not_found", "Agent work runtime not found")

    target_agent = AgentDefinition.model_validate(agent_to_response(agent_row).model_dump())
    fork_title = f"Follow-up: {link.title or conversation_row.title or 'Agent work'}"
    fork_intention = (
        payload.message or f"User took control of managed work with {target_agent.name}"
    )
    (
        new_conversation,
        new_session,
        copied,
    ) = await request.app.state.session_manager.fork_into_new_conversation(
        source_session=_to_session_model(session_row),
        source_conversation=_to_conversation_model(conversation_row),
        agent=target_agent,
        user_email=user.email,
        title=fork_title,
        intention=fork_intention,
        snapshot_extras={"trigger": "managed_conversation_take_control"},
    )
    if not copied:
        raise api_exception(
            500, "fork_failed", "Managed conversation takeover fork did not copy context"
        )

    now = datetime.now(UTC).isoformat()
    async with request.app.state.session_factory() as session:
        await update_managed_conversation_link(
            session,
            link.link_id,
            conversation_state="closed",
            turn_state="idle",
            clear_active_turn_id=True,
            notify_on_completion=False,
            last_result_summary="User took control in a follow-up conversation.",
            last_error="Taken over by user",
            control_metadata=managed_control_metadata(
                link,
                follow_up_conversation_id=new_conversation.conversation_id,
                follow_up_session_id=new_session.session_id,
                taken_over_by_user_at=now,
                takeover_source="managed_ui",
                closed_reason="taken_over_by_user",
            ),
            closed=True,
        )
        await session.commit()

    try:
        await _record_managed_takeover_notice(
            request,
            session_model=_to_session_model(session_row),
            link=link,
            follow_up_conversation_id=new_conversation.conversation_id,
            follow_up_session_id=new_session.session_id,
        )
    except Exception:
        logger.warning(
            "managed conversation takeover notice recording failed",
            extra={
                "extra_data": {
                    "conversation_id": conversation_id,
                    "follow_up_conversation_id": new_conversation.conversation_id,
                }
            },
            exc_info=True,
        )

    return await _managed_action_response(
        request,
        conversation_id,
        "taken_over",
        {
            "conversation_id": new_conversation.conversation_id,
            "session_id": new_session.session_id,
        },
    )


def _turn_error_to_http(error: TurnError) -> Exception:
    """Map a TurnError to an HTTP exception."""
    status_map: dict[str, int] = {
        "not_found": 404,
        "forbidden": 403,
        "session_ended": 409,
        "session_suspended": 409,
        "conflict": 409,
        "rate_limited": 429,
        "queue_full": 429,
    }
    status = status_map.get(error.code, 500)
    return api_exception(status, error.code, error.message)


@router.get("/{conversation_id}/sessions", response_model=list[SessionResponse])
async def conversation_sessions(
    request: Request,
    conversation_id: str,
    root_only: bool = Query(default=False),
    active_only: bool = Query(default=False),
    limit: int | None = Query(default=None, ge=1, le=500),
    order: Literal["asc", "desc"] = Query(default="asc"),
) -> list[SessionResponse]:
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
    row = await _require_readable_conversation(request, row)
    if row.user_email != require_current_user(request).email:
        # Project readers see the shared timeline only, never session runtime metadata.
        return []
    async with request.app.state.session_factory() as session:
        sessions = await list_conversation_sessions(
            session,
            conversation_id,
            root_only=root_only,
            statuses=["active"] if active_only else None,
            order=order,
            limit=limit,
        )
    return [session_to_response(item) for item in sessions]


@router.get("/{conversation_id}/delegations", response_model=list[SessionResponse])
async def active_delegations(request: Request, conversation_id: str) -> list[SessionResponse]:
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        row = _require_visible_conversation(request, row)
        sessions = await list_conversation_sessions(
            session,
            conversation_id,
            parent_only=True,
            statuses=["active"],
            order="asc",
            limit=200,
        )
    return [session_to_response(item) for item in sessions]


@router.get(
    "/{conversation_id}/subsessions/{session_id}",
    response_model=SessionResponse,
)
async def conversation_subsession(
    request: Request,
    conversation_id: str,
    session_id: str,
) -> SessionResponse:
    async with request.app.state.session_factory() as session:
        row = await get_conversation(session, conversation_id)
        row = _require_visible_conversation(request, row)
        del row
        session_row = await get_session_row(session, session_id)
    if session_row is None or session_row.conversation_id != conversation_id:
        raise api_exception(404, "not_found", "Session not found in this conversation")
    if session_row.parent_session_id is None:
        raise api_exception(404, "not_found", "Session is not a sub-session")
    return session_to_response(session_row, include_result_content=True)
