"""Stored step profiles as seen by real agent turns."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognis.api.models import StepProfileUpdateRequest
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import (
    CHAT_POLICY,
    AgentLoop,
    PauseWaiter,
    SessionLock,
    StepContext,
    direct_chat_inference_contract,
)
from cognis.core.management_access import ManagementActor
from cognis.core.step_profile_management import StepProfileManagement
from cognis.core.step_profiles import (
    DIRECT_DEFAULT_PROFILE_ID,
    SEED_STEP_PROFILES,
    StepProfileRegistry,
)
from cognis.executor.tool_definitions_runtime import executor_tool_definitions
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext, ConversationModel
from cognis.models.tool import ToolCapability, ToolDefinition, ToolSource, stable_tool_id
from cognis.models.workflow import StepDefinition, StepProfileConfig, StepProfileMode
from cognis.store.queries import create_user
from cognis.store.step_profiles import seed_step_profiles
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

ADMIN = "admin@example.com"


class _CapturingLLM(_SingleTextLLM):
    def __init__(self) -> None:
        self.tool_names: list[list[str]] = []

    async def stream_generate(self, messages: list[dict[str, Any]], tools=None, **_: Any):
        del messages
        self.tool_names.append(
            [schema["function"]["name"] for schema in tools or [] if "function" in schema]
        )
        yield {"choices": [{"delta": {"content": "Done."}}]}


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in executor_tool_definitions():
        if tool.name in {"bash", "read", "grep"}:
            registry.register(RegisteredTool(definition=tool))
    return registry


def _direct_chat(registry: ToolRegistry) -> StepContext:
    step, surface = direct_chat_inference_contract({}, "Hello.")
    return StepContext(
        step_definition=step,
        session=_SessionStub(
            session_id="session-runtime",
            intaris_session_id="session-runtime",
            mnemory_session_id=None,
            user_email=ADMIN,
            agent_id="agent-runtime",
        ),
        conversation=ConversationModel(
            conversation_id="conversation-runtime",
            user_email=ADMIN,
            agent_id="agent-runtime",
            context=ConversationContext(type="web"),
        ),
        agent=AgentDefinition(agent_id="agent-runtime", owner_email=ADMIN, name="Runtime"),
        policy=CHAT_POLICY,
        controller_tool_surface=surface,
        tool_registry=registry,
    )


def _loop(llm: _CapturingLLM, registry: StepProfileRegistry | None) -> AgentLoop:
    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=_NoopGuardrails()),
        context_assembler=_FakeContextAssembler(),
        tool_router=SimpleNamespace(),
        session_manager=_NoopSessionManager(),
        session_cache=_NoopSessionCache(),
        compaction_strategy=SimpleNamespace(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
        step_profile_registry=registry,
    )
    loop._get_model_info = lambda *args, **kwargs: _test_model_info()
    loop._stale_session_step_output = AsyncMock(return_value=None)
    return loop


@pytest.mark.asyncio
async def test_next_turn_uses_a_profile_edited_through_another_replica(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/runtime.db")
    try:
        await run_schema_bootstrap(engine)
        factory = async_sessionmaker(engine)
        async with factory() as session:
            await create_user(session, email=ADMIN, name="Admin", role="admin", password_hash="x")
            await seed_step_profiles(session)
            await session.commit()
        llm = _CapturingLLM()
        loop = _loop(llm, await StepProfileRegistry.from_session_factory(factory))
        other_replica = StepProfileManagement(
            factory, await StepProfileRegistry.from_session_factory(factory)
        )
        tools = _registry()

        await loop.run_step(_direct_chat(tools))
        seed = SEED_STEP_PROFILES[DIRECT_DEFAULT_PROFILE_ID].config.model_dump(mode="json")
        seed["tool_overrides"]["include"].append("bash")
        await other_replica.mutate(
            ManagementActor(ADMIN, "admin"),
            "update",
            DIRECT_DEFAULT_PROFILE_ID,
            StepProfileUpdateRequest(name="Direct default", mode="soft", config=seed),
        )
        await loop.run_step(_direct_chat(tools))
    finally:
        await engine.dispose()

    first_turn, second_turn = llm.tool_names[0], llm.tool_names[-1]
    assert "read" in first_turn and "bash" not in first_turn
    assert "bash" in second_turn


@pytest.mark.asyncio
async def test_an_excluded_tool_stays_out_even_after_skill_activation() -> None:
    """Skill-tool activation and the inventory read the same stored profile."""

    linked = ToolDefinition(
        name="mcp_notes__search",
        description="Search notes",
        parameters={"type": "object", "properties": {}},
        read_only=True,
        source=ToolSource(
            type="local_mcp", server_id="notes", server_name="notes", raw_tool_name="search"
        ),
    )
    tools = ToolRegistry()
    tools.register(RegisteredTool(definition=linked))
    seed = SEED_STEP_PROFILES[DIRECT_DEFAULT_PROFILE_ID]
    excluding = seed.config.model_copy(
        update={
            "tool_overrides": seed.config.tool_overrides.model_copy(
                update={"exclude": [*seed.config.tool_overrides.exclude, stable_tool_id(linked)]}
            )
        }
    )
    registry = StepProfileRegistry(
        definitions=[
            *[d for d in SEED_STEP_PROFILES.values() if d.profile_id != seed.profile_id],
            seed.__class__(
                profile_id=seed.profile_id,
                name=seed.name,
                mode=seed.mode,
                config=excluding,
                is_system=True,
                customized=True,
            ),
        ]
    )
    loop = _loop(_CapturingLLM(), registry)
    ctx = _direct_chat(tools)

    assert loop._canonicalize_skill_tool_ids(ctx, {stable_tool_id(linked)}) == set()


@pytest.mark.asyncio
async def test_classifier_activation_never_activates_or_announces_an_excluded_tool() -> None:
    linked = ToolDefinition(
        name="mcp_notes__search",
        description="Search notes",
        parameters={"type": "object", "properties": {}},
        read_only=True,
        source=ToolSource(
            type="local_mcp", server_id="notes", server_name="notes", raw_tool_name="search"
        ),
    )
    tools = ToolRegistry()
    tools.register(RegisteredTool(definition=linked))
    tool_id = stable_tool_id(linked)
    loop = _loop(_CapturingLLM(), None)

    async def accept_every_candidate(ctx, *, activation, candidate_tools):
        del ctx, activation
        return {stable_tool_id(tool) for tool in candidate_tools}

    loop._classify_skill_activation_tool_ids = accept_every_candidate

    async def activate(persisted_group: str | None) -> tuple[set[str], str]:
        ctx = _direct_chat(tools)
        ctx.step_definition = StepDefinition(
            name="work",
            type="run",
            prompt="",
            step_profile_mode=StepProfileMode.HARD,
            # Selects the heuristic web/read classification of the tool, but
            # never exposes it directly, so it is an activation candidate.
            step_profile=StepProfileConfig(
                matrix={"web": [ToolCapability.READ]}, deferred=["source:local_mcp"]
            ),
        )
        if persisted_group is not None:
            ctx.classified_tool_definitions = {
                tool_id: linked.model_copy(update={"profile_group": persisted_group})
            }
        activated: set[str] = set()
        result = await loop._apply_skill_activation(
            ctx,
            metadata={"skill_activation": {"skill_id": "notes-skill", "name": "Notes"}},
            promoted_tool_ids=set(),
            activated_tool_ids=activated,
        )
        return activated, (result.notice or "") if result is not None else ""

    activated, notice = await activate(None)
    assert tool_id in activated and tool_id in notice
    activated, notice = await activate("shell")
    assert tool_id not in activated and tool_id not in notice


def test_activation_uses_the_persisted_classification_of_a_hard_profile() -> None:
    """A heuristic match never activates or announces a tool an admin override excludes."""

    linked = ToolDefinition(
        name="mcp_notes__search",
        description="Search notes",
        parameters={"type": "object", "properties": {}},
        read_only=True,
        source=ToolSource(
            type="local_mcp", server_id="notes", server_name="notes", raw_tool_name="search"
        ),
    )
    tools = ToolRegistry()
    tools.register(RegisteredTool(definition=linked))
    loop = _loop(_CapturingLLM(), None)
    ctx = _direct_chat(tools)
    ctx.step_definition = StepDefinition(
        name="work",
        type="run",
        prompt="",
        step_profile_mode=StepProfileMode.HARD,
        # The heuristic classifies this MCP search tool as web/read.
        step_profile=StepProfileConfig(matrix={"web": [ToolCapability.READ]}),
    )
    tool_id = stable_tool_id(linked)

    assert loop._canonicalize_skill_tool_ids(ctx, {tool_id}) == {tool_id}
    # The turn's persisted classification moves it out of the profile's matrix.
    ctx.classified_tool_definitions = {
        tool_id: linked.model_copy(update={"profile_group": "shell"})
    }
    assert loop._canonicalize_skill_tool_ids(ctx, {tool_id}) == set()
