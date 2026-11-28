"""Ongoing-work controls for ``/loop``: stop and run now through the loop driver."""

from __future__ import annotations

from cognis.core.background_work_control import (
    BackgroundWorkActionError,
    BackgroundWorkActionRequest,
    BackgroundWorkActionResult,
)
from cognis.core.conversation_drivers import ConversationDriverService, LoopError

_ACTIVE_STATUSES = frozenset({"active", "failed"})
_ERROR_STATUS = {"not_found": 404, "forbidden": 404}


def _action_error(exc: LoopError) -> BackgroundWorkActionError:
    status = _ERROR_STATUS.get(exc.code, 409)
    code = "not_found" if status == 404 else exc.code
    return BackgroundWorkActionError(status, code, exc.message)


class LoopWorkHandler:
    """Stop or run a loop of the conversation through ``ConversationDriverService``."""

    actions = frozenset({"stop", "run_now"})

    def __init__(self, drivers: ConversationDriverService) -> None:
        self._drivers = drivers

    async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
        """Stop the loop, or fire (or resume) it now."""
        try:
            loop = await self._drivers.owned_loop(request.work_id, request.user_email)
            if loop.conversation_id != request.conversation_id:
                raise LoopError(f"Loop {request.work_id} was not found.", code="not_found")
            if loop.status not in _ACTIVE_STATUSES:
                raise LoopError(
                    f"Loop {loop.driver_id} is already {loop.status}.", code="not_running"
                )
            if request.action == "stop":
                stopped = await self._drivers.stop(loop.driver_id, request.user_email)
                return BackgroundWorkActionResult(status=stopped.status)
            await self._drivers.run_now(loop.driver_id, request.user_email)
        except LoopError as exc:
            raise _action_error(exc) from exc
        # The fire starts as soon as the conversation is idle.
        return BackgroundWorkActionResult(status="waiting")
