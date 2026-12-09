"""A task shows an image it created in its output, in Markdown and in Rich.

The image is a tool output of the task's step (owned by the task's user and
agent). The step's deliverable names it; the reader opens the delivered document
from the chat the task reports to.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from cognis.api.routes import artifacts as artifact_routes
from cognis.api.routes import deliverables as deliverable_routes
from cognis.core.deliverable_presentation import task_result_deliverable_event
from cognis.store.models import ArtifactRecordRow
from cognis.store.queries import (
    create_conversation,
    create_deliverable,
    create_step_run,
    create_task,
    get_task,
)
from tests.unit.content_trash_env import AGENT, CHAT, OWNER, png, trash_env  # noqa: F401

TASK_CHAT = "chat-task-step"


def _client(env, monkeypatch: pytest.MonkeyPatch) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(deliverable_routes.router)
    app.include_router(artifact_routes.router)
    app.state.session_factory = env.factory
    app.state.artifact_store = env.store
    app.state.config = SimpleNamespace(deliverable_share_link_ttl_seconds=60)
    reader = lambda _request: SimpleNamespace(email=OWNER)  # noqa: E731
    monkeypatch.setattr(deliverable_routes, "require_current_user", reader)
    monkeypatch.setattr(artifact_routes, "require_current_user", reader)
    # In the test's own event loop: the session factory's pool is bound to it.
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _task_step(env) -> tuple[str, str, str]:
    """A completed scheduled task whose step created a QR image; returns IDs."""
    async with env.factory() as session:
        await create_conversation(
            session,
            conversation_id=TASK_CHAT,
            user_email=OWNER,
            agent_id=AGENT,
            context_type="task",
            title="Journal handler",
        )
        task = await create_task(
            session,
            created_by=OWNER,
            agent_id=AGENT,
            title="Journal handler",
            status="running",
            source_type="schedule",
            delivery_target=CHAT,
        )
        step = await create_step_run(
            session,
            task_id=task.task_id,
            step_name="act",
            step_type="run",
            agent_id=AGENT,
            conversation_id=TASK_CHAT,
            status="running",
        )
        await session.commit()
    image = await env.file(
        content=png(40, 40), status="temporary", purpose="tool_output", conversation_id=TASK_CHAT
    )
    async with env.factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == image)
            .values(expires_at=datetime.now(UTC) + timedelta(hours=1))
        )
        await session.commit()
    return task.task_id, step.step_run_id, image


async def _finish(env, task_id: str, deliverable_id: str) -> None:
    async with env.factory() as session:
        task = await get_task(session, task_id)
        assert task is not None
        task.status = "completed"
        task.result_data = {"final_deliverable_id": deliverable_id}
        await session.commit()


async def test_markdown_output_image_is_held_and_readable_by_its_reader(
    trash_env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = trash_env
    task_id, step_run_id, image = await _task_step(env)
    async with env.factory() as session:
        document = await create_deliverable(
            session,
            step_run_id=step_run_id,
            content=f"# Záloha po splatnosti\n\n![QR Platba]({image})\n",
            format="markdown",
            title="Záloha po splatnosti",
            artifact_store=env.store,
        )
        await session.commit()
        deliverable_id = document.deliverable_id
    await _finish(env, task_id, deliverable_id)

    # The image outlives the step's temporary tool outputs.
    assert await env.status(image) == "attached"
    async with env.factory() as session:
        task = await get_task(session, task_id)
        event = await task_result_deliverable_event(session, task, recipient_email=OWNER)
    assert event is not None and event.data["deliverable_id"] == deliverable_id

    client = _client(env, monkeypatch)
    delivered = await client.get(
        f"/api/v1/deliverables/{deliverable_id}", params={"accessor_conversation_id": CHAT}
    )
    assert delivered.status_code == 200, delivered.text
    assert f"![QR Platba]({image})" in delivered.json()["content"]
    # The web reader loads the named image with the reader's own signed URL.
    signed = await client.get(f"/api/v1/artifacts/{image}/signed-url")
    assert signed.status_code == 200, signed.text


async def test_rich_output_figure_is_served_to_the_reader_of_the_delivered_document(
    trash_env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = trash_env
    task_id, step_run_id, image = await _task_step(env)
    async with env.factory() as session:
        document = await create_deliverable(
            session,
            step_run_id=step_run_id,
            content="Záloha po splatnosti",
            format="rich",
            rich={
                "type": "report",
                "blocks": [{"type": "figure", "media": {"artifact_id": image, "alt": "QR Platba"}}],
            },
            title="Záloha po splatnosti",
            artifact_store=env.store,
            media_owner_email=OWNER,
            media_accessor_conversation_id=TASK_CHAT,
            media_accessor_agent_id=AGENT,
        )
        await session.commit()
        deliverable_id = document.deliverable_id
        media_key = document.rich_payload["blocks"][0]["media"]["key"]
    await _finish(env, task_id, deliverable_id)

    async with env.factory() as session:
        task = await get_task(session, task_id)
        event = await task_result_deliverable_event(session, task, recipient_email=OWNER)
    assert event is not None and event.data["deliverable_id"] == deliverable_id

    client = _client(env, monkeypatch)
    media = await client.get(
        f"/api/v1/deliverables/{deliverable_id}/media/{media_key}",
        params={"accessor_conversation_id": CHAT},
    )
    assert media.status_code == 200, media.text
    assert media.headers["content-type"].startswith("image/png")
    assert media.content == png(40, 40)
