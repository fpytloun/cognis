"""Sessions follow executor tool contract changes without replaying rejected calls."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cognis import json_codec as json
from cognis.core import agent_loop as agent_loop_module
from cognis.core.agent_loop import (
    AgentLoop,
    StepContext,
    _record_tool_call_ledger_events,
    _same_turn_duplicate_tool_call_indexes,
    direct_chat_inference_contract,
)
from cognis.core.session_cache import SessionCache
from cognis.core.tool_router import ToolRouter
from cognis.models.agent import AgentDefinition, AgentPermissions
from cognis.models.config import ModelInfo
from cognis.models.session import ConversationModel, SessionEvent, SessionModel
from cognis.models.tool import (
    Permission,
    ToolCall,
    ToolDefinition,
    ToolResult,
    tool_input_schema,
    tool_with_input_schema,
)
from cognis.tools.executor.definitions import BASH_TOOL, READ_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry

# The executor build that preceded the `retryable` field: same tool ID, other contract.
_OLD_BASH = tool_with_input_schema(
    BASH_TOOL,
    {
        **tool_input_schema(BASH_TOOL),
        "properties": {
            key: value
            for key, value in tool_input_schema(BASH_TOOL)["properties"].items()
            if key != "retryable"
        },
    },
)


def _catalog_copy(tool: ToolDefinition) -> ToolDefinition:
    """Rebuild a definition the way a fresh executor catalog read produces it."""

    return ToolDefinition.model_validate(json.loads(json.dumps(tool.model_dump(mode="json"))))


def _registry(*tools: ToolDefinition) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(RegisteredTool(definition=_catalog_copy(tool)))
    return registry


class _Guardrails:
    async def evaluate(self, session_id: str, tool_name: str, arguments: dict, context: dict):
        del session_id, tool_name, arguments, context
        return SimpleNamespace(
            decision="approve",
            reasoning=None,
            risk=None,
            path=None,
            latency_ms=0,
            call_id="eval-approved",
        )

    async def read_events(self, session_id: str, after_seq: int = 0, **_: object):
        del session_id
        return SimpleNamespace(events=[], last_seq=after_seq, has_more=False)


class _ContractCheckingExecutor:
    """Mirror of the executor runner's contract gate (runner.py tool_contract_mismatch)."""

    executor_id = "maitrea"
    executor_type = "websocket"

    def __init__(self, definition: ToolDefinition) -> None:
        self.definition = definition
        self.dispatched: list[ToolCall] = []
        self.executed: list[ToolCall] = []

    async def tool_execute(
        self,
        tool_call: ToolCall,
        timeout_seconds: int | None = None,
        output_chunk_callback: object | None = None,
        before_send: object | None = None,
        on_sent: object | None = None,
    ) -> ToolResult:
        del timeout_seconds, output_chunk_callback
        if callable(before_send):
            await before_send(self.executor_id, "instance-1")
        self.dispatched.append(tool_call)
        if callable(on_sent):
            await on_sent(self.executor_id, "instance-1")
        local_hash = self.definition.descriptor.schema_hash
        expected_hash = tool_call.runtime_metadata.get("tool_contract_hash")
        if expected_hash != local_hash:
            return ToolResult(
                output="Controller and executor tool contracts do not match.",
                is_error=True,
                metadata={
                    "code": "tool_contract_mismatch",
                    "expected_hash": expected_hash,
                    "local_hash": local_hash,
                },
            )
        self.executed.append(tool_call)
        return ToolResult(output="ok")

    async def cancel_call(self, call_id: str) -> None:
        del call_id


class _LLM:
    async def get_model_info(self, *args: object, **kwargs: object) -> ModelInfo:
        return ModelInfo(model_id="contract-model", provider="openai", max_input_tokens=100_000)

    def count_tokens(self, text: object, model: object = None) -> int:
        return max(1, len(str(text)) // 4)


async def _setup(executor: _ContractCheckingExecutor) -> SimpleNamespace:
    agent = AgentDefinition(
        agent_id="laforge",
        name="LaForge",
        owner_email="owner@local.test",
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
    )
    conversation = ConversationModel(
        conversation_id="conv-contract",
        user_email=agent.owner_email,
        agent_id=agent.agent_id,
        context={"type": "web"},
    )
    session = SessionModel(
        session_id="sess-contract",
        conversation_id=conversation.conversation_id,
        agent_id=agent.agent_id,
        user_email=agent.owner_email,
        intaris_session_id="sess-contract",
    )
    guardrails = _Guardrails()
    cache = SessionCache(guardrails, max_entries=10)
    await cache.refresh(session)
    llm = _LLM()
    loop = AgentLoop(
        providers=SimpleNamespace(llm=llm, guardrails=guardrails, executor=None),
        session_manager=None,
        session_cache=cache,
        context_assembler=None,
        compaction_strategy=None,
        tool_router=ToolRouter(guardrails=guardrails, non_bypassable_patterns=[]),
        remember_queue=None,
        event_bus=None,
        session_lock=None,
        pause_waiter=None,
    )
    return SimpleNamespace(
        agent=agent,
        conversation=conversation,
        session=session,
        cache=cache,
        llm=llm,
        loop=loop,
        executor=executor,
    )


def _turn(f: SimpleNamespace, registry: ToolRegistry, **overrides: object) -> StepContext:
    """A new turn: the runtime registry is rebuilt from the executor catalog."""

    step, surface = direct_chat_inference_contract({})
    return StepContext(
        step_definition=step,
        controller_tool_surface=surface,
        interaction_mode="step_requests",
        session=f.session,
        conversation=f.conversation,
        agent=f.agent,
        tool_registry=registry,
        executor_connection=f.executor,
        active_executor_id=f.executor.executor_id,
        turn_id="turn-contract",
        **overrides,
    )


async def _prepare_cycle(f: SimpleNamespace, ctx: StepContext) -> object:
    controller = f.loop._build_controller_tool_exposure(ctx)
    exposure, *_ = await f.loop.prepare_auxiliary_tools(
        ctx,
        model="contract-model",
        provider_id="contract-provider",
        model_info=await f.llm.get_model_info(),
        controller_tool_schemas=controller.schemas,
        authorized_deferred_controller_tools=controller.deferred_definitions,
        promoted_tool_ids={"builtin:bash", "builtin:read"},
        activated_tool_ids=set(),
    )
    return exposure


def _exposed_schema(exposure: object, name: str) -> dict:
    for schema in exposure.tools:
        function = schema.get("function", schema)
        if function.get("name") == name:
            return function.get("parameters") or function.get("input_schema")
    raise AssertionError(f"{name} is not exposed")


def _bash(call_id: str) -> ToolCall:
    return ToolCall(call_id=call_id, name="bash", arguments={"command": "echo ok"})


@pytest.mark.asyncio
async def test_unchanged_inventory_reuses_classification_and_exposure_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    classifications: list[int] = []
    classify = agent_loop_module.classify_tool_definitions_sync

    def counting_classify(tools: list[ToolDefinition]) -> list[ToolDefinition]:
        classifications.append(len(tools))
        return classify(tools)

    monkeypatch.setattr(agent_loop_module, "classify_tool_definitions_sync", counting_classify)
    f = await _setup(_ContractCheckingExecutor(BASH_TOOL))

    first_ctx = _turn(f, _registry(BASH_TOOL, READ_TOOL))
    first = await _prepare_cycle(f, first_ctx)
    second_ctx = _turn(f, _registry(BASH_TOOL, READ_TOOL))
    second = await _prepare_cycle(f, second_ctx)

    assert len(classifications) == 1
    assert json.dumps(second.tools) == json.dumps(first.tools)
    assert {
        tool_id: definition.model_dump(mode="json")
        for tool_id, definition in second_ctx.classified_tool_definitions.items()
    } == {
        tool_id: definition.model_dump(mode="json")
        for tool_id, definition in first_ctx.classified_tool_definitions.items()
    }

    # A real contract change reclassifies once and changes only that tool's schema.
    changed = await _prepare_cycle(f, _turn(f, _registry(_OLD_BASH, READ_TOOL)))
    assert len(classifications) == 2
    assert "retryable" not in _exposed_schema(changed, "bash")["properties"]
    assert _exposed_schema(changed, "read") == _exposed_schema(first, "read")


@pytest.mark.asyncio
async def test_existing_session_uses_new_executor_contract_on_next_turn() -> None:
    executor = _ContractCheckingExecutor(_OLD_BASH)
    f = await _setup(executor)
    before_restart = _turn(f, _registry(_OLD_BASH))
    await _prepare_cycle(f, before_restart)
    assert (await f.loop.execute_controller_tool(before_restart, _bash("call-before"))).output

    # The executor restarts on a build whose bash contract adds `retryable`.
    executor.definition = BASH_TOOL
    after_restart = _turn(f, _registry(BASH_TOOL))
    exposure = await _prepare_cycle(f, after_restart)
    result = await f.loop.execute_controller_tool(after_restart, _bash("call-after"))

    assert result.is_error is False
    assert [call.call_id for call in executor.executed] == ["call-before", "call-after"]
    assert "retryable" in _exposed_schema(exposure, "bash")["properties"]


@pytest.mark.asyncio
async def test_mid_turn_contract_rejection_refreshes_without_replaying_the_call() -> None:
    executor = _ContractCheckingExecutor(_OLD_BASH)
    f = await _setup(executor)
    rebuilt = _registry(BASH_TOOL)
    rebuild = AsyncMock(return_value=rebuilt)
    ctx = _turn(f, _registry(_OLD_BASH), rebuild_tool_registry=rebuild)
    await _prepare_cycle(f, ctx)
    executor.definition = BASH_TOOL  # executor reconfigured while the turn runs

    rejected = await f.loop.execute_controller_tool(ctx, _bash("call-rejected"))

    assert rejected.is_error is True
    assert "was not executed" in rejected.output
    assert rejected.output.startswith("<tool_result id=")
    assert rejected.metadata["code"] == "tool_contract_mismatch"
    assert rejected.metadata["outcome_certainty"] == "known"
    assert rejected.metadata["executed"] is False
    assert [call.call_id for call in executor.dispatched] == ["call-rejected"]
    assert executor.executed == []
    rebuild.assert_awaited_once_with(executor)
    assert ctx.tool_registry is rebuilt

    # The rejected call settles as an ordinary error: the duplicate ledger keeps
    # neither success nor uncertainty, so re-issuing the exact call is allowed.
    _record_tool_call_ledger_events(
        ctx,
        [
            SessionEvent(
                type="tool_call",
                data={
                    "call_id": "call-rejected",
                    "name": "bash",
                    "arguments": {"command": "echo ok"},
                },
            ),
            SessionEvent(
                type="tool_result",
                data={"call_id": "call-rejected", "is_error": True, "result": rejected.output},
            ),
        ],
        ctx.tool_registry,
    )
    assert _same_turn_duplicate_tool_call_indexes(
        ctx.same_turn_tool_call_ledger, [_bash("call-reissued")], ctx.tool_registry
    ) == (set(), set())

    exposure = await _prepare_cycle(f, ctx)
    reissued = await f.loop.execute_controller_tool(ctx, _bash("call-reissued"))

    assert reissued.is_error is False
    assert [call.call_id for call in executor.executed] == ["call-reissued"]
    assert "retryable" in _exposed_schema(exposure, "bash")["properties"]


@pytest.mark.asyncio
async def test_contract_rejection_keeps_turn_registry_when_rebuild_is_still_stale() -> None:
    executor = _ContractCheckingExecutor(BASH_TOOL)
    f = await _setup(executor)
    stale = _registry(_OLD_BASH)
    rebuild = AsyncMock(return_value=_registry(_OLD_BASH))
    ctx = _turn(f, stale, rebuild_tool_registry=rebuild)
    await _prepare_cycle(f, ctx)

    rejected = await f.loop.execute_controller_tool(ctx, _bash("call-rejected"))

    assert rejected.is_error is True
    assert rejected.metadata["code"] == "tool_contract_mismatch"
    assert ctx.tool_registry is stale
    assert executor.executed == []
    assert len(executor.dispatched) == 1


@pytest.mark.asyncio
async def test_cancellation_during_contract_rebuild_belongs_to_the_turn() -> None:
    executor = _ContractCheckingExecutor(BASH_TOOL)
    f = await _setup(executor)
    stale = _registry(_OLD_BASH)
    ctx = _turn(f, stale, rebuild_tool_registry=AsyncMock(side_effect=asyncio.CancelledError()))
    await _prepare_cycle(f, ctx)

    with pytest.raises(asyncio.CancelledError):
        await f.loop.execute_controller_tool(ctx, _bash("call-cancelled"))

    assert ctx.tool_registry is stale
    assert executor.executed == []
    assert len(executor.dispatched) == 1


def test_inventory_fingerprint_is_stable_across_catalog_rebuilds() -> None:
    tools = [BASH_TOOL, READ_TOOL]
    rebuilt = [_catalog_copy(tool) for tool in reversed(tools)]

    fingerprint = agent_loop_module._inventory_fingerprint(tools)

    assert agent_loop_module._inventory_fingerprint(rebuilt) == fingerprint
    assert agent_loop_module._inventory_fingerprint(copy.deepcopy(tools)) == fingerprint
    assert agent_loop_module._inventory_fingerprint([_OLD_BASH, READ_TOOL]) != fingerprint
