"""Chat attachments made before they were recorded are backfilled from the chat history.

Until one backfill has read every chat, no file can go to Trash: whether another
chat still uses it is unknown.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from cognis.core.agent_registry import AgentRegistry
from cognis.core.chat_attachment_backfill import CURSOR_KEY, backfill_chat_attachments
from cognis.core.content_lifecycle import ContentInUseError, ContentLifecycleError
from cognis.core.session_cache import CachedEvent
from cognis.core.session_fork import fork_session_events
from cognis.models.session import EventHistoryGap, EventReadResult
from cognis.providers.circuit_breaker import CircuitBreakerError
from cognis.providers.guardrails.errors import IntarisHTTPError
from cognis.runtime_context import current_agent_id, current_user_email
from cognis.store.content_trash_schema import (
    CHAT_ATTACHMENTS_BACKFILLED_KEY,
    mark_chat_attachments_backfilled_if_new,
)
from cognis.store.models import ChatAttachmentRow, ContentTrashRow, Conversation, Setting
from cognis.store.queries import create_conversation, create_session
from tests.unit.content_trash_env import (
    AGENT,
    CHAT,
    OTHER,
    OTHER_AGENT,
    OTHER_CHAT,
    OWNER,
    person,
    rule,
    trash_env,  # noqa: F401 - fixture
)
from tests.unit.test_session_fork import _Guardrails, _SessionCache

REUSE_CHAT = "chat-reuse"
GONE_CHAT = "chat-gone"
FORK_CHAT = "chat-fork"


def _user(seq: int, *refs: str, kind: str = "user_message", role: str | None = None) -> dict:
    data: dict[str, Any] = {
        "content": "see attached",
        "attachments": [{"artifact_id": ref} for ref in refs],
    }
    if role is not None:
        data["role"] = role
    return {"seq": seq, "type": kind, "data": data}


class FakeIntaris:
    """Typed user-message pages of each Intaris session, two events at a time."""

    def __init__(self, streams: dict[str, list[dict]]) -> None:
        self.streams = streams
        self.unknown: set[str] = set()
        self.unavailable: set[str] = set()
        # Sessions Intaris cannot serve on their first read only.
        self.flaky: set[str] = set()
        # Streams gone after their first page: the session still exists (the client
        # then answers with its missing-stream fallback), or is gone too (404).
        self.vanishing: set[str] = set()
        self.lost: set[str] = set()
        self.gaps: set[str] = set()
        self.reads: list[tuple[str, str | None, str | None]] = []

    async def read_events(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 0,
        types: list[str] | None = None,
        allow_missing_stream: bool = False,
        **_: Any,
    ) -> EventReadResult:
        self.reads.append((session_id, current_user_email.get(), current_agent_id.get()))
        if session_id in self.unavailable:
            raise CircuitBreakerError(name="intaris-events")
        if session_id in self.flaky:
            self.flaky.discard(session_id)
            raise CircuitBreakerError(name="intaris-events")
        if session_id in self.vanishing and after_seq and allow_missing_stream:
            return EventReadResult(
                events=[], last_seq=0, has_more=False, missing_stream_fallback_used=True
            )
        if session_id in self.unknown or (session_id in self.lost and after_seq):
            request = httpx.Request("GET", f"http://intaris.test/api/v1/session/{session_id}")
            response = httpx.Response(404, request=request)
            raise IntarisHTTPError(
                httpx.HTTPStatusError("not found", request=request, response=response),
                operation="read_events",
            )
        events = [
            event
            for event in self.streams.get(session_id, [])
            if event["seq"] > after_seq and (not types or event["type"] in types)
        ]
        page = events[: min(limit or len(events), 2)]
        return EventReadResult(
            events=page,
            last_seq=page[-1]["seq"] if page else after_seq,
            has_more=len(page) < len(events),
            history_gap=(
                EventHistoryGap(from_seq=3, to_seq=5, reason="internal_gap")
                if session_id in self.gaps
                else None
            ),
        )


async def _chat(env: Any, conversation_id: str, *, user: str = OWNER, agent: str = AGENT) -> None:
    async with env.factory() as session:
        await create_conversation(
            session, user, agent, "web", conversation_id=conversation_id, title=conversation_id
        )
        await session.commit()


async def _root_session(
    env: Any, conversation_id: str, storage_id: str, *, user: str = OWNER, agent: str = AGENT
) -> None:
    async with env.factory() as session:
        await create_session(
            session,
            conversation_id,
            user,
            agent,
            session_id=f"s-{storage_id}",
            intaris_session_id=storage_id,
        )
        await session.commit()


async def _upgraded(env: Any) -> None:
    """The installation as upgraded: chats from before recording, no backfill yet."""
    async with env.factory() as session:
        await session.execute(
            sa.delete(Setting).where(Setting.key == CHAT_ATTACHMENTS_BACKFILLED_KEY)
        )
        await session.commit()


async def _recorded(env: Any) -> set[tuple[str, str]]:
    async with env.factory() as session:
        rows = await session.execute(
            sa.select(ChatAttachmentRow.artifact_id, ChatAttachmentRow.conversation_id)
        )
        return set(rows.tuples())


async def _backfill(env: Any, intaris: FakeIntaris, **options: Any):
    return await backfill_chat_attachments(
        env.factory, intaris, AgentRegistry(env.factory), **options
    )


async def test_backfill_records_each_chat_a_file_was_attached_to_once(trash_env):  # noqa: F811
    env = trash_env
    await _upgraded(env)
    # Uploaded to the first chat, then attached again in another chat of its owner.
    reused = await env.file(
        content=b"notes", mime="text/plain", kind="file", conversation_id=CHAT, message_role="user"
    )
    shown = await env.file(content=b"<p>shown</p>", mime="text/html", kind="file")
    other = await env.file(
        owner=OTHER, owner_agent_id=OTHER_AGENT, content=b"x", mime="text/plain", kind="file"
    )
    await _chat(env, REUSE_CHAT)
    await _chat(env, GONE_CHAT)
    async with env.factory() as session:
        await session.execute(
            sa.update(Conversation)
            .where(Conversation.conversation_id == GONE_CHAT)
            .values(status="deleted")
        )
        await session.commit()
    # The chat moved to a second session after compaction.
    await _root_session(env, CHAT, "i-chat-1")
    await _root_session(env, CHAT, "i-chat-2")
    await _root_session(env, REUSE_CHAT, "i-reuse")
    await _root_session(env, OTHER_CHAT, "i-other", user=OTHER, agent=OTHER_AGENT)
    await _root_session(env, GONE_CHAT, "i-gone")
    intaris = FakeIntaris(
        {
            "i-chat-1": [_user(1, reused), _user(2), _user(4), _user(7, reused)],
            "i-chat-2": [_user(1)],
            "i-reuse": [
                _user(3),
                # An agent message showing a file does not attach it.
                _user(5, shown, kind="message", role="assistant"),
                _user(6),
                _user(9, reused, "art_" + "0" * 32, kind="message", role="user"),
            ],
            "i-other": [_user(1, other)],
            "i-gone": [_user(1, shown)],
        }
    )
    intaris.unknown.add("i-chat-2")

    first = await _backfill(env, intaris, page_size=2)

    assert await _recorded(env) == {(reused, CHAT), (reused, REUSE_CHAT), (other, OTHER_CHAT)}
    assert (first.conversations, first.sessions, first.missing_sessions) == (3, 4, 1)
    # A file that no longer exists is found but not recorded.
    assert (first.attachments, first.recorded, first.failed, first.completed) == (4, 3, [], True)
    # Each stream is read with its own chat's identity; a deleted chat is not read.
    assert {(sid, user, agent) for sid, user, agent in intaris.reads} == {
        ("i-chat-1", OWNER, AGENT),
        ("i-chat-2", OWNER, AGENT),
        ("i-reuse", OWNER, AGENT),
        ("i-other", OTHER, OTHER_AGENT),
    }

    again = await _backfill(env, intaris, page_size=2)
    assert (again.resumed_after, again.attachments, again.recorded, again.completed) == (
        "",
        4,
        0,
        True,
    )
    assert await _recorded(env) == {(reused, CHAT), (reused, REUSE_CHAT), (other, OTHER_CHAT)}


async def test_a_backfill_resumes_after_the_last_chat_it_read_without_a_failure(trash_env):  # noqa: F811
    env = trash_env
    await _upgraded(env)
    reused = await env.file(content=b"notes", mime="text/plain", kind="file")
    for conversation_id in ("chat-a", "chat-b", "chat-c"):
        await _chat(env, conversation_id)
        await _root_session(env, conversation_id, f"i-{conversation_id}")
    streams = {f"i-{ref}": [_user(1, reused)] for ref in ("chat-a", "chat-b", "chat-c")}
    intaris = FakeIntaris(streams)
    intaris.unavailable.add("i-chat-b")

    interrupted = await _backfill(env, intaris, page_size=1)

    assert interrupted.completed is False
    assert interrupted.failed == [("chat-b", "session i-chat-b: CircuitBreakerError")]
    # Later chats are still read; only the failed one and what follows are reread.
    assert {chat for _ref, chat in await _recorded(env)} == {"chat-a", "chat-c"}
    async with env.factory() as session:
        assert await session.get(Setting, CHAT_ATTACHMENTS_BACKFILLED_KEY) is None
        assert (await session.get(Setting, CURSOR_KEY)).value == "chat-a"
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "artifact", reused)
    assert refused.value.code == "references_not_ready"

    intaris.unavailable.clear()
    intaris.reads.clear()
    resumed = await _backfill(env, intaris, page_size=1)

    assert (resumed.resumed_after, resumed.completed, resumed.recorded) == ("chat-a", True, 1)
    assert "i-chat-a" not in {sid for sid, _user_email, _agent in intaris.reads}
    assert {chat for _ref, chat in await _recorded(env)} == {"chat-a", "chat-b", "chat-c"}
    async with env.factory() as session:
        assert await session.get(Setting, CURSOR_KEY) is None
    with pytest.raises(ContentInUseError):
        await env.service.trash(person(), "artifact", reused)


async def test_a_passing_intaris_failure_does_not_hold_the_backfill_back(trash_env):  # noqa: F811
    env = trash_env
    await _upgraded(env)
    reused = await env.file(content=b"notes", mime="text/plain", kind="file")
    for conversation_id in ("chat-a", "chat-b"):
        await _chat(env, conversation_id)
        await _root_session(env, conversation_id, f"i-{conversation_id}")
    intaris = FakeIntaris({"i-chat-a": [_user(1)], "i-chat-b": [_user(1, reused)]})
    intaris.flaky.add("i-chat-b")

    report = await _backfill(env, intaris, page_size=1)

    assert (report.completed, report.failed) == (True, [])
    assert await _recorded(env) == {(reused, "chat-b")}
    with pytest.raises(ContentInUseError):
        await env.service.trash(person(), "artifact", reused)


async def test_no_file_goes_to_trash_until_every_chat_was_read(trash_env):  # noqa: F811
    env = trash_env
    await _upgraded(env)
    used = await env.file(content=b"used", mime="text/plain", kind="file")
    unused = await env.file(content=b"unused", mime="text/plain", kind="file")

    with pytest.raises(ContentLifecycleError) as previewed:
        await env.service.deletion_impact(person(), "artifact", unused)
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "artifact", unused)
    assert previewed.value.code == refused.value.code == "references_not_ready"
    assert await env.status(unused) == "attached"

    # The used file is in a chat from before attachments were recorded.
    await _root_session(env, CHAT, "i-chat")
    assert (await _backfill(env, FakeIntaris({"i-chat": [_user(1, used)]}))).completed

    with pytest.raises(ContentInUseError):
        await env.service.trash(person(), "artifact", used)
    assert (await env.service.trash(person(), "artifact", unused)).entry.trash_id


async def test_a_chat_whose_history_is_incomplete_keeps_files_waiting(trash_env):  # noqa: F811
    env = trash_env
    await _upgraded(env)
    early = await env.file(content=b"early", mime="text/plain", kind="file")
    for conversation_id in ("chat-lost", "chat-vanishing"):
        await _chat(env, conversation_id)
        await _root_session(env, conversation_id, f"i-{conversation_id}")
    # The first page is read, then the stream is gone.
    later = [_user(1, early), _user(2), _user(3, early)]
    intaris = FakeIntaris({"i-chat-lost": later, "i-chat-vanishing": later})
    intaris.lost.add("i-chat-lost")
    intaris.vanishing.add("i-chat-vanishing")

    report = await _backfill(env, intaris)

    assert report.completed is False
    assert sorted(report.failed) == [
        ("chat-lost", "session i-chat-lost: Intaris HTTP 404"),
        (
            "chat-vanishing",
            "session i-chat-vanishing: event stream disappeared after the first page",
        ),
    ]
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "artifact", early)
    assert refused.value.code == "references_not_ready"


async def test_a_history_gap_does_not_hold_the_backfill_back(trash_env):  # noqa: F811
    env = trash_env
    await _upgraded(env)
    after_gap = await env.file(content=b"after", mime="text/plain", kind="file")
    await _chat(env, "chat-gap")
    await _root_session(env, "chat-gap", "i-chat-gap")
    # Events 3-5 are gone for good; the messages around them are still there.
    intaris = FakeIntaris({"i-chat-gap": [_user(1), _user(2), _user(6, after_gap)]})
    intaris.gaps.add("i-chat-gap")

    report = await _backfill(env, intaris)

    assert (report.completed, report.failed, report.gap_sessions) == (True, [], 1)
    assert await _recorded(env) == {(after_gap, "chat-gap")}
    with pytest.raises(ContentInUseError):
        await env.service.trash(person(), "artifact", after_gap)


async def test_a_fork_records_the_files_its_copied_history_shows(trash_env):  # noqa: F811
    env = trash_env
    shared = await env.file(
        content=b"notes", mime="text/plain", kind="file", conversation_id=CHAT, message_role="user"
    )
    recorded_at_publish = await _fork(env, shared)
    assert (shared, FORK_CHAT) in recorded_at_publish

    # The chat the file came from is deleted; the fork still shows it.
    async with env.factory() as session:
        await session.execute(
            sa.update(Conversation)
            .where(Conversation.conversation_id == CHAT)
            .values(status="deleted")
        )
        await session.commit()
    with pytest.raises(ContentInUseError):
        await env.service.trash(person(), "artifact", shared)


async def test_a_fork_of_a_trashed_file_keeps_it_from_purge(trash_env):  # noqa: F811
    env = trash_env
    by_person, by_rule, by_q14 = [
        await env.file(content=name.encode(), mime="text/plain", kind="file")
        for name in ("person", "rule", "q14")
    ]
    trashed = await env.service.trash(person(), "artifact", by_person)
    await env.service.trash(rule(), "artifact", by_rule)
    # A rule that explicitly deletes chat attachments (decision Q14).
    await env.service.trash(rule(), "artifact", by_q14, allow_chat_attachments=True)
    # A chat that showed the files before they went to Trash is forked.
    recorded = await _fork(env, by_person, by_rule, by_q14)
    assert {(ref, FORK_CHAT) for ref in (by_person, by_rule, by_q14)} <= recorded

    with pytest.raises(ContentInUseError):
        await env.service.purge_now(person(), trashed.entry.trash_id)
    async with env.factory() as session:
        await session.execute(
            sa.update(ContentTrashRow).values(purge_after=datetime.now(UTC) - timedelta(days=1))
        )
        await session.commit()
    swept = await env.service.run_once()

    assert swept.blocked == 2
    assert await env.status(by_person) == await env.status(by_rule) == "trashed"
    assert await env.status(by_q14) in ("deleted", "gone")


async def _fork(env: Any, *refs: str) -> set[tuple[str, str]]:
    """Fork a chat whose history shows ``refs`` into FORK_CHAT.

    Returns what was recorded when the copied user message was published.
    """
    await _chat(env, FORK_CHAT)
    source = _SessionCache()
    source.events = [
        CachedEvent(
            seq=1,
            type="user_message",
            data={
                "content": "see attached",
                "attachments": [{"artifact_id": ref} for ref in refs],
            },
        )
    ]

    class Publishing(_Guardrails):
        recorded_at_publish: set[tuple[str, str]] | None = None

        async def record_events(self, **kwargs: Any) -> Any:
            events = kwargs.get("events", [])
            if self.recorded_at_publish is None and any(
                event.type == "user_message" for event in events
            ):
                self.recorded_at_publish = await _recorded(env)
            return await super().record_events(**kwargs)

    guardrails = Publishing(source)
    assert await fork_session_events(
        providers=SimpleNamespace(guardrails=guardrails),
        session_cache=source,
        session_factory=env.factory,
        source_cognis_session_id="source",
        source_intaris_session_id="source",
        target_session=SimpleNamespace(
            session_id="fork-root", intaris_session_id="fork-root", conversation_id=FORK_CHAT
        ),
        source_label="conversation_fork",
        copy_prefix=False,
    )
    assert guardrails.recorded_at_publish is not None
    return guardrails.recorded_at_publish


async def test_purging_a_file_waits_for_the_backfill(trash_env):  # noqa: F811
    env = trash_env
    ref = await env.file(content=b"trashed", mime="text/plain", kind="file")
    trashed = await env.service.trash(person(), "artifact", ref)
    await _upgraded(env)

    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.purge_now(person(), trashed.entry.trash_id)

    assert refused.value.code == "references_not_ready"
    assert await env.status(ref) == "trashed"


async def test_a_new_installation_needs_no_backfill(trash_env):  # noqa: F811
    env = trash_env

    def mark(session: Any) -> None:
        mark_chat_attachments_backfilled_if_new(session.connection())

    async with env.factory() as session:
        # The environment was created like a new installation: marked before any chat.
        assert await session.get(Setting, CHAT_ATTACHMENTS_BACKFILLED_KEY) is not None
        await session.execute(
            sa.delete(Setting).where(Setting.key == CHAT_ATTACHMENTS_BACKFILLED_KEY)
        )
        await session.run_sync(mark)
        # With chats, bootstrap leaves it to the backfill, on every start.
        assert await session.get(Setting, CHAT_ATTACHMENTS_BACKFILLED_KEY) is None
        await session.execute(sa.delete(Conversation))
        await session.run_sync(mark)
        await session.run_sync(mark)
        assert await session.get(Setting, CHAT_ATTACHMENTS_BACKFILLED_KEY) is not None
