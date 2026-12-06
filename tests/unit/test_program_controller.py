from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.core.agent_loop import AgentLoop, _ProgramInvocation
from cognis.core.program_plan import build_effective_program_plan
from cognis.executor.program_runtime import ProgramRuntime
from cognis.models.program import (
    ProgramExecutionRequest,
    ProgramLimits,
    ProgramRuntimeBinding,
    ProgramToolCall,
    ProgramToolValue,
)
from cognis.models.tool import ToolCall, ToolDefinition, ToolResult, ToolSource
from cognis.tools.builtin.artifact_tools import ARTIFACT_WRITE_TOOL
from cognis.tools.builtin.orchestration import UPDATE_WORKFLOW_TOOL
from cognis.tools.executor.definitions import WEB_SEARCH_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry


@pytest.mark.asyncio
async def test_program_escalation_publishes_live_approval_state_with_linkage() -> None:
    definition = ARTIFACT_WRITE_TOOL.model_copy(update={"output_schema": None})
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=definition))
    plan = build_effective_program_plan(registry)
    descriptor = plan.tools[0]
    assert descriptor.read_only is False
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    parent_call = ToolCall(
        call_id=parent_call_id,
        name="python_execute",
        arguments={},
        execution_scope_id=scope_id,
    )
    statuses: list[dict[str, Any]] = []
    live_results: list[dict[str, Any]] = []
    flushed_events: list[dict[str, Any]] = []
    deadline_updates: list[tuple[str, str, Any]] = []

    async def send_status(status: dict[str, Any]) -> None:
        statuses.append(status)

    async def on_tool_result(
        call_id: str,
        tool_name: str,
        result: str,
        is_error: bool,
        duration_ms: int | None,
        evaluation: Any,
        attachments: list[dict[str, Any]],
        file_diffs: list[dict[str, Any]],
        presentation: dict[str, Any] | None,
        *,
        turn_cycle_index: int | None = None,
        runtime_metadata: dict[str, Any] | None = None,
    ) -> None:
        live_results.append(
            {
                "call_id": call_id,
                "tool_name": tool_name,
                "result": result,
                "is_error": is_error,
                "duration_ms": duration_ms,
                "evaluation": evaluation,
                "runtime_metadata": runtime_metadata,
            }
        )

    context = SimpleNamespace(
        turn_id=uuid.uuid4().hex,
        current_turn_cycle_index=4,
        on_tool_call_callback=None,
        on_tool_result_callback=on_tool_result,
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop.tool_router = SimpleNamespace(
        update_program_approval_status=lambda program_id, status, timeout=None, sequence=0: (
            deadline_updates.append((program_id, status, timeout, sequence))
        )
    )
    connection = SimpleNamespace(
        executor_id=executor_id,
        executor_instance_id=executor_instance_id,
        send_program_status=send_status,
    )
    loop._program_invocations = {
        parent_call_id: _ProgramInvocation(
            context=context,
            parent_call=parent_call,
            connection=connection,
            program_context=ProgramRuntimeBinding(
                program_id=parent_call_id,
                execution_id=execution_id,
                scope_id=scope_id,
                expected_generation=1,
                description="Save an approved artifact.",
                tool_manifest_digest=plan.plan_hash,
                executor_id=executor_id,
                executor_instance_id=executor_instance_id,
            ),
            program_plan=plan,
            max_calls=4,
            max_concurrency=2,
        )
    }
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None

    async def flush_events(_context: Any, events: list[Any], *, reason: str) -> None:
        flushed_events.extend(dict(event.data) for event in events)

    loop._flush_events_incremental = flush_events
    loop.execute_controller_tool = AsyncMock(
        return_value=ToolResult(
            output="Approval is required.",
            is_error=True,
            metadata={
                "evaluation": {
                    "decision": "escalate",
                    "risk": "medium",
                    "reasoning": "The write needs user approval.",
                }
            },
        )
    )
    loop.persist_controller_tool_output = AsyncMock(
        return_value=ToolResult(output="Approved result.", is_error=False, duration_ms=5)
    )

    async def resolve_escalation(
        result: ToolResult,
        child_call: ToolCall,
        _context: Any,
        _events: list[Any],
        callback: Any,
    ) -> ToolResult:
        assert result.metadata is not None
        await callback(
            child_call.call_id,
            child_call.name,
            "Waiting for user approval...",
            False,
            None,
            {
                **result.metadata["evaluation"],
                "pending": True,
                "phase": "waiting_for_approval",
                "approval_timeout_seconds": 30.0,
            },
            [],
            [],
            None,
            turn_cycle_index=4,
        )
        return ToolResult(output="Approved result.", is_error=False, duration_ms=5)

    loop._handle_escalation = AsyncMock(side_effect=resolve_escalation)
    child = ProgramToolCall(
        program_id=parent_call_id,
        execution_id=execution_id,
        kernel_generation=1,
        sequence=1,
        tool_id=descriptor.tool_id,
        schema_hash=descriptor.schema_hash,
        arguments={"filename": "approval.txt", "content": "approved"},
    )

    response = await loop._handle_program_tool_rpc(
        connection,
        {
            **child.model_dump(mode="json"),
            "scope_id": scope_id,
            "executor_id": executor_id,
            "executor_instance_id": executor_instance_id,
        },
    )

    assert response["text"] == "Approved result."
    assert statuses == [
        {
            "program_id": parent_call_id,
            "execution_id": execution_id,
            "kernel_generation": 1,
            "scope_id": scope_id,
            "sequence": 1,
            "status": "awaiting_approval",
            "approval_timeout_seconds": 30.0,
        },
        {
            "program_id": parent_call_id,
            "execution_id": execution_id,
            "kernel_generation": 1,
            "scope_id": scope_id,
            "sequence": 1,
            "status": "running",
        },
    ]
    assert deadline_updates == [
        (parent_call_id, "awaiting_approval", 30.0, 1),
        (parent_call_id, "running", None, 1),
    ]
    pending = next(item for item in live_results if item["evaluation"]["pending"])
    assert pending["evaluation"]["phase"] == "waiting_for_approval"
    assert pending["runtime_metadata"] == {
        "parent_call_id": parent_call_id,
        "program_id": parent_call_id,
        "kernel_generation": 1,
    }
    assert any(
        event.get("caller", {}).get("type") == "program" and event.get("kernel_generation") == 1
        for event in flushed_events
    )


@pytest.mark.asyncio
async def test_program_child_uses_normal_controller_path_and_live_linkage() -> None:
    definition = WEB_SEARCH_TOOL.model_copy(update={"output_schema": None})
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=definition))
    plan = build_effective_program_plan(registry)
    descriptor = plan.tools[0]

    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    parent_call = ToolCall(
        call_id=parent_call_id,
        name="python_execute",
        arguments={},
        execution_scope_id=scope_id,
    )
    binding = ProgramRuntimeBinding(
        program_id=parent_call_id,
        execution_id=execution_id,
        scope_id=scope_id,
        expected_generation=1,
        description="Find information.",
        tool_manifest_digest=plan.plan_hash,
        executor_id=executor_id,
        executor_instance_id=executor_instance_id,
    )
    child_connection = SimpleNamespace(
        executor_id=executor_id,
        executor_instance_id=executor_instance_id,
    )
    child_call_started = asyncio.Event()
    cancelled_call_started = asyncio.Event()
    approval_continued = asyncio.Event()
    dispatch_count = 0
    call_events: list[dict[str, Any]] = []
    result_events: list[dict[str, Any]] = []
    live_calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    live_results: list[tuple[str, str, str, dict[str, Any]]] = []
    context = SimpleNamespace(
        turn_id=uuid.uuid4().hex,
        current_turn_cycle_index=3,
        on_tool_call_callback=None,
        on_tool_result_callback=None,
    )

    async def on_tool_call(
        tool_name: str,
        call_id: str,
        arguments: dict[str, Any] | None,
        *,
        turn_cycle_index: int | None = None,
        runtime_metadata: dict[str, Any] | None = None,
    ) -> None:
        live_calls.append((tool_name, call_id, arguments or {}, runtime_metadata or {}))

    async def on_tool_result(
        call_id: str,
        tool_name: str,
        result: str,
        is_error: bool,
        duration_ms: int,
        evaluation: Any,
        attachments: list[dict[str, Any]],
        file_diffs: list[dict[str, Any]],
        presentation: dict[str, Any] | None,
        *,
        turn_cycle_index: int | None = None,
        runtime_metadata: dict[str, Any] | None = None,
    ) -> None:
        live_results.append((call_id, tool_name, result, runtime_metadata or {}))

    context.on_tool_call_callback = on_tool_call
    context.on_tool_result_callback = on_tool_result

    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {
        parent_call_id: _ProgramInvocation(
            context=context,
            parent_call=parent_call,
            connection=child_connection,
            program_context=binding,
            program_plan=plan,
            max_calls=4,
            max_concurrency=2,
        )
    }
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None

    async def flush_events(_context: Any, events: list[Any], *, reason: str) -> None:
        target = call_events if reason == "program_tool_call" else result_events
        target.extend(dict(event.data) for event in events)

    loop._flush_events_incremental = flush_events

    async def normal_controller_dispatch(_context: Any, child_call: ToolCall) -> ToolResult:
        nonlocal dispatch_count
        dispatch_count += 1
        if dispatch_count > 1:
            cancelled_call_started.set()
            await asyncio.Event().wait()
        child_call_started.set()
        await approval_continued.wait()
        assert child_call.name == definition.name
        assert child_call.arguments == {"query": "current status"}
        assert child_call.execution_scope_id == scope_id
        return ToolResult(output="Approved search result", is_error=False, duration_ms=5)

    loop.execute_controller_tool = AsyncMock(side_effect=normal_controller_dispatch)
    loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _context, _child_call, tool_result: tool_result
    )

    child = ProgramToolCall(
        program_id=parent_call_id,
        execution_id=execution_id,
        kernel_generation=1,
        sequence=1,
        tool_id=descriptor.tool_id,
        schema_hash=descriptor.schema_hash,
        arguments={"query": "current status"},
    )
    params = {
        **child.model_dump(mode="json"),
        "scope_id": scope_id,
        "executor_id": executor_id,
        "executor_instance_id": executor_instance_id,
    }
    dispatch = asyncio.create_task(loop._handle_program_tool_rpc(child_connection, params))
    await asyncio.wait_for(child_call_started.wait(), timeout=2)
    assert not dispatch.done()
    assert len(live_calls) == 1
    assert live_results == []
    approval_continued.set()
    response = await asyncio.wait_for(dispatch, timeout=2)

    assert response["text"] == "Approved search result"
    assert len(call_events) == 1
    assert len(result_events) == 1
    for event in (call_events[0], result_events[0]):
        assert event["parent_call_id"] == parent_call_id
        assert event["program_id"] == parent_call_id
        assert event["kernel_generation"] == 1
    assert live_calls == [
        (
            definition.name,
            response["call_id"],
            {"query": "current status"},
            {
                "parent_call_id": parent_call_id,
                "program_id": parent_call_id,
                "kernel_generation": 1,
            },
        )
    ]
    assert live_results == [
        (
            response["call_id"],
            definition.name,
            "Approved search result",
            {
                "parent_call_id": parent_call_id,
                "program_id": parent_call_id,
                "kernel_generation": 1,
            },
        )
    ]
    loop.execute_controller_tool.assert_awaited_once()

    cancelled_child = child.model_copy(update={"sequence": 2})
    cancelled_params = {
        **cancelled_child.model_dump(mode="json"),
        "scope_id": scope_id,
        "executor_id": executor_id,
        "executor_instance_id": executor_instance_id,
    }
    cancelled_dispatch = asyncio.create_task(
        loop._handle_program_tool_rpc(child_connection, cancelled_params)
    )
    await asyncio.wait_for(cancelled_call_started.wait(), timeout=2)
    cancelled_dispatch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_dispatch

    assert len(call_events) == 2
    assert len(result_events) == 2
    assert result_events[-1]["is_error"] is True
    assert result_events[-1]["parent_call_id"] == parent_call_id
    assert result_events[-1]["program_id"] == parent_call_id
    assert result_events[-1]["kernel_generation"] == 1
    assert live_results[-1][2] == "Program child call was cancelled."
    assert loop.execute_controller_tool.await_count == 2

    replay = await loop._handle_program_tool_rpc(child_connection, cancelled_params)
    assert replay["text"] == "Program child call was cancelled."
    # The cancelled search changed nothing, so its failure is a known outcome.
    assert replay["outcome_certainty"] == "known"
    assert result_events[-1]["outcome_certainty"] == "known"
    assert loop.execute_controller_tool.await_count == 2


@pytest.mark.asyncio
async def test_program_child_arguments_are_validated_before_dispatch() -> None:
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=WEB_SEARCH_TOOL))
    plan = build_effective_program_plan(registry)
    descriptor = plan.tools[0]
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    connection = SimpleNamespace(
        executor_id=executor_id,
        executor_instance_id=executor_instance_id,
    )
    invocation = _ProgramInvocation(
        context=SimpleNamespace(),
        parent_call=ToolCall(
            call_id=parent_call_id,
            name="python_execute",
            arguments={},
            execution_scope_id=scope_id,
        ),
        connection=connection,
        program_context=ProgramRuntimeBinding(
            program_id=parent_call_id,
            execution_id=execution_id,
            scope_id=scope_id,
            expected_generation=1,
            description="Search the web.",
            tool_manifest_digest=plan.plan_hash,
            executor_id=executor_id,
            executor_instance_id=executor_instance_id,
        ),
        program_plan=plan,
        max_calls=4,
        max_concurrency=1,
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {parent_call_id: invocation}
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    child = ProgramToolCall(
        program_id=parent_call_id,
        execution_id=execution_id,
        kernel_generation=1,
        sequence=1,
        tool_id=descriptor.tool_id,
        schema_hash=descriptor.schema_hash,
        arguments={"query": 42},
    )

    response = await loop._handle_program_tool_rpc(
        connection,
        {
            **child.model_dump(mode="json"),
            "scope_id": scope_id,
            "executor_id": executor_id,
            "executor_instance_id": executor_instance_id,
        },
    )

    assert response["is_error"] is True
    assert response["outcome_certainty"] == "known"
    assert "did not match the expected schema" in response["text"]
    assert invocation.admitted == 0


@pytest.mark.asyncio
async def test_program_update_workflow_accepts_get_workflow_output() -> None:
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=UPDATE_WORKFLOW_TOOL))
    plan = build_effective_program_plan(registry)
    descriptor = plan.tools[0]
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    connection = SimpleNamespace(executor_id="executor-1", executor_instance_id="instance-1")
    invocation = _ProgramInvocation(
        context=SimpleNamespace(),
        parent_call=ToolCall(
            call_id=parent_call_id,
            name="python_execute",
            arguments={},
            execution_scope_id=scope_id,
        ),
        connection=connection,
        program_context=ProgramRuntimeBinding(
            program_id=parent_call_id,
            execution_id=execution_id,
            scope_id=scope_id,
            expected_generation=1,
            description="Edit a workflow.",
            tool_manifest_digest=plan.plan_hash,
            executor_id="executor-1",
            executor_instance_id="instance-1",
        ),
        program_plan=plan,
        # No call budget: a call that passes validation stops at the budget.
        max_calls=0,
        max_concurrency=1,
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {parent_call_id: invocation}
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    # A step exactly as get_workflow returns it, nulls included.
    child = ProgramToolCall(
        program_id=parent_call_id,
        execution_id=execution_id,
        kernel_generation=1,
        sequence=1,
        tool_id=descriptor.tool_id,
        schema_hash=descriptor.schema_hash,
        arguments={
            "workflow_id": "wf-1",
            "description": None,
            "steps": [
                {
                    "name": "due",
                    "type": "tool_call",
                    "prompt": None,
                    "tool_call": {"tool": "web_fetch", "args": {}, "summary": None},
                }
            ],
        },
    )

    response = await loop._handle_program_tool_rpc(
        connection,
        {
            **child.model_dump(mode="json"),
            "scope_id": scope_id,
            "executor_id": "executor-1",
            "executor_instance_id": "instance-1",
        },
    )

    assert response["text"] == "Program tool-call budget exhausted."


@pytest.mark.asyncio
async def test_program_cannot_call_a_management_tool_outside_the_agents_inventory() -> None:
    from cognis.tools.builtin.agent_management import MANAGE_AGENTS_TOOL

    planned = ToolRegistry()
    planned.register(RegisteredTool(definition=MANAGE_AGENTS_TOOL))
    plan = build_effective_program_plan(planned)
    descriptor = plan.tools[0]
    assert descriptor.name == "manage_agents"
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    connection = SimpleNamespace(executor_id=executor_id, executor_instance_id=executor_instance_id)
    invocation = _ProgramInvocation(
        context=SimpleNamespace(
            turn_id=uuid.uuid4().hex,
            current_turn_cycle_index=1,
            on_tool_call_callback=None,
            on_tool_result_callback=None,
        ),
        parent_call=ToolCall(
            call_id=parent_call_id, name="python_execute", arguments={}, execution_scope_id=scope_id
        ),
        connection=connection,
        program_context=ProgramRuntimeBinding(
            program_id=parent_call_id,
            execution_id=execution_id,
            scope_id=scope_id,
            expected_generation=1,
            description="Read agent configs.",
            tool_manifest_digest=plan.plan_hash,
            executor_id=executor_id,
            executor_instance_id=executor_instance_id,
        ),
        program_plan=plan,
        max_calls=4,
        max_concurrency=1,
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {parent_call_id: invocation}
    loop._program_invocations_lock = asyncio.Lock()
    # The agent's current inventory no longer holds manage_agents (for example
    # deny_tools changed): the program must not reach it through its old plan.
    loop._get_tool_registry = lambda _context: ToolRegistry()
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None
    loop._flush_events_incremental = AsyncMock()
    loop.execute_controller_tool = AsyncMock()
    child = ProgramToolCall(
        program_id=parent_call_id,
        execution_id=execution_id,
        kernel_generation=1,
        sequence=1,
        tool_id=descriptor.tool_id,
        schema_hash=descriptor.schema_hash,
        arguments={"action": "list"},
    )

    response = await loop._handle_program_tool_rpc(
        connection,
        {
            **child.model_dump(mode="json"),
            "scope_id": scope_id,
            "executor_id": executor_id,
            "executor_instance_id": executor_instance_id,
        },
    )

    assert response["is_error"] is True
    assert "no longer in the effective program plan" in response["text"]
    loop.execute_controller_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_program_with_a_thousand_tool_inventory_discovers_and_calls_lazily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: inventories above 256 tools made every python_execute fail."""
    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "ptc-state.json"))
    registry = ToolRegistry()
    for index in range(1000):
        registry.register(
            RegisteredTool(
                definition=ToolDefinition(
                    name=f"srv{index % 8}_tool_{index:04d}",
                    description="Read a record from an MCP server. " * 20,
                    parameters={
                        "type": "object",
                        "properties": {"record": {"type": "string"}},
                        "required": ["record"],
                    },
                    source=ToolSource(type="local_mcp", server_name=f"srv{index % 8}"),
                    read_only=True,
                )
            )
        )
    plan = build_effective_program_plan(registry)
    assert len(plan.tools) == 1000

    runtime = ProgramRuntime(executor_id=f"executor-{uuid.uuid4().hex}")
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    binding = ProgramRuntimeBinding(
        program_id=parent_call_id,
        execution_id=execution_id,
        scope_id=scope_id,
        description="Read one record from a large inventory.",
        tool_manifest_digest=plan.plan_hash,
        executor_id=runtime.executor_id,
        executor_instance_id=executor_instance_id,
    )
    # The executor-bound binding no longer carries tool descriptors.
    assert len(binding.model_dump_json()) < 2048
    connection = SimpleNamespace(
        executor_id=runtime.executor_id, executor_instance_id=executor_instance_id
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {
        parent_call_id: _ProgramInvocation(
            context=SimpleNamespace(
                turn_id=uuid.uuid4().hex,
                current_turn_cycle_index=1,
                on_tool_call_callback=None,
                on_tool_result_callback=None,
            ),
            parent_call=ToolCall(
                call_id=parent_call_id,
                name="python_execute",
                arguments={},
                execution_scope_id=scope_id,
            ),
            connection=connection,
            program_context=binding,
            program_plan=plan,
            max_calls=4,
            max_concurrency=4,
        )
    }
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None
    loop._flush_events_incremental = AsyncMock()
    dispatched: list[ToolCall] = []

    async def controller_dispatch(_context: Any, child_call: ToolCall) -> ToolResult:
        dispatched.append(child_call)
        return ToolResult(output="record 0999", is_error=False, duration_ms=1)

    loop.execute_controller_tool = AsyncMock(side_effect=controller_dispatch)
    loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _context, _child_call, tool_result: tool_result
    )

    async def rpc(call: Any) -> ProgramToolValue:
        return ProgramToolValue.model_validate(
            await loop._handle_program_tool_rpc(
                connection,
                {
                    **call.model_dump(mode="json"),
                    "scope_id": scope_id,
                    "executor_id": runtime.executor_id,
                    "executor_instance_id": executor_instance_id,
                },
            )
        )

    request = ProgramExecutionRequest(
        program_id=parent_call_id,
        execution_id=execution_id,
        scope_id=scope_id,
        description=binding.description,
        code=(
            "found = await cognis.tools.search('srv7_tool_0999')\n"
            "value = await cognis.tools.srv7_tool_0999(record='0999')\n"
            "try:\n"
            "    await cognis.tools.describe('manage_agents')\n"
            "    granted = True\n"
            "except KeyError:\n"
            "    granted = False\n"
            "await cognis.emit({'found': [item['name'] for item in found], "
            "'summary_has_schema': 'input_schema' in found[0], "
            "'value': value.text, 'granted': granted})"
        ),
        output_schema={"type": "object"},
        limits=ProgramLimits(wall_seconds=10, max_calls=4),
    )
    try:
        result = await runtime.execute(request, tool_call_handler=rpc)
    finally:
        await runtime.close()

    assert result.status == "completed", result.model_dump()
    assert result.result == {
        "found": ["srv7_tool_0999"],
        "summary_has_schema": False,
        "value": "record 0999",
        "granted": False,
    }
    assert [(call.name, call.arguments) for call in dispatched] == [
        ("srv7_tool_0999", {"record": "0999"})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "output", "expected_data", "error", "tool_error"),
    [
        (
            {
                "type": "object",
                "properties": {"result": {"type": "string"}},
                "required": ["result"],
                "x-fastmcp-wrap-result": True,
            },
            "Successfully retrieved calendar events",
            None,
            None,
            False,
        ),
        (
            {
                "type": "object",
                "properties": {"result": {"type": "string"}},
                "required": ["result"],
                "x-fastmcp-wrap-result": True,
            },
            '{"result":"literal text"}',
            None,
            None,
            False,
        ),
        (
            {
                "type": "object",
                "properties": {"result": {"type": "string"}},
                "required": ["result"],
                "x-fastmcp-wrap-result": True,
            },
            "Calendar unavailable",
            None,
            "Calendar unavailable",
            True,
        ),
        (
            {"type": "object", "properties": {"count": {"type": "integer"}}},
            '{"count": 3}',
            {"count": 3},
            None,
            False,
        ),
        (
            {"type": "object", "properties": {"count": {"type": "integer"}}},
            '{"count": "three"}',
            None,
            "did not match",
            False,
        ),
        ({"type": "object"}, "not JSON", None, "not valid JSON", False),
        # A failed call reports the tool's own error, not a schema complaint.
        (
            {"type": "object", "properties": {"count": {"type": "integer"}}},
            "Upstream service unavailable",
            None,
            "Upstream service unavailable",
            True,
        ),
    ],
)
async def test_program_mcp_output_schema(
    schema: dict[str, Any], output: str, expected_data: Any, error: str | None, tool_error: bool
) -> None:
    response, invocation = await _program_child_response(
        schema,
        ToolResult(
            output=output,
            is_error=tool_error,
            metadata={"outcome_certainty": "unknown", "content_trust": "untrusted"},
        ),
    )

    assert response["is_error"] is (error is not None)
    assert response["outcome_certainty"] == "unknown"
    if error is not None:
        assert error in response["text"]
    else:
        assert response["data"] == expected_data
        assert response["text"] == output
        assert response["format"] == ("text" if expected_data is None else "structured")
        assert response["trust"] == "untrusted"
    assert invocation.uncertain is True


_ACTIVITY_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "objectType": {"type": "string"},
                    "objectId": {"type": "string"},
                    "eventType": {"type": "string"},
                    "eventDate": {"type": "string"},
                },
                "required": ["objectType", "objectId", "eventType", "eventDate"],
            },
        },
        "totalCount": {"type": "number"},
        "hasMore": {"type": "boolean"},
        "appliedFilters": {"type": "object"},
    },
    "required": ["events", "totalCount", "hasMore", "appliedFilters"],
}
_ACTIVITY = {
    "events": [
        {
            "objectType": "task",
            "objectId": "t1",
            "eventType": "completed",
            "eventDate": "2026-12-04T08:00:00Z",
        }
    ],
    "totalCount": 1,
    "hasMore": False,
    "appliedFilters": {"objectType": "task", "eventType": "completed"},
}
_ACTIVITY_TEXT = (
    "Activity: tasks: 1 (completed)\nPreview: t1 completed\n"
    '{"events": [{"objectType": "task", "objectId": "t1"'
)
_WRAPPED_TEXT_SCHEMA = {
    "type": "object",
    "properties": {"result": {"type": "string"}},
    "required": ["result"],
    "x-fastmcp-wrap-result": True,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "output", "structured", "truncated", "expected_data", "error"),
    [
        # A human preview with the typed result in structuredContent.
        (_ACTIVITY_SCHEMA, _ACTIVITY_TEXT, _ACTIVITY, False, _ACTIVITY, None),
        # The typed result stays complete when the text preview is truncated.
        (_ACTIVITY_SCHEMA, _ACTIVITY_TEXT, _ACTIVITY, True, _ACTIVITY, None),
        # Without a declared schema the structured result is still the data.
        (None, "1 event", _ACTIVITY, False, _ACTIVITY, None),
        # A draft-07 schema is applied as draft-07 (tuple ``items``).
        (
            {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
                "properties": {
                    "range": {"type": "array", "items": [{"type": "string"}, {"type": "string"}]}
                },
                "required": ["range"],
            },
            "Range: 2026-12-01..2026-12-04",
            {"range": ["2026-12-01", "2026-12-04"]},
            False,
            {"range": ["2026-12-01", "2026-12-04"]},
            None,
        ),
        # FastMCP wrapped text stays text.
        (_WRAPPED_TEXT_SCHEMA, "Done", {"result": "Done"}, False, None, None),
        # Plain text without structured content.
        (None, "plain text", None, False, None, None),
        # A typed result that breaks the declared schema is an error.
        (
            _ACTIVITY_SCHEMA,
            "Activity: none",
            {"totalCount": 0, "hasMore": False, "appliedFilters": {}},
            False,
            None,
            "did not match",
        ),
    ],
)
async def test_program_mcp_structured_content(
    schema: dict[str, Any] | None,
    output: str,
    structured: dict[str, Any] | None,
    truncated: bool,
    expected_data: Any,
    error: str | None,
) -> None:
    response, _invocation = await _program_child_response(
        schema,
        ToolResult(
            output=output,
            metadata={"content_trust": "untrusted", "agent_visible_truncated": truncated},
            structured_content=structured,
        ),
        full_results=True,
    )

    assert response["is_error"] is (error is not None)
    if error is not None:
        assert error in response["text"]
    else:
        assert response["data"] == expected_data
        assert response["text"] == output
        assert response["truncated"] is truncated
        assert response["format"] == ("text" if expected_data is None else "structured")
        assert response["trust"] == "untrusted"


async def _program_child_response(
    schema: dict[str, Any] | None,
    result: ToolResult,
    *,
    full_results: bool = False,
    read_only: bool = False,
    flushed: list[dict[str, Any]] | None = None,
    fail_result_append: bool = False,
    dispatch_error: Exception | None = None,
) -> tuple[dict[str, Any], _ProgramInvocation]:
    payload = WEB_SEARCH_TOOL.model_dump(mode="python")
    payload["source"]["type"] = "intaris_mcp"
    payload["read_only"] = read_only
    payload["output_schema"] = schema
    payload["descriptor"] = None
    payload["native_operations"] = None
    definition = ToolDefinition.model_validate(payload)
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=definition))
    plan = build_effective_program_plan(registry)
    descriptor = plan.tools[0]
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    connection = SimpleNamespace(
        executor_id=executor_id,
        executor_instance_id=executor_instance_id,
        program_full_results=full_results,
    )
    invocation = _ProgramInvocation(
        context=SimpleNamespace(
            turn_id=uuid.uuid4().hex,
            current_turn_cycle_index=1,
            on_tool_call_callback=None,
            on_tool_result_callback=None,
        ),
        parent_call=ToolCall(
            call_id=parent_call_id,
            name="python_execute",
            arguments={},
            execution_scope_id=scope_id,
        ),
        connection=connection,
        program_context=ProgramRuntimeBinding(
            program_id=parent_call_id,
            execution_id=execution_id,
            scope_id=scope_id,
            expected_generation=1,
            description="Read a reference.",
            tool_manifest_digest=plan.plan_hash,
            executor_id=executor_id,
            executor_instance_id=executor_instance_id,
        ),
        program_plan=plan,
        max_calls=2,
        max_concurrency=1,
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {parent_call_id: invocation}
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None
    loop.execute_controller_tool = (
        AsyncMock(side_effect=dispatch_error)
        if dispatch_error is not None
        else AsyncMock(return_value=result)
    )
    loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _ctx, _call, current: current
    )

    async def flush(_ctx: Any, events: list[Any], *, reason: str) -> None:
        if fail_result_append and reason == "program_tool_result":
            raise RuntimeError("The event store rejected the append.")
        if flushed is not None:
            flushed.extend(dict(event.data) for event in events)

    loop._flush_events_incremental = flush
    loop.tool_router = SimpleNamespace(
        update_program_approval_status=lambda *_args, **_kwargs: None
    )
    child = ProgramToolCall(
        program_id=parent_call_id,
        execution_id=execution_id,
        kernel_generation=1,
        sequence=1,
        tool_id=descriptor.tool_id,
        schema_hash=descriptor.schema_hash,
        arguments={"query": "uncertain output"},
    )

    response = await loop._handle_program_tool_rpc(
        connection,
        {
            **child.model_dump(mode="json"),
            "scope_id": scope_id,
            "executor_id": executor_id,
            "executor_instance_id": executor_instance_id,
            "value_trust": True,
        },
    )
    return response, invocation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_only", "metadata", "certainty"),
    [
        # A mutation whose delivery the executor could not confirm stays unknown.
        (False, {"code": "tool_outcome_ambiguous", "uncertain": True}, "unknown"),
        (False, {"outcome_certainty": "unknown"}, "unknown"),
        # A write that timed out may still have happened.
        (False, {"code": "tool_execution_timeout"}, "unknown"),
        # A read has no effect to reconcile, so the program may catch its failure.
        (True, {"code": "tool_outcome_ambiguous", "uncertain": True}, "known"),
        (True, {"outcome_certainty": "unknown"}, "known"),
        (True, {"code": "tool_execution_timeout"}, "known"),
        (False, {}, "known"),
    ],
)
async def test_program_child_failure_is_uncertain_only_for_a_mutation(
    read_only: bool, metadata: dict[str, Any], certainty: str
) -> None:
    response, invocation = await _program_child_response(
        None,
        ToolResult(output="The call failed.", is_error=True, metadata=metadata),
        read_only=read_only,
    )

    assert response["is_error"] is True
    assert response["text"] == "The call failed."
    assert response["outcome_certainty"] == certainty
    assert invocation.uncertain is (certainty == "unknown")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dispatch_error",
    # The read returned, or the dispatch itself failed after its call record.
    [None, RuntimeError("The executor dropped the call.")],
)
async def test_program_child_whose_result_was_not_recorded_stays_unresolved(
    dispatch_error: Exception | None,
) -> None:
    response, invocation = await _program_child_response(
        None,
        ToolResult(output="found"),
        read_only=True,
        fail_result_append=True,
        dispatch_error=dispatch_error,
    )

    # Its call is on record but its result is not: the program must not
    # complete as if the call were settled.
    assert response["is_error"] is True
    assert response["outcome_certainty"] == "unknown"
    assert invocation.uncertain is True


@pytest.mark.asyncio
async def test_failed_read_whose_failure_was_recorded_is_catchable() -> None:
    flushed: list[dict[str, Any]] = []

    response, invocation = await _program_child_response(
        None,
        ToolResult(output="unused"),
        read_only=True,
        flushed=flushed,
        dispatch_error=RuntimeError("The executor dropped the call."),
    )

    assert response["is_error"] is True
    assert response["outcome_certainty"] == "known"
    assert invocation.uncertain is False
    results = [event for event in flushed if event.get("is_error") is True]
    assert [event["outcome_certainty"] for event in results] == ["known"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [True, False])
async def test_program_child_audit_records_a_schema_failure_as_an_error(read_only: bool) -> None:
    flushed: list[dict[str, Any]] = []

    response, invocation = await _program_child_response(
        {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]},
        ToolResult(output='{"count": "many"}'),
        read_only=read_only,
        flushed=flushed,
    )

    assert response["is_error"] is True
    assert "did not match" in response["text"]
    # The audit shows the error the program received, not the tool's success.
    assert [event["is_error"] for event in flushed if "program_error" in event] == [True]
    # A write that returned an unreadable result must be reconciled, not retried.
    expected = "known" if read_only else "unknown"
    assert response["outcome_certainty"] == expected
    assert invocation.uncertain is (not read_only)


@pytest.mark.asyncio
async def test_queued_program_sequence_is_settled_when_prior_outcome_becomes_unknown() -> None:
    definition = ARTIFACT_WRITE_TOOL.model_copy(update={"output_schema": None})
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=definition))
    plan = build_effective_program_plan(registry)
    descriptor = plan.tools[0]
    parent_call_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    scope_id = uuid.uuid4().hex
    executor_id = uuid.uuid4().hex
    executor_instance_id = uuid.uuid4().hex
    connection = SimpleNamespace(
        executor_id=executor_id,
        executor_instance_id=executor_instance_id,
    )
    invocation = _ProgramInvocation(
        context=SimpleNamespace(
            turn_id=uuid.uuid4().hex,
            current_turn_cycle_index=1,
            on_tool_call_callback=None,
            on_tool_result_callback=None,
        ),
        parent_call=ToolCall(
            call_id=parent_call_id,
            name="python_execute",
            arguments={},
            execution_scope_id=scope_id,
        ),
        connection=connection,
        program_context=ProgramRuntimeBinding(
            program_id=parent_call_id,
            execution_id=execution_id,
            scope_id=scope_id,
            expected_generation=1,
            description="Write one approved artifact.",
            tool_manifest_digest=plan.plan_hash,
            executor_id=executor_id,
            executor_instance_id=executor_instance_id,
        ),
        program_plan=plan,
        max_calls=4,
        max_concurrency=1,
    )
    loop = AgentLoop.__new__(AgentLoop)
    loop._program_invocations = {parent_call_id: invocation}
    loop._program_invocations_lock = asyncio.Lock()
    loop._get_tool_registry = lambda _context: registry
    loop._get_classified_tool_registry = lambda _context, current: current
    loop._record_execution_evidence = lambda *_args, **_kwargs: None
    loop._flush_events_incremental = AsyncMock()
    loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _context, _call, result: result
    )
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    dispatched: list[ToolCall] = []

    async def execute_child(_context: Any, child: ToolCall) -> ToolResult:
        dispatched.append(child)
        first_started.set()
        await release_first.wait()
        return ToolResult(
            output="The artifact write outcome is unknown.",
            is_error=True,
            metadata={"outcome_certainty": "unknown"},
        )

    loop.execute_controller_tool = AsyncMock(side_effect=execute_child)

    def params(sequence: int, filename: str) -> dict[str, Any]:
        child = ProgramToolCall(
            program_id=parent_call_id,
            execution_id=execution_id,
            kernel_generation=1,
            sequence=sequence,
            tool_id=descriptor.tool_id,
            schema_hash=descriptor.schema_hash,
            arguments={"filename": filename, "content": "sequence recovery test"},
        )
        return {
            **child.model_dump(mode="json"),
            "scope_id": scope_id,
            "executor_id": executor_id,
            "executor_instance_id": executor_instance_id,
        }

    first_params = params(1, "ptc-sequence-first.txt")
    second_params = params(2, "ptc-sequence-queued.txt")
    first_task = asyncio.create_task(loop._handle_program_tool_rpc(connection, first_params))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    second_task = asyncio.create_task(loop._handle_program_tool_rpc(connection, second_params))
    for _ in range(100):
        if invocation.pending_children == 1:
            break
        await asyncio.sleep(0)
    assert invocation.pending_children == 1

    release_first.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)
    replay = await asyncio.wait_for(
        loop._handle_program_tool_rpc(connection, second_params),
        timeout=0.5,
    )

    assert first_result["outcome_certainty"] == "unknown"
    assert second_result["outcome_certainty"] == "unknown"
    assert "not dispatched" in second_result["text"]
    assert replay == second_result
    assert invocation.pending_children == 0
    assert invocation.active_children == 0
    assert len(dispatched) == 1
    assert loop.execute_controller_tool.await_count == 1


def test_tool_runtime_metadata_preserves_trusted_program_caller_marker() -> None:
    loop = AgentLoop.__new__(AgentLoop)
    loop._tool_runtime_metadata = lambda _context: {}
    loop.session_cache = SimpleNamespace(
        get_loaded_skill_snapshots=lambda _session_id: {},
        get_events_since_compaction=lambda _session_id, types: [],
    )
    program_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    parent_call_id = uuid.uuid4().hex
    session_id = uuid.uuid4().hex
    description = "Call one governed child tool."
    context = SimpleNamespace(
        session=SimpleNamespace(session_id=session_id, user_email="ptc-user"),
        pending_events=[],
        memory_policy=None,
    )
    call = ToolCall(
        call_id=uuid.uuid4().hex,
        name="memory_add",
        arguments={"content": "governed child"},
        runtime_metadata={
            "_program_caller": {
                "program_id": program_id,
                "execution_id": execution_id,
                "parent_call_id": parent_call_id,
                "description": description,
            }
        },
    )

    metadata = loop._tool_runtime_metadata_for_call(context, call)

    assert metadata["_program_caller"] == {
        "program_id": program_id,
        "execution_id": execution_id,
        "parent_call_id": parent_call_id,
        "description": description,
    }
