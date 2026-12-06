"""File actions through authenticated/public HTTP and transactional task admission."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image
from sqlalchemy import func, select

from cognis.models import feedback as dto
from cognis.models.feedback_routes import CAPABILITY_HEADER, GUEST_HEADER
from cognis.store.models import ArtifactRecordRow, DeliverableActionRun, Task
from tests.unit.test_feedback_runtime import OTHER, OWNER, harness  # noqa: F401
from tests.unit.test_rich_actions_runtime import actions, endpoint, publish  # noqa: F401


def image_bytes() -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (16, 16), "green").save(stream, format="PNG")
    return stream.getvalue()


async def file_document(h, *, max_bytes=20 * 1024 * 1024, max_files=1, accept=("image/*",)):
    return await publish(
        h,
        body={
            "type": "report",
            "title": "Upload a label",
            "actions": {
                "record": {
                    "label": "Save label",
                    "inputs": {
                        "photo": {
                            "type": "file",
                            "accept": list(accept),
                            "max_bytes": max_bytes,
                            "max_files": max_files,
                        }
                    },
                    "workflow": {
                        "steps": [
                            {
                                "name": "receive",
                                "type": "complete",
                                "complete": {
                                    "summary": "Received label",
                                    "outputs": {"photo": "{{ inputs.photo[0].artifact_id }}"},
                                },
                            }
                        ]
                    },
                }
            },
            "blocks": [{"type": "action", "title": "Label", "run": "record"}],
        },
    )


def upload_url(document):
    return endpoint(document).removesuffix("/runs") + "/uploads/photo"


async def upload(client, url, headers, key, *, content=None, mime="image/png", **params):
    return await client.post(
        url,
        params={"idempotency_key": key, "filename": "label.png", **params},
        headers={**headers, "content-type": mime},
        content=image_bytes() if content is None else content,
    )


@pytest.mark.asyncio
async def test_owner_upload_atomic_audit_and_idempotent_run(actions, tmp_path):  # noqa: F811
    from cognis.core.task_queue import _row_to_task_model
    from cognis.models.task import TaskStatus
    from cognis.store.queries import update_task_status
    from tests.unit.test_workflow_deterministic_execution import _engine_runtime

    h, service, client = actions
    document = await file_document(h)
    headers = {"x-test-user": OWNER}
    first = await upload(client, upload_url(document), headers, "owner-label")
    assert first.status_code == 200, first.text
    ref = first.json()
    repeated = await upload(client, upload_url(document), headers, "owner-label")
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == ref
    body = {"idempotency_key": "owner-label", "inputs": {"photo": [ref["artifact_id"]]}}
    responses = await asyncio.gather(
        *[client.post(endpoint(document), headers=headers, json=body) for _ in range(2)]
    )
    assert [response.status_code for response in responses] == [200, 200], [
        r.text for r in responses
    ]
    run = responses[0].json()
    assert responses[1].json()["run_id"] == run["run_id"]
    assert run["inputs"] == {"photo": [ref]}
    assert (run["triggered_by"], run["surface"]) == (f"user:{OWNER}", "owner")
    retry_upload = await upload(client, upload_url(document), headers, "owner-label")
    assert retry_upload.status_code == 200, retry_upload.text
    assert retry_upload.json() == ref
    async with h.factory() as db:
        artifact = await db.get(ArtifactRecordRow, ref["artifact_id"])
        assert (
            artifact.owner_email,
            artifact.owner_agent_id,
            artifact.status,
            artifact.expires_at,
        ) == (
            OWNER,
            h.agent_id,
            "attached",
            None,
        )
        assert await db.scalar(select(func.count()).select_from(DeliverableActionRun)) == 1
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ArtifactRecordRow)
                .where(ArtifactRecordRow.purpose == "action_input")
            )
            == 1
        )
        task = _row_to_task_model(await db.get(Task, run["task_id"]))
        assert await update_task_status(db, task.task_id, "running")
        await db.commit()
    _, _, engine, _, _ = await _engine_runtime(tmp_path, database_engine=h.engine)
    task.status = TaskStatus.RUNNING
    workflow = await service.registry.get(task.workflow_id, owner_email=OWNER)
    result = await engine.execute_workflow(task, workflow)
    assert result.status == TaskStatus.COMPLETED, result.workflow_state
    assert result.workflow_state.step_outputs["receive"]["outputs"]["photo"] == ref["artifact_id"]
    link = await client.get(
        endpoint(document).split("/actions/")[0]
        + f"/action-runs/{run['run_id']}/files/{ref['artifact_id']}",
        headers=headers,
    )
    assert link.status_code == 200, link.text
    assert link.json()["url"]


@pytest.mark.asyncio
@pytest.mark.parametrize("secondary", [False, True], ids=["owned-agent", "system-agent"])
async def test_action_file_is_readable_by_workflow_agent_only(actions, tmp_path, secondary):  # noqa: F811
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from cognis.core.artifact_maintenance import ArtifactMaintenanceService
    from cognis.core.runtime import ResolvedStepRuntime
    from cognis.core.task_queue import _row_to_task_model
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition
    from cognis.models.session import ConversationContext, ConversationModel, SessionModel
    from cognis.models.task import TaskStatus
    from cognis.models.tool import EvaluationResult, ToolCall
    from cognis.models.workflow import StepEvaluation, StepOutput
    from cognis.store.models import Agent
    from cognis.store.queries import create_conversation, create_session, update_task_status
    from cognis.tools.builtin.artifact_tools import ARTIFACT_READ_TOOL
    from cognis.tools.registry import RegisteredTool, ToolRegistry
    from tests.unit.test_workflow_deterministic_execution import (
        _DeterministicAgentLoop,
        _engine_runtime,
    )

    h, service, client = actions
    unrelated = await h.source(b"Owner-only secret", "text/plain", "unrelated.txt")
    unrelated_id = unrelated.source.content_ref
    target_id = "system:research" if secondary else f"agent_{uuid4().hex}"
    document = await publish(
        h,
        body={
            "type": "report",
            "title": "Read a label",
            "actions": {
                "record": {
                    "label": "Read label",
                    "inputs": {
                        "photo": {"type": "file", "accept": ["text/plain"], "max_bytes": 1024},
                        "note": {"type": "text", "max_length": 128},
                    },
                    "workflow": {
                        "steps": [
                            {
                                "name": "inspect",
                                "type": "run",
                                "prompt": "Read the supplied label.",
                                "agent_override": target_id,
                                "require_deliverable": False,
                            },
                            {
                                "name": "done",
                                "type": "complete",
                                "complete": {"summary": "Label received"},
                            },
                        ]
                    },
                }
            },
            "blocks": [{"type": "action", "title": "Label", "run": "record"}],
        },
    )
    headers = {"x-test-user": OWNER}
    response = await upload(
        client,
        upload_url(document),
        headers,
        "secondary-reader",
        content=b"Synthetic coffee label",
        mime="text/plain",
    )
    assert response.status_code == 200, response.text
    file_ref = response.json()["artifact_id"]
    response = await client.post(
        endpoint(document),
        headers=headers,
        json={
            "idempotency_key": "secondary-reader",
            "inputs": {"photo": [file_ref], "note": unrelated_id},
        },
    )
    assert response.status_code == 200, response.text
    async with h.factory() as db:
        primary_row = await db.get(Agent, h.agent_id)
        primary_row.status = "active"
        db.add(
            Agent(
                agent_id=target_id,
                owner_email=OWNER,
                name="Reader",
                status="active",
                agent_type="secondary" if secondary else "primary",
                is_system=secondary,
            )
        )
        task = _row_to_task_model(await db.get(Task, response.json()["task_id"]))
        assert await update_task_status(db, task.task_id, "running")
        await db.commit()
    task.status = TaskStatus.RUNNING
    await ArtifactMaintenanceService(session_factory=h.factory, artifact_store=h.store).run_once()

    guards = AsyncMock()
    guards.evaluate.return_value = EvaluationResult(decision="approve", call_id=uuid4().hex)
    router = ToolRouter(guardrails=guards, artifact_store=h.store, session_factory=h.factory)
    loop = _DeterministicAgentLoop()
    results = []

    async def run_step(ctx, **_kwargs):
        file_inputs = ctx.workflow_state.action_context.inputs
        for artifact_id in (file_inputs["photo"][0]["artifact_id"], file_inputs["note"]):
            results.append(
                await router.execute(
                    ToolCall(
                        call_id=uuid4().hex,
                        name="artifact_read",
                        arguments={"artifact_id": artifact_id},
                    ),
                    ctx.session,
                    ctx.agent,
                    ctx.tool_registry,
                    executor=ctx.executor_connection,
                )
            )
        return StepOutput(summary="Read complete", content="Read complete")

    loop.run_step = AsyncMock(side_effect=run_step)
    evaluator = SimpleNamespace(
        evaluate=AsyncMock(return_value=StepEvaluation(decision="approved", reasoning="Complete"))
    )
    _, _, engine, _, _ = await _engine_runtime(tmp_path, agent_loop=loop, database_engine=h.engine)
    engine._step_evaluator = evaluator
    engine._session_manager.mark_idle = AsyncMock()
    primary = AgentDefinition(
        agent_id=h.agent_id, owner_email=OWNER, name="Owner", agent_type="primary"
    )
    target = AgentDefinition(
        agent_id=target_id,
        owner_email=OWNER,
        name="Reader",
        agent_type="secondary" if secondary else "primary",
        is_system=secondary,
    )
    engine._resolve_step_agents = AsyncMock(return_value=(primary, target))
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=ARTIFACT_READ_TOOL))

    async def runtime(**_kwargs):
        return ResolvedStepRuntime(
            tool_registry=registry,
            executor_connection=SimpleNamespace(executor_id="action-executor"),
            cleanup=AsyncMock(),
            executor_environment=None,
        )

    async def sessions(_task, _step, _agent, **_kwargs):
        async with h.factory() as db:
            conversation = await create_conversation(db, OWNER, target_id, "agent_task")
            session = await create_session(db, conversation.conversation_id, OWNER, target_id)
            await db.commit()
        return (
            ConversationModel(
                conversation_id=conversation.conversation_id,
                user_email=OWNER,
                agent_id=conversation.agent_id,
                context=ConversationContext(type="agent_task"),
            ),
            SessionModel.model_validate(session, from_attributes=True),
        )

    engine._resolve_step_runtime = runtime
    engine._create_step_session = sessions
    workflow = await service.registry.get(task.workflow_id, owner_email=OWNER)
    result = await engine.execute_workflow(task, workflow)
    assert len(results) == 2
    assert not results[0].is_error, results[0].output
    assert "Synthetic coffee label" in results[0].output
    assert results[1].is_error
    assert "Owner-only secret" not in results[1].output
    assert result.status == TaskStatus.COMPLETED, result.workflow_state


@pytest.mark.asyncio
async def test_server_rejects_type_size_count_and_cross_submission_binding(actions):  # noqa: F811
    h, _, client = actions
    document = await file_document(h, max_bytes=1000)
    headers = {"x-test-user": OWNER}

    async def chunked():
        yield image_bytes()

    unknown_size = await client.post(
        upload_url(document),
        params={"idempotency_key": "chunked", "filename": "label.png"},
        headers={**headers, "content-type": "image/png"},
        content=chunked(),
    )
    assert unknown_size.status_code == 411
    for content, mime, status in [
        (b"text", "text/plain", 422),
        (b"not an image", "image/png", 422),
        (b"x" * 1001, "image/png", 413),
    ]:
        response = await upload(
            client, upload_url(document), headers, mime + str(status), content=content, mime=mime
        )
        assert response.status_code == status, response.text
    slot = await upload(client, upload_url(document), headers, "slot", slot=1)
    assert slot.status_code == 422
    accepted = await upload(client, upload_url(document), headers, "bound")
    assert accepted.status_code == 200, accepted.text
    ref = accepted.json()["artifact_id"]
    for key, files in [("wrong-key", [ref]), ("bound", [ref, ref]), ("bound", [])]:
        response = await client.post(
            endpoint(document),
            headers=headers,
            json={
                "idempotency_key": key,
                "inputs": {"photo": files},
            },
        )
        assert response.status_code == 422, response.text
    async with h.factory() as db:
        assert await db.scalar(select(func.count()).select_from(DeliverableActionRun)) == 0
        assert (await db.get(ArtifactRecordRow, ref)).status == "temporary"


def iphone_jpeg() -> bytes:
    """A JPEG shaped like an iPhone photo with an HDR gain map: MPF with two images."""
    stream = io.BytesIO()
    Image.new("RGB", (40, 30), "blue").save(
        stream, format="MPO", save_all=True, append_images=[Image.new("L", (20, 15), 128)]
    )
    return stream.getvalue()


def heic_photo() -> bytes:
    import pillow_heif

    stream = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (64, 48), "red")).save(stream, quality=80)
    return stream.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("accept", [["image/jpeg", "image/png"], ["image/*"]])
async def test_iphone_photos_are_accepted_and_heic_is_stored_as_jpeg(actions, accept):  # noqa: F811
    h, _, client = actions
    document = await file_document(h, accept=accept)
    headers = {"x-test-user": OWNER}
    heic = heic_photo()
    gain_map_jpeg = iphone_jpeg()
    for key, content, mime, stored in [
        ("mpf", gain_map_jpeg, "image/jpeg", ("label.png", (40, 30))),
        ("heic", heic, "image/heic", ("label.jpg", (64, 48))),
        # Bytes decide, not the declared type.
        ("heic-as-jpeg", heic, "image/jpeg", ("label.jpg", (64, 48))),
        ("heic-untyped", heic, "application/octet-stream", ("label.jpg", (64, 48))),
    ]:
        response = await upload(
            client, upload_url(document), headers, key, content=content, mime=mime
        )
        assert response.status_code == 200, response.text
        ref = response.json()
        assert (ref["mime_type"], ref["filename"]) == ("image/jpeg", stored[0])
        async with h.factory() as db:
            row = await db.get(ArtifactRecordRow, ref["artifact_id"])
        content, _ = await h.store.async_load(row.namespace, row.object_id, row.filename)
        assert ref["size_bytes"] == len(content)
        with Image.open(io.BytesIO(content)) as image:
            assert (image.format in {"JPEG", "MPO"}, image.size) == (True, stored[1])
    broken = await upload(
        client, upload_url(document), headers, "broken", content=heic[:40], mime="image/heic"
    )
    assert (broken.status_code, broken.json()["detail"]["code"]) == (422, "invalid_image")
    untyped = await upload(
        client,
        upload_url(document),
        headers,
        "untyped",
        content=b"%PDF-1.7\n" * 4,
        mime="application/octet-stream",
    )
    assert (untyped.status_code, untyped.json()["detail"]["code"]) == (422, "invalid_mime")
    documents_only = await file_document(h, accept=["application/pdf"])
    refused = await upload(
        client, upload_url(documents_only), headers, "pdf-only", content=heic, mime="image/heic"
    )
    assert refused.status_code == 422, refused.text


@pytest.mark.asyncio
async def test_pending_validation_cannot_admit_and_failed_upload_can_retry(actions, monkeypatch):  # noqa: F811
    h, _, client = actions
    document = await file_document(h)
    headers = {"x-test-user": OWNER}
    invalid = await upload(client, upload_url(document), headers, "retry", content=b"not an image")
    assert invalid.status_code == 422
    accepted = await upload(client, upload_url(document), headers, "retry")
    assert accepted.status_code == 200, accepted.text

    loading, release = asyncio.Event(), asyncio.Event()
    original = h.store.async_load

    async def paused(namespace, object_id, filename):
        if namespace == "attachments":
            loading.set()
            await release.wait()
        return await original(namespace, object_id, filename)

    monkeypatch.setattr(h.store, "async_load", paused)
    pending = asyncio.create_task(upload(client, upload_url(document), headers, "pending"))
    try:
        await asyncio.wait_for(loading.wait(), 10)
        async with h.factory() as db:
            staged = await db.scalar(
                select(ArtifactRecordRow).where(
                    ArtifactRecordRow.purpose == "action_input",
                    ArtifactRecordRow.content_hash.is_(None),
                )
            )
            artifact_id = staged.artifact_id
        blocked = await client.post(
            endpoint(document),
            headers=headers,
            json={
                "idempotency_key": "pending",
                "inputs": {"photo": [artifact_id]},
            },
        )
        assert blocked.status_code == 422
        concurrent = await upload(client, upload_url(document), headers, "pending")
        assert concurrent.status_code == 409, concurrent.text
    finally:
        release.set()
        complete = await pending
    assert complete.status_code == 200, complete.text
    assert complete.json()["artifact_id"] == artifact_id
    run = await client.post(
        endpoint(document),
        headers=headers,
        json={
            "idempotency_key": "pending",
            "inputs": {"photo": [artifact_id]},
        },
    )
    assert run.status_code == 200, run.text


async def guest_headers(h, client, document, *, allow=True):
    resolved = await h.service.sources.resolve(
        h.actor,
        dto.ResolveSourceRequest(
            source=dto.DocumentSourceRef(kind="document", content_ref=document.deliverable_id),
            context=dto.StandaloneFeedbackContext(kind="standalone"),
        ),
    )
    share = await h.service.public.create_share(
        h.actor,
        resolved.subject_id,
        dto.ShareRequest(
            source=resolved.source,
            expected_content_digest=resolved.content_digest,
            allow_comments=True,
            allow_actions=allow,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ),
    )
    response = await client.post(
        "/api/v1/public/feedback/exchange",
        json={
            "share_token": share.share_token,
            "create_guest": True,
            "display_name": "Photographer",
        },
    )
    assert response.status_code == 200, response.text
    value = response.json()
    return share, {
        CAPABILITY_HEADER: value["capability"],
        GUEST_HEADER: value["guest_session"]["guest_capability"],
    }


@pytest.mark.asyncio
async def test_guest_permission_size_ownership_and_revocation(actions):  # noqa: F811
    h, _, client = actions
    document = await file_document(h)
    share, headers = await guest_headers(h, client, document, allow=False)
    url = "/api/v1/public/feedback/actions/record/uploads/photo"
    query = {"deliverable_id": document.deliverable_id}
    denied = await upload(client, url, headers, "blocked", **query)
    assert denied.status_code in {403, 404}
    await h.service.public.update_share(
        h.actor,
        share.share_id,
        dto.ShareUpdateRequest(
            expected_version=1,
            allow_actions=True,
        ),
    )
    renewed = await client.post(
        "/api/v1/public/feedback/exchange",
        json={
            "share_token": share.share_token,
            "create_guest": True,
            "display_name": "Photographer",
        },
    )
    assert renewed.status_code == 200, renewed.text
    exchange = renewed.json()
    headers = {
        CAPABILITY_HEADER: exchange["capability"],
        GUEST_HEADER: exchange["guest_session"]["guest_capability"],
    }
    large = await upload(
        client, url, headers, "large", content=b"x" * (5 * 1024 * 1024 + 1), **query
    )
    assert large.status_code == 413, large.text
    accepted = await upload(client, url, headers, "guest-label", **query)
    assert accepted.status_code == 200, accepted.text
    ref = accepted.json()
    wrong = await client.post(
        endpoint(document),
        headers={"x-test-user": OWNER},
        json={
            "idempotency_key": "guest-label",
            "inputs": {"photo": [ref["artifact_id"]]},
        },
    )
    assert wrong.status_code == 422
    run_url = "/api/v1/public/feedback/actions/record/runs"
    admitted = await client.post(
        run_url,
        params=query,
        headers=headers,
        json={
            "idempotency_key": "guest-label",
            "inputs": {"photo": [ref["artifact_id"]]},
        },
    )
    assert admitted.status_code == 200, admitted.text
    run = admitted.json()
    assert run["surface"] == "link" and run["share_id"] == share.share_id
    assert run["triggered_by"].startswith("guest:")
    assert run["inputs"] == {"photo": [ref]}
    async with h.factory() as db:
        artifact = await db.get(ArtifactRecordRow, ref["artifact_id"])
        assert (artifact.owner_email, artifact.owner_agent_id, artifact.status) == (
            OWNER,
            h.agent_id,
            "attached",
        )
    await h.service.public.update_share(
        h.actor,
        share.share_id,
        dto.ShareUpdateRequest(
            expected_version=2,
            allow_actions=False,
        ),
    )
    revoked = await upload(client, url, headers, "revoked", **query)
    assert revoked.status_code in {403, 404}


@pytest.mark.asyncio
async def test_guest_one_strict_rate_bucket_includes_uploads(actions):  # noqa: F811
    h, _, client = actions
    document = await file_document(h)
    _, headers = await guest_headers(h, client, document)
    for index in range(4):
        response = await upload(
            client,
            "/api/v1/public/feedback/actions/record/uploads/photo",
            headers,
            f"upload-{index}",
            deliverable_id=document.deliverable_id,
        )
        assert response.status_code == 200, response.text
    limited = await upload(
        client,
        "/api/v1/public/feedback/actions/record/uploads/photo",
        headers,
        "fifth",
        deliverable_id=document.deliverable_id,
    )
    assert limited.status_code == 429
