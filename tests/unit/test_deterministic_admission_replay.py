"""Deterministic steps across restarts against Intaris' one-admission-per-call ledger.

Intaris approves each logical call once and answers any later admission of the
same logical call with ``duplicate_admission`` (``intaris/audit.py``). The fake
below enforces that contract, so these tests fail whenever a controller path
presents an already admitted call again instead of reconciling it.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from cognis.core.events import EventBus
from cognis.core.task_execution import (
    TaskExecutionFence,
    TaskExecutionStore,
    bind_task_execution_fence,
    reset_task_execution_fence,
)
from cognis.core.task_queue import TaskQueue, _row_to_task_model
from cognis.core.tool_router import ToolRouter
from cognis.core.workflow_step_scope import WorkflowStepDeclarationError, WorkflowStepReceipt
from cognis.models.session import EventAppendResult, EventReadResult
from cognis.models.task import TaskStatus
from cognis.models.tool import EvaluationResult, ToolDefinition, ToolResult, ToolSource
from cognis.models.workflow import StepDefinition, Workflow, WorkflowState
from cognis.providers.circuit_breaker import CircuitBreakerError
from cognis.providers.executor.delivery import ExecutorDeliveryError
from cognis.providers.guardrails.conflicts import EvaluationConflict
from cognis.providers.guardrails.errors import (
    IntarisCircuitBreakerError,
    IntarisDependencyError,
    IntarisHTTPError,
    IntarisTransportError,
)
from cognis.store.models import StepRun
from cognis.store.models import Task as TaskRow
from cognis.store.queries import create_task
from cognis.tools.executor.definitions import executor_tool_definitions
from cognis.tools.registry import RegisteredTool
from tests.unit.test_skill_runtime_recovery import _runtime

WRITE_TOOL = next(tool for tool in executor_tool_definitions() if tool.name == "write")


class _IntarisLedger:
    """Intaris admission, declaration and event contracts used by deterministic steps."""

    def __init__(self) -> None:
        self.admissions: list[str] = []
        self.conflicts: list[str] = []
        self.stale_admissions = False
        self.denials = 0
        self._admitted: set[tuple[str, str]] = set()
        self._declarations: dict[tuple[str, str], str] = {}
        self._events: dict[str, list[dict]] = {}
        self._keys: set[str] = set()
        self.report_reasoning = AsyncMock()

    async def declare_workflow_step(self, declaration, *, user_email, agent_id):
        key = (declaration.session_id, declaration.logical_call_id)
        digest = declaration.declaration_digest
        if self._declarations.setdefault(key, digest) != digest:
            raise WorkflowStepDeclarationError("workflow_step_conflict")
        return WorkflowStepReceipt(ok=True, declaration_digest=digest, admission_revision=1)

    async def evaluate(
        self,
        session_id,
        tool_name,
        arguments,
        context=None,
        *,
        workflow_binding=None,
        process_binding=None,
    ):
        logical = (
            workflow_binding.declaration.logical_call_id
            if workflow_binding is not None
            else uuid4().hex
        )
        if self.stale_admissions or (session_id, logical) in self._admitted:
            self.conflicts.append(logical)
            raise EvaluationConflict(
                "duplicate_admission", "Logical call already admitted; reconcile before retry"
            )
        if self.denials:
            self.denials -= 1
            return EvaluationResult(call_id=uuid4().hex, decision="deny", path="llm")
        self._admitted.add((session_id, logical))
        self.admissions.append(logical)
        return EvaluationResult(call_id=uuid4().hex, decision="approve", path="fast")

    async def record_events(self, *, session_id, events, idempotency_key=None, **_kwargs):
        log = self._events.setdefault(session_id, [])
        first = len(log) + 1
        if idempotency_key not in self._keys:
            self._keys.add(idempotency_key)
            for event in events:
                log.append({"seq": len(log) + 1, "type": event.type, "data": dict(event.data)})
        return EventAppendResult(ok=True, count=len(events), first_seq=first, last_seq=len(log))

    async def read_events(self, *, session_id, after_seq=0, limit=100, **_kwargs):
        log = self._events.get(session_id, [])
        return EventReadResult(
            events=[event for event in log if event["seq"] > after_seq],
            last_seq=len(log),
            has_more=False,
        )


async def _durable_runtime(tmp_path, monkeypatch):
    """Real engine, controller dispatch, router and task fence; Intaris is the ledger."""
    db, factory, engine, task, workflow, loop, calls, connection = await _runtime(
        tmp_path, monkeypatch
    )
    ledger = _IntarisLedger()
    engine._providers.guardrails = ledger
    loop.artifact_store = engine._agent_loop.artifact_store
    loop.tool_output_store = None
    loop._session_factory = factory
    loop._tool_classification_queue = None
    loop.tool_router = ToolRouter(
        guardrails=ledger, session_factory=factory, artifact_store=loop.artifact_store
    )
    # Recovery and receipt settlement run on the production agent loop.
    engine._agent_loop = loop
    # Production binds transport evidence durably; recovery depends on it.
    del loop._bind_tool_dispatch_fence
    engine._session_manager.refresh_intaris_session_policy = AsyncMock(
        return_value={"evaluation_policy_version": "hybrid_v1"}
    )
    return SimpleNamespace(
        db=db,
        factory=factory,
        engine=engine,
        task=task,
        workflow=workflow,
        calls=calls,
        connection=connection,
        ledger=ledger,
    )


class _Controller:
    """One controller process owning task execution until it stops."""

    def __init__(self, store: TaskExecutionStore) -> None:
        self.store = store

    @classmethod
    def start(cls, factory) -> _Controller:
        return cls(
            TaskExecutionStore(
                factory, owner_id=uuid4().hex, max_active_global=2, max_active_per_agent=2
            )
        )

    async def run(self, rt, claim, workflow):
        async with rt.factory() as db:
            task = _row_to_task_model(await db.get(TaskRow, claim.task_id))
        fence = TaskExecutionFence(self.store, claim, asyncio.Event())
        token = bind_task_execution_fence(fence)
        try:
            return await rt.engine.execute_workflow(task, workflow)
        finally:
            reset_task_execution_fence(token)
            await fence.close()


async def _make_due(rt, task_id: str) -> None:
    async with rt.factory() as db:
        row = await db.get(TaskRow, task_id)
        row.scheduled_for = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()


async def _next_scheduled_task(rt, task_id: str):
    async with rt.factory() as db:
        await create_task(
            db,
            task_id=task_id,
            created_by=rt.task.created_by,
            agent_id=rt.task.agent_id,
            title="Next scheduled run",
            status="running",
            source_type="scheduler",
            delivery_mode="preferred_channel",
            workflow_state=WorkflowState().model_dump(mode="json"),
        )
        await db.commit()


async def _retry_task(rt, task_id: str):
    """Use the production retry_task transition and launch its claimed run."""
    queue = TaskQueue(
        session_factory=rt.factory,
        workflow_engine=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        event_bus=EventBus(),
    )
    launched = []
    queue._launch_claimed_task_run = lambda _task, claim: launched.append(claim)
    await queue.retry_failed_task(task_id)
    return _Controller(queue._execution_store), launched[0]


async def _step_run_renders(rt) -> list[str]:
    async with rt.factory() as db:
        runs = (await db.execute(select(StepRun).order_by(StepRun.started_at))).scalars()
        return [(run.runtime_info or {})["render"]["rendered_args_digest"] for run in runs]


def _outcome(task) -> str:
    return json.dumps(task.workflow_state.step_outputs, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", ["http", "circuit"])
async def test_deterministic_session_outage_defers_and_recovers(tmp_path, monkeypatch, outage):
    rt = await _durable_runtime(tmp_path, monkeypatch)
    original = rt.engine._reuse_or_create_step_session.return_value
    request = httpx.Request("POST", "https://intaris.example.org/session")
    failure: IntarisDependencyError = IntarisHTTPError(
        httpx.HTTPStatusError(
            "unavailable", request=request, response=httpx.Response(503, request=request)
        ),
        operation="create_session",
    )
    if outage == "circuit":
        failure = IntarisCircuitBreakerError(CircuitBreakerError(), operation="create_session")
    rt.engine._reuse_or_create_step_session.side_effect = [failure, original, original]
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        first = await controller.run(rt, claim, rt.workflow)
        assert first.status == TaskStatus.READY
        async with rt.factory() as db:
            run = (await db.execute(select(StepRun))).scalars().one()
            run_id = run.step_run_id
            assert run.status == "running"
        for _ in range(2):
            await _make_due(rt, rt.task.task_id)
            claim = await controller.store.claim_ready()
            result = await controller.run(rt, claim, rt.workflow)
            if result.status == TaskStatus.COMPLETED:
                break
        assert result.status == TaskStatus.COMPLETED, _outcome(result)
        async with rt.factory() as db:
            runs = (
                (await db.execute(select(StepRun).where(StepRun.step_name == "transport_assets")))
                .scalars()
                .all()
            )
            assert len(runs) == 1
            assert runs[0].step_run_id == run_id
        assert rt.ledger.conflicts == []
        events = [event for stream in rt.ledger._events.values() for event in stream]
        for event_type in ("tool_call", "tool_result"):
            identities = [
                event["data"]["call_id"] for event in events if event["type"] == event_type
            ]
            assert identities
            assert len(identities) == len(set(identities))
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_read_only_step_survives_restart_after_admission(tmp_path, monkeypatch):
    rt = await _durable_runtime(tmp_path, monkeypatch)
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        # The executor drops while preparing assets: the call is admitted, then
        # proven unsent, and the task waits for its executor.
        deferred = await first.run(rt, claim, rt.workflow)
        assert deferred.status == TaskStatus.READY
        assert len(rt.ledger.admissions) == 1

        # A new controller takes over the deferred task.
        await _make_due(rt, rt.task.task_id)
        second = _Controller.start(rt.factory)
        resumed = await second.run(rt, await second.store.claim_ready(), rt.workflow)
        assert resumed.status == TaskStatus.COMPLETED, _outcome(resumed)
        assert resumed.workflow_state.step_outputs["transport_assets"]["outputs"] == {
            "python": "/isolated/bin/python"
        }
        assert len(rt.calls) == 2
        original = rt.ledger.admissions[0]
        assert rt.ledger.admissions == [original, f"{original}.a1"]
        assert rt.ledger.conflicts == []

        # The next scheduled run shares the Intaris session and is not blocked.
        await _next_scheduled_task(rt, "task-next-run")
        claim = await second.store.claim_existing("task-next-run", statuses={"running"})
        following = await second.run(rt, claim, rt.workflow)
        assert following.status == TaskStatus.COMPLETED, _outcome(following)
        assert len(rt.ledger.admissions) == 3
        assert original not in rt.ledger.admissions[2]
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_retry_task_reruns_a_failed_read_only_step(tmp_path, monkeypatch):
    rt = await _durable_runtime(tmp_path, monkeypatch)
    environment = {"ready": False, "python_path": "", "error": "No runtime"}

    async def prepare(method, params, timeout=None, before_send=None):
        if before_send is not None:
            await before_send("exec-active", "instance-before")
        rt.calls.append((method, params))
        return {
            "skill_id": params["skill_id"],
            "version_id": params["version_id"],
            "asset_manifest": [
                {
                    **{k: v for k, v in asset.items() if k != "content_b64"},
                    "version_id": params["version_id"],
                    "local_path": "/isolated/helper.py",
                }
                for asset in params["assets"]
            ],
            "python_environment": environment,
        }

    rt.connection.rpc_call = prepare
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        failed = await controller.run(rt, claim, rt.workflow)
        assert failed.status == TaskStatus.FAILED
        assert failed.result_summary == "Required skill assets are not ready."

        # The executor is repaired, then the operator retries the failed task.
        environment = {"ready": True, "python_path": "/isolated/bin/python"}
        retrying, claim = await _retry_task(rt, rt.task.task_id)
        retried = await retrying.run(rt, claim, rt.workflow)
        assert retried.status == TaskStatus.COMPLETED, _outcome(retried)
        assert len(rt.calls) == 2
        assert len(set(rt.ledger.admissions)) == 2
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_refused_skill_admission_is_not_reported_as_missing_assets(tmp_path, monkeypatch):
    rt = await _durable_runtime(tmp_path, monkeypatch)
    rt.ledger.stale_admissions = True
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        failed = await controller.run(rt, claim, rt.workflow)
        assert failed.status == TaskStatus.FAILED
        assert failed.result_summary == (
            "Tool 'skill_load' failed: Tool not executed: Logical call already admitted; "
            "reconcile before retry (duplicate_admission)."
        )
        assert rt.calls == []
    finally:
        await rt.db.dispose()


def _executor_step_workflow(tool_call: dict) -> Workflow:
    return Workflow(
        workflow_id="wf-executor-step",
        name="One executor step",
        steps=[
            StepDefinition(name="append", type="tool_call", tool_call=tool_call),
            StepDefinition(name="done", type="complete", complete={"summary": "Done"}),
        ],
    )


def _append_workflow() -> Workflow:
    return _executor_step_workflow(
        {
            "tool": "write",
            "allow_side_effects": True,
            "args": {"file_path": "/notes/checked.md", "content": "checked"},
        }
    )


class _ControllerStopped(BaseException):
    """The controller process ends; nothing after this point runs in it."""


async def _executor_tool_runtime(tmp_path, monkeypatch, tool, recorded, first_dispatch):
    """The executor records ``recorded`` of each call it runs; the first call is scripted."""
    rt = await _durable_runtime(tmp_path, monkeypatch)
    rt.engine._resolve_step_runtime.return_value.tool_registry.register(
        RegisteredTool(definition=tool)
    )
    rt.executions = []
    dispatches = 0

    async def tool_execute(call, *, before_send=None, on_sent=None, **_kwargs):
        nonlocal dispatches
        dispatches += 1
        if dispatches == 1:
            return await first_dispatch(call, before_send, on_sent)
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments[recorded])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="done")

    rt.connection.tool_execute = tool_execute
    return rt


async def _append_runtime(tmp_path, monkeypatch, first_dispatch):
    return await _executor_tool_runtime(
        tmp_path, monkeypatch, WRITE_TOOL, "content", first_dispatch
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["503", "429", "transport"])
async def test_real_declaration_outage_defers_before_one_dispatch(tmp_path, monkeypatch, failure):
    from cognis.core.workflow_step_scope import WorkflowStepDeclaration
    from cognis.providers.guardrails.intaris import IntarisProvider

    async def execute(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="done")

    rt = await _append_runtime(tmp_path, monkeypatch, execute)
    auth = SimpleNamespace(sign_workflow_step_jwt=lambda *args, **kwargs: "synthetic-token")
    provider = IntarisProvider("https://intaris.example.org", auth)
    await provider.client.aclose()
    requests = []

    async def handle(request):
        requests.append(request)
        if len(requests) == 1:
            if failure == "transport":
                raise httpx.ReadTimeout("unavailable", request=request)
            return httpx.Response(int(failure), request=request)
        declaration = WorkflowStepDeclaration.model_validate(
            json.loads(request.content)["workflow_step"]
        )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "declaration_digest": declaration.declaration_digest,
                "admission_revision": 1,
            },
            request=request,
        )

    provider.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="https://intaris.example.org"
    )
    rt.ledger.declare_workflow_step = provider.declare_workflow_step
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        first = await controller.run(rt, claim, _append_workflow())
        assert first.status == TaskStatus.READY
        assert rt.executions == []
        assert rt.ledger.admissions == []
        await _make_due(rt, rt.task.task_id)
        result = await controller.run(rt, await controller.store.claim_ready(), _append_workflow())
        assert result.status == TaskStatus.COMPLETED, _outcome(result)
        assert rt.executions == ["checked"]
        assert len(requests) == 2
        assert len(rt.ledger.admissions) == 1
        assert rt.ledger.admissions[0].endswith(".a1")
    finally:
        await provider.client.aclose()
        await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outage_type", ["circuit", "http", "transport"])
async def test_admission_outage_reconciles_before_one_dispatch(tmp_path, monkeypatch, outage_type):
    async def execute(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="done")

    rt = await _append_runtime(tmp_path, monkeypatch, execute)
    evaluate = rt.ledger.evaluate

    async def outage(*args, **kwargs):
        rt.ledger.evaluate = evaluate
        # Intaris may admit the call before its response is lost.
        await evaluate(*args, **kwargs)
        if outage_type == "circuit":
            raise IntarisCircuitBreakerError(CircuitBreakerError(), operation="evaluate")
        request = httpx.Request("POST", "https://intaris.example.org/evaluate")
        if outage_type == "http":
            raise IntarisHTTPError(
                httpx.HTTPStatusError(
                    "unavailable", request=request, response=httpx.Response(503, request=request)
                ),
                operation="evaluate",
            )
        raise IntarisTransportError(
            httpx.ReadTimeout("unavailable", request=request), operation="evaluate"
        )

    rt.ledger.evaluate = outage
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        first = await controller.run(rt, claim, _append_workflow())
        assert first.status == TaskStatus.READY
        assert rt.executions == []
        async with rt.factory() as db:
            row = await db.get(TaskRow, rt.task.task_id)
            batches = row.result_data["execution_recovery"]
            calls = [call for batch in batches.values() for call in batch["tool_calls"]]
            assert len(calls) == 1
            assert calls[0]["dispatch_state"] == "not_sent"
            assert calls[0].get("executor_id") is None
        await _make_due(rt, rt.task.task_id)
        result = await controller.run(rt, await controller.store.claim_ready(), _append_workflow())
        assert result.status == TaskStatus.COMPLETED, _outcome(result)
        assert rt.executions == ["checked"]
        original, replay = rt.ledger.admissions
        assert replay == f"{original}.a1"
        assert rt.ledger.conflicts == []
        events = [event for stream in rt.ledger._events.values() for event in stream]
        event_ids = []
        for kind in ("tool_call", "tool_result"):
            matching = [event for event in events if event["type"] == kind]
            assert len(matching) == 1
            event_ids.append(matching[0]["data"]["call_id"])
        assert event_ids[0] == event_ids[1]
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_delegate_admission_outage_replays_before_child_creation(tmp_path, monkeypatch):
    from cognis.tools.builtin.orchestration import DELEGATE_TOOL

    rt = await _durable_runtime(tmp_path, monkeypatch)
    rt.engine._resolve_step_runtime.return_value.tool_registry.register(
        RegisteredTool(definition=DELEGATE_TOOL)
    )
    execute = AsyncMock(return_value=(ToolResult(output="done"), None))
    monkeypatch.setattr("cognis.core.tool_router.handle_delegate_tool_call", execute)
    evaluate = rt.ledger.evaluate

    async def outage(*args, **kwargs):
        rt.ledger.evaluate = evaluate
        await evaluate(*args, **kwargs)
        raise IntarisCircuitBreakerError(CircuitBreakerError(), operation="evaluate")

    rt.ledger.evaluate = outage
    workflow = _executor_step_workflow(
        {
            "tool": "delegate",
            "allow_side_effects": True,
            "args": {"agent_id": "agent-1", "task": "Check the result."},
        }
    )
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        first = await controller.run(rt, claim, workflow)
        assert first.status == TaskStatus.READY
        execute.assert_not_awaited()
        await _make_due(rt, rt.task.task_id)
        result = await controller.run(rt, await controller.store.claim_ready(), workflow)
        assert result.status == TaskStatus.COMPLETED, _outcome(result)
        execute.assert_awaited_once()
        original, replay = rt.ledger.admissions
        assert replay == f"{original}.a1"
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before_checkpoint", "after_checkpoint"])
async def test_program_intaris_outage_respects_dispatch_checkpoint(tmp_path, monkeypatch, stage):
    from cognis.tools.builtin.tool_output import READ_TOOL_OUTPUT
    from cognis.tools.executor.definitions import PYTHON_EXECUTE_TOOL
    from tests.unit.test_workflow_program import _program_step

    rt = await _durable_runtime(tmp_path, monkeypatch)
    rt.engine._agent_loop.prepare_dispatch_authority = AsyncMock()
    registry = rt.engine._resolve_step_runtime.return_value.tool_registry
    registry.register(RegisteredTool(definition=PYTHON_EXECUTE_TOOL))
    registry.register(RegisteredTool(definition=READ_TOOL_OUTPUT))
    record = rt.ledger.record_events

    async def outage(**kwargs):
        if any(event.type == "tool_call" for event in kwargs["events"]):
            raise IntarisCircuitBreakerError(CircuitBreakerError(), operation="record_events")
        return await record(**kwargs)

    if stage == "after_checkpoint":
        rt.ledger.record_events = outage
    else:
        rt.engine._reuse_or_create_step_session.side_effect = IntarisCircuitBreakerError(
            CircuitBreakerError(), operation="create_session"
        )
    workflow = Workflow(workflow_id="wf-program-outage", name="Program", steps=[_program_step()])
    try:
        async with rt.factory() as db:
            row = await db.get(TaskRow, rt.task.task_id)
            row.creation_origin = "owner_configured"
            row.source_type = "api"
            await db.commit()
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        result = await controller.run(rt, claim, workflow)
        if stage == "after_checkpoint":
            assert result.status == TaskStatus.FAILED
            assert "Circuit breaker" in result.workflow_state.step_outputs["aggregate"]["error"]
        else:
            assert result.status == TaskStatus.READY
            async with rt.factory() as db:
                run = (await db.execute(select(StepRun))).scalars().one()
                assert run.runtime_info.get("dispatch_started") is False
        assert rt.calls == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_unsent_side_effect_is_admitted_again_once_after_restart(tmp_path, monkeypatch):
    async def executor_drops_before_send(call, before_send, on_sent):
        raise ExecutorDeliveryError(
            "Executor disconnected before send",
            "not_sent",
            executor_id="exec-active",
        )

    rt = await _append_runtime(tmp_path, monkeypatch, executor_drops_before_send)
    workflow = _append_workflow()
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        deferred = await first.run(rt, claim, workflow)
        assert deferred.status == TaskStatus.READY
        assert rt.executions == []

        await _make_due(rt, rt.task.task_id)
        second = _Controller.start(rt.factory)
        resumed = await second.run(rt, await second.store.claim_ready(), workflow)
        assert resumed.status == TaskStatus.COMPLETED, _outcome(resumed)
        assert rt.executions == ["checked"]
        original = rt.ledger.admissions[0]
        assert rt.ledger.admissions == [original, f"{original}.a1"]
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["shutdown", "crash"])
async def test_side_effect_stopped_before_send_is_admitted_again_once(tmp_path, monkeypatch, stop):
    async def executes(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="done")

    rt = await _append_runtime(tmp_path, monkeypatch, executes)
    # Like the WebSocket transports: the call is written only after before_send.
    rt.connection.binds_dispatch_before_send = True
    evaluate = rt.ledger.evaluate

    async def owner_stops_while_intaris_admits(*args, **kwargs):
        rt.ledger.evaluate = evaluate
        # Intaris finishes the admission after the stopping owner gave up waiting.
        await evaluate(*args, **kwargs)
        raise asyncio.CancelledError if stop == "shutdown" else _ControllerStopped

    rt.ledger.evaluate = owner_stops_while_intaris_admits
    workflow = _append_workflow()
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises((asyncio.CancelledError, _ControllerStopped)):
            await first.run(rt, claim, workflow)
        assert rt.executions == []

        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        resumed = await second.run(rt, claim, workflow)
        assert resumed.status == TaskStatus.COMPLETED, _outcome(resumed)
        assert rt.executions == ["checked"]
        original = rt.ledger.admissions[0]
        assert rt.ledger.admissions == [original, f"{original}.a1"]
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_send_fence_kept_by_an_older_replica_does_not_prove_its_replays_unsent(
    tmp_path, monkeypatch
):
    async def runs(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["file_path"])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="done")

    read_tool = next(tool for tool in executor_tool_definitions() if tool.name == "read")
    rt = await _executor_tool_runtime(tmp_path, monkeypatch, read_tool, "file_path", runs)
    rt.connection.binds_dispatch_before_send = True
    evaluate = rt.ledger.evaluate

    async def owner_stops_while_intaris_admits(*args, **kwargs):
        rt.ledger.evaluate = evaluate
        await evaluate(*args, **kwargs)
        raise _ControllerStopped

    rt.ledger.evaluate = owner_stops_while_intaris_admits
    workflow = _executor_step_workflow({"tool": "read", "args": {"file_path": "/notes/item.md"}})
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, workflow)

        # An older replica ignored the fence, used both replay attempts the
        # dispatch budget allows on an unbound executor, and kept the field.
        async with rt.factory() as db:
            row = await db.get(TaskRow, rt.task.task_id)
            data = dict(row.result_data)
            row.result_data = {
                **data,
                "execution_recovery": {
                    key: {
                        **batch,
                        "tool_calls": [
                            {**call, "executor_retry_attempt": 2, "admission_attempt": 2}
                            for call in batch["tool_calls"]
                        ],
                    }
                    for key, batch in data["execution_recovery"].items()
                },
            }
            await db.commit()

        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, workflow)
        assert recovered.status == TaskStatus.FAILED
        assert "was not replayed" in recovered.workflow_state.step_outputs["append"]["error"]
        assert rt.executions == []
        assert len(rt.ledger.admissions) == 1
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_unbound_side_effect_on_a_transport_without_send_fence_stays_uncertain(
    tmp_path, monkeypatch
):
    async def runs_without_binding(call, before_send, on_sent):
        # An in-process executor runs the call without binding its dispatch.
        rt.executions.append(call.arguments["content"])
        raise _ControllerStopped

    rt = await _append_runtime(tmp_path, monkeypatch, runs_without_binding)
    workflow = _append_workflow()
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, workflow)

        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, workflow)
        assert recovered.status == TaskStatus.FAILED
        assert "was not replayed" in recovered.workflow_state.step_outputs["append"]["error"]
        assert rt.executions == ["checked"]
        assert len(rt.ledger.admissions) == 1
    finally:
        await rt.db.dispose()


def _timed_append_workflow() -> Workflow:
    return _executor_step_workflow(
        {
            "tool": "write",
            "allow_side_effects": True,
            "timeout_seconds": 1,
            "args": {"file_path": "/notes/checked.md", "content": "checked"},
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipts",
    [["appended"], ["active", "appended"], ["disk full"]],
)
async def test_timed_out_call_settles_from_its_late_executor_result(
    tmp_path, monkeypatch, receipts
):
    async def result_arrives_late(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        # The executor runs the call; its result does not come back in time.
        await asyncio.Event().wait()

    rt = await _append_runtime(tmp_path, monkeypatch, result_arrives_late)
    rt.connection.fetch_tool_result = AsyncMock(
        side_effect=[
            {"executor_instance_id": "instance-before", "state": "active"}
            if receipt == "active"
            else {
                "executor_instance_id": "instance-before",
                "state": "terminal",
                "result": {"output": receipt, "is_error": receipt == "disk full"},
            }
            for receipt in receipts
        ]
    )
    workflow = _timed_append_workflow()
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        task = await controller.run(rt, claim, workflow)
        for _receipt in receipts:
            # The task waits until the executor reports the call's result.
            assert task.status == TaskStatus.READY, _outcome(task)
            await _make_due(rt, rt.task.task_id)
            controller = _Controller.start(rt.factory)
            task = await controller.run(rt, await controller.store.claim_ready(), workflow)

        step = task.workflow_state.step_outputs["append"]
        if receipts[-1] == "appended":
            assert task.status == TaskStatus.COMPLETED, _outcome(task)
            assert "appended" in json.dumps(step["outputs"])
        else:
            assert task.status == TaskStatus.FAILED
            assert "disk full" in step["error"]
            assert "timed out" not in step["error"]
        # The executor's own result settles the step; the call never runs again.
        assert rt.executions == ["checked"]
        assert len(rt.ledger.admissions) == 1
        assert rt.connection.fetch_tool_result.await_count == len(receipts)
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_call_timed_out_before_reaching_the_executor_still_fails(
    tmp_path, monkeypatch, bound
):
    async def not_accepted(call, before_send, on_sent):
        if bound:
            # Bound for sending, but the executor (or, for a forwarded call, the
            # owning controller's write to it) never confirmed it received the call.
            await before_send("exec-active", "instance-before")
        await asyncio.Event().wait()

    rt = await _append_runtime(tmp_path, monkeypatch, not_accepted)
    rt.connection.fetch_tool_result = AsyncMock()
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        task = await controller.run(rt, claim, _timed_append_workflow())
        assert task.status == TaskStatus.FAILED
        assert "timed out" in task.workflow_state.step_outputs["append"]["error"]
        assert rt.executions == []
        rt.connection.fetch_tool_result.assert_not_awaited()
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_uncertain_side_effect_is_never_replayed_by_restart_or_retry(tmp_path, monkeypatch):
    async def controller_stops_after_send(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        raise _ControllerStopped

    rt = await _append_runtime(tmp_path, monkeypatch, controller_stops_after_send)
    workflow = _append_workflow()
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, workflow)

        # The replacement controller cannot learn the outcome from the executor.
        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, workflow)
        assert recovered.status == TaskStatus.FAILED
        assert "was not replayed" in recovered.workflow_state.step_outputs["append"]["error"]

        # Retry reconciles the same call once more; it still cannot learn the outcome.
        retrying, claim = await _retry_task(rt, rt.task.task_id)
        retried = await retrying.run(rt, claim, workflow)
        assert retried.status == TaskStatus.FAILED
        assert "was not replayed" in retried.workflow_state.step_outputs["append"]["error"]
        assert rt.executions == ["checked"]
        assert len(rt.ledger.admissions) == 1
        assert rt.ledger.conflicts == []

        # The next scheduled run is a new logical call and runs normally.
        await _next_scheduled_task(rt, "task-next-run")
        claim = await second.store.claim_existing("task-next-run", statuses={"running"})
        following = await second.run(rt, claim, workflow)
        assert following.status == TaskStatus.COMPLETED, _outcome(following)
        assert rt.executions == ["checked", "checked"]
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_retry_reruns_a_refused_read_once_across_a_restart(tmp_path, monkeypatch):
    async def runs(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["file_path"])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="done")

    read_tool = next(tool for tool in executor_tool_definitions() if tool.name == "read")
    rt = await _executor_tool_runtime(tmp_path, monkeypatch, read_tool, "file_path", runs)
    rt.ledger.denials = 1
    workflow = _executor_step_workflow({"tool": "read", "args": {"file_path": "checked"}})
    publish = rt.engine._event_bus.publish
    stopped = False

    async def stop_after_step_result(event):
        nonlocal stopped
        await publish(event)
        if event.data.get("status") == "approved" and not stopped:
            stopped = True
            raise _ControllerStopped

    rt.engine._event_bus.publish = stop_after_step_result
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        refused = await controller.run(rt, claim, workflow)
        assert refused.status == TaskStatus.FAILED
        assert rt.executions == []

        # The retried read succeeds, then its controller stops before the
        # workflow position is saved.
        retrying, claim = await _retry_task(rt, rt.task.task_id)
        with pytest.raises(_ControllerStopped):
            await retrying.run(rt, claim, workflow)
        assert rt.executions == ["checked"]

        replacement = _Controller.start(rt.factory)
        claim = await replacement.store.claim_existing(rt.task.task_id, statuses={"running"})
        finished = await replacement.run(rt, claim, workflow)
        assert finished.status == TaskStatus.COMPLETED, _outcome(finished)
        assert rt.executions == ["checked"]
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_retry_keeps_a_side_effect_that_ran_and_failed(tmp_path, monkeypatch):
    async def runs_and_fails(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        return ToolResult(output="Disk quota exceeded after a partial write", is_error=True)

    rt = await _append_runtime(tmp_path, monkeypatch, runs_and_fails)
    workflow = _append_workflow()
    try:
        controller = _Controller.start(rt.factory)
        claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
        failed = await controller.run(rt, claim, workflow)
        assert failed.status == TaskStatus.FAILED

        retrying, claim = await _retry_task(rt, rt.task.task_id)
        retried = await retrying.run(rt, claim, workflow)
        assert retried.status == TaskStatus.FAILED
        assert retried.result_summary == (
            "Retry did not run step 'append' again: its side-effecting call ran or may "
            "have run, or is not reconciled. Reconcile its external effects, then start "
            "a new run of the task."
        )
        assert rt.executions == ["checked"]
        assert len(rt.ledger.admissions) == 1
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_unknown_read_only_outcome_replays_exact_redacted_arguments(tmp_path, monkeypatch):
    async def controller_stops_after_send(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["file_path"])
        await on_sent("exec-active", "instance-before")
        raise _ControllerStopped

    read_tool = next(tool for tool in executor_tool_definitions() if tool.name == "read")
    rt = await _executor_tool_runtime(
        tmp_path, monkeypatch, read_tool, "file_path", controller_stops_after_send
    )
    # The audit event only keeps "[redacted]" for this argument.
    workflow = _executor_step_workflow(
        {"tool": "read", "args": {"file_path": "/notes/private.md"}, "redact_args": ["file_path"]}
    )
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, workflow)

        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, workflow)
        assert recovered.status == TaskStatus.COMPLETED, _outcome(recovered)
        assert rt.executions == ["/notes/private.md", "/notes/private.md"]
        original = rt.ledger.admissions[0]
        assert rt.ledger.admissions == [original, f"{original}.a1"]
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "receipt", "restart_capability"),
    [
        ("read", False, None),
        ("read", True, None),
        ("write", False, None),
        ("read", True, "write"),
        ("read", True, "pending"),
        ("read", False, "write"),
        ("read", False, "pending"),
        ("read", "not_sent", "write"),
        ("read", "in_process", None),
    ],
)
async def test_classified_mcp_recovery(
    tmp_path, monkeypatch, capability, receipt, restart_capability
):
    from cognis.store.queries import upsert_tool_classification
    from cognis.tools.classification import (
        classify_tool_definition,
        stable_tool_id,
        tool_classification_scope,
        tool_fingerprint,
    )

    tool = ToolDefinition(
        name="mcp_fixture__lookup",
        description="Look up an item",
        parameters={"type": "object", "properties": {"key": {"type": "string"}}},
        annotations={},
        source=ToolSource(
            type="local_mcp", server_id="fixture", server_name="fixture", raw_tool_name="lookup"
        ),
    )

    async def interrupted(call, before_send, on_sent):
        async with rt.factory() as db:
            step_run = (
                await db.execute(select(StepRun).where(StepRun.task_id == rt.task.task_id))
            ).scalar_one()
            assert step_run.runtime_info["dispatch_started"] is True
            assert step_run.runtime_info["tool_read_only"] is (capability == "read")
        if receipt:
            await before_send("exec-active", "instance-before")
        if receipt != "not_sent":
            rt.executions.append(call.arguments["key"])
        if receipt:
            await on_sent("exec-active", "instance-before")
        raise _ControllerStopped

    rt = await _executor_tool_runtime(tmp_path, monkeypatch, tool, "key", interrupted)
    del rt.engine._agent_loop._get_classified_tool_registry
    in_process_attempts = []
    if receipt == "in_process":

        async def in_process_execute(call, **kwargs):
            in_process_attempts.append(call.runtime_metadata.get("executor_retry_attempt", 0))
            raise _ControllerStopped

        rt.connection.tool_execute = in_process_execute
    rt.connection.fetch_tool_result = AsyncMock(
        return_value={
            "executor_instance_id": "instance-before",
            "state": "unknown" if receipt == "not_sent" else "terminal",
            "result": {"output": "receipt result"},
        }
    )
    async with rt.factory() as db:
        await upsert_tool_classification(
            db,
            scope_key=tool_classification_scope(rt.task.created_by),
            owner_email=rt.task.created_by,
            tool_id=stable_tool_id(tool),
            source_type=tool.source.type,
            fingerprint=tool_fingerprint(classify_tool_definition(tool)),
            tool_payload=tool.model_dump(mode="json"),
            status="ready",
            category="office",
            capabilities=[capability],
            classification_source="llm",
            classification_confidence=0.99,
        )
        await db.commit()
    workflow = _executor_step_workflow(
        {"tool": tool.name, "args": {"key": "item"}, "allow_side_effects": capability == "write"}
    )
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, workflow)
        if receipt == "in_process":
            for attempt in (1, 2):
                controller = _Controller.start(rt.factory)
                claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
                with pytest.raises(_ControllerStopped):
                    await controller.run(rt, claim, workflow)
                async with rt.factory() as db:
                    row = await db.get(TaskRow, rt.task.task_id)
                    batches = row.result_data["execution_recovery"]
                descriptor = next(iter(batches.values()))["tool_calls"][0]
                assert descriptor["executor_retry_attempt"] == attempt
            controller = _Controller.start(rt.factory)
            claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
            recovered = await controller.run(rt, claim, workflow)
            assert recovered.status == TaskStatus.FAILED
            assert "was not replayed" in recovered.workflow_state.step_outputs["append"]["error"]
            assert in_process_attempts == [0, 1, 2]
            return
        if restart_capability:
            async with rt.factory() as db:
                await upsert_tool_classification(
                    db,
                    scope_key=tool_classification_scope(rt.task.created_by),
                    owner_email=rt.task.created_by,
                    tool_id=stable_tool_id(tool),
                    source_type=tool.source.type,
                    fingerprint=tool_fingerprint(classify_tool_definition(tool)),
                    tool_payload=tool.model_dump(mode="json"),
                    status="pending" if restart_capability == "pending" else "ready",
                    category="office",
                    capabilities=["write"],
                    classification_source="llm",
                    classification_confidence=0.99,
                )
                await db.commit()
        if receipt:
            async with rt.factory() as db:
                row = await db.get(TaskRow, rt.task.task_id)
                batches = row.result_data["execution_recovery"]
            descriptor = next(iter(batches.values()))["tool_calls"][0]
            assert descriptor["dispatch_state"] == "sent"
            assert descriptor["executor_id"] == "exec-active"
            assert descriptor["executor_instance_id"] == "instance-before"
        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, workflow)
        if receipt == "not_sent":
            assert recovered.status == TaskStatus.FAILED
            assert "blocked" in recovered.workflow_state.step_outputs["append"]["error"]
            assert rt.executions == []
            assert len(rt.ledger.admissions) == 1
            return
        if capability == "write" or (restart_capability and not receipt):
            assert recovered.status == TaskStatus.FAILED
            assert "was not replayed" in recovered.workflow_state.step_outputs["append"]["error"]
            assert rt.executions == ["item"]
            assert len(rt.ledger.admissions) == 1
            return
        assert recovered.status == TaskStatus.COMPLETED, _outcome(recovered)
        assert rt.executions == (["item"] if receipt else ["item", "item"])
        original = rt.ledger.admissions[0]
        assert rt.ledger.admissions == ([original] if receipt else [original, f"{original}.a1"])
        if receipt:
            rt.connection.fetch_tool_result.assert_awaited_once()
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipt", "prebind_crashes"),
    [(receipt, crashes) for receipt in ("accepted", "interrupted") for crashes in (0, 2, -1)]
    + [("interrupted", -2)],
)
async def test_classified_mcp_replay_uses_new_journal_identity(
    tmp_path, monkeypatch, receipt, prebind_crashes
):
    from cognis.executor.call_journal import CallJournal
    from cognis.models.tool import executor_retry_call_id
    from cognis.store.queries import upsert_tool_classification
    from cognis.tools.classification import (
        classify_tool_definition,
        stable_tool_id,
        tool_classification_scope,
        tool_fingerprint,
    )

    tool = ToolDefinition(
        name="mcp_fixture__lookup",
        description="Look up an item",
        parameters={"type": "object", "properties": {"key": {"type": "string"}}},
        annotations={},
        source=ToolSource(
            type="local_mcp", server_id="fixture", server_name="fixture", raw_tool_name="lookup"
        ),
    )
    journal = CallJournal(tmp_path / "calls.sqlite3")
    rt = await _executor_tool_runtime(tmp_path, monkeypatch, tool, "key", None)
    del rt.engine._agent_loop._get_classified_tool_registry
    call_ids = []
    crashes = 0

    async def execute(call, *, before_send, on_sent, **kwargs):
        nonlocal crashes
        if call_ids and prebind_crashes == -1 and not crashes:
            crashes += 1
            raise ExecutorDeliveryError(
                "Executor disconnected before send", "not_sent", executor_id="exec-active"
            )
        if call_ids and crashes < prebind_crashes:
            crashes += 1
            raise _ControllerStopped
        await before_send("exec-active", "instance-before")
        async with rt.factory() as db:
            row = await db.get(TaskRow, rt.task.task_id)
            batches = row.result_data["execution_recovery"]
            descriptor = next(iter(batches.values()))["tool_calls"][0]
            assert descriptor.get("executor_retry_attempt", 0) == len(call_ids)
        call_ids.append(call.executor_call_id)
        params = {
            "call_id": call.executor_call_id,
            "tool_name": call.name,
            "arguments": call.arguments,
            "execution_scope_id": call.execution_scope_id,
            "runtime_metadata": call.runtime_metadata,
        }
        accepted = await journal.accept(params, "instance-before")
        await on_sent("exec-active", "instance-before")
        if not accepted:
            return ToolResult(output="Executor call already accepted", is_error=True)
        if len(call_ids) == 1:
            if receipt == "interrupted":
                await journal.complete(
                    call.executor_call_id,
                    {
                        "output": "Executor shutdown",
                        "is_error": True,
                        "metadata": {"code": "executor_shutdown", "execution_interrupted": True},
                    },
                )
            raise _ControllerStopped
        rt.executions.append(call.arguments["key"])
        await journal.complete(call.executor_call_id, {"output": "done", "is_error": False})
        return ToolResult(output="done")

    async def fetch(call_id, **kwargs):
        return await journal.fetch(call_id, "instance-before")

    rt.connection.tool_execute = execute
    rt.connection.fetch_tool_result = fetch
    async with rt.factory() as db:
        await upsert_tool_classification(
            db,
            scope_key=tool_classification_scope(rt.task.created_by),
            owner_email=rt.task.created_by,
            tool_id=stable_tool_id(tool),
            source_type=tool.source.type,
            fingerprint=tool_fingerprint(classify_tool_definition(tool)),
            tool_payload=tool.model_dump(mode="json"),
            status="ready",
            category="office",
            capabilities=["read"],
            classification_source="llm",
            classification_confidence=0.99,
        )
        await db.commit()
    workflow = _executor_step_workflow({"tool": tool.name, "args": {"key": "item"}})
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, workflow)
        if prebind_crashes == -2:
            evaluate = rt.ledger.evaluate

            async def outage(*args, **kwargs):
                rt.ledger.evaluate = evaluate
                raise IntarisCircuitBreakerError(CircuitBreakerError(), operation="evaluate")

            rt.ledger.evaluate = outage
        if prebind_crashes in (-1, -2):
            controller = _Controller.start(rt.factory)
            claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
            deferred = await controller.run(rt, claim, workflow)
            assert deferred.status == TaskStatus.READY
            async with rt.factory() as db:
                row = await db.get(TaskRow, rt.task.task_id)
                descriptor = next(iter(row.result_data["execution_recovery"].values()))[
                    "tool_calls"
                ][0]
            assert descriptor.get("executor_retry_attempt", 0) == 0
            assert descriptor["reserved_executor_attempt"] == 1
            assert descriptor["dispatch_state"] == "sent"
            assert descriptor["executor_id"] == "exec-active"
            assert descriptor["executor_instance_id"] == "instance-before"
            assert len(call_ids) == 1
            await _make_due(rt, rt.task.task_id)
        for _ in range(prebind_crashes):
            controller = _Controller.start(rt.factory)
            claim = await controller.store.claim_existing(rt.task.task_id, statuses={"running"})
            with pytest.raises(_ControllerStopped):
                await controller.run(rt, claim, workflow)
        second = _Controller.start(rt.factory)
        claim = (
            await second.store.claim_ready()
            if prebind_crashes in (-1, -2)
            else await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        )
        recovered = await second.run(rt, claim, workflow)
        assert recovered.status == TaskStatus.COMPLETED, _outcome(recovered)
        assert call_ids == [call_ids[0], executor_retry_call_id(call_ids[0], 1)]
        assert rt.executions == ["item"]
        assert len(rt.ledger.admissions) == 2 + max(prebind_crashes, crashes)
        assert rt.ledger.conflicts == []
    finally:
        await rt.db.dispose()


@pytest.mark.asyncio
async def test_changed_arguments_are_never_replayed_by_restart_or_retry(tmp_path, monkeypatch):
    async def controller_stops_after_send(call, before_send, on_sent):
        await before_send("exec-active", "instance-before")
        rt.executions.append(call.arguments["content"])
        await on_sent("exec-active", "instance-before")
        raise _ControllerStopped

    rt = await _append_runtime(tmp_path, monkeypatch, controller_stops_after_send)
    changed = _executor_step_workflow(
        {
            "tool": "write",
            "allow_side_effects": True,
            "args": {"file_path": "/notes/checked.md", "content": "changed"},
        }
    )
    try:
        first = _Controller.start(rt.factory)
        claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
        with pytest.raises(_ControllerStopped):
            await first.run(rt, claim, _append_workflow())
        dispatched = await _step_run_renders(rt)

        # The step now renders different arguments; nothing may run them under
        # the interrupted call's identity, neither on restart nor on retry, and
        # the step run keeps the binding of what was actually dispatched.
        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, changed)
        assert recovered.status == TaskStatus.FAILED
        retrying, claim = await _retry_task(rt, rt.task.task_id)
        retried = await retrying.run(rt, claim, changed)
        assert retried.status == TaskStatus.FAILED
        assert rt.executions == ["checked"]
        assert len(rt.ledger.admissions) == 1
        assert await _step_run_renders(rt) == dispatched
    finally:
        await rt.db.dispose()


_REFUSAL = "Osoba Jan Novák už má vlastního otce (Josef Dvořák); nic nebylo uloženo."


_ADD_EVA = "INSERT INTO db.parent VALUES ('Eva Nováková', 'Karel Novák')"
_ADD_SECOND_FATHER = "INSERT INTO db.parent VALUES ('Jan Novák', 'Josef Dvořák')"


async def _guarded_sql_write_interrupted(tmp_path, monkeypatch, insert):
    """Run a guarded data_sql write; its controller stops once the result is canonical."""
    import duckdb

    from cognis.core.artifact_revisions import ContentActor, write_artifact_document
    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.tool_output_store import ToolOutputStore
    from cognis.models.session import SessionModel
    from cognis.store.queries import create_session
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL

    rt = await _durable_runtime(tmp_path, monkeypatch)
    loop = rt.engine._agent_loop
    loop._session_factory = rt.factory
    loop.tool_output_store = ToolOutputStore(loop.artifact_store, rt.factory)
    rt.outputs = loop.tool_output_store
    rt.pool = EvaluationRuntime(workers=1)
    rt.service = RichDataService(rt.factory, loop.artifact_store, rt.pool)
    rt.factory.configure(info={"rich_data_service": rt.service})
    rt.engine._resolve_step_runtime.return_value.tool_registry.register(
        RegisteredTool(definition=DATA_SQL_TOOL)
    )
    async with rt.factory() as db:
        # Artifact input grants need the step session to exist.
        row = await create_session(
            db,
            rt.engine._reuse_or_create_step_session.return_value[1].conversation_id,
            rt.task.created_by,
            rt.task.agent_id,
        )
        row.intaris_session_id = row.session_id
        await db.commit()
        session = SessionModel.model_validate(row, from_attributes=True)
    conversation = rt.engine._reuse_or_create_step_session.return_value[0]
    rt.engine._reuse_or_create_step_session.return_value = (conversation, session, False)
    rt.conversation_id = conversation.conversation_id
    ledger_file = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(ledger_file)) as connection:
        connection.execute("CREATE TABLE parent (child VARCHAR, father VARCHAR)")
        connection.execute("INSERT INTO parent VALUES ('Jan Novák', 'Karel Novák')")
        connection.execute(
            "CREATE VIEW v_father_check AS SELECT CASE WHEN count(*) > 1 THEN error('Osoba ' "
            "|| child || ' už má vlastního otce (' || min(father) || '); nic nebylo uloženo.') "
            "END AS ok FROM parent GROUP BY child"
        )
    ledger, _ = await write_artifact_document(
        session_factory=rt.factory,
        artifact_store=loop.artifact_store,
        actor=ContentActor(session.user_email, session.agent_id, None, None),
        content=ledger_file.read_bytes(),
        filename="ledger.duckdb",
        mime_type="application/vnd.duckdb",
        kind="file",
        purpose="artifact_write",
    )
    workflow = _executor_step_workflow(
        {
            "tool": "data_sql",
            "allow_side_effects": True,
            "args": {
                "sources": {"db": ledger.artifact_id},
                "sql": [insert, "SELECT * FROM db.v_father_check"],
                "commit": "Add a parent",
                "expected": {"db": ledger.artifact_id},
            },
        }
    )
    record_events = rt.ledger.record_events
    stopped = False

    async def stop_once_the_result_is_canonical(**kwargs):
        nonlocal stopped
        appended = await record_events(**kwargs)
        if not stopped and any(event.type == "tool_result" for event in kwargs["events"]):
            stopped = True
            raise _ControllerStopped
        return appended

    rt.ledger.record_events = stop_once_the_result_is_canonical
    rt.ledger_id = ledger.artifact_id
    rt.sql_workflow = workflow
    first = _Controller.start(rt.factory)
    claim = await first.store.claim_existing(rt.task.task_id, statuses={"running"})
    with pytest.raises(_ControllerStopped):
        await first.run(rt, claim, workflow)
    return rt


async def _sql_step_state(rt):
    from cognis.store.models import ArtifactRecordRow
    from cognis.store.queries import get_artifact_lineage_head

    async with rt.factory() as db:
        head = await get_artifact_lineage_head(db, rt.ledger_id)
        step_run = (
            await db.execute(select(StepRun).where(StepRun.step_name == "append"))
        ).scalar_one()
        task = await db.get(TaskRow, rt.task.task_id)
        output_artifacts = (
            await db.execute(
                select(ArtifactRecordRow).where(ArtifactRecordRow.purpose == "tool_output")
            )
        ).scalars()
        return SimpleNamespace(
            head=head,
            step_run=step_run,
            recovery=(task.result_data or {}).get("execution_recovery"),
            output_artifacts=[row.artifact_id for row in output_artifacts],
        )


async def _close_sql_runtime(rt):
    await rt.pool.close()
    await rt.service.close()
    await rt.db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("insert", "refused"), [(_ADD_EVA, False), (_ADD_SECOND_FATHER, True)])
async def test_guarded_sql_write_settles_from_its_canonical_result_after_a_restart(
    tmp_path, monkeypatch, insert, refused
):
    rt = await _guarded_sql_write_interrupted(tmp_path, monkeypatch, insert)
    try:
        written = await _sql_step_state(rt)
        assert written.head.revision == (1 if refused else 2)
        assert len(written.output_artifacts) == 1

        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, rt.sql_workflow)

        outputs = recovered.workflow_state.step_outputs["append"]["outputs"]
        state = await _sql_step_state(rt)
        if refused:
            assert recovered.status == TaskStatus.FAILED
            assert (outputs["code"], outputs["message"]) == ("sql_user_error", _REFUSAL)
            assert state.step_run.runtime_info["sql_user_error"] == _REFUSAL
        else:
            assert recovered.status == TaskStatus.COMPLETED, _outcome(recovered)
            assert outputs["revisions"] == {
                "db": {"artifact_id": state.head.artifact_id, "revision": 2}
            }
            assert "sql_user_error" not in state.step_run.runtime_info
        # The recorded result settled the step: the SQL ran and was admitted once,
        # and its stored output was neither saved again nor lost from the outputs.
        assert outputs["tool_output_artifact_id"] == written.output_artifacts[0]
        assert state.output_artifacts == written.output_artifacts
        # The step's output artifact is the only copy read_tool_output pages from.
        call_id = state.step_run.runtime_info["call_identity"]
        stored = await rt.outputs.fetch(call_id, conversation_id=rt.conversation_id)
        content, _ = await rt.outputs._artifacts.async_load(
            "tool-outputs", written.output_artifacts[0], f"{call_id}.txt"
        )
        assert stored is not None and content.decode() == stored
        assert state.head.artifact_id == written.head.artifact_id
        assert len(rt.ledger.admissions) == 1
        assert rt.ledger.conflicts == []
        assert state.step_run.runtime_info["durable_tool_result_recorded"] is True
        assert not state.recovery
    finally:
        await _close_sql_runtime(rt)


@pytest.mark.asyncio
async def test_recovery_waits_for_an_unreachable_recorded_output(tmp_path, monkeypatch):
    rt = await _guarded_sql_write_interrupted(tmp_path, monkeypatch, _ADD_EVA)
    artifacts = rt.outputs._artifacts
    load = artifacts.async_load

    async def unreadable(namespace, *args, **kwargs):
        if namespace == "tool-outputs":
            raise PermissionError("tool output storage is unreachable")
        return await load(namespace, *args, **kwargs)

    try:
        # The stored output exists but cannot be read, like an object store outage.
        with monkeypatch.context() as outage:
            outage.setattr(artifacts, "async_load", unreadable)
            second = _Controller.start(rt.factory)
            claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
            deferred = await second.run(rt, claim, rt.sql_workflow)
        assert deferred.status == TaskStatus.READY
        assert (await _sql_step_state(rt)).recovery

        await _make_due(rt, rt.task.task_id)
        third = _Controller.start(rt.factory)
        resumed = await third.run(rt, await third.store.claim_ready(), rt.sql_workflow)
        assert resumed.status == TaskStatus.COMPLETED, _outcome(resumed)
        state = await _sql_step_state(rt)
        assert resumed.workflow_state.step_outputs["append"]["outputs"]["revisions"] == {
            "db": {"artifact_id": state.head.artifact_id, "revision": 2}
        }
        assert len(rt.ledger.admissions) == 1
    finally:
        await _close_sql_runtime(rt)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["missing", "replaced", "recorded_before_upgrade"])
async def test_recovery_never_settles_a_step_from_a_preview(tmp_path, monkeypatch, stored):
    rt = await _guarded_sql_write_interrupted(tmp_path, monkeypatch, _ADD_EVA)
    try:
        call_id = (await _sql_step_state(rt)).step_run.runtime_info["call_identity"]
        if stored == "missing":
            from cognis.store.queries import find_saved_tool_output

            async with rt.factory() as session:
                row = await find_saved_tool_output(
                    session, source_tool_call_id=call_id, conversation_id=rt.conversation_id
                )
                assert row is not None
                row.status = "deleted"
                await session.commit()
        elif stored == "replaced":
            await rt.outputs.save(
                call_id,
                '{"revisions": {}}',
                owner_email=rt.task.created_by,
                conversation_id=rt.conversation_id,
            )
        else:
            # The previous writer recorded the same result without the output digest.
            (recorded,) = [
                event
                for log in rt.ledger._events.values()
                for event in log
                if event["type"] == "tool_result" and event["data"]["call_id"] == call_id
            ]
            del recorded["data"]["raw_output_sha256"]
            del recorded["data"]["tool_output_artifact_id"]

        second = _Controller.start(rt.factory)
        claim = await second.store.claim_existing(rt.task.task_id, statuses={"running"})
        recovered = await second.run(rt, claim, rt.sql_workflow)

        assert recovered.status == TaskStatus.FAILED
        error = recovered.workflow_state.step_outputs["append"]["error"]
        assert "cannot be verified" in error and "was not replayed" in error
        state = await _sql_step_state(rt)
        assert state.head.revision == 2
        assert len(rt.ledger.admissions) == 1
    finally:
        await _close_sql_runtime(rt)
