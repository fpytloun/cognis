"""Shared helper for switching the conversation's active executor (Stage 36).

A single backend used by both the ``switch_executor`` controller tool
(invoked by the agent) and the ``/executor`` slash command (invoked by
the user). The helper is the only mutator of
``conversations.active_executor_id`` outside the controller's one-time
initial pick.

Behaviour mirrors the spec:

- Validates that the target executor is in the agent's assigned pool
  (primary or additional).
- Validates that the target executor is currently usable
  (status=active, runtime_state in {active, degraded}, versions match,
  policy allows).
- On success: persists the new active to the conversation row and
  returns a structured ``SwitchOutcome``.
- On failure: leaves the conversation unchanged and returns a structured
  ``SwitchOutcome`` with ``status='error'`` and a factual reason.

The helper is transport-agnostic. Callers compose the user-facing
message from ``SwitchOutcome``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from cognis.core.executor_pin_lifecycle import (
    load_executor_pin_lifecycle_settings,
    secondary_pin_expires_at,
)
from cognis.core.executor_pool import (
    ExecutorAvailability,
    ExecutorPool,
    ResolvedExecutorTarget,
)
from cognis.logging import get_logger

logger = get_logger(__name__)


SwitchStatus = Literal["ok", "error"]
SwitchActor = Literal["agent", "user"]


@dataclass(frozen=True)
class SwitchOutcome:
    """Result of a switch_executor / /executor invocation."""

    status: SwitchStatus
    target: ResolvedExecutorTarget | None
    error_reason: str | None = None
    error_detail: str | None = None
    is_primary: bool = False
    available_tools: list[str] | None = None

    def to_tool_result(self) -> dict[str, Any]:
        """Render as a structured tool-result payload (for switch_executor)."""

        if self.status == "ok" and self.target is not None:
            return {
                "status": "ok",
                "executor_id": self.target.executor_id,
                "executor_type": self.target.executor_type,
                "is_primary": self.is_primary,
                "state": self.target.state.value,
                "description": self.target.description,
                "available_tools": list(self.available_tools or []),
            }
        return {
            "status": "error",
            "reason": self.error_reason or "unknown_error",
            "detail": self.error_detail or "",
            "executor_id": self.target.executor_id if self.target is not None else None,
        }

    def to_user_message(self) -> str:
        """Render as a chat-visible system message (for /executor)."""

        if self.status == "ok" and self.target is not None:
            kind = "primary" if self.is_primary else "additional"
            line = (
                f"Active executor switched to {self.target.executor_id} "
                f"({self.target.executor_type}) [{kind}]."
            )
            if not self.is_primary:
                line += (
                    " You are now routing to a non-primary executor. Additional "
                    "executors are special-purpose targets, not fallback capacity; "
                    "switch_executor or /executor again to return to a primary "
                    "when the specific task is done or before unrelated generic "
                    "work."
                )
            return line
        if self.error_reason == "not_assigned":
            executor_id = self.target.executor_id if self.target else "<unknown>"
            return (
                f"Executor '{executor_id}' is not assigned to this agent. "
                "Active executor unchanged."
            )
        if self.error_reason == "unavailable":
            executor_id = self.target.executor_id if self.target else "<unknown>"
            state = self.target.state.value if self.target else "unknown"
            return (
                f"Executor '{executor_id}' is unavailable (state: {state}). "
                "Active executor unchanged."
            )
        if self.error_reason == "conversation_missing":
            return (
                "Could not switch executor — conversation state was not "
                "found. Try again after refreshing the page."
            )
        # Catch-all: prefer the explicit detail over the bare reason code.
        detail = self.error_detail or self.error_reason or "error"
        return f"Could not switch executor: {detail}"


async def perform_executor_switch(
    *,
    conversation_id: str,
    pool: ExecutorPool,
    executor_id: str,
    actor: SwitchActor,
    session_factory: Any,
    reason: str | None = None,
    task_id: str | None = None,
) -> SwitchOutcome:
    """Switch the conversation's active executor.

    Returns a ``SwitchOutcome`` describing the result. The caller is
    responsible for any audit logging beyond this helper's structured
    log entry, and for surfacing the outcome to the agent (tool result)
    or user (system message).

    Stage 36: when ``task_id`` is provided (i.e., the switch happened
    inside a task-step conversation), the task-level active executor
    pin is updated as well, so subsequent steps of the same task
    automatically inherit the new binding.
    """

    target = pool.by_id(executor_id)
    if target is None:
        logger.info(
            "executor_switch: target not assigned",
            extra={
                "extra_data": {
                    "conversation_id": conversation_id,
                    "executor_id": executor_id,
                    "actor": actor,
                }
            },
        )
        return SwitchOutcome(
            status="error",
            target=ResolvedExecutorTarget(
                executor_id=executor_id,
                executor_type="",
                is_primary=False,
                selection_source="unknown",
                description=None,
                state=ExecutorAvailability.NOT_FOUND,
            ),
            error_reason="not_assigned",
            error_detail=(f"Executor '{executor_id}' is not in the agent's assigned pool."),
        )

    if not target.usable:
        logger.info(
            "executor_switch: target unusable",
            extra={
                "extra_data": {
                    "conversation_id": conversation_id,
                    "executor_id": executor_id,
                    "state": target.state.value,
                    "actor": actor,
                }
            },
        )
        return SwitchOutcome(
            status="error",
            target=target,
            error_reason="unavailable",
            error_detail=(f"Executor '{executor_id}' is not usable (state: {target.state.value})."),
        )

    # Persist the new active executor on the conversation, and on the
    # task (if any) so subsequent steps of the same task inherit the pin.
    from cognis.store.queries import (
        set_conversation_active_executor,
        set_task_active_executor,
        switch_task_and_conversation_active_executor,
    )

    async with session_factory() as session:
        assigned_at = datetime.now(UTC)
        expires_at = None
        if not target.is_primary:
            try:
                settings = await load_executor_pin_lifecycle_settings(session_factory)
            except Exception:
                logger.debug(
                    "executor_switch: failed to load pin lifecycle settings", exc_info=True
                )
                settings = {"ttl_seconds": 3600}
            expires_at = secondary_pin_expires_at(
                ttl_seconds=settings["ttl_seconds"], assigned_at=assigned_at
            )
        persisted_source = "explicit_primary" if target.is_primary else "additional"
        if task_id and hasattr(session, "execute"):
            ok, _generation = await switch_task_and_conversation_active_executor(
                session,
                task_id=task_id,
                conversation_id=conversation_id,
                active_executor_id=target.executor_id,
                assigned_at=assigned_at,
                expires_at=expires_at,
                source=persisted_source,
            )
        elif task_id:
            ok = await set_conversation_active_executor(
                session,
                conversation_id,
                target.executor_id,
                assigned_at=assigned_at,
                expires_at=expires_at,
                source=persisted_source,
            )
            if ok:
                try:
                    await set_task_active_executor(
                        session,
                        task_id,
                        target.executor_id,
                        assigned_at=assigned_at,
                        expires_at=expires_at,
                        source=persisted_source,
                    )
                except Exception:
                    logger.debug("legacy test session task projection failed", exc_info=True)
        else:
            ok = await set_conversation_active_executor(
                session,
                conversation_id,
                target.executor_id,
                assigned_at=assigned_at,
                expires_at=expires_at,
                source=persisted_source,
            )
        if not ok:
            await session.rollback()
            return SwitchOutcome(
                status="error",
                target=target,
                error_reason="conversation_missing",
                error_detail=(
                    f"Conversation '{conversation_id}' not found; cannot persist switch."
                ),
            )
        await session.commit()

    available_tools = sorted(target.observed_tool_names or ())

    logger.info(
        "executor_switch: success",
        extra={
            "extra_data": {
                "conversation_id": conversation_id,
                "executor_id": target.executor_id,
                "is_primary": target.is_primary,
                "actor": actor,
                "reason": reason,
            }
        },
    )

    return SwitchOutcome(
        status="ok",
        target=target,
        is_primary=target.is_primary,
        available_tools=available_tools,
    )
