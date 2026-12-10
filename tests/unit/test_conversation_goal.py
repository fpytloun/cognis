from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.core.commands import CommandDispatcher, is_system_slash_command_message
from cognis.core.conversation_goal import (
    ConversationGoalService,
    list_open_goal_summaries,
    parse_goal,
)
from cognis.core.events import Event, EventBus, EventType
from cognis.core.followups import (
    ContinuationFollowUp,
    build_automatic_continuation_follow_up,
    parse_follow_up_metadata,
    render_follow_up_block,
)
from cognis.core.session import _to_conversation_model
from cognis.core.session_cache import CachedEvent
from cognis.models.workflow import StepEvaluation
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, Base, NotificationRow, User
from cognis.store.queries import (
    create_conversation,
    create_session,
    get_conversation,
    update_conversation_context_data,
    upsert_setting,
)

OWNER = "owner@example.com"
CONVERSATION = "conv-goal"
SESSION = "sess-goal"


class _Scheduler:
    """Turn scheduler surface the goal service and command dispatcher read."""

    def __init__(self) -> None:
        self.running: dict[str, Any] | None = None
        self.queue: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    async def cancel_queued_message(self, conversation_id: str, queue_id: str) -> bool:
        self.cancelled.append(queue_id)
        return True

    def queued_count(self, conversation_id: str) -> int:
        return len(self.queue)

    def running_turn_state(self, conversation_id: str) -> dict[str, Any] | None:
        return self.running

    async def durable_running_turn_state(self, conversation_id: str) -> None:
        return None

    async def get_queued_messages(self, conversation_id: str) -> list[Any]:
        return list(self.queue)

    async def persist_follow_up_request(
        self, db: Any, conversation_id: str, follow_up: Any
    ) -> None:
        return None

    def has_active_turn(self, conversation_id: str) -> bool:
        return False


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


class _Evaluator:
    def __init__(self, *verdicts: StepEvaluation) -> None:
        self.verdicts = list(verdicts)
        self.calls: list[dict[str, Any]] = []

    async def evaluate(self, **kwargs: Any) -> StepEvaluation:
        self.calls.append(kwargs)
        return self.verdicts.pop(0)


def _verdict(decision: str, reason: str = "", feedback: str | None = None) -> StepEvaluation:
    return StepEvaluation(decision=decision, reasoning=reason, feedback=feedback)  # type: ignore[arg-type]


@pytest.fixture
async def env(tmp_path: object):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/goal.db")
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
    scheduler = _Scheduler()
    cache = _SessionCache()
    providers = SimpleNamespace(
        guardrails=SimpleNamespace(
            record_events=AsyncMock(return_value=SimpleNamespace(ok=True, count=1))
        ),
        executor=SimpleNamespace(list_active=AsyncMock(return_value=[])),
    )
    follow_ups: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []

    async def capture_follow_up(event: Event) -> None:
        follow_ups.append(event.data)

    async def capture_notice(event: Event) -> None:
        notices.append(event.data)

    bus.subscribe(EventType.FOLLOW_UP_TURN_REQUESTED, capture_follow_up)
    bus.subscribe(EventType.SYSTEM_NOTICE, capture_notice)

    services: list[ConversationGoalService] = []

    def make(evaluator: _Evaluator) -> ConversationGoalService:
        service = ConversationGoalService(
            session_factory=factory,
            providers=providers,
            scheduler=scheduler,
            session_cache=cache,
            event_bus=bus,
            step_evaluator=evaluator,
        )
        service.start()
        services.append(service)
        return service

    dispatcher_kwargs = {
        "session_factory": factory,
        "session_manager": None,
        "session_cache": cache,
        "compaction_strategy": None,
        "providers": providers,
        "pause_waiter": None,
        "notification_service": None,
        "turn_scheduler": scheduler,
    }
    try:
        yield SimpleNamespace(
            factory=factory,
            bus=bus,
            scheduler=scheduler,
            cache=cache,
            make=make,
            follow_ups=follow_ups,
            notices=notices,
            dispatcher_kwargs=dispatcher_kwargs,
        )
    finally:
        for service in services:
            await service.stop()
        await engine.dispose()


async def _goal(env: Any) -> Any:
    async with env.factory() as db:
        row = await get_conversation(db, CONVERSATION)
        return parse_goal(row.context_data)


async def _finish_turn(
    env: Any,
    service: ConversationGoalService,
    turn_id: str,
    *,
    tool_call: bool = True,
    reply: bool = True,
    **extra: Any,
) -> None:
    env.cache.add("user_message", {"content": "work", "turn_id": turn_id})
    if tool_call:
        env.cache.add(
            "tool_call",
            {"name": "bash", "arguments": {"command": "pytest"}, "turn_id": turn_id},
        )
        env.cache.add(
            "tool_result",
            {"name": "bash", "result": "3 failed", "is_error": False, "turn_id": turn_id},
        )
    if reply:
        env.cache.add("assistant_message", {"content": f"done with {turn_id}", "turn_id": turn_id})
    await env.bus.publish(
        Event(
            type=EventType.TURN_COMPLETED,
            data={
                "conversation_id": CONVERSATION,
                "session_id": SESSION,
                "turn_id": turn_id,
                "last_seq": len(env.cache.events),
                **extra,
            },
        )
    )
    await service.join_idle()


async def _set_goal(env: Any, service: ConversationGoalService, text: str) -> Any:
    dispatcher = CommandDispatcher(**env.dispatcher_kwargs, goal_service=service)
    async with env.factory() as db:
        conversation = _to_conversation_model(await get_conversation(db, CONVERSATION))
    return await dispatcher.dispatch(
        text,
        conversation=conversation,
        session=SimpleNamespace(session_id=SESSION),  # type: ignore[arg-type]
        agent=SimpleNamespace(agent_id="agent", owner_email=OWNER),  # type: ignore[arg-type]
        user_email=OWNER,
    )


def _goal_follow_ups(env: Any) -> list[ContinuationFollowUp]:
    follow_ups = [parse_follow_up_metadata(item["follow_up"]) for item in env.follow_ups]
    assert all(isinstance(item, ContinuationFollowUp) for item in follow_ups)
    return follow_ups  # type: ignore[return-value]


async def _start_goal(env: Any, service: ConversationGoalService, text: str) -> Any:
    """Set a goal and consume its first-turn request."""
    result = await _set_goal(env, service, text)
    [first] = _goal_follow_ups(env)
    assert (first.attempt, first.feedback) == (1, None)
    env.follow_ups.clear()
    return result


@pytest.mark.anyio
async def test_set_goal_starts_turn_and_met_verdict_ends_goal(env: Any) -> None:
    env.cache.add("assistant_message", {"content": "before the goal"})
    evaluator = _Evaluator(_verdict("approved", "tests pass"))
    service = env.make(evaluator)

    result = await _set_goal(env, service, "/goal all tests pass --max 5")

    assert result.type == "system_message"
    assert "up to 5 turns" in result.text
    # The first goal turn uses the follow-up path, so channels deliver it.
    [first] = _goal_follow_ups(env)
    assert (first.reason, first.attempt, first.max_attempts) == ("goal_not_met", 1, 5)
    assert "goal_condition: all tests pass" in render_follow_up_block(first)
    env.follow_ups.clear()
    await _finish_turn(env, service, "turn-1")

    goal = await _goal(env)
    assert (goal.status, goal.turns, goal.max_turns) == ("met", 1, 5)
    assert env.follow_ups == []
    assert [(notice["goal_status"], notice["message"]) for notice in env.notices] == [
        ("set", "Goal set: all tests pass"),
        ("met", "Goal met: all tests pass"),
    ]
    assert [notice["channel_deliverable"] for notice in env.notices] == [False, True]
    # Evidence starts at the goal, not at earlier conversation history.
    content = evaluator.calls[0]["step_output"].content
    assert "before the goal" not in content
    assert "Tool result bash (ok): 3 failed" in content
    assert evaluator.calls[0]["step_definition"].objective == "all tests pass"


@pytest.mark.anyio
async def test_not_met_continues_with_feedback_until_exhausted(env: Any) -> None:
    service = env.make(
        _Evaluator(
            _verdict("revise", "still failing", "fix test_b"),
            _verdict("revise", "still failing", "fix test_c"),
        )
    )
    await _start_goal(env, service, "/goal all tests pass --max 2")

    await _finish_turn(env, service, "turn-1")

    assert len(env.follow_ups) == 1
    follow_up = parse_follow_up_metadata(env.follow_ups[0]["follow_up"])
    assert isinstance(follow_up, ContinuationFollowUp)
    assert (follow_up.reason, follow_up.attempt, follow_up.max_attempts) == ("goal_not_met", 2, 2)
    block = render_follow_up_block(follow_up)
    assert "goal_condition: all tests pass" in block
    assert "evaluator_feedback: fix test_b" in block
    assert (await _goal(env)).status == "active"

    await _finish_turn(env, service, "turn-2")

    goal = await _goal(env)
    assert (goal.status, goal.turns) == ("exhausted", 2)
    assert len(env.follow_ups) == 1
    assert env.notices[-1]["goal_status"] == "exhausted"


@pytest.mark.anyio
async def test_goal_continuation_does_not_consume_ceiling_continuation_budget(env: Any) -> None:
    service = env.make(_Evaluator(_verdict("revise", "", "keep going")))
    await _start_goal(env, service, "/goal ship it")
    await _finish_turn(env, service, "turn-1")
    goal_follow_up = parse_follow_up_metadata(env.follow_ups[0]["follow_up"])

    ceiling = build_automatic_continuation_follow_up(
        conversation_id=CONVERSATION,
        turn_id="turn-2",
        reason="tool_call_limit",
        metadata={},
        prior_follow_up=goal_follow_up,
    )

    assert ceiling is not None and ceiling.attempt == 1


@pytest.mark.anyio
async def test_failed_verdict_pauses_goal_with_what_is_needed(env: Any) -> None:
    service = env.make(
        _Evaluator(
            _verdict("failed", "", "needs a repository token from the user"),
            _verdict("approved", "pushed"),
        )
    )
    await _start_goal(env, service, "/goal push the fix")

    await _finish_turn(env, service, "turn-1")

    goal = await _goal(env)
    assert goal.status == "paused"
    assert env.notices[-1]["goal"] == {
        "condition": "push the fix",
        "status": "paused",
        "turn": 1,
        "max_turns": 5,
        "decision": "failed",
        "feedback": "needs a repository token from the user",
    }
    assert "needs a repository token" in env.notices[-1]["message"]
    assert env.follow_ups == []

    # Once the user supplies what was missing, resume continues the same goal.
    await _set_goal(env, service, "/goal resume")
    [resumed] = _goal_follow_ups(env)
    assert resumed.attempt == 2
    await _finish_turn(env, service, "turn-2")
    assert (await _goal(env)).status == "met"


@pytest.mark.anyio
async def test_goal_paused_on_its_last_turn_resumes_with_a_fresh_budget(env: Any) -> None:
    service = env.make(
        _Evaluator(_verdict("failed", "", "needs a token"), _verdict("revise", "", "retry"))
    )
    await _start_goal(env, service, "/goal push the fix --max 1")
    await _finish_turn(env, service, "turn-1")
    assert ((await _goal(env)).status, (await _goal(env)).turns) == ("paused", 1)

    await _set_goal(env, service, "/goal resume")
    [resumed] = _goal_follow_ups(env)
    assert (resumed.attempt, resumed.max_attempts) == (1, 1)
    await _finish_turn(env, service, "turn-2")
    goal = await _goal(env)
    assert (goal.status, goal.turns) == ("exhausted", 1)


@pytest.mark.anyio
async def test_evaluator_sees_its_earlier_verdicts_and_the_replies_they_judged(env: Any) -> None:
    evaluator = _Evaluator(
        _verdict("revise", "", "open image 308 in book 164/7"),
        _verdict("revise", "", "check the {parish} index"),
        _verdict("approved", "blocked as the condition allows"),
    )
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal research the line until you are blocked")

    await _finish_turn(env, service, "turn-1")
    await _finish_turn(env, service, "turn-2", reply=False)
    await _finish_turn(env, service, "turn-3")

    first, second, third = (call["task_context"] for call in evaluator.calls)
    assert first == "(none, this is the first evaluation)"
    assert second == (
        "Turn 1: revise\nReply judged: done with turn-1\n"
        "Your feedback: open image 308 in book 164/7"
    )
    # A turn without a reply is not credited with the previous turn's reply.
    assert third == (
        second + "\n\nTurn 2: revise\nReply judged: (no reply in that turn)\n"
        "Your feedback: check the {parish} index"
    )
    assert (await _goal(env)).status == "met"


@pytest.mark.anyio
async def test_evaluator_malfunction_pauses_instead_of_meeting(env: Any) -> None:
    service = env.make(
        _Evaluator(_verdict("failed", "Evaluator malfunction: empty response", "retry"))
    )
    await _start_goal(env, service, "/goal all tests pass")

    await _finish_turn(env, service, "turn-1")

    assert (await _goal(env)).status == "paused"
    assert env.follow_ups == []


@pytest.mark.anyio
async def test_blocked_turn_is_neither_evaluated_nor_counted(env: Any) -> None:
    evaluator = _Evaluator()
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal deploy")
    async with env.factory() as db:
        db.add(
            NotificationRow(
                notification_id="n1",
                notification_type="escalation",
                user_email=OWNER,
                conversation_id=CONVERSATION,
            )
        )
        await db.commit()

    await _finish_turn(env, service, "turn-1")

    goal = await _goal(env)
    assert (goal.status, goal.turns) == ("active", 0)
    assert evaluator.calls == []


@pytest.mark.anyio
async def test_running_background_work_defers_evaluation(env: Any) -> None:
    evaluator = _Evaluator(_verdict("approved", "done"))
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal benchmark finished")
    connection = SimpleNamespace(
        background_shell_status=AsyncMock(
            return_value={
                "shells": [
                    {"user_email": OWNER, "conversation_id": CONVERSATION, "status": "running"}
                ]
            }
        )
    )
    executor = env.dispatcher_kwargs["providers"].executor
    executor.list_active.return_value = [SimpleNamespace(executor_id="ex")]
    executor.get_executor = AsyncMock(return_value=connection)

    await _finish_turn(env, service, "turn-1")
    assert evaluator.calls == []

    connection.background_shell_status.return_value = {"shells": []}
    await _finish_turn(env, service, "turn-2", system_initiated=True)

    assert (await _goal(env)).status == "met"
    assert len(evaluator.calls) == 1


@pytest.mark.anyio
async def test_user_stop_pauses_goal_and_resume_continues(env: Any) -> None:
    service = env.make(_Evaluator())
    await _start_goal(env, service, "/goal migrate the database")

    await env.bus.publish(
        Event(
            type=EventType.TURN_ERROR,
            data={"conversation_id": CONVERSATION, "turn_id": "t1", "error_code": "turn_cancelled"},
        )
    )
    await service.join_idle()

    assert (await _goal(env)).status == "paused"
    assert env.follow_ups == []

    result = await _set_goal(env, service, "/goal resume")

    assert result.type == "system_message"
    assert (await _goal(env)).status == "active"
    assert len(env.follow_ups) == 1


@pytest.mark.anyio
async def test_ceiling_continuation_chain_is_evaluated_once_at_its_end(env: Any) -> None:
    evaluator = _Evaluator(_verdict("approved", "done"))
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal refactor")

    await _finish_turn(env, service, "turn-1", continuation_successor_turn_id="turn-2")
    assert evaluator.calls == []
    await _finish_turn(env, service, "turn-2", system_initiated=True)

    assert (await _goal(env)).status == "met"
    assert len(evaluator.calls) == 1


@pytest.mark.anyio
async def test_user_turn_evaluation_replaces_and_revokes_the_queued_goal_turn(
    env: Any,
) -> None:
    service = env.make(_Evaluator(_verdict("revise", "", "more")))
    await _set_goal(env, service, "/goal tidy docs")
    [first] = _goal_follow_ups(env)
    # The user's own turn ran first; the goal turn still waits behind it,
    # next to another queued user message.
    env.scheduler.queue = [
        {"queue_id": "q-goal-1", "client_message_id": f"follow-up:{first.follow_up_id}"},
        {"queue_id": "q-user", "client_message_id": "msg-2"},
    ]
    env.follow_ups.clear()

    await _finish_turn(env, service, "turn-user")

    [replacement] = _goal_follow_ups(env)
    assert (replacement.attempt, replacement.feedback) == (2, "more")
    goal = await _goal(env)
    assert (goal.status, goal.turns) == ("active", 1)
    assert goal.pending_follow_up_id == replacement.follow_up_id
    assert env.scheduler.cancelled == ["q-goal-1"]
    assert not await service.is_follow_up_current(CONVERSATION, first)


@pytest.mark.anyio
async def test_turns_without_tool_calls_pause_goal_as_no_progress(env: Any) -> None:
    service = env.make(_Evaluator(*[_verdict("revise", "", "do it")] * 3))
    await _start_goal(env, service, "/goal write the report")

    for turn in ("t1", "t2", "t3"):
        await _finish_turn(env, service, turn, tool_call=False)

    goal = await _goal(env)
    assert (goal.status, goal.turns) == ("paused", 3)
    assert len(env.follow_ups) == 2


@pytest.mark.anyio
async def test_new_goal_replaces_previous_and_uses_default_setting(env: Any) -> None:
    async with env.factory() as db:
        await upsert_setting(db, "goal.default_max_turns", 7, category="goal")
        await db.commit()
    service = env.make(_Evaluator())
    await _start_goal(env, service, "/goal first")

    result = await _set_goal(env, service, "/goal second")

    assert "Replaced the previous goal: first" in result.text
    goal = await _goal(env)
    assert (goal.condition, goal.max_turns) == ("second", 7)


@pytest.mark.anyio
async def test_expired_goal_is_not_continued(env: Any) -> None:
    evaluator = _Evaluator()
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal anything")
    async with env.factory() as db:
        row = await get_conversation(db, CONVERSATION)
        data = dict(row.context_data)
        past = datetime.now(UTC) - timedelta(days=1)
        data["goal"] = {**data["goal"], "expires_at": past.isoformat()}
        await update_conversation_context_data(db, CONVERSATION, context_data=data)
        await db.commit()

    await _finish_turn(env, service, "turn-1")

    assert (await _goal(env)).status == "exhausted"
    assert evaluator.calls == []
    assert await _open_goals(env, OWNER) == []


async def _open_goals(env: Any, user_email: str) -> list[Any]:
    async with env.factory() as db:
        return await list_open_goal_summaries(db, user_email=user_email)


@pytest.mark.anyio
async def test_status_clear_and_open_goal_listing(env: Any) -> None:
    service = env.make(_Evaluator(_verdict("revise", "", "two tests still fail")))
    await _start_goal(env, service, "/goal green build --max 20")
    await _finish_turn(env, service, "turn-1")

    status = await _set_goal(env, service, "/goal")
    [summary] = await _open_goals(env, OWNER)

    assert "Goal (active): green build" in status.text
    assert (summary.conversation_id, summary.title, summary.status) == (
        CONVERSATION,
        "green build",
        "active",
    )
    assert summary.subtitle == "turn 1/20 · two tests still fail"
    assert await _open_goals(env, "other@example.com") == []
    with pytest.raises(Exception, match="Conversation not found"):
        await service.clear(CONVERSATION, "other@example.com")

    cleared = await _set_goal(env, service, "/goal clear")

    assert cleared.text == "Goal cleared."
    assert await _goal(env) is None


@pytest.mark.anyio
async def test_goal_command_rejects_invalid_turn_limit(env: Any) -> None:
    service = env.make(_Evaluator())

    result = await _set_goal(env, service, "/goal x --max 0")

    assert result.type == "error"
    assert env.follow_ups == []
    assert await _goal(env) is None


@pytest.mark.anyio
async def test_stop_while_evaluating_prevents_the_next_goal_turn(env: Any) -> None:
    evaluator = _Evaluator()
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal finish the migration")
    dispatcher = CommandDispatcher(**env.dispatcher_kwargs, goal_service=service)
    env.scheduler.cancel_turn = AsyncMock(return_value=False)

    async def stop_during_evaluation(**kwargs: Any) -> StepEvaluation:
        # The turn already settled; /stop finds nothing to cancel.
        await dispatcher.stop_conversation(CONVERSATION, user_email=OWNER)
        return _verdict("revise", "", "keep going")

    evaluator.evaluate = stop_during_evaluation  # type: ignore[method-assign]

    await _finish_turn(env, service, "turn-1")

    assert (await _goal(env)).status == "paused"
    assert env.follow_ups == []


@pytest.mark.anyio
async def test_stopping_a_turn_with_partial_output_pauses_goal(env: Any) -> None:
    evaluator = _Evaluator()
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal finish the migration")

    await _finish_turn(env, service, "turn-1", partial=True, finish_reason="user_cancelled")

    assert (await _goal(env)).status == "paused"
    assert evaluator.calls == []
    assert env.follow_ups == []


@pytest.mark.anyio
async def test_turn_running_when_goal_is_replaced_does_not_judge_new_goal(env: Any) -> None:
    evaluator = _Evaluator(_verdict("approved", "done"))
    service = env.make(evaluator)
    env.scheduler.running = {"turn_id": "turn-old"}
    await _start_goal(env, service, "/goal new goal --max 1")
    env.scheduler.running = None

    await _finish_turn(env, service, "turn-old")
    assert evaluator.calls == []
    assert (await _goal(env)).status == "active"

    await _finish_turn(env, service, "turn-new")
    assert (await _goal(env)).status == "met"


@pytest.mark.anyio
async def test_clear_and_replace_revoke_the_queued_goal_turn(env: Any) -> None:
    service = env.make(_Evaluator())
    await _set_goal(env, service, "/goal first")
    [first] = _goal_follow_ups(env)
    env.scheduler.queue = [
        {"queue_id": "q-user", "client_message_id": "web-1"},
        {"queue_id": "q-goal-1", "client_message_id": f"follow-up:{first.follow_up_id}"},
    ]

    await _set_goal(env, service, "/goal second")
    second = _goal_follow_ups(env)[1]
    env.scheduler.queue.append(
        {"queue_id": "q-goal-2", "client_message_id": f"follow-up:{second.follow_up_id}"}
    )
    await _set_goal(env, service, "/goal clear")

    assert env.scheduler.cancelled == ["q-goal-1", "q-goal-2"]


@pytest.mark.anyio
async def test_resume_restarts_an_active_goal_whose_turn_was_lost(env: Any) -> None:
    service = env.make(_Evaluator())
    await _start_goal(env, service, "/goal ship the release")

    resumed = await _set_goal(env, service, "/goal resume")
    again = await _set_goal(env, service, "/goal resume")

    assert resumed.type == "system_message"
    assert again.type == "system_message"
    ids = [item.follow_up_id for item in _goal_follow_ups(env)]
    assert len(ids) == 2 and len(set(ids)) == 2
    env.scheduler.running = {"turn_id": "turn-live"}
    busy = await _set_goal(env, service, "/goal resume")
    assert busy.type == "error"


@pytest.mark.anyio
async def test_evaluation_uses_only_the_completed_turns_events(env: Any) -> None:
    evaluator = _Evaluator(_verdict("revise", "", "more"))
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal tidy docs")
    env.cache.add("assistant_message", {"content": "turn one reply", "turn_id": "turn-1"})
    turn_one_end = len(env.cache.events)
    env.cache.add("assistant_message", {"content": "turn two reply", "turn_id": "turn-2"})

    await env.bus.publish(
        Event(
            type=EventType.TURN_COMPLETED,
            data={
                "conversation_id": CONVERSATION,
                "session_id": SESSION,
                "turn_id": "turn-1",
                "last_seq": turn_one_end,
            },
        )
    )
    await service.join_idle()

    content = evaluator.calls[0]["step_output"].content
    assert "turn one reply" in content
    assert "turn two reply" not in content
    assert (await _goal(env)).evaluated_through_seq == turn_one_end


@pytest.mark.anyio
async def test_loop_turns_are_not_judged_or_counted_but_are_evidence(env: Any) -> None:
    evaluator = _Evaluator(_verdict("revise", "", "more"), _verdict("revise", "", "again"))
    service = env.make(evaluator)
    await _start_goal(env, service, "/goal tidy docs")
    await _finish_turn(env, service, "turn-1")
    assert [item.attempt for item in _goal_follow_ups(env)] == [2]
    env.follow_ups.clear()

    async def terminal(kind: EventType, turn_id: str, text: str, origin: str | None) -> None:
        env.cache.add("tool_result", {"name": "bash", "result": text, "turn_id": turn_id})
        await env.bus.publish(
            Event(
                type=kind,
                data={
                    "conversation_id": CONVERSATION,
                    "session_id": SESSION,
                    "turn_id": turn_id,
                    "last_seq": len(env.cache.events),
                    "follow_up_origin_kind": origin,
                    "error_code": "llm_error",
                },
            )
        )
        await service.join_idle()

    # A failed ordinary turn, then a completed and a failed loop turn.
    await terminal(EventType.TURN_ERROR, "turn-failed", "ordinary failure output", None)
    await terminal(EventType.TURN_COMPLETED, "loop-1", "loop status report", "loop")
    await terminal(EventType.TURN_ERROR, "loop-2", "loop failure output", "loop")

    goal = await _goal(env)
    assert len(evaluator.calls) == 1
    assert goal.turns == 1
    assert env.follow_ups == []

    await _finish_turn(env, service, "turn-2")
    content = evaluator.calls[1]["step_output"].content
    assert "done with turn-2" in content
    assert "ordinary failure output" in content
    assert "loop status report" in content
    assert "loop failure output" in content
    goal = await _goal(env)
    assert goal.turns == 2


@pytest.mark.anyio
async def test_chat_mode_command_with_a_stale_snapshot_keeps_the_goal(env: Any) -> None:
    service = env.make(_Evaluator())
    async with env.factory() as db:
        stale = _to_conversation_model(await get_conversation(db, CONVERSATION))
    await _start_goal(env, service, "/goal tidy docs")
    dispatcher = CommandDispatcher(**env.dispatcher_kwargs, goal_service=service)

    for command in ("/plan", "/default"):
        result = await dispatcher.dispatch(
            command,
            conversation=stale,
            session=SimpleNamespace(session_id=SESSION),  # type: ignore[arg-type]
            agent=SimpleNamespace(agent_id="agent", owner_email=OWNER),  # type: ignore[arg-type]
            user_email=OWNER,
        )
        assert result is not None and result.type == "system_message"
        async with env.factory() as db:
            data = (await get_conversation(db, CONVERSATION)).context_data
        assert data["goal"]["condition"] == "tidy docs"
        assert data.get("chat_mode") == ("plan" if command == "/plan" else None)


def test_goal_is_routed_as_a_system_command() -> None:
    assert is_system_slash_command_message("/goal")
    assert is_system_slash_command_message("/goal tests pass --max 3")
    assert not is_system_slash_command_message("/goalkeeper")
