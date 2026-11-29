"""Grafana-style time axis and time buckets of rich charts.

The cases in tests/fixtures/chart_time.json are shared with
ui/src/lib/rich-chart-time.test.ts so the static renderer and the viewer agree.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from cognis.models.deliverable import RichPayloadValidationError, normalize_required_rich_payload
from cognis.rendering import chart_time
from cognis.rendering.rich_visuals import chart_rows, normalize_chart, render_chart_svg

FIXTURE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "chart_time.json").read_text(encoding="utf-8")
)

ODOMETER = [
    ("2021-05-24", 10000),
    ("2023-06-09", 40000),
    ("2024-07-23", 55000),
    ("2025-06-24", 70000),
    ("2026-08-04", 88000),
    ("2026-08-13", 88500),
    ("2026-11-27", 92000),
]


def _chart(points: list[Any], **fields: Any) -> dict[str, Any]:
    return {
        "type": "chart",
        "spec_version": "cognis.chart.v1",
        "chart_type": "line",
        "series": [{"label": "km", "points": [{"x": x, "y": y} for x, y in points]}],
        **fields,
    }


def _validate(chart: dict[str, Any]) -> None:
    normalize_required_rich_payload({"title": "Charts", "blocks": [chart]})


def _plotted_x(svg: str) -> list[float]:
    match = re.search(r'<polyline class="chart-line[^"]*"[^>]* points="([^"]+)"', svg)
    assert match is not None
    return [float(pair.split(",")[0]) for pair in match.group(1).split()]


def test_iso_date_line_without_x_axis_spaces_points_by_time() -> None:
    model = normalize_chart(_chart(ODOMETER))

    assert model is not None
    assert model.x_axis.type == "time"
    xs = _plotted_x(render_chart_svg(model))
    # 2021-05-24 to 2023-06-09 is 746 days, 2026-08-04 to 2026-08-13 is 9 days.
    # SVG coordinates carry two decimals.
    assert xs[5] - xs[4] == pytest.approx((xs[1] - xs[0]) * 9 / 746, abs=0.02)


@pytest.mark.parametrize(
    "fields",
    [{"chart_type": "bar"}, {"x_axis": {"type": "category"}}],
    ids=["bar", "explicit_category"],
)
def test_bar_and_explicit_category_keep_even_slots(fields: dict[str, Any]) -> None:
    model = normalize_chart(_chart(ODOMETER, **fields))

    assert model is not None
    assert model.x_axis.type == "category"


def test_mixed_x_values_stay_category() -> None:
    model = normalize_chart(_chart([("2026-01-01", 1), ("Later", 2)]))

    assert model is not None
    assert model.x_axis.type == "category"


def test_time_axis_ticks_are_years_for_a_five_year_range() -> None:
    model = normalize_chart(_chart(ODOMETER), time_zone="Europe/Prague")

    assert model is not None
    labels = re.findall(
        r'class="chart-axis-label"[^>]*text-anchor="middle">([^<]+)<', render_chart_svg(model)
    )
    assert labels == ["2022", "2024", "2026"]


def test_time_axis_ticks_follow_the_document_locale() -> None:
    points = [("2025-11-20", 1), ("2026-01-20", 2), ("2026-02-20", 3)]
    model = normalize_chart(
        _chart(points), time_zone="Europe/Prague", number_format={"locale": "cs-CZ"}
    )

    assert model is not None
    labels = re.findall(
        r'class="chart-axis-label"[^>]*text-anchor="middle">([^<]+)<', render_chart_svg(model)
    )
    assert labels == ["1. 12. 2025", "1. 1. 2026", "1. 2."]


@pytest.mark.parametrize("case", FIXTURE["buckets"], ids=lambda case: case["name"])
def test_time_bucket_values(case: dict[str, Any]) -> None:
    chart = _chart(case["points"], time_bucket=case["time_bucket"])
    _validate(chart)
    model = normalize_chart(chart, time_zone=case["time_zone"])

    assert model is not None
    assert list(model.labels) == case["labels"]
    by_label = {point.x: point.y for point in model.series[0].points}
    assert [by_label.get(label) for label in case["labels"]] == case["values"]
    if "starts" in case:
        starts = [point.t for point in model.grid or ()]
        assert starts == [chart_time.parse_time(start) for start in case["starts"]]
    render_chart_svg(model)


def test_connect_fill_orders_monthly_buckets_across_series() -> None:
    chart = _chart([("2026-03-10", 1), ("2026-05-10", 1)], time_bucket={"interval": "1M"})
    chart["series"].append(
        {"label": "b", "points": [{"x": "2026-06-10", "y": 1}, {"x": "2026-04-10", "y": 1}]}
    )
    model = normalize_chart(chart)

    assert model is not None
    assert model.labels == ("2026-03", "2026-04", "2026-05", "2026-06")


def test_null_fill_leaves_a_gap_in_the_line_and_the_table() -> None:
    chart = _chart(ODOMETER, time_bucket={"interval": "1y", "aggregate": "last", "fill": "null"})
    model = normalize_chart(chart)

    assert model is not None
    svg = render_chart_svg(model)
    # 2021 stands alone as a point; the line starts at 2023.
    assert len(re.findall(r'<circle class="chart-point', svg)) == 1
    assert len(_plotted_x(svg)) == 4
    assert chart_rows(model, None)[1][1] == ["2022", "–"]


@pytest.mark.parametrize("chart_type", ["stacked_bar", "grouped_bar"])
def test_zero_filled_bar_buckets_draw_nothing(chart_type: str) -> None:
    chart = _chart(
        [("2021-04-01", 300), ("2023-03-01", 1200)],
        chart_type=chart_type,
        time_bucket={"interval": "1y", "aggregate": "sum", "fill": "zero"},
    )
    chart["series"].append(
        {"label": "Tyres", "points": [{"x": "2021-06-01", "y": 0}, {"x": "2023-05-01", "y": 400}]}
    )
    model = normalize_chart(chart)

    assert model is not None
    assert model.labels == ("2021", "2022", "2023")
    bars = re.findall(r'<rect class="chart-bar[^>]*height="([^"]+)"', render_chart_svg(model))
    # Only km 2021, km 2023 and Tyres 2023 are non-zero; 2022 is empty.
    assert len(bars) == 3
    assert all(float(height) > 1 for height in bars)


def test_series_aggregate_overrides_the_bucket_aggregate() -> None:
    chart = _chart([("2026-01-01", 1), ("2026-01-02", 3)], time_bucket={"interval": "1M"})
    chart["series"].append(
        {
            "label": "cost",
            "aggregate": "sum",
            "points": [{"x": "2026-01-01", "y": 1}, {"x": "2026-01-02", "y": 3}],
        }
    )
    _validate(chart)
    model = normalize_chart(chart)

    assert model is not None
    assert [series.points[0].y for series in model.series] == [2, 4]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1970-01-01T00:00:01.001Z", 1001.0),
        ("1970-01-01T00:00:00.0009Z", 0.0),
        ("0001-01-01", -62135596800000.0),
        ("9999-12-31", 253402214400000.0),
        ("0000-01-01", None),
        ("2026-01-01T123000Z", 1767270600000.0),
    ],
)
def test_parse_time_returns_whole_milliseconds_for_years_1_to_9999(
    value: str, expected: float | None
) -> None:
    assert chart_time.parse_time(value) == expected


@pytest.mark.parametrize("case", FIXTURE["auto"], ids=lambda case: case["name"])
def test_auto_interval(case: dict[str, Any]) -> None:
    spec = chart_time.parse_interval(case["interval"])

    assert spec is not None
    resolved = chart_time.resolve_interval(spec, 0, case["span_ms"], case["width"])
    assert resolved.text == case["expected"]


def test_auto_bucket_follows_the_plot_width() -> None:
    points = [
        (f"2026-11-{day:02d}T{hour:02d}:00:00Z", 1) for day in range(1, 8) for hour in range(24)
    ]
    chart = _chart(points, time_bucket={"aggregate": "count"})

    narrow = normalize_chart(chart, plot_width=100)
    wide = normalize_chart(chart, plot_width=600)

    assert narrow is not None and wide is not None
    # 6 days 23 hours over 100 px is 6012 s, which rounds to 2 h; over 600 px it is
    # 1002 s, which rounds to 15 min, so every hourly point keeps its own bucket.
    assert narrow.labels[:2] == ("2026-11-01 00:00", "2026-11-01 02:00")
    assert wide.labels[:2] == ("2026-11-01 00:00", "2026-11-01 01:00")


@pytest.mark.parametrize("case", FIXTURE["ticks"], ids=lambda case: case["name"])
def test_time_ticks(case: dict[str, Any]) -> None:
    zone = chart_time.time_zone(case["time_zone"])
    low = chart_time.parse_time(case["low"])
    high = chart_time.parse_time(case["high"])
    assert low is not None and high is not None

    _, labels = chart_time.time_ticks(low, high, case["width"], zone, case.get("locale", "en-US"))

    assert labels == case["labels"]


@pytest.mark.parametrize("interval", sorted(FIXTURE["intervals"]["valid"]))
def test_valid_intervals_pass_validation(interval: str) -> None:
    _validate(_chart(ODOMETER, time_bucket={"interval": interval}))


@pytest.mark.parametrize("interval", FIXTURE["intervals"]["invalid"])
def test_invalid_interval_is_rejected_with_the_syntax(interval: str) -> None:
    with pytest.raises(RichPayloadValidationError) as error:
        _validate(_chart(ODOMETER, time_bucket={"interval": interval}))

    assert error.value.reason == "invalid_chart_time_bucket_interval"
    assert "ms, s, m, h, d, w, M, y" in str(error.value.expected)


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"time_bucket": {"aggregate": "median"}}, "invalid_chart_time_bucket_aggregate"),
        ({"time_bucket": {"fill": "previous"}}, "invalid_chart_time_bucket_fill"),
        ({"time_bucket": {"step": "1d"}}, "invalid_chart_time_bucket"),
        ({"time_bucket": {"interval": None}}, "invalid_chart_time_bucket_interval"),
        ({"time_bucket": {"fill": None}}, "invalid_chart_time_bucket_fill"),
        ({"time_bucket": None}, "invalid_chart_time_bucket"),
        ({"time_bucket": {}, "chart_type": "donut"}, "invalid_chart_time_bucket"),
        ({"time_bucket": {}, "x_axis": {"type": "category"}}, "invalid_chart_time_bucket"),
    ],
)
def test_invalid_time_bucket_is_rejected(fields: dict[str, Any], reason: str) -> None:
    with pytest.raises(RichPayloadValidationError) as error:
        _validate(_chart(ODOMETER, **fields))

    assert error.value.reason == reason


def test_series_aggregate_needs_a_time_bucket() -> None:
    chart = _chart(ODOMETER)
    chart["series"][0]["aggregate"] = "last"

    with pytest.raises(RichPayloadValidationError) as error:
        _validate(chart)

    assert error.value.reason == "invalid_chart_series_aggregate"
