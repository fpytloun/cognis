"""Follow-up turns keep the authority of the chain the owner started."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import schema as sa_schema
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import AgentLoop
from cognis.core.followups import (
    ContinuationFollowUp,
    DelegationResultFollowUp,
    FollowUpMode,
    FollowUpOriginKind,
    FollowUpRelevanceHint,
    FollowUpRequiredAction,
    FollowUpStatus,
    OtherFollowUp,
    TaskResultFollowUp,
)
from cognis.core.trusted_evidence import (
    authenticated_direct_user_origin,
    classify_origin,
    serialize_evidence_origin,
)
from cognis.core.workflow_step_scope import continues_owner_chain
from cognis.models.session import ConversationContext
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import DirectTurnRequestRow
from cognis.store.queries import create_agent, create_conversation, create_task, create_user

OWNER = "owner@example.com"
CONVERSATION = "conversation-root"


def _origin(*, authenticated: bool, system_initiated: bool) -> Any:
    return classify_origin(
        {"authenticated_user_input": authenticated},
        system_initiated=system_initiated,
        is_retry=False,
        delegated=False,
        workflow=False,
        managed=False,
        forked=False,
        channel_controller=False,
    )


OWNER_INPUT = authenticated_direct_user_origin()
# What an open channel admits for a sender who is not the verified owner.
UNVERIFIED_INPUT = _origin(authenticated=False, system_initiated=False)
FOLLOW_UP = _origin(authenticated=False, system_initiated=True)


def _task_result(**update: Any) -> TaskResultFollowUp:
    return TaskResultFollowUp(
        follow_up_id="task-result",
        mode=FollowUpMode.INTEGRATE,
        origin_kind=FollowUpOriginKind.TASK_RESULT,
        relevance_hint=FollowUpRelevanceHint.SAME_THREAD,
        required_action=FollowUpRequiredAction.INTEGRATE_RESULT,
        status=FollowUpStatus.COMPLETED,
        task_id="task-1",
        task_title="Rewire",
        source_type="agent",
        delivery_mode="default",
        **update,
    )


DELEGATION = DelegationResultFollowUp(
    follow_up_id="delegation-result",
    mode=FollowUpMode.INTEGRATE,
    origin_kind=FollowUpOriginKind.DELEGATION_RESULT,
    relevance_hint=FollowUpRelevanceHint.SAME_THREAD,
    required_action=FollowUpRequiredAction.INTEGRATE_RESULT,
    status=FollowUpStatus.COMPLETED,
    child_session_id="session-child",
)


HOOK = OtherFollowUp(
    follow_up_id="hook_1",
    mode=FollowUpMode.INTEGRATE,
    origin_kind=FollowUpOriginKind.OTHER,
    relevance_hint=FollowUpRelevanceHint.SAME_THREAD,
    required_action=FollowUpRequiredAction.OTHER,
    status=FollowUpStatus.COMPLETED,
    title="Hook: audit",
    metadata={"hook_run_id": "hrun_1", "hook_id": "hook_1"},
)


@pytest.fixture(params=["sqlite", "postgres"])
async def factory(tmp_path: Any, request: Any) -> Any:
    admin = None
    schema = f"owner_chain_{uuid.uuid4().hex}"
    if request.param == "sqlite":
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'chain.db'}")
    else:
        url = os.getenv("COGNIS_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        admin = create_async_engine(url)
        async with admin.begin() as connection:
            await connection.execute(sa_schema.CreateSchema(schema))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        await run_schema_bootstrap(engine)
        session_factory = create_session_factory(engine)
        async with session_factory() as db:
            await create_user(db, email=OWNER, name="Owner", password_hash="x")
            await create_agent(
                db, agent_id="riker", owner_email=OWNER, name="Riker", status="active"
            )
            await create_conversation(db, OWNER, "riker", "web", conversation_id=CONVERSATION)
            await db.commit()
        yield session_factory
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(sa_schema.DropSchema(schema, cascade=True))
            await admin.dispose()


async def _admit(
    factory: Any,
    origin: Any,
    follow_up: Any = None,
    *,
    continued_by: str | None = None,
    content: str = "",
) -> str:
    """Record one durable turn request of the root chat, as the turn scheduler does.

    ``continued_by`` records the automatic continuation that took the turn over.
    """
    turn_id = f"turn_{uuid.uuid4().hex[:12]}"
    metadata: dict[str, Any] = {"evidence_origin": serialize_evidence_origin(origin)}
    if follow_up is not None:
        metadata["follow_up"] = follow_up.model_dump(mode="json")
    outcome = (
        {
            "phase": "automatic_continuation_handoff",
            "successor_request_id": "request-successor",
            "successor_turn_id": continued_by,
        }
        if continued_by
        else None
    )
    async with factory() as db:
        db.add(
            DirectTurnRequestRow(
                turn_id=turn_id,
                conversation_id=CONVERSATION,
                agent_id="riker",
                user_id=OWNER,
                idempotency_scope="test",
                idempotency_key=turn_id,
                admission_hash="x",
                payload_hash="x",
                payload={"schema_version": 1, "content": content, "metadata": metadata},
                status="completed",
                outcome=outcome,
            )
        )
        await db.commit()
    return turn_id


async def _continues(
    factory: Any, turn_id: str, follow_up: Any = DELEGATION, *, conversation_type: str = "web"
) -> bool:
    return await continues_owner_chain(
        factory,
        owner_email=OWNER,
        conversation_id=CONVERSATION,
        conversation_type=conversation_type,
        turn_id=turn_id,
        follow_up=follow_up,
    )


def _continuation(attempt: int = 1) -> ContinuationFollowUp:
    return ContinuationFollowUp(
        follow_up_id=f"continuation-{attempt}",
        mode=FollowUpMode.INTEGRATE,
        origin_kind=FollowUpOriginKind.CONTINUATION,
        relevance_hint=FollowUpRelevanceHint.SAME_THREAD,
        required_action=FollowUpRequiredAction.INTEGRATE_RESULT,
        status=FollowUpStatus.COMPLETED,
        reason="tool_call_ceiling",
        attempt=attempt,
        max_attempts=3,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("conversation_type", "expected"),
    [
        # Every person's turn in a web chat is the owner's own.
        ("web", True),
        # A messaging chat may hold an unverified sender's request.
        ("signal", False),
    ],
)
async def test_returned_work_continues_the_owner_only_in_a_web_chat(
    factory: Any, conversation_type: str, expected: bool
) -> None:
    current = await _admit(factory, FOLLOW_UP, DELEGATION)

    assert await _continues(factory, current, conversation_type=conversation_type) is expected


async def _continuation_chain(factory: Any, start: Any, start_follow_up: Any = None) -> str:
    """A turn taken over by two automatic continuations; returns the last one."""
    second, third = f"turn_{uuid.uuid4().hex[:12]}", f"turn_{uuid.uuid4().hex[:12]}"
    await _admit(factory, start, start_follow_up, continued_by=second)
    # A message queued while the turn ran does not belong to its chain.
    await _admit(factory, OWNER_INPUT)
    async with factory() as db:
        for turn_id, follow_up, successor in (
            (second, _continuation(1), third),
            (third, _continuation(2), None),
        ):
            db.add(
                DirectTurnRequestRow(
                    turn_id=turn_id,
                    conversation_id=CONVERSATION,
                    agent_id="riker",
                    user_id=OWNER,
                    idempotency_scope="test",
                    idempotency_key=turn_id,
                    admission_hash="x",
                    payload_hash="x",
                    payload={
                        "schema_version": 1,
                        "metadata": {
                            "evidence_origin": serialize_evidence_origin(FOLLOW_UP),
                            "follow_up": follow_up.model_dump(mode="json"),
                        },
                    },
                    status="completed",
                    outcome=(
                        {
                            "phase": "automatic_continuation_handoff",
                            "successor_turn_id": successor,
                        }
                        if successor
                        else None
                    ),
                )
            )
        await db.commit()
    return third


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "start_follow_up", "expected"),
    [
        (OWNER_INPUT, None, True),
        (UNVERIFIED_INPUT, None, False),
        # Continuing a non-granting task's result stays outside, also in a web chat.
        (FOLLOW_UP, "agent_composed_task", False),
        (FOLLOW_UP, "owner_task", True),
    ],
)
async def test_an_automatic_continuation_inherits_the_turn_it_continues(
    factory: Any, start: Any, start_follow_up: str | None, expected: bool
) -> None:
    async with factory() as db:
        await create_task(
            db,
            task_id="task-1",
            created_by=OWNER,
            agent_id="riker",
            title="Rewire",
            source_type="agent",
            creation_origin="agent_composed"
            if start_follow_up == "agent_composed_task"
            else "owner_delegated",
        )
        await db.commit()
    last = await _continuation_chain(factory, start, _task_result() if start_follow_up else None)

    assert await _continues(factory, last, _continuation(2)) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("settled_between", [1, 150])
async def test_the_handoff_is_found_behind_nul_escapes_and_a_busy_history(
    factory: Any, settled_between: int
) -> None:
    second = f"turn_{uuid.uuid4().hex[:12]}"
    # PDF text extracted into a message can hold NUL escapes.
    await _admit(factory, OWNER_INPUT, content="Fi\u0000ip", continued_by=second)
    for _ in range(settled_between):
        await _admit(factory, OWNER_INPUT, content="Na\u0000me", continued_by="turn_elsewhere")
    async with factory() as db:
        db.add(
            DirectTurnRequestRow(
                turn_id=second,
                conversation_id=CONVERSATION,
                agent_id="riker",
                user_id=OWNER,
                idempotency_scope="test",
                idempotency_key=second,
                admission_hash="x",
                payload_hash="x",
                payload={"schema_version": 1, "metadata": {}},
                status="completed",
            )
        )
        await db.commit()

    assert await _continues(factory, second, _continuation()) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_by", "origin", "expected"),
    [
        (OWNER, "owner_configured", True),
        (OWNER, "owner_delegated", True),
        # Asked for by an unverified sender, delivered to the owner's chat.
        (OWNER, "agent_composed", False),
        ("someone@example.com", "owner_delegated", False),
    ],
)
async def test_a_task_result_carries_the_authority_of_its_task(
    factory: Any, created_by: str, origin: str, expected: bool
) -> None:
    async with factory() as db:
        if created_by != OWNER:
            await create_user(db, email=created_by, name="Someone", password_hash="x")
        await create_task(
            db,
            task_id="task-1",
            created_by=created_by,
            agent_id="riker",
            title="Rewire",
            source_type="agent",
            creation_origin=origin,
        )
        await db.commit()
    # The chat does not matter: the result may arrive in another chat.
    current = await _admit(factory, FOLLOW_UP, _task_result())

    for conversation_type in ("web", "signal"):
        assert (
            await _continues(factory, current, _task_result(), conversation_type=conversation_type)
            is expected
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "follow_up",
    [HOOK, _task_result(project_result=True)],
    ids=["hook", "other_members_project_task"],
)
async def test_hooks_and_other_members_results_never_continue_the_owners_chain(
    factory: Any, follow_up: Any
) -> None:
    await _admit(factory, OWNER_INPUT)
    current = await _admit(factory, FOLLOW_UP)

    assert await _continues(factory, current, follow_up) is False


@pytest.mark.asyncio
async def test_a_follow_up_without_a_durable_cause_fails_closed(factory: Any) -> None:
    await _admit(factory, OWNER_INPUT)

    # A continuation whose predecessor recorded no handoff.
    assert await _continues(factory, await _admit(factory, FOLLOW_UP), _continuation()) is False
    # A task result whose task is gone.
    assert await _continues(factory, await _admit(factory, FOLLOW_UP), _task_result()) is False


def _turn(*, owner_chain: bool, **overrides: Any) -> Any:
    """The parts of a direct chat turn that decide the authority it configures with."""
    session = {
        "user_email": OWNER,
        "session_id": "session-root",
        "parent_session_id": None,
        "delegation_mode": None,
    } | overrides.pop("session", {})
    agent = {"agent_id": "riker", "owner_email": OWNER, "agent_type": "primary"} | overrides.pop(
        "agent", {}
    )
    return SimpleNamespace(
        session=SimpleNamespace(**session),
        agent=SimpleNamespace(**agent),
        conversation=SimpleNamespace(
            conversation_id=CONVERSATION,
            context=overrides.pop("context", ConversationContext(type="web")),
        ),
        task_id=overrides.pop("task_id", None),
        step_run_id=overrides.pop("step_run_id", None),
        user_origin=FOLLOW_UP,
        owner_chain=owner_chain,
    )


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        (_turn(owner_chain=True), "owner_delegated"),
        (_turn(owner_chain=False), "agent_composed"),
        # Shared agents used by another user, other users' agents.
        (_turn(owner_chain=True, session={"user_email": "guest@example.com"}), "agent_composed"),
        (
            _turn(owner_chain=True, agent={"owner_email": "someone@example.com"}),
            "agent_composed",
        ),
        # Delegated children and hook forks run in child sessions.
        (
            _turn(
                owner_chain=True,
                session={"parent_session_id": "session-parent", "delegation_mode": "delegate"},
            ),
            "agent_composed",
        ),
        # Task steps and managed conversations.
        (
            _turn(owner_chain=True, task_id="task-1", step_run_id="sr-1"),
            "agent_composed",
        ),
        (_turn(owner_chain=True, context=ConversationContext(type="agent_work")), "agent_composed"),
    ],
)
def test_only_the_owners_primary_root_chat_inherits_the_owners_chain(
    turn: Any, expected: str
) -> None:
    assert AgentLoop._agent_creation_origin(turn) == expected
