"""Grafana Stat behaviour of rich metric blocks: typed delta, delta detail, sparkline.

The cases in tests/fixtures/metric_stat.json are shared with
ui/src/lib/rich-metric-stat.test.ts so the static renderer and the viewer agree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cognis.channels.rich_markdown import render_rich_markdown
from cognis.models.deliverable import RichPayloadValidationError, normalize_required_rich_payload
from cognis.rendering.deliverables import render_standalone_html
from cognis.rendering.rich_visuals import metric_sparkline
from cognis.rendering.value_format import metric_delta, resolve_number_format
from tests.unit.test_deliverable_exports import _row

FIXTURE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "metric_stat.json").read_text(encoding="utf-8")
)


def _payload(*metrics: dict[str, Any], **fields: Any) -> dict[str, Any]:
    blocks = [{"type": "metric", "label": "M", **metric} for metric in metrics]
    payload, _ = normalize_required_rich_payload({"title": "Stats", "blocks": blocks, **fields})
    return payload


@pytest.mark.parametrize("case", FIXTURE["delta"], ids=lambda case: case["name"])
def test_metric_delta(case: dict[str, Any]) -> None:
    delta = metric_delta(case["block"], resolve_number_format({"locale": case["locale"]}))

    if case["expected"] is None:
        assert delta is None
    else:
        assert delta is not None
        assert {
            "direction": delta.direction,
            "arrow": delta.arrow,
            "text": delta.text,
            "tone": delta.tone,
        } == case["expected"]


@pytest.mark.parametrize("case", FIXTURE["sparkline"], ids=lambda case: case["name"])
def test_metric_sparkline(case: dict[str, Any]) -> None:
    segments = metric_sparkline(case["block"], time_zone=case["time_zone"])

    rounded = [[[round(x, 4), round(y, 4)] for x, y in segment] for segment in segments]
    assert rounded == case["expected"]


def test_static_export_shows_typed_delta_detail_and_sparkline() -> None:
    payload = _payload(
        {
            "value": 16500,
            "unit": "km",
            "delta": 17.4,
            "delta_unit": "percent",
            "delta_decimals": 1,
            "delta_detail": "+2.450 km proti předchozím 12 měsícům",
            "sparkline": [{"x": "2024-06-01", "y": 14000}, {"x": "2025-06-01", "y": 16500}],
            "sparkline_time_bucket": {"interval": "1y", "aggregate": "last"},
        },
        number_format={"locale": "cs-CZ"},
    )

    html = render_standalone_html(_row(rich_payload=payload))

    assert 'data-delta-tone="positive"' in html
    assert "▲</span>+17,4\u00a0%" in html
    # No hover in a static export: the detail prints next to the delta.
    assert "+2.450 km proti předchozím 12 měsícům</span>" in html
    assert '<svg class="metric-sparkline"' in html
    assert 'points="0.00,34.00 240.00,2.00"' in html


def test_markdown_fallback_reads_the_typed_delta_and_detail() -> None:
    payload = _payload(
        {
            "value": 6.4,
            "unit": "l/100 km",
            "delta": -0.3,
            "delta_unit": "value",
            "delta_polarity": "lower_is_better",
            "delta_detail": "vs last year",
        }
    )

    markdown = render_rich_markdown(
        payload, title="Stats", full_view_link=None, deliverable_id="dlv_x", fallback_text=""
    )

    assert "**M: 6.4 l/100 km — ▼ −0.3 l/100 km (vs last year)**" in markdown


def test_markdown_keeps_a_zero_delta_that_a_detail_explains() -> None:
    payload = _payload({"value": 10, "delta": 0, "delta_detail": "No change since Monday"})

    markdown = render_rich_markdown(
        payload, title="Stats", full_view_link=None, deliverable_id="dlv_x", fallback_text=""
    )

    assert "**M: 10 — 0 (No change since Monday)**" in markdown


def test_existing_metric_renders_unchanged() -> None:
    payload = _payload({"value": 3, "delta": 1.0}, {"value": 4, "delta": "+1 vs last week"})

    html = render_standalone_html(_row(rich_payload=payload))

    assert '<p class="metric-delta">1.0</p>' in html
    assert '<p class="metric-delta">+1 vs last week</p>' in html
    assert "metric-sparkline" not in html.split("<style")[0] + html.split("</style>")[-1]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"delta": 1, "delta_unit": "km"}, "invalid_metric_delta_unit"),
        ({"delta": 1, "delta_polarity": "lower_is_better"}, "invalid_metric_delta_polarity"),
        (
            {"delta": 1, "delta_unit": "value", "delta_polarity": "up"},
            "invalid_metric_delta_polarity",
        ),
        ({"delta": 1, "delta_decimals": 2}, "invalid_metric_delta_decimals"),
        ({"delta_detail": {"text": "x"}}, "invalid_metric_delta_detail"),
        ({"sparkline": {"x": 1, "y": 2}}, "invalid_metric_sparkline"),
        ({"sparkline": [{"x": "a", "y": "1"}]}, "invalid_metric_sparkline"),
        (
            {"sparkline": [{"x": "Q1", "y": 1}], "sparkline_time_bucket": {"interval": "1y"}},
            "invalid_metric_sparkline",
        ),
        ({"sparkline_time_bucket": {"interval": "1y"}}, "invalid_metric_sparkline_time_bucket"),
        (
            {"sparkline": [], "sparkline_time_bucket": {"interval": "month"}},
            "invalid_chart_time_bucket_interval",
        ),
    ],
)
def test_invalid_stat_fields_are_rejected(fields: dict[str, Any], reason: str) -> None:
    with pytest.raises(RichPayloadValidationError) as error:
        _payload({"value": 1, **fields})

    assert error.value.reason == reason
