"""Private side threads through their HTTP routes, /btw and real forked-child turns.

Every thread runs a real ``AgentLoop`` turn on a forked child of the
conversation's session; only the model, Intaris and the executor are fakes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import select, update

from cognis.api.authentication import AuthenticatedUser
from cognis.api.chat_v2.event_store import IntarisSessionEventStore
from cognis.api.chat_v2.routes import router as chat_v2_router
from cognis.api.chat_v2.schemas import TimelineScope
from cognis.api.routes.side_threads import router as side_threads_router
from cognis.api.websocket import _authorize_chat_v2_scope
from cognis.core.commands import CommandDispatcher
from cognis.core.events import Event, EventBus, EventType
from cognis.core.session import SessionManager
from cognis.core.side_threads import SideThreadService
from cognis.providers.llm.retry import LLMContextOverflowError
from cognis.providers.llm.usage_attribution import controller_request
from cognis.providers.llm.usage_capture import UsageCapture
from cognis.providers.llm.usage_scope import current_usage_execution
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.models import Conversation, CoordinationLeaseRow, Session
from cognis.store.queries import list_active_delegation_sessions, list_conversation_sessions
from tests.unit.test_agent_hooks import factory  # noqa: F401
from tests.unit.test_forked_child_requests import _ScriptedLLM, _source_turn_then_fork

OWNER = "owner@hooks.test"
OTHER = "other@hooks.test"
CONVERSATION = "conv-hooks"
SELECTION = "prompt cache"


class _GatedLLM(_ScriptedLLM):
    """Scripted model that can hold a turn open and records each request's purpose."""

    gate: asyncio.Event | None = None
    overflow: bool = False
    purposes: list[str | None]
    # Publishes a conversation notice from inside the turn, like the agent loop's
    # recovery and pressure notices do.
    notice_bus: EventBus | None = None
    # Seconds between streamed characters of a text answer; None sends it whole.
    piece_delay: float | None = None
    # Text the next request streams before the provider rejects a tool call,
    # which abandons that response and retries.
    abandoned_text: str | None = None
    # Text each next request streams before its scripted response, so a tool
    # call response also saves an answer segment.
    lead_texts: list[str] | None = None
    # The request (1-based) that waits for ``gate``; None makes every one wait.
    gated_request: int | None = None

    async def stream_generate(self, messages: list[dict[str, Any]], **kwargs: Any):
        binding = current_usage_execution.get()
        self.purposes.append(binding.purpose if binding else None)
        if self.notice_bus is not None:
            await self.notice_bus.publish(
                Event(
                    type=EventType.SYSTEM_NOTICE,
                    data={"conversation_id": CONVERSATION, "text": "Context is full."},
                )
            )
        if self.gate is not None and self.gated_request in (None, len(self.purposes)):
            await self.gate.wait()
        if self.overflow:
            raise LLMContextOverflowError(provider_id="anthropic", model_id="fork-model")
        if self.abandoned_text is not None:
            abandoned, self.abandoned_text = self.abandoned_text, None
            for piece in self._pieces(abandoned):
                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                await asyncio.sleep(self.piece_delay or 0)
            yield {
                "mid_stream_failure": True,
                "error": "Model attempted to call tool `ghost` which was not in request.tools",
            }
            return
        if self.lead_texts:
            lead = self.lead_texts.pop(0)
            yield {"choices": [{"delta": {"content": lead}, "finish_reason": None}]}
        async for chunk in super().stream_generate(messages, **kwargs):
            choice = chunk["choices"][0]
            text = choice["delta"].get("content")
            if self.piece_delay is None or not text:
                yield chunk
                continue
            pieces = self._pieces(text)
            for index, piece in enumerate(pieces):
                last = index == len(pieces) - 1
                yield {
                    "choices": [
                        {
                            "delta": {"content": piece},
                            "finish_reason": choice["finish_reason"] if last else None,
                        }
                    ]
                }
                await asyncio.sleep(self.piece_delay)

    @staticmethod
    def _pieces(text: str) -> list[str]:
        """Stream one character at a time, a leading blank line as one piece."""
        if text.startswith("\n\n"):
            return ["\n\n", *text[2:]]
        return list(text)


class _Harness(SimpleNamespace):
    async def request(self, method: str, url: str, *, user: str = OWNER, **kwargs: Any):
        return await self.client.request(method, url, headers={"x-user": user}, **kwargs)

    async def settled(self, thread_id: str, *, user: str = OWNER) -> dict[str, Any]:
        for _ in range(500):
            response = await self.request("GET", f"/api/v1/side-threads/{thread_id}", user=user)
            assert response.status_code == 200, response.text
            if response.json()["status"] != "running":
                return response.json()
            await asyncio.sleep(0.01)
        raise AssertionError("side thread did not settle")

    async def thread_row(self, thread_id: str) -> Session:
        async with self.factory() as db:
            row = await db.get(Session, thread_id)
        assert row is not None
        return row


def _service(setup: Any, factory: Any, event_bus: EventBus) -> SideThreadService:  # noqa: F811
    streams = setup.loop.providers.guardrails
    return SideThreadService(
        session_factory=factory,
        session_manager=SessionManager(factory, SimpleNamespace(guardrails=streams), setup.cache),
        providers=SimpleNamespace(guardrails=streams),
        session_cache=setup.cache,
        agent_loop=setup.loop,
        agent_registry=SimpleNamespace(get=AsyncMock(return_value=setup.agent)),
        lease_store=DatabaseLeaseStore(factory),
        event_bus=event_bus,
        after_item_resolver=AsyncMock(return_value="item-after"),
    )


@pytest_asyncio.fixture
async def harness(factory) -> AsyncIterator[_Harness]:  # noqa: F811
    child_script: list[Any] = [
        "Explained.",
        "Follow-up answer.",
        "Third answer.",
        "Fourth answer.",
        "Fifth answer.",
    ]
    setup = await _source_turn_then_fork(
        factory, [[("read", {"path": "a.py"})], "Source answer.", *child_script]
    )
    setup.llm.__class__ = _GatedLLM
    setup.llm.purposes = []
    event_bus = EventBus()
    updates: list[dict[str, Any]] = []

    async def collect(event: Any) -> None:
        updates.append(dict(event.data))

    event_bus.subscribe(EventType.SIDE_THREAD_UPDATED, collect)
    published: list[Any] = []

    async def record(event: Any) -> None:
        published.append(event)

    # Stands in for the WebSocket fan-out: it sees everything on the bus.
    event_bus.subscribe_all(record)
    setup.loop.event_bus = event_bus
    service = _service(setup, factory, event_bus)
    scheduler = SimpleNamespace(
        durable_running_turn_state=AsyncMock(return_value={"turn_id": "main-turn"}),
        has_active_turn=lambda conversation_id: True,
    )
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:
        email = request.headers["x-user"]
        role = "viewer" if email.startswith("viewer") else "user"
        request.state.user = AuthenticatedUser(email, role)
        return await call_next(request)

    app.include_router(side_threads_router)
    app.include_router(chat_v2_router)
    app.state.session_factory = factory
    app.state.side_thread_service = service
    app.state.turn_scheduler = scheduler
    dispatcher = CommandDispatcher(
        session_factory=factory,
        session_manager=None,
        session_cache=setup.cache,
        compaction_strategy=None,
        providers=SimpleNamespace(guardrails=setup.loop.providers.guardrails),
        pause_waiter=None,
        notification_service=None,
        turn_scheduler=scheduler,
        side_thread_service=service,
    )
    app.state.command_dispatcher = dispatcher
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield _Harness(
            client=client,
            factory=factory,
            service=service,
            setup=setup,
            updates=updates,
            published=published,
            event_bus=event_bus,
            app=app,
            streams=setup.loop.providers.guardrails,
            dispatcher=dispatcher,
        )
    if setup.llm.gate is not None:
        setup.llm.gate.set()
    await service.stop()
    await setup.cache.aclose()


def _explain(question: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "explain",
        "anchor": {
            "source_item_id": "assistant:msg-1",
            "source_event_id": "evt-7",
            "field_path": ["content"],
            "start": 10,
            "end": 10 + len(SELECTION),
            "text_digest": "sha256:abc",
        },
        "quote": SELECTION,
        "context_before": "It reads the",
        "context_after": "of the main chat.",
    }
    if question is not None:
        body["question"] = question
    return body


@pytest.mark.asyncio
async def test_explain_runs_a_private_read_only_fork_and_continues(harness: _Harness) -> None:
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain("Why?")
    )
    assert created.status_code == 202, created.text
    thread = created.json()
    assert thread["status"] == "running"
    assert thread["kind"] == "explain"
    assert thread["anchor"]["text_digest"] == "sha256:abc"
    assert thread["after_item_id"] is None
    assert thread["turn_count"] == 1
    assert thread["follow_up_allowed"] is False

    done = await harness.settled(thread["thread_id"])
    assert done["status"] == "completed"
    assert done["question"] == "Why?"
    assert done["answer_preview"] == "Explained."
    assert done["follow_up_allowed"] is True

    # The first child request extends the main chat's request and asks briefly.
    source_request, child_request = harness.setup.llm.requests[1], harness.setup.llm.requests[2]
    prefix = source_request["messages"]
    assert child_request["messages"][: len(prefix)] == prefix
    prompt = json.dumps(child_request["messages"][len(prefix) :])
    assert "Answer briefly and directly" in prompt
    assert "will be refused" in prompt
    assert SELECTION in prompt
    assert child_request["tools"] == source_request["tools"]
    # Recorded from the fork on: every side-thread request carries its own purpose.
    assert harness.setup.llm.purposes == ["side_thread"]

    followed = await harness.request(
        "POST",
        f"/api/v1/side-threads/{thread['thread_id']}/messages",
        json={"content": "And then?"},
    )
    assert followed.status_code == 202, followed.text
    assert followed.json()["turn_count"] == 2
    done = await harness.settled(thread["thread_id"])
    assert done["answer_preview"] == "Follow-up answer."
    assert done["question"] == "Why?"

    # No quote, question or answer text is copied into Cognis metadata.
    row = await harness.thread_row(thread["thread_id"])
    stored = json.dumps(
        [row.delegation_metadata, row.delegation_task, row.result_content, row.result_summary]
    )
    for text in (SELECTION, "Why?", "Explained.", "Follow-up answer.", "And then?"):
        assert text not in stored
    assert row.delegation_mode == "side_thread"
    statuses = [update["thread_id"] for update in harness.updates if update["user_email"] == OWNER]
    assert statuses.count(thread["thread_id"]) >= 4

    listed = await harness.request("GET", f"/api/v1/conversations/{CONVERSATION}/side-threads")
    assert [item["thread_id"] for item in listed.json()["threads"]] == [thread["thread_id"]]

    # Conversation session and delegation listings never include the thread.
    async with harness.factory() as db:
        children = await list_conversation_sessions(db, CONVERSATION, parent_only=True)
    assert thread["thread_id"] not in {session.session_id for session in children}


def _serve_session_scopes(harness: _Harness) -> None:
    """Wire the Chat v2 session-scope routes to the harness's event streams."""
    reader = IntarisSessionEventStore(harness.streams)
    reader.authority_token = "authority"  # type: ignore[attr-defined]
    harness.app.state.cached_event_store = SimpleNamespace(bind=lambda _authority: reader)
    harness.app.state.agent_registry = SimpleNamespace(
        get_system_agent=lambda _agent_id: SimpleNamespace(owner_email=OWNER)
    )
    harness.app.state.chat_v2_cursor_secret = "cursor-secret"
    harness.app.state.artifact_store = SimpleNamespace()  # no attachments to hydrate


@pytest.mark.asyncio
async def test_an_unanswered_thread_is_a_valid_empty_history(harness: _Harness) -> None:
    _serve_session_scopes(harness)
    async with harness.factory() as db:
        parent = await db.get(Conversation, CONVERSATION)
        assert parent is not None and parent.created_at is not None
        # The parent chat has history; the thread does not yet.
        parent.last_message_at = parent.created_at + timedelta(minutes=5)
        await db.commit()
    harness.setup.llm.gate = asyncio.Event()
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain("Why?")
    )
    thread_id = created.json()["thread_id"]
    # Forked, prompt recorded and the model call started, but nothing answered.
    for _ in range(500):
        if harness.setup.llm.purposes:
            break
        await asyncio.sleep(0.01)
    assert (await harness.thread_row(thread_id)).delegation_metadata["side_thread_state"][
        "boundary_seq"
    ] is not None

    harness.app.state.turn_scheduler = None
    snapshot = await harness.request("GET", f"/api/v1/chat/v2/sessions/{thread_id}/snapshot")
    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert body["timeline"]["items"] == []
    assert body["timeline"]["has_more_before"] is False
    assert body["conversation"]["has_message_history"] is False

    harness.setup.llm.gate.set()
    await harness.settled(thread_id)
    synced = await harness.request(
        "GET",
        f"/api/v1/chat/v2/sessions/{thread_id}/sync",
        params={"cursor": body["cursor"]},
    )
    assert synced.status_code == 200, synced.text
    ops = synced.json()["ops"]
    answers = [
        op["item"]["content"]
        for op in ops
        if op["op"] == "upsert_item" and op["item"]["kind"] == "message"
    ]
    assert answers == ["Explained."]
    conversation_ops = [op for op in ops if op["op"] == "replace_conversation"]
    assert conversation_ops[0]["conversation"]["has_message_history"] is True


@pytest.mark.asyncio
async def test_thread_transcript_shows_only_its_own_answers(harness: _Harness) -> None:
    _serve_session_scopes(harness)
    original_read = harness.streams.read_events

    async def prompt_not_recorded_yet(session_id: str, *args: Any, **kwargs: Any) -> Any:
        result = await original_read(session_id, *args, **kwargs)
        if kwargs.get("types") == ["user_message"]:
            # The create response's own read: let the whole turn finish (and its
            # worker be forgotten) first, then report the prompt as unread.
            for _ in range(500):
                async with harness.factory() as db:
                    row = await db.scalar(
                        select(Session).where(Session.delegation_mode == "side_thread")
                    )
                if row is not None and row.status != "active":
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            return result.model_copy(update={"events": []})
        return result

    # The create response does not wait for the turn to record its prompt.
    harness.streams.read_events = prompt_not_recorded_yet
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain("Why?")
    )
    harness.streams.read_events = original_read
    assert created.json()["question"] == "Why?"
    thread_id = created.json()["thread_id"]
    await harness.settled(thread_id)
    await harness.request(
        "POST", f"/api/v1/side-threads/{thread_id}/messages", json={"content": "And then?"}
    )
    await harness.settled(thread_id)

    # The thread is idle; the session scope has no running turn to overlay.
    harness.app.state.turn_scheduler = None
    snapshot = await harness.request("GET", f"/api/v1/chat/v2/sessions/{thread_id}/snapshot")
    assert snapshot.status_code == 200, snapshot.text
    timeline = snapshot.json()["timeline"]
    texts = [
        (item["role"], item["content"]) for item in timeline["items"] if item["kind"] == "message"
    ]
    # Neither the copied main-chat history nor the controller-built prompt.
    assert texts == [
        ("assistant", "Explained."),
        ("user", "And then?"),
        ("assistant", "Follow-up answer."),
    ]
    assert timeline["has_more_before"] is False
    synced = await harness.request(
        "GET",
        f"/api/v1/chat/v2/sessions/{thread_id}/sync",
        params={"cursor": snapshot.json()["cursor"]},
    )
    assert synced.status_code == 200, synced.text
    assert "Source answer." not in synced.text
    assert SELECTION not in synced.text


@pytest.mark.asyncio
async def test_follow_up_is_refused_while_running_and_after_rotation(harness: _Harness) -> None:
    harness.setup.llm.gate = asyncio.Event()
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    thread_id = created.json()["thread_id"]
    busy = await harness.request(
        "POST", f"/api/v1/side-threads/{thread_id}/messages", json={"content": "More?"}
    )
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "side_thread_busy"
    harness.setup.llm.gate.set()
    assert (await harness.settled(thread_id))["follow_up_allowed"] is True

    async with harness.factory() as db:
        db.add(
            Session(
                session_id="session-rotated",
                conversation_id=CONVERSATION,
                agent_id="agent-hooks",
                user_email=OWNER,
                previous_session_id="session-hooks",
            )
        )
        await db.execute(
            update(Conversation)
            .where(Conversation.conversation_id == CONVERSATION)
            .values(active_session_id="session-rotated")
        )
        await db.commit()
    assert (await harness.settled(thread_id))["follow_up_allowed"] is False
    stale = await harness.request(
        "POST", f"/api/v1/side-threads/{thread_id}/messages", json={"content": "More?"}
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "side_thread_stale"


@pytest.mark.asyncio
async def test_side_threads_are_private_to_their_requester(harness: _Harness) -> None:
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    thread_id = created.json()["thread_id"]
    await harness.settled(thread_id)

    for method, url, body in (
        ("GET", f"/api/v1/side-threads/{thread_id}", None),
        ("POST", f"/api/v1/side-threads/{thread_id}/messages", {"content": "Hi"}),
    ):
        response = await harness.request(method, url, user=OTHER, json=body)
        assert response.status_code == 404, (method, url)
    listed = await harness.request(
        "GET", f"/api/v1/conversations/{CONVERSATION}/side-threads", user=OTHER
    )
    assert listed.json() == {"threads": []}
    foreign = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", user=OTHER, json=_explain()
    )
    assert foreign.status_code == 403
    viewer = await harness.request(
        "POST",
        f"/api/v1/conversations/{CONVERSATION}/side-threads",
        user="viewer@hooks.test",
        json=_explain(),
    )
    assert viewer.status_code == 403
    bad_anchor = _explain()
    bad_anchor["anchor"]["end"] += 3
    invalid = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=bad_anchor
    )
    assert invalid.status_code == 422

    # Session-scoped live timelines: the requester only, admins included.
    scope = TimelineScope(
        kind="session",
        key=f"session:{thread_id}",
        conversation_id=CONVERSATION,
        session_id=thread_id,
    )
    app = SimpleNamespace(state=SimpleNamespace(session_factory=harness.factory))
    owner = SimpleNamespace(user_email=OWNER, role="user")
    admin = SimpleNamespace(user_email="admin@hooks.test", role="admin")
    manager = SimpleNamespace(send_error=AsyncMock())
    assert await _authorize_chat_v2_scope(app, manager, owner, scope) is True
    assert await _authorize_chat_v2_scope(app, manager, admin, scope) is False
    assert manager.send_error.await_args.kwargs["code"] == "forbidden"


@pytest.mark.asyncio
async def test_btw_response_keeps_the_question_of_a_turn_that_failed_early(
    harness: _Harness,
) -> None:
    agent = await harness.service._agent_registry.get("agent")
    # Admission finds the agent; the turn does not, so it fails before its prompt.
    harness.service._agent_registry.get = AsyncMock(side_effect=[agent, None])
    original_read = harness.streams.read_events

    async def after_the_turn_ended(session_id: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("types") == ["user_message"]:
            for _ in range(500):
                async with harness.factory() as db:
                    row = await db.scalar(
                        select(Session).where(Session.delegation_mode == "side_thread")
                    )
                if row is not None and row.status != "active":
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
        return await original_read(session_id, *args, **kwargs)

    harness.streams.read_events = after_the_turn_ended
    url = f"/api/v1/chat/v2/conversations/{CONVERSATION}/commands/txn-btw-early"
    response = await harness.request("PUT", url, json={"content": "/btw  why did it fail?"})
    thread = response.json()["data"]["thread"]
    assert (thread["status"], thread["question"]) == ("failed", "why did it fail?")

    # A replay shows the current view; the question was never stored.
    replay = await harness.request("PUT", url, json={"content": "/btw  why did it fail?"})
    assert replay.json()["status"] == "duplicate"
    assert replay.json()["data"]["thread"]["question"] == ""


@pytest.mark.asyncio
async def test_btw_starts_beside_a_busy_turn_and_replays_its_receipt(harness: _Harness) -> None:
    url = f"/api/v1/chat/v2/conversations/{CONVERSATION}/commands/txn-btw"
    response = await harness.request("PUT", url, json={"content": "/btw what is a fork?"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result_type"] == "side_thread_started"
    thread = body["data"]["thread"]
    assert thread["kind"] == "btw"
    assert thread["after_item_id"] == "item-after"
    assert thread["anchor"] is None

    done = await harness.settled(thread["thread_id"])
    assert done["question"] == "what is a fork?"
    assert done["answer_preview"] == "Explained."

    replay = await harness.request("PUT", url, json={"content": "/btw what is a fork?"})
    assert replay.json()["status"] == "duplicate"
    assert replay.json()["data"]["thread"]["status"] == "completed"

    usage = await harness.request(
        "PUT",
        f"/api/v1/chat/v2/conversations/{CONVERSATION}/commands/txn-bare",
        json={"content": "/btw"},
    )
    assert usage.json()["result_type"] == "error"
    assert usage.json()["text"] == "Usage: /btw <question>"

    # Transports without side-thread cards refuse instead of starting a thread.
    result = await harness.dispatcher.dispatch(
        "/btw elsewhere?",
        conversation=harness.setup.conversation,
        session=harness.setup.source,
        agent=harness.setup.agent,
        user_email=OWNER,
        has_busy_turn=True,
    )
    assert result is not None
    assert (result.type, result.text) == ("error", "/btw is available in the web and app chat.")
    listed = await harness.request("GET", f"/api/v1/conversations/{CONVERSATION}/side-threads")
    assert len(listed.json()["threads"]) == 1


@pytest.mark.asyncio
async def test_running_threads_are_capped_and_end_visibly_after_owner_loss(
    harness: _Harness,
) -> None:
    harness.setup.llm.gate = asyncio.Event()
    # Concurrent creates race for the last slot; admission lets exactly three in.
    responses = await asyncio.gather(
        *(
            harness.request(
                "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
            )
            for _ in range(4)
        )
    )
    assert sorted(response.status_code for response in responses) == [202, 202, 202, 429]
    capped = next(response for response in responses if response.status_code == 429)
    assert capped.json()["detail"]["code"] == "side_thread_limit"
    ids = [response.json()["thread_id"] for response in responses if response.status_code == 202]
    url = f"/api/v1/chat/v2/conversations/{CONVERSATION}/commands/txn-capped"
    for _ in range(2):  # The receipt replays the refusal.
        refused = await harness.request("PUT", url, json={"content": "/btw one more?"})
        assert refused.status_code == 429
        assert refused.json()["detail"]["code"] == "side_thread_limit"
    # Running side threads are not delegations or background work of the chat.
    async with harness.factory() as db:
        delegations = await list_active_delegation_sessions(db, user_email=OWNER)
    assert not set(ids) & {session.session_id for session in delegations}

    # A controller crash: the owner stops renewing and its lease expires.
    async with harness.factory() as db:
        await db.execute(
            update(CoordinationLeaseRow)
            .where(CoordinationLeaseRow.resource_key.startswith(f"side-thread:{CONVERSATION}:"))
            .values(owner_id="crashed-controller", lease_expires_at=CoordinationLeaseRow.created_at)
        )
        await db.commit()
    restarted = _service(harness.setup, harness.factory, EventBus())
    assert sorted(await restarted.reconcile_orphaned()) == sorted(ids)
    for thread_id in ids:
        view = await restarted.get(user_email=OWNER, thread_id=thread_id)
        assert (view.status, view.follow_up_allowed) == ("failed", False)
    async with harness.factory() as db:
        states = (await db.scalars(select(Session).where(Session.session_id.in_(ids)))).all()
    assert {row.delegation_metadata["side_thread_state"]["failure_reason"] for row in states} == {
        "interrupted"
    }
    # The stale owner's turns cannot overwrite the recovered outcome.
    harness.setup.llm.gate.set()
    await harness.service.stop()
    for thread_id in ids:
        assert (await harness.settled(thread_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_btw_never_starts_the_main_session(harness: _Harness) -> None:
    async with harness.factory() as db:
        db.add(
            Conversation(
                conversation_id="conv-empty",
                agent_id="agent-hooks",
                user_email=OWNER,
                context_type="web",
            )
        )
        await db.commit()
    refused = await harness.request(
        "PUT",
        "/api/v1/chat/v2/conversations/conv-empty/commands/txn-empty",
        json={"content": "/btw a private question"},
    )
    assert refused.status_code == 409
    async with harness.factory() as db:
        sessions = (
            await db.scalars(select(Session).where(Session.conversation_id == "conv-empty"))
        ).all()
        conversation = await db.get(Conversation, "conv-empty")
    assert sessions == []
    assert conversation is not None and conversation.active_session_id is None


@pytest.mark.asyncio
async def test_shutdown_ends_a_running_thread_as_interrupted(harness: _Harness) -> None:
    harness.setup.llm.gate = asyncio.Event()
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    thread_id = created.json()["thread_id"]
    await harness.service.stop()
    row = await harness.thread_row(thread_id)
    assert row.delegation_metadata["side_thread_state"]["status"] == "failed"
    assert row.delegation_metadata["side_thread_state"]["failure_reason"] == "interrupted"
    assert row.status == "idle"
    assert (await harness.settled(thread_id))["follow_up_allowed"] is False


@pytest.mark.asyncio
async def test_btw_forks_a_running_turn_with_an_unanswered_tool_call(harness: _Harness) -> None:
    """The fork boundary may cut through an in-flight tool batch of the main turn."""
    streams = harness.streams
    source = streams.streams["session-hooks"]
    call = next(event for event in source if event["type"] == "tool_call")
    pending = json.loads(json.dumps(call))
    pending.pop("seq")
    data = pending["data"]
    for key in ("call_id", "tool_call_id", "id"):
        if key in data:
            data[key] = "call_in_flight"
    streams.seed("session-hooks", [pending])

    response = await harness.request(
        "PUT",
        f"/api/v1/chat/v2/conversations/{CONVERSATION}/commands/txn-inflight",
        json={"content": "/btw status?"},
    )
    thread_id = response.json()["data"]["thread"]["thread_id"]
    done = await harness.settled(thread_id)
    assert done["status"] == "completed", done

    request = harness.setup.llm.requests[-1]
    messages = request["messages"]
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    calls = {call["id"] for m in messages for call in m.get("tool_calls") or []}
    assert "call_in_flight" in calls
    for index, message in enumerate(messages):
        for tool_call in message.get("tool_calls") or []:
            assert tool_call["id"] in answered, tool_call["id"]
            # Every tool use is answered before the conversation moves on.
            following = messages[index + 1]
            assert following.get("role") == "tool"


@pytest.mark.asyncio
async def test_a_full_context_fails_visibly_instead_of_compacting(harness: _Harness) -> None:
    harness.setup.llm.overflow = True
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    thread_id = created.json()["thread_id"]
    done = await harness.settled(thread_id)
    assert (done["status"], done["follow_up_allowed"]) == ("failed", False)
    row = await harness.thread_row(thread_id)
    assert row.delegation_metadata["side_thread_state"]["failure_reason"] == "context_full"
    # The child never rotated to a compacted continuation.
    async with harness.factory() as db:
        continuations = (
            await db.scalars(select(Session).where(Session.previous_session_id == thread_id))
        ).all()
    assert continuations == []


@pytest.mark.asyncio
async def test_turn_notices_never_reach_the_parent_conversation(harness: _Harness) -> None:
    harness.setup.llm.notice_bus = harness.event_bus
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    done = await harness.settled(created.json()["thread_id"])
    assert done["status"] == "completed"
    seen = {
        event.type
        for event in harness.published
        if event.data.get("conversation_id") == CONVERSATION
    }
    # Only the requester-scoped status updates leave the private turn.
    assert EventType.SYSTEM_NOTICE not in seen
    assert EventType.SIDE_THREAD_UPDATED in seen
    # The same notice from outside a side thread still reaches subscribers.
    await harness.event_bus.publish(
        Event(type=EventType.SYSTEM_NOTICE, data={"conversation_id": CONVERSATION})
    )
    assert harness.published[-1].type == EventType.SYSTEM_NOTICE


def _socket(user_email: str) -> MagicMock:
    """A connected WebSocket that records everything sent to it."""
    socket = MagicMock()
    socket.user_email = user_email
    socket.chat_v2_scopes = {}
    socket.send_json = AsyncMock()
    return socket


@pytest.mark.asyncio
async def test_the_answer_streams_to_its_requester_only(harness: _Harness) -> None:
    from cognis.api.websocket import WebSocketConnectionManager

    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(event_bus=harness.event_bus, side_thread_service=harness.service)
        )
    )
    requester, colleague = _socket(OWNER), _socket(OTHER)
    manager._connections = {"requester": requester, "colleague": colleague}  # noqa: SLF001
    manager._by_user[OWNER].add("requester")  # noqa: SLF001
    manager._by_user[OTHER].add("colleague")  # noqa: SLF001
    # Both watch the parent conversation (a shared project chat).
    for registry in (manager._by_conversation, manager._by_chat_v2_conversation):  # noqa: SLF001
        registry[CONVERSATION].update({"requester", "colleague"})
    harness.setup.llm.piece_delay = 0.05

    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    thread_id = created.json()["thread_id"]
    assert (await harness.settled(thread_id))["answer_preview"] == "Explained."
    turn_id = (await harness.thread_row(thread_id)).delegation_metadata["side_thread"][
        "initial_turn_id"
    ]

    sent = [call.args[0] for call in requester.send_json.await_args_list]
    deltas = [message for message in sent if message["type"] == "side_thread_delta"]
    texts = [message["text"] for message in deltas]
    # Throttled: fewer messages than streamed characters, each replacing the text.
    assert 2 <= len(texts) < len("Explained.")
    assert texts[-1] == "Explained."
    assert all("Explained.".startswith(text) for text in texts)
    assert [len(text) for text in texts] == sorted({len(text) for text in texts})
    assert [message["seq"] for message in deltas] == sorted({m["seq"] for m in deltas})
    assert {(m["thread_id"], m["conversation_id"], m["turn_id"], m["cycle"]) for m in deltas} == {
        (thread_id, CONVERSATION, turn_id, deltas[0]["cycle"])
    }
    # Every delta arrives before the update announcing the saved answer.
    saved = next(
        index
        for index, message in enumerate(sent)
        if message["type"] == "side_thread_updated"
        and message["thread"]["answer_preview"] == "Explained."
    )
    assert all(message["type"] != "side_thread_delta" for message in sent[saved:])
    assert sent[saved - 1] == deltas[-1]

    # Neither another user nor the parent conversation's other subscribers see it.
    assert "Explained" not in repr(colleague.mock_calls)
    assert "side_thread_delta" not in repr(colleague.mock_calls)

    # A follow-up's deltas continue the thread's seq order.
    requester.send_json.reset_mock()
    followed = await harness.request(
        "POST", f"/api/v1/side-threads/{thread_id}/messages", json={"content": "More?"}
    )
    assert followed.status_code == 202, followed.text
    await harness.settled(thread_id)
    later = [
        call.args[0]
        for call in requester.send_json.await_args_list
        if call.args[0]["type"] == "side_thread_delta"
    ]
    assert later and min(m["seq"] for m in later) > deltas[-1]["seq"]
    assert {m["turn_id"] for m in later} != {turn_id}


class _SharedRedis:
    """One Redis pub/sub broker shared by every replica of a test."""

    def __init__(self) -> None:
        self.subscribers: list[asyncio.Queue[dict[str, Any]]] = []

    async def publish(self, _channel: str | bytes, message: bytes) -> bool:
        for queue in self.subscribers:
            queue.put_nowait({"data": message})
        return True

    def create_pubsub(self) -> _SharedPubSub:
        return _SharedPubSub(self)


class _SharedPubSub:
    def __init__(self, broker: _SharedRedis) -> None:
        self._broker = broker
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def subscribe(self, *_channels: str | bytes) -> bool:
        self._broker.subscribers.append(self._queue)
        return True

    async def listen(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            yield await self._queue.get()

    async def aclose(self) -> None:
        if self._queue in self._broker.subscribers:
            self._broker.subscribers.remove(self._queue)


def _replica(event_bus: EventBus, service: Any, sockets: dict[str, MagicMock]) -> Any:
    """A WebSocket manager on one controller replica with the given connections."""
    from cognis.api.websocket import WebSocketConnectionManager

    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(event_bus=event_bus, side_thread_service=service))
    )
    for connection_id, socket in sockets.items():
        manager._connections[connection_id] = socket  # noqa: SLF001
        manager._by_user[socket.user_email].add(connection_id)  # noqa: SLF001
    return manager


@pytest.mark.asyncio
async def test_the_answer_streams_to_a_requester_on_another_replica(harness: _Harness) -> None:
    from cognis.core.side_thread_deltas import SideThreadDeltaRelay

    broker = _SharedRedis()
    other_bus = EventBus()
    # The requester has a tab on each replica; a colleague is on the other one.
    here, there, colleague = _socket(OWNER), _socket(OWNER), _socket(OTHER)
    _replica(harness.event_bus, harness.service, {"here": here})
    _replica(other_bus, harness.service, {"there": there, "colleague": colleague})
    relays = [
        SideThreadDeltaRelay(redis_service=cast(Any, broker), event_bus=bus)
        for bus in (harness.event_bus, other_bus)
    ]
    harness.service._delta_relay = relays[0]  # noqa: SLF001 - the turn runs on this replica
    for relay in relays:
        await relay.start()
    try:
        for _ in range(100):
            if len(broker.subscribers) == 2:
                break
            await asyncio.sleep(0.01)
        harness.setup.llm.piece_delay = 0.05

        created = await harness.request(
            "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
        )
        await harness.settled(created.json()["thread_id"])

        def deltas(socket: MagicMock) -> list[tuple[int, str]]:
            return [
                (call.args[0]["seq"], call.args[0]["text"])
                for call in socket.send_json.await_args_list
                if call.args[0]["type"] == "side_thread_delta"
            ]

        for _ in range(100):
            if deltas(there) and deltas(there)[-1][1] == "Explained.":
                break
            await asyncio.sleep(0.01)
        local = deltas(here)
        assert len(local) >= 2 and local[-1][1] == "Explained."
        # Every delta reaches the other replica, and the running replica's own
        # tab gets each one exactly once.
        assert deltas(there) == local
        assert len({seq for seq, _ in local}) == len(local)
        assert colleague.send_json.await_count == 0
    finally:
        for relay in relays:
            await relay.stop()


@pytest.mark.asyncio
async def test_a_relayed_delta_reaches_only_the_requester_of_a_running_turn(
    harness: _Harness,
) -> None:
    from cognis.core.side_thread_deltas import SideThreadDeltaRelay

    other_bus = EventBus()
    owner, colleague = _socket(OWNER), _socket(OTHER)
    manager = _replica(other_bus, harness.service, {"owner": owner, "colleague": colleague})
    manager.app.state.cluster_signals = SimpleNamespace(
        owner_token_matches=lambda email, token: email == OWNER and token == "owner-token"
    )
    relay = SideThreadDeltaRelay(redis_service=cast(Any, _SharedRedis()), event_bus=other_bus)
    # Segments A and B are saved (each with a tool call after it); the third
    # response holds the turn open.
    llm = harness.setup.llm
    llm.script[0:1] = [[("read", {"path": "a.py"})], [("read", {"path": "a.py"})], "Done."]
    llm.lead_texts = ["Segment A.", "Segment B."]
    llm.gate, llm.gated_request = asyncio.Event(), 3
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    thread_id = created.json()["thread_id"]
    for _ in range(500):
        if len(llm.purposes) == 3:
            break
        await asyncio.sleep(0.01)
    state = (await harness.thread_row(thread_id)).delegation_metadata["side_thread_state"]
    turn_id, seal = state["turn_id"], state["delta_seal"]
    assert state["status"] == "running"

    async def relayed(seq: int, *, user: str = OWNER) -> None:
        # A message as another replica's relay publishes it.
        delta = {
            "type": "side_thread_delta",
            "thread_id": thread_id,
            "conversation_id": CONVERSATION,
            "turn_id": turn_id,
            "cycle": 0,
            "text": f"text {seq}",
            "seq": seq,
        }
        payload = {"origin": "remote", "user_email": user, "delta": delta}
        await relay.receive(json.dumps(payload).encode())

    def received(socket: MagicMock) -> list[int]:
        return [
            call.args[0]["seq"]
            for call in socket.send_json.await_args_list
            if call.args[0]["type"] == "side_thread_delta"
        ]

    # A's notification reaches this replica only after B is saved, so the view
    # it sends already shows B.
    await other_bus.publish(
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={
                "kind": "side_thread_changed",
                "scope": {"owner_token": "owner-token", "session_id": thread_id},
                "revision": "segment-a",
            },
        )
    )
    updates = [
        call.args[0]["thread"]
        for call in owner.send_json.await_args_list
        if call.args[0]["type"] == "side_thread_updated"
    ]
    assert "Segment B." in json.dumps(updates[-1])
    # B's last delta arrives late over Redis, after the view showing B.
    await relayed(seal)
    # The relay names a requester the thread does not have.
    await relayed(seal + 1, user=OTHER)
    # Text of the response still streaming.
    await relayed(seal + 2)
    llm.gate.set()
    await harness.settled(thread_id)
    # Text that arrives after the turn's outcome.
    await relayed(seal + 3)

    assert received(owner) == [seal + 2]
    assert received(colleague) == []


@pytest.mark.asyncio
async def test_a_retried_response_streams_only_its_own_text(harness: _Harness) -> None:
    deltas: list[Event] = []

    async def collect(event: Event) -> None:
        deltas.append(event)

    harness.event_bus.subscribe(EventType.SIDE_THREAD_DELTA, collect)
    harness.setup.llm.piece_delay = 0.01
    # The first response is abandoned when the provider rejects a tool call;
    # the retry's answer really starts with a blank line.
    harness.setup.llm.abandoned_text = "Draft"
    harness.setup.llm.script[0] = "\n\nExplained."

    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    done = await harness.settled(created.json()["thread_id"])
    assert done["status"] == "completed"

    by_cycle: dict[int, list[str]] = {}
    for event in deltas:
        by_cycle.setdefault(event.data["cycle"], []).append(event.data["text"])
    abandoned, answered = (by_cycle[cycle] for cycle in sorted(by_cycle))
    # Only what was sent before the rejection; the rest is never flushed.
    assert abandoned and all(len(text) < len("Draft") for text in abandoned)
    # The answer's own leading blank line stays, with no separator added.
    assert answered[-1] == "\n\nExplained."
    assert all(text.startswith("\n\n") for text in answered)


@pytest.mark.asyncio
async def test_a_failed_delta_publish_does_not_fail_the_turn(harness: _Harness) -> None:
    harness.setup.llm.piece_delay = 0.05
    attempts: list[str] = []

    async def unreachable(event: Event) -> None:
        if event.type == EventType.SIDE_THREAD_DELTA:
            attempts.append(event.data["text"])
            raise ConnectionError("fan-out down")

    original_publish = harness.event_bus.publish

    async def failing_publish(event: Event) -> None:
        await unreachable(event)
        await original_publish(event)

    harness.event_bus.publish = failing_publish  # type: ignore[method-assign]
    created = await harness.request(
        "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
    )
    done = await harness.settled(created.json()["thread_id"])
    assert (done["status"], done["answer_preview"]) == ("completed", "Explained.")
    assert attempts and attempts[-1] == "Explained."


@pytest.mark.asyncio
async def test_an_incomplete_fork_cannot_be_continued(harness: _Harness) -> None:
    original = harness.streams.read_events

    async def boundary_unavailable(session_id: str, *args: Any, **kwargs: Any) -> Any:
        if session_id.startswith("sess_"):
            raise ConnectionError("intaris unavailable")
        return await original(session_id, *args, **kwargs)

    harness.streams.read_events = boundary_unavailable
    with pytest.raises(ConnectionError):
        await harness.request(
            "POST", f"/api/v1/conversations/{CONVERSATION}/side-threads", json=_explain()
        )
    harness.streams.read_events = original
    async with harness.factory() as db:
        row = await db.scalar(select(Session).where(Session.delegation_mode == "side_thread"))
    assert row is not None
    assert row.delegation_metadata["side_thread_state"]["failure_reason"] == ("provisioning_failed")
    view = await harness.settled(row.session_id)
    assert (view["status"], view["follow_up_allowed"]) == ("failed", False)
    refused = await harness.request(
        "POST", f"/api/v1/side-threads/{row.session_id}/messages", json={"content": "Hi"}
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "side_thread_stale"


def _stream_store(stream: list[dict[str, Any]]) -> IntarisSessionEventStore:
    """A Chat v2 event store over a fixed Intaris stream."""
    from cognis.models.session import EventReadResult

    async def read_events(session_id: str, **kwargs: Any) -> EventReadResult:
        selected = [
            event
            for event in stream
            if event["seq"] > kwargs.get("after_seq", 0)
            and event["seq"] < (kwargs.get("before_seq") or len(stream) + 1)
        ]
        limit = kwargs.get("last_n") or kwargs.get("limit") or len(selected)
        has_more = len(selected) > limit
        selected = selected[-limit:] if "before_seq" in kwargs else selected[:limit]
        return EventReadResult(events=selected, last_seq=len(stream), has_more=has_more)

    return IntarisSessionEventStore(SimpleNamespace(read_events=read_events))


def _forked_stream() -> list[dict[str, Any]]:
    """Three copied events, the first prompt (turn-1), then the answer."""
    return [
        {"seq": 1, "type": "user_message", "data": {"role": "user", "content": "Main"}},
        {"seq": 2, "type": "assistant_message", "data": {"content": "Main answer"}},
        {"seq": 3, "type": "lifecycle", "data": {"event": "history_copy_completed"}},
        {
            "seq": 4,
            "type": "user_message",
            "data": {"role": "user", "content": "Prompt", "turn_id": "turn-1"},
        },
        {"seq": 5, "type": "assistant_message", "data": {"content": "Answer"}},
    ]


@pytest.mark.asyncio
async def test_an_unforked_thread_has_an_empty_watermark() -> None:
    from cognis.api.chat_v2.side_thread_transcript import SideThreadTranscriptReader
    from cognis.core.side_threads import TranscriptBoundary

    store = _stream_store(_forked_stream())
    provisioning = SideThreadTranscriptReader(store, TranscriptBoundary(None, "turn-1"))
    forked = SideThreadTranscriptReader(store, TranscriptBoundary(3, "turn-1"))

    # A cursor taken before the boundary exists must not start past the answer.
    assert (await provisioning.read_session_high_watermark(session_id="s")).last_seq == 0
    assert (await forked.read_session_high_watermark(session_id="s")).last_seq == 5


@pytest.mark.asyncio
async def test_paging_back_over_the_hidden_prompt_ends_at_the_boundary() -> None:
    from cognis.api.chat_v2.side_thread_transcript import SideThreadTranscriptReader
    from cognis.core.side_threads import TranscriptBoundary

    reader = SideThreadTranscriptReader(
        _stream_store(_forked_stream()), TranscriptBoundary(3, "turn-1")
    )

    newest = await reader.read_session_events(
        session_id="s", before_seq=6, limit=1, direction="backward"
    )
    assert [event.seq for event in newest.events] == [5]
    assert newest.has_more_before is True
    # The next page holds only the hidden prompt: paging ends, it never claims
    # more history without events to continue from.
    older = await reader.read_session_events(
        session_id="s", before_seq=5, limit=1, direction="backward"
    )
    assert (older.events, older.has_more_before) == ([], False)


@pytest.mark.asyncio
async def test_btw_follows_the_item_the_main_timeline_shows() -> None:
    from cognis.api.routes.side_threads import after_item_resolver
    from cognis.models.session import SessionModel

    # A delegate call, then more hidden events than the old resolver window and
    # pairing lookback covered (but fewer than the snapshot window), then the
    # delegation result right before the fork point.
    stream: list[dict[str, Any]] = [
        {"seq": 1, "type": "user_message", "data": {"role": "user", "content": "Go"}},
        {
            "seq": 2,
            "type": "tool_call",
            "data": {"call_id": "call-d", "name": "delegate", "arguments": {}},
        },
        *(
            {"seq": seq, "type": "lifecycle", "data": {"event": "context_projection"}}
            for seq in range(3, 603)
        ),
        {
            "seq": 603,
            "type": "delegation",
            "data": {"call_id": "call-d", "child_session_id": "child-1", "status": "complete"},
        },
    ]

    resolve = after_item_resolver(_stream_store(stream))
    source = SessionModel(
        session_id="session-hooks",
        conversation_id=CONVERSATION,
        agent_id="agent-hooks",
        user_email=OWNER,
    )

    # The main timeline folds the delegation into its tool card.
    assert await resolve(source, OWNER, 603) == "tool:call-d"


def test_controller_usage_records_the_side_thread_purpose() -> None:
    from cognis.providers.llm.usage_scope import UsageExecutionBinding

    token = current_usage_execution.set(
        UsageExecutionBinding(
            actor=OWNER,
            session_id="sess-thread",
            conversation_id=CONVERSATION,
            agent_id="agent-hooks",
            purpose="side_thread",
        )
    )
    try:
        request = controller_request(
            UsageCapture(
                sink=SimpleNamespace(try_emit=lambda _: True),
                controller_owner_id="controller_usage",
                coverage_epoch_id="epoch_usage",
            ),
            actor=OWNER,
            purpose="chat",
            model=None,
            kwargs={},
        )
    finally:
        current_usage_execution.reset(token)
    assert request is not None
    assert request.attribution.purpose == "side_thread"
