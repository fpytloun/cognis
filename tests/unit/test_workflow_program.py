from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import update as sa_update

import cognis.core.workflow_engine as workflow_engine_module
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import AgentLoop, PauseWaiter
from cognis.core.events import EventBus
from cognis.core.program_guidance import (
    PYTHON_EXECUTE_DESCRIPTION,
    PYTHON_EXECUTE_TOOL_NAME,
    render_runtime_guide,
)
from cognis.core.prompts import PromptContext, build_skill_guidance, build_system_instructions
from cognis.core.task_queue import TaskQueue
from cognis.core.tool_router import ToolRouter
from cognis.core.trusted_evidence import authenticated_direct_user_origin, classify_origin
from cognis.core.workflow_composition import validate_composed_workflow
from cognis.core.workflow_engine import StepContext, WorkflowEngine
from cognis.core.workflow_management import create_user_workflow, update_user_workflow
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.core.workflow_rendering import WorkflowRenderer
from cognis.core.workflow_step_scope import (
    ScopeOrigin,
    WorkflowStepScope,
    agent_creation_origin,
    refresh_scope_origin,
)
from cognis.executor.program_runtime import ProgramRuntime
from cognis.executor.tool_definitions_runtime import handle_python_execute
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext, ConversationModel
from cognis.models.task import TaskModel
from cognis.models.tool import (
    EvaluationResult,
    NativeToolDefinition,
    ToolCall,
    ToolResult,
    ToolSource,
    stable_tool_id,
)
from cognis.models.workflow import (
    ProgramStepConfig,
    StepDefinition,
    StepOutput,
    Workflow,
    WorkflowState,
    pin_effective_workflow,
)
from cognis.runtime_context import RuntimeAccessContext
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, Schedule, Task, User
from cognis.store.queries import (
    get_task,
    list_schedules,
    update_task_fields,
    upsert_tool_classification_override,
)
from cognis.tools.builtin.orchestration import LIST_TASKS_TOOL
from cognis.tools.builtin.schedule import MANAGE_SCHEDULES_TOOL, handle_schedule_tool
from cognis.tools.builtin.tool_output import READ_TOOL_OUTPUT
from cognis.tools.executor.definitions import PYTHON_EXECUTE_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry


def _program_payload(**overrides: object) -> dict[str, object]:
    return {
        "language": "python",
        "description": "Count matching records and return their total.",
        "code": "await cognis.emit({'total': len(inputs['records'])})",
        "inputs": {"records": []},
        "input_schema": {
            "type": "object",
            "properties": {"records": {"type": "array"}},
            "required": ["records"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"total": {"type": "integer"}},
            "required": ["total"],
            "additionalProperties": False,
        },
        "tools": ["builtin:read_tool_output"],
        "limits": {"max_calls": 4, "concurrency": 2},
        **overrides,
    }


def _program_step(**overrides: object) -> StepDefinition:
    return StepDefinition(
        name="aggregate",
        type="program",
        program=ProgramStepConfig.model_validate(_program_payload(**overrides)),
    )


def test_program_workflow_model_round_trips_versioned_code_and_schemas() -> None:
    workflow = Workflow(
        workflow_id="wf-program",
        name="Program workflow",
        steps=[_program_step()],
    )

    exported = workflow.model_dump(mode="json", exclude_none=True)
    restored = Workflow.model_validate(exported)

    assert restored.steps[0].program is not None
    assert restored.steps[0].program.code == _program_payload()["code"]
    assert restored.steps[0].program.input_schema["type"] == "object"
    assert restored.steps[0].program.output_schema["properties"]["total"]["type"] == "integer"
    assert restored.model_dump(mode="json", exclude_none=True) == exported
    # Read-only programs keep their stored bytes and pinned digests.
    assert "allow_side_effects" not in exported["steps"][0]["program"]
    writer = _program_step(allow_side_effects=True).program
    assert writer is not None
    assert writer.model_dump(mode="json")["allow_side_effects"] is True
    assert ProgramStepConfig.model_validate(writer.model_dump(mode="json")).allow_side_effects


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"description": "  "}, "must not be empty"),
        ({"code": "  "}, "must not be empty"),
        ({"input_schema": {"type": "array"}}, "type 'object'"),
        (
            {"output_schema": {"type": "object", "minLength": "bad"}},
            "valid JSON Schema",
        ),
        ({"tools": ["memory_search"]}, "canonical tool IDs"),
        (
            {"tools": ["builtin:read_tool_output", "builtin:read_tool_output"]},
            "duplicate",
        ),
        ({"limits": {"max_calls": 0}}, "greater than or equal to 1"),
    ],
)
def test_program_config_rejects_invalid_contracts(
    overrides: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        ProgramStepConfig.model_validate(_program_payload(**overrides))


def test_program_requires_exact_config_and_rejects_agent_step_fields() -> None:
    with pytest.raises(ValidationError, match="requires program configuration"):
        StepDefinition(name="aggregate", type="program")

    with pytest.raises(ValidationError, match="incompatible configuration"):
        StepDefinition(
            name="aggregate",
            type="program",
            program=ProgramStepConfig.model_validate(_program_payload()),
            tool_call={"tool": "memory_search"},
        )

    with pytest.raises(ValidationError, match="cannot use agent/input/completion/review fields"):
        StepDefinition(
            name="aggregate",
            type="program",
            program=ProgramStepConfig.model_validate(_program_payload()),
            agent_override="system:research",
        )


def test_workflow_authoring_tool_schema_exposes_program_contract() -> None:
    from cognis.tools.builtin.orchestration import _WORKFLOW_STEP_AUTHORING_SCHEMA

    properties = _WORKFLOW_STEP_AUTHORING_SCHEMA["properties"]
    assert "program" in properties
    assert "program" in _WORKFLOW_STEP_AUTHORING_SCHEMA["properties"]["type"]["enum"]
    assert set(properties["program"]["required"]) == {
        "description",
        "code",
        "input_schema",
        "output_schema",
        "tools",
    }
    assert properties["program"]["properties"]["tools"]["uniqueItems"] is True


def test_program_input_and_emitted_object_use_the_declared_json_schemas() -> None:
    config = ProgramStepConfig.model_validate(_program_payload())
    workflow_engine_module._validate_program_json_value(
        config.input_schema,
        {"records": [{"id": "a"}]},
        label="program inputs",
    )
    workflow_engine_module._validate_program_json_value(
        config.output_schema,
        {"total": 1},
        label="program output",
    )

    with pytest.raises(ValueError, match="program inputs failed JSON Schema validation"):
        workflow_engine_module._validate_program_json_value(
            config.input_schema,
            {"records": "not-an-array"},
            label="program inputs",
        )
    with pytest.raises(ValueError, match="program output failed JSON Schema validation"):
        workflow_engine_module._validate_program_json_value(
            config.output_schema,
            {"total": "one"},
            label="program output",
        )


def test_workflow_step_scope_binds_program_to_owner_pinned_definition() -> None:
    step = _program_step()
    workflow = Workflow(workflow_id="wf-program", name="Program workflow", steps=[step])
    state = WorkflowState(
        effective_workflow_definition=workflow.model_dump(mode="json", exclude_none=True)
    )
    task = TaskModel(
        task_id="task-program",
        title="Program task",
        created_by="owner@example.com",
        agent_id="agent-1",
        creation_origin="owner_configured",
    )

    scope = WorkflowStepScope.build(
        task=task,
        workflow=workflow,
        state=state,
        step=step,
        session_id="session-1",
        step_run_id="step-run-1",
        logical_call_id="call-1",
        rendered_args={
            "code": step.program.code,
            "description": step.program.description,
            "inputs": {"records": []},
        },
    )

    assert scope.tool == PYTHON_EXECUTE_TOOL_NAME
    assert scope.step_run_id == "step-run-1"
    assert scope.authorized_by == "owner_configured"
    assert scope.step_definition_digest != step.program.code


def test_program_tool_allowlist_is_canonical_and_read_only() -> None:
    allowed = SimpleNamespace(
        name="read_tool_output",
        source=SimpleNamespace(type="builtin"),
        category="context",
        read_only=True,
        native_operations=[],
    )
    writable = SimpleNamespace(
        name="artifact_write",
        source=SimpleNamespace(type="builtin"),
        category="artifact",
        read_only=False,
        native_operations=[],
    )
    model_backed = SimpleNamespace(
        name="memory_search",
        source=SimpleNamespace(type="builtin"),
        category="memory",
        read_only=True,
        native_operations=[],
    )
    registry = SimpleNamespace(
        items=lambda: [
            SimpleNamespace(definition=allowed),
            SimpleNamespace(definition=writable),
            SimpleNamespace(definition=model_backed),
        ]
    )

    workflow_engine_module._validate_program_tool_allowlist(
        [stable_tool_id(allowed)],
        registry,
    )
    with pytest.raises(PermissionError, match="not marked read-only"):
        workflow_engine_module._validate_program_tool_allowlist(
            [stable_tool_id(writable)],
            registry,
        )
    workflow_engine_module._validate_program_tool_allowlist(
        [stable_tool_id(writable)], registry, allow_side_effects=True
    )
    for allow_side_effects in (False, True):
        with pytest.raises(PermissionError, match="model-backed tool"):
            workflow_engine_module._validate_program_tool_allowlist(
                [stable_tool_id(model_backed)],
                registry,
                allow_side_effects=allow_side_effects,
            )
    with pytest.raises(PermissionError, match="not in the active tool registry"):
        workflow_engine_module._validate_program_tool_allowlist(
            ["builtin:search_tool_output"],
            SimpleNamespace(items=lambda: [SimpleNamespace(definition=allowed)]),
        )


def test_python_execute_wrapper_remains_non_read_only_for_recovery() -> None:
    with pytest.raises(PermissionError, match="read_only=false"):
        workflow_engine_module._validate_program_tool_wrapper(
            SimpleNamespace(definition=SimpleNamespace(read_only=True))
        )

    workflow_engine_module._validate_program_tool_wrapper(
        SimpleNamespace(definition=SimpleNamespace(read_only=False))
    )


def test_ptc_prompt_and_workflow_skill_guidance_are_runtime_gated() -> None:
    assert "Programmatic tool execution" not in (
        build_system_instructions(PromptContext.CHAT, visible_tool_names={"web_search"}) or ""
    )
    enabled = build_system_instructions(
        PromptContext.CHAT,
        visible_tool_names={"python_execute"},
    )
    assert enabled is not None and "approval request suspends its call" in enabled
    assert enabled is not None and "kernel generation" in enabled
    assert enabled is not None and "Do not start nested agents." in enabled
    assert enabled is not None and "model-backed memory/knowledge tools" not in enabled
    assert enabled is not None and "inference APIs" not in enabled
    assert "Program workflow steps" not in build_skill_guidance(
        visible_tool_names={"python_execute"}
    )
    workflow_guidance = build_skill_guidance(
        visible_tool_names={"python_execute", "create_workflow"}
    )
    assert "Program workflow steps" in workflow_guidance
    assert "model-invoking memory/knowledge tools" in workflow_guidance
    assert "inference APIs" in workflow_guidance
    assert "description explaining what" in PYTHON_EXECUTE_DESCRIPTION
    assert "model-backed memory/knowledge tools" not in PYTHON_EXECUTE_DESCRIPTION


def test_runtime_guide_uses_only_supplied_effective_plan_values() -> None:
    guide = render_runtime_guide(
        generation="generation-42",
        executor_policy={"policy": "read-only"},
        imports=["json"],
        limits={"max_calls": 3},
        discovery={"enabled": False},
        exception_types=["ToolDenied"],
    )

    assert "generation-42" in guide
    assert "max_calls" in guide
    assert "ToolDenied" in guide
    assert "builtin:artifact_write" not in guide


def test_composer_rejects_program_when_runtime_is_disabled() -> None:
    payload = Workflow(
        workflow_id="wf-composed",
        name="Candidate",
        steps=[_program_step()],
    ).model_dump(mode="json", exclude_none=True)

    with pytest.raises(ValueError, match="enabled python_execute runtime"):
        validate_composed_workflow(payload)
    accepted = validate_composed_workflow(payload, allow_program_steps=True)
    assert accepted.steps[0].type == "program"


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_side_effects", [False, True])
async def test_recovery_fails_ambiguous_program_without_replaying_it(
    allow_side_effects: bool,
) -> None:
    # A program with write-capable tools is interrupted exactly like a read-only one.
    step = _program_step(allow_side_effects=allow_side_effects)
    workflow = Workflow(workflow_id="wf-program", name="Program workflow", steps=[step])
    dispatch = AsyncMock()
    engine = WorkflowEngine(
        session_factory=_SessionFactory(),
        providers=SimpleNamespace(llm=None),
        agent_loop=SimpleNamespace(execute_controller_tool=dispatch),
        step_evaluator=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        session_manager=SimpleNamespace(),
        event_bus=SimpleNamespace(),
        pause_waiter=PauseWaiter(),
    )
    failed = workflow_engine_module._DeterministicStepResult(
        output=StepOutput(summary="ambiguous"),
        step_run_id="step-run-1",
        step_run_status="failed",
    )
    engine._fail_deterministic_step = AsyncMock(return_value=failed)  # type: ignore[method-assign]
    latest = SimpleNamespace(
        task_id="task-program",
        step_run_id="step-run-1",
        status="running",
        output=None,
        runtime_info={
            "deterministic_substate": "executing",
            "tool_read_only": False,
            "program_execution": True,
            "allow_side_effects": allow_side_effects,
            "dispatch_started": True,
        },
    )

    result = await engine._recover_deterministic_step(
        latest,
        step_def=step,
        workflow=workflow,
    )

    assert result is failed
    message = engine._fail_deterministic_step.await_args.args[4]
    assert "was not replayed" in message
    # Recorded on the step run, so a schedule does not retry it either.
    assert engine._fail_deterministic_step.await_args.args[3]["ambiguous_side_effect"] is True
    dispatch.assert_not_awaited()


class _SessionFactory:
    def __call__(self) -> _SessionFactory:
        return self

    async def __aenter__(self) -> _SessionFactory:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_program_dispatches_normally_with_step_scope_and_emitted_outputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    step = _program_step(
        code='await cognis.emit({"count": len(inputs["rows"])})',
        inputs={"api_key": "{{ vars.api_key }}", "rows": "{{ vars.rows }}"},
        input_schema={
            "type": "object",
            "properties": {
                "api_key": {"type": "string"},
                "rows": {"type": "array"},
            },
            "required": ["api_key", "rows"],
        },
        output_schema={
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
            "additionalProperties": False,
        },
    )
    assert step.program is not None
    program_config = step.program
    workflow = Workflow(workflow_id="wf-program", name="Program workflow", steps=[step])
    state = WorkflowState(
        current_step_index=0,
        effective_workflow_definition=workflow.model_dump(mode="json", exclude_none=True),
    )
    task = TaskModel(
        task_id="task-program",
        title="Program task",
        created_by="owner@example.com",
        agent_id="agent-1",
        creation_origin="owner_configured",
    )
    agent = AgentDefinition(
        agent_id="agent-1",
        owner_email="owner@example.com",
        name="Agent",
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=PYTHON_EXECUTE_TOOL))
    registry.register(RegisteredTool(definition=READ_TOOL_OUTPUT))
    approval_started = asyncio.Event()
    approval_resolved = asyncio.Event()

    class _Guardrails:
        async def declare_workflow_step(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def evaluate(
            self,
            *,
            context: dict[str, Any],
            **_kwargs: Any,
        ) -> EvaluationResult:
            approval_started.set()
            await approval_resolved.wait()
            return EvaluationResult(
                call_id=str(context["tool_call_id"]),
                decision="approve",
            )

    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "program-state.json"))
    program_runtime = ProgramRuntime(executor_id="executor-workflow")

    class _InProcessExecutorConnection:
        executor_id = "executor-workflow"
        executor_instance_id = "instance-workflow"

        def __init__(self) -> None:
            self.calls: list[Any] = []
            self.program_tool_call_handler: Any = None
            self.program_binding: Any = None

        def register_program_tool_call_handler(self, binding: Any, handler: Any) -> None:
            self.program_binding = binding
            self.program_tool_call_handler = handler

        def unregister_program_tool_call_handler(self, binding: Any) -> None:
            if self.program_binding is binding:
                self.program_binding = None
                self.program_tool_call_handler = None

        async def tool_execute(self, call: Any, **kwargs: Any) -> ToolResult:
            before_send = kwargs.get("before_send")
            if callable(before_send):
                await before_send(self.executor_id, self.executor_instance_id)
            on_sent = kwargs.get("on_sent")
            if callable(on_sent):
                await on_sent(self.executor_id, self.executor_instance_id)
            self.calls.append(call)
            assert callable(self.program_tool_call_handler)
            runtime_metadata = {
                **(call.runtime_metadata or {}),
                "_program_runtime": program_runtime,
                "_program_rpc_call": self.program_tool_call_handler,
            }
            return ToolResult.model_validate(
                await handle_python_execute(
                    call.arguments,
                    SimpleNamespace(
                        runtime_metadata=runtime_metadata,
                        output_chunk_callback=kwargs.get("output_chunk_callback"),
                    ),
                ),
            )

    executor_connection = _InProcessExecutorConnection()
    agent_loop: Any = AgentLoop.__new__(AgentLoop)
    agent_loop.tool_router = ToolRouter(guardrails=_Guardrails(), pause_waiter=PauseWaiter())
    agent_loop._program_invocations = {}
    agent_loop._program_invocations_lock = asyncio.Lock()
    agent_loop._get_tool_registry = lambda _ctx: registry
    agent_loop._get_classified_tool_registry = lambda _ctx, current: current
    agent_loop._session_factory = None
    agent_loop._tool_classification_queue = None
    agent_loop._stale_session_step_output = AsyncMock(return_value=None)
    agent_loop._refresh_executor_eligibility = AsyncMock(return_value=True)
    agent_loop._refresh_active_executor_connection = AsyncMock(return_value=executor_connection)
    agent_loop._tool_runtime_metadata_for_call = lambda _ctx, _call: {}
    agent_loop._bind_tool_dispatch_fence = AsyncMock()
    agent_loop._sync_guardrails_terminal_result = AsyncMock()
    agent_loop._is_same_executor_transient_failure = lambda _result: False
    agent_loop._step_log_metadata = lambda _ctx: {}
    agent_loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _ctx, _call, result: result
    )
    engine = WorkflowEngine(
        session_factory=_SessionFactory(),  # type: ignore[arg-type]
        providers=SimpleNamespace(llm=None),
        agent_loop=agent_loop,
        step_evaluator=SimpleNamespace(),  # type: ignore[arg-type]
        workflow_registry=SimpleNamespace(),  # type: ignore[arg-type]
        session_manager=SimpleNamespace(
            refresh_intaris_session_policy=AsyncMock(
                return_value={"evaluation_policy_version": "hybrid_v1"}
            )
        ),
        event_bus=SimpleNamespace(),  # type: ignore[arg-type]
        pause_waiter=PauseWaiter(),
    )
    conversation = SimpleNamespace(conversation_id="conversation-1")
    session = SimpleNamespace(
        session_id="session-1",
        intaris_session_id="intaris-1",
        parent_session_id=None,
        delegation_mode=None,
        user_email="owner@example.com",
        agent_id="agent-1",
        conversation_id="conversation-1",
    )
    runtime = SimpleNamespace(
        tool_registry=registry,
        executor_connection=executor_connection,
        executor_environment=SimpleNamespace(home="/home/owner", cwd="/home/owner"),
        executor_pool=None,
        active_executor_id=executor_connection.executor_id,
        refresh_executor_pool=None,
        runtime_info={"executor_runtime_marker": "preserved"},
        cleanup=AsyncMock(side_effect=program_runtime.close),
        # The selected executor has opted into the program runtime.
        program_policy=AsyncMock(return_value=True),
    )
    finalized = workflow_engine_module._DeterministicStepResult(
        output=StepOutput(summary="done"),
        step_run_id="step-run-1",
        step_run_status="approved",
    )
    engine._persist_deterministic_checkpoint = AsyncMock()  # type: ignore[method-assign]
    engine._resolve_step_agents = AsyncMock(return_value=(agent, agent))  # type: ignore[method-assign]
    engine._reuse_or_create_step_session = AsyncMock(  # type: ignore[method-assign]
        return_value=(conversation, session, False)
    )
    engine._executor_agent_for_step = lambda *_args: agent  # type: ignore[method-assign]
    engine._task_trigger_context = AsyncMock(return_value={})  # type: ignore[method-assign]
    engine._resolve_step_runtime = AsyncMock(return_value=runtime)  # type: ignore[method-assign]
    engine._report_deterministic_step_input = AsyncMock()  # type: ignore[method-assign]
    engine._record_deterministic_tool_event = AsyncMock()  # type: ignore[method-assign]
    engine._finalize_deterministic_step = AsyncMock(return_value=finalized)  # type: ignore[method-assign]
    scoped_task: dict[str, TaskModel] = {"value": task}

    async def _refresh_scope_origin(
        _task: TaskModel, _factory: object, *, schedule_precheck: bool = False
    ) -> ScopeOrigin:
        return ScopeOrigin(scoped_task["value"], None)

    monkeypatch.setattr(
        "cognis.core.workflow_step_scope.refresh_scope_origin",
        _refresh_scope_origin,
    )
    monkeypatch.setattr(
        "cognis.core.artifact_sharing.grant_referenced_inputs",
        AsyncMock(),
    )

    execution = asyncio.create_task(
        engine._execute_tool_call_step(
            task,
            step,
            state,
            workflow,
            "step-run-1",
            {},
            WorkflowRenderer(),
            {
                "vars": {
                    "api_key": "secret-value",
                    "rows": [1, 2, 3],
                }
            },
            cancel_event=None,
        )
    )
    await approval_started.wait()
    assert not execution.done()
    assert executor_connection.calls == []
    engine._finalize_deterministic_step.assert_not_awaited()
    approval_resolved.set()
    result = await execution

    assert result is finalized
    assert len(executor_connection.calls) == 1
    tool_call = executor_connection.calls[0]
    assert tool_call.name == PYTHON_EXECUTE_TOOL_NAME
    assert tool_call.execution_scope_id == "step-run-1"
    assert tool_call.arguments["code"] == program_config.code
    assert tool_call.arguments["inputs"] == {
        "api_key": "secret-value",
        "rows": [1, 2, 3],
    }
    assert tool_call.arguments["expected_generation"] is None
    ctx = engine._record_deterministic_tool_event.await_args_list[0].args[0]
    assert ctx.step_definition.type == "program"
    assert ctx.step_definition.program is not None
    assert ctx.step_definition.program.tools == ["builtin:read_tool_output"]
    assert ctx.step_run_id == "step-run-1"
    assert ctx.runtime_info["executor_runtime_marker"] == "preserved"
    assert ctx.runtime_info["program_digest"] == workflow_engine_module._program_digest(
        program_config
    )
    assert (
        tool_call.runtime_metadata["program_runtime"]["program_digest"]
        == ctx.runtime_info["program_digest"]
    )
    assert ctx.workflow_step_scope is not None
    assert ctx.workflow_step_scope.tool == PYTHON_EXECUTE_TOOL_NAME
    finalize_args = engine._finalize_deterministic_step.await_args
    assert finalize_args is not None
    output = finalize_args.args[4]
    assert output.outputs == {"count": 3}
    assert output.metadata["program_status"] == "completed"
    assert output.metadata["program_kernel_generation"] >= 1
    assert output.metadata["program_child_call_references"] == []
    assert output.metadata["program_nested_failed"] == 0
    assert output.metadata["program_stdout_preview"] == ""
    assert "program_generation" not in output.metadata
    assert "program_call_refs" not in output.metadata
    assert "program_stdout" not in output.metadata
    tool_event = engine._record_deterministic_tool_event.await_args_list[0].args[2]
    assert tool_event.data["arguments"]["code"] == program_config.code
    assert tool_event.data["arguments"]["inputs"]["api_key"] == "[redacted]"
    assert runtime.cleanup.await_count == 1

    scoped_task["value"] = task.model_copy(update={"creation_origin": "agent_composed"})
    with pytest.raises(PermissionError, match="configured by the owner"):
        await engine._execute_tool_call_step(
            task,
            step,
            state,
            workflow,
            "step-run-2",
            {},
            WorkflowRenderer(),
            {"vars": {"api_key": "secret-value", "rows": [1]}},
            cancel_event=None,
        )
    assert len(executor_connection.calls) == 1
    assert runtime.cleanup.await_count == 2

    recovered_failure = workflow_engine_module._DeterministicStepResult(
        output=StepOutput(summary="ambiguous"),
        step_run_id="step-run-1",
        step_run_status="failed",
    )
    engine._fail_deterministic_step = AsyncMock(return_value=recovered_failure)  # type: ignore[method-assign]
    latest = SimpleNamespace(
        task_id="task-program",
        step_run_id="step-run-1",
        status="running",
        output=None,
        runtime_info={
            "deterministic_substate": "executing",
            "tool_read_only": False,
            "program_execution": True,
        },
    )
    recovered = await engine._recover_deterministic_step(
        latest,
        step_def=step,
        workflow=workflow,
    )
    assert recovered is recovered_failure
    assert len(executor_connection.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_decision", ["approve", "deny"])
async def test_program_nested_write_gets_its_own_evaluation_before_it_executes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, nested_decision: str
) -> None:
    write_note = NativeToolDefinition(
        name="write_note",
        description="Store a note.",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        source=ToolSource(type="executor"),
        category="files",
        profile_group="development",
        capabilities=["write"],
        classification_source="declared",
        classification_status="ready",
        classification_confidence=1.0,
    )
    assert write_note.read_only is False
    step = _program_step(
        code=(
            "try:\n"
            '    result = await cognis.tools.write_note(text="hello")\n'
            '    await cognis.emit({"error": False, "text": result.text})\n'
            "except Exception as exc:\n"
            '    await cognis.emit({"error": True, "text": str(exc)})'
        ),
        output_schema={
            "type": "object",
            "properties": {"error": {"type": "boolean"}, "text": {"type": "string"}},
            "required": ["error", "text"],
        },
        tools=[stable_tool_id(write_note)],
        allow_side_effects=True,
    )
    workflow = Workflow(workflow_id="wf-program", name="Program workflow", steps=[step])
    state = pin_effective_workflow(WorkflowState(current_step_index=0), workflow)
    task = TaskModel(
        task_id="task-program",
        title="Program task",
        created_by=_OWNER,
        agent_id="agent-1",
        creation_origin="owner_delegated",
        created_by_agent_id="agent-1",
        workflow_state=state,
    )
    agent = AgentDefinition(agent_id="agent-1", owner_email=_OWNER, name="Agent")
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=PYTHON_EXECUTE_TOOL))
    registry.register(RegisteredTool(definition=write_note))
    declarations: list[Any] = []
    evaluations: list[str] = []
    writes: list[dict[str, Any]] = []

    class _Guardrails:
        async def declare_workflow_step(self, declaration: Any, **_kwargs: object) -> None:
            declarations.append(declaration)

        async def evaluate(
            self, *, tool_name: str, context: dict[str, Any], **_kwargs: Any
        ) -> EvaluationResult:
            evaluations.append(tool_name)
            return EvaluationResult(
                call_id=str(context["tool_call_id"]),
                decision="approve" if tool_name == PYTHON_EXECUTE_TOOL_NAME else nested_decision,
                reasoning="Denied by policy." if nested_decision == "deny" else None,
            )

    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "program-state.json"))
    program_runtime = ProgramRuntime(executor_id="executor-workflow")

    class _InProcessExecutorConnection:
        executor_id = "executor-workflow"
        executor_instance_id = "instance-workflow"
        program_tool_call_handler: Any = None
        program_binding: Any = None

        def register_program_tool_call_handler(self, binding: Any, handler: Any) -> None:
            self.program_binding = binding
            self.program_tool_call_handler = handler

        def unregister_program_tool_call_handler(self, binding: Any) -> None:
            if self.program_binding is binding:
                self.program_binding = None
                self.program_tool_call_handler = None

        async def tool_execute(self, call: Any, **kwargs: Any) -> ToolResult:
            for hook in ("before_send", "on_sent"):
                callback = kwargs.get(hook)
                if callable(callback):
                    await callback(self.executor_id, self.executor_instance_id)
            if call.name == "write_note":
                writes.append(call.arguments)
                return ToolResult(output="stored", is_error=False)
            return ToolResult.model_validate(
                await handle_python_execute(
                    call.arguments,
                    SimpleNamespace(
                        runtime_metadata={
                            **(call.runtime_metadata or {}),
                            "_program_runtime": program_runtime,
                            "_program_rpc_call": self.program_tool_call_handler,
                        },
                        output_chunk_callback=kwargs.get("output_chunk_callback"),
                    ),
                ),
            )

    executor_connection = _InProcessExecutorConnection()
    agent_loop: Any = AgentLoop.__new__(AgentLoop)
    agent_loop.tool_router = ToolRouter(guardrails=_Guardrails(), pause_waiter=PauseWaiter())
    agent_loop._program_invocations = {}
    agent_loop._program_invocations_lock = asyncio.Lock()
    agent_loop._get_tool_registry = lambda _ctx: registry
    agent_loop._get_classified_tool_registry = lambda _ctx, current: current
    agent_loop._session_factory = None
    agent_loop._tool_classification_queue = None
    agent_loop._stale_session_step_output = AsyncMock(return_value=None)
    agent_loop._refresh_executor_eligibility = AsyncMock(return_value=True)
    agent_loop._refresh_active_executor_connection = AsyncMock(return_value=executor_connection)
    agent_loop._tool_runtime_metadata_for_call = lambda _ctx, call: {
        key: value
        for key, value in (call.runtime_metadata or {}).items()
        if key == "_program_caller"
    }
    agent_loop._bind_tool_dispatch_fence = AsyncMock()
    agent_loop._sync_guardrails_terminal_result = AsyncMock()
    agent_loop._is_same_executor_transient_failure = lambda _result: False
    agent_loop._step_log_metadata = lambda _ctx: {}
    agent_loop._record_execution_evidence = lambda *_args, **_kwargs: None
    agent_loop._flush_events_incremental = AsyncMock()
    agent_loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _ctx, _call, result: result
    )
    engine = WorkflowEngine(
        session_factory=_SessionFactory(),  # type: ignore[arg-type]
        providers=SimpleNamespace(llm=None),
        agent_loop=agent_loop,
        step_evaluator=SimpleNamespace(),  # type: ignore[arg-type]
        workflow_registry=SimpleNamespace(),  # type: ignore[arg-type]
        session_manager=SimpleNamespace(
            refresh_intaris_session_policy=AsyncMock(
                return_value={"evaluation_policy_version": "hybrid_v1"}
            )
        ),
        event_bus=SimpleNamespace(),  # type: ignore[arg-type]
        pause_waiter=PauseWaiter(),
    )
    session = SimpleNamespace(
        session_id="session-1",
        intaris_session_id="intaris-1",
        parent_session_id=None,
        delegation_mode=None,
        user_email=_OWNER,
        agent_id="agent-1",
        conversation_id="conversation-1",
    )
    runtime = SimpleNamespace(
        tool_registry=registry,
        executor_connection=executor_connection,
        executor_environment=SimpleNamespace(home="/home/owner", cwd="/home/owner"),
        executor_pool=None,
        active_executor_id=executor_connection.executor_id,
        refresh_executor_pool=None,
        runtime_info={},
        cleanup=AsyncMock(side_effect=program_runtime.close),
        program_policy=AsyncMock(return_value=True),
    )
    finalized = workflow_engine_module._DeterministicStepResult(
        output=StepOutput(summary="done"), step_run_id="step-run-1", step_run_status="approved"
    )
    engine._persist_deterministic_checkpoint = AsyncMock()  # type: ignore[method-assign]
    engine._resolve_step_agents = AsyncMock(return_value=(agent, agent))  # type: ignore[method-assign]
    engine._reuse_or_create_step_session = AsyncMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(conversation_id="conversation-1"), session, False)
    )
    engine._executor_agent_for_step = lambda *_args: agent  # type: ignore[method-assign]
    engine._task_trigger_context = AsyncMock(return_value={})  # type: ignore[method-assign]
    engine._resolve_step_runtime = AsyncMock(return_value=runtime)  # type: ignore[method-assign]
    engine._report_deterministic_step_input = AsyncMock()  # type: ignore[method-assign]
    engine._record_deterministic_tool_event = AsyncMock()  # type: ignore[method-assign]
    engine._finalize_deterministic_step = AsyncMock(return_value=finalized)  # type: ignore[method-assign]

    async def _refresh_scope_origin(
        current: TaskModel, _factory: object, *, schedule_precheck: bool = False
    ) -> ScopeOrigin:
        return ScopeOrigin(current, None, "agent-1")

    monkeypatch.setattr(
        "cognis.core.workflow_step_scope.refresh_scope_origin", _refresh_scope_origin
    )
    monkeypatch.setattr("cognis.core.artifact_sharing.grant_referenced_inputs", AsyncMock())

    result = await engine._execute_tool_call_step(
        task, step, state, workflow, "step-run-1", {}, WorkflowRenderer(), {}, cancel_event=None
    )

    assert result is finalized
    # Only the step's own call is declared; the nested write is evaluated on its own.
    assert [declaration.tool for declaration in declarations] == [PYTHON_EXECUTE_TOOL_NAME]
    assert declarations[0].authorized_by == "owner_configured"
    assert evaluations == [PYTHON_EXECUTE_TOOL_NAME, "write_note"]
    output = engine._finalize_deterministic_step.await_args.args[4]
    if nested_decision == "approve":
        assert writes == [{"text": "hello"}]
        assert output.outputs == {"error": False, "text": "stored"}
    else:
        # A denied nested call never reaches the executor; the program caught
        # the error and continued, and the step still records the failed call.
        assert writes == []
        assert output.outputs["error"] is True
        assert output.outputs["text"]
        assert output.metadata["program_nested_failed"] == 1


class _ReachedDispatch(Exception):
    pass


_OWNER = "owner@example.com"


async def _program_store(tmp_path: Path) -> tuple[Any, Any]:
    """A bootstrapped store with the owner and the owner's primary agent."""
    db = create_engine(f"sqlite+aiosqlite:///{tmp_path}/program.db")
    await run_schema_bootstrap(db)
    session_factory = create_session_factory(db)
    async with session_factory() as db_session:
        db_session.add(User(email=_OWNER, name="Owner", password_hash="x", role="user"))
        await db_session.flush()
        db_session.add(Agent(agent_id="agent-1", owner_email=_OWNER, name="Agent"))
        await db_session.commit()
    return db, session_factory


def _program_engine(
    monkeypatch: pytest.MonkeyPatch, session_factory: Any, registry: ToolRegistry
) -> tuple[WorkflowEngine, Any]:
    """A workflow engine that runs a program step up to its first dispatch effect."""
    agent = AgentDefinition(agent_id="agent-1", owner_email=_OWNER, name="Agent")
    agent_loop: Any = AgentLoop.__new__(AgentLoop)
    agent_loop._get_tool_registry = lambda _ctx: registry
    agent_loop._session_factory = session_factory
    agent_loop._tool_classification_queue = None
    engine = WorkflowEngine(
        session_factory=session_factory,
        providers=SimpleNamespace(llm=None),
        agent_loop=agent_loop,
        step_evaluator=SimpleNamespace(),  # type: ignore[arg-type]
        workflow_registry=SimpleNamespace(),  # type: ignore[arg-type]
        session_manager=SimpleNamespace(
            refresh_intaris_session_policy=AsyncMock(
                return_value={"evaluation_policy_version": "hybrid_v1"}
            )
        ),
        event_bus=SimpleNamespace(),  # type: ignore[arg-type]
        pause_waiter=PauseWaiter(),
    )
    session = SimpleNamespace(
        session_id="session-1",
        intaris_session_id="intaris-1",
        parent_session_id=None,
        delegation_mode=None,
        user_email=_OWNER,
        agent_id="agent-1",
        conversation_id="conversation-1",
    )
    runtime = SimpleNamespace(
        tool_registry=registry,
        executor_connection=SimpleNamespace(executor_id="executor-workflow"),
        executor_environment=SimpleNamespace(home="/home/owner", cwd="/home/owner"),
        executor_pool=None,
        active_executor_id="executor-workflow",
        refresh_executor_pool=None,
        runtime_info={},
        cleanup=AsyncMock(),
        program_policy=AsyncMock(return_value=True),
    )
    engine._persist_deterministic_checkpoint = AsyncMock()  # type: ignore[method-assign]
    engine._resolve_step_agents = AsyncMock(return_value=(agent, agent))  # type: ignore[method-assign]
    engine._reuse_or_create_step_session = AsyncMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(conversation_id="conversation-1"), session, False)
    )
    engine._executor_agent_for_step = lambda *_args: agent  # type: ignore[method-assign]
    engine._task_trigger_context = AsyncMock(return_value={})  # type: ignore[method-assign]
    engine._resolve_step_runtime = AsyncMock(return_value=runtime)  # type: ignore[method-assign]
    # The reported step input is the first effect after admission.
    engine._report_deterministic_step_input = AsyncMock(  # type: ignore[method-assign]
        side_effect=_ReachedDispatch
    )
    monkeypatch.setattr("cognis.core.artifact_sharing.grant_referenced_inputs", AsyncMock())
    return engine, agent_loop


async def _run_program_step(engine: WorkflowEngine, task: TaskModel, workflow: Workflow) -> None:
    state = pin_effective_workflow(WorkflowState(current_step_index=0), workflow)
    task.workflow_state = state
    await engine._execute_tool_call_step(
        task,
        workflow.steps[0],
        state,
        workflow,
        "step-run-1",
        {},
        WorkflowRenderer(),
        {},
        cancel_event=None,
    )


_OWNER_INPUT = authenticated_direct_user_origin()
# What an open channel admits for a sender who is not the verified owner.
_UNVERIFIED_INPUT = classify_origin(
    {},
    system_initiated=False,
    is_retry=False,
    delegated=False,
    workflow=False,
    managed=False,
    forked=False,
    channel_controller=False,
)


def _owner_chat_turn(context_type: str, user_origin: Any) -> Any:
    """The parts of a chat turn of the owner's primary agent that decide authority."""
    return SimpleNamespace(
        session=SimpleNamespace(
            user_email=_OWNER,
            session_id="session-chat",
            parent_session_id=None,
            delegation_mode=None,
        ),
        agent=SimpleNamespace(agent_id="agent-1", owner_email=_OWNER, agent_type="primary"),
        conversation=SimpleNamespace(
            conversation_id="conversation-chat", context=ConversationContext(type=context_type)
        ),
        task_id=None,
        step_run_id=None,
        user_origin=user_origin,
        owner_chain=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_with", "context_type", "user_origin", "runs"),
    [
        # create_task from the owner's own chat with the owner's primary agent.
        ("create_task", "web", _OWNER_INPUT, True),
        # manage_schedules from the same chat; the scheduler copies the origin.
        ("manage_schedules", "web", _OWNER_INPUT, True),
        # The verified owner on a messaging channel.
        ("manage_schedules", "signal", _OWNER_INPUT, True),
        # Anyone else on an open channel runs as the channel owner, unverified.
        ("manage_schedules", "signal", _UNVERIFIED_INPUT, False),
        # A managed agent conversation acts for its caller, not the owner.
        ("manage_schedules", "agent_work", _OWNER_INPUT, False),
        # A turn no owner input started (and tasks created before this change).
        ("create_task", "web", None, False),
    ],
)
async def test_agent_configured_program_runs_only_when_the_agent_acts_for_the_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    created_with: str,
    context_type: str,
    user_origin: Any,
    runs: bool,
) -> None:
    db, session_factory = await _program_store(tmp_path)
    workflow_row = await create_user_workflow(
        session_factory=session_factory,
        owner_email=_OWNER,
        payload={
            "name": "Program",
            "steps": [_program_step().model_dump(mode="json", exclude_none=True)],
        },
    )
    workflow = Workflow.model_validate(workflow_row.definition)
    queue = TaskQueue(
        session_factory=session_factory,
        workflow_engine=AsyncMock(),
        workflow_registry=WorkflowRegistry(session_factory),
        event_bus=EventBus(),
    )
    # The provenance the agent loop hands to create_task and manage_schedules.
    origin = AgentLoop._agent_creation_origin(_owner_chat_turn(context_type, user_origin))
    if created_with == "create_task":
        task = await queue.create_draft(
            created_by=_OWNER,
            agent_id="agent-1",
            title="Program",
            workflow_id=workflow.workflow_id,
            created_by_agent_id="agent-1",
            creation_origin=origin,
            configured_by_agent_id="agent-1",
        )
    else:
        created = await handle_schedule_tool(
            "manage_schedules",
            {
                "action": "create",
                "name": "Program",
                "schedule_type": "interval",
                "interval_seconds": 3600,
                "agent_id": "agent-1",
                "workflow_id": workflow.workflow_id,
            },
            session_factory=session_factory,
            scheduler=None,
            user_email=_OWNER,
            agent_id="agent-1",
            creation_origin=origin,
        )
        assert not created.is_error, created.output
        async with session_factory() as db_session:
            (schedule,) = await list_schedules(db_session, created_by=_OWNER)
        assert schedule.configured_by_agent_id == "agent-1"
        # What the scheduler submits when the schedule fires.
        task = await queue.submit(
            created_by=_OWNER,
            agent_id="agent-1",
            title="Program",
            workflow_id=workflow.workflow_id,
            creation_origin=schedule.creation_origin,
            source_type="scheduler",
            source_ref=schedule.schedule_id,
        )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=PYTHON_EXECUTE_TOOL))
    registry.register(RegisteredTool(definition=READ_TOOL_OUTPUT))
    engine, _agent_loop = _program_engine(monkeypatch, session_factory, registry)

    if runs:
        with pytest.raises(_ReachedDispatch):
            await _run_program_step(engine, task, workflow)
        step_ctx = engine._report_deterministic_step_input.await_args.args[0]
        # Intaris receives the owner's configured scope; the audit names the agent.
        assert step_ctx.workflow_step_scope.authorized_by == "owner_configured"
        runtime_info = engine._persist_deterministic_checkpoint.await_args_list[0].kwargs[
            "runtime_info"
        ]
        assert runtime_info["scope_authority"] == "owner_delegated"
        assert runtime_info["scope_authorizing_agent_id"] == "agent-1"
    else:
        with pytest.raises(PermissionError, match="configured by the owner"):
            await _run_program_step(engine, task, workflow)
        engine._report_deterministic_step_input.assert_not_awaited()
    await db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "user_origin", "concurrent", "origin", "configured_by"),
    [
        # Renaming does not touch what the task runs.
        ({"title": "Renamed"}, None, False, "owner_configured", None),
        # A replaced workflow carries the replacing agent's authority.
        ({"workflow_id": "replacement"}, _OWNER_INPUT, False, "owner_delegated", "agent-1"),
        ({"workflow_id": "replacement"}, None, False, "agent_composed", "agent-1"),
        # The owner's agent swapped in and granted another workflow after this
        # call read the task: writing back the workflow it read must not keep
        # that grant.
        ({"workflow_id": "original"}, None, True, "owner_delegated", "agent-owner"),
    ],
)
async def test_agent_workflow_replacement_re_derives_task_authority(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: dict[str, Any],
    user_origin: Any,
    concurrent: bool,
    origin: str,
    configured_by: str | None,
) -> None:
    db, session_factory = await _program_store(tmp_path)
    workflows = {}
    for name in ("original", "replacement", "concurrent"):
        row = await create_user_workflow(
            session_factory=session_factory,
            owner_email=_OWNER,
            payload={
                "name": name,
                "steps": [_program_step().model_dump(mode="json", exclude_none=True)],
            },
        )
        workflows[name] = row.workflow_id
    queue = TaskQueue(
        session_factory=session_factory,
        workflow_engine=AsyncMock(),
        workflow_registry=WorkflowRegistry(session_factory),
        event_bus=EventBus(),
    )
    task = await queue.create_draft(
        created_by=_OWNER,
        agent_id="agent-1",
        title="Program",
        workflow_id=workflows["original"],
        creation_origin="owner_configured",
    )
    loop: Any = AgentLoop.__new__(AgentLoop)
    loop.session_manager = SimpleNamespace(session_factory=session_factory)
    loop._workflow_registry = WorkflowRegistry(session_factory)
    loop._event_bus = None
    turn = _owner_chat_turn("web", user_origin)
    ctx = StepContext(
        step_definition=StepDefinition(name="chat", type="run", prompt=""),
        session=SimpleNamespace(**vars(turn.session)),  # type: ignore[arg-type]
        conversation=ConversationModel(
            conversation_id="conversation-chat",
            user_email=_OWNER,
            agent_id="agent-1",
            context=ConversationContext(type="web"),
        ),
        agent=AgentDefinition(agent_id="agent-1", owner_email=_OWNER, name="Agent"),
        user_origin=user_origin,
    )
    resolved = {
        key: workflows.get(value, value) if key == "workflow_id" else value
        for key, value in arguments.items()
    }
    if concurrent:

        async def _read_then_concurrent_replacement(db_session: Any, task_id: str) -> Any:
            row = await get_task(db_session, task_id)
            async with session_factory() as other:
                await update_task_fields(
                    other,
                    task_id,
                    workflow_id=workflows["concurrent"],
                    creation_origin="owner_delegated",
                    configured_by_agent_id="agent-owner",
                )
                await other.commit()
            return row

        monkeypatch.setattr("cognis.store.queries.get_task", _read_then_concurrent_replacement)

    result = await loop._handle_orchestration_tool(
        ToolCall(
            call_id="update-task",
            name="update_task",
            arguments={"task_id": task.task_id, **resolved},
        ),
        ctx=ctx,
        events_to_record=[],
    )

    assert result.is_error is concurrent, result.output
    async with session_factory() as db_session:
        row = await get_task(db_session, task.task_id)
    assert row is not None
    assert row.creation_origin == origin
    assert row.configured_by_agent_id == configured_by
    if concurrent:
        assert row.workflow_id == workflows["concurrent"]
    await db.dispose()


@pytest.mark.asyncio
async def test_owner_workflow_edit_clears_the_agent_attribution_of_an_agent_created_task(
    tmp_path: Path,
) -> None:
    db, session_factory = await _program_store(tmp_path)
    step = _program_step().model_dump(mode="json", exclude_none=True)
    row = await create_user_workflow(
        session_factory=session_factory,
        owner_email=_OWNER,
        payload={"name": "Program", "steps": [step]},
    )
    queue = TaskQueue(
        session_factory=session_factory,
        workflow_engine=AsyncMock(),
        workflow_registry=WorkflowRegistry(session_factory),
        event_bus=EventBus(),
    )
    # What create_task records for the owner's agent acting for the owner.
    task = await queue.create_draft(
        created_by=_OWNER,
        agent_id="agent-1",
        title="Program",
        workflow_id=row.workflow_id,
        created_by_agent_id="agent-1",
        creation_origin="owner_delegated",
        configured_by_agent_id="agent-1",
    )
    assert (await refresh_scope_origin(task, session_factory)).authorizing_agent_id == "agent-1"

    step["program"]["description"] = "The owner's own version."
    await update_user_workflow(
        session_factory=session_factory,
        owner_email=_OWNER,
        workflow_id=row.workflow_id,
        payload={"steps": [step]},
    )

    # Still the owner's grant, but no agent wrote the code that now runs, also
    # not for a rerun of the task.
    async with session_factory() as db_session:
        await db_session.execute(
            sa_update(Task).where(Task.task_id == task.task_id).values(status="failed")
        )
        await db_session.commit()
    queue._launch_task_run = lambda _task: None  # type: ignore[method-assign]
    rerun = (await queue.rerun_task(task.task_id)).task
    assert rerun.task_id != task.task_id
    for current in (task, rerun):
        edited = await refresh_scope_origin(current, session_factory)
        assert edited.task.creation_origin == "owner_delegated"
        assert edited.authorizing_agent_id is None
    await db.dispose()


def _access(**overrides: Any) -> RuntimeAccessContext:
    values: dict[str, Any] = {
        "user_email": _OWNER,
        "agent_id": "agent-1",
        "agent_owner_email": _OWNER,
        "agent_type": "primary",
        "session_id": "session-chat",
        "conversation_id": "conversation-chat",
    }
    return RuntimeAccessContext(**(values | overrides))


@pytest.mark.parametrize("owner_admitted", [True, False])
@pytest.mark.parametrize(
    ("access", "context", "expected"),
    [
        (_access(), ConversationContext(type="web"), "owner_delegated"),
        # The owner talking to the agent through a messaging channel.
        (_access(), ConversationContext(type="signal"), "owner_delegated"),
        # A shared agent used by another user.
        (
            _access(user_email="guest@example.com"),
            ConversationContext(type="web"),
            "agent_composed",
        ),
        # The owner's specialist agent is not the primary agent.
        (_access(agent_type="secondary"), ConversationContext(type="web"), "agent_composed"),
        # Delegated children and task steps act for their parent work, not the owner.
        (
            _access(parent_session_id="session-parent", delegation_mode="delegate"),
            ConversationContext(type="web"),
            "agent_composed",
        ),
        (
            _access(task_id="task-1", step_run_id="step-run-1", workflow_step=True),
            ConversationContext(type="task"),
            "agent_composed",
        ),
        # Task-control chat and managed agent or channel conversations.
        (
            _access(task_id="task-1", control_surface="task_control"),
            ConversationContext(type="web", platform_data={"kind": "task_control"}),
            "agent_composed",
        ),
        (_access(), ConversationContext(type="agent_work"), "agent_composed"),
        (
            _access(),
            ConversationContext(
                type="agent_work",
                platform_data={"kind": "agent_work", "managed_conversation_kind": "channel"},
            ),
            "agent_composed",
        ),
        (None, ConversationContext(type="web"), "agent_composed"),
        (_access(), None, "agent_composed"),
    ],
)
def test_only_the_owners_primary_agent_in_the_owners_chat_acts_for_the_owner(
    access: RuntimeAccessContext | None,
    context: ConversationContext | None,
    expected: str,
    owner_admitted: bool,
) -> None:
    # Without the owner's authenticated input nothing acts for the owner.
    assert agent_creation_origin(access, context, owner_admitted=owner_admitted) == (
        expected if owner_admitted else "agent_composed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner_override", "allow_side_effects", "admitted"),
    [
        # No override: Cognis classifies a calendar getter as a read.
        (None, False, True),
        # The owner's classification override wins over the inferred read.
        (["write"], False, False),
        # A write-capable tool is admitted only with the step's explicit opt-in.
        (["write"], True, True),
    ],
)
async def test_program_admits_mcp_tools_by_cognis_read_only_classification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    owner_override: list[str] | None,
    allow_side_effects: bool,
    admitted: bool,
) -> None:
    db, session_factory = await _program_store(tmp_path)
    events_tool = NativeToolDefinition(
        name="mcp_googleworkspace__get_events",
        description="Retrieves events from a Google Calendar.",
        parameters={"type": "object", "properties": {"max_results": {"type": "integer"}}},
        source=ToolSource(
            type="intaris_mcp",
            server_name="googleworkspace",
            server_id="mcp_ea922c3fecc7",
            raw_tool_name="get_events",
        ),
        category="mcp",
        annotations={"readOnlyHint": True},
    )
    # The live MCP definition never carries a read-only declaration itself.
    assert events_tool.read_only is False
    tool_id = stable_tool_id(events_tool)
    if owner_override is not None:
        async with session_factory() as db_session:
            await upsert_tool_classification_override(
                db_session,
                scope_key=_OWNER,
                owner_email=_OWNER,
                tool_id=tool_id,
                profile_group="office",
                capabilities=owner_override,
            )
            await db_session.commit()

    step = _program_step(tools=[tool_id], allow_side_effects=allow_side_effects)
    workflow = Workflow(workflow_id="wf-program", name="Program workflow", steps=[step])
    task = await TaskQueue(
        session_factory=session_factory,
        workflow_engine=AsyncMock(),
        workflow_registry=WorkflowRegistry(session_factory),
        event_bus=EventBus(),
    ).create_draft(
        created_by=_OWNER,
        agent_id="agent-1",
        title="Program task",
        creation_origin="owner_configured",
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=PYTHON_EXECUTE_TOOL))
    registry.register(RegisteredTool(definition=events_tool))
    engine, agent_loop = _program_engine(monkeypatch, session_factory, registry)

    if admitted:
        with pytest.raises(_ReachedDispatch):
            await _run_program_step(engine, task, workflow)
        # The plan the program then runs with offers the tool the preflight admitted.
        step_ctx = engine._report_deterministic_step_input.await_args.args[0]
        _binding, plan = AgentLoop._build_program_runtime_context(
            agent_loop,
            step_ctx,
            ToolCall(
                call_id="program-call",
                name=PYTHON_EXECUTE_TOOL_NAME,
                arguments={"code": step.program.code},
                execution_scope_id="step-run-1",
            ),
            AgentLoop._get_classified_tool_registry(agent_loop, step_ctx, registry),
            SimpleNamespace(executor_id="executor-workflow", executor_instance_id="instance-1"),
        )
        assert [entry.tool_id for entry in plan.tools] == [tool_id]
        assert plan.read_only_required is not allow_side_effects
    else:
        with pytest.raises(PermissionError, match="is not marked read-only"):
            await _run_program_step(engine, task, workflow)
        engine._report_deterministic_step_input.assert_not_awaited()
        assert not any(
            call.kwargs.get("runtime_info", {}).get("dispatch_started")
            for call in engine._persist_deterministic_checkpoint.await_args_list
        )
    await db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_read_only_program_reads_schedule_health_but_cannot_change_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, delete: bool
) -> None:
    db, session_factory = await _program_store(tmp_path)
    async with session_factory() as db_session:
        db_session.add(User(email="other@example.com", name="Other", password_hash="x"))
        await db_session.commit()
    created = await handle_schedule_tool(
        "manage_schedules",
        {"action": "create", "name": "Nightly", "schedule_type": "cron", "cron_expr": "0 3 * * *"},
        session_factory=session_factory,
        scheduler=None,
        user_email=_OWNER,
        agent_id="agent-1",
    )
    assert not created.is_error, created.output
    async with session_factory() as db_session:
        schedule_id = (await list_schedules(db_session))[0].schedule_id
        await db_session.execute(
            sa_update(Schedule)
            .where(Schedule.schedule_id == schedule_id)
            .values(enabled=False, disabled_reason="auto_disabled", consecutive_errors=3)
        )
        await db_session.commit()
    queue = TaskQueue(
        session_factory=session_factory,
        workflow_engine=AsyncMock(),
        workflow_registry=WorkflowRegistry(session_factory),
        event_bus=EventBus(),
    )
    for index in range(3):
        await queue.create_draft(
            created_by=_OWNER,
            agent_id="agent-1",
            title=f"Nightly run {index}",
            source_type="scheduler",
            source_ref=schedule_id,
        )
    # Neither unscheduled tasks nor another user's tasks show up.
    await queue.create_draft(created_by=_OWNER, agent_id="agent-1", title="Manual")
    await queue.create_draft(
        created_by="other@example.com",
        agent_id="agent-1",
        title="Other user's run",
        source_type="scheduler",
        source_ref=schedule_id,
    )

    step = _program_step(
        code=(
            "import json\n"
            "status = json.loads((await cognis.tools.manage_schedules(\n"
            '    action="status", schedule_id=inputs["schedule_id"])).text)\n'
            "runs = json.loads((await cognis.tools.list_tasks(\n"
            '    schedule_id=inputs["schedule_id"])).text)\n'
            "result = {\n"
            '    "enabled": status["enabled"],\n'
            '    "disabled_reason": status["disabled_reason"],\n'
            '    "titles": sorted(task["title"] for task in runs["tasks"]),\n'
            "}\n"
            'if inputs["delete"]:\n'
            "    deleted = await cognis.tools.manage_schedules(\n"
            '        action="delete", schedule_id=inputs["schedule_id"])\n'
            '    result["delete_refused"] = deleted.is_error\n'
            "await cognis.emit(result)"
        ),
        inputs={"schedule_id": schedule_id, "delete": delete},
        input_schema={
            "type": "object",
            "properties": {"schedule_id": {"type": "string"}, "delete": {"type": "boolean"}},
            "required": ["schedule_id"],
        },
        output_schema={"type": "object"},
        tools=["builtin:manage_schedules", "builtin:list_tasks"],
    )
    workflow = Workflow(workflow_id="wf-health", name="Health", steps=[step])
    state = pin_effective_workflow(WorkflowState(current_step_index=0), workflow)
    task = await queue.create_draft(
        created_by=_OWNER,
        agent_id="agent-1",
        title="Health check",
        creation_origin="owner_configured",
    )
    task = task.model_copy(update={"workflow_state": state})
    agent = AgentDefinition(agent_id="agent-1", owner_email=_OWNER, name="Agent")
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=PYTHON_EXECUTE_TOOL))
    registry.register(RegisteredTool(definition=MANAGE_SCHEDULES_TOOL))
    registry.register(RegisteredTool(definition=LIST_TASKS_TOOL))

    class _Guardrails:
        async def declare_workflow_step(self, *_args: object, **_kwargs: object) -> None:
            return None

        deny_tools: set[str] = set()

        async def evaluate(
            self, *, tool_name: str, context: dict[str, Any], **_kwargs: Any
        ) -> EvaluationResult:
            return EvaluationResult(
                call_id=str(context["tool_call_id"]),
                decision="deny" if tool_name in self.deny_tools else "approve",
            )

    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "program-state.json"))
    program_runtime = ProgramRuntime(executor_id="executor-workflow")

    class _InProcessExecutorConnection:
        executor_id = "executor-workflow"
        executor_instance_id = "instance-workflow"
        program_tool_call_handler: Any = None
        program_binding: Any = None

        def register_program_tool_call_handler(self, binding: Any, handler: Any) -> None:
            self.program_binding = binding
            self.program_tool_call_handler = handler

        def unregister_program_tool_call_handler(self, binding: Any) -> None:
            if self.program_binding is binding:
                self.program_binding = None
                self.program_tool_call_handler = None

        async def tool_execute(self, call: Any, **kwargs: Any) -> ToolResult:
            for hook in ("before_send", "on_sent"):
                callback = kwargs.get(hook)
                if callable(callback):
                    await callback(self.executor_id, self.executor_instance_id)
            return ToolResult.model_validate(
                await handle_python_execute(
                    call.arguments,
                    SimpleNamespace(
                        runtime_metadata={
                            **(call.runtime_metadata or {}),
                            "_program_runtime": program_runtime,
                            "_program_rpc_call": self.program_tool_call_handler,
                        },
                        output_chunk_callback=kwargs.get("output_chunk_callback"),
                    ),
                ),
            )

    executor_connection = _InProcessExecutorConnection()
    agent_loop: Any = AgentLoop.__new__(AgentLoop)
    guardrails = _Guardrails()
    agent_loop.tool_router = ToolRouter(
        guardrails=guardrails, pause_waiter=PauseWaiter(), session_factory=session_factory
    )
    agent_loop.session_manager = SimpleNamespace(session_factory=session_factory)
    agent_loop._program_invocations = {}
    agent_loop._program_invocations_lock = asyncio.Lock()
    agent_loop._get_tool_registry = lambda _ctx: registry
    agent_loop._get_classified_tool_registry = lambda _ctx, current: current
    agent_loop._session_factory = session_factory
    agent_loop._tool_classification_queue = None
    agent_loop._stale_session_step_output = AsyncMock(return_value=None)
    agent_loop._refresh_executor_eligibility = AsyncMock(return_value=True)
    agent_loop._refresh_active_executor_connection = AsyncMock(return_value=executor_connection)
    # Trusted call metadata the real runtime-metadata builder forwards to the router.
    agent_loop._tool_runtime_metadata_for_call = lambda _ctx, call: {
        key: value
        for key, value in (call.runtime_metadata or {}).items()
        if key in {"_program_caller", "read_only_required"}
    }
    agent_loop._bind_tool_dispatch_fence = AsyncMock()
    agent_loop._sync_guardrails_terminal_result = AsyncMock()
    agent_loop._is_same_executor_transient_failure = lambda _result: False
    agent_loop._step_log_metadata = lambda _ctx: {}
    agent_loop._record_execution_evidence = lambda *_args, **_kwargs: None
    agent_loop._flush_events_incremental = AsyncMock()
    agent_loop.persist_controller_tool_output = AsyncMock(
        side_effect=lambda _ctx, _call, result: result
    )
    engine = WorkflowEngine(
        session_factory=session_factory,
        providers=SimpleNamespace(llm=None),
        agent_loop=agent_loop,
        step_evaluator=SimpleNamespace(),  # type: ignore[arg-type]
        workflow_registry=SimpleNamespace(),  # type: ignore[arg-type]
        session_manager=SimpleNamespace(
            refresh_intaris_session_policy=AsyncMock(
                return_value={"evaluation_policy_version": "hybrid_v1"}
            )
        ),
        event_bus=SimpleNamespace(),  # type: ignore[arg-type]
        pause_waiter=PauseWaiter(),
    )
    session = SimpleNamespace(
        session_id="session-1",
        intaris_session_id="intaris-1",
        parent_session_id=None,
        delegation_mode=None,
        user_email=_OWNER,
        agent_id="agent-1",
        conversation_id="conversation-1",
    )
    runtime = SimpleNamespace(
        tool_registry=registry,
        executor_connection=executor_connection,
        executor_environment=SimpleNamespace(home="/home/owner", cwd="/home/owner"),
        executor_pool=None,
        active_executor_id=executor_connection.executor_id,
        refresh_executor_pool=None,
        runtime_info={},
        cleanup=AsyncMock(side_effect=program_runtime.close),
        program_policy=AsyncMock(return_value=True),
    )
    finalized = workflow_engine_module._DeterministicStepResult(
        output=StepOutput(summary="done"), step_run_id="step-run-1", step_run_status="approved"
    )
    engine._persist_deterministic_checkpoint = AsyncMock()  # type: ignore[method-assign]
    engine._resolve_step_agents = AsyncMock(return_value=(agent, agent))  # type: ignore[method-assign]
    engine._reuse_or_create_step_session = AsyncMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(conversation_id="conversation-1"), session, False)
    )
    engine._executor_agent_for_step = lambda *_args: agent  # type: ignore[method-assign]
    engine._task_trigger_context = AsyncMock(return_value={})  # type: ignore[method-assign]
    engine._resolve_step_runtime = AsyncMock(return_value=runtime)  # type: ignore[method-assign]
    engine._report_deterministic_step_input = AsyncMock()  # type: ignore[method-assign]
    engine._record_deterministic_tool_event = AsyncMock()  # type: ignore[method-assign]
    engine._finalize_deterministic_step = AsyncMock(return_value=finalized)  # type: ignore[method-assign]
    monkeypatch.setattr("cognis.core.artifact_sharing.grant_referenced_inputs", AsyncMock())

    result = await engine._execute_tool_call_step(
        task,
        step,
        state,
        workflow,
        "step-run-1",
        {},
        WorkflowRenderer(),
        {},
        cancel_event=None,
    )

    assert result is finalized
    output = engine._finalize_deterministic_step.await_args.args[4]
    if delete:
        # A read-only program cannot delete the schedule: the call is denied and
        # the program fails.
        assert output.summary.startswith("Program failed")
        assert "read-only restriction" in (output.error or "")
        # The summary names the cause, not only the program's description.
        # It comes first, so the start a precheck shows carries it.
        assert "read-only restriction" in output.summary[:200]
    else:
        assert output.outputs == {
            "enabled": False,
            "disabled_reason": "auto_disabled",
            "titles": ["Nightly run 0", "Nightly run 1", "Nightly run 2"],
        }

        # A deterministic tool_call step (also what prechecks run) reads the same runs.
        runs_step = StepDefinition(
            name="runs",
            type="tool_call",
            tool_call={"tool": "list_tasks", "args": {"schedule_id": schedule_id}},
        )
        runs_workflow = Workflow(workflow_id="wf-health", name="Health", steps=[runs_step])
        runs_state = pin_effective_workflow(WorkflowState(current_step_index=0), runs_workflow)
        await engine._execute_tool_call_step(
            task.model_copy(update={"workflow_state": runs_state}),
            runs_step,
            runs_state,
            runs_workflow,
            "step-run-2",
            {},
            WorkflowRenderer(),
            {},
            cancel_event=None,
        )
        runs_output = engine._finalize_deterministic_step.await_args.args[4]
        assert runs_output.error is None, runs_output.summary
        assert sorted(task["title"] for task in runs_output.outputs["tasks"]) == [
            "Nightly run 0",
            "Nightly run 1",
            "Nightly run 2",
        ]

        async def run_status_step(step_run_id: str) -> StepOutput:
            await engine._execute_tool_call_step(
                task.model_copy(update={"workflow_state": runs_state}),
                runs_step,
                runs_state,
                runs_workflow,
                step_run_id,
                {},
                WorkflowRenderer(),
                {},
                cancel_event=None,
            )
            return engine._finalize_deterministic_step.await_args.args[4]

        # A read Intaris denies returns no task data.
        guardrails.deny_tools.add("list_tasks")
        denied_output = await run_status_step("step-run-3")
        assert denied_output.error
        assert "tasks" not in denied_output.outputs
        guardrails.deny_tools.clear()
        # Without a hybrid_v1 policy there is no step declaration; the read is
        # evaluated as an ordinary call and still returns the runs.
        engine._session_manager.refresh_intaris_session_policy.return_value = {}
        legacy_output = await run_status_step("step-run-4")
        assert legacy_output.error is None, legacy_output.summary
        assert len(legacy_output.outputs["tasks"]) == 3
    async with session_factory() as db_session:
        assert [row.schedule_id for row in await list_schedules(db_session)] == [schedule_id]
    await db.dispose()
