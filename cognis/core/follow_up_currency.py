"""Admission-time checks that a requested follow-up turn is still wanted.

Some follow-up turns are requested by a feature whose state can change before
the scheduler admits them: a ``/goal`` can be cleared, replaced, paused or
expire, and a ``/loop`` can be stopped. The owning feature registers a check
for its follow-up origin kind; ``TurnScheduler`` asks the registry before it
admits a new or recovered follow-up and settles a stale one as dropped (its
dedupe fence stays consumed, no turn is admitted). It asks again right before
a queued request's turn starts (in-memory and durable queues, also after a
restart) and before a running turn absorbs it; a started turn is never
re-checked.

Checks must be cheap, read-only metadata reads. A check returns ``True`` for
follow-ups it does not own (for example non-goal continuations), so several
features can share one origin kind. Exceptions propagate: the scheduler keeps
the intent pending for recovery instead of guessing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from cognis.core.followups import FollowUpMetadata, FollowUpOriginKind

FollowUpCurrencyCheck = Callable[[str, FollowUpMetadata], Awaitable[bool]]


class FollowUpCurrencyRegistry:
    """Per-origin "is this follow-up still current" checks for turn admission."""

    def __init__(self) -> None:
        self._checks: dict[FollowUpOriginKind, list[FollowUpCurrencyCheck]] = {}

    def register(self, origin_kind: FollowUpOriginKind, check: FollowUpCurrencyCheck) -> None:
        """Register a check for follow-ups of ``origin_kind``."""
        self._checks.setdefault(origin_kind, []).append(check)

    async def is_current(self, conversation_id: str, follow_up: FollowUpMetadata) -> bool:
        """Return False when any check for the follow-up's origin rejects it."""
        for check in self._checks.get(follow_up.origin_kind, ()):
            if not await check(conversation_id, follow_up):
                return False
        return True
