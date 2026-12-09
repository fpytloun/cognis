"""Task recovery of calls a step dispatched after compaction rotated its session."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import update

from cognis.core.agent_loop import AgentLoop, PauseWaiter, SessionLock
from cognis.core.canonical_history import CanonicalHistoryUnavailable
from cognis.core.events import EventBus
from cognis.core.session import SessionManager, _to_conversation_model, _to_session_model
from cognis.core.session_cache import SessionCache
from cognis.core.task_execution import bind_task_execution_fence, reset_task_execution_fence
from cognis.core.task_tool_recovery import recover_task_tools
from cognis.core.workflow_engine import WorkflowEngine
from cognis.models.agent import AgentDefinition
from cognis.models.session import SessionEvent
from cognis.models.task import TaskModel
from cognis.models.tool import ToolDefinition, ToolResult, ToolSource
from cognis.models.workflow import StepDefinition
from cognis.store.models import Conversation, Session, StepRun, Task
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.integration.test_task_delegation_recovery import _claim, _Ledger, _seed
from tests.integration.test_task_delegation_recovery import database as _database_fixture
from tests.unit.test_agent_loop import _NoopSessionCache, _parallel_group_ctx
from tests.unit.test_session_manager import _Cache, _Providers

pytestmark = pytest.mark.integration
database = _database_fixture


@pytest.mark.asyncio
async def test_model_failure_after_rotation_retries_in_successor(tmp_path, monkeypatch):
    from cognis.core.compaction.strategy import _pin_tail_admissions
    from cognis.core.immutable_prefix import (
        ImmutablePrefixEntry,
        build_context_snapshot_event,
        build_prefix_message_events,
    )
    from cognis.core.runtime import ResolvedStepRuntime
    from cognis.models.session import ConversationModel, SessionModel
    from cognis.models.task import TaskStatus
    from cognis.models.workflow import Workflow, WorkflowState
    from cognis.providers.llm.errors import LLMStreamProviderError
    from cognis.store.queries import create_conversation, create_session
    from tests.unit.test_workflow_admission_recovery import (
        _CompletingLLM,
        _replica_loop,
        _SessionEventStore,
    )
    from tests.unit.test_workflow_deterministic_execution import _engine_runtime

    ledger = _Ledger(None, None)
    ledger.interrupt.clear()
    guardrails = _SessionEventStore()
    guardrails.record_events = ledger.record_events
    guardrails.read_events = ledger.read_events
    guardrails.create_session = AsyncMock()
    guardrails.update_session_status = AsyncMock()
    guardrails.get_session = AsyncMock(
        return_value=SimpleNamespace(
            intention="Complete the task",
            title=None,
            status="active",
            updated_at=None,
            analytics_enabled=True,
            guardrails_enabled=True,
        )
    )
    llm = _CompletingLLM()
    providers = SimpleNamespace(guardrails=guardrails, llm=llm)
    cache = SessionCache(providers.guardrails)
    loop = _replica_loop(None, providers, cache)
    db_engine, factory, engine, task, _ = await _engine_runtime(tmp_path, agent_loop=loop)
    loop._session_factory = factory
    manager = SessionManager(factory, providers, cache)
    loop.session_manager = manager
    monkeypatch.setattr(manager, "refresh_intaris_session_policy", AsyncMock())
    engine._providers, engine._session_cache, engine._session_manager = providers, cache, manager
    conversation = ConversationModel(
        conversation_id=uuid4().hex,
        user_email=task.created_by,
        agent_id=task.agent_id,
        context={"type": "web"},
    )
    source = SessionModel(
        session_id=uuid4().hex,
        conversation_id=conversation.conversation_id,
        user_email=task.created_by,
        agent_id=task.agent_id,
    )
    source.intaris_session_id = source.session_id
    async with factory() as db:
        await create_conversation(
            db, task.created_by, task.agent_id, "web", conversation_id=conversation.conversation_id
        )
        await create_session(
            db,
            conversation.conversation_id,
            task.created_by,
            task.agent_id,
            session_id=source.session_id,
            intaris_session_id=source.session_id,
        )
        (
            await db.get(Conversation, conversation.conversation_id)
        ).active_session_id = source.session_id
        await db.commit()
    identity = ImmutablePrefixEntry(role="system", source="identity", content="Task agent.")
    await ledger.record_events(source.session_id, build_prefix_message_events([identity]))
    identity.seq = 1
    await ledger.record_events(
        source.session_id, [build_context_snapshot_event([identity], snapshot_source="bootstrap")]
    )
    successor = None
    completing = llm.stream_generate
    allow_completion = False

    async def stream(messages, **kwargs):
        nonlocal successor
        if successor is None:
            entry = cache.get_entry(source.session_id)
            events = list(entry.events)
            _, tail = _pin_tail_admissions(events, len(events), 0)
            successor = await manager.rotate_session(
                conversation_id=conversation.conversation_id,
                current_session=source,
                intention="Continue the task",
                compaction_summary="Continue the task.",
                tail_events=tail,
            )
        if not allow_completion:
            # A provider-directed delay beyond the inline cap makes the step
            # failure transient, so the workflow defers and retries it later.
            raise LLMStreamProviderError(
                "Connection reset",
                payload={"category": "connection", "retry_after_seconds": 300},
            )
        async for chunk in completing(messages, **kwargs):
            yield chunk

    llm.stream_generate = stream
    monkeypatch.setattr(
        engine, "_create_step_session", AsyncMock(return_value=(conversation, source))
    )
    agent = AgentDefinition(agent_id=task.agent_id, owner_email=task.created_by, name="Agent")
    monkeypatch.setattr(engine, "_resolve_step_agents", AsyncMock(return_value=(agent, agent)))
    monkeypatch.setattr(
        engine,
        "_resolve_step_runtime",
        AsyncMock(
            return_value=ResolvedStepRuntime(
                tool_registry=ToolRegistry(),
                executor_connection=SimpleNamespace(),
                cleanup=AsyncMock(),
                executor_environment=None,
                runtime_info={"runtime_source": "test"},
            )
        ),
    )
    step = StepDefinition(
        name="execute",
        type="run",
        prompt="Complete the task.",
        require_deliverable=False,
        input={"type": "null"},
        completion={"evaluate": False, "max_attempts": 1, "on_exhausted": "fail"},
    )
    workflow = Workflow(workflow_id="rotation-retry", name="Rotation retry", steps=[step])
    fence = await _claim(factory, task.task_id, "controller-one")
    token = bind_task_execution_fence(fence)
    try:
        # The transient model failure defers the task through the workflow's own
        # recovery; the queue then re-enters it like the production retry.
        task.workflow_state = WorkflowState()
        deferred = await engine.execute_workflow(task, workflow)
        assert successor is not None
        assert deferred.status == TaskStatus.READY, deferred.workflow_state.step_outputs
        assert deferred.workflow_state.last_retry_reason == "execution_failed"
        reset_task_execution_fence(token)
        await fence.close()
        async with factory() as db:
            await db.execute(
                update(Task).where(Task.task_id == task.task_id).values(scheduled_for=None)
            )
            await db.commit()
        fence = await _claim(factory, task.task_id, "controller-two")
        token = bind_task_execution_fence(fence)
        task.status = TaskStatus.RUNNING
        allow_completion = True
        result = await engine.execute_workflow(task, workflow)
        assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
        async with factory() as db:
            from cognis.store.queries import get_latest_step_run_for_task_step

            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            assert run.session_id == successor.session_id
        admissions = [
            event
            for events in ledger.events.values()
            for event in events
            if event["type"] == "user_message" and event["data"].get("turn_id") == run.step_run_id
        ]
        assert sum(not event["data"].get("compaction_tail") for event in admissions) == 1
        assert len(ledger.events) == 2
    finally:
        reset_task_execution_fence(token)
        await fence.close()
        await db_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", [False, True])
async def test_retry_after_compaction_without_pending_calls_uses_successor(database, owned):
    task_id, session_id, _, run_id, conversation_id = await _seed(database)
    async with database() as db:
        (await db.get(Conversation, conversation_id)).active_session_id = session_id
        db.add(
            StepRun(
                step_run_id=run_id,
                task_id=task_id,
                step_name="execute",
                step_type="run",
                agent_id="primary",
                conversation_id=conversation_id,
                session_id=session_id,
                intaris_session_id=session_id,
                attempt_number=1,
                status="failed",
                runtime_info={"step_event_start_seq": 1},
            )
        )
        await db.commit()
        source = _to_session_model(await db.get(Session, session_id))
    providers = _Providers()
    ledger = _Ledger(None, None)
    ledger.interrupt.clear()
    providers.guardrails.record_events = ledger.record_events
    providers.guardrails.read_events = ledger.read_events
    await ledger.record_events(
        session_id,
        [
            SessionEvent(
                type="user_message", data={"content": "Check the release", "turn_id": run_id}
            )
        ],
    )
    manager = SessionManager(database, providers, _Cache())
    successor = await manager.rotate_session(
        conversation_id=conversation_id, current_session=source, intention="Continue"
    )
    successor = await manager.rotate_session(
        conversation_id=conversation_id, current_session=successor, intention="Continue"
    )
    if owned:
        async with database() as db:
            db.add(
                StepRun(
                    step_run_id=uuid4().hex,
                    task_id=task_id,
                    step_name="other",
                    step_type="run",
                    agent_id="primary",
                    conversation_id=conversation_id,
                    session_id=successor.session_id,
                    intaris_session_id=successor.session_id,
                    attempt_number=1,
                    status="paused",
                )
            )
            await db.commit()
    engine = WorkflowEngine(
        session_factory=database,
        providers=providers,
        agent_loop=SimpleNamespace(),
        step_evaluator=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        session_manager=manager,
        event_bus=EventBus(),
        pause_waiter=PauseWaiter(),
    )
    engine._session_cache = SessionCache(providers.guardrails)
    fence = await _claim(database, task_id, "controller-one")
    token = bind_task_execution_fence(fence)
    try:
        _, selected, _ = await engine._reuse_or_create_step_session(
            TaskModel(
                task_id=task_id,
                title="Release check",
                created_by="user@example.com",
                agent_id="primary",
                attempt_number=1,
            ),
            StepDefinition(name="execute", type="run", prompt="Check the release"),
            AgentDefinition(agent_id="primary", owner_email="user@example.com", name="Primary"),
            require_same_conversation=True,
        )
        if owned:
            assert selected.session_id != successor.session_id
            async with database() as db:
                assert (await db.get(StepRun, run_id)).session_id == session_id
        else:
            assert selected.session_id == successor.session_id
            async with database() as db:
                assert (await db.get(StepRun, run_id)).session_id == successor.session_id
            with pytest.raises(CanonicalHistoryUnavailable):
                await engine._runtime_deferred_instruction_seq(selected, run_id, None)
    finally:
        reset_task_execution_fence(token)


@pytest.mark.asyncio
async def test_resumed_step_settles_calls_dispatched_after_its_session_rotated(database):
    task_id, step_session_id, _, step_run_id, conversation_id = await _seed(database)
    async with database() as db:
        (await db.get(Conversation, conversation_id)).active_session_id = step_session_id
        db.add(
            StepRun(
                step_run_id=step_run_id,
                task_id=task_id,
                step_name="execute",
                step_type="run",
                agent_id="primary",
                conversation_id=conversation_id,
                session_id=step_session_id,
                intaris_session_id=step_session_id,
                attempt_number=1,
                status="paused",
                runtime_info={"step_event_start_seq": 6},
            )
        )
        await db.commit()
        step_session = _to_session_model(await db.get(Session, step_session_id))

    providers = _Providers()
    ledger = _Ledger(None, None)
    ledger.interrupt.clear()
    providers.guardrails.record_events = ledger.record_events
    providers.guardrails.read_events = ledger.read_events
    # Earlier work fills the session; the step admits its instruction at seq 6.
    await ledger.record_events(
        step_session_id,
        [
            *(
                SessionEvent(type="assistant_message", data={"content": f"Earlier {n}"})
                for n in range(5)
            ),
            SessionEvent(
                type="user_message",
                data={"content": "Check the release", "turn_id": step_run_id},
            ),
        ],
    )
    manager = SessionManager(database, providers, _Cache())
    successor = await manager.rotate_session(
        conversation_id=conversation_id,
        current_session=step_session,
        intention="Continue the step",
        tail_events=[
            SessionEvent(
                type="user_message",
                data={"content": "Check the release", "turn_id": step_run_id},
            )
        ],
    )

    # The step dispatched a call in the successor, then the controller stopped.
    fence = await _claim(database, task_id, "controller-one")
    call_id = uuid4().hex
    await fence.record_tool_dispatch(
        session_id=successor.session_id,
        turn_id=step_run_id,
        descriptors=[{"call_id": call_id, "tool_name": "run_checks", "dispatch_state": "sent"}],
    )
    await fence.bind_tool_dispatch(
        call_id,
        "workstation",
        "workstation-instance",
        session_id=successor.session_id,
        turn_id=step_run_id,
        dispatch_state="sent",
    )
    await ledger.record_events(
        successor.session_id,
        [
            SessionEvent(
                type="tool_call",
                data={
                    "call_id": call_id,
                    "name": "run_checks",
                    "arguments": {},
                    "turn_id": step_run_id,
                },
            )
        ],
    )

    engine = WorkflowEngine(
        session_factory=database,
        providers=providers,
        agent_loop=SimpleNamespace(),
        step_evaluator=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        session_manager=manager,
        event_bus=EventBus(),
        pause_waiter=PauseWaiter(),
    )
    token = bind_task_execution_fence(fence)
    try:
        _, resumed, seeded = await engine._reuse_or_create_step_session(
            TaskModel(
                task_id=task_id,
                title="Release check",
                created_by="user@example.com",
                agent_id="primary",
                attempt_number=1,
            ),
            StepDefinition(name="execute", type="run", prompt="Check the release"),
            AgentDefinition(agent_id="primary", owner_email="user@example.com", name="Primary"),
            require_same_conversation=True,
        )
        assert (resumed.session_id, seeded) == (successor.session_id, True)
        async with database() as db:
            run = await db.get(StepRun, step_run_id)
        assert (run.session_id, run.runtime_info["step_event_start_seq"]) == (
            successor.session_id,
            None,
        )
        # Admission and its evidence boundary come from the selected session.
        admission_seq = next(
            event["seq"]
            for event in ledger.events[successor.session_id]
            if event["type"] == "user_message" and event["data"].get("turn_id") == step_run_id
        )
        assert (
            await engine._runtime_deferred_instruction_seq(resumed, step_run_id, None)
            == admission_seq
        )
        _, again, _ = await engine._reuse_or_create_step_session(
            TaskModel(
                task_id=task_id,
                title="Release check",
                created_by="user@example.com",
                agent_id="primary",
                attempt_number=1,
            ),
            StepDefinition(name="execute", type="run", prompt="Check the release"),
            AgentDefinition(agent_id="primary", owner_email="user@example.com", name="Primary"),
            require_same_conversation=True,
        )
        assert again.session_id == successor.session_id

        registry = ToolRegistry()
        registry.register(
            RegisteredTool(
                definition=ToolDefinition(
                    name="run_checks",
                    description="Run checks",
                    parameters={},
                    source=ToolSource(
                        type="intaris_mcp",
                        server_id="fixture",
                        server_name="fixture",
                        raw_tool_name="run_checks",
                    ),
                )
            )
        )
        loop = AgentLoop(
            providers=providers,
            session_manager=manager,
            session_cache=_NoopSessionCache(),
            context_assembler=SimpleNamespace(),
            compaction_strategy=None,
            tool_router=SimpleNamespace(artifact_store=None),
            remember_queue=None,
            event_bus=EventBus(),
            session_lock=SessionLock(),
            pause_waiter=None,
            session_factory=database,
        )
        loop._reconcile_accepted_tool_call = AsyncMock(
            return_value=("terminal", ToolResult(output="tests passed"), "receipt")
        )
        ctx = _parallel_group_ctx()
        async with database() as db:
            ctx.conversation = _to_conversation_model(await db.get(Conversation, conversation_id))
        ctx.session = resumed
        ctx.turn_id, ctx.step_run_id, ctx.task_id = step_run_id, step_run_id, task_id
        ctx.execution_fence, ctx.cancel_event, ctx.tool_registry = fence, asyncio.Event(), registry

        await recover_task_tools(loop, ctx, await fence.recovery_batches())
    finally:
        reset_task_execution_fence(token)

    assert await fence.recovery_batches() == {}
    results = [
        event["data"]
        for event in ledger.events[successor.session_id]
        if event["type"] == "tool_result"
    ]
    assert len(results) == 1 and "tests passed" in results[0]["output"]
