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
from cognis.models.tool import EvaluationResult, ToolResult
from cognis.models.workflow import StepDefinition, Workflow, WorkflowState
from cognis.providers.executor.delivery import ExecutorDeliveryError
from cognis.providers.guardrails.conflicts import EvaluationConflict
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
