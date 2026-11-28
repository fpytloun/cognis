from __future__ import annotations

import json
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft7Validator

from cognis.channels.rich_markdown import render_rich_markdown
from cognis.core.evaluation_runtime import EvaluationRuntime
from cognis.core.feedback.rich_tables import authored_block_paths, rich_block
from cognis.core.rich_data import evaluated_payload
from cognis.core.rich_evaluation import evaluate_job
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.models.rich_data import DeliverableDataResponse
from cognis.rendering.deliverables import render_pdf_bytes, render_standalone_html
from cognis.tools.builtin.workflow import _GENERIC_RICH_PAYLOAD_SCHEMA
from tests.e2e.rich_pages_fixture import pages_payload


def document() -> dict:
    return {
        "type": "report",
        "title": "Studio",
        "params": {"rated": {"type": "boolean", "default": False}},
        "pages": [
            {
                "id": "overview",
                "title": "Overview",
                "icon": "activity",
                "blocks": [
                    {"type": "markdown", "content": "## Welcome\nUnfiltered notes."},
                    {
                        "type": "metric",
                        "label": "All beans",
                        "value": {"query": "SELECT sum(grams) AS value FROM history"},
                    },
                ],
            },
            {
                "id": "data",
                "title": "Data",
                "blocks": [
                    {"type": "toggle", "title": "Rated only", "param": "rated"},
                    {
                        "type": "metric",
                        "label": "Selected beans",
                        "value": {
                            "query": "SELECT sum(grams) AS value FROM history WHERE NOT $rated OR stars IS NOT NULL"
                        },
                    },
                    {
                        "type": "tabs",
                        "items": [
                            {
                                "title": "First",
                                "blocks": [{"type": "markdown", "content": "Alpha panel."}],
                            },
                            {
                                "title": "Second",
                                "blocks": [{"type": "markdown", "content": "Beta panel."}],
                            },
                        ],
                    },
                ],
            },
        ],
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(blocks=[]),
        lambda p: p.pop("pages"),
        lambda p: p.update(pages=p["pages"][:1]),
        lambda p: p.update(pages=p["pages"] * 5),
        lambda p: p["pages"][1].update(id="overview"),
        lambda p: p["pages"][1].update(id="bad-id"),
        lambda p: p["pages"][1].update(id="x" * 49),
        lambda p: p["pages"][1].update(icon="missing"),
        lambda p: p["pages"][1].update(title=" "),
        lambda p: p["pages"][1].update(blocks="bad"),
        lambda p: p["pages"][1]["blocks"].append({"type": "unknown"}),
    ],
)
def test_pages_reject_invalid_shape(change) -> None:
    payload = document()
    change(payload)
    with pytest.raises(RichPayloadValidationError):
        normalize_rich_payload(payload)


def test_pages_normalization_and_tool_schema() -> None:
    payload = document()
    original = deepcopy(payload)
    normalized, _ = normalize_rich_payload(payload)
    assert normalized is not None
    assert payload == original
    assert "blocks" not in normalized
    assert [page["id"] for page in normalized["pages"]] == ["overview", "data"]
    assert not list(Draft7Validator(_GENERIC_RICH_PAYLOAD_SCHEMA).iter_errors(payload))
    payload["blocks"] = []
    assert list(Draft7Validator(_GENERIC_RICH_PAYLOAD_SCHEMA).iter_errors(payload))


async def test_pages_evaluate_independent_filters_and_refresh_hidden_content(
    tmp_path: Path,
) -> None:
    source = tmp_path / "history.json"
    source.write_text('[{"grams":250,"stars":4},{"grams":500,"stars":null}]')
    payload, _ = normalize_rich_payload(document())
    request = {
        "payload": payload,
        "sources": {"history": {"path": str(source), "format": "json"}},
        "directory": str(tmp_path),
        "params": {},
        "now": "2026-11-14T00:00:00+00:00",
    }
    runtime = EvaluationRuntime(workers=1, timeout=10)
    try:
        first = await runtime.evaluate(request)
        assert first["blocks"]["$.pages[0].blocks[1]"]["fields"]["value"] == 750
        assert first["blocks"]["$.pages[1].blocks[1]"]["fields"]["value"] == 750
        request["params"] = {"rated": True}
        selected = await runtime.evaluate(request)
        assert selected["blocks"]["$.pages[0].blocks[1]"]["fields"]["value"] == 750
        assert selected["blocks"]["$.pages[1].blocks[1]"]["fields"]["value"] == 250
        source.write_text('[{"grams":100,"stars":4},{"grams":200,"stars":null}]')
        refreshed = await runtime.evaluate(request)
        assert refreshed["blocks"]["$.pages[0].blocks[1]"]["fields"]["value"] == 300
        assert refreshed["blocks"]["$.pages[1].blocks[1]"]["fields"]["value"] == 100
        rendered = evaluated_payload(
            request["payload"],
            DeliverableDataResponse(
                **refreshed,
                deliverable_id="pages-test",
                source_vector={},
                evaluated_at=request["now"],
                evaluator_version="test",
            ),
        )
        assert rendered["pages"][0]["blocks"][1]["value"] == 300
        assert rendered["pages"][1]["blocks"][1]["value"] == 100
    finally:
        await runtime.close()


def test_browser_page_fixture_uses_valid_bindings(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"baseline": {"grams": 1000}, "accounting": {"delivered_g": 0}}))
    result = evaluate_job(
        {
            "payload": pages_payload({"data_sources": {}, "actions": {"calibrate": {}}}),
            "sources": {
                "state": {"format": "json", "path": str(state)},
                "history": {
                    "format": "csv",
                    "path": str(Path(__file__).parents[1] / "e2e/golden/coffee-purchases.csv"),
                },
            },
            "params": {"search": "Alpha"},
            "directory": str(tmp_path),
            "now": "2026-11-16T06:00:00+00:00",
        }
    )
    assert {
        key: block for key, block in result["blocks"].items() if block["status"] != "fresh"
    } == {}
    assert result["blocks"]["$.pages[0].blocks[1].blocks[0]"]["fields"]["value"] == 1000
    assert result["blocks"]["$.pages[2].blocks[1].blocks[0]"]["fields"]["value"] == 500


def test_page_feedback_paths_resolve_authored_nested_panels() -> None:
    payload = document()
    path = "/pages/1/blocks/2/items/1/blocks/0"
    assert path in authored_block_paths(payload)
    block, resolved = rich_block(payload, path, "revision_local")
    assert resolved == path
    assert block["content"] == "Beta panel."


async def test_page_markdown_and_print_html_preserve_every_page_and_tab() -> None:
    payload = document()
    markdown = render_rich_markdown(
        payload, title="Studio", full_view_link=None, deliverable_id=None, fallback_text=""
    )
    html = render_standalone_html(
        SimpleNamespace(
            title="Studio",
            rich_payload=payload,
            format="rich",
            content="",
        ),
        render_target="pdf",
    )
    for output in (markdown, html):
        assert output.index("Overview") < output.index("Data")
        assert "Unfiltered notes." in output
        assert "Alpha panel." in output
        assert "Beta panel." in output
    assert "# Overview" in markdown
    assert "# Data" in markdown
    assert "<h1" in html
    from pypdf import PdfReader

    pdf = await render_pdf_bytes(html)
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf.content)).pages)
    for expected in ("Overview", "Data", "Alpha panel.", "Beta panel."):
        assert expected in text
