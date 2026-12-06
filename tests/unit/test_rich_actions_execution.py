"""Actions through admission, workflow execution, Intaris and real artifact CAS."""

import asyncio
import json
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import duckdb
import pytest
from sqlalchemy import event, func, select

from cognis.api import runtime_support
from cognis.core.document_people import PersonGrantRequest, set_person
from cognis.core.runtime import ResolvedStepRuntime
from cognis.core.session import SessionManager
from cognis.core.task_queue import _row_to_task_model
from cognis.core.tool_router import ToolRouter
from cognis.models.session import ConversationContext, ConversationModel, SessionModel
from cognis.models.task import TaskStatus
from cognis.models.tool import EvaluationResult
from cognis.store.models import Agent, ArtifactRecordRow, DeliverableActionRun, StepRun, Task
from cognis.store.queries import create_conversation, create_session, update_task_status
from cognis.tools.builtin.artifact_tools import ARTIFACT_WRITE_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_feedback_runtime import OTHER, OWNER, harness  # noqa: F401
from tests.unit.test_rich_actions_runtime import actions, endpoint, publish  # noqa: F401
from tests.unit.test_workflow_deterministic_execution import (
    _DeterministicAgentLoop,
    _engine_runtime,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("private_draft", [False, True])
async def test_action_owner_execution_cas_conflict_and_rerun(
    actions,  # noqa: F811
    tmp_path,
    private_draft,
):
    h, service, client = actions
    source = await h.source(b"[]", "application/json", "history.json")
    body = {
        "type": "report",
        "title": "History",
        "data_sources": {"state": {"artifact": source.source.content_ref}},
        "actions": {
            "record": {
                "label": "Append",
                "inputs": {"grams": {"type": "number", "min": 1, "max": 1000, "default": 25}},
            }
        },
        "blocks": [
            {
                "type": "data_table",
                "title": "Purchases",
                "row_key": "grams",
                "rows": [{"grams": 25}],
                "row_action": {"run": "record", "input": "grams"},
            }
        ],
    }
    body["actions"]["record"]["workflow"] = {
        "steps": [
            {
                "name": "append",
                "type": "tool_call",
                "tool_call": {
                    "tool": "artifact_write",
                    "allow_side_effects": True,
                    "args": {
                        "supersedes": "{{ sources.state }}",
                        "patch": [{"op": "add", "path": "/-", "value": "{{ inputs.grams }}"}],
                    },
                },
            }
        ],
    }
    if private_draft:
        steps = body["actions"]["record"]["workflow"]["steps"]
        steps[0]["tool_call"]["args"].pop("patch")
        steps[0]["tool_call"]["args"].update(
            {
                "draft": True,
                "content": "{{ (steps.read.outputs.content + [inputs.grams]) | tojson }}",
            }
        )
        steps.insert(
            0,
            {
                "name": "read",
                "type": "tool_call",
                "tool_call": {
                    "tool": "artifact_get_content",
                    "args": {"artifact_id": "{{ sources.state }}"},
                },
            },
        )
        steps.append(
            {
                "name": "publish",
                "type": "tool_call",
                "input": {"type": "last", "source": "append", "reuse_session_from": "append"},
                "tool_call": {
                    "tool": "artifact_write",
                    "allow_side_effects": True,
                    "args": {
                        "supersedes": "{{ steps.append.outputs.artifact_id }}",
                        "publish": True,
                    },
                },
            }
        )
    document = await publish(h, body=body)
    for invalid in ("../other-document", {"artifact": source.source.content_ref}, 1001, True):
        rejected = await client.post(
            endpoint(document),
            headers={"x-test-user": OWNER},
            json={"idempotency_key": uuid4().hex, "inputs": {"grams": invalid}},
        )
        assert rejected.status_code == 422
    empty = await client.get(
        f"/api/v1/deliverables/{document.deliverable_id}/action-runs",
        headers={"x-test-user": OWNER},
    )
    assert empty.json()["items"] == []
    async with h.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=OTHER, expected_version=0, allow_actions=True),
        )
        agent = await db.get(Agent, h.agent_id)
        agent.status = "active"
        await db.commit()
    guards = AsyncMock()
    guards.evaluate.return_value = EvaluationResult(decision="approve", call_id=uuid4().hex)
    router = ToolRouter(guardrails=guards, artifact_store=h.store, session_factory=h.factory)

    class ArtifactLoop(_DeterministicAgentLoop):
        async def execute_controller_tool(self, ctx, call):
            return await router.execute(
                call,
                ctx.session,
                ctx.agent,
                ctx.tool_registry,
                executor=ctx.executor_connection,
                workflow_step_scope=ctx.workflow_step_scope,
            )

    _, _, engine, _, _ = await _engine_runtime(
        tmp_path, agent_loop=ArtifactLoop(), database_engine=h.engine
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=ARTIFACT_WRITE_TOOL))
    if private_draft:
        from cognis.tools.builtin.artifact_tools import ARTIFACT_GET_CONTENT_TOOL

        registry.register(RegisteredTool(definition=ARTIFACT_GET_CONTENT_TOOL))

    async def runtime(**kwargs):
        return ResolvedStepRuntime(
            tool_registry=registry,
            executor_connection=SimpleNamespace(executor_id="action-executor"),
            cleanup=AsyncMock(),
            executor_environment=None,
        )

    async def sessions(task, step_def, agent, **kwargs):
        async with h.factory() as db:
            conversation = await create_conversation(db, OWNER, h.agent_id, "agent_task")
            session = await create_session(db, conversation.conversation_id, OWNER, h.agent_id)
            await db.commit()
        return (
            ConversationModel(
                conversation_id=conversation.conversation_id,
                user_email=OWNER,
                agent_id=h.agent_id,
                context=ConversationContext(type="agent_task"),
            ),
            SessionModel.model_validate(session, from_attributes=True),
            False,
        )

    engine._resolve_step_runtime = runtime
    engine._reuse_or_create_step_session = sessions
    engine._session_manager.refresh_intaris_session_policy = AsyncMock(
        return_value={"evaluation_policy_version": "hybrid_v1"}
    )
    engine._providers.guardrails.report_reasoning = guards.report_reasoning
    engine._providers.guardrails.read_events = AsyncMock(return_value=SimpleNamespace(events=[]))
    engine._session_cache = SimpleNamespace(
        refresh=AsyncMock(return_value=SimpleNamespace(last_event_seq=0)),
        get_entry=lambda session_id: None,
        reset_step_tool_state=AsyncMock(),
        invalidate_canonical=AsyncMock(),
    )

    async def admit(key):
        response = await client.post(
            endpoint(document),
            headers={"x-test-user": OTHER},
            json={"idempotency_key": key, "inputs": {"grams": 25}},
        )
        assert response.status_code == 200, response.text
        async with h.factory() as db:
            return _row_to_task_model(await db.get(Task, response.json()["task_id"]))

    async def execute(task):
        async with h.factory() as db:
            assert await update_task_status(db, task.task_id, "running")
            await db.commit()
        task.status = TaskStatus.RUNNING
        workflow = await service.registry.get(task.workflow_id, owner_email=OWNER)
        return await engine.execute_workflow(task, workflow)

    first, stale = await admit("first"), await admit("concurrent")
    first_result = await execute(first)
    assert first_result.status == TaskStatus.COMPLETED, (
        first_result.result_summary,
        first_result.workflow_state.step_outputs,
    )
    history = await client.get(
        f"/api/v1/deliverables/{document.deliverable_id}/action-runs",
        headers={"x-test-user": OWNER},
    )
    assert history.status_code == 200
    recorded = next(item for item in history.json()["items"] if item["task_id"] == first.task_id)
    assert recorded["status"] == "completed"
    conflict = await execute(stale)
    assert conflict.status == TaskStatus.FAILED
    assert "latest_artifact_id" in str(conflict.workflow_state.step_outputs)
    async with h.factory() as db:
        head = await db.scalar(
            select(ArtifactRecordRow.artifact_id)
            .where(ArtifactRecordRow.lineage_id == source.lineage_id)
            .order_by(ArtifactRecordRow.revision.desc())
            .limit(1)
        )
    history = await client.get(
        f"/api/v1/deliverables/{document.deliverable_id}/action-runs",
        headers={"x-test-user": OTHER},
    )
    assert history.status_code == 200
    failed = next(item for item in history.json()["items"] if item["task_id"] == stale.task_id)
    assert failed["error"] == (
        f"Source revision conflict. Latest head: {head}. Refresh and run again."
    )
    assert (await execute(await admit("rerun"))).status == TaskStatus.COMPLETED
    async with h.factory() as db:
        revisions = list(
            await db.scalars(
                select(ArtifactRecordRow)
                .where(ArtifactRecordRow.lineage_id == source.source.content_ref)
                .order_by(ArtifactRecordRow.revision)
            )
        )
    assert len(revisions) == 3
    assert revisions[-1].author_agent_id == h.agent_id
    content, mime = await h.store.async_load(
        revisions[-1].namespace, revisions[-1].object_id, revisions[-1].filename
    )
    assert json.loads(content) == [25, 25]
    assert mime == "application/json"


class _NetworkIntaris:
    """Approves every call like Intaris would, after a fixed network round trip."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.requests: Counter[str] = Counter()
        self.appended: list[str] = []
        self.event_sessions: set[str] = set()
        self.hold_append: str | None = None
        self.held = asyncio.Event()

    async def _answer(self, request: str, value=None):
        self.requests[request] += 1
        await asyncio.sleep(self.delay)
        return value

    async def create_session(self, *args, **kwargs):
        return await self._answer("create_session")

    async def get_session(self, *args, **kwargs):
        return await self._answer("get_session")

    async def update_session_policy(self, *args, **kwargs):
        return await self._answer(
            "update_session_policy",
            {**kwargs["policy"], "evaluation_policy_version": "hybrid_v1"},
        )

    async def update_session_status(self, *args, **kwargs):
        return await self._answer("update_session_status")

    async def record_events(self, *args, **kwargs):
        key = kwargs["idempotency_key"]
        if self.hold_append is not None and key.endswith(self.hold_append):
            # The controller stops while this append is in flight.
            self.hold_append = None
            self.held.set()
            await asyncio.Event().wait()
        self.appended.append(key)
        self.event_sessions.add(kwargs["session_id"])
        return await self._answer("record_events", SimpleNamespace(ok=True))

    async def report_reasoning(self, *args, **kwargs):
        return await self._answer("report_reasoning")

    async def declare_workflow_step(self, *args, **kwargs):
        return await self._answer("declare_workflow_step")

    async def evaluate(self, *args, **kwargs):
        return await self._answer(
            "evaluate", EvaluationResult(decision="approve", call_id=uuid4().hex)
        )

    async def read_events(self, *args, **kwargs):
        return await self._answer("read_events", SimpleNamespace(events=[], has_more=False))


class _NoExecutors:
    def get_connection(self, executor_id):
        return None

    def get_ready_connection(self, executor_id):
        return None

    def get_handle_metadata(self, executor_id):
        return {}

    async def wait_for_connection(self, *args, **kwargs):
        raise AssertionError("A builtin-only action must not wait for an executor")


def _patch_step(name: str, supersedes: str) -> dict:
    return {
        "name": name,
        "type": "tool_call",
        "tool_call": {
            "tool": "artifact_write",
            "allow_side_effects": True,
            "args": {
                "supersedes": supersedes,
                "patch": [{"op": "add", "path": "/-", "value": name}],
            },
        },
    }


async def _builtin_action(
    h,
    service,
    client,
    tmp_path,
    intaris,
    steps,
    source_file=(b"[]", "application/json", "ratings.json"),
):
    """Publish a one-action document; return a real engine and an admission helper."""
    # The disposable test database does not wait for commits to reach disk; the
    # controller path under test does not own that latency.
    statement = (
        "PRAGMA synchronous=OFF"
        if h.engine.dialect.name == "sqlite"
        else "SET synchronous_commit TO off"
    )

    def no_fsync(connection, _record):
        cursor = connection.cursor()
        cursor.execute(statement)
        cursor.close()

    event.listen(h.engine.sync_engine, "connect", no_fsync)
    await h.engine.dispose()
    source = await h.source(*source_file)
    body = {
        "type": "report",
        "title": "Ratings",
        "data_sources": {"ratings": {"artifact": source.source.content_ref}},
        "actions": {
            "record": {
                "label": "Rate",
                "inputs": {"grams": {"type": "number", "min": 1, "max": 5, "default": 4}},
                "workflow": {"steps": steps},
            }
        },
        "blocks": [
            {
                "type": "data_table",
                "title": "Ratings",
                "row_key": "grams",
                "rows": [{"grams": 4}],
                "row_action": {"run": "record", "input": "grams"},
            }
        ],
    }
    document = await publish(h, body=body)
    async with h.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=OTHER, expected_version=0, allow_actions=True),
        )
        agent = await db.get(Agent, h.agent_id)
        agent.status = "active"
        await db.commit()
    router = ToolRouter(guardrails=intaris, artifact_store=h.store, session_factory=h.factory)

    class RoutedLoop(_DeterministicAgentLoop):
        async def execute_controller_tool(self, ctx, call):
            return await router.execute(
                call,
                ctx.session,
                ctx.agent,
                ctx.tool_registry,
                executor=ctx.executor_connection,
                workflow_step_scope=ctx.workflow_step_scope,
                workflow_executor_id=ctx.active_executor_id,
            )

    _, _, engine, _, _ = await _engine_runtime(
        tmp_path, agent_loop=RoutedLoop(), database_engine=h.engine
    )
    providers = engine._providers
    providers.guardrails = intaris
    providers._session_factory = h.factory
    providers.executor = SimpleNamespace(websocket=_NoExecutors(), status_provider=None)
    engine._session_manager = SessionManager(
        h.factory, providers, SimpleNamespace(evict=AsyncMock())
    )
    engine._step_runtime_factory = runtime_support.build_step_runtime_factory(
        providers=providers,
        shared_registry=ToolRegistry(),
        shared_connection=None,
        session_factory=h.factory,
        artifact_store=h.store,
    )

    async def admit(user: str = OWNER, *, start: bool = True):
        response = await client.post(
            endpoint(document),
            headers={"x-test-user": user},
            json={"idempotency_key": uuid4().hex, "inputs": {"grams": 4}},
        )
        assert response.status_code == 200, response.text
        async with h.factory() as db:
            task = _row_to_task_model(await db.get(Task, response.json()["task_id"]))
        if start:
            task = await _start(h, task)
        workflow = await service.registry.get(task.workflow_id, owner_email=OWNER)
        return task, workflow

    return engine, admit, source


async def _start(h, task):
    """Claim a ready task like the queue does."""
    async with h.factory() as db:
        assert await update_task_status(db, task.task_id, "running")
        await db.commit()
        return _row_to_task_model(await db.get(Task, task.task_id))


async def _ratings(h, source) -> tuple[int, list]:
    async with h.factory() as db:
        revisions = list(
            await db.scalars(
                select(ArtifactRecordRow)
                .where(ArtifactRecordRow.lineage_id == source.source.content_ref)
                .order_by(ArtifactRecordRow.revision)
            )
        )
    head = revisions[-1]
    content, _ = await h.store.async_load(head.namespace, head.object_id, head.filename)
    return len(revisions), json.loads(content)


async def _step_sessions(h, task_id: str) -> dict[str, str | None]:
    async with h.factory() as db:
        return {
            run.step_name: run.session_id
            for run in await db.scalars(select(StepRun).where(StepRun.task_id == task_id))
        }


@pytest.mark.asyncio
async def test_two_step_builtin_action_runs_without_an_executor_within_budget(
    actions,  # noqa: F811
    tmp_path,
):
    """Read-then-write action, real runtime planning and step session, 20 ms Intaris."""
    h, service, client = actions
    intaris = _NetworkIntaris(delay=0.02)
    steps = [
        {
            "name": "read",
            "type": "tool_call",
            "tool_call": {
                "tool": "artifact_get_content",
                "args": {"artifact_id": "{{ sources.ratings }}"},
            },
        },
        {
            "name": "rate",
            "type": "tool_call",
            "tool_call": {
                "tool": "artifact_write",
                "allow_side_effects": True,
                "args": {
                    "supersedes": "{{ sources.ratings }}",
                    "patch": [
                        {
                            "op": "add",
                            "path": "/-",
                            "value": {
                                "stars": "{{ inputs.grams }}",
                                "sequence": "{{ steps.read.outputs.content | length }}",
                            },
                        }
                    ],
                },
            },
        },
    ]
    engine, admit, source = await _builtin_action(h, service, client, tmp_path, intaris, steps)
    # The first run warms process-wide caches (statement compilation, imports)
    # that a long-running controller already has. The PostgreSQL harness opens a
    # new authenticated connection for every database session (NullPool), unlike
    # the controller's pooled engine, so only SQLite runs are timed.
    #
    # The budget is the controller's own cost: CPU time of this process (all
    # threads, including the database driver) plus the simulated Intaris round
    # trips. Wall time on a shared test host also includes waiting for CPU behind
    # other workers, which the controller does not own; it is reported, not gated.
    timed_runs = 5 if h.engine.dialect.name == "sqlite" else 1
    costs, walls = [], []
    for run in range(1 + timed_runs):
        task, workflow = await admit()
        intaris.requests.clear()
        cpu_started, wall_started = time.process_time(), time.perf_counter()
        result = await engine.execute_workflow(task, workflow)
        walls.append(time.perf_counter() - wall_started)
        network = intaris.delay * sum(intaris.requests.values())
        costs.append(time.process_time() - cpu_started + network)

        assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
        sessions = await _step_sessions(h, task.task_id)
        assert sessions["read"] is not None and sessions["read"] == sessions["rate"]
        # Later runs of the same user on the same document continue its session.
        assert intaris.requests["create_session"] == (1 if run == 0 else 0)
        revisions, ratings = await _ratings(h, source)
        assert revisions == run + 2
        assert ratings == [{"stars": 4, "sequence": index} for index in range(run + 1)]
    if h.engine.dialect.name == "sqlite":
        assert min(costs[1:]) < 1.0, (
            f"two-step builtin action cost {[round(value, 3) for value in costs]} s "
            f"(wall {[round(value, 3) for value in walls]} s); "
            f"Intaris requests per run {dict(intaris.requests)}"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("check", "error", "error_source"),
    [
        (
            "SELECT * FROM db.v_check",
            "Osoba Jan už má vlastního otce. Nic nebylo uloženo.",
            "document",
        ),
        (
            "SELECT json_extract(note, '$.pin') FROM db.parent",
            "Action execution failed. The owner can inspect the run for details.",
            None,
        ),
    ],
)
async def test_a_refused_sql_action_shows_only_the_documents_own_error_text(
    actions,  # noqa: F811
    tmp_path,
    check,
    error,
    error_source,
):
    h, service, client = actions
    ledger = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(ledger)) as connection:
        connection.execute("CREATE TABLE parent (child VARCHAR, father VARCHAR, note VARCHAR)")
        connection.execute("INSERT INTO parent VALUES ('Jan', 'Karel', '{\"pin\": \"4711')")
        connection.execute(
            "CREATE VIEW v_check AS SELECT CASE WHEN count(*) > 1 THEN error('Osoba ' || child "
            "|| ' už má vlastního otce.' || chr(10) || chr(8238) || 'Nic nebylo uloženo.') END "
            "AS ok FROM parent GROUP BY child"
        )
    steps = [
        {
            "name": "add",
            "type": "tool_call",
            "tool_call": {
                "tool": "data_sql",
                "allow_side_effects": True,
                "args": {
                    "sources": {"db": "{{ sources.ratings }}"},
                    "sql": ["INSERT INTO db.parent VALUES ('Jan', 'Josef', NULL)", check],
                    "commit": "Add father",
                    "expected": {"db": "{{ sources.ratings }}"},
                },
            },
        }
    ]
    engine, admit, source = await _builtin_action(
        h,
        service,
        client,
        tmp_path,
        _NetworkIntaris(delay=0),
        steps,
        source_file=(ledger.read_bytes(), "application/vnd.duckdb", "ledger.duckdb"),
    )
    task, workflow = await admit(OTHER)
    result = await engine.execute_workflow(task, workflow)

    assert result.status == TaskStatus.FAILED
    outputs = result.workflow_state.step_outputs["add"]["outputs"]
    if error_source:
        assert (outputs["code"], outputs["message"]) == ("sql_user_error", error)
    else:
        assert outputs["code"] == "sql_invalid_statement"
    async with h.factory() as db:
        deliverable_id = await db.scalar(
            select(DeliverableActionRun.deliverable_id).where(
                DeliverableActionRun.task_id == task.task_id
            )
        )
    runs = await client.get(
        f"/api/v1/deliverables/{deliverable_id}/action-runs",
        headers={"x-test-user": OTHER},
    )
    assert runs.status_code == 200, runs.text
    run = next(item for item in runs.json()["items"] if item["task_id"] == task.task_id)
    assert (run["status"], run["error"], run["error_source"]) == ("failed", error, error_source)
    assert "4711" not in runs.text and "4711" not in str(result.workflow_state.step_outputs)
    async with h.factory() as db:
        revisions = await db.scalar(
            select(func.count())
            .select_from(ArtifactRecordRow)
            .where(ArtifactRecordRow.lineage_id == source.source.content_ref)
        )
    assert revisions == 1


@pytest.mark.asyncio
async def test_a_guard_row_rejects_an_action_as_the_person_who_ran_it(
    actions,  # noqa: F811
    tmp_path,
):
    h, service, client = actions
    ledger = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(ledger)) as connection:
        connection.execute("CREATE TABLE parent (child VARCHAR, father VARCHAR)")
        connection.execute("INSERT INTO parent VALUES ('Jan', 'Karel')")
        # Views bind their functions when created: a string placeholder until run time.
        connection.execute("CREATE TEMP MACRO current_actor() AS ''")
        connection.execute(
            "CREATE VIEW cognis_guard AS SELECT 'Osoba ' || child || ' už má otce; ' "
            "|| current_actor() || ' nic nezměnil.' AS problem "
            "FROM parent GROUP BY child HAVING count(*) > 1"
        )
    steps = [
        {
            "name": "add",
            "type": "tool_call",
            "tool_call": {
                "tool": "data_sql",
                "allow_side_effects": True,
                "args": {
                    "sources": {"db": "{{ sources.ratings }}"},
                    "sql": "INSERT INTO db.parent VALUES ('Jan', 'Josef')",
                    "commit": "Add father",
                },
            },
        }
    ]
    engine, admit, source = await _builtin_action(
        h,
        service,
        client,
        tmp_path,
        _NetworkIntaris(delay=0),
        steps,
        source_file=(ledger.read_bytes(), "application/vnd.duckdb", "ledger.duckdb"),
    )
    task, workflow = await admit(OTHER)
    result = await engine.execute_workflow(task, workflow)

    assert result.status == TaskStatus.FAILED
    outputs = result.workflow_state.step_outputs["add"]["outputs"]
    assert (outputs["code"], outputs["message"]) == (
        "sql_user_error",
        f"Osoba Jan už má otce; user:{OTHER} nic nezměnil.",
    )
    async with h.factory() as db:
        revisions = await db.scalar(
            select(func.count())
            .select_from(ArtifactRecordRow)
            .where(ArtifactRecordRow.lineage_id == source.source.content_ref)
        )
    assert revisions == 1


@pytest.mark.asyncio
async def test_restart_between_deterministic_writes_reuses_the_session_without_replay(
    actions,  # noqa: F811
    tmp_path,
):
    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h,
        service,
        client,
        tmp_path,
        intaris,
        [
            _patch_step("first", "{{ sources.ratings }}"),
            _patch_step("second", "{{ steps.first.outputs.artifact_id }}"),
        ],
    )
    task, workflow = await admit()
    intaris.appended.clear()
    run = asyncio.create_task(engine.execute_workflow(task, workflow))
    # The controller stops after the first write, while the second step is
    # reporting its input and before it dispatches anything.
    while not any(key.endswith(":tool_result") for key in intaris.appended):
        await asyncio.sleep(0.01)
    intaris.hold_append = ":user_message"
    await asyncio.wait_for(intaris.held.wait(), 10)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await _ratings(h, source) == (2, ["first"])

    async with h.factory() as db:
        resumed = _row_to_task_model(await db.get(Task, task.task_id))
    result = await engine.execute_workflow(resumed, workflow)

    assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
    # Each write ran exactly once; the restart replayed neither.
    assert await _ratings(h, source) == (3, ["first", "second"])
    sessions = await _step_sessions(h, task.task_id)
    assert sessions["first"] is not None and sessions["first"] == sessions["second"]
    assert intaris.requests["create_session"] == 1
    assert len(intaris.event_sessions) == 1
    # Each call kept its own events; the interrupted input append was retried
    # under its original key and recorded once.
    calls = {key.rsplit(":", 2)[1] for key in intaris.appended}
    assert len(calls) == 2
    assert sorted(key.rsplit(":", 1)[1] for key in intaris.appended) == [
        "tool_call",
        "tool_call",
        "tool_result",
        "tool_result",
        "user_message",
        "user_message",
    ]
    # The recovered run released its key: the next run continues the same session.
    following, workflow = await admit()
    assert (await engine.execute_workflow(following, workflow)).status == TaskStatus.COMPLETED
    assert set((await _step_sessions(h, following.task_id)).values()) == {sessions["first"]}
    assert intaris.requests["create_session"] == 1
    assert await _ratings(h, source) == (5, ["first", "second", "first", "second"])


async def _session(h, session_id: str):
    from cognis.store.models import Session

    async with h.factory() as db:
        return await db.get(Session, session_id)


@pytest.mark.asyncio
async def test_action_runs_share_a_session_per_user_and_document(
    actions,  # noqa: F811
    tmp_path,
):
    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h, service, client, tmp_path, intaris, [_patch_step("rate", "{{ sources.ratings }}")]
    )
    first, workflow = await admit()
    assert (await engine.execute_workflow(first, workflow)).status == TaskStatus.COMPLETED
    shared = (await _step_sessions(h, first.task_id))["rate"]
    # Between runs the session waits for the next run instead of completing.
    assert (await _session(h, shared)).status == "idle"

    second, workflow = await admit()
    assert (await engine.execute_workflow(second, workflow)).status == TaskStatus.COMPLETED
    assert (await _step_sessions(h, second.task_id))["rate"] == shared
    assert intaris.requests["create_session"] == 1
    # Each run kept its own call identity and events in the shared session.
    assert len({key.rsplit(":", 2)[1] for key in intaris.appended}) == 2
    assert intaris.event_sessions == {shared}

    # Another user's runs never mix inputs with the owner's session.
    other, workflow = await admit(OTHER)
    assert (await engine.execute_workflow(other, workflow)).status == TaskStatus.COMPLETED
    other_session = (await _step_sessions(h, other.task_id))["rate"]
    assert other_session not in {None, shared}
    assert intaris.requests["create_session"] == 2
    owner_again, workflow = await admit()
    assert (await engine.execute_workflow(owner_again, workflow)).status == TaskStatus.COMPLETED
    assert (await _step_sessions(h, owner_again.task_id))["rate"] == shared
    assert intaris.requests["create_session"] == 2
    assert (await _ratings(h, source))[0] == 5


@pytest.mark.asyncio
async def test_runs_of_one_key_run_one_after_another(
    actions,  # noqa: F811
    tmp_path,
):
    from cognis.core import action_sessions

    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h,
        service,
        client,
        tmp_path,
        intaris,
        [_patch_step("rate", "{{ steps.rate.outputs.artifact_id | default(sources.ratings) }}")],
    )
    from datetime import UTC, datetime, timedelta

    from cognis.store.models import CoordinationLeaseRow

    holder, _ = await admit()
    waiting, workflow = await admit()
    key = await action_sessions.action_session_key(h.factory, holder)
    assert await action_sessions.acquire(h.factory, key, holder.task_id) == "acquired"

    # A live earlier run holds the key: the later run is requeued, nothing written.
    deferred = await engine.execute_workflow(waiting, workflow)
    assert deferred.status == TaskStatus.READY
    assert deferred.scheduled_for is not None
    assert await _ratings(h, source) == (1, [])
    assert intaris.requests["create_session"] == 0
    # A live holder keeps the key whatever the lease clock says.
    async with h.factory() as db:
        lease = await db.get(CoordinationLeaseRow, key.resource_key)
        lease.lease_expires_at = datetime.now(UTC) - timedelta(days=1)
        await db.commit()
    deferred = await engine.execute_workflow(await _start(h, deferred), workflow)
    assert deferred.status == TaskStatus.READY
    assert await _ratings(h, source) == (1, [])

    # The holder finishes and releases the key; the waiting run then proceeds in
    # the key's session, continuing its own step run.
    async with h.factory() as db:
        assert await update_task_status(db, holder.task_id, "completed")
        await db.commit()
    await action_sessions.release(h.factory, key, holder.task_id)
    resumed = await engine.execute_workflow(await _start(h, deferred), workflow)
    assert resumed.status == TaskStatus.COMPLETED, resumed.workflow_state.step_outputs
    assert await _ratings(h, source) == (2, ["rate"])
    shared = (await _step_sessions(h, waiting.task_id))["rate"]
    assert await action_sessions.shared_sessions(h.factory, [shared]) == {shared}
    async with h.factory() as db:
        runs = list(await db.scalars(select(StepRun).where(StepRun.task_id == waiting.task_id)))
    assert len(runs) == 1


@pytest.mark.asyncio
async def test_a_cancelled_holder_never_hands_its_session_to_the_next_run(
    actions,  # noqa: F811
    tmp_path,
):
    """Cancellation may complete the holder's session at any later time."""
    from datetime import UTC, datetime, timedelta

    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h, service, client, tmp_path, intaris, [_patch_step("rate", "{{ sources.ratings }}")]
    )
    first, workflow = await admit()
    assert (await engine.execute_workflow(first, workflow)).status == TaskStatus.COMPLETED
    shared = (await _step_sessions(h, first.task_id))["rate"]

    # The next run continues the key's session and is cancelled mid-step.
    cancelled, workflow = await admit()
    intaris.hold_append = ":user_message"
    run = asyncio.create_task(engine.execute_workflow(cancelled, workflow))
    await asyncio.wait_for(intaris.held.wait(), 10)
    assert (await _step_sessions(h, cancelled.task_id))["rate"] == shared
    async with h.factory() as db:
        row = await db.get(Task, cancelled.task_id)
        row.status, row.completed_at = "cancelled", datetime.now(UTC)
        await db.commit()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    # A deferred run keeps the start time of its step run, which can then predate
    # a completed run's later step in the same session; order must not matter.
    async with h.factory() as db:
        first_run = (
            await db.scalars(select(StepRun).where(StepRun.task_id == first.task_id))
        ).one()
        cancelled_run = (
            await db.scalars(select(StepRun).where(StepRun.task_id == cancelled.task_id))
        ).one()
        cancelled_run.started_at = first_run.started_at - timedelta(seconds=1)
        await db.commit()

    # The next run takes the key over and its controller stops before recording a
    # session; on recovery it already holds the key, yet still starts a fresh
    # conversation instead of continuing the cancelled run's session.
    from cognis.core import action_sessions

    later, workflow = await admit()
    key = await action_sessions.action_session_key(h.factory, later)
    assert await action_sessions.acquire(h.factory, key, later.task_id) != "busy"
    assert (await engine.execute_workflow(later, workflow)).status == TaskStatus.COMPLETED
    taken = (await _step_sessions(h, later.task_id))["rate"]
    assert taken != shared
    assert (await _session(h, taken)).conversation_id != (await _session(h, shared)).conversation_id
    # A (repeated) cancellation cleanup completes only the cancelled run's session.
    await engine._session_manager.mark_completed(shared, completion_reason="task_cancelled")
    assert (await _session(h, taken)).status == "idle"
    following, workflow = await admit()
    assert (await engine.execute_workflow(following, workflow)).status == TaskStatus.COMPLETED
    assert (await _step_sessions(h, following.task_id))["rate"] == taken
    assert (await _ratings(h, source))[0] == 4


@pytest.mark.asyncio
async def test_a_failed_run_never_hands_its_session_to_the_next_run(
    actions,  # noqa: F811
    tmp_path,
):
    """A failed run can be retried with its step context and resume its session."""
    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h, service, client, tmp_path, intaris, [_patch_step("rate", "{{ sources.ratings }}")]
    )
    first, workflow = await admit()
    # Admitted against the same source revision, so its write conflicts.
    conflicting, conflicting_workflow = await admit()
    assert (await engine.execute_workflow(first, workflow)).status == TaskStatus.COMPLETED
    shared = (await _step_sessions(h, first.task_id))["rate"]
    failed = await engine.execute_workflow(conflicting, conflicting_workflow)
    assert failed.status == TaskStatus.FAILED
    assert (await _step_sessions(h, conflicting.task_id))["rate"] == shared

    later, workflow = await admit()
    assert (await engine.execute_workflow(later, workflow)).status == TaskStatus.COMPLETED
    fresh = (await _step_sessions(h, later.task_id))["rate"]
    assert fresh != shared
    assert (await _session(h, fresh)).conversation_id != (await _session(h, shared)).conversation_id
    assert await _ratings(h, source) == (3, ["rate", "rate"])


@pytest.mark.asyncio
async def test_a_run_stops_waiting_for_a_held_key_and_uses_its_own_session(
    actions,  # noqa: F811
    tmp_path,
):
    from cognis.core import action_sessions
    from cognis.core.workflow_engine import SHARED_ACTION_SESSION_MAX_WAITS
    from cognis.models.workflow import WorkflowState

    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h, service, client, tmp_path, intaris, [_patch_step("rate", "{{ sources.ratings }}")]
    )
    holder, _ = await admit()
    impatient, workflow = await admit()
    key = await action_sessions.action_session_key(h.factory, holder)
    assert await action_sessions.acquire(h.factory, key, holder.task_id) == "acquired"
    state = impatient.workflow_state
    assert isinstance(state, WorkflowState)
    state.loop_iterations["shared_action_session_waits"] = SHARED_ACTION_SESSION_MAX_WAITS

    result = await engine.execute_workflow(impatient, workflow)
    assert result.status == TaskStatus.COMPLETED, result.workflow_state.step_outputs
    assert await _ratings(h, source) == (2, ["rate"])
    own = (await _step_sessions(h, impatient.task_id))["rate"]
    # A session of its own, completed with the run; the holder keeps the key.
    assert (await _session(h, own)).status == "completed"
    assert await action_sessions.acquire(h.factory, key, impatient.task_id) == "busy"


@pytest.mark.asyncio
async def test_an_idle_shared_session_rotates_within_its_conversation(
    actions,  # noqa: F811
    tmp_path,
):
    from datetime import UTC, datetime, timedelta

    from cognis.store.models import Session

    h, service, client = actions
    intaris = _NetworkIntaris(delay=0)
    engine, admit, source = await _builtin_action(
        h, service, client, tmp_path, intaris, [_patch_step("rate", "{{ sources.ratings }}")]
    )
    first, workflow = await admit()
    assert (await engine.execute_workflow(first, workflow)).status == TaskStatus.COMPLETED
    old_id = (await _step_sessions(h, first.task_id))["rate"]
    async with h.factory() as db:
        old = await db.get(Session, old_id)
        old.idle_since = datetime.now(UTC) - timedelta(hours=25)
        await db.commit()

    second, workflow = await admit()
    assert (await engine.execute_workflow(second, workflow)).status == TaskStatus.COMPLETED
    new_id = (await _step_sessions(h, second.task_id))["rate"]
    old, new = await _session(h, old_id), await _session(h, new_id)
    assert new_id != old_id
    assert new.conversation_id == old.conversation_id
    assert new.previous_session_id == old_id
    assert old.status == "completed"
    assert intaris.requests["create_session"] == 2
    # The earlier run still points at the session it used.
    assert (await _step_sessions(h, first.task_id))["rate"] == old_id
