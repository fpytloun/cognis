"""A task step reads its owner's conversation through the real tool dispatch path."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from cognis.core.runtime import ResolvedStepRuntime
from cognis.core.task_execution import (
    TaskExecutionFence,
    TaskExecutionStore,
    bind_task_execution_fence,
    reset_task_execution_fence,
)
from cognis.core.tool_router import ToolRouter
from cognis.models.session import (
    ConversationModel,
    EventAppendResult,
    EventReadResult,
    SessionEvent,
    SessionModel,
)
from cognis.models.task import TaskStatus
from cognis.models.tool import ExecutorConfig
from cognis.models.workflow import StepDefinition, Workflow
from cognis.providers.executor.in_process import InProcessExecutorProvider
from cognis.store.database import create_engine, create_session_factory
from cognis.store.queries import create_agent, create_conversation, create_session, create_user
from cognis.tools.builtin.conversations import READ_CONVERSATION_MESSAGES_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_loop import _NoopGuardrails, _step_complete_test_loop, _test_model_info
from tests.unit.test_workflow_deterministic_execution import _engine_runtime, _mock_tool_runtime

OWNER = "user@example.com"
STRANGER = "stranger@example.com"
OWN_CONVERSATION = "conv_" + "a" * 32
FOREIGN_CONVERSATION = "conv_" + "b" * 32


class _ApprovingGuardrails:
    async def evaluate(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            decision="approve",
            reasoning="test",
            risk="low",
            path="test",
            latency_ms=0,
            call_id="evaluation",
        )


class _EventLog(_NoopGuardrails):
    """In-memory Intaris event log: the step's own events and the read conversations."""

    def __init__(self) -> None:
        self.sessions: dict[str, list[dict[str, Any]]] = {}
        self.keys: dict[str, tuple[int, int]] = {}

    async def record_events(
        self,
        session_id: str,
        events: list[SessionEvent],
        idempotency_key: str | None = None,
        **_: object,
    ) -> EventAppendResult:
        if idempotency_key in self.keys:
            first, last = self.keys[idempotency_key]
            return EventAppendResult(
                ok=True, count=last - first + 1, first_seq=first, last_seq=last
            )
        log = self.sessions.setdefault(session_id, [])
        first = len(log) + 1
        for event in events:
            log.append({"seq": len(log) + 1, "type": event.type, "data": dict(event.data)})
        if idempotency_key is not None:
            self.keys[idempotency_key] = (first, len(log))
        return EventAppendResult(ok=True, count=len(events), first_seq=first, last_seq=len(log))

    async def read_events(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 0,
        types: list[str] | None = None,
        last_n: int | None = None,
        before_seq: int | None = None,
        seqs: list[int] | None = None,
        **_: object,
    ) -> EventReadResult:
        events = list(self.sessions.get(session_id, []))
        if types:
            events = [event for event in events if event["type"] in types]
        if seqs:
            events = [event for event in events if event["seq"] in seqs]
        elif last_n is not None:
            events = events[-last_n:]
        elif before_seq is not None:
            events = [event for event in events if event["seq"] < before_seq][-limit:]
        else:
            events = [event for event in events if event["seq"] > after_seq]
            events = events[:limit] if limit else events
        return EventReadResult(
            events=events, last_seq=len(self.sessions.get(session_id, [])), has_more=False
        )


class _ScriptedLLM:
    """Issues one tool call per model request, in order."""

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        self.script = calls
        self.requests: list[list[dict[str, Any]]] = []

    def count_tokens(self, text: str, model: str | None = None) -> int:
        del model
        return len(text)

    async def get_model_info(self, model: str | None) -> SimpleNamespace:
        del model
        return _test_model_info()

    async def stream_generate(self, messages: list[dict[str, Any]], **_: object):
        self.requests.append([dict(message) for message in messages])
        name, arguments = self.script[min(len(self.requests), len(self.script)) - 1]
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{len(self.requests)}",
                                "function": {"name": name, "arguments": json.dumps(arguments)},
                            }
                        ]
                    }
                }
            ]
        }


def _tool_output(request: list[dict[str, Any]], call_id: str) -> str:
    return next(
        str(message["content"])
        for message in request
        if message.get("role") == "tool" and message.get("tool_call_id") == call_id
    )


async def _seed_conversation(
    factory: Any, *, owner: str, agent_id: str, conversation_id: str, intaris_session_id: str
) -> None:
    async with factory() as db:
        await create_conversation(db, owner, agent_id, "web", conversation_id=conversation_id)
        await create_session(
            db,
            conversation_id,
            owner,
            agent_id,
            session_id=uuid4().hex,
            intaris_session_id=intaris_session_id,
        )
        await db.commit()


def _message(seq: int, kind: str, content: str) -> dict[str, Any]:
    return {"seq": seq, "type": kind, "ts": "2026-12-06T10:00:00Z", "data": {"content": content}}


@pytest.mark.asyncio
async def test_task_step_reads_its_owners_conversation_and_not_a_strangers(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = READ_CONVERSATION_MESSAGES_TOOL.name
    # The arguments the journal handler is told to use.
    messages = {
        "anchor": {"kind": "latest"},
        "limit": 30,
        "kinds": ["user_message", "assistant_message"],
    }
    llm = _ScriptedLLM(
        [
            (read, {"conversation_id": OWN_CONVERSATION, **messages}),
            (read, {"conversation_id": FOREIGN_CONVERSATION, **messages}),
            ("step_complete", {"summary": "Read the source conversation."}),
        ]
    )
    db_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/task-step-read.db")
    factory = create_session_factory(db_engine)
    loop = _step_complete_test_loop(llm, session_factory=factory)
    loop.tool_router = ToolRouter(guardrails=_ApprovingGuardrails())
    db_engine, factory, engine, task, _ = await _engine_runtime(
        tmp_path, agent_loop=loop, database_engine=db_engine
    )
    async with factory() as db:
        await create_user(db, email=STRANGER, name="Stranger", password_hash="x", role="user")
        await create_agent(db, agent_id="agent-2", owner_email=STRANGER, name="Other")
        await db.commit()
    await _seed_conversation(
        factory,
        owner=OWNER,
        agent_id="agent-1",
        conversation_id=OWN_CONVERSATION,
        intaris_session_id="intaris-own",
    )
    await _seed_conversation(
        factory,
        owner=STRANGER,
        agent_id="agent-2",
        conversation_id=FOREIGN_CONVERSATION,
        intaris_session_id="intaris-foreign",
    )
    intaris = _EventLog()
    intaris.sessions = {
        "intaris-own": [
            _message(1, "user_message", "Continue the family tree tomorrow."),
            _message(2, "tool_result", "Raw search output."),
            _message(3, "assistant_message", "Next step: the 1890 marriage record."),
        ],
        "intaris-foreign": [_message(1, "user_message", "Private to the stranger.")],
    }
    loop.providers.guardrails = intaris
    provider = InProcessExecutorProvider(session_factory=factory, guardrails_provider=intaris)
    handle = await provider.spawn(
        ExecutorConfig(executor_id=f"system-{uuid4().hex}", tools=[READ_CONVERSATION_MESSAGES_TOOL])
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=READ_CONVERSATION_MESSAGES_TOOL))
    _mock_tool_runtime(engine, monkeypatch, registry=registry)
    runtime = ResolvedStepRuntime(
        tool_registry=registry,
        executor_connection=await provider.get_executor(handle),
        cleanup=lambda: asyncio.sleep(0),
        executor_environment=None,
        runtime_info={"runtime_source": "test"},
    )

    async def resolve_runtime(*_args: object, **_kwargs: object) -> ResolvedStepRuntime:
        return runtime

    monkeypatch.setattr(engine, "_resolve_step_runtime", resolve_runtime)
    # The step's own task conversation, owned by the task owner like in production.
    step_conversation = ConversationModel(
        conversation_id=uuid4().hex, user_email=OWNER, agent_id="agent-1", context={"type": "web"}
    )
    step_session = SessionModel(
        session_id=uuid4().hex,
        intaris_session_id=uuid4().hex,
        conversation_id=step_conversation.conversation_id,
        user_email=OWNER,
        agent_id="agent-1",
    )
    async with factory() as db:
        await create_conversation(
            db, OWNER, "agent-1", "web", conversation_id=step_conversation.conversation_id
        )
        await create_session(
            db,
            step_conversation.conversation_id,
            OWNER,
            "agent-1",
            session_id=step_session.session_id,
            intaris_session_id=step_session.intaris_session_id,
        )
        await db.commit()
    engine._create_step_session = AsyncMock(return_value=(step_conversation, step_session))
    store = TaskExecutionStore(
        factory, owner_id=uuid4().hex, max_active_global=1, max_active_per_agent=1
    )
    claim = await store.claim_existing(task.task_id, statuses={"running"})
    assert claim is not None
    fence = TaskExecutionFence(store, claim, asyncio.Event())
    token = bind_task_execution_fence(fence)
    try:
        result = await engine.execute_workflow(
            task,
            Workflow(
                workflow_id="wf-read-source-conversation",
                name="Read source conversation",
                defaults={"evaluate": False},
                steps=[
                    StepDefinition(
                        name="act",
                        type="run",
                        prompt="Continue the work from the source conversation.",
                        require_deliverable=False,
                        input={"type": "null"},
                    )
                ],
            ),
        )
    finally:
        reset_task_execution_fence(token)
        await fence.close()
        await provider.cleanup()
        await db_engine.dispose()

    assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
    own = _tool_output(llm.requests[1], "call_1")
    assert "Continue the family tree tomorrow." in own
    assert "Next step: the 1890 marriage record." in own
    assert "Raw search output." not in own
    foreign = _tool_output(llm.requests[2], "call_2")
    assert "Conversation not found" in foreign
    assert "Private to the stranger." not in foreign
