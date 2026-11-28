"""Byte-for-byte parity of the model-facing tool surface.

The golden file was recorded from ``origin/main`` 1ce95a7b8, before tool
exposure moved from code constants into stored step profiles. It holds, for
representative execution contexts and model families, the exact provider
tool array (order and JSON bytes), alias maps, visible and search-only tool
IDs, request kwargs and the discovery inventory. A difference here changes
the cached prompt prefix of every affected turn.

Regenerate only for an intended exposure change:
``COGNIS_UPDATE_EXPOSURE_GOLDEN=1 uv run pytest tests/unit/test_tool_exposure_parity.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.api.runtime_support import static_tool_definitions
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import (
    CHAT_POLICY,
    CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
    DELEGATION_POLICY,
    DIRECT_CHAT_DELEGATION_POLICY,
    SECONDARY_AGENT_DELEGATION_POLICY,
    WORKFLOW_POLICY,
    AgentLoop,
    PauseWaiter,
    SessionLock,
    StepContext,
    _delegated_system_builtin_tool_ids,
    direct_chat_inference_contract,
)
from cognis.core.external_managed_policy import (
    filter_external_controller_schemas,
    filter_external_tool_definitions,
)
from cognis.core.forked_children import FORK_ORIGIN_KEY
from cognis.core.orchestration_policy import OrchestrationMode
from cognis.core.step_profiles import StepProfileRegistry
from cognis.core.tool_exposure import LLMApiMode, ToolDiscoveryMode, ToolExposureContract
from cognis.executor.tool_definitions_runtime import executor_tool_definitions
from cognis.models.agent import AgentDefinition
from cognis.models.config import ModelInfo
from cognis.models.session import ConversationContext, ConversationModel
from cognis.models.tool import (
    ToolCapability,
    ToolDefinition,
    ToolSource,
    stable_tool_id,
    tool_provider_exposure_schema,
)
from cognis.models.workflow import (
    StepDefinition,
    StepProfileConfig,
    StepProfileMode,
    StepToolOverrides,
)
from cognis.providers.memory.policy import MemoryRuntimePolicy
from cognis.store.database import create_engine, create_session_factory
from cognis.tools.executor.browser.definitions import browser_tool_definitions
from cognis.tools.executor.document import ARTIFACT_PUBLISH_TOOL, DOCUMENT_GENERATE_TOOL
from cognis.tools.executor.officecli.definitions import office_tool_definitions
from cognis.tools.executor.web.definitions import web_tool_definitions
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_loop import (
    _FakeContextAssembler,
    _NoopEventBus,
    _NoopGuardrails,
    _NoopRememberQueue,
    _NoopSessionCache,
    _NoopSessionManager,
    _SessionStub,
)

GOLDEN = Path(__file__).parent.parent / "fixtures" / "tool_exposure_parity.json"
OWNER = "owner@example.com"


def _external_tools() -> list[ToolDefinition]:
    def mcp(name: str, *, read_only: bool, source: str = "local_mcp") -> ToolDefinition:
        server = "notes" if source == "local_mcp" else "intaris-files"
        return ToolDefinition(
            name=f"mcp_{server.replace('-', '_')}__{name}",
            description=f"{name} from {server}",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            read_only=read_only,
            source=ToolSource(
                type=source, server_id=server, server_name=server, raw_tool_name=name
            ),
        )

    skill = ToolDefinition(
        name="skill_weather__forecast",
        description="Forecast from a skill.",
        parameters={"type": "object", "properties": {"city": {"type": "string"}}},
        read_only=True,
        source=ToolSource(type="skill", skill_id="weather", raw_tool_name="forecast"),
    )
    return [
        mcp("search_notes", read_only=True),
        mcp("create_note", read_only=False),
        mcp("delete_note", read_only=False),
        mcp("list_files", read_only=True, source="intaris_mcp"),
        skill,
    ]


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    seen: set[str] = set()
    for tool in [
        *static_tool_definitions(knowledgebase_enabled=True),
        *executor_tool_definitions(),
        *browser_tool_definitions(),
        ARTIFACT_PUBLISH_TOOL,
        DOCUMENT_GENERATE_TOOL,
        *office_tool_definitions(),
        *web_tool_definitions(["direct", "tavily"]),
        *_external_tools(),
    ]:
        if tool.name not in seen:
            seen.add(tool.name)
            registry.register(RegisteredTool(definition=tool))
    return registry


def _memory_policy() -> MemoryRuntimePolicy:
    return MemoryRuntimePolicy(
        backend_id="mnemory",
        enabled=True,
        bootstrap_instructions=True,
        bootstrap_core=True,
        auto_recall=True,
        auto_remember=False,
        tools_enabled=True,
        instructions=None,
        policy_fingerprint="parity",
    )


def _agent(tools: dict[str, Any] | None = None, **fields: Any) -> AgentDefinition:
    return AgentDefinition(
        agent_id=fields.pop("agent_id", "agent-parity"),
        owner_email=OWNER,
        name=fields.pop("name", "Parity"),
        tools=tools if tools is not None else {},
        **fields,
    )


def _conversation(kind: str, platform_data: dict[str, Any] | None = None) -> ConversationModel:
    return ConversationModel(
        conversation_id=f"conv-{kind}",
        user_email=OWNER,
        agent_id="agent-parity",
        context=ConversationContext(type=kind, platform_data=platform_data or {}),
    )


def _session(
    *, parent: str | None = None, delegation_metadata: dict[str, Any] | None = None
) -> _SessionStub:
    return _SessionStub(
        session_id="session-parity",
        intaris_session_id="session-parity",
        mnemory_session_id=None,
        user_email=OWNER,
        agent_id="agent-parity",
        parent_session_id=parent,
        delegation_metadata=delegation_metadata or {},
    )


def _direct(
    conversation: ConversationModel, agent: AgentDefinition, registry: ToolRegistry
) -> StepContext:
    step, surface = direct_chat_inference_contract(
        conversation.context.platform_data or {}, "Hello."
    )
    return StepContext(
        step_definition=step,
        session=_session(),
        conversation=conversation,
        agent=agent,
        policy=CHAT_POLICY,
        controller_tool_surface=surface,
        interaction_mode="step_requests",
        orchestration_mode=OrchestrationMode.FULL,
        tool_registry=registry,
        memory_policy=_memory_policy(),
    )


def _task_step(step: StepDefinition, registry: ToolRegistry) -> StepContext:
    return StepContext(
        step_definition=step,
        session=_session(),
        conversation=_conversation("task"),
        agent=_agent({"tool_groups": ["filesystem", "development"]}),
        task_id="task-parity",
        step_run_id="step-run-parity",
        policy=WORKFLOW_POLICY,
        interaction_mode="step_requests",
        orchestration_mode=OrchestrationMode.FULL,
        tool_registry=registry,
        memory_policy=_memory_policy(),
    )


def _contexts() -> dict[str, StepContext]:
    registry = _registry()
    grouped = _agent({"tool_groups": ["filesystem", "shell", "web"]})
    secondary = _agent(
        {"builtin_tools": ["read", "grep", "glob", "web_fetch", "web_search"]},
        agent_id="system:explore",
        name="Explore",
        agent_type="secondary",
        is_system=True,
    )
    channel_snapshot = {
        "tool_ids": [
            "builtin:web_search",
            "builtin:get_current_datetime",
            "builtin:memory_search",
            "builtin:agent_conversation_send_controller",
            "builtin:agent_conversation_complete",
        ],
        "explicit_tool_allowlist": [
            "builtin:web_search",
            "builtin:get_current_datetime",
            "builtin:memory_search",
            "builtin:agent_conversation_send_controller",
            "builtin:agent_conversation_complete",
        ],
        "memory_search_safety_permitted": True,
    }
    return {
        "main_chat": _direct(_conversation("web"), grouped, registry),
        "main_chat_ungrouped_agent": _direct(_conversation("web"), _agent(), registry),
        "task_control_chat": _direct(
            _conversation("web", {"kind": "task_control", "task_id": "task-parity"}),
            grouped,
            registry,
        ),
        "task_step_continuation_chat": _direct(
            _conversation(
                "web", {"forked_from": "task_step", "step_profile_id": "system:research"}
            ),
            grouped,
            registry,
        ),
        "managed_agent_conversation": _direct(
            _conversation("agent_work", {"managed_depth": 1, "managed_depth_limit": 3}),
            grouped,
            registry,
        ),
        "signal_channel_conversation": _direct(_conversation("signal"), grouped, registry),
        "managed_channel_child": _direct(
            _conversation(
                "agent_work",
                {
                    "managed_conversation_kind": "channel",
                    "managed_creation_policy_snapshot": channel_snapshot,
                    "managed_depth": 1,
                },
            ),
            grouped,
            registry,
        ),
        "task_step_general": _task_step(
            StepDefinition(
                name="execute",
                type="run",
                prompt="Do it.",
                allow_questions=True,
                step_profile_id="system:general-task",
            ),
            registry,
        ),
        "task_step_general_hard": _task_step(
            StepDefinition(
                name="select_coffee",
                type="run",
                prompt="Pick.",
                step_profile_id="system:general-task",
                step_profile_mode=StepProfileMode.HARD,
            ),
            registry,
        ),
        "task_step_coding": _task_step(
            StepDefinition(
                name="implement", type="run", prompt="Code.", step_profile_id="system:coding"
            ),
            registry,
        ),
        "task_step_unprofiled": _task_step(
            StepDefinition(name="work", type="run", prompt="Work."), registry
        ),
        "task_step_inline_hard": _task_step(
            StepDefinition(
                name="checkout",
                type="run",
                prompt="Check out.",
                step_profile_id="system:direct-default",
                step_profile_mode=StepProfileMode.HARD,
                step_profile=StepProfileConfig(
                    tool_overrides=StepToolOverrides(
                        include=[
                            "builtin:browser_open",
                            "builtin:browser_click",
                            "builtin:browser_snapshot",
                            "builtin:request_auth_challenge",
                        ]
                    ),
                ),
            ),
            registry,
        ),
        "task_step_inline_matrix": _task_step(
            StepDefinition(
                name="review",
                type="run",
                prompt="Review.",
                step_profile_id="system:review",
                step_profile=StepProfileConfig(
                    matrix={"shell": [ToolCapability.WRITE]},
                    tool_overrides=StepToolOverrides(
                        include=["mcp:notes:search_notes"], exclude=["web_fetch"]
                    ),
                ),
            ),
            registry,
        ),
        "delegate_child": StepContext(
            step_definition=StepDefinition(
                name="delegation", type="run", prompt="Help.", require_deliverable=False
            ),
            session=_session(parent="session-parent"),
            conversation=_conversation("web"),
            agent=grouped,
            policy=DELEGATION_POLICY,
            orchestration_mode=OrchestrationMode.NONE,
            tool_registry=registry,
            memory_policy=_memory_policy(),
        ),
        "forked_child": StepContext(
            step_definition=direct_chat_inference_contract({}, "Side thread.")[0],
            session=_session(
                parent="session-parent",
                delegation_metadata={
                    FORK_ORIGIN_KEY: {
                        "source_session_id": "session-parent",
                        "source_intaris_session_id": "session-parent",
                        "through_seq": 42,
                    }
                },
            ),
            conversation=_conversation("web"),
            agent=grouped,
            policy=DIRECT_CHAT_DELEGATION_POLICY,
            controller_tool_surface=CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
            orchestration_mode=OrchestrationMode.NONE,
            tool_registry=registry,
            memory_policy=_memory_policy(),
        ),
        "system_secondary_child": StepContext(
            step_definition=StepDefinition(
                name="delegation",
                type="run",
                prompt="Explore.",
                require_deliverable=False,
                step_profile_mode=StepProfileMode.HARD,
                step_profile=StepProfileConfig(
                    tool_overrides=StepToolOverrides(
                        include=_delegated_system_builtin_tool_ids(secondary, registry)
                    ),
                    allow_tool_search=True,
                ),
            ),
            session=_session(parent="session-parent"),
            conversation=_conversation("web"),
            agent=secondary,
            policy=SECONDARY_AGENT_DELEGATION_POLICY,
            orchestration_mode=OrchestrationMode.NONE,
            tool_registry=registry,
        ),
    }


_FAMILIES: dict[str, tuple[ModelInfo, ToolExposureContract]] = {
    "openai_responses": (
        ModelInfo(
            model_id="gpt-5.1",
            supports_responses_api=True,
            supports_parallel_tools=True,
            supports_openai_apply_patch=True,
        ),
        ToolExposureContract(
            llm_api=LLMApiMode.RESPONSES, discovery_mode=ToolDiscoveryMode.CONTROLLER_SEARCH
        ),
    ),
    "anthropic": (
        ModelInfo(
            model_id="claude-sonnet-4-5",
            supports_prompt_caching=True,
            supports_tool_search=True,
            supports_native_tool_search=True,
            supports_defer_loading=True,
            supports_pause_turn=True,
        ),
        ToolExposureContract(
            llm_api=LLMApiMode.CHAT_COMPLETIONS,
            discovery_mode=ToolDiscoveryMode.ANTHROPIC_NATIVE_SEARCH,
            anthropic_schema_compatible=True,
            anthropic_native_tool_search=True,
        ),
    ),
    "generic_capped": (
        ModelInfo(model_id="qwen3-coder", max_tools=48),
        ToolExposureContract(
            llm_api=LLMApiMode.CHAT_COMPLETIONS,
            discovery_mode=ToolDiscoveryMode.CONTROLLER_SEARCH,
        ),
    ),
}


def _loop(contract: ToolExposureContract, registry: StepProfileRegistry | None) -> AgentLoop:
    async def resolve_tool_exposure_contract(**kwargs: Any) -> ToolExposureContract:
        if kwargs.get("allow_tool_search") is False:
            return ToolExposureContract(
                llm_api=contract.llm_api, discovery_mode=ToolDiscoveryMode.NONE
            )
        return contract

    loop = AgentLoop(
        providers=SimpleNamespace(
            llm=SimpleNamespace(resolve_tool_exposure_contract=resolve_tool_exposure_contract),
            guardrails=_NoopGuardrails(),
        ),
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
    loop._stale_session_step_output = AsyncMock(return_value=None)
    return loop


def _schema_digest(schema: dict[str, Any]) -> str:
    # Key order is part of the provider payload: never sort keys here.
    encoded = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def _schema_name(schema: dict[str, Any]) -> str:
    function = schema.get("function")
    if isinstance(function, dict):
        return str(function.get("name"))
    return str(schema.get("name") or schema.get("type"))


async def _exposure_record(
    ctx: StepContext,
    family: str,
    schemas: dict[str, dict[str, Any]],
    registry: StepProfileRegistry | None = None,
) -> dict[str, Any]:
    model_info, contract = _FAMILIES[family]
    loop = _loop(contract, registry)
    # Same order as turn entry and prepare_handoff_inference: resolve the turn's
    # profile (refreshing the store snapshot), then build the exposure.
    await loop._resolve_turn_tool_profile(ctx)
    controller = loop._build_controller_tool_exposure(ctx)
    memory_enabled = bool(ctx.memory_policy and ctx.memory_policy.enabled)
    context = ctx.conversation.context
    (
        exposure,
        resolved_contract,
        _profile,
        allow_tool_search,
        searchable,
        _candidates,
        default_visible,
    ) = await loop.prepare_auxiliary_tools(
        ctx,
        model=model_info.model_id,
        provider_id="parity-provider",
        model_info=model_info,
        controller_tool_schemas=filter_external_controller_schemas(
            controller.schemas, context=context, memory_backend_configured=memory_enabled
        ),
        authorized_deferred_controller_tools=filter_external_tool_definitions(
            controller.deferred_definitions,
            context=context,
            memory_backend_configured=memory_enabled,
        ),
        promoted_tool_ids=set(),
        activated_tool_ids=loop._get_initial_activated_tool_ids(ctx),
    )
    exposure.alias_map.update(controller.alias_map)
    protocol = loop._introspection_tools(ctx, searchable, controller_tool_schemas=exposure.tools)
    tools = []
    for schema in exposure.tools:
        digest = _schema_digest(schema)
        schemas[digest] = schema
        tools.append(f"{_schema_name(schema)}:{digest}")
    return {
        "tools": tools,
        "alias_map": dict(sorted(exposure.alias_map.items())),
        "argument_alias_map": exposure.argument_alias_map,
        "request_kwargs": exposure.request_kwargs,
        "strategy": exposure.debug_metadata.get("strategy"),
        "llm_api": str(resolved_contract.llm_api),
        "allow_tool_search": allow_tool_search,
        "visible_tool_ids": sorted(exposure.visible_tool_ids),
        "hidden_searchable_tool_ids": sorted(exposure.hidden_searchable_tool_ids),
        "default_visible_tool_ids": sorted(default_visible),
        # Discovery order breaks search ties; describe_tool returns both the
        # provider schema and the authoritative input schema of a definition.
        "protocol_tools": [
            f"{stable_tool_id(tool)}:"
            + _schema_digest(
                {
                    "definition": tool.model_dump(mode="json"),
                    "schema": tool_provider_exposure_schema(tool),
                }
            )
            for tool in protocol
        ],
        "searchable_tool_ids": [stable_tool_id(tool) for tool in searchable],
    }


@pytest.mark.asyncio
async def test_tool_exposure_matches_recorded_golden() -> None:
    schemas: dict[str, dict[str, Any]] = {}
    cases: dict[str, dict[str, Any]] = {}
    for family in _FAMILIES:
        for name, ctx in _contexts().items():
            cases[f"{name}/{family}"] = await _exposure_record(ctx, family, schemas)
    if os.environ.get("COGNIS_UPDATE_EXPOSURE_GOLDEN") == "1":
        # One schema per line and one case per line keep the fixture small and diffable.
        schema_lines = [
            f"  {json.dumps(key)}: {json.dumps(schemas[key], ensure_ascii=False)}"
            for key in sorted(schemas)
        ]
        case_lines = [
            f"  {json.dumps(key)}: {json.dumps(cases[key], ensure_ascii=False)}"
            for key in sorted(cases)
        ]
        GOLDEN.write_text(
            '{\n "schemas": {\n'
            + ",\n".join(schema_lines)
            + '\n },\n "cases": {\n'
            + ",\n".join(case_lines)
            + "\n }\n}\n",
            encoding="utf-8",
        )
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    # Recorded schemas are content addressed by their exact serialized bytes.
    assert all(_schema_digest(schema) == key for key, schema in golden["schemas"].items())
    assert sorted(cases) == sorted(golden["cases"])
    for key, record in cases.items():
        assert record == golden["cases"][key], key


@pytest.mark.asyncio
async def test_bootstrapped_profile_store_reproduces_recorded_golden(tmp_path: Path) -> None:
    """Profiles read back from the seeded table expose exactly the recorded surface."""

    from cognis.store.step_profiles import seed_step_profiles

    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/profiles.db")
    await run_schema_bootstrap(engine)
    factory = create_session_factory(engine)
    async with factory() as session:
        await seed_step_profiles(session)
        await session.commit()
    registry = await StepProfileRegistry.from_session_factory(factory)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]
    schemas: dict[str, dict[str, Any]] = {}
    try:
        for family in _FAMILIES:
            for name, ctx in _contexts().items():
                record = await _exposure_record(ctx, family, schemas, registry)
                assert record == golden[f"{name}/{family}"], f"{name}/{family}"
    finally:
        await engine.dispose()
