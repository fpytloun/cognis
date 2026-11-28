"""Discovery must not traverse ancestry for rows admitted by direct grants."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from itertools import product
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from cognis.core.artifact_access import _prefer_direct_access, content_read_predicate
from cognis.store.models import (
    ArtifactGrantRow,
    ArtifactRecordRow,
    Conversation,
    DeliverableRow,
    ManagedConversationLink,
    ProjectRow,
    Session,
)
from cognis.store.queries import create_step_run, create_task
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from tests.integration.test_read_paths import read_db as read_db

OWNER = "reads-owner@local.test"


async def test_access_fence_preserves_sql_three_valued_logic(read_db):
    async with read_db() as db:
        for left, right in product((True, False, None), repeat=2):
            direct = sa.literal(left, type_=sa.Boolean())
            fallback = sa.literal(right, type_=sa.Boolean())
            original, fenced = (
                await db.execute(
                    sa.select(sa.or_(fallback, direct), _prefer_direct_access(direct, fallback))
                )
            ).one()
            assert original is fenced


def _walk(plan: dict[str, Any]):
    yield plan
    for child in plan.get("Plans", []):
        yield from _walk(child)


async def _seed(factory, kind: str, basis: str, projected: bool) -> list[str]:
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    ids = [f"{'art' if kind == 'artifact' else 'dlv'}_cost_{index:04d}" for index in range(100)]
    async with factory() as db:
        await db.execute(
            sa.insert(Conversation),
            [
                {
                    "conversation_id": f"cost-conversation-{index}",
                    "user_email": OWNER,
                    "agent_id": "reads-owned",
                    "context_type": "agent_direct",
                }
                for index in range(3000)
            ],
        )
        await db.execute(
            sa.insert(Session),
            [
                {
                    "session_id": f"cost-session-{index}",
                    "conversation_id": f"cost-conversation-{index}",
                    "user_email": OWNER,
                    "agent_id": "reads-owned",
                }
                for index in range(3000)
            ],
        )
        if projected:
            db.add(ProjectRow(project_id="cost-project", owner_email=OWNER, name="Cost"))
            await db.flush()
        values = [
            {
                "owner_email": OWNER,
                "owner_agent_id": "reads-owned" if basis == "owner" else "reads-private",
                "session_id": "cost-session-0",
                "conversation_id": "cost-conversation-0",
                "project_id": "cost-project" if projected else None,
            }
            for _ in ids
        ]
        for ref, value in zip(ids, values, strict=True):
            if kind == "artifact":
                value.update(
                    artifact_id=ref,
                    namespace="content",
                    object_id=ref,
                    filename="cost.txt",
                    mime_type="text/plain",
                    status="stored",
                )
            else:
                value.update(
                    deliverable_id=ref,
                    storage_object_id=ref,
                    content_mime="text/markdown",
                    content_hash=hashlib.sha256(b"").hexdigest(),
                    title="Cost result",
                    format="markdown",
                )
        await db.execute(sa.insert(model), values)
        if basis == "output":
            await db.execute(
                sa.insert(ArtifactGrantRow),
                [
                    {
                        "grant_id": f"cost-grant-{index}",
                        "owner_email": OWNER,
                        "content_ref": ref,
                        "agent_id": "reads-owned",
                        "source": "output",
                    }
                    for index, ref in enumerate(ids)
                ],
            )
        await db.commit()
    return ids


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
@pytest.mark.parametrize("basis", ["owner", "output"])
@pytest.mark.parametrize("projected", [False, True])
@pytest.mark.parametrize("read_db", ["postgresql"], indirect=True)
async def test_direct_discovery_does_not_execute_provenance(
    read_db, kind, basis, projected, record_property
):
    factory = read_db
    engine = factory.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL execution-plan counters")
    expected = await _seed(factory, kind, basis, projected)
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    column = model.artifact_id if kind == "artifact" else model.deliverable_id
    statements = []

    def capture(conn, cursor, statement, parameters, context, many):
        if statement.startswith("WITH RECURSIVE content_managed_lineage"):
            statements.append((statement, parameters))

    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with factory() as db:
            predicate = await content_read_predicate(
                db, owner_email=OWNER, agent_id="reads-owned", model=model
            )
            result = (
                await db.scalars(sa.select(column).where(predicate).order_by(column).limit(25))
            ).all()
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert list(result) == expected[:25]
    assert statements
    plans = []
    async with engine.connect() as connection:
        await connection.execute(sa.text("SET plan_cache_mode=force_generic_plan"))
        for statement, parameters in statements:
            await connection.execute(sa.text(f"PREPARE content_read_probe AS {statement}"))
            args = ",".join(
                str(
                    sa.literal(value).compile(
                        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                    )
                )
                for value in parameters
            )
            value = await connection.scalar(
                sa.text(
                    "EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) "
                    f"EXECUTE content_read_probe({args})"
                )
            )
            plans.append(json.loads(value)[0] if isinstance(value, str) else value[0])
            await connection.execute(sa.text("DEALLOCATE content_read_probe"))
    ancestry = [
        node
        for plan in plans
        for node in _walk(plan["Plan"])
        if node.get("Subplan Name")
        in {"CTE content_work_scope", "CTE content_work_edges", "CTE content_managed_lineage"}
    ]
    assert ancestry
    record_property(
        "discovery_cost",
        {
            "kind": kind,
            "basis": basis,
            "projected": projected,
            "execution_ms": [plan["Execution Time"] for plan in plans],
            "recursive_loops": [node["Actual Loops"] for node in ancestry],
            "temp_blocks_written": [plan["Plan"].get("Temp Written Blocks", 0) for plan in plans],
        },
    )
    assert all(node["Actual Loops"] == 0 for node in ancestry)


@pytest.mark.parametrize("plan_mode", ["force_generic_plan", "force_custom_plan"])
@pytest.mark.parametrize("read_db", ["postgresql"], indirect=True)
async def test_mixed_discovery_joins_provenance_before_pagination(read_db, plan_mode):
    """Recent/search merge retained worker results without per-row scope scans."""
    factory = read_db
    engine = factory.kw["bind"]
    ids = await _seed(factory, "artifact", "owner", True)
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    async with factory() as db:
        await db.execute(
            sa.insert(Conversation),
            [
                {
                    "conversation_id": f"worker-{index}",
                    "user_email": OWNER,
                    "agent_id": "reads-private",
                    "context_type": "agent_work",
                }
                for index in range(201)
            ],
        )
        await db.execute(
            sa.insert(Session),
            [
                {
                    "session_id": f"worker-session-{index}",
                    "conversation_id": f"worker-{index}",
                    "user_email": OWNER,
                    "agent_id": "reads-private",
                }
                for index in range(201)
            ],
        )
        await db.execute(
            sa.insert(ManagedConversationLink),
            [
                {
                    "link_id": f"cost-link-{index}",
                    "root_link_id": f"cost-link-{index}",
                    "depth": 1,
                    "user_email": OWNER,
                    "controller_agent_id": "reads-owned",
                    "controller_conversation_id": f"cost-conversation-{index}",
                    "controller_session_id": f"cost-session-{index}",
                    "target_agent_id": "reads-private",
                    "target_conversation_id": f"worker-{index}",
                    "target_session_id": f"worker-session-{index}",
                    "title": "Worker",
                    "conversation_state": "closed",
                }
                for index in range(200)
            ],
        )
        for index, ref in enumerate(ids):
            await db.execute(
                sa.update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id == ref)
                .values(
                    owner_agent_id="reads-owned" if index < 50 else "reads-private",
                    session_id="worker-session-0" if index < 75 else "worker-session-200",
                    conversation_id="worker-0" if index < 75 else "worker-200",
                    created_at=origin + timedelta(seconds=index),
                )
            )
        # Task provenance must also work without a document session/conversation.
        for suffix, agent_id, seconds in (
            ("retained", "reads-owned", 75),
            ("unrelated", "reads-private", 101),
        ):
            task = await create_task(db, created_by=OWNER, agent_id=agent_id, title="Cost task")
            step = await create_step_run(
                db,
                task_id=task.task_id,
                step_name="result",
                step_type="run",
                agent_id="reads-private",
            )
            db.add(
                DeliverableRow(
                    deliverable_id=f"dlv_cost_{suffix}",
                    step_run_id=step.step_run_id,
                    owner_email=OWNER,
                    owner_agent_id="reads-private",
                    project_id="cost-project",
                    title="Cost result",
                    content_mime="text/markdown",
                    content_hash=hashlib.sha256(b"").hexdigest(),
                    storage_object_id=f"cost-{suffix}",
                    format="markdown",
                    status="approved",
                    created_at=origin + timedelta(seconds=seconds),
                )
            )
        await db.commit()
        schema = engine.get_execution_options()["schema_translate_map"][None]
        for model in (
            ArtifactRecordRow,
            DeliverableRow,
            Conversation,
            Session,
            ManagedConversationLink,
        ):
            await db.execute(sa.text(f'ANALYZE "{schema}".{model.__tablename__}'))
        await db.commit()

    statements = []

    def capture(conn, cursor, statement, parameters, context, many):
        if statement.startswith("WITH RECURSIVE content_managed_lineage"):
            statements.append((statement, parameters))

    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        for name, arguments in (
            ("artifact_list_recent", {"limit": 5}),
            ("artifact_search", {"limit": 5, "query": "cost"}),
        ):
            result = await handle_artifact_tool(
                name,
                arguments,
                llm=None,
                artifact_store=None,
                session_factory=factory,
                user_email=OWNER,
                runtime_metadata={
                    "agent_id": "reads-owned",
                    "conversation_id": "cost-conversation-0",
                    "session_id": "cost-session-0",
                },
            )
            assert not result.is_error, result.output
            assert [item["artifact_id"] for item in result.metadata["items"]] == [
                "dlv_cost_retained",
                ids[74],
                ids[73],
                ids[72],
                ids[71],
            ]
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)

    assert statements
    async with engine.connect() as connection:
        await connection.execute(sa.text(f"SET LOCAL plan_cache_mode={plan_mode}"))
        await connection.execute(sa.text("SET LOCAL statement_timeout='5s'"))
        for statement, parameters in statements:
            await connection.execute(sa.text(f"PREPARE mixed_discovery AS {statement}"))
            args = ",".join(
                str(
                    sa.literal(value).compile(
                        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                    )
                )
                for value in parameters
            )
            value = await connection.scalar(
                sa.text(
                    "EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) "
                    f"EXECUTE mixed_discovery({args})"
                )
            )
            plan = json.loads(value)[0] if isinstance(value, str) else value[0]
            scans = [
                node
                for node in _walk(plan["Plan"])
                if node["Node Type"] == "CTE Scan" and node.get("CTE Name") == "content_work_scope"
            ]
            assert scans
            assert all(node["Actual Loops"] <= 1 for node in scans)
            await connection.execute(sa.text("DEALLOCATE mixed_discovery"))
