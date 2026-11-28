"""Soft and hard step-profile enforcement: precedence, router boundary, real turns."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.core.agent_loop import (
    CHAT_POLICY,
    AgentLoop,
    PauseWaiter,
    SessionLock,
    StepContext,
)
from cognis.core.step_profiles import (
    SEED_STEP_PROFILES,
    StepProfileDefinition,
    StepProfileRegistry,
    StepProfileUnavailableError,
    step_profile_allows_tool,
    step_profile_scope_admits,
)
from cognis.core.tool_router import TOOL_NOT_IN_PROFILE, ToolRouter, tool_scope_for
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext, ConversationModel
from cognis.models.tool import (
    Permission,
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolResult,
    stable_tool_id,
)
from cognis.models.workflow import (
    StepDefinition,
    StepProfileConfig,
    StepProfileMode,
    StepToolOverrides,
)
from cognis.tools.builtin.datetime_tools import DATE_ARITHMETIC_TOOL, GET_CURRENT_DATETIME_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_loop import (
    _FakeContextAssembler,
    _NoopEventBus,
    _NoopGuardrails,
    _NoopRememberQueue,
    _NoopSessionCache,
    _NoopSessionManager,
    _SessionStub,
    _SingleTextLLM,
    _test_model_info,
)
from tests.unit.test_tool_router import _agent, _Executor, _Guardrails, _session

OWNER = "user@example.com"


# Real builtin definitions: the profile admits one and leaves the other out.
READ_NOTES: ToolDefinition = GET_CURRENT_DATETIME_TOOL
DELETE_NOTES: ToolDefinition = DATE_ARITHMETIC_TOOL
IN_PROFILE = READ_NOTES.name
OUT_OF_PROFILE = DELETE_NOTES.name


def _registry(*tools: ToolDefinition) -> ToolRegistry:
    async def handler(arguments: dict[str, Any], context: Any) -> dict[str, str]:
        del arguments, context
        return {"result": "handled"}

    registry = ToolRegistry()
    for tool in tools:
        registry.register(RegisteredTool(definition=tool, handler=handler))
    return registry


def _stored(profile_id: str, mode: StepProfileMode, include: list[str]) -> StepProfileDefinition:
    return StepProfileDefinition(
        profile_id=profile_id,
        name=profile_id,
        mode=mode,
        config=StepProfileConfig(tool_overrides=StepToolOverrides(include=include)),
    )


def _profiles(*custom: StepProfileDefinition) -> StepProfileRegistry:
    return StepProfileRegistry(definitions=[*SEED_STEP_PROFILES.values(), *custom])


def _step(**fields: Any) -> StepDefinition:
    return StepDefinition(name="work", type="run", prompt="", **fields)


# Precedence ---------------------------------------------------------------


def test_most_specific_level_shapes_exposure_step_over_task_over_agent() -> None:
    profiles = _profiles(
        _stored("step-p", StepProfileMode.SOFT, [IN_PROFILE]),
        _stored("task-p", StepProfileMode.SOFT, [OUT_OF_PROFILE]),
        _stored("agent-p", StepProfileMode.SOFT, []),
    )

    by_step = profiles.resolve_step_profile(
        _step(step_profile_id="step-p"), task_profile_id="task-p", agent_profile_id="agent-p"
    )
    by_task = profiles.resolve_step_profile(
        _step(), task_profile_id="task-p", agent_profile_id="agent-p"
    )
    by_agent = profiles.resolve_step_profile(_step(), agent_profile_id="agent-p")
    by_default = profiles.resolve_step_profile(_step())

    assert (by_step.profile_id, by_step.level) == ("step-p", "step")
    assert (by_task.profile_id, by_task.level) == ("task-p", "task")
    assert (by_agent.profile_id, by_agent.level) == ("agent-p", "agent")
    assert (by_default.profile_id, by_default.level) == (None, "default")
    # Soft enclosing profiles never limit a more specific level.
    assert by_step.boundaries == ()


def test_enclosing_hard_profile_limits_a_more_specific_soft_profile() -> None:
    profiles = _profiles(
        _stored("step-p", StepProfileMode.SOFT, [IN_PROFILE, OUT_OF_PROFILE]),
        _stored("task-hard", StepProfileMode.HARD, [IN_PROFILE]),
    )

    resolved = profiles.resolve_step_profile(
        _step(step_profile_id="step-p"), task_profile_id="task-hard"
    )

    assert resolved.profile_id == "step-p"
    assert step_profile_allows_tool(READ_NOTES, resolved)
    assert not step_profile_allows_tool(DELETE_NOTES, resolved)
    assert step_profile_scope_admits(READ_NOTES, resolved)
    assert not step_profile_scope_admits(DELETE_NOTES, resolved)


def test_a_step_cannot_soften_a_hard_stored_profile_but_can_harden_a_soft_one() -> None:
    profiles = _profiles(
        _stored("hard-p", StepProfileMode.HARD, [IN_PROFILE]),
        _stored("soft-p", StepProfileMode.SOFT, [IN_PROFILE]),
    )

    softened = profiles.resolve_step_profile(
        _step(step_profile_id="hard-p", step_profile_mode=StepProfileMode.SOFT)
    )
    hardened = profiles.resolve_step_profile(
        _step(step_profile_id="soft-p", step_profile_mode=StepProfileMode.HARD)
    )

    assert softened.mode == StepProfileMode.HARD
    assert hardened.mode == StepProfileMode.HARD


@pytest.mark.parametrize(
    ("level", "kwargs"),
    [
        ("workflow step", {}),
        ("conversation", {"conversation_profile_id": "missing"}),
        ("task", {"task_profile_id": "missing"}),
        ("agent", {"agent_profile_id": "missing"}),
    ],
)
def test_a_missing_profile_at_any_level_fails_clearly_without_a_fallback(
    level: str, kwargs: dict[str, str]
) -> None:
    step = _step(step_profile_id="missing") if level == "workflow step" else _step()

    with pytest.raises(StepProfileUnavailableError) as raised:
        _profiles().resolve_step_profile(step, **kwargs)

    assert (raised.value.profile_id, raised.value.referenced_by, raised.value.code) == (
        "missing",
        level,
        "step_profile_unavailable",
    )
    assert str(raised.value) == (
        f"Step profile 'missing' is no longer available (selected by the {level})."
    )


def test_system_profiles_resolve_from_their_seed_before_the_store_is_seeded() -> None:
    empty_store = StepProfileRegistry(definitions=[])

    resolved = empty_store.resolve_step_profile(_step(step_profile_id="system:research"))

    assert resolved.profile_id == "system:research"


def test_a_hard_default_profile_limits_every_step() -> None:
    hard_default = StepProfileDefinition(
        profile_id="system:default",
        name="Default",
        mode=StepProfileMode.HARD,
        config=StepProfileConfig(tool_overrides=StepToolOverrides(include=[IN_PROFILE])),
        is_system=True,
        customized=True,
    )
    profiles = StepProfileRegistry(
        definitions=[
            *(d for d in SEED_STEP_PROFILES.values() if d.profile_id != "system:default"),
            hard_default,
            _stored("broad", StepProfileMode.SOFT, [IN_PROFILE, OUT_OF_PROFILE]),
        ]
    )

    unprofiled = profiles.resolve_step_profile(_step())
    profiled = profiles.resolve_step_profile(_step(step_profile_id="broad"))

    for resolved in (unprofiled, profiled):
        assert step_profile_scope_admits(READ_NOTES, resolved)
        assert not step_profile_scope_admits(DELETE_NOTES, resolved)


def test_scope_judges_the_classified_definition_exposure_used() -> None:
    """An admin classification can select a tool the raw definition would not."""

    profile = _profiles().resolve_step_profile(
        _step(
            step_profile_mode=StepProfileMode.HARD,
            step_profile=StepProfileConfig(matrix={"memory": [ToolCapability.READ]}),
        )
    )
    classified = DELETE_NOTES.model_copy(update={"profile_group": "memory", "read_only": True})
    registry = _registry(DELETE_NOTES)

    raw_scope = tool_scope_for(profile)
    classified_scope = tool_scope_for(profile, {stable_tool_id(DELETE_NOTES): classified})

    assert raw_scope is not None and not raw_scope.admits_call(OUT_OF_PROFILE, registry)
    assert classified_scope is not None and classified_scope.admits_call(OUT_OF_PROFILE, registry)


# Router boundary ----------------------------------------------------------


def _hard_scope(include: list[str]):
    return tool_scope_for(
        _profiles().resolve_step_profile(
            _step(
                step_profile_mode=StepProfileMode.HARD,
                step_profile=StepProfileConfig(tool_overrides=StepToolOverrides(include=include)),
            )
        )
    )


@pytest.mark.asyncio
async def test_router_rejects_out_of_profile_call_before_intaris_or_dispatch() -> None:
    guardrails = _Guardrails()
    executor = _Executor()
    router = ToolRouter(guardrails=guardrails, non_bypassable_patterns=[])

    result = await router.execute(
        ToolCall(call_id="call-delete", name=OUT_OF_PROFILE, arguments={}),
        _session(),
        _agent({"*": Permission.EVALUATE}),
        _registry(READ_NOTES, DELETE_NOTES),
        executor,
        tool_scope=_hard_scope([IN_PROFILE]),
    )

    assert result.is_error
    assert json.loads(result.output)["reason"] == TOOL_NOT_IN_PROFILE
    assert result.metadata["execution_state"] == "not_dispatched"
    assert guardrails.evaluate_calls == 0
    assert executor.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_in_profile_call_is_still_evaluated_by_intaris(decision: str) -> None:
    guardrails = _Guardrails()
    guardrails.decision = decision
    router = ToolRouter(guardrails=guardrails, non_bypassable_patterns=[])

    result = await router.execute(
        ToolCall(call_id="call-read", name=IN_PROFILE, arguments={}),
        _session(),
        _agent({"*": Permission.EVALUATE}),
        _registry(READ_NOTES, DELETE_NOTES),
        _Executor(),
        tool_scope=_hard_scope([IN_PROFILE]),
    )

    assert guardrails.evaluate_calls == 1
    assert result.is_error == (decision == "deny")
    if decision == "approve":
        assert result.output.endswith("handled") or "handled" in result.output


# Real turns ---------------------------------------------------------------


class _ScriptedLLM(_SingleTextLLM):
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = iter(calls)
        self.results: dict[str, Any] = {}
        self.tool_names: list[list[str]] = []

    async def stream_generate(self, messages, tools=None, **kwargs):
        for message in messages:
            if message.get("role") == "tool":
                content = message["content"]
                try:
                    self.results[message["tool_call_id"]] = json.loads(content)
                except (TypeError, ValueError):
                    self.results[message["tool_call_id"]] = content
        self.tool_names.append(
            [schema["function"]["name"] for schema in tools or [] if "function" in schema]
        )
        call = next(self.calls, None)
        delta = {"tool_calls": [{"index": 0, **call}]} if call else {"content": "Done."}
        yield {"choices": [{"delta": delta}]}


class _RecordingRouter:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []

    async def execute(self, tool_call, session, agent, registry, executor, **kwargs):
        scope = kwargs.get("tool_scope")
        if scope is not None and not scope.admits_call(tool_call.name, registry):
            return ToolResult(call_id=tool_call.call_id, output="router-rejected", is_error=True)
        self.executed.append((tool_call.name, scope))
        return ToolResult(call_id=tool_call.call_id, output=f"ran {tool_call.name}")


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"id": call_id, "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(mode: StepProfileMode) -> StepContext:
    return StepContext(
        step_definition=_step(
            step_profile_mode=mode,
            step_profile=StepProfileConfig(tool_overrides=StepToolOverrides(include=[IN_PROFILE])),
        ),
        session=_SessionStub(
            session_id="session-enforce",
            intaris_session_id="session-enforce",
            mnemory_session_id=None,
            user_email=OWNER,
            agent_id="agent-enforce",
        ),
        conversation=ConversationModel(
            conversation_id="conversation-enforce",
            user_email=OWNER,
            agent_id="agent-enforce",
            context=ConversationContext(type="web"),
        ),
        agent=AgentDefinition(agent_id="agent-enforce", owner_email=OWNER, name="Enforce"),
        policy=CHAT_POLICY,
        tool_registry=_registry(READ_NOTES, DELETE_NOTES),
    )


def _loop(llm: _ScriptedLLM, router: _RecordingRouter) -> AgentLoop:
    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=_NoopGuardrails()),
        context_assembler=_FakeContextAssembler(),
        tool_router=router,
        session_manager=_NoopSessionManager(),
        session_cache=_NoopSessionCache(),
        compaction_strategy=SimpleNamespace(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
    )
    loop._get_model_info = lambda *args, **kwargs: _test_model_info()
    loop._stale_session_step_output = AsyncMock(return_value=None)
    return loop


@pytest.mark.asyncio
async def test_hard_profile_turn_rejects_direct_call_tool_and_search_outside_profile() -> None:
    llm = _ScriptedLLM(
        [
            _call("direct-delete", OUT_OF_PROFILE, {}),
            _call("wrapped-delete", "call_tool", {"tool": OUT_OF_PROFILE, "arguments": {}}),
            _call("search", "search_tools", {"query": "date time"}),
            _call("delegate", "delegate", {"task": "Delete the notes."}),
            _call("read", IN_PROFILE, {}),
        ]
    )
    router = _RecordingRouter()

    output = await _loop(llm, router).run_step(_turn(StepProfileMode.HARD))

    assert output is not None and output.error is None, output
    for call_id, tool in (("direct-delete", OUT_OF_PROFILE), ("wrapped-delete", OUT_OF_PROFILE)):
        result = llm.results[call_id]
        assert result["reason"] == TOOL_NOT_IN_PROFILE, (call_id, result)
        assert tool in result["message"]
    assert llm.results["delegate"]["reason"] == TOOL_NOT_IN_PROFILE
    found = {match["tool_id"] for match in llm.results["search"]["matches"]}
    assert f"builtin:{OUT_OF_PROFILE}" not in found
    assert [name for name, _ in router.executed] == [IN_PROFILE]
    assert router.executed[0][1] is not None  # the router got the hard scope
    assert all(OUT_OF_PROFILE not in names and "delegate" not in names for names in llm.tool_names)


@pytest.mark.parametrize("mode", [StepProfileMode.HARD, StepProfileMode.SOFT])
def test_program_plan_offers_nested_calls_only_inside_a_hard_profile(
    mode: StepProfileMode,
) -> None:
    ctx = _turn(mode)
    ctx.session.conversation_id = "conversation-enforce"
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())

    _binding, plan = loop._build_program_runtime_context(
        ctx,
        ToolCall(call_id="program-1", name="python_execute", arguments={"code": "pass"}),
        ctx.tool_registry,
        SimpleNamespace(executor_id="executor-1", executor_instance_id="instance-1"),
    )

    planned = {entry.tool_id for entry in plan.tools}
    assert f"builtin:{IN_PROFILE}" in planned
    assert (f"builtin:{OUT_OF_PROFILE}" in planned) == (mode == StepProfileMode.SOFT)


@pytest.mark.asyncio
async def test_soft_profile_turn_keeps_other_tools_discoverable_and_callable() -> None:
    llm = _ScriptedLLM(
        [
            _call("search", "search_tools", {"query": "date arithmetic"}),
            _call("wrapped-delete", "call_tool", {"tool": OUT_OF_PROFILE, "arguments": {}}),
        ]
    )
    router = _RecordingRouter()

    output = await _loop(llm, router).run_step(_turn(StepProfileMode.SOFT))

    assert output is not None and output.error is None, output
    found = {match["tool_id"] for match in llm.results["search"]["matches"]}
    assert f"builtin:{OUT_OF_PROFILE}" in found
    assert [name for name, _ in router.executed] == [OUT_OF_PROFILE]
    assert router.executed[0][1] is None  # soft mode adds no dispatch limit
    assert all(OUT_OF_PROFILE not in names for names in llm.tool_names)
    assert all(IN_PROFILE in names for names in llm.tool_names)


@pytest.mark.asyncio
async def test_skill_activation_never_widens_an_enclosing_hard_boundary() -> None:
    from cognis.models.tool import ToolSource
    from tests.unit.test_tool_exposure_parity import _FAMILIES
    from tests.unit.test_tool_exposure_parity import _loop as _exposure_loop

    activated = ToolDefinition(
        name="mcp_notes__purge",
        description="Purge notes",
        parameters={"type": "object", "properties": {}},
        read_only=False,
        source=ToolSource(
            type="local_mcp", server_id="notes", server_name="notes", raw_tool_name="purge"
        ),
    )
    model_info, contract = _FAMILIES["openai_responses"]
    contain = _profiles(_stored("contain", StepProfileMode.HARD, [IN_PROFILE]))
    loop = _exposure_loop(contract, contain)

    async def searchable(task_profile_id: str | None) -> set[str]:
        ctx = _turn(StepProfileMode.SOFT)
        ctx.step_definition = _step(step_profile_id="system:general-task")
        ctx.tool_registry = _registry(READ_NOTES, activated)
        ctx.task_step_profile_id = task_profile_id
        await loop._resolve_turn_tool_profile(ctx)
        result = await loop.prepare_auxiliary_tools(
            ctx,
            model=model_info.model_id,
            provider_id="provider",
            model_info=model_info,
            controller_tool_schemas=[],
            authorized_deferred_controller_tools=[],
            promoted_tool_ids=set(),
            activated_tool_ids={stable_tool_id(activated)},
        )
        return {stable_tool_id(tool) for tool in result[4]}

    assert stable_tool_id(activated) in await searchable(None)
    assert stable_tool_id(activated) not in await searchable("contain")


@pytest.mark.asyncio
async def test_dispatch_outside_a_model_cycle_uses_the_current_stored_profile(tmp_path) -> None:
    """Deterministic steps and recovery replays must not use an older snapshot."""

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from cognis.api.models import StepProfileCreateRequest
    from cognis.bootstrap import run_schema_bootstrap
    from cognis.core.management_access import ManagementActor
    from cognis.core.step_profile_management import StepProfileManagement
    from cognis.store.queries import create_user
    from cognis.store.step_profiles import seed_step_profiles

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/dispatch.db")
    try:
        await run_schema_bootstrap(engine)
        factory = async_sessionmaker(engine)
        async with factory() as session:
            await create_user(session, email=OWNER, name="Owner", role="admin", password_hash="x")
            await seed_step_profiles(session)
            await session.commit()
        loop = _loop(_ScriptedLLM([]), _RecordingRouter())
        loop._step_profile_registry = await StepProfileRegistry.from_session_factory(factory)
        loop.providers = SimpleNamespace(executor=None)
        loop.session_manager = SimpleNamespace(session_factory=None)
        # Another replica creates the task's hard profile after this one loaded.
        await StepProfileManagement(
            factory, await StepProfileRegistry.from_session_factory(factory)
        ).mutate(
            ManagementActor(OWNER, "admin"),
            "create",
            "contain",
            StepProfileCreateRequest(
                profile_id="contain",
                name="Contain",
                mode="hard",
                config={"tool_overrides": {"include": [IN_PROFILE]}},
            ),
        )

        def task_step() -> StepContext:
            ctx = _turn(StepProfileMode.SOFT)
            ctx.step_definition = _step()
            ctx.task_step_profile_id = "contain"
            return ctx

        rejected = await loop.execute_controller_tool(
            task_step(), ToolCall(call_id="det-1", name=OUT_OF_PROFILE, arguments={})
        )
        admitted = await loop.execute_controller_tool(
            task_step(), ToolCall(call_id="det-2", name=IN_PROFILE, arguments={})
        )
    finally:
        await engine.dispose()

    # The stub router applies the scope it receives exactly like ToolRouter.execute.
    assert rejected.is_error and rejected.output == "router-rejected"
    assert not admitted.is_error, admitted.output
    assert [name for name, _ in loop.tool_router.executed] == [IN_PROFILE]
    assert loop.tool_router.executed[0][1] is not None


@pytest.mark.parametrize("profile_exists", [True, False])
def test_task_step_chat_keeps_its_step_profile_or_refuses_to_run(profile_exists: bool) -> None:
    """A continuation never runs without the hard profile its step had."""

    from cognis.core.agent_loop import direct_chat_inference_contract

    stored = [_stored("contain", StepProfileMode.HARD, [IN_PROFILE])] if profile_exists else []
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profiles(*stored)
    platform_data = {"forked_from": "task_step", "step_profile_id": "contain"}
    ctx = _turn(StepProfileMode.SOFT)
    ctx.step_definition, _surface = direct_chat_inference_contract(platform_data)
    ctx.conversation = ctx.conversation.model_copy(
        update={"context": ConversationContext(type="web", platform_data=platform_data)}
    )

    if not profile_exists:
        # Deleted after (or while) the chat was forked: refuse, do not widen.
        with pytest.raises(StepProfileUnavailableError, match="contain.*task step chat"):
            loop._tool_profile(ctx)
        return
    scope = loop._tool_scope(ctx)
    assert scope is not None
    assert scope.admits(READ_NOTES) and not scope.admits(DELETE_NOTES)
