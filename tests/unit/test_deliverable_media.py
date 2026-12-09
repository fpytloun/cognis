from __future__ import annotations

import json
import time
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from PIL import Image
from sqlalchemy import delete
from starlette.testclient import TestClient

from cognis.api.routes import deliverables as deliverable_routes
from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.core.deliverable_links import _sign_share_token, signed_deliverable_view_link
from cognis.core.deliverable_media import _image_dimensions, resolve_deliverable_media
from cognis.models.deliverable import (
    PULSE_DAILY_SKELETON,
    RichPayloadValidationError,
    normalize_rich_payload,
)
from cognis.store.models import Agent, ArtifactGrantRow, ManagedConversationLink
from cognis.store.queries import (
    create_artifact_record,
    create_conversation,
    create_deliverable,
    create_managed_conversation_link,
    delete_conversation,
    delete_sessions_for_conversation,
    get_artifact_record,
)
from cognis.tools.builtin.workflow import WRITE_DELIVERABLE_TOOL
from cognis.tools.introspection import validate_available_tool_call_with_context
from cognis.tools.native_validation import (
    NativeValidationContext,
    write_deliverable_validation_state_fingerprint,
)
from tests.unit.test_task_continuation_tools import _seed_managed_rich_deliverable

pytest_plugins = ("tests.unit.test_task_continuation_tools",)


def _png(width: int = 2, height: int = 3) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, height), color="white").save(output, format="PNG")
    return output.getvalue()


async def _artifact(
    factory,
    *,
    artifact_id: str,
    owner: str | None,
    conversation_id: str | None,
    content: bytes | None = None,
) -> None:
    content = content or _png()
    await factory.artifact_store.async_save(
        "attachments",
        artifact_id,
        f"{artifact_id}.png",
        content,
        "image/png",
        owner,
    )
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=artifact_id,
            namespace="attachments",
            object_id=artifact_id,
            filename=f"{artifact_id}.png",
            owner_email=owner,
            conversation_id=conversation_id,
            purpose="chat_input",
            kind="image",
            mime_type="image/png",
            size_bytes=len(content),
            status="temporary",
        )
        await session.commit()


def _token(url: str) -> str:
    return url.rstrip("/").split("/")[-1]


def _daily_brief_arguments() -> tuple[dict, dict[str, str]]:
    payload = deepcopy(PULSE_DAILY_SKELETON)
    payload["title"] = "Daily Brief"
    payload.get("metadata", {}).pop("presentation", None)
    source_urls = {source["id"]: source["url"] for source in payload["sources"]}
    evidence: dict[str, str] = {}
    article_number = 0
    for accordion in payload["blocks"][4]["blocks"]:
        for article in accordion["items"]:
            article_number += 1
            artifact_id = f"att_daily_article_{article_number}"
            source_url = source_urls[article["source_id"]]
            article["media"] = {
                "ref": artifact_id,
                "alt": f"Source image for {article['title']}",
                "source_url": source_url,
            }
            evidence[artifact_id] = source_url
    return (
        {
            "action": "rich:pulse",
            "payload": payload,
        },
        evidence,
    )


def _client(factory, monkeypatch: pytest.MonkeyPatch, *, email: str) -> TestClient:
    app = FastAPI()
    app.include_router(deliverable_routes.router)
    app.state.session_factory = factory
    app.state.artifact_store = factory.artifact_store
    app.state.config = SimpleNamespace(deliverable_share_link_ttl_seconds=60)
    monkeypatch.setattr(
        deliverable_routes,
        "require_current_user",
        lambda _request: SimpleNamespace(email=email),
    )
    return TestClient(app)


def test_generic_block_contract_accepts_visual_fields_and_rejects_embeds() -> None:
    payload, _ = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "action",
                    "variant": "compact",
                    "dek": "Decision context",
                    "summary": "Act now",
                    "href": "https://example.test",
                    "source_ids": ["source-1"],
                    "citations": "source-1",
                    "icon": "arrow-up-right",
                    "tone": "positive",
                    "media": {
                        "ref": "att_image",
                        "alt": "Chart",
                        "focal_point": {"x": 0.4, "y": 0.6},
                    },
                }
            ]
        }
    )
    assert payload["blocks"][0]["icon"] == "arrow-up-right"

    with pytest.raises(RichPayloadValidationError, match="unsafe_rich_embed"):
        normalize_rich_payload({"blocks": [{"type": "card", "html": "<img>"}]})
    with pytest.raises(RichPayloadValidationError, match="unsafe_rich_url"):
        normalize_rich_payload({"blocks": [{"type": "action", "href": "javascript:alert(1)"}]})


def test_tool_v2_descriptor_exposes_generic_media_contract() -> None:
    operation = next(
        item for item in WRITE_DELIVERABLE_TOOL.native_operations or [] if item.operation == "rich"
    )
    rich_schema = operation.input_schema["properties"]["payload"]
    media_schema = rich_schema["properties"]["blocks"]["items"]["properties"]["media"]
    assert {"ref", "artifact_id", "content_ref", "alt", "focal_point"} <= set(
        media_schema["properties"]
    )
    assert "rich_media_contract" in WRITE_DELIVERABLE_TOOL.descriptor_extensions


def test_image_decoder_bomb_degrades_to_invalid_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_bomb(_content: BytesIO):
        raise Image.DecompressionBombError("pixel limit")

    monkeypatch.setattr(Image, "open", raise_bomb)
    assert _image_dimensions(_png(), "image/png") is None


@pytest.mark.asyncio
async def test_page_media_manifest_resolves_authorized_bytes(task_continuation_db) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_page_photo",
        owner="owner@example.com",
        conversation_id="conv-controller",
    )
    async with task_continuation_db() as session:
        document = await create_deliverable(
            session,
            conversation_id="conv-controller",
            content="Two pages",
            format="rich",
            rich={
                "pages": [
                    {
                        "id": "notes",
                        "title": "Notes",
                        "blocks": [
                            {"type": "markdown", "content": "A content page."},
                        ],
                    },
                    {
                        "id": "photos",
                        "title": "Photos",
                        "blocks": [
                            {
                                "type": "figure",
                                "media": {"ref": "att_page_photo", "alt": "Page photo"},
                            }
                        ],
                    },
                ]
            },
            artifact_store=task_continuation_db.artifact_store,
        )
        photo = document.rich_payload["pages"][1]["blocks"][0]["media"]
        assert "ref" not in photo
        resolved = await resolve_deliverable_media(
            session,
            task_continuation_db.artifact_store,
            document,
            photo["key"],
        )
        assert resolved is not None
        assert resolved[0] == _png()
        assert resolved[1]["artifact_ref"] == "att_page_photo"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "conversation_id", "content", "reason"),
    [
        ("owner@example.com", "conv-controller", None, None),
        ("other@example.com", None, None, "rich_media_not_accessible"),
        ("owner@example.com", "conv-controller", b"not an image", "invalid_rich_media_dimensions"),
    ],
)
async def test_data_table_image_columns_use_authorized_media_manifest(
    task_continuation_db, owner, conversation_id, content, reason
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_table_label",
        owner=owner,
        conversation_id=conversation_id,
        content=content,
    )
    async with task_continuation_db() as session:

        async def publish():
            return await create_deliverable(
                session,
                conversation_id="conv-controller",
                content="Label photos",
                format="rich",
                rich={
                    "blocks": [
                        {
                            "type": "data_table",
                            "row_key": "id",
                            "columns": [
                                {
                                    "key": "photo_artifact",
                                    "format": "image",
                                    "images": [{"ref": "att_table_label", "alt": "Label photo"}],
                                }
                            ],
                            "rows": [
                                {"id": "photo", "photo_artifact": "att_table_label"},
                                {"id": "empty", "photo_artifact": None},
                            ],
                        }
                    ]
                },
                artifact_store=task_continuation_db.artifact_store,
            )

        if reason:
            with pytest.raises(RichPayloadValidationError) as error:
                await publish()
            assert error.value.reason == reason
        else:
            document = await publish()
            image = document.rich_payload["blocks"][0]["columns"][0]["images"][0]
            assert "ref" not in image
            assert image["alt"] == "Label photo"
            resolved = await resolve_deliverable_media(
                session, task_continuation_db.artifact_store, document, image["key"]
            )
            assert resolved is not None
            assert resolved[0] == _png()
            assert resolved[1]["artifact_ref"] == "att_table_label"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "conversation_id", "reason"),
    [
        ("owner@example.com", "conv-controller", None),
        ("other@example.com", None, "rich_media_not_accessible"),
    ],
)
async def test_product_comparison_media_uses_authorized_media_manifest(
    task_continuation_db, owner, conversation_id, reason
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_product_photo",
        owner=owner,
        conversation_id=conversation_id,
        content=_png(4, 3),
    )
    async with task_continuation_db() as session:

        async def publish():
            return await create_deliverable(
                session,
                conversation_id="conv-controller",
                content="Beds",
                format="rich",
                rich={
                    "blocks": [
                        {
                            "type": "product_comparison",
                            "products": [
                                {
                                    "id": "lucky",
                                    "title": "Benlemi LUCKY",
                                    "media": [{"ref": "att_product_photo", "alt": "House bed"}],
                                }
                            ],
                        }
                    ]
                },
                artifact_store=task_continuation_db.artifact_store,
            )

        if reason:
            with pytest.raises(RichPayloadValidationError) as error:
                await publish()
            assert error.value.reason == reason
            assert error.value.path == "$.blocks[0].products[0].media[0].ref"
            return
        document = await publish()
        image = document.rich_payload["blocks"][0]["products"][0]["media"][0]
        assert set(image) == {"key", "alt"}
        manifest = document.rich_payload["media_manifest"][image["key"]]
        assert (manifest["width"], manifest["height"]) == (4, 3)
        resolved = await resolve_deliverable_media(
            session, task_continuation_db.artifact_store, document, image["key"]
        )
        assert resolved is not None
        assert resolved[0] == _png(4, 3)


@pytest.mark.asyncio
async def test_media_authorization_denies_cross_tenant_before_loading_bytes(
    task_continuation_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_foreign_media",
        owner="other@example.com",
        conversation_id=None,
    )
    loads = 0
    original_load = task_continuation_db.artifact_store.async_load

    async def counted_load(*args, **kwargs):
        nonlocal loads
        loads += 1
        return await original_load(*args, **kwargs)

    monkeypatch.setattr(task_continuation_db.artifact_store, "async_load", counted_load)
    async with task_continuation_db() as session:
        with pytest.raises(RichPayloadValidationError) as exc_info:
            await create_deliverable(
                session,
                conversation_id="conv-controller",
                content="Fallback",
                format="rich",
                rich={
                    "blocks": [{"type": "card", "media": {"ref": "att_foreign_media", "alt": "No"}}]
                },
                artifact_store=task_continuation_db.artifact_store,
            )
    assert exc_info.value.reason == "rich_media_not_accessible"
    assert loads == 0


@pytest.mark.asyncio
async def test_daily_brief_preflight_and_execution_share_provenance_and_media_validation(
    task_continuation_db,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    arguments, evidence = _daily_brief_arguments()
    for artifact_id in evidence:
        await _artifact(
            task_continuation_db,
            artifact_id=artifact_id,
            owner="owner@example.com",
            conversation_id="conv-controller",
        )

    context_kwargs = {
        "actor_email": "owner@example.com",
        "current_agent_id": "agent-owner",
        "session_factory": task_continuation_db,
        "artifact_store": task_continuation_db.artifact_store,
        "conversation_id": "conv-controller",
        "conversation_agent_id": "agent-owner",
        "task_description": "Produce daily_brief_v13.",
        "executed_tool_names": ("artifact_read",) * len(evidence),
    }
    missing_context = NativeValidationContext(**context_kwargs)
    preflight_missing = await validate_available_tool_call_with_context(
        [WRITE_DELIVERABLE_TOOL],
        "write_deliverable",
        arguments,
        missing_context,
    )
    execution_missing = await validate_available_tool_call_with_context(
        [WRITE_DELIVERABLE_TOOL],
        "write_deliverable",
        arguments,
        NativeValidationContext(
            **context_kwargs,
            write_deliverable_validation_phase="execution",
        ),
    )

    assert preflight_missing["valid"] is False
    assert preflight_missing["errors"] == execution_missing["errors"]
    assert any(
        error["code"] == "invalid_daily_brief"
        and "distinct artifact_read result" in error["message"]
        for error in preflight_missing["errors"]
    ), preflight_missing["errors"]

    valid_context = NativeValidationContext(
        **context_kwargs,
        materialized_artifact_evidence=tuple(sorted(evidence.items())),
    )
    assert (
        await validate_available_tool_call_with_context(
            [WRITE_DELIVERABLE_TOOL],
            "write_deliverable",
            arguments,
            valid_context,
        )
    )["valid"] is True
    assert (
        await validate_available_tool_call_with_context(
            [WRITE_DELIVERABLE_TOOL],
            "write_deliverable",
            arguments,
            NativeValidationContext(
                **context_kwargs,
                materialized_artifact_evidence=tuple(sorted(evidence.items())),
                write_deliverable_validation_phase="execution",
            ),
        )
    )["valid"] is True

    async with task_continuation_db() as session:
        for artifact_id in evidence:
            artifact = await get_artifact_record(session, artifact_id)
            assert artifact.status == "temporary"


def test_write_validation_state_fingerprint_detects_evidence_and_skill_changes() -> None:
    original = NativeValidationContext(
        task_description="Produce daily_brief_v13.",
        materialized_artifact_evidence=(("att_source", "https://example.test/article"),),
        loaded_skill_snapshots=(
            (
                "skill_daily",
                (
                    ("skill_id", "skill_daily"),
                    ("name", "daily-brief"),
                    ("version_id", "sv_13"),
                    ("version_number", 13),
                    ("content_hash", "hash-13"),
                    ("contract_version", 13),
                ),
            ),
        ),
    )
    changed_evidence = NativeValidationContext(
        task_description=original.task_description,
        materialized_artifact_evidence=(("att_source", "https://example.test/different"),),
        loaded_skill_snapshots=original.loaded_skill_snapshots,
    )

    assert write_deliverable_validation_state_fingerprint(
        original, schema_hash="schema"
    ) != write_deliverable_validation_state_fingerprint(changed_evidence, schema_hash="schema")


@pytest.mark.asyncio
async def test_managed_descendant_media_allowed_and_sibling_denied(
    task_continuation_db,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_descendant_media",
        owner="owner@example.com",
        conversation_id="conv-grandchild",
    )
    async with task_continuation_db() as session:
        session.add(
            Agent(agent_id="agent-sibling-media", owner_email="owner@example.com", name="Sibling")
        )
        await session.flush()
        await create_conversation(
            session,
            "owner@example.com",
            "agent-sibling-media",
            "agent_work",
            conversation_id="conv-sibling-media",
        )
        await create_managed_conversation_link(
            session,
            user_email="owner@example.com",
            controller_agent_id="agent-owner",
            controller_conversation_id="conv-controller",
            controller_session_id="sess-controller",
            target_agent_id="agent-sibling-media",
            target_conversation_id="conv-sibling-media",
            target_session_id="sess-sibling-media",
            title="Sibling",
        )
        await session.commit()

    async with task_continuation_db() as session:
        allowed = await create_deliverable(
            session,
            deliverable_id="dlv_media_allowed",
            conversation_id="conv-controller",
            content="Fallback",
            format="rich",
            rich={
                "blocks": [
                    {
                        "type": "card",
                        "media": {
                            "ref": "att_descendant_media",
                            "alt": "Descendant image",
                            "credit": "Owner",
                            "source_url": "https://example.test/source",
                        },
                    }
                ]
            },
            artifact_store=task_continuation_db.artifact_store,
        )
        await session.commit()
        local_ref = allowed.rich_payload["blocks"][0]["media"]
        manifest = allowed.rich_payload["media_manifest"]
        item = manifest[local_ref["key"]]
        artifact = await get_artifact_record(session, "att_descendant_media")
        assert artifact.status == "attached"
        assert artifact.expires_at is None

    assert local_ref == {
        "key": next(iter(manifest)),
        "alt": "Descendant image",
        "credit": "Owner",
        "source_url": "https://example.test/source",
    }
    assert item == {
        "artifact_ref": "att_descendant_media",
        "mime_type": "image/png",
        "filename": "att_descendant_media.png",
        "size_bytes": len(_png()),
        "width": 2,
        "height": 3,
        "sha256": item["sha256"],
        "provenance": {
            "credit": "Owner",
            "source_url": "https://example.test/source",
        },
    }
    assert "signed" not in json.dumps(allowed.rich_payload).lower()
    assert "http://testserver/api/" not in json.dumps(allowed.rich_payload)

    await _artifact(
        task_continuation_db,
        artifact_id="att_sibling_media",
        owner="owner@example.com",
        conversation_id="conv-sibling-media",
    )
    async with task_continuation_db() as session:
        with pytest.raises(RichPayloadValidationError) as exc_info:
            await create_deliverable(
                session,
                conversation_id="conv-child",
                content="Fallback",
                format="rich",
                rich={"blocks": [{"type": "card", "media": {"ref": "att_sibling_media"}}]},
                artifact_store=task_continuation_db.artifact_store,
            )
    assert exc_info.value.reason == "rich_media_not_accessible"


@pytest.mark.asyncio
async def test_private_media_forwards_accessor_conversation_to_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = SimpleNamespace()
    row = SimpleNamespace(deliverable_id="dlv_managed_media")
    captured: dict[str, object] = {}

    async def authorized(
        received_request,
        deliverable_id: str,
        *,
        accessor_conversation_id: str | None = None,
        allow_unscoped_ref: bool = True,
    ):
        captured.update(
            request=received_request,
            deliverable_id=deliverable_id,
            accessor_conversation_id=accessor_conversation_id,
            allow_unscoped_ref=allow_unscoped_ref,
        )
        return row

    async def media_response(
        received_request,
        received_row,
        media_key: str,
        *,
        cache_control: str,
        width: str | None,
    ):
        captured.update(
            media_request=received_request,
            row=received_row,
            media_key=media_key,
            cache_control=cache_control,
            width=width,
        )
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(deliverable_routes, "_authorized_deliverable", authorized)
    monkeypatch.setattr(deliverable_routes, "_media_response", media_response)

    response = await deliverable_routes.deliverable_media(
        request,
        "dlv_managed_media",
        "media_0123456789abcdef01234567",
        accessor_conversation_id="conv-controller",
    )

    assert response.status_code == 200
    assert captured == {
        "request": request,
        "deliverable_id": "dlv_managed_media",
        "accessor_conversation_id": "conv-controller",
        "allow_unscoped_ref": True,
        "media_request": request,
        "row": row,
        "media_key": "media_0123456789abcdef01234567",
        "cache_control": "private, max-age=60",
        "width": None,
    }


@pytest.mark.asyncio
async def test_cross_conversation_media_preserves_provenance_and_survives_child_purge(
    task_continuation_db,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_child_media_rehomed",
        owner="owner@example.com",
        conversation_id="conv-grandchild",
    )

    async with task_continuation_db() as session:
        deliverable = await create_deliverable(
            session,
            deliverable_id="dlv_child_media_rehomed",
            conversation_id="conv-controller",
            content="Fallback",
            format="rich",
            rich={
                "blocks": [
                    {
                        "type": "card",
                        "media": {"ref": "att_child_media_rehomed", "alt": "Child image"},
                    }
                ]
            },
            artifact_store=task_continuation_db.artifact_store,
        )
        media_key = deliverable.rich_payload["blocks"][0]["media"]["key"]
        artifact = await get_artifact_record(session, "att_child_media_rehomed")
        assert artifact is not None
        assert artifact.conversation_id == "conv-grandchild"
        assert artifact.status == "attached"
        await session.execute(
            delete(ManagedConversationLink).where(
                ManagedConversationLink.target_conversation_id == "conv-grandchild"
            )
        )
        await delete_sessions_for_conversation(session, "conv-grandchild")
        await delete_conversation(session, "conv-grandchild")
        await session.commit()

    maintenance = ArtifactMaintenanceService(
        session_factory=task_continuation_db,
        artifact_store=task_continuation_db.artifact_store,
    )
    await maintenance.run_once()

    async with task_continuation_db() as session:
        artifact = await get_artifact_record(session, "att_child_media_rehomed")
        assert artifact is not None
        resolved = await resolve_deliverable_media(
            session,
            task_continuation_db.artifact_store,
            deliverable,
            media_key,
        )
    assert resolved is not None
    assert resolved[0] == _png()


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, True])
async def test_unscoped_media_requires_explicit_owner_and_agent_grant(
    task_continuation_db,
    authorized,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_owner_global_media",
        owner="owner@example.com" if authorized else None,
        conversation_id=None,
    )

    async with task_continuation_db() as session:
        if not authorized:
            with pytest.raises(RichPayloadValidationError, match="rich_media_not_accessible"):
                await create_deliverable(
                    session,
                    deliverable_id="dlv_owner_global_media",
                    conversation_id="conv-controller",
                    content="Fallback",
                    format="rich",
                    rich={
                        "blocks": [{"type": "figure", "media": {"ref": "att_owner_global_media"}}]
                    },
                    artifact_store=task_continuation_db.artifact_store,
                )
            return
        session.add(
            ArtifactGrantRow(
                owner_email="owner@example.com",
                content_ref="att_owner_global_media",
                agent_id="agent-owner",
            )
        )
        await session.flush()
        await create_deliverable(
            session,
            deliverable_id="dlv_owner_global_media",
            conversation_id="conv-controller",
            content="Fallback",
            format="rich",
            rich={"blocks": [{"type": "figure", "media": {"ref": "att_owner_global_media"}}]},
            artifact_store=task_continuation_db.artifact_store,
        )
        artifact = await get_artifact_record(session, "att_owner_global_media")
        assert artifact is not None
        assert artifact.conversation_id == "conv-controller"
        assert artifact.status == "attached"
        assert artifact.expires_at is None


@pytest.mark.asyncio
async def test_private_media_enforces_managed_descendant_accessor_scope(
    task_continuation_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_managed_route_media",
        owner="owner@example.com",
        conversation_id="conv-grandchild",
    )
    async with task_continuation_db() as session:
        session.add(
            Agent(agent_id="agent-route-sibling", owner_email="owner@example.com", name="Sibling")
        )
        await session.flush()
        await create_conversation(
            session,
            "owner@example.com",
            "agent-route-sibling",
            "agent_work",
            conversation_id="conv-route-sibling",
        )
        row = await create_deliverable(
            session,
            deliverable_id="dlv_managed_route_media",
            conversation_id="conv-grandchild",
            content="Fallback",
            format="rich",
            rich={
                "blocks": [
                    {
                        "type": "card",
                        "media": {"ref": "att_managed_route_media", "alt": "Managed image"},
                    }
                ]
            },
            artifact_store=task_continuation_db.artifact_store,
        )
        media_key = row.rich_payload["blocks"][0]["media"]["key"]
        await session.commit()

    media_url = f"/api/v1/deliverables/dlv_managed_route_media/media/{media_key}"
    with _client(task_continuation_db, monkeypatch, email="owner@example.com") as client:
        allowed = client.get(
            media_url,
            params={"accessor_conversation_id": "conv-controller"},
        )
        unscoped = client.get(media_url)
        sibling = client.get(
            media_url,
            params={"accessor_conversation_id": "conv-route-sibling"},
        )
    with _client(task_continuation_db, monkeypatch, email="other@example.com") as client:
        other_user = client.get(
            media_url,
            params={"accessor_conversation_id": "conv-controller"},
        )

    assert allowed.status_code == 200
    assert allowed.content == _png()
    assert unscoped.status_code == 404
    assert sibling.status_code == 404
    assert other_user.status_code == 404


@pytest.mark.asyncio
async def test_followed_definition_follows_managed_descendant_accessor_scope(
    task_continuation_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    async with task_continuation_db() as session:
        session.add(
            Agent(agent_id="agent-live-sibling", owner_email="owner@example.com", name="Sibling")
        )
        await session.flush()
        await create_conversation(
            session,
            "owner@example.com",
            "agent-live-sibling",
            "agent_work",
            conversation_id="conv-live-sibling",
        )
        await create_deliverable(
            session,
            deliverable_id="dlv_managed_live_read",
            conversation_id="conv-grandchild",
            content="Fallback",
            format="rich",
            rich={"blocks": [{"type": "markdown", "content": "Managed"}]},
            artifact_store=task_continuation_db.artifact_store,
        )
        await create_deliverable(
            session,
            deliverable_id="dlv_managed_live_head",
            conversation_id="conv-grandchild",
            content="Fallback",
            format="rich",
            rich={"blocks": [{"type": "markdown", "content": "Managed head"}]},
            supersedes_deliverable_id="dlv_managed_live_read",
            artifact_store=task_continuation_db.artifact_store,
        )
        await session.commit()

    # The viewer of the first revision follows the lineage to its head.
    url = "/api/v1/deliverables/dlv_managed_live_read/definition"
    with _client(task_continuation_db, monkeypatch, email="owner@example.com") as client:
        allowed = client.get(url, params={"accessor_conversation_id": "conv-controller"})
        authoring = client.get(url, params={"accessor_conversation_id": "conv-grandchild"})
        unscoped = client.get(url)
        sibling = client.get(url, params={"accessor_conversation_id": "conv-live-sibling"})
    with _client(task_continuation_db, monkeypatch, email="other@example.com") as client:
        other_user = client.get(url, params={"accessor_conversation_id": "conv-controller"})

    assert allowed.status_code == 200
    assert allowed.json()["deliverable_id"] == "dlv_managed_live_head"
    assert authoring.status_code == 200
    assert authoring.json()["deliverable_id"] == "dlv_managed_live_head"
    assert unscoped.status_code == 404
    assert sibling.status_code == 404
    assert other_user.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime_type", "content", "reason"),
    [
        ("image/svg+xml", b"<svg/>", "unsupported_rich_media_type"),
        ("image/png", b"\x89PNG\r\n\x1a\nbroken", "invalid_rich_media_dimensions"),
    ],
)
async def test_media_rejects_unsafe_mime_and_missing_dimensions(
    task_continuation_db,
    mime_type: str,
    content: bytes,
    reason: str,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    artifact_id = f"att_invalid_{reason}"
    await task_continuation_db.artifact_store.async_save(
        "attachments",
        artifact_id,
        "invalid.bin",
        content,
        mime_type,
        "owner@example.com",
    )
    async with task_continuation_db() as session:
        await create_artifact_record(
            session,
            artifact_id=artifact_id,
            namespace="attachments",
            object_id=artifact_id,
            filename="invalid.bin",
            owner_email="owner@example.com",
            conversation_id="conv-controller",
            purpose="chat_input",
            kind="image",
            mime_type=mime_type,
            size_bytes=len(content),
            status="attached",
        )
        await session.commit()
    async with task_continuation_db() as session:
        with pytest.raises(RichPayloadValidationError) as exc_info:
            await create_deliverable(
                session,
                conversation_id="conv-controller",
                content="Fallback",
                format="rich",
                rich={"blocks": [{"type": "figure", "media": {"ref": artifact_id}}]},
                artifact_store=task_continuation_db.artifact_store,
            )
    assert exc_info.value.reason == reason


@pytest.mark.asyncio
async def test_private_and_public_media_proxy_security(
    task_continuation_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_proxy_media",
        owner="owner@example.com",
        conversation_id="conv-controller",
        content=_png(800, 600),
    )
    async with task_continuation_db() as session:
        row = await create_deliverable(
            session,
            deliverable_id="dlv_media_proxy",
            conversation_id="conv-controller",
            content="Fallback",
            format="rich",
            rich={
                "blocks": [{"type": "figure", "media": {"ref": "att_proxy_media", "alt": "Proxy"}}]
            },
            artifact_store=task_continuation_db.artifact_store,
        )
        await session.commit()
        media_key = row.rich_payload["blocks"][0]["media"]["key"]

    share = signed_deliverable_view_link(
        task_continuation_db.artifact_store,
        "dlv_media_proxy",
        base_url="http://testserver",
        ttl_seconds=60,
    )
    token = _token(share.url)
    with _client(task_continuation_db, monkeypatch, email="owner@example.com") as client:
        private = client.get(f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}")
        sized = client.get(f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}?w=320")
        unlisted_width = client.get(f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}?w=333")
        malformed_width = client.get(
            f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}?w=wide"
        )
        wider_than_source = client.get(
            f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}?w=1280"
        )
        missing = client.get(
            "/api/v1/deliverables/dlv_media_proxy/media/media_000000000000000000000000"
        )
        traversal = client.get(
            f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}%2F..%2Fcontent.md"
        )
        public = client.get(f"/api/v1/deliverables/share/{token}/media/{media_key}")
        public_sized = client.get(f"/api/v1/deliverables/share/{token}/media/{media_key}?w=160")
        tamper_index = len(token) // 2
        replacement = "A" if token[tamper_index] != "A" else "B"
        tampered_token = f"{token[:tamper_index]}{replacement}{token[tamper_index + 1 :]}"
        tampered = client.get(f"/api/v1/deliverables/share/{tampered_token}/media/{media_key}")
        expired_token = _sign_share_token("test-secret", "dlv_media_proxy", int(time.time()) - 1)
        expired = client.get(f"/api/v1/deliverables/share/{expired_token}/media/{media_key}")
        public_traversal = client.get(
            f"/api/v1/deliverables/share/{token}/media/{media_key}%2F..%2Fcontent.md"
        )

    assert private.status_code == 200
    assert private.content == _png(800, 600)
    assert private.headers["x-content-type-options"] == "nosniff"
    assert private.headers["cache-control"] == "private, max-age=60"
    assert sized.headers["content-type"] == "image/webp"
    assert Image.open(BytesIO(sized.content)).size == (320, 240)
    assert unlisted_width.status_code == 400
    assert malformed_width.status_code == 400
    assert wider_than_source.content == _png(800, 600)
    assert Image.open(BytesIO(public_sized.content)).size == (160, 120)
    assert missing.status_code == 404
    assert traversal.status_code == 404
    assert public.status_code == 200
    assert public.headers["cache-control"].startswith("public, max-age=")
    assert int(public.headers["cache-control"].rsplit("=", 1)[1]) <= 60
    assert tampered.status_code == 404
    assert expired.status_code == 404
    assert public_traversal.status_code == 404

    with _client(task_continuation_db, monkeypatch, email="other@example.com") as client:
        denied = client.get(f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}")
    assert denied.status_code == 404

    async with task_continuation_db() as session:
        artifact = await get_artifact_record(session, "att_proxy_media")
        artifact.status = "deleted"
        await session.commit()
    with _client(task_continuation_db, monkeypatch, email="owner@example.com") as client:
        deleted = client.get(f"/api/v1/deliverables/dlv_media_proxy/media/{media_key}")
    assert deleted.status_code == 404


@pytest.mark.asyncio
async def test_artifact_editorial_card_renders_private_public_and_pdf(
    task_continuation_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_managed_rich_deliverable(task_continuation_db)
    await _artifact(
        task_continuation_db,
        artifact_id="att_editorial_media",
        owner="owner@example.com",
        conversation_id="conv-controller",
    )
    async with task_continuation_db() as session:
        row = await create_deliverable(
            session,
            deliverable_id="dlv_editorial_media",
            conversation_id="conv-controller",
            title="Editorial media integration",
            content="Accessible editorial fallback.",
            format="rich",
            rich={
                "blocks": [
                    {
                        "type": "card",
                        "variant": "editorial",
                        "title": "Artifact-backed lead",
                        "dek": "Rendered consistently across every publication surface.",
                        "content": "Evidence-backed editorial summary.",
                        "citations": ["source-editorial"],
                        "media": {
                            "ref": "att_editorial_media",
                            "alt": "Editorial integration image",
                            "credit": "Cognis integration fixture",
                            "source_url": "https://source.example.org/editorial",
                        },
                    },
                    {
                        "type": "chart",
                        "title": "Meaningful trend",
                        "description": "Three observations establish direction.",
                        "spec_version": "cognis.chart.v1",
                        "chart_type": "line",
                        "series": [
                            {
                                "id": "trend",
                                "label": "Trend",
                                "points": [
                                    {"x": "T-2", "y": 12},
                                    {"x": "T-1", "y": 17},
                                    {"x": "Now", "y": 23},
                                ],
                            }
                        ],
                        "x_axis": {"type": "category"},
                        "y_axis": {"type": "linear"},
                        "source": "Editorial source",
                        "source_url": "https://source.example.org/editorial",
                        "observed_at": "2026-07-14T08:00:00+02:00",
                    },
                    {"type": "source_list", "title": "Sources", "numbered": True},
                ],
                "sources": [
                    {
                        "id": "source-editorial",
                        "title": "Editorial source",
                        "url": "https://source.example.org/editorial",
                    }
                ],
                "metadata": {"toc": True},
            },
            artifact_store=task_continuation_db.artifact_store,
        )
        await session.commit()
        media_key = row.rich_payload["blocks"][0]["media"]["key"]
        persisted = json.dumps(row.rich_payload, sort_keys=True)

    assert "att_editorial_media" in persisted
    assert "signed" not in persisted
    assert "token=" not in persisted

    share = signed_deliverable_view_link(
        task_continuation_db.artifact_store,
        "dlv_editorial_media",
        base_url="http://testserver",
        ttl_seconds=60,
    )
    token = _token(share.url)
    with _client(task_continuation_db, monkeypatch, email="owner@example.com") as client:
        private_html = client.get("/api/v1/deliverables/dlv_editorial_media/view")
        public_html = client.get(f"/api/v1/deliverables/share/{token}/view")
        private_media = client.get(f"/api/v1/deliverables/dlv_editorial_media/media/{media_key}")
        public_media = client.get(f"/api/v1/deliverables/share/{token}/media/{media_key}")
        pdf = client.get("/api/v1/deliverables/dlv_editorial_media/download.pdf")

    assert private_html.status_code == 200
    assert f"/api/v1/deliverables/dlv_editorial_media/media/{media_key}" in private_html.text
    assert "card-variant-editorial" in private_html.text
    assert 'class="chart-svg' in private_html.text
    assert "chart-line" in private_html.text
    assert 'href="https://source.example.org/editorial"' in private_html.text
    assert public_html.status_code == 200
    assert f"/api/v1/deliverables/share/{token}/media/{media_key}" in public_html.text
    assert private_media.content == public_media.content == _png()
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")


@pytest.mark.asyncio
async def test_custom_source_of_unpublished_managed_output_stays_with_its_owner(
    task_continuation_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.core.artifact_revisions import ContentActor, write_artifact_document
    from cognis.store.project_queries import upsert_project_agent
    from cognis.store.queries import create_project, create_project_grant

    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    async with factory() as session:
        project = await create_project(session, owner_email="owner@example.com", name="Family")
        await upsert_project_agent(
            session,
            project_id=project.project_id,
            agent_id="agent-grandchild",
            added_by="owner@example.com",
            shared_with_members=True,
        )
        await create_project_grant(
            session,
            project_id=project.project_id,
            granted_by="owner@example.com",
            grantee_user_email="other@example.com",
            permission="member",
        )
        await create_conversation(
            session,
            "other@example.com",
            "agent-grandchild",
            "agent_direct",
            conversation_id="conv-reader",
        )
        await session.commit()
    source, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=ContentActor("owner@example.com", "agent-grandchild", "conv-grandchild", None),
        content=b"<p>Tree</p>",
        filename="tree.html",
        mime_type="text/html",
        kind="file",
        purpose="artifact_write",
    )
    async with factory() as session:
        await create_deliverable(
            session,
            deliverable_id="dlv_managed_custom",
            conversation_id="conv-grandchild",
            content="Fallback",
            format="rich",
            rich={
                "blocks": [
                    {"type": "custom", "title": "Tree", "source_artifact": source.artifact_id}
                ]
            },
            artifact_store=factory.artifact_store,
            project_id=project.project_id,
        )
        await session.commit()

    url = f"/api/v1/deliverables/dlv_managed_custom/custom-sources/{source.artifact_id}"
    with _client(factory, monkeypatch, email="owner@example.com") as client:
        owner = client.get(url, params={"accessor_conversation_id": "conv-controller"})
    with _client(factory, monkeypatch, email="other@example.com") as client:
        reader_document = client.get(
            "/api/v1/deliverables/dlv_managed_custom/definition",
            params={"accessor_conversation_id": "conv-reader"},
        )
        reader = client.get(url, params={"accessor_conversation_id": "conv-reader"})

    assert owner.status_code == 200
    assert owner.json()["source"] == "<p>Tree</p>"
    # The reader's own project conversation reaches the document, never its source bytes.
    assert reader_document.status_code == 200
    assert reader.status_code == 404
