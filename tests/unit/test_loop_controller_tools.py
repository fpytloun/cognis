"""Loop controller tools: exposure only in loop turns, validated arguments, admission."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, StepContext
from cognis.core.conversation_drivers import LoopError, LoopTurnScope
from cognis.core.events import EventBus
from cognis.core.followups import LoopFollowUp
from cognis.core.tool_arguments import validate_tool_arguments
from cognis.core.turn_scheduler import TurnError, TurnScheduler
from cognis.models.agent import AgentDefinition
from cognis.models.tool import tool_input_schema
from cognis.models.workflow import StepDefinition
from cognis.store.models import Base, ChannelDeliveryOutboxRow, FollowUpIntentRow
from cognis.tools.builtin.workflow import LOOP_NEXT_TOOL, LOOP_STOP_TOOL


def _fire(driver_id: str = "loop_0123456789", fire_seq: int = 2) -> LoopFollowUp:
    return LoopFollowUp(
        follow_up_id=f"loop:{driver_id}:{fire_seq}",
        mode="integrate",
        origin_kind="loop",
        relevance_hint="same_thread",
        required_action="integrate_result",
        status="completed",
        driver_id=driver_id,
        fire_seq=fire_seq,
        trigger="self_paced",
        prompt="check PR 412",
        iteration=fire_seq,
    )


def _ctx(scope: LoopTurnScope | None, follow_up: Any = None) -> StepContext:
    return StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=SimpleNamespace(session_id="loop-tools", intaris_session_id="loop-tools"),
        conversation=SimpleNamespace(conversation_id="chat", context=None),
        agent=AgentDefinition(agent_id="dobby", owner_email="filip@pytloun.cz", name="Dobby"),
        policy=CHAT_POLICY,
        system_initiated=follow_up is not None,
        follow_up=follow_up if follow_up is not None else (_fire() if scope else None),
        loop_scope=scope,
    )


def _exposed(ctx: StepContext) -> dict[str, str]:
    loop = object.__new__(AgentLoop)
    return {
        definition.name: definition.description
        for definition in loop._build_controller_tool_exposure(ctx).definitions
    }


def test_loop_tools_are_exposed_only_in_loop_turns() -> None:
    self_paced = _exposed(_ctx(LoopTurnScope("loop_0123456789", "self_paced", 2, 3600)))
    fixed = _exposed(_ctx(LoopTurnScope("loop_0123456789", "interval", 2, 300)))
    ordinary = _exposed(_ctx(None))

    assert {"loop_next", "loop_stop"} <= set(self_paced)
    assert "lasts 60 min" in self_paced["loop_next"]
    assert "loop_next" not in fixed and "loop_stop" in fixed
    assert not {"loop_next", "loop_stop"} & set(ordinary)


@pytest.mark.parametrize(
    "arguments",
    [
        {"delay_seconds": 59, "reason": "too soon"},
        {"delay_seconds": 3601, "reason": "too late"},
        {"delay_seconds": 600},
        {"delay_seconds": 600, "reason": ""},
    ],
)
def test_loop_next_arguments_outside_the_contract_are_rejected(arguments: dict) -> None:
    schema = tool_input_schema(LOOP_NEXT_TOOL)
    assert validate_tool_arguments("loop_next", arguments, schema=schema) is not None
    assert (
        validate_tool_arguments(
            "loop_next", {"delay_seconds": 60, "reason": "ok", "notify": True}, schema=schema
        )
        is None
    )
    assert validate_tool_arguments("loop_stop", {}, schema=tool_input_schema(LOOP_STOP_TOOL))


async def test_loop_tool_calls_reach_the_driver_of_their_iteration() -> None:
    drivers = SimpleNamespace(
        request_next=AsyncMock(return_value=SimpleNamespace(driver_id="loop_0123456789")),
        request_stop=AsyncMock(side_effect=LoopError("Loop loop_0123456789 is already stopped.")),
    )
    loop = object.__new__(AgentLoop)
    loop._conversation_drivers = drivers
    ctx = _ctx(LoopTurnScope("loop_0123456789", "self_paced", 2, 300))

    scheduled = await loop._handle_loop_tool(
        ctx, "loop_next", {"delay_seconds": 600, "reason": "CI running"}
    )
    stopped = await loop._handle_loop_tool(ctx, "loop_stop", {"reason": "merged"})
    outside = await loop._handle_loop_tool(_ctx(None), "loop_stop", {"reason": "merged"})
    # A scope that does not match the turn's own fire is never honoured.
    mismatched = await loop._handle_loop_tool(
        _ctx(LoopTurnScope("loop_0123456789", "self_paced", 2, 300), _fire(fire_seq=1)),
        "loop_stop",
        {"reason": "stale"},
    )

    assert scheduled["status"] == "scheduled"
    drivers.request_next.assert_awaited_once_with(
        conversation_id="chat",
        driver_id="loop_0123456789",
        fire_seq=2,
        delay_seconds=600,
        reason="CI running",
        notify=False,
    )
    drivers.request_stop.assert_awaited_once_with(
        conversation_id="chat", driver_id="loop_0123456789", fire_seq=2, reason="merged"
    )
    assert stopped == {"error": "Loop loop_0123456789 is already stopped."}
    assert outside == mismatched == {"error": "This turn was not started by a loop."}


async def test_busy_conversation_rejects_a_loop_fire_without_queue_or_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cognis.store.queries as queries

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'loop-fire.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    scheduler = TurnScheduler(
        session_factory=session_factory,
        workflow_engine=SimpleNamespace(),
        decision_engine=SimpleNamespace(),
        task_queue=SimpleNamespace(),
        session_manager=SimpleNamespace(),
        session_cache=SimpleNamespace(),
        compaction_strategy=SimpleNamespace(),
        agent_loop=SimpleNamespace(),
        pause_waiter=PauseWaiter(),
        notification_service=SimpleNamespace(),
        providers=SimpleNamespace(),
        artifact_store=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        event_bus=EventBus(),
    )
    # The conversation already has an active turn: submit_turn refuses an unqueued turn.
    submitted: list[bool] = []

    async def submit_turn(*_args: object, allow_queue: bool = True, **_kwargs: object):
        submitted.append(allow_queue)
        if allow_queue:
            return None
        return TurnError(
            code="queueing_not_allowed",
            message="A turn is already active for this conversation.",
            recoverable=True,
            transient=True,
        )

    scheduler.submit_turn = submit_turn  # type: ignore[method-assign]
    # The chat is bound to Signal: admission prepared a grace delivery for the fire.
    async with session_factory() as session:
        session.add(
            ChannelDeliveryOutboxRow(
                delivery_id="dlvq_loop",
                user_email="user@example.com",
                conversation_id="conv-1",
                source_type="follow_up",
                channel_type="signal",
                account_id="acct",
                chat_id="chat",
                status="pending",
                fallback_text="Loop iteration ran.",
            )
        )
        await session.commit()

    async def _delivery_intent(**_kwargs: object) -> tuple[str, bool, str]:
        return "dlvq_loop", True, "Loop iteration ran."

    scheduler._ensure_follow_up_channel_delivery_intent = _delivery_intent  # type: ignore[method-assign]

    async def _get_conversation(_session: object, conversation_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            conversation_id=conversation_id, user_email="user@example.com", active_session_id="s"
        )

    monkeypatch.setattr(queries, "get_conversation", _get_conversation)
    follow_up = LoopFollowUp(
        follow_up_id="loop:loop_0123456789:3",
        mode="integrate",
        origin_kind="loop",
        relevance_hint="same_thread",
        required_action="integrate_result",
        status="completed",
        driver_id="loop_0123456789",
        fire_seq=3,
        trigger="interval",
        prompt="check PR 412",
        iteration=3,
        interval_seconds=1800,
    )

    rejected = await scheduler.request_follow_up_turn("conv-1", follow_up)
    # A fire whose admission crashed after its intent was recorded stays with its driver.
    crashed = follow_up.model_copy(update={"follow_up_id": "loop:loop_0123456789:4"})
    async with session_factory() as session:
        await scheduler._persist_follow_up_intent(
            session, conversation_id="conv-1", follow_up=crashed.model_dump(mode="json")
        )
        await session.commit()
    await scheduler.recover_follow_up_intents()

    assert rejected is not None and rejected.code == "queueing_not_allowed"
    assert submitted == [False]
    async with session_factory() as session:
        intent = (
            await session.execute(
                select(FollowUpIntentRow).where(
                    FollowUpIntentRow.follow_up_id == follow_up.follow_up_id
                )
            )
        ).scalar_one()
    assert intent.status == "failed"
    async with session_factory() as session:
        delivery = await session.get(ChannelDeliveryOutboxRow, "dlvq_loop")
    assert delivery.status == "suppressed"
    await engine.dispose()
