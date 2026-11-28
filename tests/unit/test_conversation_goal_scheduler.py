"""`/goal` through the real TurnScheduler follow-up admission and channel delivery."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from cognis.channels.delivery import ChannelDeliveryService
from cognis.core.agent_loop import PauseWaiter
from cognis.core.commands import CommandDispatcher
from cognis.core.conversation_goal import ConversationGoalService, parse_goal
from cognis.core.events import Event, EventBus, EventType
from cognis.core.follow_up_currency import FollowUpCurrencyRegistry
from cognis.core.followups import (
    ContinuationFollowUp,
    FollowUpOriginKind,
    LoopFollowUp,
    loop_follow_up_id,
)
from cognis.core.session import _to_conversation_model
from cognis.core.session_cache import CachedEvent
from cognis.core.turn_scheduler import TurnScheduler, _QueuedMessage, _TurnControl
from cognis.models.channel import ChannelCapabilities
from cognis.models.workflow import StepEvaluation
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.database import create_engine, create_session_factory
from cognis.store.direct_turns import (
    DirectTurnStatus,
    DirectTurnStore,
    MaterializedDirectTurnPayload,
    conversation_lease_key,
)
from cognis.store.models import Agent, Base, ChannelDeliveryOutboxRow, FollowUpIntentRow, User
from cognis.store.queries import create_conversation, create_session, get_conversation

OWNER = "owner@example.com"
CONVERSATION = "conv-goal-int"
SESSION = "sess-goal-int"


class _SessionCache:
    def __init__(self) -> None:
        self.events: list[CachedEvent] = []

    def add(self, kind: str, data: dict[str, Any]) -> None:
        self.events.append(CachedEvent(seq=len(self.events) + 1, type=kind, data=data))

    def get_entry(self, session_id: str) -> Any:
        return SimpleNamespace(
            initialized=True,
            canonical_stale=False,
            events=list(self.events),
            last_event_seq=len(self.events),
            intaris_session_id=session_id,
        )

    async def append_recorded_events(self, *args: Any) -> None:
        return None

    async def refresh(self, session: Any) -> Any:
        return self.get_entry(session.session_id)

    def get_context_usage(self, session_id: str) -> None:
        return None


class _Evaluator:
    def __init__(self) -> None:
        self.verdicts: list[StepEvaluation] = []
        self.before_verdict: Any = None
        self.calls: list[dict[str, Any]] = []

    async def evaluate(self, **kwargs: Any) -> StepEvaluation:
        self.calls.append(kwargs)
        if self.before_verdict is not None:
            await self.before_verdict()
        return self.verdicts.pop(0)


class _Adapter:
    capabilities = ChannelCapabilities(supports_idempotent_send=True)

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, outbound: Any) -> str:
        self.sent.append(outbound.content)
        return f"$msg{len(self.sent)}"


class _Manager:
    def __init__(self, adapter: _Adapter) -> None:
        self.adapter = adapter
        self._artifact_store = None

    def find_adapter_for_channel(self, channel_type: str, account_id: str) -> tuple[Any, Any]:
        return self.adapter, object()


def _verdict(decision: str, feedback: str | None = None) -> StepEvaluation:
    return StepEvaluation(decision=decision, reasoning="judged", feedback=feedback)  # type: ignore[arg-type]


async def _env(tmp_path: Any, *, channel: bool = False) -> SimpleNamespace:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/goal-int.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory() as db:
        db.add(User(email=OWNER, name="Owner", role="user"))
        await db.flush()
        db.add(Agent(agent_id="agent", owner_email=OWNER, name="Agent"))
        await db.flush()
        await create_conversation(
            db,
            OWNER,
            "agent",
            "matrix" if channel else "web",
            conversation_id=CONVERSATION,
            context_ref="matrix:acct-1:!room:1" if channel else None,
        )
        await create_session(db, CONVERSATION, OWNER, "agent", session_id=SESSION)
        row = await get_conversation(db, CONVERSATION)
        assert row is not None
        row.active_session_id = SESSION
        await db.commit()

    bus = EventBus()
    cache = _SessionCache()
    providers = SimpleNamespace(
        guardrails=SimpleNamespace(
            record_events=AsyncMock(return_value=SimpleNamespace(ok=True, count=1))
        ),
        executor=SimpleNamespace(list_active=AsyncMock(return_value=[])),
    )
    currency = FollowUpCurrencyRegistry()
    scheduler = TurnScheduler(
        session_factory=factory,
        workflow_engine=SimpleNamespace(),
        decision_engine=SimpleNamespace(),
        task_queue=SimpleNamespace(),
        session_manager=SimpleNamespace(),
        session_cache=cache,
        compaction_strategy=SimpleNamespace(),
        agent_loop=SimpleNamespace(),
        pause_waiter=PauseWaiter(),
        notification_service=SimpleNamespace(),
        providers=providers,
        artifact_store=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        event_bus=bus,
        follow_up_currency=currency,
    )
    # Running an admitted turn is outside this boundary; record admissions.
    scheduler.submit_turn = AsyncMock(return_value=None)  # type: ignore[method-assign]
    scheduler.cancel_turn = AsyncMock(return_value=False)  # type: ignore[method-assign]
    evaluator = _Evaluator()
    service = ConversationGoalService(
        session_factory=factory,
        providers=providers,
        scheduler=scheduler,
        session_cache=cache,
        event_bus=bus,
        step_evaluator=evaluator,
    )
    currency.register(FollowUpOriginKind.CONTINUATION, service.is_follow_up_current)
    service.start()
    dispatcher = CommandDispatcher(
        session_factory=factory,
        session_manager=None,
        session_cache=cache,
        compaction_strategy=None,
        providers=providers,
        pause_waiter=PauseWaiter(),
        notification_service=None,
        turn_scheduler=scheduler,
        goal_service=service,
    )
    adapter = _Adapter()
    delivery = ChannelDeliveryService(
        session_factory=factory,
        event_bus=bus,
        channel_manager_ref=lambda: _Manager(adapter),
    )

    async def command(text: str) -> Any:
        async with factory() as db:
            conversation = _to_conversation_model(await get_conversation(db, CONVERSATION))
        return await dispatcher.dispatch(
            text,
            conversation=conversation,
            session=SimpleNamespace(session_id=SESSION),  # type: ignore[arg-type]
            agent=SimpleNamespace(agent_id="agent", owner_email=OWNER),  # type: ignore[arg-type]
            user_email=OWNER,
        )

    async def finish_turn(turn_id: str, *, origin_kind: str | None = None) -> None:
        cache.add(
            "tool_call",
            {"name": "bash", "arguments": {"command": "make test"}, "turn_id": turn_id},
        )
        cache.add("assistant_message", {"content": f"reply {turn_id}", "turn_id": turn_id})
        await bus.publish(
            Event(
                type=EventType.TURN_COMPLETED,
                data={
                    "conversation_id": CONVERSATION,
                    "session_id": SESSION,
                    "turn_id": turn_id,
                    "last_seq": len(cache.events),
                    "follow_up_origin_kind": origin_kind,
                },
            )
        )
        await service.join_idle()

    async def goal() -> Any:
        async with factory() as db:
            return parse_goal((await get_conversation(db, CONVERSATION)).context_data)

    async def intent_statuses() -> dict[str, str]:
        async with factory() as db:
            rows = (await db.execute(select(FollowUpIntentRow))).scalars().all()
            return {row.follow_up_id: row.status for row in rows}

    def admitted() -> list[Any]:
        return [call.kwargs["follow_up"] for call in scheduler.submit_turn.await_args_list]

    async def close() -> None:
        await service.stop()
        await engine.dispose()

    return SimpleNamespace(
        bus=bus,
        factory=factory,
        scheduler=scheduler,
        service=service,
        evaluator=evaluator,
        dispatcher=dispatcher,
        adapter=adapter,
        delivery=delivery,
        command=command,
        finish_turn=finish_turn,
        goal=goal,
        intent_statuses=intent_statuses,
        admitted=admitted,
        close=close,
    )


@pytest.mark.anyio
async def test_stop_during_evaluation_admits_no_further_goal_turn(tmp_path: Any) -> None:
    env = await _env(tmp_path)
    try:
        await env.command("/goal all tests pass")
        assert [item.attempt for item in env.admitted()] == [1]

        async def stop() -> None:
            await env.dispatcher.stop_conversation(CONVERSATION, user_email=OWNER)

        env.evaluator.before_verdict = stop
        env.evaluator.verdicts = [_verdict("revise", "fix the last test")]
        await env.finish_turn("turn-1")

        assert (await env.goal()).status == "paused"
        assert len(env.admitted()) == 1
    finally:
        await env.close()


@pytest.mark.anyio
async def test_clear_drops_a_goal_turn_still_waiting_for_admission(tmp_path: Any) -> None:
    env = await _env(tmp_path)
    try:
        # The first admission attempt is rejected as transient (queue full), so
        # the intent stays pending for recovery.
        env.scheduler.submit_turn.return_value = SimpleNamespace(
            code="queue_full", message="full", recoverable=True, transient=True
        )
        env.scheduler._publish_turn_error = AsyncMock()  # type: ignore[method-assign]
        await env.command("/goal all tests pass")
        [pending] = env.admitted()
        assert (await env.intent_statuses())[pending.follow_up_id] == "pending"

        cleared = await env.command("/goal clear")
        env.scheduler.submit_turn.return_value = None
        env.scheduler.submit_turn.reset_mock()
        await env.scheduler.recover_follow_up_intents()

        assert cleared.text == "Goal cleared."
        assert env.admitted() == []
        assert (await env.intent_statuses())[pending.follow_up_id] == "failed"
    finally:
        await env.close()


@pytest.mark.anyio
async def test_resume_after_a_dropped_goal_turn_admits_a_new_one(tmp_path: Any) -> None:
    env = await _env(tmp_path)
    try:
        env.scheduler.submit_turn.return_value = SimpleNamespace(
            code="queue_full", message="full", recoverable=True, transient=True
        )
        env.scheduler._publish_turn_error = AsyncMock()  # type: ignore[method-assign]
        await env.command("/goal ship the release")
        [dropped] = env.admitted()
        await env.dispatcher.stop_conversation(CONVERSATION, user_email=OWNER)
        env.scheduler.submit_turn.return_value = None
        env.scheduler.submit_turn.reset_mock()
        await env.scheduler.recover_follow_up_intents()
        assert env.admitted() == []

        resumed = await env.command("/goal resume")

        assert resumed.type == "system_message"
        [fresh] = env.admitted()
        assert fresh.follow_up_id != dropped.follow_up_id
        assert fresh.condition == "ship the release"
        statuses = await env.intent_statuses()
        assert statuses[dropped.follow_up_id] == "failed"
        assert (await env.goal()).status == "active"
    finally:
        await env.close()


@pytest.mark.anyio
async def test_failing_currency_check_keeps_the_goal_turn_recoverable(tmp_path: Any) -> None:
    env = await _env(tmp_path)
    try:
        service = env.dispatcher._goal_service
        healthy = service.is_follow_up_current
        service.is_follow_up_current = AsyncMock(side_effect=RuntimeError("db down"))
        env.scheduler._follow_up_currency = FollowUpCurrencyRegistry()
        env.scheduler._follow_up_currency.register(
            FollowUpOriginKind.CONTINUATION, service.is_follow_up_current
        )

        await env.command("/goal all tests pass")

        assert env.admitted() == []
        assert list((await env.intent_statuses()).values()) == ["pending"]
        env.scheduler._follow_up_currency = FollowUpCurrencyRegistry()
        env.scheduler._follow_up_currency.register(FollowUpOriginKind.CONTINUATION, healthy)
        await env.scheduler.recover_follow_up_intents()
        assert [item.condition for item in env.admitted()] == ["all tests pass"]
    finally:
        await env.close()


@pytest.mark.anyio
async def test_loop_fire_in_a_goal_chat_is_not_a_goal_turn(tmp_path: Any) -> None:
    env = await _env(tmp_path)
    try:
        await env.command("/goal all tests pass --max 5")
        [first] = env.admitted()
        assert isinstance(first, ContinuationFollowUp) and first.attempt == 1

        fire = LoopFollowUp(
            follow_up_id=loop_follow_up_id("loop_0123456789", 1),
            mode="integrate",
            origin_kind="loop",
            relevance_hint="same_thread",
            required_action="integrate_result",
            status="completed",
            driver_id="loop_0123456789",
            fire_seq=1,
            trigger="interval",
            prompt="report CI status",
            iteration=1,
            interval_seconds=600,
        )
        await env.bus.publish(
            Event(
                type=EventType.FOLLOW_UP_TURN_REQUESTED,
                data={"conversation_id": CONVERSATION, "follow_up": fire.model_dump(mode="json")},
            )
        )
        assert [item.follow_up_id for item in env.admitted()] == [
            first.follow_up_id,
            fire.follow_up_id,
        ]

        await env.finish_turn("loop-turn", origin_kind="loop")
        goal = await env.goal()
        assert (goal.status, goal.turns) == ("active", 0)
        assert env.evaluator.calls == []

        env.evaluator.verdicts = [_verdict("revise", "one test still fails")]
        await env.finish_turn("turn-1")

        goal = await env.goal()
        assert (goal.status, goal.turns) == ("active", 1)
        # Loop output is ordinary evidence for the next goal evaluation.
        content = env.evaluator.calls[0]["step_output"].content
        assert "reply turn-1" in content and "reply loop-turn" in content
        continuation = env.admitted()[-1]
        assert isinstance(continuation, ContinuationFollowUp)
        assert (continuation.attempt, continuation.feedback) == (2, "one test still fails")
        assert goal.pending_follow_up_id == continuation.follow_up_id
    finally:
        await env.close()


@pytest.mark.anyio
async def test_not_met_during_a_loop_with_queued_steering_runs_the_goal_turn_next(
    tmp_path: Any,
) -> None:
    env = await _env(tmp_path)
    scheduler = env.scheduler
    try:
        await env.command("/goal all tests pass")
        # A loop fire is running and the user queued a steering message.
        control = _TurnControl()
        scheduler._turn_controls[CONVERSATION] = control
        scheduler._turn_sessions[CONVERSATION] = SESSION
        queue = scheduler._queued_messages[CONVERSATION]
        queue.append(_QueuedMessage(content="user steer", user_email=OWNER))
        started: list[Any] = []

        async def submit_turn(conversation_id: str, content: str, **kwargs: Any) -> None:
            # Like submit_turn: a new turn queues behind the active one.
            if kwargs.get("queued_message_id") is None and conversation_id in (
                scheduler._turn_controls
            ):
                queue.append(
                    _QueuedMessage(
                        content=content,
                        user_email=kwargs["user_email"],
                        system_initiated=kwargs.get("system_initiated", False),
                        follow_up=kwargs.get("follow_up"),
                    )
                )
            else:
                started.append(kwargs.get("follow_up") or content)

        absorbed: list[list[str]] = []

        async def run_loop_turn(**kwargs: Any) -> Any:
            # The previous goal turn is judged while the loop fire runs.
            env.evaluator.verdicts = [_verdict("revise", "one test still fails")]
            await env.finish_turn("turn-1")
            batch = await kwargs["consume_boundary_batch"]("after_tool_cycle")
            absorbed.append([item["content"] for item in batch])
            return SimpleNamespace(content="loop reply", attachments=[])

        scheduler.submit_turn.side_effect = submit_turn
        scheduler._workflow_engine = SimpleNamespace(run_direct_turn=run_loop_turn)
        scheduler._decision_engine = SimpleNamespace(
            decide=AsyncMock(return_value=SimpleNamespace(decision="inline"))
        )
        scheduler._touch_conversation = AsyncMock()  # type: ignore[method-assign]
        scheduler._mark_follow_up_handled = AsyncMock()  # type: ignore[method-assign]
        scheduler._persist_follow_up_turn_notice = AsyncMock()  # type: ignore[method-assign]
        scheduler._publish_turn_completed = AsyncMock()  # type: ignore[method-assign]
        fire = LoopFollowUp(
            follow_up_id=loop_follow_up_id("loop_0123456789", 1),
            mode="integrate",
            origin_kind="loop",
            relevance_hint="same_thread",
            required_action="integrate_result",
            status="completed",
            driver_id="loop_0123456789",
            fire_seq=1,
            trigger="interval",
            prompt="report CI status",
            iteration=1,
            interval_seconds=600,
        )

        await scheduler._run_turn(
            conversation=SimpleNamespace(conversation_id=CONVERSATION, title="", user_email=OWNER),
            session=SimpleNamespace(session_id=SESSION),
            agent=SimpleNamespace(agent_id="agent", owner_email=OWNER),
            content="",
            user_email=OWNER,
            attachments=[],
            outbound_attachments=None,
            attachment_notice=None,
            attachment_context=None,
            system_initiated=True,
            follow_up=fire,
            channel_deliverable=False,
            delivery_id=None,
            delivery_fallback_text=None,
            bootstrap_wait_for_intention=False,
            cancel_event=AsyncMock(),
            turn_control=control,
            turn_observers=(),
        )

        # The loop absorbed the steering; the goal turn runs as the next turn.
        assert absorbed == [["user steer"]]
        [continuation] = started
        assert isinstance(continuation, ContinuationFollowUp)
        assert (continuation.attempt, continuation.feedback) == (2, "one test still fails")
        assert (await env.goal()).pending_follow_up_id == continuation.follow_up_id
    finally:
        await env.close()


@pytest.mark.anyio
@pytest.mark.parametrize("withdrawal", ["user_turn_meets_goal", "stop"])
async def test_queued_goal_turn_withdrawn_before_it_starts_is_dropped(
    tmp_path: Any, withdrawal: str
) -> None:
    env = await _env(tmp_path)
    store = DirectTurnStore(env.factory)
    env.scheduler._direct_turn_store = store
    try:
        await env.command("/goal all tests pass")
        env.evaluator.verdicts = [_verdict("revise", "one test still fails")]
        await env.finish_turn("turn-1")
        queued = env.admitted()[-1]
        assert queued.attempt == 2
        # Its durable request was claimed but had not started (as before a
        # restart), so revoking it cannot cancel it.
        admitted = await store.admit(
            conversation_id=CONVERSATION,
            session_id=SESSION,
            agent_id="agent",
            user_id=OWNER,
            idempotency_scope=f"test:{CONVERSATION}",
            idempotency_key=queued.follow_up_id,
            payload={
                "schema_version": 1,
                "content": "",
                "attachments": [],
                "metadata": {
                    "follow_up": queued.model_dump(mode="json"),
                    "system_initiated": True,
                },
            },
        )
        lease = await DatabaseLeaseStore(env.factory).acquire(
            conversation_lease_key(CONVERSATION), "controller:boot", ttl_seconds=60
        )
        assert lease is not None
        row = await store.claim(
            admitted.request.request_id,
            lease=lease,
            controller_id="controller",
            incarnation_id="boot",
        )
        assert row is not None
        env.scheduler.submit_turn.reset_mock()

        if withdrawal == "stop":
            await env.dispatcher.stop_conversation(CONVERSATION, user_email=OWNER)
        else:
            env.evaluator.verdicts = [_verdict("approved")]
            await env.finish_turn("turn-user")
        await env.scheduler._execute_claimed_direct_turn(
            row,
            MaterializedDirectTurnPayload(
                schema_version=1,
                content="",
                attachments=[],
                metadata={"follow_up": queued.model_dump(mode="json"), "system_initiated": True},
            ),
            SimpleNamespace(lease=lease),
        )

        assert env.admitted() == []
        settled = await store.get(row.request_id)
        assert settled is not None and settled.status == DirectTurnStatus.CANCELLED.value
        assert (await env.intent_statuses())[queued.follow_up_id] == "failed"
        expected = "met" if withdrawal == "user_turn_meets_goal" else "paused"
        assert (await env.goal()).status == expected
    finally:
        await env.close()


@pytest.mark.anyio
async def test_crash_before_publishing_a_replacement_goal_turn_leaves_it_recoverable(
    tmp_path: Any,
) -> None:
    env = await _env(tmp_path)
    try:
        await env.command("/goal all tests pass")
        # The first goal turn waits for admission (transiently rejected).
        env.scheduler.submit_turn.return_value = SimpleNamespace(
            code="queue_full", message="full", recoverable=True, transient=True
        )
        env.scheduler._publish_turn_error = AsyncMock()  # type: ignore[method-assign]
        env.evaluator.verdicts = [_verdict("revise", "first gap")]
        await env.finish_turn("turn-1")
        previous = env.admitted()[-1]

        # The user's turn is judged; the process stops after the goal state
        # is committed but before the replacement is published or the
        # previous one revoked.
        service_publish = env.service._publish
        env.service._publish = AsyncMock(side_effect=RuntimeError("process stopped"))
        env.evaluator.verdicts = [_verdict("revise", "second gap")]
        await env.finish_turn("turn-user")
        env.service._publish = service_publish
        goal = await env.goal()
        assert goal.pending_follow_up_id not in (None, previous.follow_up_id)

        env.scheduler.submit_turn.reset_mock()
        env.scheduler.submit_turn.return_value = None
        await env.scheduler.recover_follow_up_intents()

        [replacement] = env.admitted()
        assert replacement.follow_up_id == goal.pending_follow_up_id
        assert (replacement.attempt, replacement.feedback) == (3, "second gap")
        statuses = await env.intent_statuses()
        assert statuses[previous.follow_up_id] == "failed"
        assert statuses[replacement.follow_up_id] != "failed"
    finally:
        await env.close()


@pytest.mark.anyio
async def test_user_turn_evaluation_supersedes_a_goal_turn_not_yet_admitted(
    tmp_path: Any,
) -> None:
    env = await _env(tmp_path)
    try:
        await env.command("/goal all tests pass")
        # The goal turn is not met; its continuation cannot be admitted yet.
        env.scheduler.submit_turn.return_value = SimpleNamespace(
            code="queue_full", message="full", recoverable=True, transient=True
        )
        env.scheduler._publish_turn_error = AsyncMock()  # type: ignore[method-assign]
        env.evaluator.verdicts = [_verdict("revise", "first gap")]
        await env.finish_turn("turn-1")
        stale = env.admitted()[-1]
        assert (await env.intent_statuses())[stale.follow_up_id] == "pending"

        # The user's own turn runs and is judged; its continuation is current.
        env.scheduler.submit_turn.return_value = None
        env.evaluator.verdicts = [_verdict("revise", "second gap")]
        await env.finish_turn("turn-user")
        current = env.admitted()[-1]
        assert (current.attempt, current.feedback) == (3, "second gap")
        env.scheduler.submit_turn.reset_mock()

        # Recovery and a replayed live request both drop the superseded turn.
        await env.scheduler.recover_follow_up_intents()
        await env.bus.publish(
            Event(
                type=EventType.FOLLOW_UP_TURN_REQUESTED,
                data={"conversation_id": CONVERSATION, "follow_up": stale.model_dump(mode="json")},
            )
        )

        assert env.admitted() == []
        assert (await env.intent_statuses())[stale.follow_up_id] == "failed"
        goal = await env.goal()
        assert (goal.status, goal.turns, goal.pending_follow_up_id) == (
            "active",
            2,
            current.follow_up_id,
        )
    finally:
        await env.close()


@pytest.mark.anyio
async def test_channel_goal_met_on_first_turn_reaches_the_channel(tmp_path: Any) -> None:
    env = await _env(tmp_path, channel=True)
    notices: list[Event] = []

    async def record(event: Event) -> None:
        notices.append(event)

    env.bus.subscribe(EventType.SYSTEM_NOTICE, record)
    try:
        await env.command("/goal all tests pass")
        [first] = env.scheduler.submit_turn.await_args_list
        assert first.kwargs["channel_deliverable"] is True

        env.evaluator.verdicts = [_verdict("approved")]
        await env.finish_turn("turn-1")

        assert (await env.goal()).status == "met"
        async with env.factory() as db:
            rows = (
                (
                    await db.execute(
                        select(ChannelDeliveryOutboxRow).where(
                            ChannelDeliveryOutboxRow.source_type == "system_notice"
                        )
                    )
                )
                .scalars()
                .all()
            )
        # Only outcomes are forwarded; "Goal set" stays in the web timeline.
        assert [row.fallback_text for row in rows] == ["Goal met: all tests pass"]
        assert [row.chat_id for row in rows] == ["!room"]
        assert env.adapter.sent == ["Goal met: all tests pass"]

        # A replayed outcome notice is delivered once.
        [met] = [n for n in notices if n.data.get("goal_status") == "met"]
        await env.bus.publish(Event(type=EventType.SYSTEM_NOTICE, data=dict(met.data)))
        assert env.adapter.sent == ["Goal met: all tests pass"]
    finally:
        await env.close()
