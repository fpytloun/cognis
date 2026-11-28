"""Owner images granted to a live table by an image column's declared purpose."""

from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import deliverables as deliverable_routes
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.deliverable_links import _sign_share_token
from cognis.core.tool_router import ToolRouter
from cognis.models.agent import AgentDefinition, AgentPermissions
from cognis.models.deliverable import RichPayloadValidationError
from cognis.models.session import SessionModel
from cognis.models.tool import Permission, ToolCall, ToolResult
from cognis.store.models import ArtifactRecordRow, Session
from cognis.tools.executor.document import ARTIFACT_PUBLISH_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_feedback_runtime import OTHER, OWNER, harness  # noqa: F401
from tests.unit.test_rich_action_files import image_bytes
from tests.unit.test_rich_actions_runtime import actions, publish  # noqa: F401
from tests.unit.test_tool_router import _Guardrails, _RemoteExecutor


async def _owned(h, *, owner: str, purpose: str, content: bytes, mime: str) -> str:
    written, _ = await write_artifact_document(
        session_factory=h.factory,
        artifact_store=h.store,
        actor=ContentActor(owner, h.agent_id, h.conversation_id, None),
        content=content,
        filename="photo.png",
        mime_type=mime,
        kind="image",
        purpose=purpose,
    )
    return written.artifact_id


def _body(source_ref: str, column: dict) -> dict:
    return {
        "type": "report",
        "title": "Coffees",
        "data_sources": {"coffees": {"artifact": source_ref}},
        "blocks": [
            {
                "type": "data_table",
                "row_key": "photo",
                "columns": [{"key": "photo", "label": "Photo", "format": "image", **column}],
                "rows": {"query": "SELECT * FROM coffees"},
            }
        ],
    }


@pytest.mark.asyncio
async def test_image_purpose_shows_only_owner_images_of_that_purpose(actions):  # noqa: F811
    h, _, client = actions
    photo = await _owned(
        h, owner=OWNER, purpose="coffee_image", content=image_bytes(), mime="image/png"
    )
    other_purpose = await _owned(
        h, owner=OWNER, purpose="chat_input", content=image_bytes(), mime="image/png"
    )
    not_image = await _owned(
        h, owner=OWNER, purpose="coffee_image", content=b"not an image", mime="text/plain"
    )
    foreign = await _owned(
        h, owner=OTHER, purpose="coffee_image", content=image_bytes(), mime="image/png"
    )
    refs = [photo, other_purpose, not_image, foreign]
    source = await h.source(
        json.dumps([{"photo": ref} for ref in refs]).encode(), "application/json", "rows.json"
    )
    headers = {"x-test-user": OWNER}

    granted = await publish(
        h, body=_body(source.source.content_ref, {"image_purpose": "coffee_image"})
    )

    key = "media_" + photo.removeprefix("art_")
    data = (
        await client.get(f"/api/v1/deliverables/{granted.deliverable_id}/data", headers=headers)
    ).json()
    assert set(data["media_manifest"]) == {key}
    assert data["blocks"]["$.blocks[0]"]["fields"]["columns"][0]["images"] == [{"key": key}]
    shown = await client.get(
        f"/api/v1/deliverables/{granted.deliverable_id}/media/{key}", headers=headers
    )
    assert shown.status_code == 200
    assert shown.content == image_bytes()
    for ref in refs[1:]:
        hidden = "media_" + ref.removeprefix("art_")
        url = f"/api/v1/deliverables/{granted.deliverable_id}/media/{hidden}"
        assert (await client.get(url, headers=headers)).status_code == 404

    # The grant covers the declared purpose, not row membership: a share link loads an
    # owner image of that purpose that no row names.
    off_row = await _owned(
        h, owner=OWNER, purpose="coffee_image", content=image_bytes(), mime="image/png"
    )
    token = _sign_share_token(
        h.store._config.signing_secret, granted.deliverable_id, int(time.time()) + 60
    )
    public_app = FastAPI()
    public_app.include_router(deliverable_routes.router)
    public_app.add_middleware(AuthenticationMiddleware)
    public_app.state.session_factory = h.factory
    public_app.state.artifact_store = h.store
    public_app.state.config = SimpleNamespace(deliverable_share_link_ttl_seconds=60)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=public_app), base_url="http://test"
    ) as anonymous:
        for ref, status in ((photo, 200), (off_row, 200), (foreign, 404)):
            media = "media_" + ref.removeprefix("art_")
            url = f"/api/v1/deliverables/share/{token}/media/{media}"
            assert (await anonymous.get(url)).status_code == status

    # A deleted image is no longer granted.
    async with h.factory() as db:
        record = await db.get(ArtifactRecordRow, photo)
        record.status = "deleted"
        await db.commit()
    url = f"/api/v1/deliverables/{granted.deliverable_id}/media/{key}"
    assert (await client.get(url, headers=headers)).status_code == 404
    data = (
        await client.get(f"/api/v1/deliverables/{granted.deliverable_id}/data", headers=headers)
    ).json()
    assert data["media_manifest"] == {}

    # A later revision without the declaration grants nothing, even for a live image
    # the earlier revision still serves.
    off_key = "media_" + off_row.removeprefix("art_")
    rows = json.dumps([{"photo": off_row}]).encode()
    off_source = await h.source(rows, "application/json", "off.json")
    earlier = await publish(
        h, body=_body(off_source.source.content_ref, {"image_purpose": "coffee_image"})
    )
    later = await publish(
        h, supersedes=earlier.deliverable_id, body=_body(off_source.source.content_ref, {})
    )
    earlier_url = f"/api/v1/deliverables/{earlier.deliverable_id}/media/{off_key}"
    assert (await client.get(earlier_url, headers=headers)).status_code == 200
    data = (
        await client.get(f"/api/v1/deliverables/{later.deliverable_id}/data", headers=headers)
    ).json()
    assert data["media_manifest"] == {}
    url = f"/api/v1/deliverables/{later.deliverable_id}/media/{off_key}"
    assert (await client.get(url, headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_artifact_publish_purpose_feeds_an_image_purpose_column(actions):  # noqa: F811
    h, _, client = actions
    session_id = uuid4().hex
    async with h.factory() as db:
        db.add(
            Session(
                session_id=session_id,
                agent_id=h.agent_id,
                user_email=OWNER,
                conversation_id=h.conversation_id,
            )
        )
        await db.commit()
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=ARTIFACT_PUBLISH_TOOL))
    router = ToolRouter(guardrails=_Guardrails(), artifact_store=h.store, session_factory=h.factory)
    agent = AgentDefinition(
        agent_id=h.agent_id,
        owner_email=OWNER,
        name="Feedback agent",
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
    )
    session = SessionModel(
        session_id=session_id,
        conversation_id=h.conversation_id,
        user_email=OWNER,
        agent_id=h.agent_id,
    )

    async def publish_image(**purpose: object) -> ToolResult:
        upload = {
            "filename": "coffee.png",
            "mime_type": "image/png",
            "content_b64": base64.b64encode(image_bytes()).decode("ascii"),
            "kind": "file",
        }
        return await router.execute(
            ToolCall(
                call_id=uuid4().hex,
                name="artifact_publish",
                arguments={"path": "/tmp/coffee.png", **purpose},
            ),
            session,
            agent,
            registry,
            _RemoteExecutor(ToolResult(output="published", attachments=[upload])),
        )

    async def stored_purpose(result: ToolResult) -> str:
        assert result.is_error is False, result.output
        assert result.attachments
        async with h.factory() as db:
            record = await db.get(ArtifactRecordRow, result.attachments[0]["artifact_id"])
        assert record is not None
        return record.purpose

    coffee = await publish_image(purpose="coffee_image")
    assert await stored_purpose(coffee) == "coffee_image"
    assert await stored_purpose(await publish_image()) == "artifact_publish"
    for rejected in ("chat_input", "action_input", "Coffee", "coffee-image", "", 3):
        result = await publish_image(purpose=rejected)
        assert result.is_error is True
        assert "purpose" in result.output
    async with h.factory() as db:
        purposes = set(
            (
                await db.scalars(
                    select(ArtifactRecordRow.purpose).where(
                        ArtifactRecordRow.filename == "coffee.png"
                    )
                )
            ).all()
        )
    assert purposes == {"coffee_image", "artifact_publish"}

    photo = coffee.attachments[0]["artifact_id"]
    source = await h.source(
        json.dumps([{"photo": photo}]).encode(), "application/json", "rows.json"
    )
    dashboard = await publish(
        h, body=_body(source.source.content_ref, {"image_purpose": "coffee_image"})
    )
    headers = {"x-test-user": OWNER}
    key = "media_" + photo.removeprefix("art_")
    data = (
        await client.get(f"/api/v1/deliverables/{dashboard.deliverable_id}/data", headers=headers)
    ).json()
    assert data["blocks"]["$.blocks[0]"]["fields"]["columns"][0]["images"] == [{"key": key}]
    shown = await client.get(
        f"/api/v1/deliverables/{dashboard.deliverable_id}/media/{key}", headers=headers
    )
    assert shown.status_code == 200
    assert shown.content == image_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column",
    [{"image_purpose": "action_input"}, {"image_purpose": "Coffee"}, {"image_purpose": 3}],
)
async def test_image_purpose_must_name_a_plain_purpose_on_an_image_column(actions, column):  # noqa: F811
    h, _, _ = actions
    source = await h.source(b"[]", "application/json", "rows.json")
    with pytest.raises(RichPayloadValidationError):
        await publish(h, body=_body(source.source.content_ref, column))
    body = _body(source.source.content_ref, {})
    body["blocks"][0]["columns"].append({"key": "name", "image_purpose": "coffee_image"})
    with pytest.raises(RichPayloadValidationError):
        await publish(h, body=body)
