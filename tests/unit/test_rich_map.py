"""Map payload and evaluated point contract."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import deliverables
from cognis.channels.rich_markdown import render_rich_markdown
from cognis.core.deliverable_links import _sign_share_token
from cognis.core.deliverable_media import resolve_table_images
from cognis.core.rich_data import evaluated_payload
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.models.rich_data import BlockData, DeliverableDataResponse
from cognis.models.rich_map import validate_rows
from cognis.rendering.deliverables import render_standalone_html
from tests.unit.test_feedback_runtime import OTHER, OWNER, harness  # noqa: F401
from tests.unit.test_rich_action_files import image_bytes
from tests.unit.test_rich_actions_runtime import actions, publish  # noqa: F401
from tests.unit.test_rich_purpose_table_images import _owned


def place(field: str, inputs: dict) -> tuple[dict, dict]:
    """An add or move block mapping lat/lon (and, for move, the point id) to `inputs`."""
    mapping = {"lat": "lat", "lon": "lon"}
    if field == "move_action":
        mapping["id"] = "id"
        inputs = {**inputs, "id": {"type": "text", "max_length": 256}}
    document = payload({field: {"run": "place", "inputs": mapping}})
    document["actions"] = {"place": {"label": "Place", "chat": "Place", "inputs": inputs}}
    return document, mapping


def payload(block: dict) -> dict:
    return {
        "type": "report",
        "title": "Places",
        "data_sources": {"places": {"artifact": "art_" + "0" * 32}},
        "params": {"person": {"type": "text", "max_length": 32}},
        "blocks": [{"type": "map", "points": {"query": "select * from places"}, **block}],
    }


def test_map_normalizes_defaults_and_links() -> None:
    result, _ = normalize_rich_payload(payload({"link": {"param": "person", "value": "person_id"}}))
    assert result["blocks"][0] == {
        "type": "map",
        "points": {"query": "select * from places"},
        "link": {"param": "person", "value": "person_id"},
    }


@pytest.mark.parametrize(
    "block",
    [
        {"link": {"param": "absent", "value": "person_id"}},
        {"add_action": {"run": "add", "inputs": {"x": "name"}}},
        {"add_action": {"run": "add", "inputs": {"x": "lat"}}},
        {"move_action": {"run": "move", "inputs": {"x": "lat"}}},
        {"move_action": {"run": "move", "inputs": {"x": "lat", "y": "lon"}}},
        {"height": 480, "fill": True},
        {"kinds": {"x": {"label": "X", "color": "invisible"}}},
        {"kinds": {"x": {"label": "X", "icon": "rocket"}}},
        {"point_actions": [{"run": "missing"}]},
    ],
)
def test_invalid_map_definitions_fail(block: dict) -> None:
    with pytest.raises(RichPayloadValidationError):
        normalize_rich_payload(payload(block))


@pytest.mark.parametrize(
    "rows",
    [
        [{"id": 1, "lat": 1, "lon": 2}, {"id": 1, "lat": 3, "lon": 4}],
        # A move form carries the id as text, so these would name the same point.
        [{"id": 1, "lat": 1, "lon": 2}, {"id": "1", "lat": 3, "lon": 4}],
        [{"id": 1, "lat": 91, "lon": 2}],
        [{"id": 1, "lat": None, "lon": 2}],
        [{"id": i, "lat": None, "lon": None} for i in range(10_001)],
    ],
)
def test_invalid_points_fail(rows: list[dict]) -> None:
    with pytest.raises(ValueError):
        validate_rows("map", {"points": rows})


def test_unlocated_point_is_retained() -> None:
    rows = [{"id": "p", "lat": None, "lon": None, "label": "Unknown"}]
    validate_rows("map", {"points": rows})
    assert rows == [{"id": "p", "lat": None, "lon": None, "label": "Unknown"}]


@pytest.mark.parametrize("value", [2**53, -(2**53)])
def test_unsafe_integer_ids_require_text(value: int) -> None:
    with pytest.raises(ValueError, match=r"CAST\(id AS VARCHAR\)"):
        validate_rows("map", {"points": [{"id": value, "lat": 0, "lon": 0}]})
    validate_rows(
        "map",
        {"points": [{"id": 2**53 - 1, "lat": 0, "lon": 0}, {"id": str(value), "lat": 0, "lon": 0}]},
    )


def test_map_actions_validate_prefill_types() -> None:
    document = payload({"add_action": {"run": "add", "inputs": {"photo": "lat", "lon": "lon"}}})
    document["actions"] = {
        "add": {
            "label": "Add",
            "chat": "Add a point",
            "inputs": {
                "photo": {"type": "file"},
                "lon": {"type": "number", "min": -180, "max": 180},
            },
        }
    }
    with pytest.raises(RichPayloadValidationError):
        normalize_rich_payload(document)


@pytest.mark.parametrize("field", ["add_action", "move_action"])
@pytest.mark.parametrize(
    "coordinate",
    [{"type": "boolean"}, {"type": "enum", "options": [1, 2]}, {"type": "text", "max_length": 32}],
)
def test_coordinate_inputs_must_be_numbers(field: str, coordinate: dict) -> None:
    document, mapping = place(
        field, {"lat": coordinate, "lon": {"type": "number", "min": -180, "max": 180}}
    )
    with pytest.raises(RichPayloadValidationError, match=f"map {field} input 'lat'"):
        normalize_rich_payload(document)
    document["actions"]["place"]["inputs"]["lat"] = {"type": "number", "min": -90, "max": 90}
    normalized, _ = normalize_rich_payload(document)
    assert normalized["blocks"][0][field]["inputs"] == mapping


@pytest.mark.parametrize(
    "definition",
    [
        {"type": "boolean"},
        {"type": "number", "min": 0, "max": 10},
        {"type": "enum", "options": [1]},
    ],
)
def test_move_id_input_must_be_text(definition: dict) -> None:
    document, _ = place(
        "move_action",
        {
            "lat": {"type": "number", "min": -90, "max": 90},
            "lon": {"type": "number", "min": -180, "max": 180},
        },
    )
    document["actions"]["place"]["inputs"]["id"] = definition
    with pytest.raises(RichPayloadValidationError, match="input 'id'.*must be text for id"):
        normalize_rich_payload(document)


@pytest.mark.parametrize("field", ["add_action", "move_action"])
@pytest.mark.parametrize(
    ("name", "definition"),
    [
        ("lat", {"type": "number", "min": -90, "max": 90, "integer": True}),
        ("lat", {"type": "number", "min": 1, "max": 5, "default": 3, "display": "stars"}),
        ("lat", {"type": "number", "min": -89, "max": 90}),
        ("lat", {"type": "number", "min": -90, "max": 89}),
        ("lon", {"type": "number", "min": -179, "max": 180}),
        ("lon", {"type": "number", "min": -180, "max": 179}),
    ],
)
def test_coordinate_inputs_require_decimal_full_range(
    field: str, name: str, definition: dict
) -> None:
    inputs = {
        "lat": {"type": "number", "min": -90, "max": 90},
        "lon": {"type": "number", "min": -180, "max": 180},
    }
    inputs[name] = definition
    document, _ = place(field, inputs)
    with pytest.raises(RichPayloadValidationError, match=f"map {field} input '{name}'.*decimal"):
        normalize_rich_payload(document)


@pytest.mark.asyncio
async def test_anonymous_share_evaluates_map_points(actions):  # noqa: F811
    h, _, _ = actions
    rows = [{"id": "p1", "lat": 50.5, "lon": 14.5}]
    source = await h.source(json.dumps(rows).encode(), "application/json", "places.json")
    document = payload({})
    document["data_sources"]["places"]["artifact"] = source.source.content_ref
    published = await publish(h, body=document)
    secret = h.store._config.signing_secret
    valid = _sign_share_token(secret, published.deliverable_id, int(time.time()) + 60)
    expired = _sign_share_token(secret, published.deliverable_id, int(time.time()) - 60)
    invalid = _sign_share_token(secret + "wrong", published.deliverable_id, int(time.time()) + 60)
    app = FastAPI()
    app.state.session_factory = h.factory
    app.state.artifact_store = h.store
    app.include_router(deliverables.router)
    app.add_middleware(AuthenticationMiddleware)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/api/v1/deliverables/share/{valid}/data")
        assert response.status_code == 200, response.text
        assert response.json()["blocks"]["$.blocks[0]"]["fields"]["points"] == rows
        for token in (expired, invalid):
            response = await client.get(f"/api/v1/deliverables/share/{token}/data")
            assert response.status_code == 404
            assert "blocks" not in response.json()


def test_export_excludes_map_rows_and_photos_and_renders_fallback() -> None:
    document, _ = normalize_rich_payload(payload({"fallback": "Static places"}))
    photo = "art_" + "1" * 32
    media = "media_" + "1" * 32
    response = DeliverableDataResponse(
        deliverable_id="dlv_map",
        evaluated_at="2026-01-01T00:00:00Z",
        evaluator_version="test",
        source_vector={},
        params={},
        blocks={
            "$.blocks[0]": BlockData(
                status="fresh",
                fields={"points": [{"id": "secret", "lat": 1, "lon": 2, "photo": photo}]},
            )
        },
        media_manifest={media: {"artifact_ref": photo}},
    )
    exported = evaluated_payload(document, response)
    assert exported["blocks"][0]["points"] == {"query": "select * from places"}
    assert media not in exported["media_manifest"]
    markdown = render_rich_markdown(
        exported, title="Places", full_view_link=None, deliverable_id="dlv_map", fallback_text=""
    )
    row = SimpleNamespace(
        deliverable_id="dlv_map",
        owner_email="owner@example.com",
        version=1,
        format="rich",
        title="Places",
        content="",
        content_hash="x",
        rich_hash="y",
        rich_payload=exported,
    )
    html = render_standalone_html(row)
    assert "Static places" in markdown and "Static places" in html
    assert "secret" not in markdown and "secret" not in html


@pytest.mark.parametrize(
    ("language", "note"),
    [
        ("en", "The interactive map is available in the live document."),
        ("cs", "Interaktivní mapa je k dispozici v živém dokumentu."),
    ],
)
def test_static_map_note_uses_document_language(language: str, note: str) -> None:
    document = payload({})
    document["language"] = language
    normalized, _ = normalize_rich_payload(document)
    markdown = render_rich_markdown(
        normalized, title="Places", full_view_link=None, deliverable_id="dlv_map", fallback_text=""
    )
    row = SimpleNamespace(
        deliverable_id="dlv_map",
        owner_email="owner@example.com",
        version=1,
        format="rich",
        title="Places",
        content="",
        content_hash="x",
        rich_hash="y",
        rich_payload=normalized,
    )
    assert note in markdown
    assert note in render_standalone_html(row)


@pytest.mark.asyncio
async def test_ungranted_map_photo_is_cleared() -> None:
    document, _ = normalize_rich_payload(payload({}))
    response = DeliverableDataResponse(
        deliverable_id="dlv_map",
        evaluated_at="2026-01-01T00:00:00Z",
        evaluator_version="test",
        source_vector={},
        params={},
        blocks={
            "$.blocks[0]": BlockData(
                status="fresh",
                fields={"points": [{"id": 1, "lat": 1, "lon": 2, "photo": "art_" + "1" * 32}]},
            )
        },
    )
    await resolve_table_images(None, SimpleNamespace(rich_payload=document), response)
    assert response.blocks["$.blocks[0]"].fields["points"][0]["photo"] is None


@pytest.mark.asyncio
async def test_live_map_rows_photo_grants_and_publication_validation(actions):  # noqa: F811
    h, _, client = actions
    allowed = await _owned(
        h, owner=OWNER, purpose="family_photo", content=image_bytes(), mime="image/png"
    )
    foreign = await _owned(
        h, owner=OTHER, purpose="family_photo", content=image_bytes(), mime="image/png"
    )
    rows = [
        {"id": "p1", "lat": 50, "lon": 14, "photo": allowed},
        {"id": "p2", "lat": None, "lon": None, "photo": foreign},
    ]
    source = await h.source(json.dumps(rows).encode(), "application/json", "places.json")
    document = payload({"points": {"bind": "{{ data.places }}"}, "image_purpose": "family_photo"})
    document["data_sources"]["places"]["artifact"] = source.source.content_ref
    published = await publish(h, body=document)
    response = await client.get(
        f"/api/v1/deliverables/{published.deliverable_id}/data", headers={"x-test-user": OWNER}
    )
    assert response.status_code == 200
    points = response.json()["blocks"]["$.blocks[0]"]["fields"]["points"]
    assert points == [rows[0], {**rows[1], "photo": None}]
    assert set(response.json()["media_manifest"]) == {"media_" + allowed.removeprefix("art_")}

    bad_source = await h.source(
        json.dumps([{**rows[0], "lat": 91}]).encode(), "application/json", "bad.json"
    )
    document["data_sources"]["places"]["artifact"] = bad_source.source.content_ref
    with pytest.raises(RichPayloadValidationError):
        await publish(h, body=document)
