"""Live table image admission through action HTTP and source evaluation."""

from __future__ import annotations

import base64
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from PIL import Image

from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import deliverables as deliverable_routes
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.deliverable_links import _sign_share_token
from cognis.core.deliverable_preview import prepare_deliverable_html
from cognis.core.events import EventBus
from cognis.core.runtime import ResolvedStepRuntime
from cognis.core.session import SessionManager
from cognis.core.task_queue import _row_to_task_model
from cognis.core.tool_router import ToolRouter
from cognis.core.workflow_engine import WorkflowEngine
from cognis.models.task import TaskStatus
from cognis.models.tool import EvaluationResult
from cognis.models.workflow import Workflow
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.models import DeliverableRow, Task
from cognis.store.queries import create_executor, update_task_status
from cognis.tools.builtin.artifact_tools import ARTIFACT_WRITE_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_feedback_runtime import OTHER, OWNER, harness  # noqa: F401
from tests.unit.test_rich_action_files import image_bytes, upload, upload_url
from tests.unit.test_rich_actions_runtime import actions, endpoint, publish  # noqa: F401
from tests.unit.test_workflow_deterministic_execution import (
    _DeterministicAgentLoop,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["image", "large_bmp", "large_dimensions", "private", "text", "other_document", "staged"],
)
async def test_live_table_action_images(actions, kind):  # noqa: F811
    h, _, client = actions
    source = await h.source(b"[]", "application/json", "rows.json")
    body = {
        "type": "report",
        "title": "Bags",
        "data_sources": {"bags": {"artifact": source.source.content_ref}},
        "actions": {
            "record": {
                "label": "Add a bag",
                "inputs": {
                    "photo": {"type": "file"},
                    "note": {"type": "text", "max_length": 128, "default": ""},
                },
                "workflow": {
                    "steps": [
                        {
                            "name": "append",
                            "type": "tool_call",
                            "tool_call": {
                                "tool": "artifact_write",
                                "allow_side_effects": True,
                                "args": {
                                    "supersedes": "{{ sources.bags }}",
                                    "patch": [
                                        {
                                            "op": "add",
                                            "path": "/-",
                                            "value": {"photo": "{{ inputs.photo[0].artifact_id }}"},
                                        }
                                    ],
                                },
                            },
                        }
                    ]
                },
            }
        },
        "blocks": [
            {"type": "action", "run": "record"},
            {
                "type": "data_table",
                "row_key": "photo",
                "columns": [{"key": "photo", "label": "Label", "format": "image"}],
                "rows": {"query": "SELECT * FROM bags"},
            },
        ],
    }
    document = await publish(h, body=body)
    headers = {"x-test-user": OWNER}
    data_url = f"/api/v1/deliverables/{document.deliverable_id}/data"
    initial = await client.get(data_url, headers=headers)
    assert initial.status_code == 200, initial.text
    assert initial.json()["media_manifest"] == {}
    target = await publish(h, body=body) if kind == "other_document" else document
    content = b"not an image" if kind == "text" else image_bytes()
    mime = "text/plain" if kind == "text" else "image/png"
    if kind in {"large_bmp", "large_dimensions"}:
        stream = io.BytesIO()
        if kind == "large_bmp":
            Image.new("RGB", (1900, 1900), "green").save(stream, format="BMP")
            mime = "image/bmp"
        else:
            Image.new("1", (8193, 8193)).save(stream, format="PNG")
        content = stream.getvalue()
    uploaded = await upload(
        client,
        upload_url(target),
        headers,
        "bag",
        content=content,
        mime=mime,
    )
    assert uploaded.status_code == 200, uploaded.text
    ref = uploaded.json()["artifact_id"]
    private = await h.source(image_bytes(), "image/png", "private.png")
    if kind != "staged":
        run = await client.post(
            endpoint(target),
            headers=headers,
            json={
                "idempotency_key": "bag",
                "inputs": {
                    "photo": [ref],
                    "note": private.source.content_ref,
                },
            },
        )
        assert run.status_code == 200, run.text
    if kind == "private":
        ref = private.source.content_ref
    if kind == "image":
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

        registry = ToolRegistry()
        registry.register(RegisteredTool(definition=ARTIFACT_WRITE_TOOL))
        providers = SimpleNamespace(llm=AsyncMock(), guardrails=AsyncMock())
        providers.guardrails.record_events.return_value = SimpleNamespace(ok=True)
        manager = SessionManager(h.factory, providers, SimpleNamespace(evict=AsyncMock()))
        async with h.factory() as db:
            executor = await create_executor(
                db, name="Action workflow", owner_email=OWNER, executor_type="websocket"
            )
            executor_id = executor.executor_id
            await db.commit()
        engine = WorkflowEngine(
            session_factory=h.factory,
            providers=providers,
            agent_loop=ArtifactLoop(),
            step_evaluator=SimpleNamespace(),
            workflow_registry=SimpleNamespace(),
            session_manager=manager,
            event_bus=EventBus(),
            pause_waiter=SimpleNamespace(),
            step_runtime_factory=AsyncMock(
                return_value=ResolvedStepRuntime(
                    tool_registry=registry,
                    executor_connection=SimpleNamespace(executor_id=executor_id),
                    cleanup=AsyncMock(),
                    executor_environment=None,
                    active_executor_id=executor_id,
                )
            ),
        )
        async with h.factory() as db:
            task_row = await db.get(Task, run.json()["task_id"])
            task = _row_to_task_model(task_row)
            await update_task_status(db, task.task_id, "running")
            await db.commit()
        task.status = TaskStatus.RUNNING
        workflow = Workflow.model_validate(task.workflow_state.effective_workflow_definition)
        await engine.execute_workflow(task, workflow)
        assert task.status == TaskStatus.COMPLETED
    else:
        await write_artifact_document(
            session_factory=h.factory,
            artifact_store=h.store,
            actor=ContentActor(OWNER, h.agent_id, h.conversation_id, None),
            content=json.dumps([{"photo": ref}]).encode(),
            filename="rows.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=source.source.content_ref,
        )
    result = await client.get(data_url, headers=headers)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["deliverable_id"] == document.deliverable_id
    fields = data["blocks"]["$.blocks[1]"]["fields"]
    assert fields["rows"] == [{"photo": ref}]
    key = "media_" + ref.removeprefix("art_")
    is_image = kind in {"image", "large_bmp", "large_dimensions"}
    assert fields["columns"][0]["images"] == ([{"key": key}] if is_image else [])
    assert set(data["media_manifest"]) == ({key} if is_image else set())
    media_url = f"/api/v1/deliverables/{document.deliverable_id}/media/{key}"
    response = await client.get(media_url, headers=headers)
    assert response.status_code == (200 if is_image else 404), response.text
    if is_image:
        assert response.content == content
    if kind == "private":
        body["blocks"][1]["columns"][0]["images"] = [{"ref": ref}]
        declared = await publish(h, body=body)
        assert declared.rich_payload["media_manifest"]
    if kind == "image":
        token = _sign_share_token(
            h.store._config.signing_secret, document.deliverable_id, int(time.time()) + 60
        )
        shared = f"/api/v1/deliverables/share/{token}/media/{key}"
        public_app = FastAPI()
        public_app.include_router(deliverable_routes.router)
        public_app.add_middleware(AuthenticationMiddleware)
        public_app.state.session_factory = h.factory
        public_app.state.artifact_store = h.store
        public_app.state.config = SimpleNamespace(deliverable_share_link_ttl_seconds=60)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public_app), base_url="http://test"
        ) as anonymous:
            assert (await anonymous.get(shared)).status_code == 200
            tampered = shared.replace(token, token[:-2] + "zz")
            assert (await anonymous.get(tampered)).status_code == 404
        async with h.factory() as db:
            row = await db.get(DeliverableRow, document.deliverable_id)
            assert row.revision == 1
        await hydrate_deliverable_payload(row, h.store)
        exported = await prepare_deliverable_html(
            row, artifact_store=h.store, session_factory=h.factory
        )
        cell = BeautifulSoup(exported, "html.parser").select_one("td.cell-image img")
        assert cell is not None
        assert cell["src"] == "data:image/png;base64," + base64.b64encode(content).decode()
        assert ref not in exported
        expired = _sign_share_token(
            h.store._config.signing_secret, document.deliverable_id, int(time.time()) - 1
        )
        assert (
            await client.get(f"/api/v1/deliverables/share/{expired}/media/{key}")
        ).status_code == 404
        assert (await client.get(media_url, headers={"x-test-user": OTHER})).status_code == 404
