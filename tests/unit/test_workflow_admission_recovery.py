"""Workflow runtime deferral must not fabricate instruction admission."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from cognis.core.agent_loop import AgentLoop, PauseWaiter, SessionLock
from cognis.core.canonical_history import CanonicalHistoryUnavailable
from cognis.core.context import ContextAssembler
from cognis.core.events import EventBus
from cognis.core.immutable_prefix import (
    ImmutablePrefixEntry,
    build_context_snapshot_event,
    build_prefix_message_events,
)
from cognis.core.runtime import ResolvedStepRuntime, TransientExecutorUnavailable
from cognis.core.session import SessionManager
from cognis.core.session_cache import SessionCache
from cognis.core.task_execution import (
    TaskExecutionFence,
    TaskExecutionStore,
    bind_task_execution_fence,
    reset_task_execution_fence,
)
from cognis.core.task_queue import _row_to_task_model
from cognis.core.workflow_engine import WorkflowEngine
from cognis.models.agent import AgentDefinition
from cognis.models.session import (
    ConversationModel,
    EventAppendResult,
    EventReadResult,
    SessionEvent,
    SessionModel,
)
from cognis.models.task import TaskStatus
from cognis.models.tool import NativeToolDefinition, ToolResult, ToolSource
from cognis.models.workflow import StepDefinition, Workflow
from cognis.providers.guardrails.errors import IntarisHTTPError
from cognis.store.database import create_engine, create_session_factory
from cognis.store.queries import (
    create_conversation,
    create_session,
    create_step_run,
    get_latest_step_run_for_task_step,
    get_task,
    update_session_status,
    update_step_run,
    update_task_status,
)
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_loop import (
    _NoopEventBus,
    _NoopGuardrails,
    _NoopRememberQueue,
    _NoopSessionManager,
)
from tests.unit.test_context_assembler import _LLM, _Memory, _SessionManager
from tests.unit.test_workflow_deterministic_execution import _engine_runtime


class _EventStore(_NoopGuardrails):
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.appends: dict[str, EventAppendResult] = {}
        self.last_seq = 0

    async def get_session(self, session_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            intention="Complete the task", title=None, status="active", updated_at=None
        )

    async def read_events(self, *, after_seq: int = 0, **kwargs: Any) -> EventReadResult:
        return EventReadResult(
            events=deepcopy([event for event in self.events if event["seq"] > after_seq]),
            last_seq=self.last_seq,
            has_more=False,
        )

    async def record_events(
        self,
        session_id: str,
        events: list[SessionEvent],
        *,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> EventAppendResult:
        if idempotency_key is not None and idempotency_key in self.appends:
            return self.appends[idempotency_key]
        first_seq = self.last_seq + 1
        for event in events:
            self.last_seq += 1
            self.events.append(
                {"seq": self.last_seq, "type": event.type, "data": deepcopy(event.data)}
            )
        result = EventAppendResult(
            ok=True, count=len(events), first_seq=first_seq, last_seq=self.last_seq
        )
        if idempotency_key is not None:
            self.appends[idempotency_key] = result
        return result


class _CompletingLLM(_LLM):
    async def stream_generate(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        assert any("Deterministic task" in str(message.get("content")) for message in messages)
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "complete-step",
                                "function": {
                                    "name": "step_complete",
                                    "arguments": '{"summary":"Completed after reconnect"}',
                                },
                            }
                        ]
                    }
                }
            ]
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_cache", [False, True])
@pytest.mark.parametrize(
    "admission",
    ["unstarted", "unbounded", "admitted", "corrupt", "corrupt_tail", "foreign_skill_state"],
)
async def test_runtime_deferral_preserves_canonical_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cold_cache: bool, admission: str
) -> None:
    db_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/admission.db")
    factory = create_session_factory(db_engine)
    guardrails = _EventStore()
    llm = _CompletingLLM()
    providers = SimpleNamespace(llm=llm, guardrails=guardrails)
    cache = SessionCache(guardrails)
    manager = _NoopSessionManager(session_factory=factory)
    assembler = ContextAssembler(
        memory=_Memory(),
        guardrails=guardrails,
        llm=llm,
        session_cache=cache,
        session_manager=_SessionManager(),
    )
    loop = AgentLoop(
        providers=providers,
        session_manager=manager,
        session_cache=cache,
        context_assembler=assembler,
        compaction_strategy=SimpleNamespace(),
        tool_router=SimpleNamespace(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        session_factory=factory,
    )
    _, _, engine, task, _ = await _engine_runtime(
        tmp_path, agent_loop=loop, database_engine=db_engine
    )
    engine._providers = providers
    engine._session_cache = cache
    conversation = ConversationModel(
        conversation_id=uuid4().hex,
        user_email=task.created_by,
        agent_id=task.agent_id,
        context={"type": "web"},
    )
    session = SessionModel(
        session_id=uuid4().hex,
        intaris_session_id=uuid4().hex,
        conversation_id=conversation.conversation_id,
        user_email=task.created_by,
        agent_id=task.agent_id,
    )
    identity = ImmutablePrefixEntry(role="system", source="identity", content="Task agent.")
    await guardrails.record_events(
        session.intaris_session_id, build_prefix_message_events([identity])
    )
    identity.seq = guardrails.last_seq
    await guardrails.record_events(
        session.intaris_session_id,
        [build_context_snapshot_event([identity], snapshot_source="bootstrap")],
    )
    async with factory() as db:
        await create_conversation(
            db,
            task.created_by,
            task.agent_id,
            "web",
            conversation_id=conversation.conversation_id,
        )
        await create_session(
            db,
            conversation.conversation_id,
            task.created_by,
            task.agent_id,
            session_id=session.session_id,
            intaris_session_id=session.intaris_session_id,
        )
        await db.commit()
    monkeypatch.setattr(
        engine, "_create_step_session", AsyncMock(return_value=(conversation, session))
    )
    agent = AgentDefinition(agent_id=task.agent_id, owner_email=task.created_by, name="Agent")
    monkeypatch.setattr(engine, "_resolve_step_agents", AsyncMock(return_value=(agent, agent)))
    monkeypatch.setattr(
        engine,
        "_resolve_step_runtime",
        AsyncMock(
            side_effect=[
                TransientExecutorUnavailable("Executor unavailable", retry_after_seconds=1),
                ResolvedStepRuntime(
                    tool_registry=ToolRegistry(),
                    executor_connection=SimpleNamespace(),
                    cleanup=AsyncMock(),
                    executor_environment=None,
                    runtime_info={"runtime_source": "test"},
                ),
            ]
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
    workflow = Workflow(
        workflow_id="admission-recovery",
        name="Admission recovery",
        defaults={"evaluate": False},
        steps=[step],
    )
    store = TaskExecutionStore(
        factory, owner_id=uuid4().hex, max_active_global=1, max_active_per_agent=1
    )
    claim = await store.claim_existing(task.task_id, statuses={"running"})
    assert claim is not None
    fence = TaskExecutionFence(store, claim, asyncio.Event())
    token = bind_task_execution_fence(fence)
    try:
        result = await engine.execute_workflow(task, workflow)
        assert result.status == TaskStatus.READY
        async with factory() as db:
            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            step_run_id = run.step_run_id
            assert run.session_id == session.session_id
            if admission == "unbounded":
                # Without a boundary, unadmitted history cannot be told from lost work.
                await update_step_run(
                    db,
                    step_run_id,
                    runtime_info={
                        key: value
                        for key, value in run.runtime_info.items()
                        if key != "step_event_start_seq"
                    },
                )
            await update_task_status(db, task.task_id, "running")
            await db.commit()
        if admission == "foreign_skill_state":
            # Another turn's activity after the boundary is not this step's bootstrap.
            await guardrails.record_events(
                session.intaris_session_id,
                [
                    SessionEvent(
                        type="lifecycle",
                        data={"event": "loaded_skill_snapshot", "turn_id": "turn_other"},
                    )
                ],
            )
        elif admission not in {"unstarted", "unbounded"}:
            events = [
                SessionEvent(
                    type="user_message",
                    data={"turn_id": step_run_id, "content": task.title},
                ),
            ]
            if admission != "corrupt_tail":
                events.append(
                    SessionEvent(
                        type="assistant_message",
                        data={"turn_id": step_run_id, "content": "Work started."},
                    )
                )
            await guardrails.record_events(session.intaris_session_id, events)
        await cache.refresh(session)
        if admission.startswith("corrupt"):
            guardrails.events = [
                event for event in guardrails.events if event["type"] != "user_message"
            ]
        if cold_cache:
            await cache.evict(session.session_id)
        task.status = TaskStatus.RUNNING
        if admission.startswith("corrupt") or admission in {"unbounded", "foreign_skill_state"}:
            with pytest.raises(CanonicalHistoryUnavailable):
                await engine._execute_run_step(task, step, task.workflow_state, workflow)
            assert not any(event["type"] == "user_message" for event in guardrails.events)
        else:
            result = await engine.execute_workflow(task, workflow)
            assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
            assert result.workflow_state.step_outputs["execute"]["summary"] == (
                "Completed after reconnect"
            )
            instructions = [event for event in guardrails.events if event["type"] == "user_message"]
            assert len(instructions) == 1
            assert instructions[0]["data"]["turn_id"] == step_run_id
            async with factory() as db:
                run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
                assert run.step_run_id == step_run_id
                assert run.session_id == session.session_id
    finally:
        reset_task_execution_fence(token)
        await fence.close()
        await db_engine.dispose()


class _SessionEventStore(_NoopGuardrails):
    """Intaris stand-in with one event stream per session."""

    def __init__(self) -> None:
        self.streams: dict[str, list[dict[str, Any]]] = {}
        self.appends: dict[str, EventAppendResult] = {}

    async def get_session(self, session_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            intention="Complete the task", title=None, status="active", updated_at=None
        )

    async def read_events(
        self, *, session_id: str, after_seq: int = 0, **kwargs: Any
    ) -> EventReadResult:
        stream = self.streams.get(session_id, [])
        return EventReadResult(
            events=deepcopy([event for event in stream if event["seq"] > after_seq]),
            last_seq=stream[-1]["seq"] if stream else 0,
            has_more=False,
        )

    async def record_events(
        self,
        session_id: str,
        events: list[SessionEvent],
        *,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> EventAppendResult:
        if idempotency_key is not None and idempotency_key in self.appends:
            return self.appends[idempotency_key]
        stream = self.streams.setdefault(session_id, [])
        first_seq = len(stream) + 1
        for event in events:
            stream.append(
                {"seq": len(stream) + 1, "type": event.type, "data": deepcopy(event.data)}
            )
        result = EventAppendResult(
            ok=True, count=len(events), first_seq=first_seq, last_seq=len(stream)
        )
        if idempotency_key is not None:
            self.appends[idempotency_key] = result
        return result


@pytest.mark.asyncio
async def test_retry_after_failure_before_any_model_turn_admits_step_instruction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/retry.db")
    factory = create_session_factory(db_engine)
    guardrails = _SessionEventStore()
    llm = _CompletingLLM()
    providers = SimpleNamespace(llm=llm, guardrails=guardrails)
    cache = SessionCache(guardrails)
    loop = AgentLoop(
        providers=providers,
        session_manager=_NoopSessionManager(session_factory=factory),
        session_cache=cache,
        context_assembler=ContextAssembler(
            memory=_Memory(),
            guardrails=guardrails,
            llm=llm,
            session_cache=cache,
            session_manager=_SessionManager(),
        ),
        compaction_strategy=SimpleNamespace(),
        tool_router=SimpleNamespace(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        session_factory=factory,
    )
    _, _, engine, task, _ = await _engine_runtime(
        tmp_path, agent_loop=loop, database_engine=db_engine
    )
    engine._providers = providers
    engine._session_cache = cache
    conversation = ConversationModel(
        conversation_id=uuid4().hex,
        user_email=task.created_by,
        agent_id=task.agent_id,
        context={"type": "web"},
    )
    first_session, resumed_session = (
        SessionModel(
            session_id=uuid4().hex,
            intaris_session_id=uuid4().hex,
            conversation_id=conversation.conversation_id,
            user_email=task.created_by,
            agent_id=task.agent_id,
        )
        for _ in range(2)
    )
    # The first attempt bootstrapped its prefix, then failed before any model turn.
    identity = ImmutablePrefixEntry(role="system", source="identity", content="Task agent.")
    await guardrails.record_events(
        first_session.intaris_session_id, build_prefix_message_events([identity])
    )
    identity.seq = 1
    await guardrails.record_events(
        first_session.intaris_session_id,
        [build_context_snapshot_event([identity], snapshot_source="bootstrap")],
    )
    async with factory() as db:
        await create_conversation(
            db, task.created_by, task.agent_id, "web", conversation_id=conversation.conversation_id
        )
        for session in (first_session, resumed_session):
            await create_session(
                db,
                conversation.conversation_id,
                task.created_by,
                task.agent_id,
                session_id=session.session_id,
                intaris_session_id=session.intaris_session_id,
            )
        await db.commit()
    monkeypatch.setattr(
        engine, "_create_step_session", AsyncMock(return_value=(conversation, first_session))
    )
    engine._session_manager.create_root_session = AsyncMock(return_value=resumed_session)
    agent = AgentDefinition(agent_id=task.agent_id, owner_email=task.created_by, name="Agent")
    monkeypatch.setattr(engine, "_resolve_step_agents", AsyncMock(return_value=(agent, agent)))
    monkeypatch.setattr(
        engine,
        "_resolve_step_runtime",
        AsyncMock(
            side_effect=[
                RuntimeError("Executor went offline"),
                ResolvedStepRuntime(
                    tool_registry=ToolRegistry(),
                    executor_connection=SimpleNamespace(),
                    cleanup=AsyncMock(),
                    executor_environment=None,
                    runtime_info={"runtime_source": "test"},
                ),
            ]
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
    workflow = Workflow(
        workflow_id="retry-admission",
        name="Retry admission",
        defaults={"evaluate": False},
        steps=[step],
    )
    store = TaskExecutionStore(
        factory, owner_id=uuid4().hex, max_active_global=1, max_active_per_agent=1
    )
    claim = await store.claim_existing(task.task_id, statuses={"running"})
    assert claim is not None
    fence = TaskExecutionFence(store, claim, asyncio.Event())
    token = bind_task_execution_fence(fence)
    try:
        result = await engine.execute_workflow(task, workflow)
        assert result.status == TaskStatus.FAILED
        async with factory() as db:
            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            step_run_id = run.step_run_id
            assert run.session_id == first_session.session_id
            # The failed step's session is closed, so a retry resumes from a copy.
            await update_session_status(db, first_session.session_id, "completed")
            await update_task_status(db, task.task_id, "running")
            await db.commit()

        # What TaskQueue.retry_failed_task does to the workflow state.
        state = result.workflow_state
        state.loop_iterations = {}
        state.resume_failed_step = True
        state.status = "running"
        state.current_step_status = None
        task.workflow_state = state
        task.status = TaskStatus.RUNNING
        result = await engine.execute_workflow(task, workflow)

        assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
        resumed_stream = guardrails.streams[resumed_session.intaris_session_id]
        assert any(
            event["type"] == "context_snapshot"
            and event["data"]["extras"].get("source_label") == "execute:resume"
            for event in resumed_stream
        )
        instructions = [event for event in resumed_stream if event["type"] == "user_message"]
        assert [event["data"]["turn_id"] for event in instructions] == [step_run_id]
        assert "Deterministic task" in instructions[0]["data"]["content"]
        async with factory() as db:
            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            assert run.step_run_id == step_run_id
            assert run.session_id == resumed_session.session_id
    finally:
        reset_task_execution_fence(token)
        await fence.close()
        await db_engine.dispose()


class _ReconnectingLLM(_LLM):
    """Reads through the executor first, then completes after the executor returns."""

    def __init__(self) -> None:
        self.requests = 0

    async def stream_generate(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        self.requests += 1
        call_id, name, arguments = (
            ("read-release", "read", '{"path":"/srv/release.md"}')
            if self.requests == 1
            else ("complete-step", "step_complete", '{"summary":"Completed after reconnect"}')
        )
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {"name": name, "arguments": arguments},
                            }
                        ]
                    }
                }
            ]
        }


def _replica_loop(factory: Any, providers: Any, cache: SessionCache) -> AgentLoop:
    return AgentLoop(
        providers=providers,
        session_manager=_NoopSessionManager(session_factory=factory),
        session_cache=cache,
        context_assembler=ContextAssembler(
            memory=_Memory(),
            guardrails=providers.guardrails,
            llm=providers.llm,
            session_cache=cache,
            session_manager=_SessionManager(),
        ),
        compaction_strategy=SimpleNamespace(),
        tool_router=SimpleNamespace(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        session_factory=factory,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary_row", ["current", "previous_release"])
async def test_mid_turn_executor_deferral_resumes_on_another_replica(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary_row: str
) -> None:
    """An admitted step suspended mid-turn continues on a replica with a cold cache."""

    db_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/replicas.db")
    factory = create_session_factory(db_engine)
    guardrails = _SessionEventStore()
    providers = SimpleNamespace(llm=_ReconnectingLLM(), guardrails=guardrails)
    first_cache = SessionCache(guardrails)
    first_loop = _replica_loop(factory, providers, first_cache)
    _, _, first_engine, task, _ = await _engine_runtime(
        tmp_path, agent_loop=first_loop, database_engine=db_engine
    )
    first_engine._providers = providers
    first_engine._session_cache = first_cache
    second_cache = SessionCache(guardrails)
    second_loop = _replica_loop(factory, providers, second_cache)
    second_engine = WorkflowEngine(
        session_factory=factory,
        providers=providers,
        agent_loop=second_loop,
        step_evaluator=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        session_manager=SimpleNamespace(
            mark_completed=AsyncMock(), refresh_intaris_session_policy=AsyncMock()
        ),
        event_bus=EventBus(),
        pause_waiter=SimpleNamespace(),
    )
    second_engine._session_cache = second_cache
    conversation = ConversationModel(
        conversation_id=uuid4().hex,
        user_email=task.created_by,
        agent_id=task.agent_id,
        context={"type": "web"},
    )
    session = SessionModel(
        session_id=uuid4().hex,
        intaris_session_id=uuid4().hex,
        conversation_id=conversation.conversation_id,
        user_email=task.created_by,
        agent_id=task.agent_id,
    )
    identity = ImmutablePrefixEntry(role="system", source="identity", content="Task agent.")
    await guardrails.record_events(
        session.intaris_session_id, build_prefix_message_events([identity])
    )
    identity.seq = 1
    await guardrails.record_events(
        session.intaris_session_id,
        [build_context_snapshot_event([identity], snapshot_source="bootstrap")],
    )
    async with factory() as db:
        await create_conversation(
            db, task.created_by, task.agent_id, "web", conversation_id=conversation.conversation_id
        )
        await create_session(
            db,
            conversation.conversation_id,
            task.created_by,
            task.agent_id,
            session_id=session.session_id,
            intaris_session_id=session.intaris_session_id,
        )
        await db.commit()
    # The replica that created the step session has observed its bootstrap.
    await first_cache.refresh(session)
    registry = ToolRegistry()
    registry.register(
        RegisteredTool(
            definition=NativeToolDefinition(
                name="read",
                description="Read a file",
                parameters={"type": "object"},
                source=ToolSource(type="executor"),
                read_only=True,
            )
        )
    )
    agent = AgentDefinition(agent_id=task.agent_id, owner_email=task.created_by, name="Agent")

    def runtime() -> ResolvedStepRuntime:
        return ResolvedStepRuntime(
            tool_registry=registry,
            executor_connection=SimpleNamespace(),
            cleanup=AsyncMock(),
            executor_environment=None,
            runtime_info={"runtime_source": "test"},
        )

    runtimes = {
        first_engine: [runtime()],
        # The executor is still reconnecting when the other replica first retries.
        second_engine: [
            TransientExecutorUnavailable("Executor unavailable", retry_after_seconds=1),
            runtime(),
        ],
    }
    for engine, side_effect in runtimes.items():
        monkeypatch.setattr(
            engine, "_create_step_session", AsyncMock(return_value=(conversation, session))
        )
        monkeypatch.setattr(engine, "_resolve_step_agents", AsyncMock(return_value=(agent, agent)))
        monkeypatch.setattr(engine, "_resolve_step_runtime", AsyncMock(side_effect=side_effect))
    first_loop.execute_controller_tool = AsyncMock(
        side_effect=TransientExecutorUnavailable(
            "Task is waiting for its assigned executor.",
            executor_id="executor-a",
            retry_after_seconds=1,
        )
    )
    second_loop.execute_controller_tool = AsyncMock(return_value=ToolResult(output="Notes"))
    step = StepDefinition(
        name="execute",
        type="run",
        prompt="Complete the task.",
        require_deliverable=False,
        input={"type": "null"},
        completion={"evaluate": False, "max_attempts": 1, "on_exhausted": "fail"},
    )
    workflow = Workflow(
        workflow_id="replica-recovery",
        name="Replica recovery",
        defaults={"evaluate": False},
        steps=[step],
    )

    async def run_on(engine: WorkflowEngine) -> Any:
        """Claim the task as a separate controller owner and run it once."""
        store = TaskExecutionStore(
            factory, owner_id=uuid4().hex, max_active_global=1, max_active_per_agent=1
        )
        claim = await store.claim_existing(task.task_id, statuses={"running"})
        assert claim is not None
        fence = TaskExecutionFence(store, claim, asyncio.Event())
        token = bind_task_execution_fence(fence)
        task.status = TaskStatus.RUNNING
        try:
            return await engine.execute_workflow(task, workflow)
        finally:
            reset_task_execution_fence(token)
            await fence.close()

    async def requeue() -> Any:
        """Make the deferred task runnable again; return the step's event boundary."""
        async with factory() as db:
            await update_task_status(db, task.task_id, "running")
            await db.commit()
            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            return run.runtime_info.get("step_event_start_seq")

    try:
        assert (await run_on(first_engine)).status == TaskStatus.READY
        stream = guardrails.streams[session.intaris_session_id]
        async with factory() as db:
            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            step_run_id = run.step_run_id
            assert run.status == "running"
            assert run.session_id == session.session_id
            # Work after the two bootstrap events belongs to this step.
            assert run.runtime_info["step_event_start_seq"] == 3
            if boundary_row == "previous_release":
                # Rows suspended by the previous release lost their boundary mid-turn.
                await update_step_run(
                    db,
                    step_run_id,
                    runtime_info={
                        key: value
                        for key, value in run.runtime_info.items()
                        if key != "step_event_start_seq"
                    },
                )
                await db.commit()
        # The instruction was admitted and work started before the executor dropped.
        instructions = [event for event in stream if event["type"] == "user_message"]
        assert [event["data"]["turn_id"] for event in instructions] == [step_run_id]
        assert instructions[0]["seq"] >= 3
        assert any(event["type"] == "tool_call" for event in stream)
        expected_boundary = 3 if boundary_row == "current" else instructions[0]["seq"]

        await requeue()
        assert (await run_on(second_engine)).status == TaskStatus.READY
        # A lost boundary is never replaced by the retrying replica's cache estimate.
        assert await requeue() == (3 if boundary_row == "current" else None)
        result = await run_on(second_engine)

        assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
        assert result.workflow_state.step_outputs["execute"]["summary"] == (
            "Completed after reconnect"
        )
        assert [
            event["data"]["turn_id"] for event in stream if event["type"] == "user_message"
        ] == [step_run_id]
        async with factory() as db:
            run = await get_latest_step_run_for_task_step(db, task.task_id, step.name)
            assert run.runtime_info["step_event_start_seq"] == expected_boundary
    finally:
        await db_engine.dispose()


def _intaris_error(status: int, operation: str) -> IntarisHTTPError:
    request = httpx.Request("POST", "http://intaris.test/api/v1")
    return IntarisHTTPError(
        httpx.HTTPStatusError(
            "Intaris error", request=request, response=httpx.Response(status, request=request)
        ),
        operation=operation,
    )


class _IntarisOutage(_SessionEventStore):
    """Intaris stand-in that fails one write while the second step starts."""

    def __init__(self, failing: str | None) -> None:
        super().__init__()
        self.failing = failing
        self.creates = 0
        self.instructions = 0
        self.probe_armed = False

    async def read_events(self, *, session_id: str, **kwargs: Any) -> EventReadResult:
        # The authoritative probe of a reused session before the step's run exists.
        if self.probe_armed and kwargs.get("allow_missing_stream") is False:
            self.probe_armed = False
            raise _intaris_error(503, "read_events")
        return await super().read_events(session_id=session_id, **kwargs)

    async def create_session(self, *, session_id: str, **kwargs: Any) -> None:
        self.creates += 1
        if self.failing == "create_session" and self.creates == 2:
            raise _intaris_error(503, "create_session")
        # Intaris records the session's creation as its first event.
        await self.record_events(
            session_id,
            [SessionEvent(type="lifecycle", data={"event": "session_created", "status": "active"})],
        )

    async def record_events(
        self, session_id: str, events: list[SessionEvent], **kwargs: Any
    ) -> EventAppendResult:
        if any(event.type == "user_message" for event in events):
            self.instructions += 1
            if self.failing == "instruction" and self.instructions == 2:
                raise _intaris_error(422, "record_events")
        return await super().record_events(session_id, events, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "null_input",
        "full_input",
        "reuse_input",
        "cancelled_run",
        "rejected_instruction",
        "executor_deferral",
        "routed_back",
        "routed_deferral",
    ],
)
async def test_step_interrupted_before_admission_starts_normally_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A step stopped before its instruction was admitted has nothing to continue."""

    db_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/outage.db")
    factory = create_session_factory(db_engine)
    # The first step runs; Intaris or the executor fails while the second starts.
    guardrails = _IntarisOutage(
        {
            "rejected_instruction": "instruction",
            "reuse_input": None,
            "executor_deferral": None,
            "routed_back": None,
            "routed_deferral": None,
        }.get(case, "create_session")
    )
    llm = _CompletingLLM()
    providers = SimpleNamespace(llm=llm, guardrails=guardrails)
    first_cache = SessionCache(guardrails)
    first_loop = _replica_loop(factory, providers, first_cache)
    _, _, first_engine, task, _ = await _engine_runtime(
        tmp_path, agent_loop=first_loop, database_engine=db_engine
    )
    first_engine._providers = providers
    first_engine._session_cache = first_cache
    second_cache = SessionCache(guardrails)
    second_engine = WorkflowEngine(
        session_factory=factory,
        providers=providers,
        agent_loop=_replica_loop(factory, providers, second_cache),
        step_evaluator=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        session_manager=SimpleNamespace(
            mark_completed=AsyncMock(), refresh_intaris_session_policy=AsyncMock()
        ),
        event_bus=EventBus(),
        pause_waiter=SimpleNamespace(),
    )
    second_engine._session_cache = second_cache
    # Each turn queues the state of its auto-loaded skill before the instruction.
    skill = {
        "skill_id": "skill_release",
        "name": "Release",
        "description": "Release procedure",
        "auto_load_instructions": True,
        "version_id": "sv_release",
        "version_number": 1,
        "content_hash": "release-hash",
        "contract_version": None,
    }
    agent = AgentDefinition(
        agent_id=task.agent_id,
        owner_email=task.created_by,
        name="Agent",
        skills={"_runtime_skill_summaries": [skill]},
    )
    deferred = False

    async def resolve_runtime(*args: Any, **kwargs: Any) -> ResolvedStepRuntime:
        nonlocal deferred
        # The executor drops after the step's run exists, before its instruction.
        if case.endswith("_deferral") and resolutions_by_step[-1] == "assess" and not deferred:
            deferred = True
            raise TransientExecutorUnavailable("Executor unavailable", retry_after_seconds=1)
        return ResolvedStepRuntime(
            tool_registry=ToolRegistry(),
            executor_connection=SimpleNamespace(),
            cleanup=AsyncMock(),
            executor_environment=None,
            runtime_info={"runtime_source": "test"},
        )

    async def resolve_agents(
        task: Any, step_def: StepDefinition
    ) -> tuple[AgentDefinition, AgentDefinition]:
        first_assess = step_def.name == "assess" and "assess" not in resolutions_by_step
        if case == "reuse_input" and first_assess:
            guardrails.probe_armed = True
        resolutions_by_step.append(step_def.name)
        return agent, agent

    resolutions_by_step: list[str] = []
    for engine, cache in ((first_engine, first_cache), (second_engine, second_cache)):
        engine._session_manager.create_conversation_with_root_session = SessionManager(
            factory, providers, cache
        ).create_conversation_with_root_session
        monkeypatch.setattr(engine, "_resolve_step_agents", resolve_agents)
        monkeypatch.setattr(engine, "_resolve_step_runtime", resolve_runtime)
    completion = {"evaluate": False, "max_attempts": 2, "on_exhausted": "fail"}
    collect = StepDefinition(
        name="collect",
        type="run",
        prompt="Collect the data.",
        require_deliverable=False,
        input={"type": "null"},
        completion=completion,
    )
    assess = StepDefinition(
        name="assess",
        type="run",
        prompt="Assess the data.",
        require_deliverable=False,
        input={
            "full_input": {"type": "full", "source": "collect"},
            "reuse_input": {"type": "last", "source": "collect", "reuse_session_from": "collect"},
        }.get(case, {"type": "null"}),
        completion=completion,
    )
    workflow = Workflow(
        workflow_id="intaris-outage",
        name="Intaris outage",
        defaults={"evaluate": False},
        steps=[collect, assess],
    )

    async def run_on(engine: WorkflowEngine, task: Any) -> Any:
        """Claim the task as a separate controller owner and run it once."""
        store = TaskExecutionStore(
            factory, owner_id=uuid4().hex, max_active_global=1, max_active_per_agent=1
        )
        claim = await store.claim_existing(task.task_id, statuses={"running"})
        assert claim is not None
        fence = TaskExecutionFence(store, claim, asyncio.Event())
        token = bind_task_execution_fence(fence)
        try:
            return await engine.execute_workflow(task, workflow)
        finally:
            reset_task_execution_fence(token)
            await fence.close()

    routed = case.startswith("routed_")
    try:
        if routed:
            # A forward route skipped the step and a backward route then targeted
            # it: it has a retry counter but has never run.
            task.workflow_state.loop_iterations["attempts:assess"] = 2
            task.workflow_state.last_retry_reason = "routed_revision"
            task.workflow_state.current_step_index = 1
        first = await run_on(first_engine, task)
        async with factory() as db:
            row = await get_task(db, task.task_id)
            started = await get_latest_step_run_for_task_step(db, task.task_id, "assess")
            if case == "routed_back":
                assert first.status == TaskStatus.COMPLETED, first.workflow_state.step_outputs
            elif case.endswith("_deferral"):
                assert first.status == TaskStatus.READY
                assert started.status == "running"
            else:
                assert first.status == TaskStatus.PAUSED
                assert row.result_data["recovery_blocked"]["error_type"] == "IntarisHTTPError"
                assert first.workflow_state.resume_failed_step
                assert (started is None) is (case != "rejected_instruction")
            if case == "cancelled_run":
                # A run that session reuse filters out still means the step started.
                await create_step_run(
                    db,
                    task_id=task.task_id,
                    step_name="assess",
                    step_type="run",
                    agent_id=task.agent_id,
                    status="cancelled",
                )
            if case != "routed_back":
                # What TaskQueue does before another replica runs the task again.
                await update_task_status(db, task.task_id, "running")
                await db.commit()
                resumed = _row_to_task_model(await get_task(db, task.task_id))

        result = first if case == "routed_back" else await run_on(second_engine, resumed)

        if case == "cancelled_run":
            assert result.status == TaskStatus.FAILED
            assert guardrails.creates == 2
            return
        assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
        async with factory() as db:
            run = await get_latest_step_run_for_task_step(db, task.task_id, "assess")
            source = await get_latest_step_run_for_task_step(db, task.task_id, "collect")
        assert run.attempt == (2 if routed else 1)
        if started is not None and case != "routed_back":
            # A run that existed before the interruption continues in place.
            assert (run.step_run_id, run.session_id) == (started.step_run_id, started.session_id)
        if case == "reuse_input":
            # The resumed step continues the source step's own session.
            assert (run.conversation_id, run.session_id) == (
                source.conversation_id,
                source.session_id,
            )
        stream = guardrails.streams[run.intaris_session_id]
        instructions = [
            event
            for event in stream
            if event["type"] == "user_message" and event["data"]["turn_id"] == run.step_run_id
        ]
        assert len(instructions) == 1
        assert (stream[0]["type"], stream[0]["data"]["event"]) == ("lifecycle", "session_created")
        if case == "rejected_instruction":
            # The rejected turn flushed its skill state without an instruction.
            assert any(
                event["type"] == "lifecycle"
                and event["data"]["event"] == "loaded_skill_snapshot"
                and event["data"]["turn_id"] == run.step_run_id
                and event["seq"] < instructions[0]["seq"]
                for event in stream
            )
        if case == "full_input":
            assert any(
                event["type"] == "context_snapshot"
                and event["data"].get("extras", {}).get("source_step") == "collect"
                for event in stream
            )
    finally:
        await db_engine.dispose()
