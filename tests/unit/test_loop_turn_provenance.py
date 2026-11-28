"""Loop fires and /goal continuations through the real TurnScheduler admission and turn run."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, StepContext
from cognis.core.conversation_drivers import ConversationDriverService
from cognis.core.events import Event, EventBus, EventType
from cognis.core.follow_up_currency import FollowUpCurrencyRegistry
from cognis.core.followups import (
    GOAL_NOT_MET_REASON,
    TOOL_CALL_CEILING_CONTINUATION_REASON,
    ContinuationFollowUp,
    FollowUpOriginKind,
    LoopFollowUp,
    build_automatic_continuation_follow_up,
)
from cognis.core.session import _to_conversation_model, _to_session_model
from cognis.core.turn_scheduler import TurnScheduler, _TurnControl
from cognis.models.agent import AgentDefinition
from cognis.models.session import EventAppendResult
from cognis.models.workflow import StepDefinition
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, Base, ConversationDriverRow, User
from cognis.store.queries import (
    create_conversation,
    create_session,
    get_conversation,
    get_session_row,
)

OWNER = "owner@example.com"
CONVERSATION = "conv-loop-prov"
SESSION = "sess-loop-prov"


class _Guardrails:
    async def record_events(self, **kwargs: Any) -> EventAppendResult:
        count = len(kwargs["events"])
        return EventAppendResult(ok=True, count=count, first_seq=42, last_seq=41 + count)


class _Turns:
    """What each turn's agent run could see: its loop controls and their effect."""

    def __init__(self, drivers: ConversationDriverService) -> None:
        self.loop = object.__new__(AgentLoop)
        self.loop._conversation_drivers = drivers
        self.exposed: list[set[str]] = []
        self.loop_next_results: list[dict[str, Any]] = []
        self.fail = False

    async def run_direct_turn(self, **kwargs: Any) -> Any:
        if self.fail:
            raise RuntimeError("provider unavailable")
        # The direct-turn entrypoint builds the turn's StepContext from these values.
        ctx = StepContext(
            step_definition=StepDefinition(name="direct", type="run", prompt=""),
            session=kwargs["session"],
            conversation=kwargs["conversation"],
            agent=AgentDefinition(agent_id="agent", owner_email=OWNER, name="Agent"),
            policy=CHAT_POLICY,
            system_initiated=kwargs["system_initiated"],
            follow_up=kwargs["follow_up"],
        )
        await self.loop._resolve_loop_scope(ctx)
        names = {d.name for d in self.loop._build_controller_tool_exposure(ctx).definitions}
        self.exposed.append(names & {"loop_next", "loop_stop"})
        self.loop_next_results.append(
            await self.loop._handle_loop_tool(
                ctx, "loop_next", {"delay_seconds": 120, "reason": "CI running"}
            )
        )
        return SimpleNamespace(content="done", attachments=[])


@pytest.fixture
async def env(tmp_path: Any) -> Any:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/loop-prov.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory() as db:
        db.add(User(email=OWNER, name="Owner", role="user"))
        await db.flush()
        db.add(Agent(agent_id="agent", owner_email=OWNER, name="Agent"))
        await db.flush()
        await create_conversation(db, OWNER, "agent", "web", conversation_id=CONVERSATION)
        await create_session(db, CONVERSATION, OWNER, "agent", session_id=SESSION)
        row = await get_conversation(db, CONVERSATION)
        assert row is not None
        row.active_session_id = SESSION
        await db.commit()

    bus = EventBus()
    providers = SimpleNamespace(
        guardrails=_Guardrails(),
        executor=SimpleNamespace(list_active=AsyncMock(return_value=[])),
    )
    session_cache = SimpleNamespace(
        append_recorded_events=AsyncMock(),
        refresh=AsyncMock(return_value=SimpleNamespace(last_event_seq=1)),
        get_context_usage=lambda _session_id: None,
        get_entry=lambda _session_id: None,
    )
    currency = FollowUpCurrencyRegistry()
    scheduler = TurnScheduler(
        session_factory=factory,
        workflow_engine=SimpleNamespace(),
        decision_engine=SimpleNamespace(decide=AsyncMock(return_value=None)),
        task_queue=SimpleNamespace(),
        session_manager=SimpleNamespace(refresh_intaris_session_policy=AsyncMock()),
        session_cache=session_cache,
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
    drivers = ConversationDriverService(
        session_factory=factory,
        turn_scheduler=scheduler,
        event_bus=bus,
        providers=providers,
        session_cache=session_cache,
        owner_id="controller-a",
        rng=random.Random(3),
    )
    currency.register(FollowUpOriginKind.LOOP, drivers.is_fire_current)
    turns = _Turns(drivers)
    scheduler._workflow_engine = turns  # type: ignore[assignment]
    # Admission runs for real; the admitted turn is run below through _run_turn.
    scheduler.submit_turn = AsyncMock(return_value=None)  # type: ignore[method-assign]
    scheduler._touch_conversation = AsyncMock()  # type: ignore[method-assign]
    scheduler._mark_follow_up_handled = AsyncMock()  # type: ignore[method-assign]
    scheduler._adopt_late_intaris_title = AsyncMock()  # type: ignore[method-assign]
    scheduler._load_visible_conversation_title = AsyncMock(return_value="Chat")  # type: ignore[method-assign]
    lifecycle: list[Event] = []

    async def record(event: Event) -> None:
        lifecycle.append(event)

    bus.subscribe(EventType.TURN_COMPLETED, record)
    bus.subscribe(EventType.TURN_ERROR, record)

    async def run_turn(follow_up: Any, turn_id: str) -> Event:
        async with factory() as db:
            conversation = _to_conversation_model(await get_conversation(db, CONVERSATION))
            session = _to_session_model(await get_session_row(db, SESSION))
        await scheduler._run_turn(
            conversation=conversation,
            session=session,
            agent=AgentDefinition(agent_id="agent", owner_email=OWNER, name="Agent", execution={}),
            content="" if follow_up is not None else "hello",
            user_email=OWNER,
            attachments=[],
            outbound_attachments=None,
            attachment_notice=None,
            attachment_context=None,
            system_initiated=follow_up is not None,
            follow_up=follow_up,
            channel_deliverable=False,
            delivery_id=None,
            delivery_fallback_text=None,
            bootstrap_wait_for_intention=False,
            cancel_event=asyncio.Event(),
            turn_control=_TurnControl(),
            turn_id=turn_id,
        )
        [event] = [item for item in lifecycle if item.data.get("turn_id") == turn_id]
        return event

    yield SimpleNamespace(
        factory=factory,
        scheduler=scheduler,
        drivers=drivers,
        turns=turns,
        run_turn=run_turn,
    )
    await engine.dispose()


async def test_goal_turn_during_a_loop_iteration_cannot_control_the_loop(env: Any) -> None:
    created = await env.drivers.create_loop(
        conversation_id=CONVERSATION, owner_email=OWNER, prompt="watch CI", interval_seconds=None
    )
    await env.drivers.run_due()
    [admission] = env.scheduler.submit_turn.await_args_list
    fire = admission.kwargs["follow_up"]
    assert isinstance(fire, LoopFollowUp) and fire.driver_id == created.driver_id

    loop_done = await env.run_turn(fire, "turn-loop")
    # A /goal continuation is admitted while the loop's iteration is still unsettled.
    goal = ContinuationFollowUp(
        follow_up_id="goal:conv-loop-prov:1",
        mode="integrate",
        origin_kind="continuation",
        relevance_hint="same_thread",
        required_action="integrate_result",
        status="completed",
        reason=GOAL_NOT_MET_REASON,
        attempt=1,
        max_attempts=5,
        condition="all tests pass",
    )
    goal_done = await env.run_turn(goal, "turn-goal")
    ceiling = build_automatic_continuation_follow_up(
        conversation_id=CONVERSATION,
        turn_id="turn-loop",
        reason=TOOL_CALL_CEILING_CONTINUATION_REASON,
        metadata={},
        prior_follow_up=fire,
    )
    ceiling_done = await env.run_turn(ceiling, "turn-loop-cont")
    user_done = await env.run_turn(None, "turn-user")

    assert env.turns.exposed == [
        {"loop_next", "loop_stop"},
        set(),
        {"loop_next", "loop_stop"},
        set(),
    ]
    assert [result.get("status") for result in env.turns.loop_next_results] == [
        "scheduled",
        None,
        "scheduled",
        None,
    ]
    assert env.turns.loop_next_results[1] == {"error": "This turn was not started by a loop."}
    assert [
        event.data["follow_up_origin_kind"]
        for event in (loop_done, goal_done, ceiling_done, user_done)
    ] == ["loop", "continuation", "loop", None]
    assert loop_done.type == EventType.TURN_COMPLETED
    assert loop_done.data["loop_fire"] == {"driver_id": created.driver_id, "fire_seq": 1}
    assert goal_done.data["loop_fire"] is None

    async with env.factory() as db:
        row = await db.get(ConversationDriverRow, created.driver_id)
    assert row is not None and row.status == "active" and row.iteration_started_at is not None
    assert row.pending_delay_seconds == 120


async def test_loop_stopped_after_its_fire_was_reserved_admits_no_turn(env: Any) -> None:
    created = await env.drivers.create_loop(
        conversation_id=CONVERSATION, owner_email=OWNER, prompt="watch CI", interval_seconds=600
    )
    request = env.scheduler.request_follow_up_turn

    async def stop_then_request(conversation_id: str, follow_up: Any) -> Any:
        # The reservation is committed; the user stops the loop before admission.
        await env.drivers.stop(created.driver_id, OWNER)
        return await request(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = stop_then_request
    await env.drivers.run_due()

    assert env.scheduler.submit_turn.await_args_list == []
    async with env.factory() as db:
        row = await db.get(ConversationDriverRow, created.driver_id)
    assert row is not None
    assert (row.status, row.iteration_started_at, row.iterations) == ("stopped", None, 0)


async def test_failed_loop_turn_reports_its_iteration(env: Any) -> None:
    created = await env.drivers.create_loop(
        conversation_id=CONVERSATION, owner_email=OWNER, prompt="watch CI", interval_seconds=600
    )
    await env.drivers.run_due()
    [admission] = env.scheduler.submit_turn.await_args_list
    env.turns.fail = True

    failed = await env.run_turn(admission.kwargs["follow_up"], "turn-loop")

    assert failed.type == EventType.TURN_ERROR
    assert failed.data["follow_up_origin_kind"] == "loop"
    assert failed.data["loop_fire"] == {"driver_id": created.driver_id, "fire_seq": 1}
