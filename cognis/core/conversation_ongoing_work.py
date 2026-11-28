"""Whether work started by a conversation is still running after its turn."""

from __future__ import annotations

import asyncio
from typing import Any

from cognis.logging import get_logger
from cognis.store.queries import (
    list_active_delegation_sessions,
    list_active_tasks_by_source_conversation,
    list_open_managed_conversation_links,
)

logger = get_logger(__name__)
_LINK_PAGE = 501


async def has_ongoing_work(
    *,
    session_factory: Any,
    providers: Any,
    scheduler: Any,
    conversation_id: str,
    user_email: str,
) -> bool:
    """Return True while delegated, managed, task or shell work is still running.

    Unknown background state counts as ongoing, so callers that would act on an
    idle conversation (automatic recap, goal evaluation) defer instead.
    """
    async with session_factory() as db:
        if await list_active_delegation_sessions(
            db,
            user_email=user_email,
            controller_conversation_id=conversation_id,
            limit=1,
        ) or await list_active_tasks_by_source_conversation(
            db,
            created_by=user_email,
            controller_conversation_id=conversation_id,
            limit=1,
        ):
            return True
        links = await list_open_managed_conversation_links(
            db,
            user_email=user_email,
            controller_conversation_id=conversation_id,
            limit=_LINK_PAGE,
        )
    # A full bounded page cannot prove that the remainder is idle.
    if len(links) == _LINK_PAGE:
        return True
    for link in links:
        if (
            link.turn_state in {"queued", "running"}
            or await scheduler.durable_running_turn_state(link.target_conversation_id) is not None
            or await scheduler.get_queued_messages(link.target_conversation_id)
        ):
            return True
    # Shell jobs can survive their turn and controller session. Query all
    # connected executors, and filter by owner plus conversation, not session.
    try:
        handles = await providers.executor.list_active()

        async def has_shell(handle: Any) -> bool:
            connection = await providers.executor.get_executor(handle)
            payload = await asyncio.wait_for(
                connection.background_shell_status(include_completed=False), timeout=2.0
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("shells"), list):
                return True
            return any(
                isinstance(shell, dict)
                and shell.get("user_email") == user_email
                and shell.get("conversation_id") == conversation_id
                and shell.get("status", "running") in {"running", "queued"}
                for shell in payload["shells"]
            )

        return any(await asyncio.gather(*(has_shell(handle) for handle in handles)))
    except Exception:
        logger.debug(
            "Ongoing-work check: background status unavailable",
            extra={"extra_data": {"conversation_id": conversation_id}},
            exc_info=True,
        )
        return True
