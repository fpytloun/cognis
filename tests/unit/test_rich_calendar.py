"""Calendar payload and evaluated event contract."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cognis.channels.rich_markdown import render_rich_markdown
from cognis.core.rich_data import evaluated_payload
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.models.rich_calendar import validate_rows
from cognis.models.rich_data import BlockData, DeliverableDataResponse
from cognis.rendering.deliverables import render_standalone_html
from tests.unit.test_feedback_runtime import OWNER, harness  # noqa: F401
from tests.unit.test_rich_actions_runtime import actions, publish  # noqa: F401


def payload(block: dict) -> dict:
    return {
        "type": "report",
        "title": "Anniversaries",
        "data_sources": {"events": {"artifact": "art_" + "0" * 32}},
        "params": {"person": {"type": "text", "max_length": 32}},
        "blocks": [{"type": "calendar", "events": {"query": "select * from events"}, **block}],
    }


def with_add_action(definition: dict) -> dict:
    document = payload({"add_action": {"run": "add", "inputs": {"day": "date"}}})
    document["actions"] = {
        "add": {
            "label": "Add",
            "chat": "Add an event",
            "inputs": {"day": definition, "title": {"type": "text", "max_length": 200}},
        }
    }
    return document


def test_calendar_normalizes_defaults_and_options() -> None:
    result, _ = normalize_rich_payload(
        payload(
            {
                "repeat": "yearly",
                "view": "month",
                "agenda_days": 365,
                "week_start": "monday",
                "categories": {"birth": {"label": "Narozeniny", "anniversary": "{n}. narozeniny"}},
                "link": {"param": "person", "value": "person_id"},
            }
        )
    )
    assert result["blocks"][0] == {
        "type": "calendar",
        "events": {"query": "select * from events"},
        "repeat": "yearly",
        "categories": {"birth": {"label": "Narozeniny", "anniversary": "{n}. narozeniny"}},
        "link": {"param": "person", "value": "person_id"},
    }


@pytest.mark.parametrize(
    "block",
    [
        {"link": {"param": "absent", "value": "person_id"}},
        {"add_action": {"run": "add", "inputs": {"x": "title"}}},
        {"categories": {"x": {"label": "X", "color": "invisible"}}},
        {"categories": {"x": {"label": "X", "anniversary": "výročí"}}},
        {"event_actions": [{"run": "missing"}]},
        {"repeat": "monthly"},
        {"agenda_days": 0},
        {"view": "week"},
    ],
)
def test_invalid_calendar_definitions_fail(block: dict) -> None:
    with pytest.raises(RichPayloadValidationError):
        normalize_rich_payload(payload(block))


@pytest.mark.parametrize(
    "definition",
    [
        {"type": "number", "min": 0, "max": 10},
        {"type": "boolean"},
        {"type": "text", "max_length": 9},
    ],
)
def test_add_action_date_input_must_hold_an_iso_day(definition: dict) -> None:
    with pytest.raises(RichPayloadValidationError, match="input 'day'.*max_length of at least 10"):
        normalize_rich_payload(with_add_action(definition))
    normalized, _ = normalize_rich_payload(with_add_action({"type": "text", "max_length": 10}))
    assert normalized["blocks"][0]["add_action"]["inputs"] == {"day": "date"}


@pytest.mark.parametrize(
    "rows",
    [
        [
            {"id": 1, "date": "2026-01-01", "title": "A"},
            {"id": "1", "date": "2026-01-02", "title": "B"},
        ],
        [{"id": 1, "date": "2026-02-30", "title": "A"}],
        [{"id": 1, "date": "2026-01-01T10:00:00", "title": "A"}],
        [{"id": 1, "date": "1950", "title": "A"}],
        [{"id": 1, "date": "2026-W11-6", "title": "A"}],
        [{"id": 1, "date": "2026-01-01", "end": "2026-W11-6", "title": "A"}],
        [{"id": 1, "date": None, "title": "A"}],
        [{"id": 1, "date": "2026-01-02", "end": "2026-01-01", "title": "A"}],
        [{"id": 1, "date": "2026-01-01", "end": "2027-01-02", "title": "A"}],
        [{"id": 1, "date": "2026-01-01", "title": " "}],
        [{"id": 1, "date": "2026-01-01", "title": "A", "repeat": "weekly"}],
        [{"id": 2**53, "date": "2026-01-01", "title": "A"}],
        [{"id": i, "date": "2026-01-01", "title": "A"} for i in range(10_001)],
    ],
)
def test_invalid_events_fail(rows: list[dict]) -> None:
    with pytest.raises(ValueError):
        validate_rows("calendar", {"events": rows})


def test_valid_events_pass_through_unchanged() -> None:
    rows = [
        {"id": "b:1", "date": "1950-02-28", "title": "Jan", "repeat": "yearly", "person_id": "1"},
        {"id": 2, "date": "2026-07-01", "end": "2026-07-14", "title": "Trip", "repeat": None},
        {"id": 3, "date": "2024-02-29", "end": "2024-02-29", "title": "Leap", "category": "x"},
    ]
    expected = json.loads(json.dumps(rows))
    validate_rows("calendar", {"events": rows})
    assert rows == expected


@pytest.mark.asyncio
async def test_live_calendar_evaluates_duckdb_dates(actions):  # noqa: F811
    h, _, client = actions
    rows = [{"id": "e1", "day": "1950-03-14", "name": "Jan"}]
    source = await h.source(json.dumps(rows).encode(), "application/json", "events.json")
    document = payload(
        {
            "events": {
                "query": (
                    "SELECT id, CAST(day AS DATE) AS date, name AS title, 'yearly' AS repeat "
                    "FROM events"
                )
            }
        }
    )
    document["data_sources"]["events"]["artifact"] = source.source.content_ref
    published = await publish(h, body=document)
    response = await client.get(
        f"/api/v1/deliverables/{published.deliverable_id}/data", headers={"x-test-user": OWNER}
    )
    assert response.status_code == 200, response.text
    assert response.json()["blocks"]["$.blocks[0]"]["fields"]["events"] == [
        {"id": "e1", "date": "1950-03-14", "title": "Jan", "repeat": "yearly"}
    ]

    bad = await h.source(
        json.dumps([{"id": "e1", "day": "1950-03-14 10:00:00", "name": "Jan"}]).encode(),
        "application/json",
        "bad.json",
    )
    document["blocks"][0]["events"] = {
        "query": "SELECT id, CAST(day AS TIMESTAMP) AS date, name AS title FROM events"
    }
    document["data_sources"]["events"]["artifact"] = bad.source.content_ref
    with pytest.raises(RichPayloadValidationError):
        await publish(h, body=document)


def _export_row(document: dict) -> SimpleNamespace:
    return SimpleNamespace(
        deliverable_id="dlv_cal",
        owner_email="owner@example.com",
        version=1,
        format="rich",
        title="Anniversaries",
        content="",
        content_hash="x",
        rich_hash="y",
        rich_payload=document,
    )


def test_export_excludes_event_rows_and_renders_fallback() -> None:
    document, _ = normalize_rich_payload(payload({"fallback": "Static calendar"}))
    response = DeliverableDataResponse(
        deliverable_id="dlv_cal",
        evaluated_at="2026-01-01T00:00:00Z",
        evaluator_version="test",
        source_vector={},
        params={},
        blocks={
            "$.blocks[0]": BlockData(
                status="fresh",
                fields={"events": [{"id": 1, "date": "1950-03-14", "title": "secret"}]},
            )
        },
    )
    exported = evaluated_payload(document, response)
    assert exported["blocks"][0]["events"] == {"query": "select * from events"}
    markdown = render_rich_markdown(
        exported,
        title="Anniversaries",
        full_view_link=None,
        deliverable_id="dlv_cal",
        fallback_text="",
    )
    html = render_standalone_html(_export_row(exported))
    assert "Static calendar" in markdown and "Static calendar" in html
    assert "secret" not in markdown and "secret" not in html


@pytest.mark.parametrize(
    ("language", "note"),
    [
        ("en", "The interactive calendar is available in the live document."),
        ("cs", "Interaktivní kalendář je k dispozici v živém dokumentu."),
    ],
)
def test_static_calendar_note_uses_document_language(language: str, note: str) -> None:
    document = payload({})
    document["language"] = language
    normalized, _ = normalize_rich_payload(document)
    markdown = render_rich_markdown(
        normalized,
        title="Anniversaries",
        full_view_link=None,
        deliverable_id="dlv_cal",
        fallback_text="",
    )
    assert note in markdown
    assert note in render_standalone_html(_export_row(normalized))
