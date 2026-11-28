"""Stage 36 schema overlay coverage:

- ``switch_executor`` uses a stable schema when >=2 executors are assigned,
  regardless of temporary availability.
- ``target_executor`` enum overlay only appears on executor-routed tools
  observed on >=2 per-call-routable executors.
- Controller-injected tools never carry ``target_executor``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, StepContext
from cognis.core.executor_pool import (
    ExecutorAvailability,
    ExecutorPool,
    ResolvedExecutorTarget,
)
from cognis.models.agent import AgentDefinition, AgentPermissions, AgentRuntimeProfile
from cognis.models.session import ConversationContext, ConversationModel
from cognis.models.tool import NativeToolDefinition as ToolDefinition
from cognis.models.tool import ToolSource
from cognis.models.workflow import StepDefinition
from cognis.tools.introspection import (
    audit_tool_descriptors,
    describe_available_tool,
    validate_available_tool_call,
)
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_agent_loop import _SessionStub


def _target(
    executor_id: str,
    *,
    is_primary: bool = True,
    state: ExecutorAvailability = ExecutorAvailability.USABLE,
    executor_type: str = "websocket",
    observed_tools: list[dict] | None = None,
) -> ResolvedExecutorTarget:
    return ResolvedExecutorTarget(
        executor_id=executor_id,
        executor_type=executor_type,
        is_primary=is_primary,
        selection_source="explicit",
        description=None,
        state=state,
        enabled_tools=["*"],
        observed_tool_names=frozenset(tool["name"] for tool in observed_tools or []),
    )


def _make_loop() -> AgentLoop:
    return AgentLoop.__new__(AgentLoop)


def _ctx(
    pool: ExecutorPool,
    *,
    active_executor_id: str | None = None,
    parent_session_id: str | None = None,
) -> StepContext:
    """Build a chat-policy workflow StepContext with the given executor pool."""
    return StepContext(
        step_definition=StepDefinition(name="step", type="run", prompt=""),
        session=_SessionStub(
            session_id="session-a",
            intaris_session_id="session-a",
            mnemory_session_id=None,
            user_email="user@example.com",
            agent_id="a",
            parent_session_id=parent_session_id,
        ),
        conversation=ConversationModel(
            conversation_id="conversation-a",
            user_email="user@example.com",
            agent_id="a",
            context=ConversationContext(type="web"),
        ),
        agent=AgentDefinition(
            agent_id="a",
            owner_email="user@example.com",
            name="Agent",
            permissions=AgentPermissions(),
        ),
        policy=CHAT_POLICY,
        interaction_mode="step_requests",
        controller_tool_surface="workflow",
        executor_pool=pool,
        active_executor_id=active_executor_id,
    )


# --------------------------------------------------------------------------
# switch_executor controller-tool exposure
# --------------------------------------------------------------------------


def _switch_tool(schemas: list[dict]) -> dict | None:
    for s in schemas:
        if s.get("function", {}).get("name") == "switch_executor":
            return s
    return None


def _profile_switch_tool(schemas: list[dict]) -> dict | None:
    for schema in schemas:
        if schema.get("function", {}).get("name") == "switch_agent_profile":
            return schema
    return None


def test_switch_executor_visible_with_one_usable() -> None:
    """A temporary outage must not remove the switching schema."""
    loop = _make_loop()
    # Stub the helpers used by _build_controller_tool_schemas
    loop._deliverable_owner_step_run_id = lambda c: None
    pool = ExecutorPool(
        primary=[
            _target("exec-a"),
            _target("exec-b", state=ExecutorAvailability.OFFLINE),
        ]
    )
    schemas = loop._build_controller_tool_schemas(_ctx(pool, active_executor_id="exec-a"))
    assert _switch_tool(schemas) is not None


def test_switch_agent_profile_hidden_without_switch_eligible_profiles() -> None:
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    ctx = _ctx(ExecutorPool(primary=[_target("exec-a")]))
    ctx.agent.agent_profiles = {
        "restricted": AgentRuntimeProfile(
            profile_id="restricted",
            description="User-selected only.",
        )
    }

    assert _profile_switch_tool(loop._build_controller_tool_schemas(ctx)) is None


def test_switch_agent_profile_schema_is_stable_and_requires_reason() -> None:
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    ctx = _ctx(ExecutorPool(primary=[_target("exec-a")]))
    ctx.agent.agent_profiles = {
        "developer": AgentRuntimeProfile(
            profile_id="developer",
            description="Normal implementation.",
            agent_switchable=True,
        ),
        "senior": AgentRuntimeProfile(
            profile_id="senior",
            description="Complex high-risk implementation.",
            agent_switchable=True,
        ),
    }

    first = _profile_switch_tool(loop._build_controller_tool_schemas(ctx))
    ctx.session.agent_profile_id = "senior"
    second = _profile_switch_tool(loop._build_controller_tool_schemas(ctx))

    assert first == second
    assert first is not None
    parameters = first["function"]["parameters"]
    assert parameters["required"] == ["profile_id", "reason"]
    assert "enum" not in parameters["properties"]["profile_id"]
    assert parameters["properties"]["reason"]["maxLength"] == 500


def test_switch_agent_profile_rejects_missing_or_blank_reason() -> None:
    loop = _make_loop()

    missing = loop._validate_controller_tool_arguments(
        "switch_agent_profile",
        {"profile_id": "senior"},
    )
    blank = loop._validate_controller_tool_arguments(
        "switch_agent_profile",
        {"profile_id": "senior", "reason": "   "},
    )

    assert missing is not None
    assert "reason" in " ".join([missing.message, *missing.errors])
    assert blank is not None
    assert "reason" in " ".join([blank.message, *blank.errors])


def test_switch_executor_visible_with_zero_usable() -> None:
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    pool = ExecutorPool(
        primary=[
            _target("exec-a", state=ExecutorAvailability.OFFLINE),
            _target("exec-b", state=ExecutorAvailability.OFFLINE),
        ]
    )
    schemas = loop._build_controller_tool_schemas(_ctx(pool))
    assert _switch_tool(schemas) is not None


def test_switch_executor_visible_with_two_usable() -> None:
    """Executor IDs belong in context, not in a changing schema enum."""
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    pool = ExecutorPool(
        primary=[_target("exec-a"), _target("exec-b")],
        additional=[_target("exec-add", is_primary=False)],
    )
    schemas = loop._build_controller_tool_schemas(_ctx(pool, active_executor_id="exec-a"))
    schema = _switch_tool(schemas)
    assert schema is not None
    assert "enum" not in schema["function"]["parameters"]["properties"]["executor_id"]


def test_switch_executor_schema_stable_across_availability_and_active_target() -> None:
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    online = ExecutorPool(primary=[_target("exec-a"), _target("exec-b")])
    offline = ExecutorPool(
        primary=[
            _target("exec-a", state=ExecutorAvailability.OFFLINE),
            _target("exec-b", state=ExecutorAvailability.OFFLINE),
        ]
    )
    first = _switch_tool(
        loop._build_controller_tool_schemas(_ctx(online, active_executor_id="exec-a"))
    )
    second = _switch_tool(
        loop._build_controller_tool_schemas(_ctx(offline, active_executor_id="exec-b"))
    )
    assert first is not None
    assert first == second


def test_switch_executor_hidden_with_one_assigned() -> None:
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    assert (
        _switch_tool(
            loop._build_controller_tool_schemas(_ctx(ExecutorPool(primary=[_target("exec-a")])))
        )
        is None
    )


def test_switch_executor_hidden_for_delegated_child_session() -> None:
    """Child sessions may switch routing locally but must not mutate the parent conversation."""
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    pool = ExecutorPool(primary=[_target("exec-a"), _target("exec-b")])

    schemas = loop._build_controller_tool_schemas(
        _ctx(pool, active_executor_id="exec-a", parent_session_id="sess-parent")
    )

    assert _switch_tool(schemas) is None


def test_child_executor_install_rejects_non_websocket_target() -> None:
    loop = _make_loop()
    ctx = SimpleNamespace(
        active_executor_id="exec-a",
        conversation=SimpleNamespace(active_executor_id="exec-a"),
    )

    ok = loop._install_active_executor_target(
        ctx,
        _target("exec-b", executor_type="local"),
        replacement_registry=None,
        update_conversation=False,
    )

    assert ok is False
    assert ctx.active_executor_id == "exec-a"
    assert ctx.conversation.active_executor_id == "exec-a"


def test_switch_executor_uses_canonical_schema_even_with_offline_assignments() -> None:
    from cognis.models.tool import tool_input_schema
    from cognis.tools.builtin.workflow import SWITCH_EXECUTOR_TOOL

    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    pool = ExecutorPool(
        primary=[_target("exec-a"), _target("exec-b")],
        additional=[
            _target("exec-add", is_primary=False),
            _target("exec-down", is_primary=False, state=ExecutorAvailability.OFFLINE),
        ],
    )
    schemas = loop._build_controller_tool_schemas(_ctx(pool))
    schema = _switch_tool(schemas)
    assert schema is not None
    assert schema["function"]["parameters"] == tool_input_schema(SWITCH_EXECUTOR_TOOL)


# --------------------------------------------------------------------------
# target_executor overlay on executor-routed tools
# --------------------------------------------------------------------------


def _build_registry_with_executor_tool(name: str = "bash") -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        RegisteredTool(
            definition=ToolDefinition(
                name=name,
                description="Run shell",
                parameters={
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
                source=ToolSource(type="executor"),
                category="shell",
            )
        )
    )
    return registry


def _exec_ctx(
    pool: ExecutorPool, registry: ToolRegistry, *, active_executor_id: str | None = None
) -> object:
    return SimpleNamespace(
        executor_pool=pool,
        tool_registry=registry,
        active_executor_id=active_executor_id,
    )


def test_target_executor_overlay_two_websocket_executors() -> None:
    loop = _make_loop()
    loop._get_tool_registry = lambda c: c.tool_registry
    pool = ExecutorPool(
        primary=[
            _target(
                "exec-a",
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
            _target(
                "exec-b",
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
        ]
    )
    registry = _build_registry_with_executor_tool("bash")
    schemas = loop._get_executor_tool_schemas(
        _exec_ctx(pool, registry, active_executor_id="exec-a")
    )
    bash = next(s for s in schemas if s["function"]["name"] == "bash")
    properties = bash["function"]["parameters"]["properties"]
    assert "target_executor" in properties
    assert properties["target_executor"]["enum"] == ["exec-a", "exec-b"]


def test_target_executor_effective_definition_drives_introspection_and_hash() -> None:
    loop = _make_loop()
    pool = ExecutorPool(
        primary=[
            _target(
                "exec-a",
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
            _target(
                "exec-b",
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
        ]
    )
    registry = _build_registry_with_executor_tool("bash")
    base = registry.get("bash").definition
    effective = loop._effective_inventory_tool_definitions(
        _exec_ctx(pool, registry, active_executor_id="exec-a"),
        [base],
    )

    described = describe_available_tool(effective, "bash")
    schema = described["descriptor"]["input_schema"]
    assert schema["properties"]["target_executor"]["enum"] == ["exec-a", "exec-b"]
    assert described["descriptor"]["schema_hash"] != base.descriptor.schema_hash
    assert (
        validate_available_tool_call(
            effective,
            "bash",
            {"command": "pwd", "target_executor": "exec-b"},
        )["valid"]
        is True
    )
    assert audit_tool_descriptors(effective) == []


def test_target_executor_overlay_single_executor_omitted() -> None:
    loop = _make_loop()
    loop._get_tool_registry = lambda c: c.tool_registry
    pool = ExecutorPool(
        primary=[
            _target(
                "exec-a",
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
        ]
    )
    registry = _build_registry_with_executor_tool("bash")
    schemas = loop._get_executor_tool_schemas(
        _exec_ctx(pool, registry, active_executor_id="exec-a")
    )
    bash = next(s for s in schemas if s["function"]["name"] == "bash")
    assert "target_executor" not in bash["function"]["parameters"]["properties"]


@pytest.mark.parametrize(
    "state", [ExecutorAvailability.OFFLINE, ExecutorAvailability.RECONFIGURING]
)
def test_target_executor_schema_stable_across_availability_changes(state) -> None:
    from cognis.core.executor_pool import tool_observed_on

    loop = _make_loop()
    registry = _build_registry_with_executor_tool("bash")
    first = _target("exec-a", observed_tools=[{"name": "bash"}])
    available = _target("exec-b", is_primary=False, observed_tools=[{"name": "bash"}])
    unavailable = _target(
        "exec-b", is_primary=False, state=state, observed_tools=[{"name": "bash"}]
    )
    definitions = [
        loop._effective_inventory_tool_definitions(
            _exec_ctx(
                ExecutorPool(primary=[first], additional=[second]),
                registry,
                active_executor_id="exec-a",
            ),
            [registry.get("bash").definition],
        )
        for second in (available, unavailable)
    ]
    before, after = [describe_available_tool(tools, "bash")["descriptor"] for tools in definitions]
    assert before["input_schema"] == after["input_schema"]
    assert before["schema_hash"] == after["schema_hash"]
    assert after["input_schema"]["properties"]["target_executor"]["enum"] == ["exec-a", "exec-b"]
    assert not validate_available_tool_call(
        definitions[1], "bash", {"command": "pwd", "target_executor": "exec-unassigned"}
    )["valid"]
    assert not tool_observed_on(unavailable, "bash"), "Routing still requires a usable target"
    assert tool_observed_on(unavailable, "bash", require_usable=False)


def test_target_executor_schema_does_not_advertise_disabled_target_tools() -> None:
    from dataclasses import replace

    loop = _make_loop()
    registry = _build_registry_with_executor_tool("bash")
    pool = ExecutorPool(
        primary=[_target("exec-a", observed_tools=[{"name": "bash"}])],
        additional=[
            replace(
                _target(
                    "exec-b",
                    is_primary=False,
                    state=ExecutorAvailability.OFFLINE,
                    observed_tools=[{"name": "bash"}],
                ),
                enabled_tools=["read"],
            )
        ],
    )
    effective = loop._effective_inventory_tool_definitions(
        _exec_ctx(pool, registry, active_executor_id="exec-a"),
        [registry.get("bash").definition],
    )
    assert (
        "target_executor"
        not in (
            describe_available_tool(effective, "bash")["descriptor"]["input_schema"]["properties"]
        )
    )


def test_target_executor_overlay_filters_in_process_additional() -> None:
    """Per-call routing only works for the active or websocket additionals."""
    loop = _make_loop()
    loop._get_tool_registry = lambda c: c.tool_registry
    pool = ExecutorPool(
        primary=[
            _target(
                "exec-active",
                executor_type="in_process",
                observed_tools=[{"name": "bash"}],
            ),
        ],
        additional=[
            _target(
                "exec-add-ws",
                is_primary=False,
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
            _target(
                "exec-add-ip",
                is_primary=False,
                executor_type="in_process",
                observed_tools=[{"name": "bash"}],
            ),
        ],
    )
    registry = _build_registry_with_executor_tool("bash")
    schemas = loop._get_executor_tool_schemas(
        _exec_ctx(pool, registry, active_executor_id="exec-active")
    )
    bash = next(s for s in schemas if s["function"]["name"] == "bash")
    enum_values = bash["function"]["parameters"]["properties"]["target_executor"]["enum"]
    # active (in_process) is reachable; additional websocket is reachable;
    # additional in_process is NOT.
    assert sorted(enum_values) == ["exec-active", "exec-add-ws"]


def test_target_executor_overlay_respects_observed_tools_intersection() -> None:
    """Tool observed on only one executor → no overlay even with multiple executors."""
    loop = _make_loop()
    loop._get_tool_registry = lambda c: c.tool_registry
    pool = ExecutorPool(
        primary=[
            _target(
                "exec-a",
                executor_type="websocket",
                observed_tools=[{"name": "bash"}],
            ),
            _target(
                "exec-b",
                executor_type="websocket",
                observed_tools=[{"name": "other"}],
            ),
        ]
    )
    registry = _build_registry_with_executor_tool("bash")
    schemas = loop._get_executor_tool_schemas(
        _exec_ctx(pool, registry, active_executor_id="exec-a")
    )
    bash = next(s for s in schemas if s["function"]["name"] == "bash")
    assert "target_executor" not in bash["function"]["parameters"]["properties"]


def test_no_controller_tool_carries_target_executor() -> None:
    """Regression: target_executor must never appear on a controller-injected tool."""
    loop = _make_loop()
    loop._deliverable_owner_step_run_id = lambda c: None
    pool = ExecutorPool(
        primary=[_target("exec-a"), _target("exec-b")],
    )
    schemas = loop._build_controller_tool_schemas(_ctx(pool, active_executor_id="exec-a"))
    for schema in schemas:
        properties = schema["function"]["parameters"].get("properties", {})
        assert "target_executor" not in properties, (
            f"Controller tool {schema['function']['name']} unexpectedly carries target_executor"
        )


def test_get_executor_tool_schemas_does_not_mutate_original_parameters() -> None:
    """Schema overlay must deep-copy so the registered ToolDefinition is unaffected."""
    loop = _make_loop()
    loop._get_tool_registry = lambda c: c.tool_registry
    pool = ExecutorPool(
        primary=[
            _target("exec-a", executor_type="websocket", observed_tools=[{"name": "bash"}]),
            _target("exec-b", executor_type="websocket", observed_tools=[{"name": "bash"}]),
        ]
    )
    registry = _build_registry_with_executor_tool("bash")
    original_props = dict(registry.get("bash").definition.parameters["properties"])
    loop._get_executor_tool_schemas(_exec_ctx(pool, registry, active_executor_id="exec-a"))
    after_props = registry.get("bash").definition.parameters["properties"]
    assert "target_executor" not in original_props
    assert "target_executor" not in after_props
