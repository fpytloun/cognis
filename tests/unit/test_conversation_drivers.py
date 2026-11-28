"""Conversation loop drivers through the real database, event bus and command parser."""

from __future__ import annotations

import asyncio
import importlib
import os
import random
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.conversation_drivers import (
    ConversationDriverService,
    LoopError,
    parse_loop_command,
    snap_interval_to_cache_ttl,
)
from cognis.core.events import Event, EventBus, EventType
from cognis.core.followups import LoopFollowUp, parse_follow_up_metadata
from cognis.store.database import create_session_factory
from cognis.store.models import ConversationDriverRow, DirectTurnRequestRow, NotificationRow
from cognis.store.queries import create_agent, create_conversation, create_session, create_user

OWNER = "loops@example.com"
START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeTurnScheduler:
    """Stand-in for the turn scheduler's conversation activity and follow-up admission.

    Admission records the fire's durable direct turn like the real scheduler does.
    """

    def __init__(self) -> None:
        self.running: set[str] = set()
        self.queued: dict[str, list[dict[str, Any]]] = {}
        self.fires: list[LoopFollowUp] = []
        self.reject: str | None = None
        self.factory: Any = None
        self.turn_ids: dict[str, str] = {}
        self.last_fire: dict[str, LoopFollowUp] = {}

    def has_active_turn(self, conversation_id: str) -> bool:
        return conversation_id in self.running

    async def durable_running_turn_state(
        self, conversation_id: str, *, session: Any = None
    ) -> dict[str, Any] | None:
        return {"turn_id": "turn-active"} if conversation_id in self.running else None

    def running_turn_state(self, conversation_id: str) -> dict[str, Any] | None:
        return {"turn_id": "turn-active"} if conversation_id in self.running else None

    async def get_queued_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        return self.queued.get(conversation_id, [])

    async def request_follow_up_turn(self, conversation_id: str, follow_up: Any) -> Any:
        from cognis.core.turn_scheduler import TurnError

        if self.reject == "session_ended":
            return TurnError(code="session_ended", message="ended", recoverable=False)
        if self.reject or conversation_id in self.running:
            return TurnError(
                code="queueing_not_allowed", message="busy", recoverable=True, transient=True
            )
        turn_id = f"turn_{uuid.uuid4().hex[:12]}"
        async with self.factory() as db:
            db.add(
                DirectTurnRequestRow(
                    turn_id=turn_id,
                    conversation_id=conversation_id,
                    agent_id="agent",
                    user_id=OWNER,
                    idempotency_scope=f"direct:{conversation_id}:{OWNER}:system",
                    idempotency_key=f"follow-up:{follow_up.follow_up_id}",
                    admission_hash="a",
                    payload_hash="p",
                    payload={},
                    status="running",
                )
            )
            await db.commit()
        self.turn_ids[conversation_id] = turn_id
        self.last_fire[conversation_id] = follow_up
        self.fires.append(follow_up)
        self.running.add(conversation_id)
        return None

    def provenance(self, conversation_id: str) -> dict[str, Any]:
        """Lifecycle-event fields the turn scheduler reports for a loop fire's turn."""
        fire = self.last_fire[conversation_id]
        return {
            "follow_up_origin_kind": "loop",
            "loop_fire": {"driver_id": fire.driver_id, "fire_seq": fire.fire_seq},
        }


class FakeGuardrails:
    def __init__(self) -> None:
        self.notices: list[str] = []
        self.unavailable = False

    async def record_events(self, **kwargs: Any) -> Any:
        if self.unavailable:
            raise ConnectionError("intaris unavailable")
        self.notices.extend(event.data["message"] for event in kwargs["events"])
        return SimpleNamespace(ok=True, count=len(kwargs["events"]))


class FakeSessionCache:
    async def append_recorded_events(self, *args: Any) -> None:
        return None


@pytest.fixture(params=["sqlite", "postgresql"])
async def env(tmp_path, request):
    admin = None
    schema = "loops_" + uuid.uuid4().hex
    if request.param == "postgresql":
        url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("requires disposable COGNIS_TEST_POSTGRES_URL")
        admin = create_async_engine(url)
        async with admin.begin() as db:
            await db.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/loops.db")
    try:
        await run_schema_bootstrap(engine)
        factory = create_session_factory(engine)
        async with factory() as db:
            await create_user(db, OWNER, name="Owner", password_hash="x")
            await create_user(db, "other@example.com", name="Other", password_hash="x")
            await create_agent(db, agent_id="agent", owner_email=OWNER, name="A", status="active")
            for conversation_id, context_type in (("chat", "web"), ("signal-chat", "signal")):
                conversation = await create_conversation(
                    db, OWNER, "agent", context_type, conversation_id=conversation_id
                )
                session = await create_session(
                    db, conversation_id, OWNER, "agent", session_id=f"sess-{conversation_id}"
                )
                conversation.active_session_id = session.session_id
            await db.commit()
        clock = Clock()
        scheduler = FakeTurnScheduler()
        scheduler.factory = factory
        guardrails = FakeGuardrails()
        bus = EventBus()
        published: list[Event] = []

        async def capture(event: Event) -> None:
            published.append(event)

        bus.subscribe(EventType.SYSTEM_NOTICE, capture)

        def service(ttl: int = 300, owner: str = "controller-a") -> ConversationDriverService:
            async def resolve_ttl(_conversation_id: str) -> int:
                return ttl

            return ConversationDriverService(
                session_factory=factory,
                turn_scheduler=scheduler,
                event_bus=bus,
                providers=SimpleNamespace(guardrails=guardrails),
                session_cache=FakeSessionCache(),
                owner_id=owner,
                cache_ttl_resolver=resolve_ttl,
                clock=clock,
                rng=random.Random(7),
            )

        yield SimpleNamespace(
            engine=engine,
            factory=factory,
            clock=clock,
            scheduler=scheduler,
            guardrails=guardrails,
            bus=bus,
            published=published,
            service=service,
        )
    finally:
        await engine.dispose()
        if admin:
            async with admin.begin() as db:
                await db.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


async def _row(env: Any, driver_id: str) -> ConversationDriverRow:
    async with env.factory() as db:
        return (
            await db.execute(
                select(ConversationDriverRow).where(ConversationDriverRow.driver_id == driver_id)
            )
        ).scalar_one()


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _end_turn(
    env: Any, service: ConversationDriverService, conversation_id: str = "chat", **error: Any
) -> None:
    """End the running fake turn the way the replica running it reports it."""
    env.scheduler.running.discard(conversation_id)
    turn_id = env.scheduler.turn_ids.get(conversation_id)
    await _settle_turn(env, turn_id, "failed" if error else "completed")
    data = {
        "conversation_id": conversation_id,
        "turn_id": turn_id,
        **env.scheduler.provenance(conversation_id),
        **error,
    }
    if error:
        await service._on_turn_error(Event(type=EventType.TURN_ERROR, data=data))
    else:
        await service._on_turn_completed(Event(type=EventType.TURN_COMPLETED, data=data))
    await service.evaluate_conversation(conversation_id)


async def _loop(
    service: ConversationDriverService, prompt: str = "check PR 412", **options: Any
) -> str:
    options.setdefault("interval_seconds", 1800)
    view = await service.create_loop(
        conversation_id=options.pop("conversation_id", "chat"),
        owner_email=OWNER,
        prompt=prompt,
        **options,
    )
    return view.driver_id


# ---------------------------------------------------------------------------
# Command parsing and timing policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ("", {"action": "list"}),
        ("list", {"action": "list"}),
        ("stop", {"action": "stop", "target": None}),
        ("stop all", {"action": "stop", "target": "all"}),
        ("stop loop_0123456789", {"action": "stop", "target": "loop_0123456789"}),
        ("run loop_0123456789", {"action": "run", "target": "loop_0123456789"}),
        (
            "30m check PR 412",
            {"action": "create", "interval_seconds": 1800, "prompt": "check PR 412"},
        ),
        ("check the deploy every 2h", {"interval_seconds": 7200, "prompt": "check the deploy"}),
        ("check the deploy every 5 minutes.", {"interval_seconds": 300}),
        ("check PR 412", {"interval_seconds": None, "prompt": "check PR 412"}),
        ("stop the server if it is idle", {"action": "create", "interval_seconds": None}),
        (
            "--for 3d --max 5 1h30m tidy",
            {"interval_seconds": 5400, "expires_in_seconds": 259200, "max_iterations": 5},
        ),
    ],
)
def test_parse_loop_command(argument: str, expected: dict[str, Any]) -> None:
    command = parse_loop_command(argument)
    for key, value in expected.items():
        assert getattr(command, key) == value


@pytest.mark.parametrize("argument", ["30s check", "1h", "--max 0 x", "--for soon x", "--for"])
def test_parse_loop_command_rejects_invalid_requests(argument: str) -> None:
    with pytest.raises(LoopError):
        parse_loop_command(argument)


@pytest.mark.parametrize(
    ("interval", "ttl", "effective"),
    [
        (300, 300, 285),  # 5m runs 4m45s after the previous iteration ended
        (330, 300, 285),
        (331, 300, 331),
        (3600, 3600, 3480),  # 1h with a 1-hour cache runs after 58m
        (3600, 300, 3600),
        (1800, 3600, 1800),
        (240, 300, 240),
    ],
)
def test_intervals_just_above_the_cache_ttl_snap_below_it(
    interval: int, ttl: int, effective: int
) -> None:
    assert snap_interval_to_cache_ttl(interval, ttl) == effective


def test_loop_follow_up_round_trips_and_renders_an_iteration_notice() -> None:
    from cognis.core.followups import render_follow_up_block, render_follow_up_turn_notice

    follow_up = LoopFollowUp(
        follow_up_id="loop:loop_0123456789:4",
        mode="integrate",
        origin_kind="loop",
        relevance_hint="same_thread",
        required_action="integrate_result",
        status="completed",
        driver_id="loop_0123456789",
        fire_seq=4,
        trigger="self_paced",
        prompt="check PR <412>",
        iteration=4,
        max_iterations=10,
    )
    parsed = parse_follow_up_metadata(follow_up.model_dump(mode="json"))
    assert parsed == follow_up
    assert render_follow_up_turn_notice(parsed) == (
        "Loop loop_0123456789 · self-paced · #4/10: check PR <412>"
    )
    block = render_follow_up_block(parsed)
    assert 'origin="loop"' in block
    assert "check PR &lt;412&gt;" in block
    assert "loop_next" in block and "loop_stop" in block
    assert "reply in one short line" in block


# ---------------------------------------------------------------------------
# Firing rules
# ---------------------------------------------------------------------------


async def test_creating_a_loop_fires_once_immediately_then_after_each_interval(env) -> None:
    service = env.service()
    driver_id = await _loop(service)

    await service.run_due()
    await service.run_due()
    assert [fire.fire_seq for fire in env.scheduler.fires] == [1]
    fire = env.scheduler.fires[0]
    assert fire.follow_up_id == f"loop:{driver_id}:1"
    assert fire.prompt == "check PR 412" and fire.iteration == 1
    assert (await service.list_work_items(OWNER))[0].status == "running"

    env.clock.advance(minutes=3)
    await _end_turn(env, service)
    row = await _row(env, driver_id)
    next_fire = _aware(row.next_fire_at)
    # 30m after the iteration ended, up to 2% early.
    assert START + timedelta(minutes=33 - 0.6) <= next_fire <= START + timedelta(minutes=33)

    env.clock.advance(minutes=29)
    await service.run_due()
    assert len(env.scheduler.fires) == 1
    env.clock.advance(minutes=2)
    await service.run_due()
    assert [fire.fire_seq for fire in env.scheduler.fires] == [1, 2]


async def test_replicas_claiming_the_same_due_loop_fire_it_once(env) -> None:
    replica_a, replica_b = env.service(owner="a"), env.service(owner="b")
    await _loop(replica_a)

    await asyncio.gather(replica_a.run_due(), replica_b.run_due(), replica_a.run_due())

    assert len(env.scheduler.fires) == 1


async def test_busy_conversation_defers_the_fire_and_fires_once_when_idle(env) -> None:
    service = env.service()
    env.scheduler.running.add("chat")  # the user is chatting
    driver_id = await _loop(service)

    await service.run_due()
    await service.evaluate_conversation("chat")
    assert env.scheduler.fires == []
    row = await _row(env, driver_id)
    assert row.last_outcome == "deferred_busy"
    assert (await service.list_work_items(OWNER))[0].status == "waiting"

    env.scheduler.running.discard("chat")
    await service.evaluate_conversation("chat")
    await service.evaluate_conversation("chat")
    await service.run_due()
    assert len(env.scheduler.fires) == 1


async def test_a_queued_turn_also_defers_the_fire(env) -> None:
    service = env.service()
    env.scheduler.queued["chat"] = [{"queue_id": "q1"}]
    await _loop(service)

    await service.run_due()
    assert env.scheduler.fires == []
    env.scheduler.queued["chat"] = []
    await service.evaluate_conversation("chat")
    assert len(env.scheduler.fires) == 1


async def test_slot_passing_while_busy_is_skipped_and_fires_collapse_into_one(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=3600)
    await service.run_due()
    await _end_turn(env, service)

    env.scheduler.running.add("chat")  # a long user turn
    env.clock.advance(hours=1, minutes=1)
    await service.run_due()
    assert (await _row(env, driver_id)).last_outcome == "deferred_busy"
    env.clock.advance(hours=1)
    await service.run_due()
    env.clock.advance(hours=1)
    await service.run_due()
    row = await _row(env, driver_id)
    assert row.last_outcome == "skipped_busy"
    assert len(env.scheduler.fires) == 1

    env.scheduler.running.discard("chat")
    await service.evaluate_conversation("chat")
    assert [fire.fire_seq for fire in env.scheduler.fires] == [1, 2]


@pytest.mark.parametrize(
    ("notification_type", "reason"),
    [("escalation", "approval"), ("step_question", "question"), ("auth_challenge", "auth")],
)
async def test_pending_approval_or_question_blocks_the_fire(
    env, notification_type: str, reason: str
) -> None:
    service = env.service()
    async with env.factory() as db:
        db.add(
            NotificationRow(
                notification_id=f"n-{notification_type}",
                notification_type=notification_type,
                user_email=OWNER,
                conversation_id="chat",
                payload={},
                status="pending",
            )
        )
        await db.commit()
    driver_id = await _loop(service)

    await service.run_due()
    env.clock.advance(hours=1)
    await service.run_due()
    assert env.scheduler.fires == []
    row = await _row(env, driver_id)
    assert row.last_outcome == "skipped_blocked"
    assert row.last_outcome_reason == reason
    assert (await service.list_work_items(OWNER))[0].status == "blocked"

    async with env.factory() as db:
        notification = await db.get(NotificationRow, f"n-{notification_type}")
        notification.status = "resolved"
        await db.commit()
    await service.evaluate_conversation("chat")
    assert len(env.scheduler.fires) == 1


async def test_turn_winning_the_admission_race_defers_instead_of_queueing(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    env.scheduler.reject = "queueing_not_allowed"

    await service.run_due()

    row = await _row(env, driver_id)
    assert env.scheduler.fires == []
    assert row.iteration_started_at is None and row.iterations == 0
    assert row.last_outcome == "deferred_busy"
    env.scheduler.reject = None
    await service.evaluate_conversation("chat")
    assert [fire.fire_seq for fire in env.scheduler.fires] == [2]


async def test_chat_that_cannot_take_turns_fails_the_loop(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    env.scheduler.reject = "session_ended"

    await service.run_due()
    env.clock.advance(days=1)
    await service.run_due()

    row = await _row(env, driver_id)
    assert row.status == "failed" and row.last_outcome_reason == "session_ended"
    assert "cannot start its turn (session_ended)" in env.guardrails.notices[-1]


async def test_restart_after_downtime_fires_once(env) -> None:
    service = env.service()
    await _loop(service, interval_seconds=600)
    await service.run_due()
    await _end_turn(env, service)

    env.clock.advance(hours=5)  # controller down for 30 slots
    restarted = env.service(owner="restarted")
    await restarted.run_due()
    await restarted.run_due()
    assert [fire.fire_seq for fire in env.scheduler.fires] == [1, 2]


async def _settle_turn(env: Any, turn_id: str | None, status: str) -> None:
    """Move the durable direct turn of the latest fire to ``status``."""
    async with env.factory() as db:
        await db.execute(
            sa.update(DirectTurnRequestRow)
            .where(DirectTurnRequestRow.turn_id == turn_id)
            .values(
                status=status,
                terminal_at=env.clock.now if status in {"completed", "failed"} else None,
            )
        )
        await db.commit()


async def test_iteration_whose_end_no_replica_reported_settles_from_the_durable_turn(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=600)
    await service.run_due()
    env.scheduler.running.discard("chat")  # the turn ended while no controller listened
    await _settle_turn(env, env.scheduler.turn_ids["chat"], "completed")

    restarted = env.service(owner="restarted")
    await restarted.run_due()
    assert (await _row(env, driver_id)).iteration_started_at is not None  # report grace

    env.clock.advance(minutes=6)
    await restarted.run_due()
    row = await _row(env, driver_id)
    assert row.iteration_started_at is None
    assert row.last_outcome == "completed"
    assert _aware(row.next_fire_at) > env.clock.now


async def test_permanent_failure_settled_by_another_replica_still_stops(env) -> None:
    runner, other = env.service(owner="runner"), env.service(owner="other")
    driver_id = await _loop(runner)
    await runner.run_due()
    env.scheduler.running.discard("chat")
    await _settle_turn(env, env.scheduler.turn_ids["chat"], "failed")
    await runner._on_turn_error(
        Event(
            type=EventType.TURN_ERROR,
            data={
                "conversation_id": "chat",
                "turn_id": env.scheduler.turn_ids["chat"],
                **env.scheduler.provenance("chat"),
                "error_code": "forbidden",
                "recoverable": False,
            },
        )
    )

    await other.evaluate_conversation("chat")

    row = await _row(env, driver_id)
    assert row.status == "failed" and row.last_outcome == "unrecoverable"


async def test_retried_turn_of_a_fire_keeps_the_iteration_running(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    await service.run_due()
    await _settle_turn(env, env.scheduler.turn_ids["chat"], "recoverable")  # durable retry
    env.scheduler.running.discard("chat")

    env.clock.advance(minutes=10)
    await service.run_due()
    await service.evaluate_conversation("chat")

    assert (await _row(env, driver_id)).iteration_started_at is not None


async def test_fire_being_admitted_is_not_settled_by_another_replica(env) -> None:
    admitting, starting = env.service(owner="admitting"), env.service(owner="starting")
    driver_id = await _loop(admitting, interval_seconds=None)
    release = asyncio.Event()
    admit = env.scheduler.request_follow_up_turn

    async def slow_admission(conversation_id: str, follow_up: Any) -> Any:
        await release.wait()
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = slow_admission
    firing = asyncio.create_task(admitting.run_due())
    await _until_async(lambda: _running(env, driver_id))

    env.clock.advance(seconds=90)  # beyond the outcome grace, inside the claim lease
    await starting.run_due()  # startup sweep while the first replica is still admitting
    release.set()
    await firing

    row = await _row(env, driver_id)
    assert row.status == "active" and row.iteration_started_at is not None
    scope = await admitting.scope_for_follow_up("chat", env.scheduler.fires[-1])
    assert scope is not None and scope.fire_seq == 1


async def _running(env: Any, driver_id: str) -> bool:
    return (await _row(env, driver_id)).iteration_started_at is not None


async def _until_async(predicate: Callable[[], Any]) -> None:
    for _ in range(200):
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_stop_during_admission_survives_a_rejected_fire(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    admit = env.scheduler.request_follow_up_turn

    async def stop_then_reject(conversation_id: str, follow_up: Any) -> Any:
        await service.stop(driver_id, OWNER)
        env.scheduler.reject = "session_ended"
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = stop_then_reject
    await service.run_due()

    row = await _row(env, driver_id)
    assert row.status == "stopped" and row.iteration_started_at is None
    with pytest.raises(LoopError):
        await service.run_now(driver_id, OWNER)


async def test_stop_during_an_iteration_is_kept_when_it_fails(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    async with env.factory() as db:
        row = await db.get(ConversationDriverRow, driver_id)
        row.consecutive_errors = 2
        await db.commit()
    await service.run_due()
    queued = env.scheduler.get_queued_messages

    async def stop_while_settling(conversation_id: str) -> list[dict[str, Any]]:
        # The user stops the loop after settlement read the row, before it writes.
        await service.stop(driver_id, OWNER)
        env.scheduler.get_queued_messages = queued
        return await queued(conversation_id)

    env.scheduler.get_queued_messages = stop_while_settling
    # The third failure in a row would mark the loop failed (and resumable).
    await _end_turn(env, service, error_code="provider_error", recoverable=True)

    row = await _row(env, driver_id)
    assert row.status == "stopped" and row.iteration_started_at is None


async def test_turn_ending_while_a_fire_is_deferred_still_fires(env) -> None:
    service = env.service()
    env.scheduler.running.add("chat")
    await _loop(service)
    observe = env.scheduler.durable_running_turn_state

    async def turn_ends_after_this_check(
        conversation_id: str, *, session: Any = None
    ) -> dict[str, Any] | None:
        state = await observe(conversation_id, session=session)
        if state is not None:
            # The turn finishes, and its idle signal arrives, while the fire is claimed.
            env.scheduler.running.discard(conversation_id)
            env.scheduler.durable_running_turn_state = observe
            await env.bus.publish(
                Event(
                    type=EventType.CLUSTER_SCOPE_INVALIDATED,
                    data={"scope": {"conversation_id": conversation_id}},
                )
            )
        return state

    env.scheduler.durable_running_turn_state = turn_ends_after_this_check
    await service.start()
    try:
        await _until(lambda: len(env.scheduler.fires) == 1)
    finally:
        await service.shutdown()


async def test_concurrent_creates_respect_the_loop_limit(env) -> None:
    service = env.service()
    results = await asyncio.gather(
        *(_loop(service, f"loop {index}") for index in range(7)), return_exceptions=True
    )
    assert sum(isinstance(result, str) for result in results) == 5
    assert all(isinstance(result, str | LoopError) for result in results)


async def test_resuming_a_failed_loop_respects_the_loop_limit(env) -> None:
    service = env.service()
    failed = await _loop(service, "failed one")
    async with env.factory() as db:
        (await db.get(ConversationDriverRow, failed)).status = "failed"
        await db.commit()
    for index in range(5):
        await _loop(service, f"loop {index}")

    with pytest.raises(LoopError) as limited:
        await service.run_now(failed, OWNER)
    assert limited.value.code == "limit"
    assert (await _row(env, failed)).status == "failed"


async def test_final_allowed_iteration_failing_completes_the_loop(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=600, max_iterations=1)
    async with env.factory() as db:
        (await db.get(ConversationDriverRow, driver_id)).consecutive_errors = 2
        await db.commit()
    await service.run_due()
    await _end_turn(env, service, error_code="provider_error", recoverable=True)

    assert (await _row(env, driver_id)).status == "completed"
    with pytest.raises(LoopError):
        await service.run_now(driver_id, OWNER)


async def test_loop_expiring_during_a_user_turn_posts_its_notice_afterwards(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=3600, expires_in_seconds=5400)
    await service.run_due()
    await _end_turn(env, service)
    env.scheduler.running.add("chat")  # a long user turn spans the expiry
    env.clock.advance(hours=1)
    await service.run_due()
    env.clock.advance(minutes=31)
    await service.run_due()
    # Expired at its deadline (no longer counted or listed), announced after the turn.
    assert (await _row(env, driver_id)).status == "expired"
    assert await service.list_loops("chat", OWNER) == []
    assert env.guardrails.notices == []

    env.scheduler.running.discard("chat")
    await service.evaluate_conversation("chat")
    await service.evaluate_conversation("chat")

    assert env.guardrails.notices == [f"Loop {driver_id} expired."]
    assert len(env.scheduler.fires) == 1


async def test_turn_finishing_before_its_admission_returns_still_settles(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    admit = env.scheduler.request_follow_up_turn

    async def instant_turn(conversation_id: str, follow_up: Any) -> Any:
        error = await admit(conversation_id, follow_up)
        # The turn ends, and reports, while the firing replica still holds the claim.
        turn_id = env.scheduler.turn_ids[conversation_id]
        env.scheduler.running.discard(conversation_id)
        await _settle_turn(env, turn_id, "completed")
        await service._on_turn_completed(
            Event(
                type=EventType.TURN_COMPLETED,
                data={
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    **env.scheduler.provenance(conversation_id),
                },
            )
        )
        return error

    env.scheduler.request_follow_up_turn = instant_turn
    await service.start()
    try:
        await _until_async(lambda: _settled(env, driver_id))
    finally:
        await service.shutdown()
    assert (await _row(env, driver_id)).last_outcome == "completed"


async def _settled(env: Any, driver_id: str) -> bool:
    row = await _row(env, driver_id)
    return row.iterations == 1 and row.iteration_started_at is None


async def test_loop_waits_while_another_loops_iteration_is_unsettled(env) -> None:
    service = env.service()
    crashed = await _loop(service, "first")
    admit = env.scheduler.request_follow_up_turn

    async def crash_first(conversation_id: str, follow_up: Any) -> Any:
        if follow_up.driver_id == crashed:
            raise RuntimeError("controller lost during admission")
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = crash_first
    env.clock.advance(seconds=1)
    second = await _loop(service, "second")
    await service.run_due()
    assert env.scheduler.fires == []
    assert (await _row(env, second)).last_outcome == "deferred_busy"

    env.clock.advance(minutes=6)
    await service.run_due()  # the stale sweep settles the lost fire, then the second runs

    first_row = await _row(env, crashed)
    assert first_row.iteration_started_at is None
    assert (first_row.last_outcome, first_row.last_outcome_reason) == ("failed", "not_admitted")
    assert [fire.driver_id for fire in env.scheduler.fires] == [second]


async def test_expiry_notice_is_retried_until_it_is_stored(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=3600, expires_in_seconds=3600)
    env.scheduler.running.add("chat")  # a user turn spans the expiry
    env.clock.advance(hours=1)
    await service.run_due()
    env.scheduler.running.discard("chat")

    env.guardrails.unavailable = True
    await service.evaluate_conversation("chat")
    env.guardrails.unavailable = False
    await service.evaluate_conversation("chat")
    await service.evaluate_conversation("chat")

    assert env.guardrails.notices == [f"Loop {driver_id} expired."]


async def test_idle_expiry_notice_survives_a_failed_first_write(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=3600, expires_in_seconds=7200)
    async with env.factory() as db:
        (await db.get(ConversationDriverRow, driver_id)).next_fire_at = START + timedelta(hours=2)
        await db.commit()
    env.clock.advance(hours=2)

    env.guardrails.unavailable = True
    await service.run_due()  # the chat is idle; Intaris rejects the notice
    assert (await _row(env, driver_id)).status == "expired"
    env.guardrails.unavailable = False
    env.clock.advance(minutes=5)
    await service.run_due()  # the periodic reconcile retries the pending notice
    await service.evaluate_conversation("chat")

    assert env.guardrails.notices == [f"Loop {driver_id} expired."]


async def test_fire_losing_to_a_turn_that_ends_before_release_fires_after_it(env) -> None:
    service = env.service()
    await _loop(service)
    admit = env.scheduler.request_follow_up_turn
    attempts: list[int] = []

    async def lose_once(conversation_id: str, follow_up: Any) -> Any:
        from cognis.core.turn_scheduler import TurnError

        attempts.append(follow_up.fire_seq)
        if len(attempts) == 1:
            # A user turn won the conversation and finished before the claim is free.
            return TurnError(
                code="queueing_not_allowed", message="busy", recoverable=True, transient=True
            )
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = lose_once
    await service.start()
    try:
        await _until(lambda: len(env.scheduler.fires) == 1)
    finally:
        await service.shutdown()
    assert attempts == [1, 2]


async def test_repeated_lost_races_still_fire_once_the_chat_is_idle(env, monkeypatch) -> None:
    import cognis.core.conversation_drivers as drivers

    monkeypatch.setattr(drivers, "_RACE_RECHECK_SECONDS", 0.2)
    service = env.service()
    await _loop(service)
    admit = env.scheduler.request_follow_up_turn
    attempts: list[int] = []

    async def lose_twice(conversation_id: str, follow_up: Any) -> Any:
        from cognis.core.turn_scheduler import TurnError

        attempts.append(follow_up.fire_seq)
        if len(attempts) <= 2:
            # Two short user turns each win the chat and end before the claim is free.
            return TurnError(
                code="queueing_not_allowed", message="busy", recoverable=True, transient=True
            )
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = lose_twice
    await service.start()
    try:
        await _until(lambda: len(env.scheduler.fires) == 1)
    finally:
        await service.shutdown()
    assert attempts == [1, 2, 3]


async def test_sustained_lost_races_retry_once_per_cooldown(env, monkeypatch) -> None:
    import time

    import cognis.core.conversation_drivers as drivers
    from cognis.core.turn_scheduler import TurnError

    cooldown = 0.5
    monkeypatch.setattr(drivers, "_RACE_RECHECK_SECONDS", cooldown)
    service = env.service()
    await _loop(service)
    admit = env.scheduler.request_follow_up_turn
    attempted_at: list[float] = []

    async def lose_four_times(conversation_id: str, follow_up: Any) -> Any:
        attempted_at.append(time.monotonic())
        if len(attempted_at) <= 4:
            return TurnError(
                code="queueing_not_allowed", message="busy", recoverable=True, transient=True
            )
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = lose_four_times
    await service.start()
    try:
        for _ in range(800):
            if env.scheduler.fires:
                break
            await asyncio.sleep(0.01)
    finally:
        await service.shutdown()

    gaps = [later - earlier for earlier, later in zip(attempted_at, attempted_at[1:], strict=False)]
    assert len(env.scheduler.fires) == 1 and len(gaps) == 4
    # The first lost race re-checks at once; later ones once per cooldown, never in pairs.
    assert gaps[0] < cooldown * 0.8
    assert all(gap >= cooldown * 0.9 for gap in gaps[1:])


async def test_loop_changes_wake_work_views_but_claims_do_not(env) -> None:
    from cognis.store.work_live_invalidation import read_live_work_revision

    async def revision() -> int:
        async with env.factory() as db:
            return await read_live_work_revision(db, OWNER)

    service = env.service()
    env.scheduler.running.add("chat")
    driver_id = await _loop(service)
    await service.run_due()  # deferred while the user chats: the drawer shows it
    deferred = await revision()

    # Still inside the deferred slot: the fire is claimed, checked, and released.
    await service.evaluate_conversation("chat")
    assert await revision() == deferred

    await service.stop(driver_id, OWNER)
    assert await revision() > deferred


async def test_stopping_a_loop_that_already_ended_reports_it(env) -> None:
    service = env.service()
    driver_id = await _loop(service, max_iterations=1)
    await service.run_due()
    await _end_turn(env, service)  # the only iteration completed the loop

    with pytest.raises(LoopError) as ended:
        await service.stop(driver_id, OWNER)

    assert ended.value.code == "not_running"
    row = await _row(env, driver_id)
    assert (row.status, row.last_outcome) == ("completed", "max_iterations")


async def test_persistent_admission_rejection_does_not_retry_at_once(env) -> None:
    from cognis.core.turn_scheduler import TurnError

    service = env.service()
    driver_id = await _loop(service)
    attempts: list[int] = []

    async def draining(conversation_id: str, follow_up: Any) -> Any:
        attempts.append(follow_up.fire_seq)
        return TurnError(
            code="controller_draining", message="draining", recoverable=True, transient=True
        )

    env.scheduler.request_follow_up_turn = draining
    await service.start()
    try:
        await _until(lambda: len(attempts) >= 1)
        await asyncio.sleep(0.5)
    finally:
        await service.shutdown()

    row = await _row(env, driver_id)
    assert attempts == [1]
    assert row.status == "active" and row.last_outcome == "rejected"
    assert _aware(row.next_fire_at) > env.clock.now


async def test_other_turns_never_classify_an_unadmitted_fire(env) -> None:
    service = env.service()
    driver_id = await _loop(service)

    async def lost(conversation_id: str, follow_up: Any) -> Any:
        raise RuntimeError("controller lost during admission")

    env.scheduler.request_follow_up_turn = lost
    await service.run_due()
    # The user chats meanwhile; that turn's completion is not the fire's outcome.
    await service._on_turn_completed(
        Event(type=EventType.TURN_COMPLETED, data={"conversation_id": "chat", "turn_id": "turn_x"})
    )
    env.clock.advance(minutes=6)
    await service.run_due()

    row = await _row(env, driver_id)
    assert (row.last_outcome, row.last_outcome_reason) == ("failed", "not_admitted")


async def test_replicas_firing_different_loops_of_one_chat_start_one_iteration(env) -> None:
    replica_a, replica_b = env.service(owner="a"), env.service(owner="b")
    await _loop(replica_a, "first")
    await _loop(replica_a, "second")

    await asyncio.gather(replica_a.run_due(), replica_b.run_due())

    async with env.factory() as db:
        running = await db.scalar(
            select(sa.func.count())
            .select_from(ConversationDriverRow)
            .where(ConversationDriverRow.iteration_started_at.is_not(None))
        )
    assert running == 1
    assert len(env.scheduler.fires) == 1


async def test_stopped_loop_never_fires_again(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    await service.run_due()
    await service.stop(driver_id, OWNER)
    assert await service.list_work_items(OWNER) == []

    await _end_turn(env, service)
    env.clock.advance(days=1)
    await service.run_due()
    assert len(env.scheduler.fires) == 1
    assert (await _row(env, driver_id)).status == "stopped"


async def test_only_the_owner_can_control_a_loop(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    with pytest.raises(LoopError) as stopped:
        await service.stop(driver_id, "other@example.com")
    with pytest.raises(LoopError):
        await service.run_now(driver_id, "other@example.com")
    with pytest.raises(LoopError):
        await service.create_loop(
            conversation_id="chat",
            owner_email="other@example.com",
            prompt="x",
            interval_seconds=600,
        )
    assert stopped.value.code == "not_found"
    assert await service.list_work_items("other@example.com") == []


async def test_five_active_loops_per_conversation(env) -> None:
    service = env.service()
    for index in range(5):
        await _loop(service, f"loop {index}")
    with pytest.raises(LoopError) as limited:
        await _loop(service, "sixth")
    assert limited.value.code == "limit"


async def test_loop_expires_with_a_notice(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=3600, expires_in_seconds=5400)
    await service.run_due()
    await _end_turn(env, service)  # next fire at ~1h, before expiry at 1h30m
    env.clock.advance(hours=1)
    await service.run_due()
    env.clock.advance(minutes=1)
    await _end_turn(env, service)  # the next fire would land after expiry

    row = await _row(env, driver_id)
    assert row.status == "expired"
    assert env.guardrails.notices[-1] == f"Loop {driver_id} expired."
    assert env.published[-1].data["loop_id"] == driver_id


async def test_expiry_default_and_maximum_come_from_settings(env) -> None:
    from cognis.store.queries import upsert_setting

    service = env.service()
    async with env.factory() as db:
        await upsert_setting(db, "loop.default_expiry_days", 2, "loop")
        await upsert_setting(db, "loop.max_expiry_days", 3, "loop")
        await db.commit()
    view = await service.create_loop(
        conversation_id="chat", owner_email=OWNER, prompt="x", interval_seconds=600
    )
    assert view.expires_at == START + timedelta(days=2)
    with pytest.raises(LoopError):
        await service.create_loop(
            conversation_id="chat",
            owner_email=OWNER,
            prompt="x",
            interval_seconds=600,
            expires_in_seconds=4 * 86400,
        )


async def test_max_iterations_completes_the_loop(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=600, max_iterations=2)
    for _ in range(2):
        await service.run_due()
        await _end_turn(env, service)
        env.clock.advance(minutes=15)
    await service.run_due()

    assert len(env.scheduler.fires) == 2
    assert (await _row(env, driver_id)).status == "completed"
    assert env.guardrails.notices[-1] == f"Loop {driver_id} finished its 2 iterations."


async def test_failed_iterations_back_off_then_fail_and_run_resumes(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=600)
    delays = []
    for _ in range(3):
        await service.run_due()
        started = env.clock.now
        await _end_turn(env, service, error_code="executor_unavailable", recoverable=True)
        row = await _row(env, driver_id)
        if row.next_fire_at is not None:
            delays.append((_aware(row.next_fire_at) - started).total_seconds())
            env.clock.now = _aware(row.next_fire_at)

    row = await _row(env, driver_id)
    assert delays == [1200, 2400]
    assert row.status == "failed" and row.consecutive_errors == 3
    assert "3 failed iterations" in env.guardrails.notices[-1]
    assert (await service.list_work_items(OWNER))[0].status == "failed"

    await service.run_now(driver_id, OWNER)
    await service.run_due()
    assert len(env.scheduler.fires) == 4
    assert (await _row(env, driver_id)).consecutive_errors == 0


async def test_unrecoverable_iteration_stops_the_loop_at_once(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    await service.run_due()
    await _end_turn(env, service, error_code="forbidden", recoverable=False)

    row = await _row(env, driver_id)
    assert row.status == "failed" and row.last_outcome == "unrecoverable"


async def test_cancelled_iteration_keeps_the_loop(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    await service.run_due()
    await _end_turn(env, service, error_code="turn_cancelled", recoverable=True)

    row = await _row(env, driver_id)
    assert row.status == "active" and row.consecutive_errors == 0
    assert row.next_fire_at is not None


async def test_cache_ttl_snaps_the_scheduled_interval_and_shows_it(env) -> None:
    service = env.service(ttl=3600)
    driver_id = await _loop(service, interval_seconds=3600)
    item = (await service.list_work_items(OWNER))[0]
    assert item.subtitle == "every ~58m · #0"
    await service.run_due()
    await _end_turn(env, service)
    row = await _row(env, driver_id)
    delay = (_aware(row.next_fire_at) - env.clock.now).total_seconds()
    assert 3480 * 0.98 <= delay <= 3480


# ---------------------------------------------------------------------------
# Self-paced loops
# ---------------------------------------------------------------------------


async def test_self_paced_loop_follows_loop_next(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=None)
    await service.run_due()
    scope = await service.scope_for_follow_up("chat", env.scheduler.fires[-1])
    assert scope is not None and scope.trigger == "self_paced"
    await service.request_next(
        conversation_id="chat",
        driver_id=driver_id,
        fire_seq=scope.fire_seq,
        delay_seconds=600,
        reason="CI running",
        notify=True,
    )
    await _end_turn(env, service)

    row = await _row(env, driver_id)
    delay = (_aware(row.next_fire_at) - env.clock.now).total_seconds()
    assert 588 <= delay <= 600
    assert row.last_outcome_reason == "CI running"
    env.clock.advance(minutes=10)
    await service.run_due()
    assert env.scheduler.fires[-1].mode.value == "notify"
    assert env.scheduler.fires[0].mode.value == "integrate"


async def test_self_paced_loop_ends_on_loop_stop_with_a_notice(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=None)
    await service.run_due()
    await service.request_stop(
        conversation_id="chat", driver_id=driver_id, fire_seq=1, reason="merged"
    )
    await _end_turn(env, service)
    env.clock.advance(hours=2)
    await service.run_due()

    assert len(env.scheduler.fires) == 1
    assert (await _row(env, driver_id)).status == "stopped"
    assert env.guardrails.notices[-1] == f"Loop {driver_id} stopped by the agent: merged"


async def test_self_paced_iteration_without_next_or_stop_ends_the_loop(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=None)
    await service.run_due()
    await _end_turn(env, service)

    row = await _row(env, driver_id)
    assert row.status == "completed" and row.last_outcome == "no_next"
    assert "did not schedule a next run" in env.guardrails.notices[-1]


async def test_loop_next_is_rejected_for_fixed_loops_and_outside_iterations(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    with pytest.raises(LoopError):
        await service.request_stop(
            conversation_id="chat", driver_id=driver_id, fire_seq=1, reason="x"
        )
    await service.run_due()
    with pytest.raises(LoopError):
        await service.request_next(
            conversation_id="chat",
            driver_id=driver_id,
            fire_seq=1,
            delay_seconds=60,
            reason="x",
            notify=False,
        )
    await service.request_stop(
        conversation_id="chat", driver_id=driver_id, fire_seq=1, reason="done"
    )
    assert (await _row(env, driver_id)).status == "stopped"


async def test_loop_controls_from_an_earlier_iteration_are_rejected(env) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=None)
    await service.run_due()
    await service.request_next(
        conversation_id="chat",
        driver_id=driver_id,
        fire_seq=1,
        delay_seconds=60,
        reason="soon",
        notify=False,
    )
    await _end_turn(env, service)
    env.clock.advance(minutes=2)
    await service.run_due()  # iteration 2 runs

    with pytest.raises(LoopError):
        await service.request_stop(
            conversation_id="chat", driver_id=driver_id, fire_seq=1, reason="stale"
        )
    assert await service.scope_for_follow_up("chat", env.scheduler.fires[0]) is None
    assert (await _row(env, driver_id)).status == "active"


async def test_only_a_loop_fire_and_its_own_successors_get_the_loop_scope(env) -> None:
    from cognis.core.followups import (
        GOAL_NOT_MET_REASON,
        TOOL_CALL_CEILING_CONTINUATION_REASON,
        ContinuationFollowUp,
        build_automatic_continuation_follow_up,
    )

    service = env.service()
    await _loop(service, interval_seconds=None)
    await service.run_due()
    fire = env.scheduler.fires[-1]
    ceiling = build_automatic_continuation_follow_up(
        conversation_id="chat",
        turn_id="turn-1",
        reason=TOOL_CALL_CEILING_CONTINUATION_REASON,
        metadata={},
        prior_follow_up=fire,
    )
    goal = ContinuationFollowUp(
        follow_up_id="goal:1",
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

    assert (await service.scope_for_follow_up("chat", fire)).fire_seq == 1
    assert (await service.scope_for_follow_up("chat", ceiling)).fire_seq == 1
    # The iteration is still running, but a /goal continuation is not part of it.
    assert await service.scope_for_follow_up("chat", goal) is None
    assert await service.scope_for_follow_up("chat", None) is None


@pytest.mark.parametrize("partial_output", [True, False])
async def test_stopping_an_iteration_cancels_it_and_keeps_the_loop(env, partial_output) -> None:
    service = env.service()
    driver_id = await _loop(service, interval_seconds=None)
    await service.run_due()
    env.scheduler.running.discard("chat")
    await _settle_turn(env, env.scheduler.turn_ids["chat"], "cancelled")
    data = {"conversation_id": "chat", **env.scheduler.provenance("chat")}
    if partial_output:
        # Stop after the agent streamed text: the turn completes with partial output.
        await service._on_turn_completed(
            Event(
                type=EventType.TURN_COMPLETED,
                data={**data, "partial": True, "finish_reason": "user_cancelled"},
            )
        )
    else:
        await service._on_turn_error(
            Event(
                type=EventType.TURN_ERROR,
                data={**data, "error_code": "turn_cancelled", "recoverable": True},
            )
        )
    await service.evaluate_conversation("chat")

    row = await _row(env, driver_id)
    # A self-paced iteration that ended without loop_next would end the loop; a
    # cancelled one keeps its schedule instead.
    assert (row.status, row.last_outcome) == ("active", "cancelled")
    assert row.next_fire_at is not None and row.consecutive_errors == 0


async def test_a_fire_reserved_before_a_stop_is_not_current_at_admission(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    stopped_first: list[bool] = []
    admit = env.scheduler.request_follow_up_turn

    async def stop_before_admission(conversation_id: str, follow_up: Any) -> Any:
        from cognis.core.turn_scheduler import TurnError

        # The reservation is committed; the user stops the loop before admission.
        await service.stop(driver_id, OWNER)
        current = await service.is_fire_current(conversation_id, follow_up)
        stopped_first.append(not current)
        if not current:
            return TurnError(code="stale_follow_up", message="stale", recoverable=False)
        return await admit(conversation_id, follow_up)

    env.scheduler.request_follow_up_turn = stop_before_admission
    await service.run_due()

    row = await _row(env, driver_id)
    assert stopped_first == [True] and env.scheduler.fires == []
    assert (row.status, row.iteration_started_at, row.iterations) == ("stopped", None, 0)
    assert env.guardrails.notices == []


async def test_admission_check_accepts_only_the_current_reservation(env) -> None:
    service = env.service()
    driver_id = await _loop(service)
    await service.run_due()
    current = env.scheduler.fires[-1]
    stale = current.model_copy(update={"fire_seq": current.fire_seq + 1})

    assert await service.is_fire_current("chat", current)
    assert not await service.is_fire_current("chat", stale)
    assert not await service.is_fire_current("signal-chat", current)
    await service.stop(driver_id, OWNER)
    assert not await service.is_fire_current("chat", current)


# ---------------------------------------------------------------------------
# Event-driven idle re-check
# ---------------------------------------------------------------------------


async def _until(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_conversation_state_change_fires_a_deferred_loop(env) -> None:
    service = env.service()
    env.scheduler.running.add("chat")
    driver_id = await _loop(service)
    await service.run_due()
    assert (await _row(env, driver_id)).last_outcome == "deferred_busy"
    await service.start()
    try:
        env.scheduler.running.discard("chat")
        await env.bus.publish(
            Event(
                type=EventType.CLUSTER_SCOPE_INVALIDATED,
                data={"kind": "chat_scope_changed", "scope": {"conversation_id": "chat"}},
            )
        )
        await _until(lambda: len(env.scheduler.fires) == 1)
    finally:
        await service.shutdown()


# ---------------------------------------------------------------------------
# Commands, including a non-web channel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("conversation_id", ["chat", "signal-chat"])
async def test_loop_commands_work_the_same_in_every_channel(env, conversation_id: str) -> None:
    from cognis.core.commands import CommandDispatcher, is_system_slash_command_message
    from cognis.core.session import _to_conversation_model
    from cognis.store.queries import get_conversation

    service = env.service()
    dispatcher = CommandDispatcher(
        session_factory=env.factory,
        session_manager=None,
        session_cache=None,
        compaction_strategy=None,
        providers=None,
        pause_waiter=None,
        notification_service=None,
        conversation_drivers=service,
    )
    async with env.factory() as db:
        conversation = _to_conversation_model(await get_conversation(db, conversation_id))

    async def run(command: str) -> Any:
        assert is_system_slash_command_message(command)
        return await dispatcher.dispatch(
            command,
            conversation=conversation,
            session=SimpleNamespace(),
            agent=SimpleNamespace(),
            user_email=OWNER,
        )

    created = await run("/loop 5m check the deploy")
    assert created.type == "system_message"
    driver_id = created.data["loop_id"]
    assert created.text.startswith(f"Started {driver_id}: every 5m (runs 4m45s after")
    listed = await run("/loop")
    assert f"`{driver_id}` every ~4m45s · #0" in listed.text
    assert (await run("/loop run")).text.startswith(f"{driver_id} runs now")
    assert (await run("/loop stop")).text == f"Stopped {driver_id}."
    assert (await run("/loop")).text.startswith("No loops in this chat.")
    assert (await run("/loop 30s x")).type == "error"


async def test_loop_suggestions_offer_subcommands_and_ids(env) -> None:
    from cognis.core.commands import CommandDispatcher
    from cognis.core.session import _to_conversation_model
    from cognis.store.queries import get_conversation

    service = env.service()
    driver_id = await _loop(service)
    dispatcher = CommandDispatcher(
        session_factory=env.factory,
        session_manager=None,
        session_cache=None,
        compaction_strategy=None,
        providers=None,
        pause_waiter=None,
        notification_service=None,
        conversation_drivers=service,
    )
    async with env.factory() as db:
        conversation = _to_conversation_model(await get_conversation(db, "chat"))
    suggestions = await dispatcher.suggest(
        "/loop stop ",
        conversation=conversation,
        session=None,
        agent=SimpleNamespace(),
        user_email=OWNER,
    )
    assert [item.insert_text for item in suggestions] == [
        "/loop stop",
        "/loop stop all",
        f"/loop stop {driver_id}",
    ]


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


async def test_conversation_driver_schema_bootstrap_and_migration(env, monkeypatch) -> None:
    service = env.service()
    driver_id = await _loop(service)
    migration = importlib.import_module("cognis.store.migrations.versions.199_conversation_drivers")

    def migrate(db: Any, operation: str) -> None:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(db)))
        getattr(migration, operation)()

    await run_schema_bootstrap(env.engine)
    await run_schema_bootstrap(env.engine)
    async with env.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "upgrade"))
    assert (await _row(env, driver_id)).prompt == "check PR 412"

    async with env.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "downgrade"))
        assert not await db.run_sync(
            lambda conn: sa.inspect(conn).has_table("conversation_drivers")
        )
        # The previous schema: no table. Bootstrap and the migration both install it.
        await db.run_sync(lambda conn: migrate(conn, "upgrade"))
        await db.run_sync(lambda conn: migrate(conn, "upgrade"))
        columns = await db.run_sync(
            lambda conn: sa.inspect(conn).get_columns("conversation_drivers")
        )
        indexes = await db.run_sync(
            lambda conn: sa.inspect(conn).get_indexes("conversation_drivers")
        )
    nullable = {column["name"]: column["nullable"] for column in columns}
    assert set(nullable) == {
        "driver_id",
        "conversation_id",
        "owner_email",
        "kind",
        "trigger",
        "prompt",
        "interval_seconds",
        "effective_interval_seconds",
        "status",
        "next_fire_at",
        "deferred_since",
        "fire_seq",
        "iteration_started_at",
        "iteration_outcome",
        "pending_delay_seconds",
        "notify_next",
        "claim_owner",
        "claim_expires_at",
        "consecutive_errors",
        "iterations",
        "max_iterations",
        "expires_at",
        "last_outcome",
        "last_outcome_reason",
        "last_outcome_at",
        "created_at",
        "updated_at",
    }
    assert not nullable["expires_at"] and not nullable["fire_seq"]
    assert nullable["next_fire_at"] and nullable["claim_owner"]
    assert {index["name"]: index["column_names"] for index in indexes} == {
        "ix_conversation_drivers_due": ["status", "next_fire_at"],
        "ix_conversation_drivers_conversation": ["conversation_id"],
    }
    async with env.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "downgrade"))
    await run_schema_bootstrap(env.engine)
    await run_schema_bootstrap(env.engine)
    async with env.engine.connect() as db:
        assert await db.run_sync(lambda conn: sa.inspect(conn).has_table("conversation_drivers"))
