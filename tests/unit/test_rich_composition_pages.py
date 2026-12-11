from __future__ import annotations

from typing import Any

from cognis.core.rich_composition import composition_hints
from cognis.models.deliverable import normalize_rich_payload


def _paged(kind: str, first_page: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": kind,
        "title": "Studio",
        "pages": [
            {"id": "one", "title": "One", "blocks": first_page},
            {"id": "two", "title": "Two", "blocks": [{"type": "markdown", "content": "Two"}]},
        ],
    }


def _codes(payload: dict[str, Any]) -> list[str]:
    normalized, _ = normalize_rich_payload(payload)
    return [hint["code"] for hint in composition_hints(normalized)]


def test_pages_in_a_report_suggest_tabs() -> None:
    codes = _codes(_paged("report", [{"type": "markdown", "content": "# One"}]))
    assert "pages_outside_dashboard" in codes


def test_pages_in_a_dashboard_get_no_pages_hint() -> None:
    first_page = [
        {"type": "section_header", "eyebrow": "Lab", "title": "Studio", "subtitle": "Beans"},
        {"type": "metric", "label": "Stock", "value": 1},
        {"type": "metric", "label": "Days", "value": 2},
        {"type": "table", "columns": ["Bag"], "rows": [["A"]]},
    ]
    assert "pages_outside_dashboard" not in _codes(_paged("dashboard", first_page))


def test_page_near_its_block_limit_and_large_unpaged_dashboard_get_hints() -> None:
    markdown = [{"type": "markdown", "content": f"Note {index}"} for index in range(65)]
    normalized, _ = normalize_rich_payload(_paged("report", markdown))
    near = [
        hint for hint in composition_hints(normalized) if hint["code"] == "page_near_block_limit"
    ]
    assert [hint["path"] for hint in near] == ["$.pages[0].blocks"]
    assert "65 of at most 80 blocks" in near[0]["message"]

    metric = {"type": "metric", "label": "Stock", "value": {"query": "SELECT 1 AS value FROM s"}}
    unpaged = {
        "type": "dashboard",
        "title": "Studio",
        "data_sources": {"s": {"artifact": "art_" + "0" * 32}},
        "blocks": [
            {"type": "section_header", "eyebrow": "Lab", "title": "Studio", "subtitle": "Beans"},
            {"type": "table", "columns": ["Bag"], "rows": [["A"]]},
            *[dict(metric, label=f"M{index}") for index in range(40)],
        ],
    }
    assert "large_dashboard_without_pages" in _codes(unpaged)
    unpaged["blocks"] = unpaged["blocks"][:30]
    assert "large_dashboard_without_pages" not in _codes(unpaged)


def test_micro_app_dashboard_gets_no_dashboard_slot_hints() -> None:
    app = {
        "type": "custom",
        "title": "Calendar",
        "source": "<div></div>",
        "fallback": "Calendar",
        "height": 600,
    }
    assert "missing_slot" not in _codes(_paged("dashboard", [app]))
    assert "missing_slot" in _codes(
        _paged(
            "dashboard",
            [
                {"type": "metric", "label": "Stock", "value": 1},
                {"type": "metric", "label": "Days", "value": 2},
                {"type": "table", "columns": ["Bag"], "rows": [["A"]]},
            ],
        )
    )
