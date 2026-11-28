"""A forked internal child requests with its source chat's cached prefix.

Each test runs a real direct-chat turn and real forked-child turns through
``AgentLoop`` with the real context assembler, session cache and tool router;
only the model, Intaris and the executor are fakes.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.core.agent_loop import (
    CHAT_POLICY,
    AgentLoop,
    OrchestrationMode,
    PauseWaiter,
    SessionLock,
    StepContext,
    direct_chat_inference_contract,
)
from cognis.core.context import ContextAssembler
from cognis.core.forked_children import provision_forked_child
from cognis.core.session import SessionManager
from cognis.core.session_cache import SessionCache
from cognis.core.tool_router import ToolRouter
from cognis.models.agent import AgentDefinition, AgentLLMConfig
from cognis.models.config import ModelInfo
from cognis.models.session import (
    ConversationContext,
    ConversationModel,
    ReasoningReportResult,
    SessionModel,
)
from cognis.models.tool import (
    NativeToolDefinition,
    NativeToolOperation,
    ToolDefinition,
    ToolMutationKind,
    ToolResult,
    ToolSource,
    declared_default_semantics,
)
from cognis.ownership import SYSTEM_USER_EMAIL
from cognis.providers.llm.errors import LLMStreamProviderError
from cognis.providers.llm.litellm import LiteLLMProvider
from cognis.providers.llm.message_projection import project_messages_for_provider
from cognis.providers.llm.recovery_policy import NamedRouteConfig
from cognis.providers.llm.route_store import InferenceRouteStore
from cognis.providers.llm.service import LLMService
from cognis.store.queries import create_llm_provider
from cognis.tools.builtin.agent_management import MANAGE_AGENTS_TOOL
from cognis.tools.builtin.memory import MEMORY_ADD_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_hooks import factory  # noqa: F401
from tests.unit.test_agent_loop import _NoopEventBus, _NoopRememberQueue, _NoopSessionManager
from tests.unit.test_context_assembler import _Memory, _SessionManager
from tests.unit.test_forked_children import _Streams

OWNER = "owner@hooks.test"
ANTHROPIC = SimpleNamespace(config={"preset": "anthropic"})


def _tool(name: str, *, read_only: bool) -> NativeToolDefinition:
    return NativeToolDefinition(
        name=name,
        description=f"{name} a file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        read_only=read_only,
        source=ToolSource(type="executor"),
        category="filesystem",
    )


class _IntarisStreams(_Streams):
    """Event streams plus the session reads the assembler and session manager use."""

    async def get_session(self, session_id: str, **kwargs: Any) -> Any:
        return SimpleNamespace(
            intention=None,
            title=None,
            status="active",
            updated_at=None,
            policy={"evaluation_policy_version": "hybrid_v1", "profile": "balanced"},
        )

    create_session = AsyncMock()

    async def report_reasoning(self, **kwargs: Any) -> Any:
        return ReasoningReportResult(ok=True)


class _ApprovingGuardrails:
    async def evaluate(self, session_id: str, tool_name: str, arguments: dict, context: dict):
        return SimpleNamespace(
            decision="approve", reasoning=None, risk=None, path=None, latency_ms=0, call_id="ok"
        )


class _Executor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def tool_execute(self, tool_call: Any, timeout_seconds: Any = None, **kwargs: Any):
        self.calls.append(tool_call.name)
        return ToolResult(output=f"contents of {tool_call.arguments.get('path')}")


class _ScriptedLLM:
    """Answers each model call from a script and records the provider request."""

    # Route bindings exist; an unbound forked child would land on another target.
    inference_recovery = None

    def __init__(self, script: list[list[tuple[str, dict[str, Any]]] | str]) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    async def get_model_info(self, model: str, **kwargs: Any) -> ModelInfo:
        budget = 200_000 if model == "fork-model" else 2_000
        return ModelInfo(
            model_id=model,
            provider="anthropic",
            context_window=budget,
            max_input_tokens=budget,
            max_output_tokens=1_024,
            supported_cache_ttls=["5m", "1h"],
        )

    async def resolve_model_target(self, **kwargs: Any) -> tuple[str, str]:
        if kwargs.get("explicit_model") and kwargs.get("explicit_provider_id"):
            return kwargs["explicit_model"], kwargs["explicit_provider_id"]
        # Like a route binding: only the source session is bound to the large target.
        if kwargs.get("cognis_session_id") in {None, "session-hooks"}:
            return "fork-model", "anthropic"
        return "small-model", "anthropic-other"

    def count_tokens(self, text: Any, model: str | None = None) -> int:
        return max(1, len(str(text)) // 4)

    def count_messages_tokens(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> int:
        return sum(self.count_tokens(message) for message in messages)

    async def stream_generate(self, messages: list[dict[str, Any]], **kwargs: Any):
        self.requests.append(
            {
                "messages": project_messages_for_provider(
                    messages, provider=ANTHROPIC, llm_api="chat"
                ).messages,
                "tools": kwargs.get("tools"),
                "tool_choice": kwargs.get("tool_choice"),
                "breakpoints": [int(point["index"]) for point in kwargs["cache_breakpoint_index"]],
                "raw_count": len(messages),
                # Dispatch resolves the selection the same way the assembler did.
                "served": await self.resolve_model_target(
                    explicit_model=kwargs.get("model"),
                    explicit_provider_id=kwargs.get("provider_id"),
                    cognis_session_id=kwargs.get("cognis_session_id"),
                ),
                "session_id": kwargs.get("cognis_session_id"),
                "affinity_session_id": kwargs.get("cognis_affinity_session_id"),
            }
        )
        yield _scripted_chunk(self.script.pop(0), len(self.requests))


def _scripted_chunk(step: list[tuple[str, dict[str, Any]]] | str, request: int) -> dict[str, Any]:
    """Render one scripted model response as a streamed chunk."""
    if isinstance(step, str):
        return {"choices": [{"delta": {"content": step}, "finish_reason": "stop"}]}
    return {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": f"call_{request}_{index}",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                        for index, (name, arguments) in enumerate(step)
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }


class _Fence:
    """Caller-owned execution guard with nothing to recover."""

    def __init__(self) -> None:
        self.cancel_event = asyncio.Event()

    async def assert_current(self, session: Any = None) -> None:
        return None

    async def checkpoint(self, phase: str, **metadata: Any) -> None:
        return None

    async def load_recovery_state(self) -> dict[str, Any]:
        return {}

    async def save_recovery_state(self, state: dict[str, Any]) -> None:
        return None

    async def recover_tool_dispatch(self) -> None:
        return None

    async def capture_assistant_event(self, **kwargs: Any) -> None:
        return None

    async def record_tool_dispatch(self, **kwargs: Any) -> None:
        return None

    async def complete_tool_dispatch(self, **kwargs: Any) -> None:
        return None

    async def bind_tool_dispatch(self, *args: Any, **kwargs: Any) -> None:
        return None


def _notes_tool() -> ToolDefinition:
    """A native executor tool: an actionless default read, a read and a write."""
    operations = [
        NativeToolOperation(
            operation="list",
            summary="list notes",
            mutation_kind=ToolMutationKind.READ,
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "additionalProperties": False,
            },
            semantics=declared_default_semantics(ToolMutationKind.READ),
            examples=[{}],
        ),
        *(
            NativeToolOperation(
                operation=operation,
                summary=f"{operation} notes",
                mutation_kind=kind,
                input_schema={
                    "type": "object",
                    "properties": {"action": {"const": operation}, "text": {"type": "string"}},
                    "required": ["action"],
                },
                semantics=declared_default_semantics(kind),
                examples=[{"action": operation}],
            )
            for operation, kind in (
                ("get", ToolMutationKind.READ),
                ("set", ToolMutationKind.UPDATE),
            )
        ),
    ]
    return ToolDefinition(
        name="notes",
        description="Read or replace notes.",
        source=ToolSource(type="executor"),
        native_operations=operations,
    )


async def _source_turn_then_fork(
    factory,  # noqa: F811
    script,
    extra_tools=(),
    llm: Any = None,
    model: str = "fork-model",
    after_boundary: dict[str, Any] | None = None,
    agent_tools: dict[str, Any] | None = None,
    fork_before_final_answer: bool = False,
):
    streams = _IntarisStreams()
    cache = SessionCache(streams)
    llm = llm or _ScriptedLLM(script)
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=_tool("read", read_only=True)))
    registry.register(RegisteredTool(definition=_tool("write", read_only=False)))
    for definition in extra_tools:
        registry.register(RegisteredTool(definition=definition))
    executor = _Executor()
    runtime = SimpleNamespace(
        tool_registry=registry,
        rebuild_tool_registry=None,
        program_policy=None,
        executor_connection=executor,
        executor_environment=None,
        executor_pool=None,
        refresh_executor_pool=None,
        active_executor_id=None,
        runtime_info={},
        cleanup=AsyncMock(),
    )

    runtime_requests: list[dict[str, Any]] = []

    async def runtime_factory(**kwargs: Any) -> Any:
        runtime_requests.append(kwargs)
        return runtime

    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=streams),
        session_manager=_NoopSessionManager(factory),
        session_cache=cache,
        context_assembler=ContextAssembler(
            memory=_Memory(),
            guardrails=streams,
            llm=llm,
            session_cache=cache,
            session_manager=_SessionManager(),
        ),
        compaction_strategy=SimpleNamespace(),
        tool_router=ToolRouter(
            guardrails=_ApprovingGuardrails(),
            non_bypassable_patterns=[],
            session_factory=factory,
        ),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        session_factory=factory,
        step_runtime_factory=runtime_factory,
    )
    agent = AgentDefinition(
        agent_id="agent-hooks",
        owner_email=OWNER,
        name="Hooks",
        llm_config=AgentLLMConfig(model=model),
        tools=agent_tools or {},
    )
    conversation = ConversationModel(
        conversation_id="conv-hooks",
        user_email=OWNER,
        agent_id="agent-hooks",
        context=ConversationContext(type="web"),
    )
    source = SessionModel(
        session_id="session-hooks",
        intaris_session_id="session-hooks",
        conversation_id="conv-hooks",
        user_email=OWNER,
        agent_id="agent-hooks",
    )
    step, surface = direct_chat_inference_contract({}, "Inspect a.py.")
    await loop.run_step(
        StepContext(
            step_definition=step,
            session=source,
            conversation=conversation,
            agent=agent,
            executor_agent=agent,
            policy=CHAT_POLICY,
            user_message="Inspect a.py.",
            interaction_mode="step_requests",
            tool_registry=registry,
            executor_connection=executor,
            orchestration_mode=OrchestrationMode.FULL,
            controller_tool_surface=surface,
            turn_id="turn-source",
        )
    )
    # The source's selection may change after the boundary; the fork must not follow.
    source = source.model_copy(update=after_boundary or {})
    through_seq = None
    if fork_before_final_answer:
        # Fork mid-turn, as a side thread does: right before the final answer.
        final = max(
            event["seq"]
            for event in streams.streams["session-hooks"]
            if event["type"] == "assistant_message"
        )
        through_seq = final - 1
    child = await provision_forked_child(
        session_manager=SessionManager(factory, SimpleNamespace(guardrails=streams), cache),
        providers=SimpleNamespace(guardrails=streams),
        session_cache=cache,
        source_session=source,
        conversation=conversation,
        agent=agent,
        session_id="sess_fork_child",
        mode="hook",
        task_description="Side question",
        intention="Answer a side question about the conversation.",
        delegation_metadata={"internal": True},
        through_seq=through_seq,
    )
    return SimpleNamespace(
        loop=loop,
        llm=llm,
        runtime_requests=runtime_requests,
        executor=executor,
        agent=agent,
        conversation=conversation,
        source=source,
        child=child,
        cache=cache,
    )


async def _child_turn(setup: Any, prompt: str, **kwargs: Any) -> Any:
    return await setup.loop.run_internal_child_session(
        child_session=setup.child,
        conversation=setup.conversation,
        agent=setup.agent,
        prompt=prompt,
        parent_session=setup.source,
        cancel_event=asyncio.Event(),
        execution_fence=_Fence(),
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failover", ["before_turn", "within_turn", "tool_only_response"])
async def test_forked_child_assembles_and_dispatches_on_the_target_its_source_used(
    factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    usage_capture: Any,
    failover: str,
) -> None:
    """Real route recovery: two targets with different context limits.

    The source fails over from the primary to the backup target, either before
    its turn (the primary is then too small for the copied history), within
    its turn's first request, or within a request whose response holds only
    tool calls and is the last response before a mid-turn fork.
    """
    monkeypatch.setattr("cognis.providers.llm.recovery.compute_delay", lambda *args: 0)
    async with factory() as db:
        for provider_id, model, limit in (
            ("primary", "small-model", 4_000 if failover == "before_turn" else 300_000),
            ("backup", "big-model", 400_000),
        ):
            await create_llm_provider(
                db,
                provider_id=provider_id,
                display_name=provider_id,
                location="controller",
                backend="litellm",
                owner_email=SYSTEM_USER_EMAIL,
                config={
                    "preset": "openai",
                    "models": [
                        {
                            "model_id": model,
                            "max_input_tokens": limit,
                            "context_window": limit,
                            "max_output_tokens": 1_024,
                            "supports_responses_api": False,
                        }
                    ],
                },
            )
        await db.commit()
    await InferenceRouteStore(factory).save(
        NamedRouteConfig(
            name="fork",
            targets=[
                {"provider_id": "primary", "model": "small-model", "priority": 0},
                {"provider_id": "backup", "model": "big-model", "priority": 1},
            ],
            recovery={"max_retries_per_target": 0},
        ),
        owner=SYSTEM_USER_EMAIL,
    )
    script: list[Any] = {
        "before_turn": ["Bound.", [("read", {"path": "a.py"})], "Source answer.", "Child."],
        # The response that followed the failover is the source's last one.
        "within_turn": ["Source answer.", "Child."],
        "tool_only_response": [[("read", {"path": "a.py"})], "Source answer.", "Child."],
    }[failover]
    sent: list[dict[str, Any]] = []

    async def transport(
        self: Any, messages: list[dict[str, Any]], model: Any = None, **kwargs: Any
    ):
        session_id = kwargs.get("cognis_session_id")
        sent.append(
            {
                "target": (kwargs["provider_id"], model),
                "session_id": session_id,
                "messages": project_messages_for_provider(
                    messages, provider=SimpleNamespace(config={"preset": "openai"}), llm_api="chat"
                ).messages,
            }
        )
        if kwargs["provider_id"] == "primary" and session_id == "session-hooks":
            raise LLMStreamProviderError("unavailable", payload={"category": "provider_5xx"})
        yield _scripted_chunk(script.pop(0), len(sent))

    monkeypatch.setattr(LiteLLMProvider, "stream_generate", transport)
    service = LLMService(factory, usage_capture=usage_capture)
    if failover == "before_turn":
        [
            chunk
            async for chunk in service.stream_generate(
                [{"role": "user", "content": "Hello."}],
                model="cognis/fork",
                acting_user_email=OWNER,
                cognis_session_id="session-hooks",
            )
        ]
    setup = await _source_turn_then_fork(
        factory,
        [],
        llm=service,
        model="cognis/fork",
        after_boundary={"model_override": "small-model", "model_override_provider_id": "primary"},
        fork_before_final_answer=failover == "tool_only_response",
    )
    try:
        await _child_turn(setup, "Explain the change.")
        # The source's last request before the boundary.
        source_last = [item for item in sent if item["session_id"] == "session-hooks"][-1]
        child_requests = [item for item in sent if item["session_id"] == "sess_fork_child"]

        assert source_last["target"] == ("backup", "big-model")
        assert [item["target"] for item in child_requests] == [("backup", "big-model")]
        # Assembled for the large target too: the copied history is not projected.
        prefix = source_last["messages"]
        assert child_requests[0]["messages"][: len(prefix)] == prefix
        assert await service.resolve_model_target(
            "cognis/fork", acting_user_email=OWNER, cognis_session_id="session-hooks"
        ) == ("big-model", "backup")
    finally:
        await setup.cache.aclose()


@pytest.mark.asyncio
async def test_forked_child_extends_the_source_request_and_never_caches_its_own_turns(
    factory,  # noqa: F811
) -> None:
    setup = await _source_turn_then_fork(
        factory,
        [
            [("read", {"path": "a.py"})],
            "Source answer.",
            [("read", {"path": "b.py"})],
            "Child answer.",
            "Follow-up answer.",
        ],
    )
    try:
        await _child_turn(setup, "Explain the change.")
        await _child_turn(setup, "And the follow-up?")
        source_last, *child_requests = setup.llm.requests[1:]
        assert len(child_requests) == 3

        first = child_requests[0]
        prefix = source_last["messages"]
        assert first["messages"][: len(prefix)] == prefix
        assert first["messages"][len(prefix)]["role"] == "assistant"
        assert "Source answer." in json.dumps(first["messages"][len(prefix)])
        for key in ("tools", "tool_choice", "served"):
            assert first[key] == source_last[key], key
        assert first["session_id"] == "sess_fork_child"
        assert first["affinity_session_id"] == "session-hooks"

        # The source's own request caches through its last message.
        assert max(source_last["breakpoints"]) == source_last["raw_count"] - 1
        for request in child_requests:
            assert request["messages"][: len(prefix)] == prefix
            # No breakpoint past the source's final answer, which is the last
            # message the source's own next turn caches as well.
            assert max(request["breakpoints"]) == source_last["raw_count"]
            assert request["raw_count"] > source_last["raw_count"] + 1
    finally:
        await setup.cache.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
async def test_forked_child_shows_source_tools_but_keeps_internal_child_authority(
    factory,  # noqa: F811
    read_only: bool,
) -> None:
    calls = [
        ("write", {"path": "notes.md"}),
        ("read", {"path": "a.py"}),
        ("call_tool", {"tool": "write", "arguments": {"path": "other.md"}}),
        ("write_deliverable", {"action": "rich", "title": "Report", "content": "Body"}),
        ("delegate", {"task": "Investigate", "agent_id": "system:explore"}),
        ("request_user_input", {"questions": [{"id": "q", "question": "Which?"}]}),
        ("call_tool", {"tool": "delegate", "arguments": {"task": "Investigate"}}),
    ]
    setup = await _source_turn_then_fork(
        factory, [[("read", {"path": "a.py"})], "Source answer.", calls, "Child answer."]
    )
    try:
        setup.executor.calls.clear()
        await _child_turn(
            setup,
            "Explain the change.",
            session_policy={"read_only_required": True} if read_only else None,
        )
        request = setup.llm.requests[-1]
        # The child offers the source's tools, so its request reads the source's cache.
        assert request["tools"] == setup.llm.requests[1]["tools"]
        results = {
            message["tool_call_id"]: json.dumps(message.get("content"))
            for message in request["messages"]
            if message.get("role") == "tool"
        }
        turn_call = f"call_{len(setup.llm.requests) - 1}"
        outcomes = [results[f"{turn_call}_{index}"] for index in range(len(calls))]

        assert setup.executor.calls == (["read"] if read_only else ["write", "read", "write"])
        for denied in (outcomes[0], outcomes[2]):
            assert ("read-only restriction" in denied) is read_only
        assert "contents of a.py" in outcomes[1]
        for parent_owned in outcomes[3:]:
            assert "delegated_child_parent_owned_tool" in parent_owned
    finally:
        await setup.cache.aclose()


@pytest.mark.asyncio
async def test_read_only_child_runs_only_declared_read_operations(
    factory,  # noqa: F811
) -> None:
    calls = [
        ("memory_add", {"content": "Remember the side question."}),
        ("call_tool", {"tool": "memory_add", "arguments": {"content": "Remember it."}}),
        ("read", {"path": "a.py"}),
        ("notes", {"action": "get"}),
        ("notes", {"action": "set", "text": "Replaced."}),
        ("notes", {}),
    ]
    setup = await _source_turn_then_fork(
        factory,
        [[("read", {"path": "a.py"})], "Source answer.", calls, "Child answer."],
        extra_tools=[MEMORY_ADD_TOOL, _notes_tool()],
    )
    try:
        setup.executor.calls.clear()
        await _child_turn(setup, "Explain the change.", session_policy={"read_only_required": True})
        request = setup.llm.requests[-1]
        results = {
            message["tool_call_id"]: json.dumps(message.get("content"))
            for message in request["messages"]
            if message.get("role") == "tool"
        }
        turn_call = f"call_{len(setup.llm.requests) - 1}"
        outcomes = [results[f"{turn_call}_{index}"] for index in range(len(calls))]

        # A ready-classified native write is denied directly and through call_tool.
        for denied in (outcomes[0], outcomes[1], outcomes[4]):
            assert "read-only restriction" in denied
        # Declared reads run, including the actionless default read operation.
        assert setup.executor.calls == ["read", "notes", "notes"]
        assert "contents of a.py" in outcomes[2]
        for allowed in (outcomes[3], outcomes[5]):
            assert "read-only restriction" not in allowed
    finally:
        await setup.cache.aclose()


@pytest.mark.asyncio
async def test_forked_child_plans_tools_as_its_source_chat_but_keeps_child_authority(
    factory,  # noqa: F811
) -> None:
    calls = [("manage_agents", {"action": "get", "agent_id": "agent-hooks"})]
    setup = await _source_turn_then_fork(
        factory,
        [[("read", {"path": "a.py"})], "Source answer.", calls, "Child answer."],
        extra_tools=[MANAGE_AGENTS_TOOL],
        agent_tools={"opt_in_builtin_tools": ["manage_agents"]},
    )
    try:
        await _child_turn(setup, "Explain the change.")
        planned = setup.runtime_requests[-1]
        selection = planned["selection_access_context"]
        authority = planned["access_context"]
        # The source is the owner's root chat, so its tool selection includes
        # owner-only management tools; the child's own context does not.
        assert selection.session_id == "session-hooks"
        assert selection.is_root_owner_primary_chat
        assert authority.session_id == "sess_fork_child"
        assert not authority.is_root_owner_primary_chat
        request = setup.llm.requests[-1]
        result = next(
            json.dumps(message.get("content"))
            for message in request["messages"]
            if message.get("role") == "tool"
            and message.get("tool_call_id") == f"call_{len(setup.llm.requests) - 1}_0"
        )
        assert "only available in root conversations" in result
    finally:
        await setup.cache.aclose()
