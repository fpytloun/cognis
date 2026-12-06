"""Deterministic visual primitives for server-rendered rich deliverables."""

from __future__ import annotations

import hashlib
import html
import math
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import tzinfo
from typing import Any, Literal, Protocol

from cognis.rendering import chart_time
from cognis.rendering.chart_colors import (
    SeriesColor,
    assign_document_colors,
    color_pins,
    series_key,
    static_chart_colors,
)
from cognis.rendering.value_format import (
    NumberFormat,
    UnitSpec,
    format_percent_share,
    format_value,
    legacy_axis_unit,
    parse_unit,
    resolve_number_format,
    unit_error,
)

RenderTarget = Literal["html", "pdf", "channel"]
ChartType = Literal[
    "line",
    "area",
    "bar",
    "grouped_bar",
    "stacked_bar",
    "sparkline",
    "progress",
    "range",
    "donut",
]
ChartAxisType = Literal["time", "category", "linear"]
ChartLegendPosition = Literal["top", "right", "bottom", "none"]
ChartPaletteToken = Literal["default", "cool", "warm", "categorical"]
ChartYValue = float | tuple[float, float]
ChartUpgradeStatus = Literal["upgraded", "already_canonical", "unupgradable"]

CHART_SPEC_VERSION: Literal["cognis.chart.v1"] = "cognis.chart.v1"
CANONICAL_CHART_TYPES: tuple[ChartType, ...] = (
    "line",
    "area",
    "bar",
    "grouped_bar",
    "stacked_bar",
    "sparkline",
    "progress",
    "range",
    "donut",
)
CHART_AXIS_TYPES: tuple[ChartAxisType, ...] = ("time", "category", "linear")
CHART_LEGEND_POSITIONS: tuple[ChartLegendPosition, ...] = ("top", "right", "bottom", "none")
CHART_PALETTE_TOKENS: tuple[ChartPaletteToken, ...] = ("default", "cool", "warm", "categorical")
_LEGACY_CHART_TYPE_ALIASES: dict[str, ChartType] = {
    **{chart_type: chart_type for chart_type in CANONICAL_CHART_TYPES},
    "column": "bar",
    "comparison": "grouped_bar",
    "doughnut": "donut",
    "grouped": "grouped_bar",
    "horizontal_bar": "bar",
    "pie": "donut",
    "stacked": "stacked_bar",
}
_LEGACY_CHART_DATA_KEYS = {"data", "rows", "series_key", "x_key", "y_key", "variant"}
_CHART_CHILD_BLOCK_KEYS = ("blocks", "children")
_CHART_ITEM_BACKED_BLOCK_TYPES = {"accordion", "gallery", "modal", "tabs"}

RICH_ICON_SYMBOLS = {
    "activity": "↗",
    "alert": "⚠",
    "calendar": "▣",
    "check": "✓",
    "clock": "◷",
    "external": "↗",
    "info": "ⓘ",
    "trend_down": "↓",
    "trend_up": "↑",
    "arrow_up_right": "↗",
    "people": "👥",
    "image": "🖼",
    "place": "📍",
    "tree": "🌳",
}


def icon_symbol(value: Any) -> str:
    """Return a safe cross-renderer symbol for a named or authored Unicode icon."""

    text = _text(value).strip()
    normalized = text.lower().replace("-", "_").replace(" ", "_")
    if normalized in RICH_ICON_SYMBOLS:
        return RICH_ICON_SYMBOLS[normalized]
    return text if text and not text.replace("_", "").replace("-", "").isalnum() else ""


@dataclass(frozen=True, slots=True)
class MediaReference:
    """Renderer-neutral media request resolved by the owning integration layer."""

    ref_id: str
    artifact_id: str | None
    alt: str
    credit: str | None
    mime_type: str | None


@dataclass(frozen=True, slots=True)
class ResolvedMedia:
    """Authorized media made safe for one renderer target."""

    src: str
    mime_type: str
    filename: str | None = None


class MediaResolver(Protocol):
    """Resolve an authorized media reference for HTML, PDF, or channel output."""

    def __call__(
        self,
        reference: MediaReference,
        target: RenderTarget,
    ) -> ResolvedMedia | None: ...


def media_reference(
    block: Mapping[str, Any],
    assets: Sequence[Mapping[str, Any]],
) -> MediaReference | None:
    """Resolve a block media key against the canonical asset manifest."""

    raw_ref = next(
        (
            block.get(key)
            for key in ("asset_id", "media_id", "artifact_id", "ref")
            if isinstance(block.get(key), str) and str(block.get(key)).strip()
        ),
        None,
    )
    asset: Mapping[str, Any] | None = None
    if isinstance(raw_ref, str):
        asset = next(
            (
                candidate
                for candidate in assets
                if raw_ref
                in {
                    _text(candidate.get("id")),
                    _text(candidate.get("asset_id")),
                    _text(candidate.get("media_id")),
                    _text(candidate.get("artifact_id")),
                    _text(candidate.get("ref")),
                }
            ),
            None,
        )
    if asset is None and isinstance(block.get("media"), Mapping):
        asset = block["media"]
    if asset is None and raw_ref is None:
        return None
    source = asset or block
    ref_id = _text(
        source.get("key")
        or source.get("ref")
        or source.get("id")
        or source.get("asset_id")
        or source.get("media_id")
        or source.get("artifact_id")
        or raw_ref
    )
    if not ref_id:
        return None
    artifact_id = _optional_text(source.get("artifact_id"))
    alt = _text(block.get("alt") or source.get("alt") or block.get("title"))
    credit = _optional_text(
        block.get("credit")
        or source.get("credit")
        or block.get("source_label")
        or source.get("source_label")
    )
    mime_type = _optional_text(source.get("mime_type") or source.get("content_type"))
    return MediaReference(
        ref_id=ref_id,
        artifact_id=artifact_id,
        alt=alt,
        credit=credit,
        mime_type=mime_type,
    )


def _grouped_amount(value: Any) -> str:
    number = _finite_number(value)
    if number is None:
        return ""
    whole = f"{number:,.0f}" if number == int(number) else f"{number:,.2f}"
    return whole.replace(",", "\u00a0")


def product_price_text(price: Any) -> str:
    """Render a validated product ``price`` object as plain text (``8 491–11 090 CZK``)."""

    if not isinstance(price, Mapping):
        return ""
    amount = _grouped_amount(price.get("from"))
    if not amount:
        return ""
    upper = _grouped_amount(price.get("to"))
    if upper and upper != amount:
        amount = f"{amount}–{upper}"
    currency = _text(price.get("currency"))
    return f"{amount}\u00a0{currency}" if currency else amount


def product_criterion_text(product: Mapping[str, Any], criterion: Mapping[str, Any]) -> str:
    """Render one product's value for one comparison criterion as compact plain text."""

    if criterion.get("kind") == "price":
        return product_price_text(product.get("price"))
    values = product.get("values")
    value = values.get(_text(criterion.get("key"))) if isinstance(values, Mapping) else None
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, Mapping):
        return ""
    parts = []
    score = _finite_number(value.get("score"))
    if score is not None:
        maximum = _finite_number(criterion.get("max")) or 5
        parts.append(f"{_number(score)}/{_number(maximum)}")
    label = _text(value.get("label"))
    if label:
        parts.append(label)
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class ChartPoint:
    x: str | float
    y: ChartYValue
    label: str | None
    # Epoch milliseconds of a time-axis point (a bucket's start when bucketed).
    t: float | None = None


@dataclass(frozen=True, slots=True)
class ChartAxis:
    type: ChartAxisType
    label: str | None
    unit: str | None
    min: float | None
    max: float | None
    decimals: int | None = None


@dataclass(frozen=True, slots=True)
class ChartSeries:
    id: str
    label: str
    points: tuple[ChartPoint, ...]
    stack: str | None
    unit: str | None = None
    decimals: int | None = None
    # The author gave a label; otherwise ``label`` is the (possibly generated) id.
    named: bool = True


@dataclass(frozen=True, slots=True)
class ChartModel:
    type: Literal["chart"]
    spec_version: Literal["cognis.chart.v1"]
    chart_type: ChartType
    series: tuple[ChartSeries, ...]
    x_axis: ChartAxis
    y_axis: ChartAxis
    stack: bool
    legend_position: ChartLegendPosition
    palette_token: ChartPaletteToken
    source_ids: tuple[str, ...]
    source: str | None
    source_url: str | None
    observed_at: str | None
    description: str
    number_format: NumberFormat = NumberFormat()
    # Valid ``series_colors`` pins of the block, by series key.
    color_pins: tuple[tuple[str, str], ...] = ()
    # Every bucket of a null- or zero-filled ``time_bucket``, in time order.
    grid: tuple[ChartPoint, ...] | None = None
    # ``time_bucket.fill``; None when the chart is not bucketed.
    time_fill: chart_time.BucketFill | None = None
    # Document IANA timezone of time-axis ticks and buckets.
    time_zone: str = "UTC"

    @property
    def time_axis(self) -> bool:
        """Whether x positions are proportional to time (line, area, sparkline)."""

        return self.x_axis.type == "time" and self.chart_type in chart_time.TIME_AXIS_CHART_TYPES

    @property
    def kind(self) -> ChartType:
        """Compatibility alias used by the existing server renderer."""

        return self.chart_type

    @property
    def labels(self) -> tuple[str, ...]:
        """Return renderer labels in the order defined by the x-axis type."""

        return tuple(_point_x_text(point.x) for point in _ordered_points(self))


@dataclass(frozen=True, slots=True)
class ChartUpgradeResult:
    """Result of attempting a one-time legacy chart conversion."""

    status: ChartUpgradeStatus
    block: dict[str, Any] | None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ChartPayloadUpgradeResult:
    """Bounded result for recursively upgrading chart blocks in a rich payload."""

    payload: dict[str, Any]
    upgraded_blocks: int
    reason: str | None = None


def upgrade_legacy_chart_block(block: Mapping[str, Any]) -> ChartUpgradeResult:
    """Convert supported legacy chart rows into the canonical chart contract."""

    if block.get("type") != "chart":
        return ChartUpgradeResult("unupgradable", None, "not_chart_block")
    if block.get("spec_version") == CHART_SPEC_VERSION:
        if normalize_chart(block) is None:
            return ChartUpgradeResult("unupgradable", None, "invalid_canonical_chart")
        return ChartUpgradeResult("already_canonical", dict(block))

    chart_type = _legacy_chart_type(block)
    if chart_type is None:
        return ChartUpgradeResult("unupgradable", None, "unsupported_chart_type")
    if chart_type == "range":
        return ChartUpgradeResult("unupgradable", None, "legacy_range_values_are_ambiguous")

    key_fields = ("series_key", "x_key", "y_key")
    is_flat = (
        "data" in block and "rows" not in block and not any(key in block for key in key_fields)
    )
    is_long_form = (
        "rows" in block and "data" not in block and all(key in block for key in key_fields)
    )
    if not is_flat and not is_long_form:
        return ChartUpgradeResult("unupgradable", None, "unsupported_legacy_shape")

    raw_rows = block.get("rows" if is_long_form else "data")
    if not isinstance(raw_rows, list) or not raw_rows:
        return ChartUpgradeResult("unupgradable", None, "missing_legacy_rows")

    series = (
        _upgrade_long_form_chart_series(block, raw_rows)
        if is_long_form
        else _upgrade_flat_chart_series(raw_rows)
    )
    if series is None:
        shape = "long_form" if is_long_form else "flat"
        return ChartUpgradeResult("unupgradable", None, f"invalid_{shape}_rows")
    x_axis_type = _legacy_x_axis_type(series)

    upgraded = {key: value for key, value in block.items() if key not in _LEGACY_CHART_DATA_KEYS}
    upgraded.update(
        {
            "type": "chart",
            "spec_version": CHART_SPEC_VERSION,
            "chart_type": chart_type,
            "series": series,
            "x_axis": _upgraded_axis(block.get("x_axis"), default_type=x_axis_type),
            "y_axis": _upgraded_axis(block.get("y_axis"), default_type="linear"),
            "stack": block.get("stack") is True or chart_type == "stacked_bar",
        }
    )
    if normalize_chart(upgraded) is None:
        return ChartUpgradeResult("unupgradable", None, "canonical_validation_failed")
    return ChartUpgradeResult("upgraded", upgraded)


def upgrade_legacy_chart_payload(
    payload: Mapping[str, Any],
    *,
    max_nodes: int = 10_000,
    max_depth: int = 32,
) -> ChartPayloadUpgradeResult:
    """Upgrade nested chart blocks without partially rewriting oversized payloads."""

    nodes = 0
    upgraded_blocks = 0

    def visit_blocks(value: Any, depth: int) -> Any:
        nonlocal nodes, upgraded_blocks
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            raise ValueError("chart_payload_traversal_limit")
        if isinstance(value, list):
            return [visit_block(item, depth + 1) for item in value]
        return value

    def visit_block(value: Any, depth: int) -> Any:
        nonlocal nodes, upgraded_blocks
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            raise ValueError("chart_payload_traversal_limit")
        if not isinstance(value, Mapping):
            return value
        if value.get("type") == "chart":
            result = upgrade_legacy_chart_block(value)
            if result.status == "upgraded" and result.block is not None:
                upgraded_blocks += 1
                return result.block
            return dict(value)

        upgraded = dict(value)
        for key in _CHART_CHILD_BLOCK_KEYS:
            if key in value:
                upgraded[key] = visit_blocks(value[key], depth + 1)
        if value.get("type") in _CHART_ITEM_BACKED_BLOCK_TYPES and "items" in value:
            upgraded["items"] = visit_blocks(value["items"], depth + 1)
        return upgraded

    try:
        upgraded_payload = dict(payload)
        if "blocks" in payload:
            upgraded_payload["blocks"] = visit_blocks(payload["blocks"], 0)
        if isinstance(payload.get("pages"), list):
            upgraded_payload["pages"] = [
                {**page, "blocks": visit_blocks(page.get("blocks"), 0)}
                if isinstance(page, Mapping)
                else page
                for page in payload["pages"]
            ]
    except ValueError:
        return ChartPayloadUpgradeResult(dict(payload), 0, "chart_payload_traversal_limit")
    if not isinstance(upgraded_payload, dict):
        return ChartPayloadUpgradeResult(dict(payload), 0, "invalid_rich_payload")
    return ChartPayloadUpgradeResult(upgraded_payload, upgraded_blocks)


def rich_payload_has_noncanonical_chart(
    payload: Mapping[str, Any],
    *,
    max_nodes: int = 10_000,
    max_depth: int = 32,
) -> bool:
    """Return whether a payload contains a chart unsafe for canonical-only rendering."""

    nodes = 0

    def visit_blocks(value: Any, depth: int) -> bool:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            return True
        if isinstance(value, list):
            return any(visit_block(item, depth + 1) for item in value)
        return False

    def visit_block(value: Any, depth: int) -> bool:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            return True
        if not isinstance(value, Mapping):
            return False
        if value.get("type") == "chart":
            return normalize_chart(value) is None
        if any(visit_blocks(value.get(key), depth + 1) for key in _CHART_CHILD_BLOCK_KEYS):
            return True
        return value.get("type") in _CHART_ITEM_BACKED_BLOCK_TYPES and visit_blocks(
            value.get("items"), depth + 1
        )

    from cognis.rendering.rich_pages import rich_block_roots

    return any(visit_blocks(blocks, 0) for blocks, _path in rich_block_roots(dict(payload)))


def normalize_chart(
    block: Mapping[str, Any],
    number_format: Mapping[str, Any] | None = None,
    *,
    time_zone: str | None = None,
    plot_width: float = chart_time.DEFAULT_TIME_PLOT_WIDTH,
) -> ChartModel | None:
    """Parse the canonical ``cognis.chart.v1`` chart shape.

    ``number_format`` is the document default; the block's own overrides it.
    ``time_zone`` is the document timezone and ``plot_width`` the pixel width an
    ``auto`` time bucket interval divides the range by.
    """

    if block.get("type") != "chart" or block.get("spec_version") != CHART_SPEC_VERSION:
        return None
    chart_type = block.get("chart_type")
    if chart_type not in CANONICAL_CHART_TYPES:
        return None
    bucket = None
    if block.get("time_bucket") is not None:
        bucket = normalize_time_bucket(block["time_bucket"])
        if bucket is None or chart_type not in chart_time.TIME_BUCKET_CHART_TYPES:
            return None
    default_x: ChartAxisType = (
        "time" if bucket is not None or infers_time_axis(block) else "category"
    )
    x_axis = _normalize_axis(block.get("x_axis"), default_type=default_x)
    y_axis = _normalize_axis(block.get("y_axis"), default_type="linear")
    if x_axis is None or y_axis is None or (bucket is not None and x_axis.type != "time"):
        return None
    raw_series = block.get("series")
    if not isinstance(raw_series, list) or not raw_series:
        return None
    normalized_series = [
        (normalized, raw)
        for index, raw in enumerate(raw_series, start=1)
        if (
            normalized := _normalize_series(
                raw, index, x_axis.type, chart_type, keep_duplicates=bucket is not None
            )
        )
        is not None
    ]
    if not normalized_series:
        return None
    series = tuple(item for item, _ in normalized_series)
    zone_name = time_zone or "UTC"
    grid: tuple[ChartPoint, ...] | None = None
    if bucket is not None:
        aggregates = [
            (raw.get("aggregate") if isinstance(raw, Mapping) else None) or bucket.aggregate
            for _, raw in normalized_series
        ]
        if any(how not in chart_time.BUCKET_AGGREGATES for how in aggregates):
            return None
        series, grid = _bucket_series(
            series, bucket, aggregates, chart_time.time_zone(zone_name), plot_width
        )

    legend_position = block.get("legend_position", "bottom")
    palette_token = block.get("palette_token", "default")
    if legend_position not in CHART_LEGEND_POSITIONS or palette_token not in CHART_PALETTE_TOKENS:
        return None
    return ChartModel(
        grid=grid,
        time_fill=bucket.fill if bucket is not None else None,
        time_zone=zone_name,
        type="chart",
        spec_version=CHART_SPEC_VERSION,
        chart_type=chart_type,
        series=series,
        x_axis=x_axis,
        y_axis=y_axis,
        stack=block.get("stack") is True,
        legend_position=legend_position,
        palette_token=palette_token,
        source_ids=_text_tuple(block.get("source_ids")),
        source=_strict_optional_text(block.get("source")),
        source_url=_strict_optional_text(block.get("source_url")),
        observed_at=_strict_optional_text(block.get("observed_at")),
        description=_strict_optional_text(block.get("description")) or "Chart",
        number_format=resolve_number_format(number_format, block.get("number_format")),
        color_pins=tuple(sorted(color_pins(block.get("series_colors")).items())),
    )


METRIC_SPARKLINE_WIDTH = 240.0
"""Plot width of a metric sparkline in static exports; it divides an auto interval."""
METRIC_SPARKLINE_HEIGHT = 36.0
DEFAULT_CHART_WIDTH = 720.0
"""Width of a chart rendered without a known container, in CSS pixels."""

SparklineSegments = tuple[tuple[tuple[float, float], ...], ...]


def metric_sparkline_chart(block: Mapping[str, Any]) -> dict[str, Any] | None:
    """The sparkline chart a metric's ``sparkline`` points and ``sparkline_time_bucket``
    describe, or ``None`` without points."""

    points = block.get("sparkline")
    if not isinstance(points, list) or not points:
        return None
    chart: dict[str, Any] = {
        "type": "chart",
        "spec_version": CHART_SPEC_VERSION,
        "chart_type": "sparkline",
        "series": [{"label": "sparkline", "points": points}],
    }
    if block.get("sparkline_time_bucket") is not None:
        chart["time_bucket"] = block["sparkline_time_bucket"]
    return chart


def metric_sparkline(
    block: Mapping[str, Any],
    *,
    time_zone: str | None = None,
    plot_width: float = METRIC_SPARKLINE_WIDTH,
) -> SparklineSegments:
    """A metric's sparkline as line segments in the unit square, y pointing up.

    Points reuse the chart time axis and ``time_bucket``: on a time axis x is
    proportional to time, otherwise points are evenly spaced. The y range is the
    data's own min to max. Only an empty bucket of ``fill: null`` breaks the line.
    Mirrors ``metricSparkline`` in ``ui/src/lib/rich-data.ts``.
    """

    chart = metric_sparkline_chart(block)
    model = normalize_chart(chart, time_zone=time_zone, plot_width=plot_width) if chart else None
    if model is None or not model.series:
        return ()
    series = model.series[0]
    if model.grid is not None:
        by_start = {point.t: point for point in series.points}
        points: list[tuple[float, float | None]] = [
            (
                cell.t or 0.0,
                _trend_value(by_start[cell.t].y) if cell.t in by_start else None,
            )
            for cell in model.grid
        ]
    else:
        points = [
            ((point.t or 0.0) if model.time_axis else float(index), _trend_value(point.y))
            for index, point in enumerate(series.points)
        ]
    values = [value for _, value in points if value is not None]
    if not values:
        return ()
    x_low, x_high = points[0][0], points[-1][0]
    y_low, y_high = min(values), max(values)
    segments: list[list[tuple[float, float]]] = [[]]
    for x, value in points:
        if value is None:
            if segments[-1]:
                segments.append([])
            continue
        segments[-1].append(
            (
                (x - x_low) / (x_high - x_low) if x_high > x_low else 0.5,
                (value - y_low) / (y_high - y_low) if y_high > y_low else 0.5,
            )
        )
    return tuple(tuple(segment) for segment in segments if segment)


def render_metric_sparkline_svg(segments: SparklineSegments, color: str) -> str:
    """Static SVG of a metric sparkline: a line over a faint area, full card width.

    ``color`` is a presentation attribute: WeasyPrint resolves no CSS inside inline SVG.
    """

    paint = html.escape(color, quote=True)

    if not segments:
        return ""
    width, height, pad = METRIC_SPARKLINE_WIDTH, METRIC_SPARKLINE_HEIGHT, 2.0

    def at(x: float, y: float) -> str:
        return f"{x * width:.2f},{pad + (1 - y) * (height - 2 * pad):.2f}"

    parts = []
    for segment in segments:
        line = " ".join(at(x, y) for x, y in segment)
        if len(segment) == 1:
            x, y = at(*segment[0]).split(",")
            parts.append(
                f'<circle cx="{x}" cy="{y}" r="2" class="metric-sparkline-point" fill="{paint}"/>'
            )
            continue
        area = f"{segment[0][0] * width:.2f},{height:.2f} {line} {segment[-1][0] * width:.2f},{height:.2f}"
        parts.append(
            f'<polygon class="metric-sparkline-area" points="{area}" '
            f'fill="{paint}" fill-opacity="0.14"/>'
        )
        parts.append(
            f'<polyline class="metric-sparkline-line" points="{line}" fill="none" '
            f'stroke="{paint}" stroke-width="1.5" stroke-linejoin="round"/>'
        )
    return (
        f'<svg class="metric-sparkline" viewBox="0 0 {width:g} {height:g}" width="100%" '
        f'height="{height:g}" preserveAspectRatio="none" aria-hidden="true">{"".join(parts)}</svg>'
    )


def normalize_time_bucket(value: Any) -> chart_time.TimeBucket | None:
    """Parse a chart's ``time_bucket``; None when any field is invalid."""

    if not isinstance(value, Mapping) or set(value) - {"interval", "aggregate", "fill"}:
        return None
    interval = value.get("interval")
    aggregate = value.get("aggregate")
    fill = value.get("fill")
    spec = chart_time.parse_interval(interval if isinstance(interval, str) else "auto")
    if (
        spec is None
        or (interval is not None and not isinstance(interval, str))
        or (aggregate is not None and aggregate not in chart_time.BUCKET_AGGREGATES)
        or (fill is not None and fill not in chart_time.BUCKET_FILLS)
    ):
        return None
    return chart_time.TimeBucket(
        interval=spec,
        aggregate=aggregate or chart_time.DEFAULT_BUCKET_AGGREGATE,
        fill=fill or chart_time.DEFAULT_BUCKET_FILL,
    )


def infers_time_axis(block: Mapping[str, Any]) -> bool:
    """Whether a line, area or sparkline chart without an x-axis type has only ISO
    date or datetime x values, which makes its x-axis a time axis."""

    x_axis = block.get("x_axis")
    if isinstance(x_axis, Mapping) and x_axis.get("type") is not None:
        return False
    if block.get("chart_type") not in chart_time.TIME_AXIS_CHART_TYPES:
        return False
    raw_series = block.get("series")
    if not isinstance(raw_series, list):
        return False
    values = [
        point.get("x")
        for series in raw_series
        if isinstance(series, Mapping) and isinstance(series.get("points"), list)
        for point in series["points"]
        if isinstance(point, Mapping)
    ]
    return bool(values) and all(
        isinstance(value, str) and chart_time.parse_time(value) is not None for value in values
    )


def _bucket_series(
    series: tuple[ChartSeries, ...],
    bucket: chart_time.TimeBucket,
    aggregates: Sequence[chart_time.BucketAggregate],
    zone: tzinfo,
    plot_width: float,
) -> tuple[tuple[ChartSeries, ...], tuple[ChartPoint, ...] | None]:
    """Aggregate every series into the chart's buckets; return them and the full
    bucket grid of a null or zero fill."""

    instants = [point.t for item in series for point in item.points if point.t is not None]
    low, high = min(instants), max(instants)
    interval = chart_time.resolve_interval(bucket.interval, low, high, plot_width)
    starts = chart_time.bucket_grid(low, high, interval, zone) if bucket.fill != "connect" else ()

    # Every series of a filled grid shares the same buckets; label each one once.
    keys: dict[float, tuple[str, float]] = {}

    def bucket_point(start: float, value: float) -> ChartPoint:
        key = keys.get(start)
        if key is None:
            key = keys[start] = (
                chart_time.bucket_label(start, interval, zone),
                chart_time.key_instant(start, interval, zone),
            )
        return ChartPoint(x=key[0], y=value, label=None, t=key[1])

    grid = tuple(bucket_point(start, 0.0) for start in starts)
    bucketed: list[ChartSeries] = []
    for item, how in zip(series, aggregates, strict=True):
        values = chart_time.bucket_series(
            [(point.t, _trend_value(point.y)) for point in item.points if point.t is not None],
            interval,
            how,
            zone,
        )
        if bucket.fill == "zero":
            values = {start: values.get(start, 0.0) for start in starts}
        points = tuple(bucket_point(start, value) for start, value in sorted(values.items()))
        bucketed.append(replace(item, points=points))
    return tuple(bucketed), grid or None


def chart_color_names(model: ChartModel) -> tuple[str, ...]:
    """Names that take colours: donut categories, otherwise series labels."""
    if model.kind == "donut":
        return model.labels
    return tuple(series.label for series in model.series)


def document_series_colors(
    payload: Mapping[str, Any], evaluated: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, SeriesColor]:
    """Document-wide colour of every chart series and donut category key.

    Keys pinned in ``chart_colors`` keep their pin. Literal series of every page
    share the palette; each key that only evaluation produced (``evaluated``
    holds block fields by evaluation address) is assigned on its own around
    them, so no key depends on which page or params were evaluated.
    """
    from cognis.rendering.rich_pages import rich_block_roots

    literal: list[str] = []
    produced: list[str] = []

    def names(block: Mapping[str, Any]) -> list[str]:
        model = normalize_chart(block)
        return [series_key(name) for name in chart_color_names(model)] if model else []

    def visit(items: Any, path: str) -> None:
        if not isinstance(items, list):
            return
        for index, block in enumerate(items):
            if not isinstance(block, Mapping):
                continue
            address = f"{path}[{index}]"
            if block.get("type") == "chart":
                literal.extend(names(block))
                fields = (evaluated or {}).get(address)
                if fields:
                    produced.extend(names({**block, **fields}))
            for key in _CHART_CHILD_BLOCK_KEYS + ("items",):
                visit(block.get(key), f"{address}.{key}")

    for blocks, root in rich_block_roots(dict(payload)):
        visit(blocks, root)
    return assign_document_colors(color_pins(payload.get("chart_colors")), literal, produced)


def chart_colors(
    model: ChartModel, document: Mapping[str, SeriesColor] | None = None
) -> tuple[str, ...]:
    """Static colour per entry of ``chart_color_names``, from the document map."""
    return static_chart_colors(
        chart_color_names(model),
        model.palette_token,
        document or {},
        dict(model.color_pins),
        donut=model.kind == "donut",
    )


def _legacy_chart_type(block: Mapping[str, Any]) -> ChartType | None:
    raw_type = block.get("chart_type", block.get("variant", "line"))
    if not isinstance(raw_type, str):
        return None
    return _LEGACY_CHART_TYPE_ALIASES.get(raw_type.strip().lower())


def _upgrade_flat_chart_series(raw_rows: list[Any]) -> list[dict[str, Any]] | None:
    points: list[dict[str, Any]] = []
    seen_x: set[str] = set()
    for row in raw_rows:
        if not isinstance(row, Mapping):
            return None
        x = _strict_optional_text(row.get("label"))
        y = _finite_number(row.get("value"))
        if x is None or y is None or x in seen_x:
            return None
        seen_x.add(x)
        points.append({"x": x, "y": y})
    return [{"id": "value", "label": "Value", "points": points}] if points else None


def _upgrade_long_form_chart_series(
    block: Mapping[str, Any],
    raw_rows: list[Any],
) -> list[dict[str, Any]] | None:
    series_key = _strict_optional_text(block.get("series_key")) or "series"
    x_key = _strict_optional_text(block.get("x_key")) or "date"
    y_key = _strict_optional_text(block.get("y_key")) or "value"
    grouped: dict[str, list[dict[str, Any]]] = {}
    seen_points: set[tuple[str, str]] = set()
    for row in raw_rows:
        if not isinstance(row, Mapping):
            return None
        series_label = _strict_optional_text(row.get(series_key))
        x = _strict_optional_text(row.get(x_key))
        y = _finite_number(row.get(y_key))
        if series_label is None or x is None or y is None:
            return None
        point_key = (series_label, x)
        if point_key in seen_points:
            return None
        seen_points.add(point_key)
        grouped.setdefault(series_label, []).append({"x": x, "y": y})
    if not grouped:
        return None
    used_ids: set[str] = set()
    return [
        {
            "id": _legacy_series_id(label, index, used_ids),
            "label": label,
            "points": points,
        }
        for index, (label, points) in enumerate(grouped.items(), start=1)
    ]


def _legacy_series_id(label: str, index: int, used_ids: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or f"series-{index}"
    candidate = base
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


def _legacy_x_axis_type(series: list[dict[str, Any]]) -> ChartAxisType:
    values = [
        point.get("x")
        for item in series
        for point in item.get("points", [])
        if isinstance(point, Mapping)
    ]
    if values and all(
        isinstance(value, str) and chart_time.parse_time(value) is not None for value in values
    ):
        return "time"
    return "category"


def _upgraded_axis(value: Any, *, default_type: ChartAxisType) -> dict[str, Any]:
    axis: dict[str, Any] = {"type": default_type}
    if not isinstance(value, Mapping):
        return axis
    for key in ("label", "unit"):
        if (text_value := _strict_optional_text(value.get(key))) is not None:
            axis[key] = text_value
    for key in ("min", "max"):
        if (number := _finite_number(value.get(key))) is not None:
            axis[key] = number
    return axis


def render_chart_svg(
    model: ChartModel,
    *,
    width: float = DEFAULT_CHART_WIDTH,
    height: float | None = None,
    font_family: str | None = None,
    series_colors: Mapping[str, SeriesColor] | None = None,
) -> str:
    """Render canonical, deterministic SVG without browser-only dependencies.

    ``width`` is the CSS pixel width the chart is laid out in, so one SVG unit is one
    pixel and axis and legend text keep their 11-12px size in narrow columns.
    ``height`` is the base height before legend rows are added (the kind's default
    when omitted).
    ``font_family`` becomes a presentation attribute of the SVG: WeasyPrint does not
    inherit the document font into inline SVG, and browser CSS still overrides it.
    ``series_colors`` is the document's ``document_series_colors`` map.
    """

    colors = chart_colors(model, series_colors)
    if model.kind == "progress":
        return _render_progress_svg(model, font_family, colors, width, height)
    if model.kind == "donut":
        return _render_donut_svg(model, font_family, colors, width, height)

    low, high, step = _chart_y_domain(model)
    ticks = _y_ticks(model, low, high, step)
    tick_labels = _fit_tick_labels(
        model,
        tuple(chart_value_text(model, None, tick, compact=True) for tick in ticks),
        width,
    )
    layout = _chart_layout(model, tick_labels, width, height)
    x_values = _x_coordinates(model, layout)

    # Near the float limit the span itself overflows; halving every term keeps it finite.
    # (Halving always would underflow subnormal ranges instead.)
    scale = 1.0 if math.isfinite(high - low) else 0.5

    def y_at(value: float) -> float:
        fraction = (high * scale - value * scale) / (high * scale - low * scale)
        return layout.top + layout.plot_height * fraction

    parts = _svg_start(model, layout.width, layout.height, colors, font_family)
    if model.kind != "sparkline":
        _append_axes(parts, model, layout, zip(ticks, tick_labels, strict=True), x_values, y_at)

    if model.kind in {"bar", "grouped_bar"}:
        _append_grouped_bars(parts, model, layout, x_values, y_at, low, high, colors)
    elif model.kind == "stacked_bar":
        _append_stacked_bars(parts, model, layout, x_values, y_at, low, high, colors)
    elif model.kind == "range":
        _append_ranges(parts, model, x_values, y_at, colors)
    else:
        _append_lines(parts, model, x_values, y_at, low, high, colors)

    _append_legend(parts, model, layout, colors)
    parts.append("</svg>")
    return "".join(parts)


@dataclass(frozen=True, slots=True)
class _ChartLayout:
    width: float
    height: float
    left: float
    right: float
    top: float
    bottom: float
    legend_rows: tuple[tuple[int, ...], ...]
    legend_column_width: float
    legend_position: str
    legend_hidden: int = 0

    @property
    def plot_width(self) -> float:
        return self.width - self.left - self.right

    @property
    def plot_height(self) -> float:
        return self.height - self.top - self.bottom


@dataclass(frozen=True, slots=True)
class _LegendEntry:
    id: str
    label: str
    color_index: int
    point: bool = False


def _legend_entries(model: ChartModel) -> tuple[_LegendEntry, ...]:
    if model.kind == "donut":
        return tuple(
            _LegendEntry(label, label, index, point=True)
            for index, label in enumerate(model.labels)
        )
    return tuple(
        _LegendEntry(series.id, series.label, index) for index, series in enumerate(model.series)
    )


# Glyph advances of 12px axis text, in SVG units. Digits, punctuation and lowercase other
# than m/w in the document typefaces (Inter, Archivo) stay under 0.6em; m, w, capitals and
# other wide glyphs stay under 1em, so labels never overrun the margin.
_AXIS_CHAR_WIDTH = 7.2
_AXIS_WIDE_CHAR_WIDTH = 12.0
_Y_TITLE_SPACE = 28.0
_Y_TICK_GAP = 9.0


# Narrower charts put a right legend below the plot.
_RIGHT_LEGEND_MIN_WIDTH = 480.0
_LEGEND_INSET = 12.0
_MAX_LEGEND_ROWS = 12

# The y-axis never takes more than this share of the width; longer ticks are shortened.
_MAX_Y_AXIS_SHARE = 0.35
_MIN_Y_AXIS_WIDTH = 100.0


def _axis_char_width(char: str) -> float:
    narrow = char.isascii() and not char.isupper() and char not in "@%&mw"
    return _AXIS_CHAR_WIDTH if narrow or char in "\u00a0…" else _AXIS_WIDE_CHAR_WIDTH


def _axis_text_width(text: str) -> float:
    return sum(_axis_char_width(char) for char in text)


def _y_title_space(model: ChartModel) -> float:
    return _Y_TITLE_SPACE if _axis_title(model.y_axis, value_axis=True) else 4.0


def _fit_tick_labels(model: ChartModel, labels: tuple[str, ...], width: float) -> tuple[str, ...]:
    """Shorten tick labels that would not fit the widest y-axis; the data table keeps
    the full values."""

    # Narrow charts still keep room for a short number such as "1 500" or "104 km".
    room = max(width * _MAX_Y_AXIS_SHARE, _MIN_Y_AXIS_WIDTH) - _y_title_space(model) - _Y_TICK_GAP
    return tuple(_shorten_to_width(label, room) for label in labels)


def _shorten_to_width(label: str, room: float) -> str:
    if _axis_text_width(label) <= room:
        return label
    room -= _axis_char_width("…")
    kept = ""
    for char in label:
        if _axis_text_width(kept + char) > room:
            break
        kept += char
    return kept + "…"


def _chart_layout(
    model: ChartModel,
    tick_labels: Sequence[str] = (),
    width: float = DEFAULT_CHART_WIDTH,
    height: float | None = None,
) -> _ChartLayout:
    compact = model.kind in {"sparkline", "progress"}
    if height is None:
        height = 180.0 if compact else 340.0
    # Narrow charts keep a smaller gutter; measured tick labels still widen it below.
    left = min(76.0, width * 0.12) if not compact else 24.0
    if tick_labels:
        # Room for the longest formatted tick, plus the rotated y-axis title when there is one.
        longest = max(_axis_text_width(label) for label in tick_labels)
        left = max(left, _y_title_space(model) + longest + _Y_TICK_GAP)
    right = 24.0
    top = 24.0
    bottom = 62.0 if not compact else 20.0
    rows: tuple[tuple[int, ...], ...] = ()
    hidden = 0
    column_width = 0.0
    legend_entries = _legend_entries(model)
    legend_position = model.legend_position
    if legend_position == "right" and (
        width < _RIGHT_LEGEND_MIN_WIDTH or len(legend_entries) > 2 * _MAX_LEGEND_ROWS
    ):
        # A side legend would squeeze a narrow plot (the viewer also moves it below),
        # and a very long one would make the chart taller than a page; the bottom
        # legend caps its rows.
        legend_position = "bottom"
    if legend_position in {"top", "bottom"}:
        # Rows may use the full chart width, so narrow charts do not stack one item per row.
        rows = _legend_rows(legend_entries, width - 2 * _LEGEND_INSET)
        if len(rows) > _MAX_LEGEND_ROWS:
            # The data table lists every entry; the legend ends with a "+N" count so
            # the chart still fits a printed page at full size.
            hidden = sum(len(row) for row in rows[_MAX_LEGEND_ROWS - 1 :])
            rows = rows[: _MAX_LEGEND_ROWS - 1]
        legend_height = (len(rows) + (1 if hidden else 0)) * 24.0
        minimum_plot_height = 80.0 if compact else min(150.0, height / 2)
        available_plot_height = height - top - bottom - legend_height - 8.0
        height += max(0.0, minimum_plot_height - available_plot_height)
        if legend_position == "top":
            top += legend_height + 8.0
        else:
            bottom += legend_height + 8.0
    elif legend_position == "right":
        default_rows = max(1, int((height - top - bottom) // 24))
        column_count = min(2, max(1, math.ceil(len(legend_entries) / default_rows)))
        max_rows = math.ceil(len(legend_entries) / column_count)
        height = max(height, top + bottom + max_rows * 24.0)
        rows = tuple(
            tuple(range(start, min(start + max_rows, len(legend_entries))))
            for start in range(0, len(legend_entries), max_rows)
        )
        column_width = min(
            max((_legend_item_width(entry.label) for entry in legend_entries), default=0.0),
            width / 3,
        )
        right += len(rows) * column_width + 12.0
    return _ChartLayout(
        width, height, left, right, top, bottom, rows, column_width, legend_position, hidden
    )


def _legend_rows(
    entries: tuple[_LegendEntry, ...],
    available_width: float,
) -> tuple[tuple[int, ...], ...]:
    rows: list[list[int]] = [[]]
    used = 0.0
    for index, entry in enumerate(entries):
        item_width = _legend_item_width(entry.label)
        if rows[-1] and used + item_width > available_width:
            rows.append([])
            used = 0.0
        rows[-1].append(index)
        used += item_width
    return tuple(tuple(row) for row in rows if row)


def _legend_item_width(label: str) -> float:
    return 34.0 + min(24, len(label)) * 7.0


def _chart_digest(model: ChartModel, colors: Sequence[str]) -> str:
    # Gradient IDs are document-global: equal charts share them only with equal colours.
    identity = (
        f"{model.kind}:{model.description}:"
        + "|".join(series.id for series in model.series)
        + ":"
        + "|".join(colors)
    )
    return hashlib.sha256(identity.encode()).hexdigest()[:10]


def _svg_start(
    model: ChartModel,
    width: float,
    height: float,
    colors: tuple[str, ...],
    font_family: str | None,
) -> list[str]:
    title = html.escape(model.description)
    digest = _chart_digest(model, colors)
    font = (
        f'font-family="{html.escape(font_family, quote=True)}" font-size="12" '
        if font_family
        else ""
    )
    parts = [
        f'<svg class="chart-svg chart-{model.kind} palette-{model.palette_token}" {font}'
        # Explicit width/height (in addition to viewBox) are required for
        # WeasyPrint to compute a correct, consistent coordinate transform
        # for this SVG's PDF/print rendering -- without them, WeasyPrint
        # has been observed to render <text> axis labels using a different
        # (or no) scale/position transform than the <line>/<path> geometry,
        # so labels spill out as loose sequential text above the chart
        # instead of sitting at their intended x/y coordinates. `.chart-svg`
        # sets `width: 100%` in CSS, which takes precedence over these
        # attributes in every browser and in WeasyPrint alike, so this does
        # not change on-screen/web rendering at all.
        f'width="{width:g}" height="{height:g}" '
        f'viewBox="0 0 {width:g} {height:g}" role="img" '
        f'aria-label="{html.escape(model.description, quote=True)}">',
        f"<title>{title}</title><desc>{title}</desc><defs>",
    ]
    for index, color in enumerate(colors, start=1):
        parts.append(
            f'<linearGradient id="chart-{digest}-gradient-{index}" x1="0" y1="0" '
            'x2="0" y2="1" gradientUnits="objectBoundingBox">'
            f'<stop offset="0%" stop-color="{color}" stop-opacity="0.86"/>'
            f'<stop offset="100%" stop-color="{color}" stop-opacity="0.28"/>'
            "</linearGradient>"
        )
    parts.append("</defs>")
    return parts


def _gradient_id(model: ChartModel, colors: Sequence[str], index: int) -> str:
    return f"chart-{_chart_digest(model, colors)}-gradient-{index + 1}"


def _chart_y_domain(model: ChartModel) -> tuple[float, float, float]:
    """Return the y domain and its gridline step; open ends are rounded out to the step."""

    values = [
        value for series in model.series for point in series.points for value in _y_values(point.y)
    ]
    if model.kind == "stacked_bar":
        positive = {group: [0.0] * len(model.labels) for group in _stack_groups(model)}
        negative = {group: [0.0] * len(model.labels) for group in _stack_groups(model)}
        for series in model.series:
            group = series.stack or "default"
            for index, value in enumerate(_series_values(model, series)):
                if value is not None:
                    (positive if value >= 0 else negative)[group][index] += value
        values.extend(value for totals in positive.values() for value in totals)
        values.extend(value for totals in negative.values() for value in totals)
    low, high = min(values), max(values)
    if model.kind in {"bar", "grouped_bar", "stacked_bar", "area"}:
        low, high = min(0.0, low), max(0.0, high)
    if model.y_axis.min is not None:
        low = model.y_axis.min
    if model.y_axis.max is not None:
        high = model.y_axis.max
    if low >= high:
        if model.y_axis.min is not None and model.y_axis.max is None:
            high = low + (abs(low) * 0.1 or 1.0)
        elif model.y_axis.max is not None and model.y_axis.min is None:
            low = high - (abs(high) * 0.1 or 1.0)
        else:
            center = (low + high) / 2
            padding = abs(center) * 0.1 or 1.0
            low, high = center - padding, center + padding
    elif (
        model.y_axis.min is None
        and model.y_axis.max is None
        and model.kind
        in {
            "line",
            "sparkline",
            "range",
        }
    ):
        padding = (high - low) * 0.08
        # Padding past the float limit would make the domain infinite; clamp it there.
        low = max(low - padding, -sys.float_info.max)
        high = min(high + padding, sys.float_info.max)
        if min(values) >= 0:
            low = max(0.0, low)
    # One step for the domain and its ticks, so rounding the ends never changes the spacing.
    step = _nice_step((high - low) / 4)
    if model.kind != "sparkline":
        rounded_low = low if model.y_axis.min is not None else _round_to_step(low, step, math.floor)
        rounded_high = (
            high if model.y_axis.max is not None else _round_to_step(high, step, math.ceil)
        )
        # A range below float resolution can round to nothing; it keeps its exact ends.
        if rounded_low < rounded_high:
            low, high = rounded_low, rounded_high
    return low, high, step


def _round_to_step(value: float, step: float, direction: Callable[[float], int]) -> float:
    """Round ``value`` out to a multiple of ``step``; near the float limits, where the
    multiple would overflow, the value stays as it is."""

    multiples = value / step + (1e-9 if direction is math.floor else -1e-9)
    if not math.isfinite(multiples):
        return value
    rounded = direction(multiples) * step
    return rounded if math.isfinite(rounded) else value


def _nice_step(raw: float) -> float:
    """The smallest 1, 2, 2.5 or 5 times a power of ten that is at least ``raw``."""

    if raw <= 0 or not math.isfinite(raw):
        return 1.0
    magnitude = 10.0 ** math.floor(math.log10(raw))
    if magnitude == 0:
        # The power of ten underflows below the smallest subnormal float.
        return raw
    for factor in (1.0, 2.0, 2.5, 5.0, 10.0):
        if raw <= factor * magnitude * (1 + 1e-9):
            return factor * magnitude
    return 10 * magnitude


def _y_ticks(model: ChartModel, low: float, high: float, step: float) -> tuple[float, ...]:
    """Gridline values: multiples of ``step`` inside the domain, plus both domain ends.

    An authored bound that is not a multiple replaces the round ticks too close to it.
    """

    if model.kind == "sparkline":
        return ()
    if not (high - low) / step <= 20:
        # The step could not be scaled to the range (it overflows); label only the ends.
        return (low, high)
    first = math.ceil(low / step - 1e-9)
    last = math.floor(high / step + 1e-9)
    # Rounding to the step's precision keeps 3 * 0.1 from printing as 0.30000000000000004.
    digits = max(0, 2 - math.floor(math.log10(step)))
    ticks = [round(index * step, digits) for index in range(first, last + 1)]
    for bound in (low, high):
        if all(abs(bound - tick) > step * 1e-6 for tick in ticks):
            ticks = [tick for tick in ticks if abs(bound - tick) >= step * 0.4]
            ticks.append(bound)
    return tuple(sorted(ticks))


def _x_coordinates(model: ChartModel, layout: _ChartLayout) -> tuple[float, ...]:
    points = _ordered_points(model)
    if not points:
        return ()
    if model.time_axis:
        x_at = _time_scale(model, layout)[2]
        return tuple(x_at(point.t or 0.0) for point in points)
    inset = layout.plot_width / max(2.0, len(points) * 2.0)
    start = layout.left + inset
    end = layout.left + layout.plot_width - inset
    if model.x_axis.type == "linear":
        values = [float(point.x) for point in points]
    elif model.x_axis.type == "time":
        values = [(point.t or 0.0) / 1000 for point in points]
    else:
        values = [float(index) for index in range(len(points))]
    low = model.x_axis.min if model.x_axis.min is not None else min(values)
    high = model.x_axis.max if model.x_axis.max is not None else max(values)
    if low >= high:
        return tuple((start + end) / 2 for _ in values)
    return tuple(start + (end - start) * (value - low) / (high - low) for value in values)


_HALF_DAY_MS = 43_200_000.0


def _time_scale(
    model: ChartModel, layout: _ChartLayout
) -> tuple[float, float, Callable[[float], float], float]:
    """Time domain in epoch ms, its x mapping and the mapped width of a time axis.

    The domain spans the points; a single instant gets half a day on either side.
    """

    points = _ordered_points(model)
    instants = [point.t or 0.0 for point in points]
    low, high = min(instants), max(instants)
    if low >= high:
        low, high = low - _HALF_DAY_MS, high + _HALF_DAY_MS
    inset = layout.plot_width / max(2.0, len(points) * 2.0)
    start = layout.left + inset
    end = layout.left + layout.plot_width - inset

    def x_at(instant: float) -> float:
        return start + (end - start) * (instant - low) / (high - low)

    return low, high, x_at, end - start


def _axis_title(axis: ChartAxis, *, value_axis: bool = False) -> str:
    # A value axis carries its unit in every formatted tick, so its title is the label only.
    if value_axis:
        return axis.label or ""
    if axis.label and axis.unit:
        return f"{axis.label} ({axis.unit})"
    return axis.label or axis.unit or ""


def _append_axes(
    parts: list[str],
    model: ChartModel,
    layout: _ChartLayout,
    ticks: Iterable[tuple[float, str]],
    x_values: tuple[float, ...],
    y_at: Callable[[float], float],
) -> None:
    for tick_value, tick_label in ticks:
        y = y_at(tick_value)
        parts.append(
            f'<line class="chart-gridline" x1="{layout.left:g}" y1="{y:.2f}" '
            f'x2="{layout.width - layout.right:g}" y2="{y:.2f}"/>'
            f'<text class="chart-axis-label" x="{layout.left - _Y_TICK_GAP:g}" y="{y + 4:.2f}" '
            f'text-anchor="end">{html.escape(tick_label)}</text>'
        )
    if model.time_axis:
        _append_time_ticks(parts, model, layout)
    else:
        _append_category_ticks(parts, model, layout, x_values)
    x_title = _axis_title(model.x_axis)
    if x_title:
        parts.append(
            f'<text class="chart-axis-title chart-axis-title-x" '
            f'x="{layout.left + layout.plot_width / 2:.2f}" '
            f'y="{layout.top + layout.plot_height + 46:.2f}" text-anchor="middle">'
            f"{html.escape(x_title)}</text>"
        )
    y_title = _axis_title(model.y_axis, value_axis=True)
    if y_title:
        center = layout.top + layout.plot_height / 2
        parts.append(
            f'<text class="chart-axis-title chart-axis-title-y" x="16" y="{center:.2f}" '
            f'text-anchor="middle" transform="rotate(-90 16 {center:.2f})">'
            f"{html.escape(y_title)}</text>"
        )


def _append_time_ticks(parts: list[str], model: ChartModel, layout: _ChartLayout) -> None:
    low, high, x_at, width = _time_scale(model, layout)
    zone = chart_time.time_zone(model.time_zone)
    ticks, labels = chart_time.time_ticks(low, high, width, zone, model.number_format.locale)
    for tick, label in zip(ticks, labels, strict=True):
        x = x_at(tick)
        parts.append(
            f'<line class="chart-gridline chart-gridline-x" x1="{x:.2f}" y1="{layout.top:g}" '
            f'x2="{x:.2f}" y2="{layout.top + layout.plot_height:.2f}"/>'
            f'<text class="chart-axis-label" x="{_label_x(x, label, layout):.2f}" '
            f'y="{layout.top + layout.plot_height + 22:.2f}" text-anchor="middle">'
            f"{html.escape(label)}</text>"
        )


# Room between category labels, as the viewer's Chart.js autoSkipPadding.
_CATEGORY_LABEL_PADDING = 10.0


def _append_category_ticks(
    parts: list[str], model: ChartModel, layout: _ChartLayout, x_values: tuple[float, ...]
) -> None:
    # Show every label that fits, skipping a regular step otherwise, like the
    # viewer's Chart.js autoSkip.
    widest = max((min(len(label), 18) * 6.5 for label in model.labels), default=0.0)
    slot = layout.plot_width / max(1, len(model.labels))
    label_step = max(1, math.ceil((widest + _CATEGORY_LABEL_PADDING) / slot))
    selected: list[tuple[int, float, float]] = []
    for index, (label, x) in enumerate(zip(model.labels, x_values, strict=True)):
        # Categorical dates retain their authored, evenly spaced positions.
        # Suppress labels that would collide, without altering the data path.
        if index % label_step != 0 and index != len(model.labels) - 1:
            continue
        half_width = min(len(label), 18) * 3.25
        if (
            selected
            and x - half_width < selected[-1][1] + selected[-1][2] + _CATEGORY_LABEL_PADDING
        ):
            if index != len(model.labels) - 1:
                continue
            selected.pop()  # Reserve the last timestamp over a nearby intermediate label.
        selected.append((index, x, half_width))
    for index, x, _ in selected:
        label = model.labels[index][:18]
        parts.append(
            f'<text class="chart-axis-label" x="{_label_x(x, label, layout):.2f}" '
            f'y="{layout.top + layout.plot_height + 22:.2f}" text-anchor="middle">'
            f"{html.escape(label)}</text>"
        )


def _label_x(x: float, label: str, layout: _ChartLayout) -> float:
    """Centre of an x-axis label, moved inward so it never crosses the SVG edge."""

    half = _axis_text_width(label) / 2
    return min(max(x, half), max(half, layout.width - half))


def _append_grouped_bars(
    parts: list[str],
    model: ChartModel,
    layout: _ChartLayout,
    x_values: tuple[float, ...],
    y_at: Callable[[float], float],
    low: float,
    high: float,
    colors: tuple[str, ...],
) -> None:
    group_width = layout.plot_width / max(1, len(x_values)) * 0.68
    bar_width = group_width / max(1, len(model.series))
    baseline = y_at(min(high, max(low, 0.0)))
    for series_index, series in enumerate(model.series):
        for index, value in enumerate(_series_values(model, series)):
            # A zero bar draws nothing; the minimum height below only keeps tiny
            # non-zero values visible.
            if not value:
                continue
            value_y = y_at(min(high, max(low, value)))
            x = x_values[index] - group_width / 2 + series_index * bar_width
            parts.append(
                f'<rect class="chart-bar chart-series-{series_index % 6 + 1}" '
                f'data-series="{html.escape(series.id, quote=True)}" x="{x + 1:.2f}" '
                f'y="{min(value_y, baseline):.2f}" width="{max(1.0, bar_width - 2):.2f}" '
                f'height="{max(0.75, abs(baseline - value_y)):.2f}" '
                f'fill="{colors[series_index % len(colors)]}"/>'
            )


def _append_stacked_bars(
    parts: list[str],
    model: ChartModel,
    layout: _ChartLayout,
    x_values: tuple[float, ...],
    y_at: Callable[[float], float],
    low: float,
    high: float,
    colors: tuple[str, ...],
) -> None:
    groups = _stack_groups(model)
    group_width = layout.plot_width / max(1, len(x_values)) * 0.68
    bar_width = group_width / len(groups)
    positive = {group: [0.0] * len(x_values) for group in groups}
    negative = {group: [0.0] * len(x_values) for group in groups}
    for series_index, series in enumerate(model.series):
        group = series.stack or "default"
        group_index = groups.index(group)
        for index, value in enumerate(_series_values(model, series)):
            # A zero segment draws nothing; the minimum height below only keeps
            # tiny non-zero segments visible.
            if not value:
                continue
            start = positive[group][index] if value >= 0 else negative[group][index]
            end = start + value
            if value >= 0:
                positive[group][index] = end
            else:
                negative[group][index] = end
            start_y = y_at(min(high, max(low, start)))
            end_y = y_at(min(high, max(low, end)))
            x = x_values[index] - group_width / 2 + group_index * bar_width
            parts.append(
                f'<rect class="chart-bar chart-stack-segment chart-series-{series_index % 6 + 1}" '
                f'data-series="{html.escape(series.id, quote=True)}" '
                f'data-stack="{html.escape(group, quote=True)}" '
                f'data-stack-start="{start:g}" data-stack-end="{end:g}" '
                f'x="{x + 1:.2f}" y="{min(start_y, end_y):.2f}" '
                f'width="{max(1.0, bar_width - 2):.2f}" '
                f'height="{max(0.75, abs(start_y - end_y)):.2f}" '
                f'fill="{colors[series_index % len(colors)]}"/>'
            )


def _stack_groups(model: ChartModel) -> tuple[str, ...]:
    return tuple(dict.fromkeys(series.stack or "default" for series in model.series))


def _append_lines(
    parts: list[str],
    model: ChartModel,
    x_values: tuple[float, ...],
    y_at: Callable[[float], float],
    low: float,
    high: float,
    colors: tuple[str, ...],
) -> None:
    baseline = y_at(min(high, max(low, 0.0)))
    # On a time axis a series connects its own points, as in Grafana; only an
    # empty bucket of a null fill breaks the line.
    connect = model.time_axis and model.time_fill != "null"
    for series_index, series in enumerate(model.series):
        segments: list[list[tuple[float, float]]] = [[]]
        for x, value in zip(x_values, _series_values(model, series), strict=True):
            if value is None:
                if segments[-1] and not connect:
                    segments.append([])
                continue
            segments[-1].append((x, y_at(min(high, max(low, value)))))
        for segment in (segment for segment in segments if segment):
            point_text = " ".join(f"{x:.2f},{y:.2f}" for x, y in segment)
            if model.kind == "area":
                area_points = (
                    f"{segment[0][0]:.2f},{baseline:.2f} {point_text} "
                    f"{segment[-1][0]:.2f},{baseline:.2f}"
                )
                parts.append(
                    f'<polygon class="chart-area chart-series-{series_index % 6 + 1}" '
                    f'points="{area_points}" fill="url(#{_gradient_id(model, colors, series_index)})"/>'
                )
            if len(segment) == 1:
                x, y = segment[0]
                parts.append(
                    f'<circle class="chart-point chart-series-{series_index % 6 + 1}" '
                    f'cx="{x:.2f}" cy="{y:.2f}" r="4" '
                    f'fill="{colors[series_index % len(colors)]}"/>'
                )
            else:
                parts.append(
                    f'<polyline class="chart-line chart-series-{series_index % 6 + 1}" '
                    f'points="{point_text}" fill="none" '
                    # WeasyPrint ignores the .chart-line width rule; without these the
                    # PDF draws series as thin as the gridlines.
                    f'stroke="{colors[series_index % len(colors)]}" stroke-width="3" '
                    'stroke-linecap="round" stroke-linejoin="round"/>'
                )


def _append_ranges(
    parts: list[str],
    model: ChartModel,
    x_values: tuple[float, ...],
    y_at: Callable[[float], float],
    colors: tuple[str, ...],
) -> None:
    offset_step = min(14.0, 540.0 / max(1, len(x_values) * len(model.series) * 2))
    for series_index, series in enumerate(model.series):
        offset = (series_index - (len(model.series) - 1) / 2) * offset_step
        by_x = _points_by_x(series)
        for index, ordered in enumerate(_ordered_points(model)):
            point = by_x.get(ordered.x)
            if point is None or not isinstance(point.y, tuple):
                continue
            low_y, high_y = y_at(point.y[0]), y_at(point.y[1])
            x = x_values[index] + offset
            color = colors[series_index % len(colors)]
            parts.append(
                f'<g class="chart-range-mark chart-series-{series_index % 6 + 1}" '
                f'data-series="{html.escape(series.id, quote=True)}">'
                f'<line x1="{x:.2f}" y1="{low_y:.2f}" x2="{x:.2f}" y2="{high_y:.2f}" '
                f'stroke="{color}" stroke-width="5"/>'
                f'<line x1="{x - 5:.2f}" y1="{low_y:.2f}" x2="{x + 5:.2f}" y2="{low_y:.2f}" '
                f'stroke="{color}" stroke-width="2"/>'
                f'<line x1="{x - 5:.2f}" y1="{high_y:.2f}" x2="{x + 5:.2f}" y2="{high_y:.2f}" '
                f'stroke="{color}" stroke-width="2"/></g>'
            )


def _append_legend(
    parts: list[str],
    model: ChartModel,
    layout: _ChartLayout,
    colors: tuple[str, ...],
) -> None:
    position = layout.legend_position
    if position == "none" or not layout.legend_rows:
        return
    entries = _legend_entries(model)
    parts.append(f'<g class="chart-legend chart-legend-{position}" data-position="{position}">')
    if position in {"top", "bottom"}:
        base_y = 18.0 if position == "top" else layout.height - len(layout.legend_rows) * 24.0
        for row_index, row in enumerate(layout.legend_rows):
            widths = [_legend_item_width(entries[index].label) for index in row]
            if sum(widths) <= layout.plot_width:
                x = layout.left + (layout.plot_width - sum(widths)) / 2
            else:
                x = max(_LEGEND_INSET, (layout.width - sum(widths)) / 2)
            for index, item_width in zip(row, widths, strict=True):
                _append_legend_item(
                    parts,
                    entries[index],
                    x,
                    base_y + row_index * 24,
                    colors,
                    layout.width - _LEGEND_INSET,
                )
                x += item_width
        if layout.legend_hidden:
            parts.append(
                f'<text class="chart-legend-more" x="{layout.width / 2:.2f}" '
                f'y="{base_y + len(layout.legend_rows) * 24:.2f}" text-anchor="middle">'
                f"+{layout.legend_hidden} …</text>"
            )
    else:
        base_x = layout.width - layout.right + 18.0
        for column, row in enumerate(layout.legend_rows):
            for row_index, index in enumerate(row):
                _append_legend_item(
                    parts,
                    entries[index],
                    base_x + column * layout.legend_column_width,
                    layout.top + row_index * 24,
                    colors,
                    min(
                        layout.width - 4.0,
                        base_x + (column + 1) * layout.legend_column_width,
                    ),
                )
    parts.append("</g>")


def _append_legend_item(
    parts: list[str],
    entry: _LegendEntry,
    x: float,
    y: float,
    colors: tuple[str, ...],
    right_edge: float,
) -> None:
    color = colors[entry.color_index % len(colors)]
    data_attribute = "data-point" if entry.point else "data-series"
    # Legend text is 11px; the 12px axis estimate scaled down still bounds its width.
    room = (right_edge - x - 25) * 12 / 11
    label = _shorten_to_width(entry.label[:24], room)
    parts.append(
        f'<g class="chart-legend-item" {data_attribute}="{html.escape(entry.id, quote=True)}">'
        f'<rect x="{x:.2f}" y="{y - 9:.2f}" width="18" height="8" rx="2" fill="{color}"/>'
        f'<text x="{x + 25:.2f}" y="{y:.2f}">{html.escape(label)}</text></g>'
    )


MISSING_VALUE = "–"


def chart_series_heading(model: ChartModel, series: ChartSeries, title: str | None) -> str:
    """Data table heading of a series: a lone series without an authored label is named
    by the y-axis label, else the chart title, never by its id.

    Mirrored by ``chartSeriesHeading`` in ``ui/src/lib/rich-data.ts``.
    """

    if len(model.series) == 1 and not series.named:
        return model.y_axis.label or title or series.label
    return series.label


def chart_rows(model: ChartModel, title: str | None = None) -> tuple[list[str], list[list[str]]]:
    """Return chart data table headers and rows with full, unit-formatted values.

    Single-series donuts add a share column, matching the browser tooltip. A point a
    series does not have shows ``MISSING_VALUE``.
    """

    share_series = model.series[0] if model.kind == "donut" and len(model.series) == 1 else None
    share_total = (
        sum(abs(_trend_value(point.y)) for point in share_series.points) if share_series else 0.0
    )
    headers = [
        "Label",
        *(chart_series_heading(model, series, title) for series in model.series),
    ]
    if share_series is not None:
        headers.append("Share")
    rows = []
    series_by_x = [(series, _points_by_x(series)) for series in model.series]
    share_by_x = _points_by_x(share_series) if share_series is not None else {}
    for point, label in zip(_ordered_points(model), model.labels, strict=True):
        row = [
            label,
            *(_format_point_y(model, series, by_x.get(point.x)) for series, by_x in series_by_x),
        ]
        if share_series is not None:
            share_point = share_by_x.get(point.x)
            row.append(
                format_percent_share(
                    abs(_trend_value(share_point.y)) / share_total, model.number_format
                )
                if share_point is not None and share_total > 0
                else MISSING_VALUE
            )
        rows.append(row)
    return headers, rows


def chart_value_text(
    model: ChartModel,
    series: ChartSeries | None,
    value: float,
    *,
    compact: bool = False,
) -> str:
    """Format a chart value with the series unit, else the y-axis unit."""

    unit = _chart_unit(model, series)
    decimals = series.decimals if series is not None and series.decimals is not None else None
    if decimals is None:
        decimals = model.y_axis.decimals
    return format_value(
        value, unit, decimals=decimals, number_format=model.number_format, compact=compact
    )


def _chart_unit(model: ChartModel, series: ChartSeries | None) -> UnitSpec | None:
    if series is not None and series.unit:
        return parse_unit(series.unit)
    axis_unit = legacy_axis_unit(model.y_axis.unit)
    if axis_unit is not None or series is not None:
        return axis_unit
    # Axis ticks without a y-axis unit use the unit all series share.
    units = {item.unit for item in model.series}
    shared = units.pop() if len(units) == 1 else None
    return parse_unit(shared) if shared else None


def _format_point_y(model: ChartModel, series: ChartSeries, point: ChartPoint | None) -> str:
    return _format_y(point.y, model, series) if point is not None else MISSING_VALUE


def chart_trend_text(model: ChartModel) -> str:
    """Return concise, deterministic trend text for channel projections."""

    summaries: list[str] = []
    for series in model.series[:3]:
        points = series.points
        if not points:
            continue
        start, end = points[0].y, points[-1].y
        if len(points) == 1:
            summaries.append(f"{series.label}: {_format_y(start, model, series)} (single point)")
            continue
        direction, delta = _trend_change(start, end, model, series)
        summaries.append(
            f"{series.label}: {_format_y(start, model, series)} → "
            f"{_format_y(end, model, series)} ({direction} {delta})"
        )
    return "; ".join(summaries)


def _trend_change(
    start: ChartYValue, end: ChartYValue, model: ChartModel, series: ChartSeries
) -> tuple[str, str]:
    """Describe a scalar or range change without discarding range bounds."""

    if isinstance(start, tuple) and isinstance(end, tuple):
        low_delta = end[0] - start[0]
        high_delta = end[1] - start[1]
        if low_delta > 0 and high_delta > 0:
            direction = "up"
        elif low_delta < 0 and high_delta < 0:
            direction = "down"
        elif low_delta == 0 and high_delta == 0:
            direction = "flat"
        else:
            direction = "mixed"
        return direction, (
            f"{chart_value_text(model, series, abs(low_delta))}–"
            f"{chart_value_text(model, series, abs(high_delta))}"
        )

    delta = _trend_value(end) - _trend_value(start)
    direction = "up" if delta > 0 else "down" if delta < 0 else "flat"
    return direction, chart_value_text(model, series, abs(delta))


def _normalize_axis(value: Any, *, default_type: ChartAxisType) -> ChartAxis | None:
    if value is None:
        return ChartAxis(type=default_type, label=None, unit=None, min=None, max=None)
    if not isinstance(value, Mapping):
        return None
    axis_type = value.get("type", default_type)
    if axis_type not in CHART_AXIS_TYPES:
        return None
    return ChartAxis(
        type=axis_type,
        label=_strict_optional_text(value.get("label")),
        unit=_strict_optional_text(value.get("unit")),
        min=_finite_number(value.get("min")),
        max=_finite_number(value.get("max")),
        decimals=_decimals(value.get("decimals")),
    )


def _normalize_series(
    value: Any,
    index: int,
    x_axis_type: ChartAxisType,
    chart_type: ChartType,
    *,
    keep_duplicates: bool = False,
) -> ChartSeries | None:
    """Normalize one series; the last point of an x wins unless ``keep_duplicates``
    keeps every reading for time buckets."""
    if not isinstance(value, Mapping):
        return None
    raw_points = value.get("points")
    if not isinstance(raw_points, list) or not raw_points:
        return None
    normalized = [
        point
        for raw_point in raw_points
        if (point := _normalize_point(raw_point, x_axis_type, chart_type)) is not None
    ]
    points = (
        normalized if keep_duplicates else list({point.x: point for point in normalized}.values())
    )
    if not points:
        return None
    points.sort(key=lambda point: _x_sort_key(point, x_axis_type))
    series_id = _strict_optional_text(value.get("id")) or f"series-{index}"
    label = _strict_optional_text(value.get("label"))
    return ChartSeries(
        id=series_id,
        label=label or series_id,
        named=label is not None,
        points=tuple(points),
        stack=_strict_optional_text(value.get("stack")),
        unit=_known_unit(value.get("unit")),
        decimals=_decimals(value.get("decimals")),
    )


def _known_unit(value: Any) -> str | None:
    text = _strict_optional_text(value)
    return text if text is not None and unit_error(text) is None else None


def _decimals(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 10 else None


def _normalize_point(
    value: Any,
    x_axis_type: ChartAxisType,
    chart_type: ChartType,
) -> ChartPoint | None:
    if not isinstance(value, Mapping):
        return None
    x = _normalize_x(value.get("x"), x_axis_type)
    if x is None:
        return None
    y = _normalize_y(value.get("y"), chart_type)
    if y is None:
        return None
    return ChartPoint(
        x=x,
        y=y,
        label=_strict_optional_text(value.get("label")),
        t=chart_time.parse_time(str(x)) if x_axis_type == "time" else None,
    )


def _normalize_x(value: Any, axis_type: ChartAxisType) -> str | float | None:
    if axis_type == "linear":
        return _finite_number(value)
    if axis_type == "category" and isinstance(value, (int, float)) and not isinstance(value, bool):
        number = _finite_number(value)
        return _number_x_text(number) if number is not None else None
    text = _text(value)
    if not text:
        return None
    if axis_type == "time" and chart_time.parse_time(text) is None:
        return None
    return text


def _normalize_y(value: Any, chart_type: ChartType) -> ChartYValue | None:
    if chart_type == "range":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None
        low = _finite_number(value[0])
        high = _finite_number(value[1])
        if low is None or high is None:
            return None
        return (min(low, high), max(low, high))
    return _finite_number(value)


def _x_sort_key(point: ChartPoint, axis_type: ChartAxisType) -> float:
    if axis_type == "time":
        return point.t or 0.0
    if axis_type == "linear":
        return float(point.x)
    return 0.0


def _ordered_points(model: ChartModel) -> tuple[ChartPoint, ...]:
    if model.grid is not None:
        return model.grid
    by_x: dict[str | float, ChartPoint] = {}
    for series in model.series:
        for point in series.points:
            by_x.setdefault(point.x, point)
    points = list(by_x.values())
    if model.x_axis.type != "category":
        points.sort(key=lambda point: _x_sort_key(point, model.x_axis.type))
    return tuple(points)


def _points_by_x(series: ChartSeries) -> dict[str | float, ChartPoint]:
    """First point per x, so a zero-filled bucket grid is not rescanned per row."""
    by_x: dict[str | float, ChartPoint] = {}
    for point in series.points:
        by_x.setdefault(point.x, point)
    return by_x


def _series_values(model: ChartModel, series: ChartSeries) -> tuple[float | None, ...]:
    by_x = _points_by_x(series)
    return tuple(
        _trend_value(point.y) if (point := by_x.get(ordered.x)) is not None else None
        for ordered in _ordered_points(model)
    )


def _y_values(value: ChartYValue) -> tuple[float, ...]:
    return value if isinstance(value, tuple) else (value,)


def _trend_value(value: ChartYValue) -> float:
    return sum(_y_values(value)) / len(_y_values(value))


def _format_y(value: ChartYValue, model: ChartModel, series: ChartSeries) -> str:
    if isinstance(value, tuple):
        return (
            f"{chart_value_text(model, series, value[0])}–"
            f"{chart_value_text(model, series, value[1])}"
        )
    return chart_value_text(model, series, value)


def _point_x_text(value: str | float) -> str:
    return _number_x_text(value) if isinstance(value, float) else value


def _number_x_text(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    mantissa, exponent = f"{value:.15e}".split("e", 1)
    return f"{mantissa.rstrip('0').rstrip('.')}e{int(exponent)}"


def _text_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(text for item in value if (text := _strict_optional_text(item)))


def _render_progress_svg(
    model: ChartModel,
    font_family: str | None,
    colors: tuple[str, ...],
    width: float,
    height: float | None,
) -> str:
    points = [
        (series_index, series, point)
        for series_index, series in enumerate(model.series)
        for point in series.points
    ]
    minimum = model.y_axis.min if model.y_axis.min is not None else 0.0
    maximum = model.y_axis.max if model.y_axis.max is not None else 100.0
    if minimum >= maximum:
        minimum, maximum = 0.0, 100.0
    layout = _chart_layout(model, (), width, height)
    minimum_plot_height = len(points) * 32.0
    if layout.plot_height < minimum_plot_height:
        layout = replace(layout, height=layout.top + layout.bottom + minimum_plot_height)
    parts = _svg_start(model, layout.width, layout.height, colors, font_family)
    row_height = layout.plot_height / max(1, len(points))
    track_height = min(24.0, max(8.0, row_height * 0.34))
    for index, (series_index, series, point) in enumerate(points):
        value = _trend_value(point.y)
        progress = min(1.0, max(0.0, (value - minimum) / (maximum - minimum)))
        center_y = layout.top + row_height * (index + 0.5)
        track_y = center_y - track_height / 2
        label = point.label or _point_x_text(point.x)
        parts.extend(
            [
                f'<text class="chart-axis-label" x="{layout.left:.2f}" '
                f'y="{track_y - 5:.2f}">{html.escape(label)}</text>',
                # fill is set inline (not via the .chart-progress-track CSS
                # class alone) because WeasyPrint's SVG support does not
                # reliably cascade page-level <style> rules onto inline SVG
                # shape elements in all cases; without an explicit fill the
                # unfilled track rectangle fell back to solid black instead
                # of a light track background.
                f'<rect class="chart-progress-track" x="{layout.left:.2f}" y="{track_y:.2f}" '
                f'width="{layout.plot_width:.2f}" height="{track_height:.2f}" '
                f'rx="{track_height / 2:.2f}" fill="#e4e7ea"/>',
                f'<rect class="chart-progress-fill chart-series-{series_index + 1}" '
                f'data-series="{html.escape(series.id, quote=True)}" '
                f'data-point="{html.escape(_point_x_text(point.x), quote=True)}" '
                f'x="{layout.left:.2f}" y="{track_y:.2f}" '
                f'width="{layout.plot_width * progress:.2f}" height="{track_height:.2f}" '
                f'rx="{track_height / 2:.2f}" fill="url(#{_gradient_id(model, colors, series_index)})"/>',
                f'<text class="chart-progress-value" x="{layout.left + layout.plot_width:.2f}" '
                f'y="{track_y - 5:.2f}" text-anchor="end">'
                f"{html.escape(chart_value_text(model, series, value))}</text>",
            ]
        )
    axis_title = _axis_title(model.y_axis, value_axis=True)
    if axis_title:
        parts.append(
            f'<text class="chart-axis-title" x="{layout.left + layout.plot_width / 2:.2f}" '
            f'y="{layout.height - 8:.2f}" text-anchor="middle">'
            f"{html.escape(axis_title)}</text>"
        )
    _append_legend(parts, model, layout, colors)
    parts.append("</svg>")
    return "".join(parts)


def _render_donut_svg(
    model: ChartModel,
    font_family: str | None,
    colors: tuple[str, ...],
    width: float,
    height: float | None,
) -> str:
    layout = _chart_layout(model, (), width, height)
    parts = _svg_start(model, layout.width, layout.height, colors, font_family)
    values = [[abs(_trend_value(point.y)) for point in series.points] for series in model.series]
    total = sum(sum(series_values) for series_values in values)
    cx = layout.left + layout.plot_width / 2
    cy = layout.top + layout.plot_height / 2
    radius = max(20.0, min(layout.plot_width, layout.plot_height) * 0.39)
    inner_radius = radius * 0.58
    if total <= 0:
        parts.append(
            f'<circle class="chart-donut-empty" cx="{cx:.2f}" cy="{cy:.2f}" '
            f'r="{radius:.2f}" fill="none" stroke="#cbd5e1" stroke-width="24"/>'
        )
    else:
        ring_width = (radius - inner_radius) / max(1, len(model.series))
        for series_index, (series, series_values) in enumerate(
            zip(model.series, values, strict=True)
        ):
            series_total = sum(series_values)
            if series_total <= 0:
                continue
            outer = radius - series_index * ring_width
            inner = outer - ring_width * 0.82
            angle = -math.pi / 2
            by_x = _points_by_x(series)
            for point_index, ordered in enumerate(_ordered_points(model)):
                point = by_x.get(ordered.x)
                if point is None:
                    continue
                value = abs(_trend_value(point.y))
                if value <= 0:
                    continue
                sweep = value / series_total * math.tau
                end = angle + sweep
                path = _donut_arc_path(cx, cy, outer, inner, angle, end)
                parts.append(
                    f'<path class="chart-donut-segment chart-series-{series_index % 6 + 1}" '
                    f'data-series="{html.escape(series.id, quote=True)}" '
                    f'data-point="{html.escape(_point_x_text(point.x), quote=True)}" '
                    f'd="{path}" fill="{colors[point_index]}"/>'
                )
                angle = end
    parts.append(
        f'<text class="chart-donut-total" x="{cx:.2f}" y="{cy + 5:.2f}" text-anchor="middle">'
        f"{html.escape(chart_value_text(model, model.series[0] if len(model.series) == 1 else None, total))}</text>"
    )
    _append_legend(parts, model, layout, colors)
    parts.append("</svg>")
    return "".join(parts)


def _donut_arc_path(
    cx: float,
    cy: float,
    outer: float,
    inner: float,
    start: float,
    end: float,
) -> str:
    sweep = end - start
    if sweep >= math.tau - 1e-9:
        middle = start + math.pi
        outer_start = (cx + outer * math.cos(start), cy + outer * math.sin(start))
        outer_middle = (cx + outer * math.cos(middle), cy + outer * math.sin(middle))
        inner_start = (cx + inner * math.cos(start), cy + inner * math.sin(start))
        inner_middle = (cx + inner * math.cos(middle), cy + inner * math.sin(middle))
        return (
            f"M {outer_start[0]:.2f} {outer_start[1]:.2f} "
            f"A {outer:.2f} {outer:.2f} 0 0 1 {outer_middle[0]:.2f} {outer_middle[1]:.2f} "
            f"A {outer:.2f} {outer:.2f} 0 0 1 {outer_start[0]:.2f} {outer_start[1]:.2f} "
            f"L {inner_start[0]:.2f} {inner_start[1]:.2f} "
            f"A {inner:.2f} {inner:.2f} 0 0 0 {inner_middle[0]:.2f} {inner_middle[1]:.2f} "
            f"A {inner:.2f} {inner:.2f} 0 0 0 {inner_start[0]:.2f} {inner_start[1]:.2f} Z"
        )
    sweep = min(math.tau, sweep)
    adjusted_end = start + sweep
    large = 1 if sweep > math.pi else 0
    outer_start = (cx + outer * math.cos(start), cy + outer * math.sin(start))
    outer_end = (cx + outer * math.cos(adjusted_end), cy + outer * math.sin(adjusted_end))
    inner_end = (cx + inner * math.cos(adjusted_end), cy + inner * math.sin(adjusted_end))
    inner_start = (cx + inner * math.cos(start), cy + inner * math.sin(start))
    return (
        f"M {outer_start[0]:.2f} {outer_start[1]:.2f} "
        f"A {outer:.2f} {outer:.2f} 0 {large} 1 {outer_end[0]:.2f} {outer_end[1]:.2f} "
        f"L {inner_end[0]:.2f} {inner_end[1]:.2f} "
        f"A {inner:.2f} {inner:.2f} 0 {large} 0 {inner_start[0]:.2f} {inner_start[1]:.2f} Z"
    )


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _number(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.4g}"


def _text(value: Any) -> str:
    return (
        str(value).strip()
        if isinstance(value, (str, int, float)) and not isinstance(value, bool)
        else ""
    )


def _optional_text(value: Any) -> str | None:
    text = _text(value)
    return text or None


def _strict_optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


MediaProxyFactory = Callable[[MediaReference], str | None]
