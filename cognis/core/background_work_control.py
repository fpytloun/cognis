"""Owner controls for items in the Ongoing work drawer.

``BackgroundWorkControl`` checks that the caller owns the conversation the
work belongs to, then dispatches the action to the handler registered for the
work kind. Each handler reuses the canonical owner of its kind's lifecycle
(task queue, agent loop, managed-conversation stop, executor provider) and
revalidates that the work item belongs to that conversation and is still in a
state that allows the action.

Handlers are registered at composition time::

    control = BackgroundWorkControl(session_factory=session_factory)
    control.register("loop", LoopWorkHandler(loop_service))

where ``LoopWorkHandler`` exposes ``actions`` and ``perform``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from cognis.core.managed_conversations import stop_managed_turn
from cognis.logging import get_logger
from cognis.providers.executor.delivery import ExecutorDeliveryError
from cognis.providers.executor.websocket import ExecutorRPCError
from cognis.store import queries

logger = get_logger(__name__)

_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled"})
_JSON_RPC_METHOD_NOT_FOUND = -32601


class BackgroundWorkActionError(Exception):
    """A rejected action with an HTTP-style status, a stable code and a safe message."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _not_found(message: str = "Ongoing work item not found") -> BackgroundWorkActionError:
    return BackgroundWorkActionError(404, "not_found", message)


def _conflict(code: str, message: str) -> BackgroundWorkActionError:
    return BackgroundWorkActionError(409, code, message)


def _executor_outdated() -> BackgroundWorkActionError:
    return _conflict("executor_outdated", "This executor needs an update to stop commands")


def executor_supports_background_shell_stop(handle: Any) -> bool:
    """Whether the executor advertised ``shell.background_stop`` when it connected."""
    capabilities = getattr(handle, "capabilities", None)
    return getattr(capabilities, "background_shell_stop", False) is True


@dataclass(frozen=True, slots=True)
class BackgroundWorkActionRequest:
    """One owner-authorized action on one work item."""

    kind: str
    work_id: str
    action: str
    user_email: str
    conversation_id: str
    conversation: Any


@dataclass(frozen=True, slots=True)
class BackgroundWorkActionResult:
    """Outcome reported back to the client before it refreshes the projection."""

    status: str


class BackgroundWorkHandler(Protocol):
    """Lifecycle adapter for one work kind."""

    actions: frozenset[str]

    async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
        """Apply ``request.action`` or raise ``BackgroundWorkActionError``."""
        ...


class BackgroundWorkControl:
    """Owner-checked dispatch of Ongoing-work actions to per-kind handlers."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any],
        handlers: dict[str, BackgroundWorkHandler] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._handlers: dict[str, BackgroundWorkHandler] = dict(handlers or {})

    def register(self, kind: str, handler: BackgroundWorkHandler) -> None:
        """Register the handler for one work kind; each kind has one owner."""
        if kind in self._handlers:
            raise ValueError(f"Background work kind already registered: {kind}")
        self._handlers[kind] = handler

    async def perform_background_work_action(
        self,
        kind: str,
        work_id: str,
        action: str,
        *,
        user_email: str,
        conversation_id: str,
    ) -> BackgroundWorkActionResult:
        """Apply one action for the conversation owner; admin grants nothing extra."""
        handler = self._handlers.get(kind)
        if handler is None:
            raise _not_found(f"Unknown ongoing work kind: {kind}")
        if action not in handler.actions:
            raise _conflict("action_not_supported", f"{action} is not available for {kind}")
        async with self._session_factory() as session:
            conversation = await queries.get_conversation(session, conversation_id)
        if (
            conversation is None
            or conversation.status == "deleted"
            or conversation.user_email != user_email
        ):
            raise _not_found("Conversation not found")
        result = await handler.perform(
            BackgroundWorkActionRequest(
                kind=kind,
                work_id=work_id,
                action=action,
                user_email=user_email,
                conversation_id=conversation_id,
                conversation=conversation,
            )
        )
        logger.info(
            "background work action applied",
            extra={
                "extra_data": {
                    "kind": kind,
                    "work_id": work_id,
                    "action": action,
                    "conversation_id": conversation_id,
                    "status": result.status,
                }
            },
        )
        return result


class TaskWorkHandler:
    """Stop a task through the task queue's cancellation owner."""

    actions = frozenset({"stop"})

    def __init__(self, *, session_factory: Callable[[], Any], task_queue: Any) -> None:
        self._session_factory = session_factory
        self._task_queue = task_queue

    async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
        """Cancel the task started from this conversation."""
        async with self._session_factory() as session:
            task = await queries.get_task(session, request.work_id)
        if (
            task is None
            or task.created_by != request.user_email
            or task.source_ref != request.conversation_id
        ):
            raise _not_found("Task not found")
        if task.status in _TERMINAL_TASK_STATUSES:
            raise _conflict("not_running", f"Task is already {task.status}")
        try:
            cancelled = await self._task_queue.cancel_task(task.task_id)
        except ValueError as exc:
            raise _conflict("conflict", str(exc)) from exc
        return BackgroundWorkActionResult(status=str(cancelled.status))


class ManagedConversationWorkHandler:
    """Stop a managed conversation's running turn, and only that turn.

    ``running_turn_id`` reads the same running state the projection reports;
    ``cancel_turn(target_conversation_id, turn_id)`` cancels that exact turn
    without clearing the target's queued messages.
    """

    actions = frozenset({"stop"})

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any],
        running_turn_id: Callable[[str], Awaitable[str | None]],
        cancel_turn: Callable[[str, str], Awaitable[bool]],
    ) -> None:
        self._session_factory = session_factory
        self._running_turn_id = running_turn_id
        self._cancel_turn = cancel_turn

    async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
        """Stop the target's running turn and notify the supervising conversation."""
        async with self._session_factory() as session:
            link = await queries.get_managed_conversation_link(
                session, request.work_id, user_email=request.user_email
            )
        if link is None or link.controller_conversation_id != request.conversation_id:
            raise _not_found("Agent work not found")
        if link.kind == "channel":
            raise _conflict(
                "managed_channel_action_not_allowed",
                "Channel conversations only support private instructions and termination",
            )
        if link.conversation_state == "closed":
            raise _conflict("closed", "Agent work is closed")
        turn_id = await self._running_turn_id(link.target_conversation_id)
        stopped = bool(turn_id) and await stop_managed_turn(
            self._session_factory,
            link=link,
            turn_id=str(turn_id),
            cancel_turn=self._cancel_turn,
            reason="Stopped by user from Ongoing work",
            cancel_source="ongoing_work",
        )
        if not stopped:
            raise _conflict("not_running", "Agent work has no running turn")
        # The link stays open; its turn is interrupted, as the projection reports it.
        return BackgroundWorkActionResult(status="interrupted")


class GoalWorkHandler:
    """Clear a conversation's ``/goal`` through the goal service.

    A goal's ``work_id`` is its conversation ID; stopping it clears the goal so
    no further goal turn starts. A goal turn that is already running finishes.
    """

    actions = frozenset({"stop"})

    def __init__(self, *, goal_service: Any) -> None:
        self._goal_service = goal_service

    async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
        """Clear the open goal of the requested conversation."""
        if request.work_id != request.conversation_id:
            raise _not_found("Goal not found")
        if not await self._goal_service.clear(
            request.conversation_id, request.user_email, open_only=True
        ):
            raise _not_found("Goal not found")
        return BackgroundWorkActionResult(status="cleared")


class BackgroundCommandWorkHandler:
    """Stop a background shell through the executor provider."""

    actions = frozenset({"stop"})

    def __init__(self, *, executor_provider: Any) -> None:
        self._executor = executor_provider

    async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
        """Stop one command on the conversation's active executor."""
        executor_id = request.conversation.active_executor_id
        if not executor_id:
            raise _not_found("Background command is no longer available")
        handle = next(
            (
                handle
                for handle in await self._executor.list_active()
                if getattr(handle, "executor_id", None) == executor_id
            ),
            None,
        )
        if handle is None:
            raise BackgroundWorkActionError(
                503, "executor_unavailable", "The executor running this command is offline"
            )
        if not executor_supports_background_shell_stop(handle):
            raise _executor_outdated()
        try:
            connection = await self._executor.get_executor(handle)
            snapshot = await connection.background_shell_status(include_completed=True)
            shell = next(
                (
                    row
                    for row in snapshot.get("shells") or []
                    if isinstance(row, dict)
                    and row.get("shell_id") == request.work_id
                    and row.get("conversation_id") == request.conversation_id
                    and row.get("user_email") == request.user_email
                ),
                None,
            )
            if shell is None or not isinstance(shell.get("incarnation"), str):
                raise _not_found("Background command is no longer available")
            if shell.get("done"):
                raise _conflict("not_running", "Background command has already finished")
            result = await connection.background_shell_stop(
                shell_id=request.work_id,
                conversation_id=request.conversation_id,
                incarnation=shell["incarnation"],
            )
        except ExecutorRPCError as exc:
            # A cluster peer can advertise a stale capability for an older executor.
            if exc.code == _JSON_RPC_METHOD_NOT_FOUND:
                raise _executor_outdated() from exc
            raise
        except ExecutorDeliveryError as exc:
            logger.warning(
                "background command stop not confirmed",
                extra={
                    "extra_data": {
                        "executor_id": executor_id,
                        "shell_id": request.work_id,
                        "conversation_id": request.conversation_id,
                        "error_type": type(exc).__name__,
                    }
                },
            )
            raise BackgroundWorkActionError(
                503,
                "executor_unavailable",
                "The executor did not confirm the stop; refresh to see the command's state",
            ) from exc
        if result.get("stopped"):
            return BackgroundWorkActionResult(status="killed")
        if result.get("reason") == "finished":
            raise _conflict("not_running", "Background command has already finished")
        raise _not_found("Background command is no longer available")
