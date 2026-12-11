"""Deliverable domain models."""

from __future__ import annotations

import html
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, NoReturn, cast
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from pydantic import BaseModel, field_validator

from cognis import json_codec as json
from cognis.rendering import chart_time
from cognis.rendering.chart_colors import CHART_HUE_TOKENS, SERIES_COLORS_KEY, is_color_pin
from cognis.rendering.rich_pages import rich_block_roots
from cognis.rendering.rich_visuals import RICH_ICON_SYMBOLS, normalize_chart
from cognis.rendering.value_format import TONE_ALIASES


class TaskDeliverableFreshness(BaseModel):
    """Workflow freshness, independent of document lineage and publication."""

    state: Literal["current", "stale", "historical", "unknown"] = "unknown"
    replacement_status: str | None = None
    label: str = "Historical output — current status unknown"


class TaskOutputPresentation(BaseModel):
    """Selected task output; absent identity means ownership is unknown."""

    deliverable_id: str | None = None
    step_run_id: str | None = None
    freshness: TaskDeliverableFreshness | None = None
    format: str = "markdown"
    title: str | None = None


class DeliverableFormat(StrEnum):
    """Supported deliverable render formats."""

    MARKDOWN = "markdown"
    PLAIN = "plain"
    HTML = "html"
    RICH = "rich"


RICH_DELIVERABLE_MAX_BYTES = 1_000_000
RICH_DELIVERABLE_PROJECTION_MAX_BYTES = 64_000
# A viewer evaluates and mounts one page at a time; exports and previews take the
# whole document. A document without `pages` is a single page.
RICH_PAGE_MAX_BLOCKS = 80
RICH_DELIVERABLE_MAX_BLOCKS = 512
RICH_PAGE_MAX_QUERIES = 80
RICH_DELIVERABLE_MAX_QUERIES = 512
RICH_BLOCK_MAX_DEPTH = 64
# Raw JSON nesting, checked iteratively before any recursive walk of the payload.
# Each block level nests an object and a list; block fields add a few more levels.
RICH_JSON_MAX_DEPTH = 4 * RICH_BLOCK_MAX_DEPTH
RICH_DELIVERABLE_MAX_DATASET_ROWS = 2_000
RICH_DELIVERABLE_MAX_STRING_LENGTH = 16_384
RICH_SURFACES = ("plain", "subtle", "outlined", "raised", "accent")
RICH_GRID_LAYOUTS = ("auto", "equal", "split-2-1", "split-1-2")
RICH_SEMANTIC_TONES = ("neutral", "positive", "warning", "critical", "info")
RICH_HERO_BADGE_TONES = ("neutral", "info", "success", "warning", "danger")
RICH_TABLE_CELL_TYPES = ("text", "number", "code", "badge", "progress")
RICH_TABLE_CELL_EMPHASIS = ("normal", "strong", "muted")
RICH_TABLE_CELL_ALIGNMENTS = ("start", "center", "end")
CANONICAL_CHART_TYPES = {
    "line",
    "area",
    "bar",
    "grouped_bar",
    "stacked_bar",
    "sparkline",
    "progress",
    "range",
    "donut",
}
CHART_AXIS_TYPES = ("time", "category", "linear")
CHART_LEGEND_POSITIONS = ("top", "right", "bottom", "none")
CHART_PALETTE_TOKENS = ("default", "cool", "warm", "categorical")
CHART_COLORS_MAX_ENTRIES = 64
CHART_COLORS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "maxProperties": CHART_COLORS_MAX_ENTRIES,
    "propertyNames": {"minLength": 1, "maxLength": 200},
    "additionalProperties": {
        "type": "string",
        "anyOf": [
            {"enum": list(CHART_HUE_TOKENS)},
            {"pattern": "^#[0-9a-fA-F]{6}$"},
        ],
    },
    "description": (
        "Series or donut category name -> colour. Prefer a theme hue token ("
        + ", ".join(CHART_HUE_TOKENS)
        + "): every theme renders it in its own matching shade. Use an exact #rrggbb only "
        "for brand or semantic colours; it renders as is in every theme."
    ),
}
LEGACY_CHART_FIELDS = ("data", "x_key", "y_key", "series_key")

RICH_MEDIA_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ref": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Authorized saved Cognis artifact-compatible image ref. artifact_id and "
                "content_ref are accepted aliases."
            ),
        },
        "artifact_id": {"type": "string", "minLength": 1},
        "content_ref": {"type": "string", "minLength": 1},
        "key": {
            "type": "string",
            "minLength": 1,
            "description": "Existing media key from the superseded revision.",
        },
        "alt": {"type": "string"},
        "credit": {"type": "string"},
        "source_url": {"type": "string"},
        "role": {"type": "string"},
        "aspect_ratio": {"type": "string"},
        "focal_point": {
            "oneOf": [
                {"type": "string"},
                {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "minimum": 0, "maximum": 1},
                        "y": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["x", "y"],
                    "additionalProperties": False,
                },
            ]
        },
    },
    "anyOf": [
        {"required": ["ref"]},
        {"required": ["artifact_id"]},
        {"required": ["content_ref"]},
        {"required": ["key"]},
    ],
    "additionalProperties": False,
}

PRODUCT_CRITERION_KINDS = ("rating", "text", "price")
_PRODUCT_KEY_PATTERN = "^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$"
_PRODUCT_TEXT = {"type": "string", "minLength": 1, "maxLength": 400, "pattern": "\\S"}
_PRODUCT_SHORT_TEXT = {"type": "string", "minLength": 1, "maxLength": 120, "pattern": "\\S"}
_PRODUCT_VALUE_SCHEMA: dict[str, Any] = {
    "oneOf": [
        _PRODUCT_SHORT_TEXT,
        {
            "type": "object",
            "properties": {
                "score": {"type": "number", "minimum": 0, "maximum": 10},
                "label": _PRODUCT_SHORT_TEXT,
                "note": {**_PRODUCT_TEXT, "maxLength": 240},
            },
            "anyOf": [{"required": ["score"]}, {"required": ["label"]}],
            "additionalProperties": False,
        },
    ],
    "description": (
        "Value for one criterion: a short label string, or {score?, label?, note?}. "
        "rating criteria need score (0..max)."
    ),
}
PRODUCT_COMPARISON_BLOCK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Product search result: declare each product once. Renders product cards "
        "(image first) followed by a comparison table built from the same values."
    ),
    "properties": {
        "type": {"const": "product_comparison"},
        "title": {"type": "string"},
        "dek": {"type": "string"},
        "locale": {
            "type": "string",
            "pattern": "^[a-z]{2,3}(-[A-Z]{2})?$",
            "description": "Language or language-REGION locale for price formatting, e.g. cs-CZ.",
        },
        "cta_label": {
            "type": "string",
            "minLength": 1,
            "maxLength": 32,
            "pattern": "\\S",
            "description": "Shop link button text in the document language (default 'Shop').",
        },
        "criteria": {
            "type": "array",
            "maxItems": 12,
            "description": (
                "Comparison rows in order of importance; cards show the first four "
                "non-price criteria."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "pattern": _PRODUCT_KEY_PATTERN},
                    "label": {**_PRODUCT_SHORT_TEXT, "maxLength": 80},
                    "kind": {"type": "string", "enum": list(PRODUCT_CRITERION_KINDS)},
                    "max": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                "required": ["key", "label"],
                "additionalProperties": False,
            },
        },
        "products": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "pattern": _PRODUCT_KEY_PATTERN},
                    "title": {**_PRODUCT_SHORT_TEXT, "maxLength": 160},
                    "brand": {**_PRODUCT_SHORT_TEXT, "maxLength": 80},
                    "media": {
                        "type": "array",
                        "maxItems": 8,
                        "items": RICH_MEDIA_INPUT_SCHEMA,
                        "description": "Product photos; the first is the card image.",
                    },
                    "price": {
                        "type": "object",
                        "properties": {
                            "from": {"type": "number", "minimum": 0},
                            "to": {"type": "number", "minimum": 0},
                            "currency": {
                                "type": "string",
                                "pattern": "^[A-Z]{3}$",
                                "description": "ISO 4217 code, e.g. CZK or EUR.",
                            },
                            "note": {**_PRODUCT_SHORT_TEXT, "maxLength": 80},
                        },
                        "required": ["from", "currency"],
                        "additionalProperties": False,
                    },
                    "href": {"type": "string", "description": "http(s) product page."},
                    "shop": {**_PRODUCT_SHORT_TEXT, "maxLength": 80},
                    "recommended": {"type": "boolean"},
                    "badge": {**_PRODUCT_SHORT_TEXT, "maxLength": 40},
                    "summary": _PRODUCT_TEXT,
                    "values": {
                        "type": "object",
                        "propertyNames": {"pattern": _PRODUCT_KEY_PATTERN},
                        "additionalProperties": _PRODUCT_VALUE_SCHEMA,
                    },
                    "pros": {
                        "type": "array",
                        "maxItems": 6,
                        "items": {**_PRODUCT_TEXT, "maxLength": 200},
                    },
                    "cons": {
                        "type": "array",
                        "maxItems": 6,
                        "items": {**_PRODUCT_TEXT, "maxLength": 200},
                    },
                },
                "required": ["id", "title"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["type", "products"],
}

RICH_UNIT_SCHEMA: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 64,
    "description": (
        "Grafana-style unit ID (for example currencyCZK, percent, bytes, ms, celsius) "
        "or custom notation prefix:, suffix:, si:, count:, currency:, time:, bool:. "
        "Numbers are formatted with it; see describe_tool rich_value_format."
    ),
}
RICH_DECIMALS_SCHEMA: dict[str, Any] = {"type": "integer", "minimum": 0, "maximum": 10}
RICH_NUMBER_FORMAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "locale": {
            "type": "string",
            "minLength": 2,
            "maxLength": 35,
            "description": "BCP 47 locale such as cs-CZ; omitted means the viewer's locale.",
        },
        "grouping": {
            "type": "string",
            "maxLength": 3,
            "description": "Thousands separator override such as '.', or '' for none.",
        },
    },
    "additionalProperties": False,
}

_CHART_AXIS_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {"type": "null"},
        {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": list(CHART_AXIS_TYPES)},
                "label": {"type": ["string", "null"]},
                "unit": {
                    "type": ["string", "null"],
                    "description": (
                        "Unit ID or custom notation (see RICH unit catalog); other "
                        "text is shown as a plain suffix label."
                    ),
                },
                "decimals": RICH_DECIMALS_SCHEMA,
                "min": {"type": ["number", "null"]},
                "max": {"type": ["number", "null"]},
            },
            "additionalProperties": False,
        },
    ]
}

_CHART_AGGREGATE_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": list(chart_time.BUCKET_AGGREGATES),
}

_CHART_TIME_BUCKET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Group points into fixed time buckets, like Grafana's $__interval, on line, area, "
        "sparkline and bar charts. Makes the x-axis a time axis; x values must be ISO "
        "dates or datetimes. Calendar intervals (d, w, M, y) align to the document timezone."
    ),
    "properties": {
        "interval": {
            "type": "string",
            "pattern": chart_time.INTERVAL_PATTERN,
            "description": chart_time.INTERVAL_DESCRIPTION
            + ". Auto divides the visible range by the chart width in pixels.",
        },
        "aggregate": {
            **_CHART_AGGREGATE_SCHEMA,
            "description": (
                "How a bucket reduces its points (default avg): last for cumulative "
                "readings such as an odometer, sum for amounts such as costs."
            ),
        },
        "fill": {
            "type": "string",
            "enum": list(chart_time.BUCKET_FILLS),
            "description": (
                "Empty buckets: connect (default) joins the neighbours, null leaves a "
                "gap, zero draws 0."
            ),
        },
    },
    "additionalProperties": False,
}

METRIC_STAT_PROPERTIES_SCHEMA: dict[str, Any] = {
    "delta_unit": {
        "type": "string",
        "enum": ["percent", "value"],
        "description": (
            "Makes a numeric delta a Grafana Stat change: arrow, sign and direction colour. "
            "percent reads 12.5 as 12.5 %; value formats it in the metric's unit. Without "
            "delta_unit a delta renders as plain text."
        ),
    },
    "delta_polarity": {
        "type": "string",
        "enum": ["higher_is_better", "lower_is_better", "neutral"],
        "description": (
            "With delta_unit: which direction is good (default higher_is_better, green "
            "up and red down); neutral keeps both grey."
        ),
    },
    "delta_decimals": {
        **RICH_DECIMALS_SCHEMA,
        "description": (
            "With delta_unit: decimals of the delta. Default: the metric's decimals for "
            "value, automatic precision for percent."
        ),
    },
    "delta_detail": {
        "description": (
            "Secondary delta text shown on hover or tap, e.g. '+2,450 km vs previous year'; "
            "printed after the delta in exports. Literal, bind, or a delta_detail column "
            "next to value in the value query row."
        ),
    },
    "sparkline": {
        "description": (
            "Optional mini chart under the value (Grafana graph mode), off by default: "
            "[{x, y}] points, or a query or bind whose rows have x and y columns. ISO "
            "date x values give a time axis."
        ),
    },
    "sparkline_time_bucket": {
        **_CHART_TIME_BUCKET_SCHEMA,
        "description": (
            "Chart time_bucket for the sparkline: groups its points by interval; x values "
            "must be ISO dates or datetimes."
        ),
    },
}
"""write_deliverable schema of a metric's Stat fields."""

CANONICAL_CHART_BLOCK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {"const": "chart"},
        "title": {"type": "string"},
        "description": {"type": ["string", "null"]},
        "spec_version": {"const": "cognis.chart.v1"},
        "chart_type": {"type": "string", "enum": sorted(CANONICAL_CHART_TYPES)},
        "series": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": ["string", "null"]},
                    "label": {"type": ["string", "null"]},
                    "stack": {"type": ["string", "null"]},
                    "unit": RICH_UNIT_SCHEMA,
                    "decimals": RICH_DECIMALS_SCHEMA,
                    "aggregate": {
                        **_CHART_AGGREGATE_SCHEMA,
                        "description": "This series' time_bucket aggregate.",
                    },
                    "points": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "x": {"type": ["string", "number"]},
                                "y": {
                                    "oneOf": [
                                        {"type": "number"},
                                        {
                                            "type": "array",
                                            "items": {"type": "number"},
                                            "minItems": 2,
                                            "maxItems": 2,
                                        },
                                    ]
                                },
                                "label": {"type": ["string", "null"]},
                            },
                            "required": ["x", "y"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["points"],
                "additionalProperties": False,
            },
        },
        "x_axis": {
            **_CHART_AXIS_SCHEMA,
            "description": (
                "Omitted type: time when every x of a line, area or sparkline chart is an "
                "ISO date or datetime (proportional spacing, time ticks), else category."
            ),
        },
        "y_axis": _CHART_AXIS_SCHEMA,
        "time_bucket": _CHART_TIME_BUCKET_SCHEMA,
        "stack": {"type": "boolean"},
        "legend_position": {
            "type": "string",
            "enum": list(CHART_LEGEND_POSITIONS),
        },
        "palette_token": {
            "type": "string",
            "enum": list(CHART_PALETTE_TOKENS),
        },
        "source_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "source": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
        "observed_at": {"type": ["string", "null"]},
        "number_format": RICH_NUMBER_FORMAT_SCHEMA,
        "series_colors": {
            **CHART_COLORS_SCHEMA,
            "description": "This chart's colours; override the document chart_colors. "
            + CHART_COLORS_SCHEMA["description"],
        },
    },
    "required": ["type", "spec_version", "chart_type", "series"],
    "not": {"anyOf": [{"required": [field]} for field in LEGACY_CHART_FIELDS]},
    "allOf": [
        {
            "if": {"properties": {"chart_type": {"const": "range"}}},
            "then": {
                "properties": {
                    "series": {
                        "items": {
                            "properties": {
                                "points": {
                                    "items": {
                                        "properties": {
                                            "y": {
                                                "type": "array",
                                                "items": {"type": "number"},
                                                "minItems": 2,
                                                "maxItems": 2,
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            },
            "else": {
                "properties": {
                    "series": {
                        "items": {
                            "properties": {
                                "points": {"items": {"properties": {"y": {"type": "number"}}}}
                            }
                        }
                    }
                }
            },
        }
    ],
    "additionalProperties": False,
}

PULSE_RICH_BLOCK_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {"type": "string"},
        "blocks": {
            "type": "array",
            "items": {"$ref": "#/definitions/pulseRichBlock"},
        },
        "children": {
            "type": "array",
            "items": {"$ref": "#/definitions/pulseRichBlock"},
        },
    },
    "required": ["type"],
    "if": {"properties": {"type": {"const": "chart"}}, "required": ["type"]},
    "then": CANONICAL_CHART_BLOCK_SCHEMA,
    "allOf": [
        {
            "if": {"properties": {"type": {"const": "markdown"}}, "required": ["type"]},
            "then": {
                "properties": {"content": {"type": "string", "minLength": 1, "pattern": "\\S"}},
                "required": ["content"],
            },
        },
        {
            "if": {"properties": {"type": {"const": "mermaid"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "source": {"type": "string", "minLength": 1, "pattern": "\\S"},
                    "code": {"type": "string", "minLength": 1, "pattern": "\\S"},
                    "content": {"type": "string", "minLength": 1, "pattern": "\\S"},
                },
                "anyOf": [
                    {"required": ["source"]},
                    {"required": ["code"]},
                    {"required": ["content"]},
                ],
            },
        },
        {
            "if": {"properties": {"type": {"enum": ["accordion", "gallery", "modal", "tabs"]}}},
            "then": {
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "anyOf": [
                                {"$ref": "#/definitions/pulseRichBlock"},
                                {
                                    "type": "object",
                                    "not": {"required": ["type"]},
                                },
                            ]
                        },
                    }
                }
            },
        },
    ],
    "additionalProperties": True,
}

RICH_DELIVERABLE_VALID_EXAMPLE: dict[str, Any] = {
    "title": "Summary",
    "blocks": [{"type": "markdown", "content": "## Summary\n\nDeliverable body."}],
    "assets": [],
    "sources": [],
    "datasets": [],
    "exports": [],
    "metadata": {},
}

DASHBOARD_SKELETON: dict[str, Any] = {
    "title": "Operations dashboard",
    "blocks": [
        {
            "type": "section_header",
            "eyebrow": "Overview",
            "title": "Current state",
            "subtitle": "Key operational signals",
        },
        {
            "type": "grid",
            "layout": "equal",
            "blocks": [
                {"type": "metric", "label": "Availability", "value": "99.9%"},
                {"type": "status", "title": "Deployments", "status": "Healthy"},
            ],
        },
        {
            "type": "table",
            "title": "Services",
            "rows": [{"service": "API", "state": {"type": "badge", "value": "Healthy"}}],
        },
    ],
    "assets": [],
    "sources": [],
    "datasets": [],
    "exports": [],
    "metadata": {
        "presentation": "dashboard",
        "canvas": "wide",
        "density": "compact",
    },
}

DASHBOARD_PRESENTATION_DESCRIPTOR: dict[str, Any] = {
    "schema_version": "cognis.rich.dashboard.v1",
    "presentation": "dashboard",
    "summary": "Strict operational dashboard preset over renderer-neutral Rich primitives.",
    "selector": "$.action == 'rich:dashboard'",
    "requirements": {
        "title": "non-empty",
        "signal_items_min": 2,
        "data_blocks_min": 1,
        "preferred_canvas": "wide",
        "preferred_density": "compact",
    },
    "retry_guidance": (
        "Use a concise dashboard with a title, at least two metric/status items, "
        "and at least one table, data_table or chart. A micro app whose working area "
        "is a custom block needs neither."
    ),
    "errors": [
        {"reason": "invalid_dashboard_composition", "path": "$.blocks"},
        {"reason": "invalid_dashboard_title", "path": "$.title"},
    ],
    "valid_skeleton": DASHBOARD_SKELETON,
}

PULSE_V1_DAILY_SKELETON: dict[str, Any] = {
    "blocks": [
        {"type": "hero", "title": "Daily pulse", "subtitle": "Current context"},
        {
            "type": "grid",
            "blocks": [
                {"type": "metric", "label": "Signal 1", "value": "Value"},
                {"type": "metric", "label": "Signal 2", "value": "Value"},
                {"type": "metric", "label": "Signal 3", "value": "Value"},
            ],
        },
        {
            "type": "day_agenda",
            "title": "Today",
            "date": "2026-01-01",
            "timezone": "UTC",
            "now": "2026-01-01T08:00:00+00:00",
            "items": [],
            "tasks": [],
        },
        {
            "type": "columns",
            "blocks": [
                {
                    "type": "section",
                    "title": "Primary context",
                    "content": "Concise contextual synthesis.",
                },
                {
                    "type": "stack",
                    "title": "Actions",
                    "blocks": [
                        {"type": "card", "title": "Action", "content": "Concrete next step."}
                    ],
                },
            ],
        },
        {
            "type": "section",
            "title": "Know",
            "blocks": [
                {
                    "type": "card_grid",
                    "blocks": [{"type": "card", "title": "Item", "content": "Bounded summary."}],
                }
            ],
        },
        {
            "type": "section",
            "title": "Monitor",
            "blocks": [
                {
                    "type": "chart",
                    "title": "Signal trend",
                    "spec_version": "cognis.chart.v1",
                    "chart_type": "line",
                    "series": [
                        {
                            "id": "signal",
                            "label": "Signal",
                            "points": [{"x": "Now", "y": 1}],
                        }
                    ],
                    "x_axis": {"type": "category"},
                    "y_axis": {"type": "linear"},
                }
            ],
        },
        {"type": "callout", "title": "Closing signal", "content": "Decision-oriented close."},
        {"type": "source_list", "title": "Sources"},
    ],
    "assets": [],
    "sources": [{"id": "source-1", "title": "Source", "url": "https://source.invalid"}],
    "datasets": [],
    "exports": [],
    "metadata": {"presentation": "pulse", "pulse_variant": "daily"},
}

PULSE_DAILY_SKELETON: dict[str, Any] = {
    "blocks": [
        {
            "type": "hero",
            "eyebrow": "Decision brief",
            "title": "Daily pulse",
            "subtitle": "Current context and the decisions that matter",
        },
        {
            "type": "dashboard",
            "blocks": [
                {"type": "metric", "icon": "calendar", "label": "Agenda", "value": "2"},
                {"type": "metric", "icon": "info", "label": "Conditions", "value": "18 °C"},
                {"type": "metric", "icon": "activity", "label": "Market", "value": "Stable"},
                {"type": "metric", "icon": "check", "label": "Priority", "value": "Focus"},
            ],
        },
        {
            "type": "day_agenda",
            "title": "Today",
            "date": "2026-01-01",
            "timezone": "UTC",
            "now": "2026-01-01T08:00:00+00:00",
            "items": [],
            "tasks": [],
            "compact": True,
        },
        {
            "type": "columns",
            "blocks": [
                {
                    "type": "research_answer",
                    "eyebrow": "Editorial focus",
                    "title": "The decision to make first",
                    "answer": "A concise evidence-based synthesis.",
                    "source_ids": ["source-1"],
                },
                {
                    "type": "stack",
                    "title": "Actions",
                    "blocks": [
                        {
                            "type": "card",
                            "variant": "action",
                            "icon": "check",
                            "title": "Act now",
                            "content": "One concrete next step.",
                        },
                        {
                            "type": "card",
                            "variant": "status",
                            "tone": "neutral",
                            "title": "Prepare",
                            "content": "One bounded follow-up.",
                        },
                    ],
                },
            ],
        },
        {
            "type": "section",
            "title": "News and AI",
            "blocks": [
                {
                    "type": "accordion",
                    "title": "News",
                    "items": [
                        {
                            "type": "card",
                            "variant": "feature",
                            "icon": "info",
                            "title": "Decision-relevant story",
                            "content": (
                                "Concise impact and why it matters. "
                                "[Source](https://news.example.org/story)."
                            ),
                            "source_id": "source-2",
                            "citations": ["source-2"],
                            "url": "https://news.example.org/story",
                        },
                        {
                            "type": "card",
                            "variant": "editorial",
                            "title": "Second decision-relevant story",
                            "content": (
                                "Concise impact and why it matters. "
                                "[Source](https://news.example.org/second-story)."
                            ),
                            "source_id": "source-3",
                            "citations": ["source-3"],
                            "url": "https://news.example.org/second-story",
                        },
                    ],
                },
                {
                    "type": "accordion",
                    "title": "AI",
                    "items": [
                        {
                            "type": "card",
                            "variant": "editorial",
                            "icon": "activity",
                            "title": "Relevant AI change",
                            "content": (
                                "Operational impact in one paragraph. "
                                "[Source](https://ai.example.org/change)."
                            ),
                            "source_id": "source-4",
                            "citations": ["source-4"],
                            "url": "https://ai.example.org/change",
                        }
                    ],
                },
            ],
        },
        {
            "type": "section",
            "title": "Monitor",
            "blocks": [
                {
                    "type": "chart",
                    "title": "Meaningful trend",
                    "description": "A sourced series with enough points to show direction.",
                    "spec_version": "cognis.chart.v1",
                    "chart_type": "line",
                    "series": [
                        {
                            "id": "signal",
                            "label": "Signal",
                            "stack": "signals",
                            "points": [
                                {"x": "T-2", "y": 16},
                                {"x": "T-1", "y": 17},
                                {"x": "Now", "y": 18},
                            ],
                        }
                    ],
                    "x_axis": {"type": "category"},
                    "y_axis": {"type": "linear", "label": "Signal", "unit": "units"},
                    "stack": False,
                    "legend_position": "bottom",
                    "palette_token": "default",
                    "source_ids": ["source-5"],
                    "source": "Monitoring source",
                    "source_url": "https://monitor.example.org/series",
                    "observed_at": "2026-01-01T08:00:00+00:00",
                }
            ],
        },
        {
            "type": "callout",
            "title": "Closing signal",
            "content": "A decision-oriented close.",
        },
        {"type": "source_list", "title": "Sources", "numbered": True},
    ],
    "assets": [],
    "sources": [
        {
            "id": "source-1",
            "number": 1,
            "title": "Primary context",
            "url": "https://context.example.org/source",
        },
        {
            "id": "source-2",
            "number": 2,
            "title": "News source",
            "url": "https://news.example.org/story",
        },
        {
            "id": "source-3",
            "number": 3,
            "title": "Second news source",
            "url": "https://news.example.org/second-story",
        },
        {
            "id": "source-4",
            "number": 4,
            "title": "AI source",
            "url": "https://ai.example.org/change",
        },
        {
            "id": "source-5",
            "number": 5,
            "title": "Monitoring source",
            "url": "https://monitor.example.org/series",
        },
    ],
    "datasets": [],
    "exports": [],
    "metadata": {
        "presentation": "pulse",
        "pulse_variant": "daily",
        "pulse_version": 2,
    },
}

PULSE_PRESENTATION_DESCRIPTOR: dict[str, Any] = {
    "schema_version": "cognis.rich.pulse.v2",
    "presentation": "pulse",
    "summary": (
        "Decision-oriented Pulse v2 composition for new writes. Persisted Pulse v1 "
        "payloads remain renderable and valid under the legacy grammar."
    ),
    "selector": "$.action == 'rich:pulse'",
    "versions": {
        "1": {
            "status": "legacy_rendering",
            "selector": "metadata.pulse_version omitted or equal to 1",
        },
        "2": {
            "status": "authoritative_for_new_writes",
            "selector": "metadata.pulse_version == 2",
        },
    },
    "variants": {
        "daily": {
            "required_slots": [
                "hero",
                "icon_signal_dashboard",
                "compact_day_agenda",
                "visual_editorial_feature_and_actions",
                "cited_news_and_ai_accordions",
                "visual_monitoring",
                "closing_callout",
                "numbered_source_list",
            ]
        }
    },
    "quality_gate": {
        "non_agenda_visual_min": 1,
        "line_chart_points_min": 3,
        "chart_requires": ["source", "observed_at"],
        "all_story_items_linked_and_cited": True,
        "all_images_require": ["alt", "provenance"],
        "visual_editorial_cards": {
            "allowed": True,
            "requires": ["media.alt", "media.provenance"],
            "fallback": "feature card when an appropriate image is unavailable",
        },
        "progressive_disclosure_required_for_multiple_stories": True,
        "unavailable_signal_max": 1,
        "trivial_sample_or_count_charts_allowed": False,
        "metadata_counts": [
            "visual_count",
            "meaningful_chart_count",
            "cited_story_count",
            "uncited_story_count",
            "media_alt_count",
            "media_source_count",
            "collapsible_count",
            "unavailable_count",
        ],
    },
    "retry_guidance": (
        "Copy the valid skeleton, replace its placeholder values without changing the required "
        "slot order, and retry. To fall back explicitly, author a new generic rich payload "
        "with neither metadata.presentation nor metadata.pulse_variant."
    ),
    "errors": [
        {"reason": "unknown_rich_presentation", "path": "$.metadata.presentation"},
        {"reason": "invalid_pulse_composition", "path": "$.blocks"},
        {"reason": "invalid_pulse_block", "path": "$.blocks[*]"},
        {"reason": "pulse_content_too_large", "path": "$.blocks[*]"},
        {"reason": "invalid_pulse_markdown", "path": "$.blocks[*].content"},
    ],
    "valid_skeleton": PULSE_DAILY_SKELETON,
}


def rich_pages_input_schema(block_schema: dict[str, Any]) -> dict[str, Any]:
    """Describe the shared page contract for each Rich authoring presentation."""
    from cognis.models.rich_data import NAME_PATTERN

    return {
        "type": "array",
        "minItems": 2,
        "maxItems": 8,
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "pattern": NAME_PATTERN},
                "title": {"type": "string", "minLength": 1, "maxLength": 80, "pattern": "\\S"},
                "icon": {"type": "string", "enum": sorted(RICH_ICON_SYMBOLS)},
                "blocks": {"type": "array", "items": block_schema},
            },
            "required": ["id", "title", "blocks"],
            "additionalProperties": False,
        },
    }


PULSE_WRITE_DELIVERABLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "definitions": {"pulseRichBlock": PULSE_RICH_BLOCK_INPUT_SCHEMA},
    "properties": {
        "content": {
            "type": "string",
            "minLength": 1,
            "pattern": "\\S",
            "description": "Required accessible and channel-safe fallback content.",
        },
        "format": {"const": "rich"},
        "rich": {
            "type": "object",
            "properties": {
                "blocks": {
                    "type": "array",
                    "minItems": 7,
                    "maxItems": 10,
                    "items": PULSE_RICH_BLOCK_INPUT_SCHEMA,
                },
                "pages": rich_pages_input_schema(PULSE_RICH_BLOCK_INPUT_SCHEMA),
                "assets": {"type": "array", "items": {"type": "object"}},
                "sources": {"type": "array", "items": {"type": "object"}},
                "datasets": {"type": "array", "items": {"type": "object"}},
                "exports": {"type": "array", "items": {"type": "object"}},
                "metadata": {
                    "type": "object",
                    "properties": {
                        "presentation": {"const": "pulse"},
                        "pulse_variant": {"type": "string", "enum": ["daily"]},
                        "pulse_version": {"const": 2},
                        "toc": {"type": "boolean", "enum": [False]},
                        "show_toc": {"type": "boolean", "enum": [False]},
                    },
                    "required": ["presentation", "pulse_version"],
                },
            },
            "required": ["metadata"],
            "oneOf": [{"required": ["blocks"]}, {"required": ["pages"]}],
        },
        "title": {"type": "string"},
        "target": {"type": "string", "enum": ["channel", "none"]},
        "outputs": {"type": "object"},
    },
    "required": ["content", "format", "rich"],
}

SUPPORTED_RICH_BLOCK_TYPES = {
    "data_table",
    "select",
    "date_range",
    "toggle",
    "search",
    "segmented",
    "hero",
    "section_header",
    "section",
    "stack",
    "columns",
    "grid",
    "tabs",
    "accordion",
    "modal",
    "markdown",
    "callout",
    "card",
    "card_grid",
    "dashboard",
    "status",
    "status_grid",
    "action",
    "actions",
    "metric",
    "kv",
    "key_value",
    "timeline",
    "steps",
    "day_agenda",
    "incident_timeline",
    "incident_checklist",
    "checklist",
    "quote",
    "divider",
    "figure",
    "gallery",
    "table",
    "comparison_matrix",
    "product_comparison",
    "decision_matrix",
    "research_answer",
    "evidence_report",
    "claim_cards",
    "chart",
    "mermaid",
    "link",
    "link_preview",
    "source_list",
    "code",
    "custom",
    "video",
    "map",
    "calendar",
    "family_tree",
    "person_profile",
    "person_grid",
    "photo_grid",
}

# Languages of the labels the viewer itself writes into blocks (genealogy blocks).
RICH_LANGUAGES = ("cs", "en")
_CHILD_BLOCK_KEYS = ("blocks", "children")
_ITEM_BACKED_BLOCK_TYPES = {"accordion", "gallery", "modal", "tabs"}
_ARRAY_OBJECT_KEYS = {"assets", "sources", "datasets", "exports"}
_GENERIC_RICH_STRING_FIELDS = {"variant", "dek", "summary", "href", "tone"}
_FORBIDDEN_RICH_EMBED_FIELDS = {"html", "svg", "css", "style"}


def _json_size_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _json_depth_exceeds(value: Any, limit: int) -> bool:
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Any = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


@dataclass
class _Counts:
    blocks: int = 0
    queries: int = 0


@dataclass(frozen=True)
class _BlockBudget:
    """Blocks and SQL definitions of one page, counted against it and the document."""

    page: _Counts
    document: _Counts
    paged: bool

    def count(self, path: str, *, blocks: int = 0, queries: int = 0) -> None:
        self.page.blocks += blocks
        self.page.queries += queries
        self.document.blocks += blocks
        self.document.queries += queries
        scope = "per page " if self.paged else ""
        for used, limit, reason, expected in (
            (
                self.page.blocks,
                RICH_PAGE_MAX_BLOCKS,
                "rich_block_count_exceeded",
                f"at most {RICH_PAGE_MAX_BLOCKS} blocks {scope}including nested blocks",
            ),
            (
                self.document.blocks,
                RICH_DELIVERABLE_MAX_BLOCKS,
                "rich_block_count_exceeded",
                f"at most {RICH_DELIVERABLE_MAX_BLOCKS} blocks per document including "
                "nested blocks",
            ),
            (
                self.page.queries,
                RICH_PAGE_MAX_QUERIES,
                "rich_query_count_exceeded",
                f"at most {RICH_PAGE_MAX_QUERIES} SQL query definitions {scope}".rstrip(),
            ),
            (
                self.document.queries,
                RICH_DELIVERABLE_MAX_QUERIES,
                "rich_query_count_exceeded",
                f"at most {RICH_DELIVERABLE_MAX_QUERIES} SQL query definitions per document",
            ),
        ):
            if used > limit:
                raise RichPayloadValidationError(reason=reason, path=path, expected=expected)


class RichPayloadValidationError(ValueError):
    """Strict rich deliverable validation failure with model-retry guidance."""

    def __init__(
        self,
        *,
        reason: str,
        path: str,
        expected: str,
        received: Any | None = None,
        issues: list[dict[str, str]] | None = None,
        descriptor: dict[str, Any] | None = None,
    ) -> None:
        self.issues = issues or [{"reason": reason, "path": path, "expected": expected}]
        first = self.issues[0]
        reason = first["reason"]
        path = first["path"]
        expected = first["expected"]
        self.reason = reason
        self.path = path
        self.expected = expected
        self.received_type = type(received).__name__ if received is not None else None
        self.descriptor = descriptor
        super().__init__(f"{reason} at {path}: expected {expected}")

    def to_tool_result(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "rejected",
            "reason": self.reason,
            "path": self.path,
            "expected": self.expected,
            "issues": self.issues,
            "retry_guidance": (
                "Reissue write_deliverable(format='rich') with a renderer-neutral "
                "object matching the expected shape. Keep the required fallback "
                "content string in the top-level content argument."
            ),
            "valid_example": RICH_DELIVERABLE_VALID_EXAMPLE,
        }
        if self.descriptor is not None:
            result["retry_guidance"] = self.descriptor["retry_guidance"]
            result["valid_skeleton"] = self.descriptor["valid_skeleton"]
            result["presentation_descriptor"] = self.descriptor
        if self.received_type is not None:
            result["received_type"] = self.received_type
        return result


def _json_path(parent: str, child: str | int) -> str:
    if isinstance(child, int):
        return f"{parent}[{child}]"
    return f"{parent}.{child}" if parent else f"$.{child}"


@dataclass(frozen=True, slots=True)
class RichPresentationContract:
    """One registered presentation grammar applied after generic normalization."""

    name: str
    descriptor: dict[str, Any]
    validator: Callable[[dict[str, Any]], None]


_RICH_PRESENTATIONS: dict[str, RichPresentationContract] = {}


def register_rich_presentation(contract: RichPresentationContract) -> None:
    """Register one authoritative rich presentation contract."""

    if contract.name in _RICH_PRESENTATIONS:
        raise ValueError(f"rich presentation already registered: {contract.name}")
    _RICH_PRESENTATIONS[contract.name] = contract


def rich_presentation_descriptor(name: str) -> dict[str, Any] | None:
    contract = _RICH_PRESENTATIONS.get(name)
    return contract.descriptor if contract is not None else None


def _pulse_issue(
    path: str, expected: str, reason: str = "invalid_pulse_composition"
) -> dict[str, str]:
    return {"reason": reason, "path": path, "expected": expected}


def _rendered_nested_blocks(block: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every child block the renderer will dispatch for this block."""

    raw_blocks = block.get("blocks")
    children = raw_blocks if isinstance(raw_blocks, list) else block.get("children")
    nested = (
        [child for child in children if isinstance(child, dict)]
        if isinstance(children, list)
        else []
    )
    items = block.get("items")
    if block.get("type") in _ITEM_BACKED_BLOCK_TYPES and isinstance(items, list):
        nested.extend(item for item in items if isinstance(item, dict))
    return nested


def _count_block_types(block: dict[str, Any], block_types: set[str]) -> int:
    return int(block.get("type") in block_types) + sum(
        _count_block_types(child, block_types) for child in _rendered_nested_blocks(block)
    )


def _contains_block_type(block: dict[str, Any], block_types: set[str]) -> bool:
    return _count_block_types(block, block_types) > 0


def _pulse_markdown_issues(value: Any, path: str = "$") -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if isinstance(value, dict):
        if value.get("type") == "markdown":
            issues.append(
                _pulse_issue(
                    f"{path}.type",
                    "structured Pulse block instead of a markdown block",
                    "invalid_pulse_markdown",
                )
            )
        for key in ("content", "text", "body"):
            content = value.get(key)
            if not isinstance(content, str):
                continue
            if len(content) > 2_400:
                issues.append(
                    _pulse_issue(
                        f"{path}.{key}",
                        "concise content <= 2400 characters",
                        "pulse_content_too_large",
                    )
                )
            if re.search(r"(?im)^#{1,3}\s+(?:contents|table of contents)\s*$", content):
                issues.append(
                    _pulse_issue(
                        f"{path}.{key}",
                        "no table of contents",
                        "invalid_pulse_markdown",
                    )
                )
            if re.search(r"(?m)^#{1,3}\s+\d+(?:\.\d+)*[.)]?\s+", content):
                issues.append(
                    _pulse_issue(
                        f"{path}.{key}",
                        "no academic-numbered headings",
                        "invalid_pulse_markdown",
                    )
                )
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                issues.extend(_pulse_markdown_issues(child, _json_path(path, str(key))))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            issues.extend(_pulse_markdown_issues(child, _json_path(path, index)))
    return issues


def _walk_rendered_blocks(
    blocks: list[dict[str, Any]],
    *,
    parent_path: str = "$.blocks",
    inside_agenda: bool = False,
) -> list[tuple[dict[str, Any], str, bool]]:
    walked: list[tuple[dict[str, Any], str, bool]] = []
    for index, block in enumerate(blocks):
        path = f"{parent_path}[{index}]"
        block_inside_agenda = inside_agenda or block.get("type") == "day_agenda"
        walked.append((block, path, block_inside_agenda))
        children = _rendered_nested_blocks(block)
        if children:
            child_key = (
                "items"
                if block.get("type") in _ITEM_BACKED_BLOCK_TYPES
                and isinstance(block.get("items"), list)
                else "blocks"
            )
            walked.extend(
                _walk_rendered_blocks(
                    children,
                    parent_path=f"{path}.{child_key}",
                    inside_agenda=block_inside_agenda,
                )
            )
    return walked


def _nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _chart_data(block: dict[str, Any]) -> list[dict[str, Any]]:
    """Return points from the canonical chart series shape."""

    chart = normalize_chart(block)
    if chart is None:
        return []
    return [
        {
            "x": point.x,
            "y": list(point.y) if isinstance(point.y, tuple) else point.y,
        }
        for series in chart.series
        for point in series.points
    ]


def _usable_chart_data(block: dict[str, Any]) -> list[dict[str, Any]]:
    usable: list[dict[str, Any]] = []
    for item in _chart_data(block):
        x = item.get("x")
        value = item.get("y")
        if (
            not (
                _nonempty_text(x)
                or (isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x))
            )
            or isinstance(value, bool)
            or not isinstance(value, (int, float, list))
        ):
            continue
        values = value if isinstance(value, list) and len(value) == 2 else [value]
        if not all(
            isinstance(candidate, (int, float))
            and not isinstance(candidate, bool)
            and math.isfinite(candidate)
            for candidate in values
        ):
            continue
        usable.append(item)
    return usable


def _iso_timestamp_with_offset(value: Any) -> bool:
    if not _nonempty_text(value):
        return False
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _renderable_figure_source(block: dict[str, Any]) -> bool:
    source = block.get("src") if _nonempty_text(block.get("src")) else block.get("url")
    if not _nonempty_text(source):
        return False
    normalized = str(source).strip()
    if re.match(r"^data:image/(?:png|jpeg|gif|webp);base64,[a-z0-9+/=\s]+$", normalized, re.I):
        return True
    if not normalized.lower().startswith("data:image/svg+xml,"):
        return False
    svg = unquote(normalized.split(",", 1)[1]).strip()
    return bool(
        svg.lower().startswith("<svg")
        and len(svg) <= 100_000
        and re.search(
            r"<(?:script|foreignobject|image|use)\b|"
            r"\bon[a-z]+\s*=|\b(?:href|xlink:href)\s*=|url\s*\(",
            svg,
            re.I,
        )
        is None
    )


_TRIVIAL_CHART_RE = re.compile(
    r"\b(?:sample|collector|source|story|item|result|unavailable)\s+(?:count|total)s?\b",
    re.IGNORECASE,
)


def _renderable_media(block: dict[str, Any]) -> bool:
    media = block.get("media")
    if not isinstance(media, dict):
        return False
    if any(_nonempty_text(media.get(key)) for key in ("ref", "artifact_id", "content_ref", "key")):
        return True
    source = next(
        (
            str(media[key]).strip()
            for key in ("src", "url", "href")
            if _nonempty_text(media.get(key))
        ),
        "",
    )
    return bool(re.match(r"^https://[^\s]+$", source, re.IGNORECASE))


def _chart_quality(block: dict[str, Any]) -> tuple[bool, list[str]]:
    data = _usable_chart_data(block)
    issues: list[str] = []
    chart_type = str(block.get("chart_type") or "").strip().lower()
    if chart_type == "line" and (
        len(data) < 3 or len({str(item["x"]).strip() for item in data}) < 3
    ):
        issues.append("line chart with at least 3 usable observations")
    elif chart_type != "line" and len(data) < 2:
        issues.append("chart with at least 2 usable observations")
    values = [
        candidate
        for item in data
        for candidate in (item["y"] if isinstance(item["y"], list) else [item["y"]])
    ]
    if not any(value != 0 for value in values):
        issues.append("chart with non-trivial values")
    if not (
        _nonempty_text(block.get("source"))
        or _nonempty_text(block.get("source_id"))
        or _nonempty_text(block.get("source_url"))
        or (
            isinstance(block.get("source_ids"), list)
            and any(_nonempty_text(source_id) for source_id in block["source_ids"])
        )
    ):
        issues.append("chart source")
    if not _iso_timestamp_with_offset(block.get("observed_at")):
        issues.append("chart ISO-8601 timestamp with explicit offset")
    chart_text = " ".join(str(block.get(key) or "") for key in ("title", "description", "label"))
    if _TRIVIAL_CHART_RE.search(chart_text):
        issues.append("decision-relevant chart instead of a sample/count chart")
    return not issues, issues


def _story_source_refs(block: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    source_id = block.get("source_id")
    if _nonempty_text(source_id):
        refs.add(str(source_id).strip())
    source_ids = block.get("source_ids")
    if isinstance(source_ids, list):
        refs.update(str(item).strip() for item in source_ids if _nonempty_text(item))
    citations = block.get("citations")
    if isinstance(citations, list):
        for citation in citations:
            if _nonempty_text(citation):
                refs.add(str(citation).strip())
            elif isinstance(citation, dict) and _nonempty_text(citation.get("source_id")):
                refs.add(str(citation["source_id"]).strip())
    return refs


def _absolute_url(value: Any) -> bool:
    return _nonempty_text(value) and re.match(r"^https?://[^\s]+$", str(value).strip()) is not None


def _story_has_link(block: dict[str, Any], allowed_urls: set[str]) -> bool:
    destinations: set[str] = set()
    from cognis.rendering.deliverables import _markdown_to_html

    for key in ("content", "answer", "text", "body"):
        value = block.get(key)
        if not isinstance(value, str):
            continue
        destinations.update(
            html.unescape(match.group(1))
            for match in re.finditer(
                r"<a\s+[^>]*href=[\"'](https?://[^\"']+)[\"']",
                _markdown_to_html(value),
                re.IGNORECASE,
            )
        )
    return bool(destinations & allowed_urls)


def _media_quality_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rendered: list[dict[str, Any]] = []
    walked = [
        entry
        for root, path in rich_block_roots(payload)
        for entry in _walk_rendered_blocks(root, parent_path=path)
    ]
    for block, _path, _inside_agenda in walked:
        media = block.get("media")
        if isinstance(media, dict):
            rendered.append({"type": block.get("type"), **media})
        elif block.get("type") == "figure":
            rendered.append(block)
    assets = [
        asset
        for asset in payload.get("assets", [])
        if isinstance(asset, dict)
        and str(asset.get("type") or asset.get("kind") or "").lower() in {"image", "photo"}
    ]
    return [*rendered, *assets]


def pulse_quality_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    """Return structural, measurable Pulse quality evidence for evaluators."""

    walked = [
        entry
        for root, path in rich_block_roots(payload)
        for entry in _walk_rendered_blocks(root, parent_path=path)
    ]
    charts = [block for block, _path, _agenda in walked if block.get("type") == "chart"]
    meaningful_charts = [block for block in charts if _chart_quality(block)[0]]
    rendered_media = [
        block
        for block, _path, inside_agenda in walked
        if not inside_agenda
        and (
            (block.get("type") == "figure" and _renderable_figure_source(block))
            or _renderable_media(block)
        )
    ]
    accordions = [block for block, _path, _agenda in walked if block.get("type") == "accordion"]
    story_items = [
        item
        for accordion in accordions
        for item in _rendered_nested_blocks(accordion)
        if item.get("type") in {"card", "section", "research_answer"}
    ]
    source_urls = {
        str(source["id"]).strip(): str(source["url"]).strip()
        for source in payload.get("sources", [])
        if isinstance(source, dict)
        and _nonempty_text(source.get("id"))
        and _absolute_url(source.get("url"))
    }
    cited_stories = [
        story
        for story in story_items
        if (refs := _story_source_refs(story) & set(source_urls))
        and _story_has_link(
            story,
            {
                *(
                    str(story[key]).strip()
                    for key in ("url", "source_url")
                    if _absolute_url(story.get(key))
                ),
                *(source_urls[ref] for ref in refs),
            },
        )
    ]
    media_items = _media_quality_items(payload)
    unavailable_blocks = [
        block
        for block, _path, _agenda in walked
        if str(block.get("status") or "").lower() == "unavailable"
        or block.get("degraded_data") is True
    ]
    return {
        "visual_count": len(rendered_media) + len(meaningful_charts),
        "meaningful_chart_count": len(meaningful_charts),
        "cited_story_count": len(cited_stories),
        "uncited_story_count": len(story_items) - len(cited_stories),
        "article_count": len(story_items),
        "article_media_count": sum(_renderable_media(story) for story in story_items),
        "article_citation_count": len(cited_stories),
        "media_count": len(media_items),
        "media_alt_count": sum(_nonempty_text(item.get("alt")) for item in media_items),
        "media_source_count": sum(
            _nonempty_text(item.get("provenance"))
            or _nonempty_text(item.get("source"))
            or _nonempty_text(item.get("source_url"))
            for item in media_items
        ),
        "source_count": len(payload.get("sources", [])),
        "collapsible_count": len(accordions),
        "unavailable_count": len(unavailable_blocks),
    }


def _validate_pulse_v2(payload: dict[str, Any]) -> None:
    blocks = payload["blocks"]
    metadata = payload["metadata"]
    issues: list[dict[str, str]] = []
    expected_types = [
        "hero",
        "dashboard",
        "day_agenda",
        "columns",
        "section",
        "section",
        "callout",
        "source_list",
    ]
    types = [str(block.get("type") or "") for block in blocks]
    if metadata.get("pulse_variant") != "daily":
        issues.append(_pulse_issue("$.metadata.pulse_variant", "'daily' for Pulse v2"))
    if types != expected_types:
        issues.append(
            _pulse_issue(
                "$.blocks",
                "exact Pulse v2 daily slot sequence from the returned valid_skeleton",
            )
        )
    if sum(_count_block_types(block, {"hero"}) for block in blocks) != 1:
        issues.append(_pulse_issue("$.blocks[0]", "exactly one hero in the first slot"))

    if len(blocks) > 1:
        signal_children = _rendered_nested_blocks(blocks[1])
        metrics = [child for child in signal_children if child.get("type") == "metric"]
        if len(metrics) not in {3, 4} or len(metrics) != len(signal_children):
            issues.append(
                _pulse_issue(
                    "$.blocks[1].blocks",
                    "exactly 3-4 metric blocks in the icon signal dashboard",
                    "invalid_pulse_block",
                )
            )
        for index, metric in enumerate(metrics):
            if not _nonempty_text(metric.get("icon")):
                issues.append(
                    _pulse_issue(
                        f"$.blocks[1].blocks[{index}].icon",
                        "non-empty icon identifier",
                        "invalid_pulse_block",
                    )
                )

    if len(blocks) > 2:
        agenda = blocks[2]
        if agenda.get("compact") is not True:
            issues.append(_pulse_issue("$.blocks[2].compact", "true"))
        if len(agenda.get("items", [])) > 6 or len(agenda.get("tasks", [])) > 4:
            issues.append(
                _pulse_issue(
                    "$.blocks[2]",
                    "compact agenda with at most 6 items and 4 tasks",
                    "pulse_content_too_large",
                )
            )

    if len(blocks) > 3:
        feature_children = _rendered_nested_blocks(blocks[3])
        if (
            len(feature_children) != 2
            or feature_children[0].get("type") not in {"card", "research_answer"}
            or feature_children[1].get("type") != "stack"
        ):
            issues.append(
                _pulse_issue(
                    "$.blocks[3].blocks",
                    "feature card/research_answer followed by an action stack",
                    "invalid_pulse_block",
                )
            )
        elif not 1 <= len(_rendered_nested_blocks(feature_children[1])) <= 3:
            issues.append(
                _pulse_issue(
                    "$.blocks[3].blocks[1].blocks",
                    "1-3 bounded action cards",
                    "invalid_pulse_block",
                )
            )
        else:
            for index, action in enumerate(_rendered_nested_blocks(feature_children[1])):
                if action.get("type") not in {"card", "action"} or _rendered_nested_blocks(action):
                    issues.append(
                        _pulse_issue(
                            f"$.blocks[3].blocks[1].blocks[{index}]",
                            "leaf action card",
                            "invalid_pulse_block",
                        )
                    )

    accordions: list[dict[str, Any]] = []
    if len(blocks) > 4:
        news_children = _rendered_nested_blocks(blocks[4])
        accordions = [child for child in news_children if child.get("type") == "accordion"]
        if len(accordions) != 2 or len(news_children) != len(accordions):
            issues.append(
                _pulse_issue(
                    "$.blocks[4].blocks",
                    "exactly two cited News and AI accordion groups with no direct story cards",
                    "invalid_pulse_block",
                )
            )

    sources = payload.get("sources", [])
    source_urls = {
        str(source["id"]).strip(): str(source["url"]).strip()
        for source in sources
        if isinstance(source, dict)
        and _nonempty_text(source.get("id"))
        and _absolute_url(source.get("url"))
    }
    for accordion_index, accordion in enumerate(accordions):
        stories = _rendered_nested_blocks(accordion)
        if not stories:
            issues.append(
                _pulse_issue(
                    f"$.blocks[4].blocks[{accordion_index}].items",
                    "at least one linked and cited story",
                )
            )
        for story_index, story in enumerate(stories):
            path = f"$.blocks[4].blocks[{accordion_index}].items[{story_index}]"
            if story.get("type") not in {"card", "section", "research_answer"}:
                issues.append(
                    _pulse_issue(
                        f"{path}.type",
                        "card, section, or research_answer story",
                        "invalid_pulse_block",
                    )
                )
            if _rendered_nested_blocks(story):
                issues.append(
                    _pulse_issue(
                        f"{path}.blocks",
                        "leaf story block without nested rendered stories",
                        "invalid_pulse_block",
                    )
                )
            refs = _story_source_refs(story) & set(source_urls)
            if not refs:
                issues.append(_pulse_issue(f"{path}.source_id", "citation to a declared source"))
            story_urls = {
                str(story[key]).strip()
                for key in ("url", "source_url")
                if _absolute_url(story.get(key))
            }
            if not story_urls:
                issues.append(_pulse_issue(f"{path}.url", "absolute story URL"))
            if not _story_has_link(
                story,
                {*story_urls, *(source_urls[ref] for ref in refs)},
            ):
                issues.append(
                    _pulse_issue(
                        f"{path}.content",
                        "inline absolute Markdown link rendered in generic fallback",
                    )
                )

    walked = _walk_rendered_blocks(blocks)
    for block, path, _inside_agenda in walked:
        if block.get("type") != "card" or str(block.get("variant") or "").lower() != "visual":
            continue
        media = block.get("media")
        if not _renderable_media(block):
            issues.append(
                _pulse_issue(
                    f"{path}.media",
                    "renderer-safe image media for visual editorial card",
                    "invalid_pulse_visual",
                )
            )
            continue
        if not isinstance(media, dict) or not _nonempty_text(media.get("alt")):
            issues.append(_pulse_issue(f"{path}.media.alt", "specific non-empty image alt text"))
        if not isinstance(media, dict) or not (
            _nonempty_text(media.get("provenance"))
            or _nonempty_text(media.get("source"))
            or _nonempty_text(media.get("source_url"))
        ):
            issues.append(_pulse_issue(f"{path}.media.provenance", "image provenance/source"))
    for block, path, inside_agenda in walked:
        if block.get("type") != "chart" or inside_agenda:
            continue
        _meaningful, chart_issues = _chart_quality(block)
        for expected in chart_issues:
            issues.append(_pulse_issue(path, expected, "invalid_pulse_visual"))
    if len(blocks) > 5:
        monitor_quality = pulse_quality_metadata(
            {
                **payload,
                "blocks": [blocks[5]],
                "assets": [],
            }
        )
        if monitor_quality["visual_count"] < 1:
            issues.append(
                _pulse_issue(
                    "$.blocks[5]",
                    "monitoring section containing a non-agenda figure or meaningful chart",
                    "invalid_pulse_visual",
                )
            )

    media_items = _media_quality_items(payload)
    for index, media in enumerate(media_items):
        if (
            media.get("type") == "figure"
            and not _renderable_figure_source(media)
            and not any(
                _nonempty_text(media.get(key))
                for key in ("ref", "artifact_id", "content_ref", "key")
            )
        ):
            issues.append(
                _pulse_issue(
                    f"$.media[{index}].src",
                    "renderer-supported figure src or url",
                    "invalid_pulse_visual",
                )
            )
        if not _nonempty_text(media.get("alt")):
            issues.append(_pulse_issue(f"$.media[{index}].alt", "non-empty image alt text"))
        if not (
            _nonempty_text(media.get("provenance"))
            or _nonempty_text(media.get("source"))
            or _nonempty_text(media.get("source_url"))
        ):
            issues.append(
                _pulse_issue(
                    f"$.media[{index}].provenance",
                    "image provenance/source",
                )
            )

    quality = pulse_quality_metadata(payload)
    if quality["visual_count"] < 1:
        issues.append(
            _pulse_issue(
                "$.blocks[5]",
                "at least one non-agenda figure/artifact media or meaningful chart",
                "invalid_pulse_visual",
            )
        )
    if quality["uncited_story_count"] > 0:
        issues.append(_pulse_issue("$.blocks[4]", "all News and AI stories linked and cited"))
    if quality["unavailable_count"] > 1:
        issues.append(
            _pulse_issue(
                "$.blocks",
                "at most one compact unavailable/degraded-data signal",
                "pulse_content_too_large",
            )
        )

    if blocks and blocks[-1].get("numbered") is not True:
        issues.append(_pulse_issue("$.blocks[7].numbered", "true"))
    expected_numbers = list(range(1, len(sources) + 1))
    received_numbers = [
        source.get("number") if isinstance(source, dict) else None for source in sources
    ]
    if not sources or received_numbers != expected_numbers:
        issues.append(
            _pulse_issue(
                "$.sources",
                "non-empty sources numbered sequentially from 1",
            )
        )
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or not (
            _nonempty_text(source.get("id"))
            and _nonempty_text(source.get("title"))
            and _absolute_url(source.get("url"))
        ):
            issues.append(
                _pulse_issue(
                    f"$.sources[{index}]",
                    "numbered source with non-empty id/title and absolute URL",
                )
            )

    toc = metadata.get("toc")
    if (toc is not None and toc is not False) or metadata.get("show_toc") is True:
        issues.append(_pulse_issue("$.metadata.toc", "false or omitted", "invalid_pulse_markdown"))
    issues.extend(_pulse_markdown_issues(blocks, "$.blocks"))
    if issues:
        raise RichPayloadValidationError(
            reason=issues[0]["reason"],
            path=issues[0]["path"],
            expected=issues[0]["expected"],
            issues=issues[:20],
            descriptor=PULSE_PRESENTATION_DESCRIPTOR,
        )


def _validate_pulse(payload: dict[str, Any]) -> None:
    blocks = payload["blocks"]
    metadata = payload["metadata"]
    version = metadata.get("pulse_version", 1)
    if version == 2:
        _validate_pulse_v2(payload)
        return
    if version != 1:
        raise RichPayloadValidationError(
            reason="unsupported_pulse_version",
            path="$.metadata.pulse_version",
            expected="2 for new writes, or 1/omitted for persisted Pulse v1",
            received=version,
            descriptor=PULSE_PRESENTATION_DESCRIPTOR,
        )
    issues: list[dict[str, str]] = []
    if not 7 <= len(blocks) <= 10:
        issues.append(_pulse_issue("$.blocks", "7-10 bounded top-level Pulse blocks"))
    types = [str(block.get("type") or "") for block in blocks]
    hero_count = sum(_count_block_types(block, {"hero"}) for block in blocks)
    if hero_count != 1 or not types or types[0] != "hero":
        issues.append(_pulse_issue("$.blocks[0]", "exactly one hero in the first slot"))
    if len(blocks) > 1:
        signal = blocks[1]
        signal_type = signal.get("type")
        signal_children = _rendered_nested_blocks(signal)
        metric_count = sum(child.get("type") == "metric" for child in signal_children)
        if signal_type not in {"grid", "dashboard"} or metric_count not in {3, 4}:
            issues.append(
                _pulse_issue(
                    "$.blocks[1]",
                    "one grid/dashboard containing exactly 3-4 metric blocks",
                    "invalid_pulse_block",
                )
            )
        if len(signal_children) != metric_count:
            issues.append(
                _pulse_issue(
                    "$.blocks[1].blocks",
                    "metric blocks only",
                    "invalid_pulse_block",
                )
            )
    if len(blocks) >= 2:
        if blocks[-2].get("type") != "callout":
            issues.append(_pulse_issue(f"$.blocks[{len(blocks) - 2}]", "closing callout"))
        if blocks[-1].get("type") != "source_list":
            issues.append(
                _pulse_issue(f"$.blocks[{len(blocks) - 1}]", "source_list as final block")
            )

    middle = blocks[2:-2]
    allowed_middle = {"day_agenda", "columns", "section", "stack", "card_grid", "dashboard"}
    for index, block in enumerate(middle, start=2):
        if block.get("type") not in allowed_middle:
            issues.append(
                _pulse_issue(
                    f"$.blocks[{index}].type",
                    f"one of {sorted(allowed_middle)}",
                    "invalid_pulse_block",
                )
            )
        children = _rendered_nested_blocks(block)
        if len(children) > 6:
            issues.append(
                _pulse_issue(
                    f"$.blocks[{index}].blocks",
                    "at most 6 child blocks",
                    "pulse_content_too_large",
                )
            )
        if block.get("type") == "columns" and not 2 <= len(children) <= 3:
            issues.append(
                _pulse_issue(
                    f"$.blocks[{index}].blocks",
                    "2-3 column children",
                    "invalid_pulse_block",
                )
            )

    monitor_types = {"figure", "chart", "metric"}
    if not any(_contains_block_type(block, monitor_types) for block in middle):
        issues.append(
            _pulse_issue(
                "$.blocks",
                "at least one monitoring figure, chart, or metric in the content slots",
            )
        )

    toc = metadata.get("toc")
    if (toc is not None and toc is not False) or metadata.get("show_toc") is True:
        issues.append(_pulse_issue("$.metadata.toc", "false or omitted", "invalid_pulse_markdown"))
    publication = metadata.get("publication")
    if publication is True or (
        isinstance(publication, dict)
        and any(
            publication.get(key) is True for key in ("numbering", "number_figures", "number_tables")
        )
    ):
        issues.append(
            _pulse_issue(
                "$.metadata.publication",
                "academic numbering disabled",
                "invalid_pulse_markdown",
            )
        )
    issues.extend(_pulse_markdown_issues(blocks, "$.blocks"))

    variant = metadata.get("pulse_variant")
    if variant is not None and variant != "daily":
        issues.append(_pulse_issue("$.metadata.pulse_variant", "'daily' or omitted"))
    if variant == "daily":
        daily_types: list[str | tuple[str, ...]] = [
            "hero",
            ("grid", "dashboard"),
            "day_agenda",
            "columns",
            "section",
            "section",
            "callout",
            "source_list",
        ]
        if len(types) != len(daily_types):
            issues.append(
                _pulse_issue(
                    "$.blocks",
                    "exact daily slot sequence from the returned valid_skeleton",
                )
            )
        else:
            for index, expected in enumerate(daily_types):
                accepted: set[str] = set(expected) if isinstance(expected, tuple) else {expected}
                if types[index] not in accepted:
                    issues.append(
                        _pulse_issue(
                            f"$.blocks[{index}].type",
                            f"daily slot {index}: one of {sorted(accepted)}",
                        )
                    )
        if types.count("day_agenda") != 1:
            issues.append(_pulse_issue("$.blocks[2]", "exactly one day_agenda in the daily slot"))
        if len(blocks) > 5 and not _contains_block_type(blocks[5], monitor_types):
            issues.append(
                _pulse_issue(
                    "$.blocks[5]",
                    "daily monitoring section containing a figure, chart, or metric",
                )
            )

    if issues:
        raise RichPayloadValidationError(
            reason=issues[0]["reason"],
            path=issues[0]["path"],
            expected=issues[0]["expected"],
            issues=issues[:12],
            descriptor=PULSE_PRESENTATION_DESCRIPTOR,
        )


register_rich_presentation(
    RichPresentationContract(
        name="pulse",
        descriptor=PULSE_PRESENTATION_DESCRIPTOR,
        validator=_validate_pulse,
    )
)


def _validate_dashboard(payload: dict[str, Any]) -> None:
    title = payload.get("title")
    if not _nonempty_text(title):
        raise RichPayloadValidationError(
            reason="invalid_dashboard_title",
            path="$.title",
            expected="non-empty dashboard title",
            received=title,
            descriptor=DASHBOARD_PRESENTATION_DESCRIPTOR,
        )
    walked = [
        entry
        for blocks, path in rich_block_roots(payload)
        for entry in _walk_rendered_blocks(blocks, parent_path=path)
    ]
    signal_count = sum(
        block.get("type") in {"metric", "status"} for block, _path, _inside_agenda in walked
    )
    data_count = sum(
        block.get("type") in {"table", "data_table", "chart"}
        for block, _path, _inside_agenda in walked
    )
    # A custom block is the working area of a micro app; it replaces the signal and
    # data minimums of an operational dashboard.
    is_app = any(block.get("type") == "custom" for block, _path, _inside_agenda in walked)
    card_count = sum(block.get("type") == "card" for block, _path, _inside_agenda in walked)
    markdown_count = sum(block.get("type") == "markdown" for block, _path, _inside_agenda in walked)
    issues: list[dict[str, str]] = []
    if signal_count < 2 and not is_app:
        issues.append(
            {
                "reason": "invalid_dashboard_composition",
                "path": "$.blocks",
                "expected": "at least two metric or status blocks",
            }
        )
    if data_count < 1 and not is_app:
        issues.append(
            {
                "reason": "invalid_dashboard_composition",
                "path": "$.blocks",
                "expected": "at least one table, data_table or chart block, or a custom app",
            }
        )
    if card_count >= 4 and card_count > signal_count:
        issues.append(
            {
                "reason": "invalid_dashboard_composition",
                "path": "$.blocks",
                "expected": "dashboard signals and data instead of a card-dominated composition",
            }
        )
    if markdown_count > 2 or any(
        len(_block_text_for_validation(block)) > 2_400
        for block, _path, _inside_agenda in walked
        if block.get("type") in {"markdown", "section"}
    ):
        issues.append(
            {
                "reason": "invalid_dashboard_composition",
                "path": "$.blocks",
                "expected": "concise dashboard content instead of long-form prose",
            }
        )
    if issues:
        raise RichPayloadValidationError(
            reason=issues[0]["reason"],
            path=issues[0]["path"],
            expected=issues[0]["expected"],
            issues=issues,
            descriptor=DASHBOARD_PRESENTATION_DESCRIPTOR,
        )
    payload["metadata"]["presentation"] = "dashboard"
    payload["metadata"]["canvas"] = "wide"
    payload["metadata"]["density"] = "compact"


def _block_text_for_validation(block: dict[str, Any]) -> str:
    return " ".join(
        value for key in ("content", "text", "body") if isinstance((value := block.get(key)), str)
    )


register_rich_presentation(
    RichPresentationContract(
        name="dashboard",
        descriptor=DASHBOARD_PRESENTATION_DESCRIPTOR,
        validator=_validate_dashboard,
    )
)


def _validate_string_caps(value: Any, path: str) -> None:
    if isinstance(value, str):
        if len(value) > RICH_DELIVERABLE_MAX_STRING_LENGTH:
            raise RichPayloadValidationError(
                reason="rich_string_too_long",
                path=path,
                expected=f"string length <= {RICH_DELIVERABLE_MAX_STRING_LENGTH} characters",
                received=value,
            )
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_string_caps(item, _json_path(path, index))
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _validate_string_caps(item, _json_path(path, str(key)))


def _validate_array_of_objects(value: Any, path: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RichPayloadValidationError(
            reason="invalid_rich_container",
            path=path,
            expected="array of objects",
            received=value,
        )
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        item_path = _json_path(path, index)
        if not isinstance(item, dict):
            raise RichPayloadValidationError(
                reason="invalid_rich_container_item",
                path=item_path,
                expected="object",
                received=item,
            )
        _validate_string_caps(item, item_path)
        normalized.append(dict(item))
    return normalized


def _dataset_row_count(datasets: list[dict[str, Any]]) -> int:
    total = 0
    for dataset in datasets:
        rows = dataset.get("rows")
        data = dataset.get("data")
        if isinstance(rows, list):
            total += len(rows)
        elif isinstance(data, list):
            total += len(data)
    return total


def _agenda_text(value: Any) -> str | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


_AGENDA_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})$",
    re.IGNORECASE,
)


def _agenda_timestamp(value: Any) -> str | None:
    """Accept a full ISO datetime with ``T`` and an explicit ``Z``/numeric offset."""
    text = _agenda_text(value)
    if text is None or _AGENDA_TIMESTAMP_RE.fullmatch(text) is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.isoformat() if parsed.tzinfo is not None else None


def _canonical_value(value: dict[str, Any], canonical: str, *aliases: str) -> Any:
    if canonical in value:
        return value[canonical]
    return next((value[alias] for alias in aliases if alias in value), None)


_AGENDA_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*$")


def _agenda_timezone(value: Any) -> str | None:
    timezone = _agenda_text(value)
    if timezone is None or _AGENDA_TIMEZONE_RE.fullmatch(timezone) is None:
        return None
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return timezone


def _normalize_day_agenda(block: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(block)
    normalized["timezone"] = _agenda_timezone(block.get("timezone"))
    date = _agenda_text(block.get("date"))
    if date:
        try:
            date = datetime.strptime(date, "%Y-%m-%d").date().isoformat()
        except ValueError:
            date = None
    normalized["date"] = date
    normalized["now"] = _agenda_timestamp(_canonical_value(block, "now", "now_iso"))
    normalized.pop("now_iso", None)

    raw_items = _canonical_value(block, "items", "events")
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            title = _agenda_text(_canonical_value(raw, "title", "label"))
            if title is None:
                continue
            all_day = _canonical_value(raw, "all_day", "allDay") is True
            start = _agenda_timestamp(_canonical_value(raw, "start", "start_iso", "start_time"))
            end = _agenda_timestamp(_canonical_value(raw, "end", "end_iso", "end_time"))
            if not all_day and start is None:
                continue
            if (
                start
                and end
                and datetime.fromisoformat(end).timestamp()
                < datetime.fromisoformat(start).timestamp()
            ):
                end = None
            item = {
                "title": title,
                "all_day": all_day,
                "start": start,
                "end": end,
                "location": _agenda_text(raw.get("location")),
                "description": _agenda_text(raw.get("description")),
                "kind": "free" if raw.get("kind") == "free" else "event",
                "source_id": _agenda_text(_canonical_value(raw, "source_id", "source")),
            }
            items.append({key: value for key, value in item.items() if value is not None})
    normalized["items"] = items
    normalized.pop("events", None)

    tasks: list[dict[str, Any]] = []
    if isinstance(block.get("tasks"), list):
        for raw in block["tasks"]:
            if not isinstance(raw, dict):
                continue
            title = _agenda_text(_canonical_value(raw, "title", "content"))
            if title is None:
                continue
            task = {
                "title": title,
                "due": _agenda_timestamp(_canonical_value(raw, "due", "due_at")),
                "priority": _agenda_text(raw.get("priority")),
                "source_id": _agenda_text(_canonical_value(raw, "source_id", "source")),
            }
            tasks.append({key: value for key, value in task.items() if value is not None})
    normalized["tasks"] = tasks
    source = block.get("source")
    if isinstance(source, dict):
        normalized["source"] = {
            key: text
            for key in ("id", "label", "url")
            if (text := _agenda_text(source.get(key))) is not None
        }
        refreshed_at = _agenda_timestamp(
            _canonical_value(source, "refreshed_at", "refreshed_at_iso")
        )
        if refreshed_at:
            normalized["source"]["refreshed_at"] = refreshed_at
    else:
        source_id = _agenda_text(source)
        normalized["source"] = {"id": source_id} if source_id else {}
    return normalized


def _chart_validation_error(
    *,
    reason: str,
    path: str,
    expected: str,
    received: Any,
) -> NoReturn:
    raise RichPayloadValidationError(
        reason=reason,
        path=path,
        expected=expected,
        received=received,
    )


def _is_finite_chart_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _validate_progress(value: Any, path: str) -> None:
    if not isinstance(value, dict):
        raise RichPayloadValidationError(
            reason="invalid_rich_progress",
            path=path,
            expected="object with numeric value, positive numeric max, and optional label",
            received=value,
        )
    unknown = set(value) - {"value", "max", "label"}
    if unknown:
        key = min(unknown)
        raise RichPayloadValidationError(
            reason="invalid_rich_progress_field",
            path=_json_path(path, key),
            expected="one of value, max, label",
            received=value[key],
        )
    progress_value = value.get("value")
    maximum = value.get("max")
    if not _is_finite_chart_number(progress_value):
        raise RichPayloadValidationError(
            reason="invalid_rich_progress_value",
            path=_json_path(path, "value"),
            expected="finite number in range 0..max",
            received=progress_value,
        )
    if not _is_finite_chart_number(maximum):
        raise RichPayloadValidationError(
            reason="invalid_rich_progress_max",
            path=_json_path(path, "max"),
            expected="positive finite number",
            received=maximum,
        )
    numeric_value = float(cast(int | float, progress_value))
    numeric_maximum = float(cast(int | float, maximum))
    if numeric_maximum <= 0:
        raise RichPayloadValidationError(
            reason="invalid_rich_progress_max",
            path=_json_path(path, "max"),
            expected="positive finite number",
            received=maximum,
        )
    if numeric_value < 0 or numeric_value > numeric_maximum:
        raise RichPayloadValidationError(
            reason="invalid_rich_progress_value",
            path=_json_path(path, "value"),
            expected="finite number in range 0..max",
            received=progress_value,
        )
    label = value.get("label")
    if label is not None and not isinstance(label, str):
        raise RichPayloadValidationError(
            reason="invalid_rich_progress_label",
            path=_json_path(path, "label"),
            expected="string or omitted",
            received=label,
        )


def _validate_table_cell(value: Any, path: str) -> None:
    if not isinstance(value, dict):
        return
    cell_type = value.get("type")
    if cell_type not in RICH_TABLE_CELL_TYPES:
        raise RichPayloadValidationError(
            reason="invalid_rich_table_cell_type",
            path=_json_path(path, "type"),
            expected=f"one of {list(RICH_TABLE_CELL_TYPES)}",
            received=cell_type,
        )
    allowed = {"type", "value", "label", "tone", "emphasis", "align"}
    if cell_type == "progress":
        allowed.add("max")
    unknown = set(value) - allowed
    if unknown:
        key = min(unknown)
        raise RichPayloadValidationError(
            reason="invalid_rich_table_cell_field",
            path=_json_path(path, key),
            expected=f"one of {sorted(allowed)}",
            received=value[key],
        )
    if "value" not in value:
        raise RichPayloadValidationError(
            reason="missing_rich_table_cell_value",
            path=_json_path(path, "value"),
            expected="canonical scalar value",
            received=None,
        )
    canonical = value["value"]
    if cell_type in {"number", "progress"}:
        valid_value = _is_finite_chart_number(canonical)
        expected_value = "finite number"
    else:
        valid_value = isinstance(canonical, (str, int, float, bool)) and (
            not isinstance(canonical, float) or math.isfinite(canonical)
        )
        expected_value = "JSON scalar"
    if not valid_value:
        raise RichPayloadValidationError(
            reason="invalid_rich_table_cell_value",
            path=_json_path(path, "value"),
            expected=expected_value,
            received=canonical,
        )
    for key, values in (
        ("tone", RICH_SEMANTIC_TONES),
        ("emphasis", RICH_TABLE_CELL_EMPHASIS),
        ("align", RICH_TABLE_CELL_ALIGNMENTS),
    ):
        field = value.get(key)
        if field is not None and field not in values:
            raise RichPayloadValidationError(
                reason=f"invalid_rich_table_cell_{key}",
                path=_json_path(path, key),
                expected=f"one of {list(values)} or omitted",
                received=field,
            )
    label = value.get("label")
    if label is not None and not isinstance(label, str):
        raise RichPayloadValidationError(
            reason="invalid_rich_table_cell_label",
            path=_json_path(path, "label"),
            expected="string or omitted",
            received=label,
        )
    if cell_type == "progress":
        _validate_progress(
            {"value": canonical, "max": value.get("max"), **({"label": label} if label else {})},
            path,
        )


RICH_TABLE_FOOTER_AGGREGATES = ("sum", "avg", "min", "max", "count")
_VALUE_FORMAT_BLOCK_TYPES = frozenset({"chart", "metric", "table", "data_table"})


def _validate_decimals(value: Any, path: str) -> None:
    if type(value) is not int or not 0 <= value <= 10:
        raise RichPayloadValidationError(
            reason="invalid_rich_decimals",
            path=path,
            expected="integer 0..10 or omitted (automatic)",
            received=value,
        )


def _validate_number_format(value: Any, path: str) -> None:
    from cognis.rendering.value_format import number_format_error

    error = number_format_error(value)
    if error:
        raise RichPayloadValidationError(
            reason="invalid_rich_number_format",
            path=path,
            expected=f"{{locale?, grouping?}}: {error}",
            received=value,
        )


def _validate_unit_fields(owner: dict[str, Any], path: str) -> None:
    """Validate ``unit``/``decimals`` on a chart series, metric or table column."""

    from cognis.rendering.value_format import unit_error

    if "unit" in owner:
        error = unit_error(owner["unit"])
        if error:
            raise RichPayloadValidationError(
                reason="invalid_rich_unit",
                path=_json_path(path, "unit"),
                expected=error,
                received=owner["unit"],
            )
    if "decimals" in owner:
        _validate_decimals(owner["decimals"], _json_path(path, "decimals"))


def _validate_value_formatting(block: dict[str, Any], block_type: str, path: str) -> None:
    """Validate unit, decimals, number_format and column footers of numeric blocks."""

    if block_type not in _VALUE_FORMAT_BLOCK_TYPES:
        return
    if "number_format" in block:
        _validate_number_format(block["number_format"], _json_path(path, "number_format"))
    if block_type == "metric":
        # metric.unit predates unit IDs: free text stays a suffix label.
        if "decimals" in block:
            _validate_decimals(block["decimals"], _json_path(path, "decimals"))
        tone = block.get("tone")
        # Metric tones were free text before validation existed; stored documents
        # use the success/danger aliases the viewer still renders.
        if isinstance(tone, str) and TONE_ALIASES.get(tone, tone) not in RICH_SEMANTIC_TONES:
            raise RichPayloadValidationError(
                reason="invalid_metric_tone",
                path=_json_path(path, "tone"),
                expected=f"one of {list(RICH_SEMANTIC_TONES)}",
                received=tone,
            )
    if block_type not in {"table", "data_table"}:
        return
    columns = block.get("columns")
    if not isinstance(columns, list):
        return
    for index, column in enumerate(columns):
        if not isinstance(column, dict):
            continue
        column_path = _json_path(_json_path(path, "columns"), index)
        _validate_unit_fields(column, column_path)
        if "footer" in column and column["footer"] not in RICH_TABLE_FOOTER_AGGREGATES:
            raise RichPayloadValidationError(
                reason="invalid_rich_table_footer",
                path=_json_path(column_path, "footer"),
                expected=(
                    f"one of {list(RICH_TABLE_FOOTER_AGGREGATES)}; numeric cells only, "
                    "text such as '470.000 Kč' is skipped"
                ),
                received=column["footer"],
            )


RICH_TABLE_MAX_WIDTH_RANGE = (8, 120)


def _validate_table_layout(block: dict[str, Any], block_type: str, path: str) -> None:
    """Validate the table layout hints: sticky header, frozen column, column wrapping."""

    if block_type not in {"table", "data_table"}:
        return
    for key in ("sticky_header", "freeze_first_column"):
        if key in block and not isinstance(block[key], bool):
            raise RichPayloadValidationError(
                reason="invalid_rich_table_layout",
                path=_json_path(path, key),
                expected="boolean",
                received=block[key],
            )
    columns = block.get("columns")
    if not isinstance(columns, list):
        return
    low, high = RICH_TABLE_MAX_WIDTH_RANGE
    for index, column in enumerate(columns):
        if not isinstance(column, dict):
            continue
        column_path = _json_path(_json_path(path, "columns"), index)
        if "wrap" in column and not isinstance(column["wrap"], bool):
            raise RichPayloadValidationError(
                reason="invalid_rich_table_layout",
                path=_json_path(column_path, "wrap"),
                expected="boolean",
                received=column["wrap"],
            )
        width = column.get("max_width")
        if "max_width" in column and (
            isinstance(width, bool) or not isinstance(width, int) or not low <= width <= high
        ):
            raise RichPayloadValidationError(
                reason="invalid_rich_table_layout",
                path=_json_path(column_path, "max_width"),
                expected=f"integer character width {low}-{high}",
                received=width,
            )


def _validate_table_cells(block: dict[str, Any], path: str) -> None:
    row_key = "rows" if block.get("rows") else "data"
    rows = block.get(row_key)
    if not isinstance(rows, list):
        return
    for row_index, row in enumerate(rows):
        row_path = _json_path(_json_path(path, row_key), row_index)
        if isinstance(row, dict):
            for key, cell in row.items():
                _validate_table_cell(cell, _json_path(row_path, str(key)))
        elif isinstance(row, list):
            for cell_index, cell in enumerate(row):
                _validate_table_cell(cell, _json_path(row_path, cell_index))


def _validate_chart_optional_string(block: dict[str, Any], path: str, key: str) -> None:
    value = block.get(key)
    if key in block and value is not None and not isinstance(value, str):
        _chart_validation_error(
            reason="invalid_chart_field",
            path=_json_path(path, key),
            expected="string, null, or omitted",
            received=value,
        )


def _validate_chart_axis(value: Any, path: str, *, default_type: str) -> str:
    if value is None:
        return default_type
    if not isinstance(value, dict):
        _chart_validation_error(
            reason="invalid_chart_axis",
            path=path,
            expected="axis object, null, or omitted",
            received=value,
        )
    unknown = set(value) - {"type", "label", "unit", "decimals", "min", "max"}
    if unknown:
        key = sorted(unknown)[0]
        _chart_validation_error(
            reason="invalid_chart_axis_field",
            path=_json_path(path, key),
            expected="one of type, label, unit, decimals, min, max",
            received=value[key],
        )
    if "decimals" in value:
        _validate_decimals(value["decimals"], _json_path(path, "decimals"))
    axis_type = value.get("type", default_type)
    if axis_type not in CHART_AXIS_TYPES:
        _chart_validation_error(
            reason="invalid_chart_axis_type",
            path=_json_path(path, "type"),
            expected=f"one of {list(CHART_AXIS_TYPES)}",
            received=axis_type,
        )
    for key in ("label", "unit"):
        field = value.get(key)
        if key in value and field is not None and not isinstance(field, str):
            _chart_validation_error(
                reason="invalid_chart_axis_field",
                path=_json_path(path, key),
                expected="string, null, or omitted",
                received=field,
            )
    for key in ("min", "max"):
        field = value.get(key)
        if key in value and field is not None and not _is_finite_chart_number(field):
            _chart_validation_error(
                reason="invalid_chart_axis_field",
                path=_json_path(path, key),
                expected="finite number, null, or omitted",
                received=field,
            )
    return str(axis_type)


def _validate_chart_x(value: Any, path: str, axis_type: str) -> None:
    if axis_type == "linear":
        valid = _is_finite_chart_number(value)
        expected = "finite number for a linear x-axis"
    elif axis_type == "time":
        valid = (
            isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T.*)?", value) is not None
        )
        if valid:
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                valid = False
        expected = "ISO 8601 date or datetime string for a time x-axis"
    else:
        valid = (isinstance(value, str) and bool(value.strip())) or _is_finite_chart_number(value)
        expected = "non-empty string or finite number for a category x-axis"
    if not valid:
        _chart_validation_error(
            reason="invalid_chart_point_x",
            path=path,
            expected=expected,
            received=value,
        )


def _validate_chart_y(value: Any, path: str, chart_type: str) -> None:
    if chart_type == "range":
        valid = (
            isinstance(value, list)
            and len(value) == 2
            and all(_is_finite_chart_number(item) for item in value)
        )
        expected = "two-item array of finite numbers for chart_type='range'"
    else:
        valid = _is_finite_chart_number(value)
        expected = "finite number; two-item y ranges are only valid for chart_type='range'"
    if not valid:
        _chart_validation_error(
            reason="invalid_chart_point_y",
            path=path,
            expected=expected,
            received=value,
        )


def _validate_canonical_chart(
    block: dict[str, Any], path: str, *, allow_empty: bool = False
) -> None:
    for key in LEGACY_CHART_FIELDS:
        if key in block:
            _chart_validation_error(
                reason="legacy_chart_field",
                path=_json_path(path, key),
                expected=(
                    "remove this legacy field and migrate to cognis.chart.v1 using "
                    "spec_version, chart_type, series[].points[].x/y, x_axis, and y_axis"
                ),
                received=block[key],
            )
    unknown = set(block) - set(CANONICAL_CHART_BLOCK_SCHEMA["properties"])
    if unknown:
        key = sorted(unknown)[0]
        _chart_validation_error(
            reason="invalid_chart_field",
            path=_json_path(path, key),
            expected=(
                "canonical cognis.chart.v1 field; remove unknown chart fields "
                f"(allowed: {sorted(CANONICAL_CHART_BLOCK_SCHEMA['properties'])})"
            ),
            received=block[key],
        )
    spec_version = block.get("spec_version")
    if spec_version != "cognis.chart.v1":
        _chart_validation_error(
            reason="invalid_chart_spec_version",
            path=_json_path(path, "spec_version"),
            expected="literal 'cognis.chart.v1'",
            received=spec_version,
        )
    chart_type_value = block.get("chart_type")
    if not isinstance(chart_type_value, str) or chart_type_value not in CANONICAL_CHART_TYPES:
        _chart_validation_error(
            reason="invalid_chart_type",
            path=_json_path(path, "chart_type"),
            expected=f"one of {sorted(CANONICAL_CHART_TYPES)}",
            received=chart_type_value,
        )
    chart_type = str(chart_type_value)
    bucketed = "time_bucket" in block
    if bucketed:
        _validate_time_bucket(block["time_bucket"], _json_path(path, "time_bucket"), chart_type)
    x_axis_type = _validate_chart_axis(
        block.get("x_axis"),
        _json_path(path, "x_axis"),
        default_type="time" if bucketed else "category",
    )
    if bucketed and x_axis_type != "time":
        _chart_validation_error(
            reason="invalid_chart_time_bucket",
            path=_json_path(_json_path(path, "x_axis"), "type"),
            expected="'time' or omitted: time_bucket needs a time x-axis",
            received=x_axis_type,
        )
    _validate_chart_axis(
        block.get("y_axis"),
        _json_path(path, "y_axis"),
        default_type="linear",
    )
    series = block.get("series")
    if not isinstance(series, list) or (not series and not allow_empty):
        _chart_validation_error(
            reason="invalid_chart_series",
            path=_json_path(path, "series"),
            expected="non-empty array of canonical chart series objects",
            received=series,
        )
    for series_index, item in enumerate(series):
        series_path = _json_path(_json_path(path, "series"), series_index)
        if not isinstance(item, dict):
            _chart_validation_error(
                reason="invalid_chart_series",
                path=series_path,
                expected="chart series object",
                received=item,
            )
        unknown = set(item) - {"id", "label", "points", "stack", "unit", "decimals", "aggregate"}
        if unknown:
            key = sorted(unknown)[0]
            _chart_validation_error(
                reason="invalid_chart_series_field",
                path=_json_path(series_path, key),
                expected="one of id, label, points, stack, unit, decimals, aggregate",
                received=item[key],
            )
        if "aggregate" in item and (
            not bucketed or item["aggregate"] not in chart_time.BUCKET_AGGREGATES
        ):
            _chart_validation_error(
                reason="invalid_chart_series_aggregate",
                path=_json_path(series_path, "aggregate"),
                expected=(
                    f"one of {list(chart_time.BUCKET_AGGREGATES)} on a chart with time_bucket"
                ),
                received=item["aggregate"],
            )
        _validate_unit_fields(item, series_path)
        for key in ("id", "label", "stack"):
            _validate_chart_optional_string(item, series_path, key)
        points = item.get("points")
        if not isinstance(points, list) or (not points and not allow_empty):
            _chart_validation_error(
                reason="invalid_chart_points",
                path=_json_path(series_path, "points"),
                expected="non-empty array of canonical {x, y, label?} point objects",
                received=points,
            )
        for point_index, point in enumerate(points):
            point_path = _json_path(_json_path(series_path, "points"), point_index)
            if not isinstance(point, dict):
                _chart_validation_error(
                    reason="invalid_chart_point",
                    path=point_path,
                    expected="chart point object with x and y",
                    received=point,
                )
            unknown = set(point) - {"x", "y", "label"}
            if unknown:
                key = sorted(unknown)[0]
                _chart_validation_error(
                    reason="invalid_chart_point_field",
                    path=_json_path(point_path, key),
                    expected="one of x, y, label",
                    received=point[key],
                )
            _validate_chart_x(point.get("x"), _json_path(point_path, "x"), x_axis_type)
            _validate_chart_y(point.get("y"), _json_path(point_path, "y"), chart_type)
            _validate_chart_optional_string(point, point_path, "label")
    if "stack" in block and not isinstance(block["stack"], bool):
        _chart_validation_error(
            reason="invalid_chart_stack",
            path=_json_path(path, "stack"),
            expected="boolean or omitted",
            received=block["stack"],
        )
    for key, values in (
        ("legend_position", CHART_LEGEND_POSITIONS),
        ("palette_token", CHART_PALETTE_TOKENS),
    ):
        value = block.get(key)
        if key in block and value not in values:
            _chart_validation_error(
                reason=f"invalid_chart_{key}",
                path=_json_path(path, key),
                expected=f"one of {list(values)}",
                received=value,
            )
    if "series_colors" in block:
        validate_chart_colors(block["series_colors"], _json_path(path, "series_colors"))
    if "source_ids" in block and not (
        isinstance(block["source_ids"], list)
        and all(isinstance(item, str) and item.strip() for item in block["source_ids"])
    ):
        _chart_validation_error(
            reason="invalid_chart_source_ids",
            path=_json_path(path, "source_ids"),
            expected="array of non-empty source id strings or omitted",
            received=block["source_ids"],
        )
    title = block.get("title")
    if "title" in block and not isinstance(title, str):
        _chart_validation_error(
            reason="invalid_chart_field",
            path=_json_path(path, "title"),
            expected="string or omitted",
            received=title,
        )
    for key in ("description", "source", "source_url", "observed_at"):
        _validate_chart_optional_string(block, path, key)


def _validate_time_bucket(value: Any, path: str, chart_type: str) -> None:
    if chart_type not in chart_time.TIME_BUCKET_CHART_TYPES:
        _chart_validation_error(
            reason="invalid_chart_time_bucket",
            path=path,
            expected=f"omitted for {chart_type}; time_bucket needs one of "
            f"{list(chart_time.TIME_BUCKET_CHART_TYPES)}",
            received=value,
        )
    if not isinstance(value, dict):
        _chart_validation_error(
            reason="invalid_chart_time_bucket",
            path=path,
            expected="object with optional interval, aggregate, fill",
            received=value,
        )
    unknown = set(value) - {"interval", "aggregate", "fill"}
    if unknown:
        key = sorted(unknown)[0]
        _chart_validation_error(
            reason="invalid_chart_time_bucket",
            path=_json_path(path, key),
            expected="one of interval, aggregate, fill",
            received=value[key],
        )
    interval = value.get("interval")
    if "interval" in value and (
        not isinstance(interval, str) or chart_time.parse_interval(interval) is None
    ):
        _chart_validation_error(
            reason="invalid_chart_time_bucket_interval",
            path=_json_path(path, "interval"),
            expected=chart_time.INTERVAL_DESCRIPTION,
            received=interval,
        )
    for key, allowed in (
        ("aggregate", chart_time.BUCKET_AGGREGATES),
        ("fill", chart_time.BUCKET_FILLS),
    ):
        if key in value and value[key] not in allowed:
            _chart_validation_error(
                reason=f"invalid_chart_time_bucket_{key}",
                path=_json_path(path, key),
                expected=f"one of {list(allowed)}",
                received=value[key],
            )


def _validate_metric_stat(block: dict[str, Any], path: str, definitions: dict[str, Any]) -> None:
    """Validate a metric's typed delta, delta detail and sparkline fields."""

    from cognis.rendering.value_format import DELTA_POLARITIES, DELTA_UNITS

    def fail(reason: str, key: str, expected: str, received: Any = None) -> None:
        raise RichPayloadValidationError(
            reason=reason, path=_json_path(path, key), expected=expected, received=received
        )

    if "delta_unit" in block and block["delta_unit"] not in DELTA_UNITS:
        fail(
            "invalid_metric_delta_unit",
            "delta_unit",
            f"one of {list(DELTA_UNITS)}",
            block["delta_unit"],
        )
    for key, reason in (
        ("delta_polarity", "invalid_metric_delta_polarity"),
        ("delta_decimals", "invalid_metric_delta_decimals"),
    ):
        if key in block and "delta_unit" not in block:
            fail(reason, key, "omitted unless delta_unit is set", block[key])
    if "delta_polarity" in block and block["delta_polarity"] not in DELTA_POLARITIES:
        fail(
            "invalid_metric_delta_polarity",
            "delta_polarity",
            f"one of {list(DELTA_POLARITIES)}",
            block["delta_polarity"],
        )
    if "delta_decimals" in block:
        _validate_decimals(block["delta_decimals"], _json_path(path, "delta_decimals"))
    detail = block.get("delta_detail")
    if "delta_detail" not in definitions and not (
        detail is None or (isinstance(detail, (str, int, float)) and not isinstance(detail, bool))
    ):
        fail("invalid_metric_delta_detail", "delta_detail", "text, number or null", detail)
    if "sparkline_time_bucket" in block:
        if "sparkline" not in block:
            fail(
                "invalid_metric_sparkline_time_bucket",
                "sparkline_time_bucket",
                "omitted unless sparkline is set",
                block["sparkline_time_bucket"],
            )
        _validate_time_bucket(
            block["sparkline_time_bucket"], _json_path(path, "sparkline_time_bucket"), "sparkline"
        )
    # A bound sparkline that resolved to nothing draws no sparkline.
    if block.get("sparkline") is None or "sparkline" in definitions:
        return
    points = block["sparkline"]
    if not isinstance(points, list):
        fail("invalid_metric_sparkline", "sparkline", "list of {x, y} points", points)
    bucketed = "sparkline_time_bucket" in block
    for index, point in enumerate(points):
        point_path = _json_path(_json_path(path, "sparkline"), index)
        valid = (
            isinstance(point, dict)
            and set(point) == {"x", "y"}
            and isinstance(point["x"], (str, int, float))
            and not isinstance(point["x"], bool)
            and isinstance(point["y"], (int, float))
            and not isinstance(point["y"], bool)
            and math.isfinite(point["y"])
        )
        if valid and bucketed:
            valid = isinstance(point["x"], str) and chart_time.parse_time(point["x"]) is not None
        if not valid:
            raise RichPayloadValidationError(
                reason="invalid_metric_sparkline",
                path=point_path,
                expected=(
                    "{x: ISO date or datetime, y: number}"
                    if bucketed
                    else "{x: text or number, y: number}"
                ),
                received=point,
            )


def validate_chart_colors(value: Any, path: str) -> None:
    """Validate a ``chart_colors`` or ``series_colors`` mapping of names to pins."""
    if not isinstance(value, dict) or len(value) > CHART_COLORS_MAX_ENTRIES:
        raise RichPayloadValidationError(
            reason="invalid_chart_colors",
            path=path,
            expected=f"object of at most {CHART_COLORS_MAX_ENTRIES} series names to colours",
            received=value,
        )
    for name, pin in value.items():
        if not name.strip() or len(name) > 200:
            raise RichPayloadValidationError(
                reason="invalid_chart_colors",
                path=path,
                expected="non-empty series or category names of at most 200 characters",
                received=name,
            )
        if not is_color_pin(pin):
            raise RichPayloadValidationError(
                reason="invalid_chart_color",
                path=_json_path(path, name),
                expected=f"a theme hue token ({', '.join(CHART_HUE_TOKENS)}) or #rrggbb",
                received=pin,
            )


_PRODUCT_COMPARISON_VALIDATOR = Draft202012Validator(PRODUCT_COMPARISON_BLOCK_SCHEMA)


def _validate_product_comparison(block: dict[str, Any], path: str) -> None:
    error = best_match(_PRODUCT_COMPARISON_VALIDATOR.iter_errors(block))
    if error is not None:
        error_path = path
        for part in error.absolute_path:
            error_path = _json_path(error_path, part)
        raise RichPayloadValidationError(
            reason="invalid_product_comparison",
            path=error_path,
            expected=error.message,
            received=error.instance,
        )
    criteria = {item["key"]: item for item in block.get("criteria", [])}
    if len(criteria) != len(block.get("criteria", [])):
        raise RichPayloadValidationError(
            reason="duplicate_product_criterion",
            path=_json_path(path, "criteria"),
            expected="unique criterion keys",
            received=[item["key"] for item in block["criteria"]],
        )
    seen: set[str] = set()
    for index, product in enumerate(block["products"]):
        product_path = _json_path(_json_path(path, "products"), index)
        if product["id"] in seen:
            raise RichPayloadValidationError(
                reason="duplicate_product_id",
                path=_json_path(product_path, "id"),
                expected="product id unique within the block",
                received=product["id"],
            )
        seen.add(product["id"])
        href = product.get("href")
        if href is not None and not _safe_rich_url(href, allow_relative=False):
            raise RichPayloadValidationError(
                reason="unsafe_rich_url",
                path=_json_path(product_path, "href"),
                expected="http(s) URL or omitted",
                received=href,
            )
        for media_index, media in enumerate(product.get("media", [])):
            source_url = media.get("source_url")
            if source_url is not None and not _safe_rich_url(source_url, allow_relative=False):
                raise RichPayloadValidationError(
                    reason="unsafe_rich_url",
                    path=_json_path(
                        _json_path(_json_path(product_path, "media"), media_index), "source_url"
                    ),
                    expected="http(s) URL or omitted",
                    received=source_url,
                )
        price = product.get("price")
        if price is not None and price.get("to", price["from"]) < price["from"]:
            raise RichPayloadValidationError(
                reason="invalid_product_price_range",
                path=_json_path(_json_path(product_path, "price"), "to"),
                expected=f"number >= price.from ({price['from']})",
                received=price["to"],
            )
        for key, value in product.get("values", {}).items():
            value_path = _json_path(_json_path(product_path, "values"), key)
            criterion = criteria.get(key)
            if criterion is None:
                raise RichPayloadValidationError(
                    reason="unknown_product_criterion",
                    path=value_path,
                    expected=f"one of the declared criteria keys {sorted(criteria)}",
                    received=key,
                )
            kind = criterion.get("kind", "text")
            if kind == "price":
                raise RichPayloadValidationError(
                    reason="product_price_value_not_allowed",
                    path=value_path,
                    expected="omitted; price criteria render the product's price object",
                    received=value,
                )
            if kind == "rating":
                maximum = criterion.get("max", 5)
                score = value.get("score") if isinstance(value, dict) else None
                if score is None or score > maximum:
                    raise RichPayloadValidationError(
                        reason="invalid_product_rating",
                        path=value_path,
                        expected=f"object with numeric score in range 0..{maximum}",
                        received=value,
                    )


def _normalize_block(
    block: Any, path: str, budget: _BlockBudget | None, depth: int = 1
) -> dict[str, Any]:
    """Validate one block tree; ``budget`` is None for a single evaluated block."""
    if depth > RICH_BLOCK_MAX_DEPTH:
        raise RichPayloadValidationError(
            reason="rich_block_depth_exceeded",
            path=path,
            expected=f"blocks nested at most {RICH_BLOCK_MAX_DEPTH} levels deep",
        )
    if not isinstance(block, dict):
        raise RichPayloadValidationError(
            reason="invalid_rich_block",
            path=path,
            expected="block object with a supported string type",
            received=block,
        )
    raw_type = block.get("type")
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise RichPayloadValidationError(
            reason="invalid_rich_block_type",
            path=_json_path(path, "type"),
            expected=f"one of {sorted(SUPPORTED_RICH_BLOCK_TYPES)}",
            received=raw_type,
        )
    block_type = raw_type.strip()
    if block_type not in SUPPORTED_RICH_BLOCK_TYPES:
        raise RichPayloadValidationError(
            reason="unsupported_rich_block_type",
            path=_json_path(path, "type"),
            expected=f"one of {sorted(SUPPORTED_RICH_BLOCK_TYPES)}",
            received=raw_type,
        )
    if budget is not None:
        budget.count(path, blocks=1)

    normalized = dict(block)
    normalized["type"] = block_type
    if block_type == "custom":
        normalized = _normalize_custom_block(normalized, path)
    if block_type in {"map", "calendar", "video"}:
        from pydantic import ValidationError

        from cognis.models.rich_calendar import CalendarBlock
        from cognis.models.rich_map import MapBlock
        from cognis.models.rich_video import VideoBlock

        block_models: dict[str, type[BaseModel]] = {
            "map": MapBlock,
            "calendar": CalendarBlock,
            "video": VideoBlock,
        }
        model = block_models[block_type]
        try:
            normalized = model.model_validate(normalized).model_dump(
                mode="json", exclude_defaults=True, by_alias=True
            )
        except ValidationError as exc:
            error = exc.errors()[0]
            field_path = path
            for part in error["loc"][:2]:
                field_path = _json_path(field_path, part)
            raise RichPayloadValidationError(
                reason=f"invalid_{block_type}_block",
                path=field_path,
                expected=str(error["msg"]).removeprefix("Value error, "),
            ) from exc
    if block_type in {"family_tree", "person_profile", "person_grid", "photo_grid"}:
        normalized = _normalize_genealogy_block(normalized, path)
    from cognis.models.rich_data import BINDABLE_FIELDS, block_definitions, field_definition

    definitions = {}
    for key, sql in BINDABLE_FIELDS.get(block_type, {}).items():
        try:
            definition = field_definition(normalized.get(key), sql=sql)
        except ValueError as exc:
            raise RichPayloadValidationError(
                reason="invalid_rich_data_definition",
                path=_json_path(path, key),
                expected=str(exc),
            ) from exc
        if definition is not None:
            definitions[key] = definition.model_dump()
    if budget is not None:
        budget.count(
            path,
            queries=sum("query" in value for _key, value in block_definitions(normalized)),
        )
    surface = normalized.get("surface")
    if surface is not None and surface not in RICH_SURFACES:
        raise RichPayloadValidationError(
            reason="invalid_rich_surface",
            path=_json_path(path, "surface"),
            expected=f"one of {list(RICH_SURFACES)} or omitted",
            received=surface,
        )
    span = normalized.get("span")
    if span is not None and (
        not isinstance(span, int) or isinstance(span, bool) or not 1 <= span <= 4
    ):
        raise RichPayloadValidationError(
            reason="invalid_rich_span",
            path=_json_path(path, "span"),
            expected="integer in range 1..4 or omitted",
            received=span,
        )
    if block_type in {"columns", "grid", "card_grid"}:
        columns = normalized.get("columns")
        if columns is not None and (
            not isinstance(columns, int) or isinstance(columns, bool) or not 1 <= columns <= 4
        ):
            raise RichPayloadValidationError(
                reason="invalid_rich_columns",
                path=_json_path(path, "columns"),
                expected="integer in range 1..4 or omitted",
                received=columns,
            )
    if block_type == "grid":
        layout = normalized.get("layout")
        if layout is not None and not (
            layout in RICH_GRID_LAYOUTS
            or (
                isinstance(layout, dict)
                and set(layout) == {"columns"}
                and isinstance(layout["columns"], int)
                and not isinstance(layout["columns"], bool)
                and 1 <= layout["columns"] <= 4
            )
        ):
            raise RichPayloadValidationError(
                reason="invalid_rich_grid_layout",
                path=_json_path(path, "layout"),
                expected=f"one of {list(RICH_GRID_LAYOUTS)}, legacy columns object, or omitted",
                received=layout,
            )
    if block_type == "section_header":
        for key in ("eyebrow", "title", "subtitle"):
            if not _nonempty_text(normalized.get(key)):
                raise RichPayloadValidationError(
                    reason="invalid_section_header",
                    path=_json_path(path, key),
                    expected="non-empty string",
                    received=normalized.get(key),
                )
        status = normalized.get("status")
        if status is not None and not isinstance(status, (str, int, float, bool)):
            raise RichPayloadValidationError(
                reason="invalid_section_header_status",
                path=_json_path(path, "status"),
                expected="JSON scalar or omitted",
                received=status,
            )
        tone = normalized.get("tone")
        if tone is not None and tone not in RICH_SEMANTIC_TONES:
            raise RichPayloadValidationError(
                reason="invalid_section_header_tone",
                path=_json_path(path, "tone"),
                expected=f"one of {list(RICH_SEMANTIC_TONES)} or omitted",
                received=tone,
            )
    if block_type == "hero":
        for key in ("badges", "tags"):
            if key in normalized:
                normalized[key] = _normalize_hero_badges(normalized[key], _json_path(path, key))
    if block_type in {"kv", "key_value"} and "items" not in definitions:
        _validate_key_value_block(normalized, path)
    if block_type == "metric" and "progress" in normalized:
        _validate_progress(normalized["progress"], _json_path(path, "progress"))
    if block_type == "metric":
        _validate_metric_stat(normalized, path, definitions)
    if block_type in {"table", "data_table"} and "rows" not in definitions:
        _validate_table_cells(normalized, path)
    _validate_value_formatting(normalized, block_type, path)
    _validate_table_layout(normalized, block_type, path)
    if block_type == "chart":
        _validate_canonical_chart(
            {**normalized, "series": []} if "series" in definitions else normalized,
            path,
            allow_empty="series" in definitions,
        )
    if block_type == "product_comparison":
        _validate_product_comparison(normalized, path)
    if block_type == "markdown" and "content" not in definitions:
        content = normalized.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RichPayloadValidationError(
                reason="missing_markdown_content",
                path=_json_path(path, "content"),
                expected="non-empty Markdown content string",
                received=content,
            )
    if block_type == "mermaid":
        source_keys = [key for key in ("source", "code", "content") if key in normalized]
        for key in source_keys:
            candidate = normalized[key]
            if not isinstance(candidate, str) or not candidate.strip():
                raise RichPayloadValidationError(
                    reason="invalid_mermaid_source",
                    path=_json_path(path, key),
                    expected="non-empty Mermaid source string",
                    received=candidate,
                )
        if not source_keys:
            raise RichPayloadValidationError(
                reason="missing_mermaid_source",
                path=_json_path(path, "source"),
                expected="non-empty Mermaid source string in source, code, or content",
                received=None,
            )
        normalized["source"] = normalized[source_keys[0]]
        normalized.pop("code", None)
    for key in _FORBIDDEN_RICH_EMBED_FIELDS & normalized.keys():
        raise RichPayloadValidationError(
            reason="unsafe_rich_embed",
            path=_json_path(path, key),
            expected="renderer-neutral fields; arbitrary HTML, SVG, CSS, and style are forbidden",
            received=normalized[key],
        )
    for key in _GENERIC_RICH_STRING_FIELDS:
        value = normalized.get(key)
        if value is not None and not isinstance(value, str):
            raise RichPayloadValidationError(
                reason="invalid_rich_block_field",
                path=_json_path(path, key),
                expected="string or omitted",
                received=value,
            )
    href = normalized.get("href")
    if isinstance(href, str) and not _safe_rich_url(href, allow_relative=True):
        raise RichPayloadValidationError(
            reason="unsafe_rich_url",
            path=_json_path(path, "href"),
            expected="http(s), mailto, tel, absolute-path, fragment URL, or omitted",
            received=href,
        )
    icon = normalized.get("icon")
    if icon is not None and not isinstance(icon, (str, int, float, bool)):
        raise RichPayloadValidationError(
            reason="invalid_rich_icon",
            path=_json_path(path, "icon"),
            expected="JSON scalar (Unicode/emoji or renderer icon name) or omitted",
            received=icon,
        )
    for key in ("source_ids", "citations"):
        value = normalized.get(key)
        if value is not None and not (
            isinstance(value, str)
            or (
                isinstance(value, list)
                and all(isinstance(item, str) and item.strip() for item in value)
            )
        ):
            raise RichPayloadValidationError(
                reason="invalid_rich_citations",
                path=_json_path(path, key),
                expected="source id string, array of non-empty source id strings, or omitted",
                received=value,
            )
    media = normalized.get("media")
    if media is not None:
        media_path = _json_path(path, "media")
        if not isinstance(media, dict):
            raise RichPayloadValidationError(
                reason="invalid_rich_media",
                path=media_path,
                expected="object containing ref and optional alt/credit/source_url/role/aspect_ratio/focal_point",
                received=media,
            )
        if not any(
            isinstance(media.get(key), str) and media[key].strip()
            for key in ("ref", "artifact_id", "content_ref", "key")
        ):
            raise RichPayloadValidationError(
                reason="missing_rich_media_ref",
                path=_json_path(media_path, "ref"),
                expected="artifact-compatible ref (or controller-owned local key)",
                received=media,
            )
        for key in ("alt", "credit", "source_url", "role", "aspect_ratio"):
            value = media.get(key)
            if value is not None and not isinstance(value, str):
                raise RichPayloadValidationError(
                    reason="invalid_rich_media_field",
                    path=_json_path(media_path, key),
                    expected="string or omitted",
                    received=value,
                )
        source_url = media.get("source_url")
        if isinstance(source_url, str) and not _safe_rich_url(source_url, allow_relative=False):
            raise RichPayloadValidationError(
                reason="unsafe_rich_url",
                path=_json_path(media_path, "source_url"),
                expected="http(s) URL or omitted",
                received=source_url,
            )
        focal_point = media.get("focal_point")
        focal_valid = isinstance(focal_point, str) or (
            isinstance(focal_point, dict)
            and set(focal_point) <= {"x", "y"}
            and set(focal_point) == {"x", "y"}
            and all(
                isinstance(focal_point[axis], (int, float))
                and not isinstance(focal_point[axis], bool)
                and 0 <= focal_point[axis] <= 1
                for axis in ("x", "y")
            )
        )
        if focal_point is not None and not focal_valid:
            raise RichPayloadValidationError(
                reason="invalid_rich_media_focal_point",
                path=_json_path(media_path, "focal_point"),
                expected="string or object with numeric x/y coordinates in range 0..1",
                received=focal_point,
            )
    if block_type == "day_agenda":
        normalized = _normalize_day_agenda(normalized)
    # Custom source has its own byte cap; every other string keeps the shared one.
    _validate_string_caps(
        {key: value for key, value in normalized.items() if key != "source"}
        if block_type == "custom"
        else normalized,
        path,
    )
    child_keys = list(_CHILD_BLOCK_KEYS)
    if block_type in _ITEM_BACKED_BLOCK_TYPES:
        child_keys.append("items")
    for key in child_keys:
        children = normalized.get(key)
        if children is None:
            continue
        child_path = _json_path(path, key)
        if not isinstance(children, list):
            raise RichPayloadValidationError(
                reason="invalid_rich_block_children",
                path=child_path,
                expected="array of supported block objects",
                received=children,
            )
        normalized_children = []
        for index, child in enumerate(children):
            if key == "items" and isinstance(child, dict) and "type" not in child:
                child = {
                    **child,
                    "type": "figure" if block_type == "gallery" else "section",
                }
            normalized_children.append(
                _normalize_block(child, _json_path(child_path, index), budget, depth + 1)
            )
        normalized[key] = normalized_children
    return normalized


def _normalize_custom_block(block: dict[str, Any], path: str) -> dict[str, Any]:
    from pydantic import ValidationError

    from cognis.models.rich_custom import CustomBlock

    try:
        model = CustomBlock.model_validate(block)
    except ValidationError as exc:
        error = exc.errors()[0]
        location = [part for part in error["loc"] if isinstance(part, (str, int))]
        field_path = path
        for part in location[:2]:
            field_path = _json_path(field_path, part)
        raise RichPayloadValidationError(
            reason="invalid_custom_block",
            path=field_path,
            expected=str(error["msg"]).removeprefix("Value error, "),
        ) from exc
    return model.model_dump(mode="json", exclude_defaults=True)


def _normalize_genealogy_block(block: dict[str, Any], path: str) -> dict[str, Any]:
    from pydantic import ValidationError

    from cognis.models.rich_genealogy import GENEALOGY_BLOCK_ADAPTER

    try:
        model = GENEALOGY_BLOCK_ADAPTER.validate_python(block)
    except ValidationError as exc:
        error = exc.errors()[0]
        location = [part for part in error["loc"] if isinstance(part, (str, int))][1:]
        field_path = path
        for part in location[:2]:
            field_path = _json_path(field_path, part)
        raise RichPayloadValidationError(
            reason=f"invalid_{block['type']}_block",
            path=field_path,
            expected=str(error["msg"]).removeprefix("Value error, "),
        ) from exc
    return model.model_dump(mode="json", exclude_defaults=True, by_alias=True)


def _normalize_hero_badges(value: Any, path: str) -> list[str | dict[str, str]]:
    if not isinstance(value, list):
        raise RichPayloadValidationError(
            reason="invalid_hero_badges",
            path=path,
            expected="array of at most 8 plain-text strings or {label, tone?} objects",
            received=value,
        )
    if len(value) > 8:
        raise RichPayloadValidationError(
            reason="too_many_hero_badges",
            path=path,
            expected="at most 8 badges",
            received=value,
        )
    normalized: list[str | dict[str, str]] = []
    for index, badge in enumerate(value):
        badge_path = _json_path(path, index)
        if isinstance(badge, str):
            label = badge.strip()
            if not 1 <= len(label) <= 80:
                raise RichPayloadValidationError(
                    reason="invalid_hero_badge_label",
                    path=badge_path,
                    expected="plain trimmed text with length 1..80",
                    received=badge,
                )
            normalized.append(label)
            continue
        if not isinstance(badge, dict):
            raise RichPayloadValidationError(
                reason="invalid_hero_badge",
                path=badge_path,
                expected="plain-text string or {label, tone?} object",
                received=badge,
            )
        unknown = set(badge) - {"label", "tone"}
        if unknown:
            key = sorted(unknown)[0]
            raise RichPayloadValidationError(
                reason="unknown_hero_badge_field",
                path=_json_path(badge_path, key),
                expected="one of label, tone",
                received=badge[key],
            )
        raw_label = badge.get("label")
        if not isinstance(raw_label, str) or not 1 <= len(raw_label.strip()) <= 80:
            raise RichPayloadValidationError(
                reason="invalid_hero_badge_label",
                path=_json_path(badge_path, "label"),
                expected="plain trimmed text with length 1..80",
                received=raw_label,
            )
        result = {"label": raw_label.strip()}
        tone = badge.get("tone")
        if tone is not None:
            if tone not in RICH_HERO_BADGE_TONES:
                raise RichPayloadValidationError(
                    reason="invalid_hero_badge_tone",
                    path=_json_path(badge_path, "tone"),
                    expected=f"one of {list(RICH_HERO_BADGE_TONES)} or omitted",
                    received=tone,
                )
            result["tone"] = tone
        normalized.append(result)
    return normalized


def _validate_key_value_block(block: dict[str, Any], path: str) -> None:
    variant = block.get("variant")
    if variant is not None and variant != "summary":
        raise RichPayloadValidationError(
            reason="invalid_key_value_variant",
            path=_json_path(path, "variant"),
            expected="'summary' or omitted",
            received=variant,
        )
    for key in ("columns", "width", "widths"):
        if key in block:
            raise RichPayloadValidationError(
                reason="unsupported_key_value_layout",
                path=_json_path(path, key),
                expected="omitted; key-value layout is renderer-owned",
                received=block[key],
            )
    item_keys = [key for key in ("items", "data", "steps") if key in block]
    if len(item_keys) > 1:
        duplicate_key = item_keys[1]
        raise RichPayloadValidationError(
            reason="ambiguous_key_value_items",
            path=_json_path(path, duplicate_key),
            expected="only one of items, data, or steps",
            received=block[duplicate_key],
        )
    item_key = item_keys[0] if item_keys else "items"
    items = block.get(item_key)
    if items is not None and not isinstance(items, (list, dict)):
        raise RichPayloadValidationError(
            reason="invalid_key_value_items",
            path=_json_path(path, item_key),
            expected="ordered array or object of scalar values",
            received=items,
        )
    if isinstance(items, list):
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            tone = item.get("tone")
            if tone is not None and tone not in RICH_SEMANTIC_TONES:
                raise RichPayloadValidationError(
                    reason="invalid_key_value_tone",
                    path=_json_path(_json_path(_json_path(path, item_key), index), "tone"),
                    expected=f"one of {list(RICH_SEMANTIC_TONES)} or omitted",
                    received=tone,
                )


VIEWER_ACCENT_NONE = "none"
VIEWER_HEADERS = ("tint", "plain")
VIEWER_ACCENT_SCHEMA: dict[str, Any] = {
    "type": "string",
    "anyOf": [
        {"enum": [*CHART_HUE_TOKENS, VIEWER_ACCENT_NONE]},
        {"pattern": "^#[0-9a-fA-F]{6}$"},
    ],
    "description": (
        "Document accent colour: a theme hue token ("
        + ", ".join(CHART_HUE_TOKENS)
        + ") that every theme renders in its own shade, or an exact #rrggbb. It tints the "
        "header and marks the active page, links, buttons and the first chart colour. "
        'Without one, an image icon\'s dominant colour is used; "none" turns the accent off.'
    ),
}
VIEWER_HEADER_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": list(VIEWER_HEADERS),
    "description": "Header band: tint (default when an accent exists) or plain.",
}


def _normalize_viewer_identity(metadata: dict[str, Any]) -> None:
    if "viewer_identity" not in metadata or metadata["viewer_identity"] is None:
        metadata.pop("viewer_identity", None)
        return
    value = metadata["viewer_identity"]
    path = "$.metadata.viewer_identity"
    if not isinstance(value, dict):
        raise RichPayloadValidationError(
            reason="invalid_viewer_identity",
            path=path,
            expected="object with label and/or registered semantic icon",
            received=value,
        )
    unknown = set(value) - {"label", "icon", "accent", "header"}
    if unknown:
        key = sorted(unknown)[0]
        raise RichPayloadValidationError(
            reason="unknown_viewer_identity_field",
            path=_json_path(path, key),
            expected="one of label, icon, accent, header",
            received=value[key],
        )
    accent = value.get("accent")
    if accent is not None and accent != VIEWER_ACCENT_NONE and not is_color_pin(accent):
        raise RichPayloadValidationError(
            reason="invalid_viewer_identity_accent",
            path=_json_path(path, "accent"),
            expected=(
                f"a theme hue token ({', '.join(CHART_HUE_TOKENS)}), an exact #rrggbb, "
                f'or "{VIEWER_ACCENT_NONE}"'
            ),
            received=accent,
        )
    header = value.get("header")
    if header is not None and header not in VIEWER_HEADERS:
        raise RichPayloadValidationError(
            reason="invalid_viewer_identity_header",
            path=_json_path(path, "header"),
            expected=f"one of {list(VIEWER_HEADERS)}",
            received=header,
        )
    label = value.get("label")
    if label is not None and (not isinstance(label, str) or not 1 <= len(label.strip()) <= 64):
        raise RichPayloadValidationError(
            reason="invalid_viewer_identity_label",
            path=_json_path(path, "label"),
            expected="plain trimmed text with length 1..64",
            received=label,
        )
    icon = value.get("icon")
    if icon is not None:
        icon_path = _json_path(path, "icon")
        if not isinstance(icon, dict):
            raise RichPayloadValidationError(
                reason="invalid_viewer_identity_icon",
                path=icon_path,
                expected="object with a registered name or an image ref, and alt",
                received=icon,
            )
        icon_unknown = set(icon) - {"name", "ref", "key", "alt"}
        if icon_unknown:
            key = sorted(icon_unknown)[0]
            raise RichPayloadValidationError(
                reason="unknown_viewer_identity_icon_field",
                path=_json_path(icon_path, key),
                expected="one of name, ref, key, alt",
                received=icon[key],
            )
        sources = [field for field in ("name", "ref", "key") if field in icon]
        if len(sources) != 1:
            raise RichPayloadValidationError(
                reason="invalid_viewer_identity_icon",
                path=icon_path,
                expected="exactly one of name (icon set) or ref (image artifact)",
                received=icon,
            )
        source = sources[0]
        name = icon.get("name")
        if source == "name" and (not isinstance(name, str) or name not in RICH_ICON_SYMBOLS):
            raise RichPayloadValidationError(
                reason="invalid_viewer_identity_icon_name",
                path=_json_path(icon_path, "name"),
                expected=f"one of {sorted(RICH_ICON_SYMBOLS)}",
                received=name,
            )
        if source != "name" and (
            not isinstance(icon[source], str) or not 1 <= len(icon[source].strip()) <= 128
        ):
            raise RichPayloadValidationError(
                reason="invalid_viewer_identity_icon_ref",
                path=_json_path(icon_path, source),
                expected="authorized image artifact ref (PNG, JPEG, WebP or SVG)",
                received=icon[source],
            )
        alt = icon.get("alt")
        if alt is not None and (not isinstance(alt, str) or not 1 <= len(alt.strip()) <= 64):
            raise RichPayloadValidationError(
                reason="invalid_viewer_identity_icon_alt",
                path=_json_path(icon_path, "alt"),
                expected="plain trimmed text with length 1..64",
                received=alt,
            )
        if alt is None and (label is None or source != "name"):
            raise RichPayloadValidationError(
                reason="missing_viewer_identity_accessible_name",
                path=_json_path(icon_path, "alt"),
                expected="non-empty alt for an image icon or an icon without a label",
                received=alt,
            )
    if label is None and icon is None and accent is None:
        raise RichPayloadValidationError(
            reason="missing_viewer_identity",
            path=path,
            expected="at least one of label, icon or accent",
            received=value,
        )
    normalized: dict[str, Any] = {}
    if isinstance(accent, str):
        normalized["accent"] = accent.lower()
    if isinstance(header, str):
        normalized["header"] = header
    if isinstance(label, str):
        normalized["label"] = label.strip()
    if isinstance(icon, dict):
        normalized_icon = {source: icon[source].strip()}
        if isinstance(icon.get("alt"), str):
            normalized_icon["alt"] = icon["alt"].strip()
        normalized["icon"] = normalized_icon
    metadata["viewer_identity"] = normalized


def _safe_rich_url(value: str, *, allow_relative: bool) -> bool:
    candidate = value.strip()
    if not candidate or any(ord(character) < 32 for character in candidate):
        return False
    if allow_relative and (candidate.startswith("/") or candidate.startswith("#")):
        return not candidate.startswith("//")
    parsed = urlsplit(candidate)
    allowed_schemes = {"http", "https", "mailto", "tel"} if allow_relative else {"http", "https"}
    scheme = parsed.scheme.lower()
    if scheme not in allowed_schemes:
        return False
    if scheme in {"http", "https"}:
        return bool(parsed.netloc)
    return bool(parsed.path)


def _rich_source_tokens(source: dict[str, Any]) -> set[str]:
    return {
        value.strip()
        for key in ("id", "key", "citation_id", "url", "href", "title", "name")
        if isinstance((value := source.get(key)), str) and value.strip()
    }


def _validate_source_list_references(
    blocks: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    path: str = "$.blocks",
) -> None:
    available = (
        set().union(*(_rich_source_tokens(source) for source in sources)) if sources else set()
    )
    for block_index, block in enumerate(blocks):
        block_path = _json_path(path, block_index)
        if block.get("type") == "source_list":
            ref_key = next(
                (key for key in ("sources", "source_ids", "citations") if key in block),
                None,
            )
            refs = block.get(ref_key) if ref_key is not None else None
            if refs is not None and ref_key is not None:
                values = refs if isinstance(refs, list) else [refs]
                for ref_index, ref in enumerate(values):
                    ref_path = _json_path(_json_path(block_path, ref_key), ref_index)
                    if isinstance(ref, str):
                        token = ref.strip()
                    elif isinstance(ref, dict):
                        raw_token = ref.get("source_id") or ref.get("sourceId") or ref.get("ref")
                        token = raw_token.strip() if isinstance(raw_token, str) else ""
                        if not token and _rich_source_tokens(ref):
                            continue
                    else:
                        token = ""
                    if not token or token not in available:
                        raise RichPayloadValidationError(
                            reason="invalid_rich_source_reference",
                            path=ref_path,
                            expected=(
                                "document-level source id/title/URL or inline source record "
                                "with title/name/URL"
                            ),
                            received=ref,
                        )
        child_keys = list(_CHILD_BLOCK_KEYS)
        if block.get("type") in _ITEM_BACKED_BLOCK_TYPES:
            child_keys.append("items")
        for child_key in child_keys:
            children = block.get(child_key)
            if isinstance(children, list):
                _validate_source_list_references(
                    children,
                    sources,
                    _json_path(block_path, child_key),
                )


def _validate_custom_placement(payload: dict[str, Any]) -> None:
    """Bound the frames per document; `fill` owns a whole page of an app."""
    from cognis.models.rich_custom import CUSTOM_BLOCKS_MAX

    sole_page_blocks = {
        id(page["blocks"][0]) for page in payload.get("pages", []) if len(page["blocks"]) == 1
    }
    custom = [
        (block, path)
        for root, root_path in rich_block_roots(payload)
        for block, path, _ in _walk_rendered_blocks(root, parent_path=root_path)
        if block.get("type") == "custom"
    ]
    if len(custom) > CUSTOM_BLOCKS_MAX:
        raise RichPayloadValidationError(
            reason="custom_block_count_exceeded",
            path=custom[CUSTOM_BLOCKS_MAX][1],
            expected=f"at most {CUSTOM_BLOCKS_MAX} custom blocks per document",
        )
    for block, path in custom:
        if block.get("fill") and id(block) not in sole_page_blocks:
            raise RichPayloadValidationError(
                reason="invalid_custom_block",
                path=f"{path}.fill",
                expected="fill only on the single block of a page in a `pages` document",
            )


def normalize_rich_payload(value: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """Strictly validate and normalize the renderer-neutral rich payload.

    Rich payloads must be renderable before persistence. Invalid or unknown block
    shapes raise :class:`RichPayloadValidationError` with retry guidance.
    """

    warnings: list[str] = []
    if value is None:
        return None, warnings
    if not isinstance(value, dict):
        raise RichPayloadValidationError(
            reason="invalid_rich_payload",
            path="$",
            expected="object with blocks/assets/sources/datasets/exports/metadata",
            received=value,
        )
    if _json_depth_exceeds(value, RICH_JSON_MAX_DEPTH):
        raise RichPayloadValidationError(
            reason="rich_payload_too_deep",
            path="$",
            expected=f"JSON nested at most {RICH_JSON_MAX_DEPTH} levels and blocks at most "
            f"{RICH_BLOCK_MAX_DEPTH} levels deep",
        )
    size_bytes = _json_size_bytes(value)
    if size_bytes > RICH_DELIVERABLE_MAX_BYTES:
        raise RichPayloadValidationError(
            reason="rich_payload_too_large",
            path="$",
            expected=f"JSON payload <= {RICH_DELIVERABLE_MAX_BYTES} bytes",
            received=value,
        )

    normalized = dict(value)
    if "media_manifest" in normalized:
        raise RichPayloadValidationError(
            reason="reserved_rich_media_manifest",
            path="$.media_manifest",
            expected="omitted; this field is controller-owned",
            received=normalized["media_manifest"],
        )
    if SERIES_COLORS_KEY in normalized:
        raise RichPayloadValidationError(
            reason="reserved_series_colors",
            path=f"$.{SERIES_COLORS_KEY}",
            expected="omitted; evaluation assigns it. Pin colours with chart_colors",
        )
    if ("pages" in normalized) == ("blocks" in normalized):
        raise RichPayloadValidationError(
            reason="invalid_rich_blocks",
            path="$",
            expected="exactly one of blocks or pages",
        )
    if "number_format" in normalized:
        _validate_number_format(normalized["number_format"], "$.number_format")
    if "chart_colors" in normalized:
        validate_chart_colors(normalized["chart_colors"], "$.chart_colors")
    if "language" in normalized and normalized["language"] not in RICH_LANGUAGES:
        raise RichPayloadValidationError(
            reason="invalid_rich_language",
            path="$.language",
            expected=f"one of {list(RICH_LANGUAGES)} or omitted (the reader's browser language)",
            received=normalized["language"],
        )
    document_counts = _Counts()
    if "pages" in normalized:
        from cognis.models.rich_data import NAME_PATTERN

        pages = normalized["pages"]
        if not isinstance(pages, list) or not 2 <= len(pages) <= 8:
            raise RichPayloadValidationError(
                reason="invalid_rich_pages", path="$.pages", expected="2 to 8 pages"
            )
        seen: set[str] = set()
        normalized["pages"] = []
        for index, page in enumerate(pages):
            path = f"$.pages[{index}]"
            if not isinstance(page, dict) or set(page) - {"id", "title", "icon", "blocks"}:
                raise RichPayloadValidationError(
                    reason="invalid_rich_page",
                    path=path,
                    expected="page with id, title, optional icon and blocks",
                )
            page = dict(page)
            name = page.get("id")
            if not isinstance(name, str) or not re.fullmatch(NAME_PATTERN, name) or name in seen:
                raise RichPayloadValidationError(
                    reason="invalid_rich_page_id",
                    path=f"{path}.id",
                    expected="unique identifier matching " + NAME_PATTERN,
                )
            seen.add(name)
            if (
                not isinstance(page.get("title"), str)
                or not page["title"].strip()
                or len(page["title"]) > 80
            ):
                raise RichPayloadValidationError(
                    reason="invalid_rich_page_title",
                    path=f"{path}.title",
                    expected="non-empty title, at most 80 characters",
                )
            if "icon" in page and (
                not isinstance(page["icon"], str) or page["icon"] not in RICH_ICON_SYMBOLS
            ):
                raise RichPayloadValidationError(
                    reason="invalid_rich_page_icon",
                    path=f"{path}.icon",
                    expected="existing viewer icon name",
                )
            blocks = page.get("blocks")
            if not isinstance(blocks, list):
                raise RichPayloadValidationError(
                    reason="invalid_rich_blocks",
                    path=f"{path}.blocks",
                    expected="array of supported block objects",
                    received=blocks,
                )
            budget = _BlockBudget(page=_Counts(), document=document_counts, paged=True)
            page["blocks"] = [
                _normalize_block(block, f"{path}.blocks[{i}]", budget)
                for i, block in enumerate(blocks)
            ]
            normalized["pages"].append(page)
    else:
        blocks = normalized["blocks"]
        if not isinstance(blocks, list):
            raise RichPayloadValidationError(
                reason="invalid_rich_blocks",
                path="$.blocks",
                expected="array of supported block objects",
                received=blocks,
            )
        budget = _BlockBudget(page=_Counts(), document=document_counts, paged=False)
        normalized["blocks"] = [
            _normalize_block(block, f"$.blocks[{index}]", budget)
            for index, block in enumerate(blocks)
        ]
    _validate_custom_placement(normalized)
    from cognis.models.rich_data import validate_data_contract

    validate_data_contract(normalized)
    from cognis.models.rich_actions import validate_actions_contract

    validate_actions_contract(normalized)
    from cognis.models.document_chat import validate_chat_contract

    validate_chat_contract(normalized)

    for key in _ARRAY_OBJECT_KEYS:
        normalized[key] = _validate_array_of_objects(normalized.get(key), f"$.{key}")
    for blocks, path in rich_block_roots(normalized):
        _validate_source_list_references(blocks, normalized["sources"], path)
    datasets = normalized.get("datasets", [])
    if _dataset_row_count(datasets) > RICH_DELIVERABLE_MAX_DATASET_ROWS:
        raise RichPayloadValidationError(
            reason="rich_dataset_rows_exceeded",
            path="$.datasets",
            expected=f"total dataset rows <= {RICH_DELIVERABLE_MAX_DATASET_ROWS}",
            received=datasets,
        )

    raw_metadata = normalized.get("metadata")
    if raw_metadata is None:
        normalized["metadata"] = {}
    elif not isinstance(raw_metadata, dict):
        raise RichPayloadValidationError(
            reason="invalid_rich_metadata",
            path="$.metadata",
            expected="object",
            received=raw_metadata,
        )
    else:
        _validate_string_caps(raw_metadata, "$.metadata")
        normalized["metadata"] = dict(raw_metadata)

    title = normalized.get("title")
    if title is not None and not isinstance(title, str):
        raise RichPayloadValidationError(
            reason="invalid_rich_title",
            path="$.title",
            expected="string or omitted",
            received=title,
        )
    for key in set(normalized) - {
        "title",
        "blocks",
        "assets",
        "sources",
        "datasets",
        "exports",
        "metadata",
    }:
        raw = normalized.get(key)
        _validate_string_caps(raw, f"$.{key}")
    metadata = normalized["metadata"]
    payload_type = normalized.get("type")
    if payload_type is not None:
        if not isinstance(payload_type, str) or payload_type not in {
            "report",
            "dashboard",
            "pulse",
        }:
            raise RichPayloadValidationError(
                reason="invalid_rich_type",
                path="$.type",
                expected="report, dashboard, or pulse",
                received=payload_type,
            )
        if payload_type == "report":
            metadata.pop("presentation", None)
        else:
            metadata["presentation"] = payload_type
    _normalize_viewer_identity(metadata)
    for key, values in (
        ("canvas", ("standard", "wide")),
        ("density", ("compact", "comfortable", "dense", "airy")),
    ):
        field = metadata.get(key)
        if field is not None and field not in values:
            raise RichPayloadValidationError(
                reason=f"invalid_rich_{key}",
                path=_json_path("$.metadata", key),
                expected=f"one of {list(values)} or omitted",
                received=field,
            )
    presentation_present = "presentation" in metadata
    presentation = metadata.get("presentation")
    pulse_variant_present = "pulse_variant" in metadata
    if pulse_variant_present and presentation != "pulse":
        raise RichPayloadValidationError(
            reason="pulse_variant_requires_pulse_presentation",
            path="$.metadata.presentation",
            expected="'pulse' when metadata.pulse_variant is present",
            received=presentation,
        )
    if not presentation_present:
        pass
    elif (
        not isinstance(presentation, str)
        or not presentation.strip()
        or presentation not in _RICH_PRESENTATIONS
    ):
        raise RichPayloadValidationError(
            reason="unknown_rich_presentation",
            path="$.metadata.presentation",
            expected=f"one of {sorted(_RICH_PRESENTATIONS)} or omit for generic rich",
            received=presentation,
            issues=[
                {
                    "reason": "unknown_rich_presentation",
                    "path": "$.metadata.presentation",
                    "expected": f"one of {sorted(_RICH_PRESENTATIONS)} or omit for generic rich",
                }
            ],
        )
    else:
        presentation_payload = normalized
        if presentation == "pulse" and "pages" in normalized:
            presentation_payload = {
                **normalized,
                "blocks": [block for root, _path in rich_block_roots(normalized) for block in root],
            }
        _RICH_PRESENTATIONS[presentation].validator(presentation_payload)
    return normalized, warnings


def normalize_required_rich_payload(value: Any) -> tuple[dict[str, Any], list[str]]:
    """Normalize a rich payload and reject absence exactly as persistence does."""

    payload, warnings = normalize_rich_payload(value)
    if payload is None:
        raise RichPayloadValidationError(
            reason="missing_rich_payload",
            path="$.rich",
            expected="rich payload object with a blocks array for format='rich'",
            received=value,
        )
    return payload, warnings


def _render_viewer_identity(metadata: Any, media_manifest: Any) -> dict[str, Any] | None:
    """The authored identity plus its resolved accent, for listings that never load the payload.

    An explicit accent wins and "none" removes it; otherwise the hue token derived from an
    image icon at write time (``media_manifest[key].dominant_hue``) applies. The derived
    value lives only in this render metadata, never in the authored payload.
    """
    identity = metadata.get("viewer_identity") if isinstance(metadata, dict) else None
    if not isinstance(identity, dict):
        return None
    resolved = dict(identity)
    accent = identity.get("accent")
    if accent == VIEWER_ACCENT_NONE:
        resolved.pop("accent")
    elif accent is None:
        icon = identity.get("icon")
        entry = (
            media_manifest.get(icon.get("key"))
            if isinstance(icon, dict) and isinstance(media_manifest, dict)
            else None
        )
        derived = entry.get("dominant_hue") if isinstance(entry, dict) else None
        if isinstance(derived, str) and is_color_pin(derived):
            resolved["accent"] = derived
    return resolved


def rich_render_metadata(
    payload: dict[str, Any] | None, warnings: list[str] | None = None
) -> dict[str, Any]:
    blocks = (
        [block for root, _path in rich_block_roots(payload) for block in root]
        if isinstance(payload, dict)
        else []
    )
    metadata = payload.get("metadata", {}) if isinstance(payload, dict) else {}
    media_manifest = payload.get("media_manifest", {}) if isinstance(payload, dict) else {}
    presentation = metadata.get("presentation") if isinstance(metadata, dict) else None
    pulse_version = (
        metadata.get("pulse_version", 1)
        if presentation == "pulse" and isinstance(metadata, dict)
        else None
    )
    result = {
        "schema": "cognis.rich_deliverable.v1",
        "renderer": "block-composed",
        "block_count": len(blocks) if isinstance(blocks, list) else 0,
        "media_count": len(media_manifest) if isinstance(media_manifest, dict) else 0,
        "presentation": presentation,
        "canvas": metadata.get("canvas") if isinstance(metadata, dict) else None,
        "density": metadata.get("density") if isinstance(metadata, dict) else None,
        "pulse_schema": (
            f"cognis.rich.pulse.v{pulse_version}" if pulse_version is not None else None
        ),
        "pulse_version": pulse_version,
        "pulse_variant": (
            metadata.get("pulse_variant")
            if presentation == "pulse" and isinstance(metadata, dict)
            else None
        ),
        "pulse_valid": presentation == "pulse",
        "projection_max_bytes": RICH_DELIVERABLE_PROJECTION_MAX_BYTES,
        "warnings": warnings or [],
        "viewer_identity": _render_viewer_identity(metadata, media_manifest),
    }
    if presentation == "pulse" and pulse_version == 2 and isinstance(payload, dict):
        quality = pulse_quality_metadata(payload)
        result["pulse_quality"] = {
            **quality,
            "quality_gate_passed": (
                quality["visual_count"] >= 1
                and quality["uncited_story_count"] == 0
                and quality["unavailable_count"] <= 1
                and quality["media_alt_count"] == quality["media_count"]
                and quality["media_source_count"] == quality["media_count"]
            ),
        }
    return result


def rich_export_metadata(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    exports = payload.get("exports", []) if isinstance(payload, dict) else []
    metadata = payload.get("metadata", {}) if isinstance(payload, dict) else {}
    return {
        "available": [
            "copy",
            "open_full_view",
            "standalone_html",
            "download_pdf",
            "share_link",
        ],
        "declared_exports": exports if isinstance(exports, list) else [],
        "presentation": metadata.get("presentation") if isinstance(metadata, dict) else None,
        "canvas": metadata.get("canvas") if isinstance(metadata, dict) else None,
        "viewer_identity": (
            metadata.get("viewer_identity") if isinstance(metadata, dict) else None
        ),
        "semantic_features": {
            "typed_hero_badges": True,
            "summary_key_value": True,
        },
        "standalone": {
            "html": {"available": True, "cached": True},
            "pdf": {"available": True, "cached": True},
            "share_link": {"available": True, "signed": True},
        },
    }


def rich_payload_for_projection(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a lightweight rich payload for timeline/list projections.

    Full payloads are returned only when they fit the projection budget. Larger
    payloads keep fallback content and metadata in the projection and can be
    fetched through full deliverable retrieval surfaces.
    """

    if payload is None:
        return None
    if _json_size_bytes(payload) <= RICH_DELIVERABLE_PROJECTION_MAX_BYTES:
        return payload
    blocks = [block for root, _path in rich_block_roots(payload) for block in root]
    return {
        "blocks": [],
        "assets": [],
        "sources": [],
        "datasets": [],
        "exports": payload.get("exports", []) if isinstance(payload.get("exports"), list) else [],
        "metadata": {
            "projection_truncated": True,
            "full_payload_required": True,
            "block_count": len(blocks) if isinstance(blocks, list) else 0,
        },
    }


class DeliverableStatus(StrEnum):
    """Lifecycle states for a step deliverable."""

    BUFFERED = "buffered"
    APPROVED = "approved"
    DELIVERED = "delivered"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


class DeliverableRevisionError(ValueError):
    """A caller-correctable ``supersedes`` failure for write_deliverable."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        latest_deliverable_id: str | None = None,
        latest_revision: int | None = None,
        lineage_id: str | None = None,
        path: str = "$.supersedes",
    ) -> None:
        super().__init__(message)
        self.path = path
        self.code = code
        self.message = message
        self.latest_deliverable_id = latest_deliverable_id
        self.latest_revision = latest_revision
        # Set when the latest revision must still be resolved after rollback.
        self.lineage_id = lineage_id

    def to_tool_result(self) -> dict[str, Any]:
        """Return the model-facing rejection payload."""

        payload: dict[str, Any] = {
            "status": "rejected",
            "reason": self.code,
            "path": self.path,
            "message": self.message,
        }
        if self.latest_deliverable_id is not None:
            payload[self.latest_field] = self.latest_deliverable_id
            payload["latest_revision"] = self.latest_revision
        return payload

    latest_field = "latest_deliverable_id"


class ArtifactRevisionError(DeliverableRevisionError):
    """A caller-correctable ``supersedes`` failure for artifact writes.

    Shares the deliverable revision contract; ``latest_artifact_id`` names the
    head of the lineage.
    """

    latest_field = "latest_artifact_id"

    def __init__(
        self,
        code: str,
        message: str,
        *,
        latest_artifact_id: str | None = None,
        latest_revision: int | None = None,
        lineage_id: str | None = None,
        path: str = "$.supersedes",
    ) -> None:
        super().__init__(
            code,
            message,
            latest_deliverable_id=latest_artifact_id,
            latest_revision=latest_revision,
            lineage_id=lineage_id,
            path=path,
        )

    @property
    def latest_artifact_id(self) -> str | None:
        """Head of the artifact lineage, when known."""

        return self.latest_deliverable_id


class Deliverable(BaseModel):
    """Typed, versioned artifact authored by a workflow step."""

    deliverable_id: str
    author_email: str | None = None
    author_agent_id: str | None = None
    step_run_id: str | None = None
    conversation_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    version: int
    attempt_number: int = 1
    lineage_id: str | None = None
    revision: int = 1
    supersedes_deliverable_id: str | None = None
    content: str
    format: Literal["markdown", "plain", "html", "rich"] = "markdown"
    title: str | None = None
    target: Literal["channel", "none"] | None = None
    outputs: dict[str, Any] = {}
    rich: dict[str, Any] | None = None
    rich_payload: dict[str, Any] | None = None
    validation_warnings: list[str] = []
    render_metadata: dict[str, Any] = {}
    export_metadata: dict[str, Any] = {}
    status: DeliverableStatus = DeliverableStatus.BUFFERED
    evaluator_feedback: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("content")
    @classmethod
    def _validate_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be empty")
        return value
