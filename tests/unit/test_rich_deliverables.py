from __future__ import annotations

import importlib
import json
from copy import deepcopy
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from jsonschema import Draft7Validator

from cognis.api.serializers import deliverable_to_response
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.models.deliverable import (
    DASHBOARD_PRESENTATION_DESCRIPTOR,
    RICH_DELIVERABLE_MAX_BYTES,
    RICH_DELIVERABLE_MAX_DATASET_ROWS,
    RICH_DELIVERABLE_MAX_STRING_LENGTH,
    RichPayloadValidationError,
    normalize_rich_payload,
    rich_export_metadata,
    rich_presentation_descriptor,
    rich_render_metadata,
)
from cognis.store.database import create_engine, create_session_factory
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.models import Agent, Base, Conversation, Session, User
from cognis.store.queries import (
    create_deliverable,
    create_step_run,
    create_task,
    get_accessible_conversation_deliverable,
    get_artifact_record,
    list_deliverables_for_conversation_scope,
)


def _canonical_chart(**overrides: Any) -> dict[str, Any]:
    chart: dict[str, Any] = {
        "type": "chart",
        "title": "Traffic range",
        "description": "Observed request range.",
        "spec_version": "cognis.chart.v1",
        "chart_type": "range",
        "series": [
            {
                "id": "requests",
                "label": "Requests",
                "stack": "traffic",
                "points": [
                    {
                        "x": "2026-07-15T09:00:00Z",
                        "y": [10, 20],
                        "label": "Observed",
                    }
                ],
            }
        ],
        "x_axis": {"type": "time", "label": "Time", "unit": "UTC"},
        "y_axis": {"type": "linear", "label": "Requests", "unit": "req/s", "min": 0},
        "stack": False,
        "legend_position": "bottom",
        "palette_token": "cool",
        "source_ids": ["metrics"],
        "source": "Metrics",
        "source_url": "https://metrics.example.test/requests",
        "observed_at": "2026-07-15T09:05:00Z",
    }
    chart.update(overrides)
    return chart


def _set_nested(value: dict[str, Any], path: tuple[str | int, ...], replacement: Any) -> None:
    target: Any = value
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = replacement


def _artifact_store(tmp_path) -> ArtifactStore:
    return ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "artifacts"),
            base_url="http://testserver",
            signing_secret="test-secret",
        )
    )


def test_rich_payload_normalization_rejects_unknown_blocks() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {"blocks": [{"type": "markdown", "content": "# Hi"}, "bad"], "sources": "bad"}
        )

    err = exc_info.value.to_tool_result()
    assert err["path"] == "$.blocks[1]"
    assert err["expected"]
    assert "valid_example" in err


def test_rich_payload_normalizes_viewer_identity_badges_and_summary_key_values() -> None:
    payload, warnings = normalize_rich_payload(
        {
            "metadata": {
                "viewer_identity": {
                    "label": "Prepared for Engineering",
                    "icon": {"name": "info", "alt": "Information"},
                }
            },
            "blocks": [
                {
                    "type": "hero",
                    "title": "Release readiness",
                    "badges": ["Stable", {"label": "Verified", "tone": "success"}],
                },
                {
                    "type": "key_value",
                    "variant": "summary",
                    "items": [
                        {"label": "Risk", "value": "Low", "tone": "positive"},
                        {"label": "Owner", "value": "Platform"},
                    ],
                },
            ],
        }
    )

    assert warnings == []
    assert payload is not None
    assert payload["metadata"]["viewer_identity"]["label"] == "Prepared for Engineering"
    assert payload["blocks"][0]["badges"][1] == {"label": "Verified", "tone": "success"}
    assert payload["blocks"][1]["variant"] == "summary"
    assert (
        rich_render_metadata(payload)["viewer_identity"] == payload["metadata"]["viewer_identity"]
    )
    assert rich_export_metadata(payload)["semantic_features"]["summary_key_value"] is True


def test_rich_tool_schema_keeps_grid_columns_outside_key_value_constraint() -> None:
    from cognis.tools.builtin.workflow import _RICH_WRITE_DELIVERABLE_SCHEMA

    errors = list(
        Draft7Validator(_RICH_WRITE_DELIVERABLE_SCHEMA).iter_errors(
            {
                "action": "rich",
                "payload": {
                    "title": "Grid",
                    "blocks": [{"type": "grid", "columns": 3, "blocks": []}],
                },
            }
        )
    )

    assert errors == []


@pytest.mark.parametrize(
    ("payload", "expected_path"),
    [
        (
            {"metadata": {"viewer_identity": {"icon": {"name": "info"}}}, "blocks": []},
            "$.metadata.viewer_identity.icon.alt",
        ),
        (
            {"metadata": {"viewer_identity": {"url": "https://example.test"}}, "blocks": []},
            "$.metadata.viewer_identity.url",
        ),
        (
            {"blocks": [{"type": "hero", "badges": [{"label": "Ready", "color": "green"}]}]},
            "$.blocks[0].badges[0].color",
        ),
        (
            {"blocks": [{"type": "hero", "badges": [{"label": "Ready", "tone": "green"}]}]},
            "$.blocks[0].badges[0].tone",
        ),
        (
            {"blocks": [{"type": "kv", "variant": "compact"}]},
            "$.blocks[0].variant",
        ),
        (
            {"blocks": [{"type": "kv", "variant": "summary", "columns": 2}]},
            "$.blocks[0].columns",
        ),
        (
            {"blocks": [{"type": "kv", "data": "invalid"}]},
            "$.blocks[0].data",
        ),
        (
            {"blocks": [{"type": "kv", "items": [], "data": "invalid"}]},
            "$.blocks[0].data",
        ),
    ],
)
def test_rich_semantic_refinements_report_exact_validation_paths(
    payload: dict[str, Any], expected_path: str
) -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(payload)

    assert exc_info.value.path == expected_path


def test_rich_payload_normalizes_renderer_neutral_dashboard_contract() -> None:
    payload, warnings = normalize_rich_payload(
        {
            "title": "Capacity",
            "metadata": {"presentation": "dashboard"},
            "blocks": [
                {
                    "type": "section_header",
                    "eyebrow": "Fleet",
                    "title": "Capacity",
                    "subtitle": "Current allocation",
                    "status": "Attention",
                    "tone": "warning",
                },
                {
                    "type": "grid",
                    "layout": "split-2-1",
                    "columns": 2,
                    "blocks": [
                        {
                            "type": "metric",
                            "label": "Used",
                            "value": "72%",
                            "surface": "raised",
                            "span": 2,
                            "progress": {"value": 72, "max": 100, "label": "Capacity"},
                        },
                        {"type": "status", "title": "Headroom", "status": "Healthy"},
                    ],
                },
                {
                    "type": "table",
                    "rows": [
                        {
                            "service": {"type": "code", "value": "api"},
                            "state": {
                                "type": "badge",
                                "value": "Healthy",
                                "tone": "positive",
                                "emphasis": "strong",
                                "align": "center",
                            },
                            "used": {
                                "type": "progress",
                                "value": 7,
                                "max": 10,
                                "label": "Usage",
                            },
                        }
                    ],
                },
            ],
        }
    )

    assert warnings == []
    assert payload is not None
    assert payload["metadata"] == {
        "presentation": "dashboard",
        "canvas": "wide",
        "density": "compact",
    }
    assert rich_presentation_descriptor("dashboard") == DASHBOARD_PRESENTATION_DESCRIPTOR
    assert rich_render_metadata(payload)["canvas"] == "wide"
    assert rich_export_metadata(payload)["presentation"] == "dashboard"


@pytest.mark.parametrize(
    ("mutator", "expected_path"),
    [
        (lambda payload: payload["blocks"][0].update(surface="glass"), "$.blocks[0].surface"),
        (lambda payload: payload["blocks"][0].update(span=5), "$.blocks[0].span"),
        (
            lambda payload: payload["blocks"][0]["progress"].update(value=11),
            "$.blocks[0].progress.value",
        ),
        (
            lambda payload: payload["blocks"][2]["rows"][0]["state"].update(tone="green"),
            "$.blocks[2].rows[0].state.tone",
        ),
    ],
)
def test_rich_primitives_report_exact_validation_paths(mutator, expected_path: str) -> None:
    payload = {
        "blocks": [
            {"type": "metric", "value": 1, "progress": {"value": 1, "max": 10}},
            {"type": "status", "status": "Healthy"},
            {
                "type": "table",
                "rows": [{"state": {"type": "badge", "value": "Healthy"}}],
            },
        ]
    }
    mutator(payload)

    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(payload)

    assert exc_info.value.path == expected_path


def test_typed_cell_under_data_reports_exact_input_path() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "blocks": [
                    {
                        "type": "table",
                        "data": [{"state": {"type": "badge", "value": "Healthy", "tone": "green"}}],
                    }
                ]
            }
        )

    assert exc_info.value.path == "$.blocks[0].data[0].state.tone"


def test_typed_cell_under_data_is_validated_when_rows_is_empty() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "blocks": [
                    {
                        "type": "table",
                        "rows": [],
                        "data": [{"state": {"type": "badge", "value": "Healthy", "tone": "green"}}],
                    }
                ]
            }
        )

    assert exc_info.value.path == "$.blocks[0].data[0].state.tone"


@pytest.mark.parametrize("density", ["dense", "airy"])
def test_legacy_density_values_remain_normalizable(density: str) -> None:
    payload, warnings = normalize_rich_payload(
        {"metadata": {"density": density}, "blocks": [{"type": "metric", "value": 1}]}
    )

    assert warnings == []
    assert payload is not None
    assert payload["metadata"]["density"] == density


def test_dashboard_contract_rejects_missing_data_block() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "title": "Incomplete",
                "metadata": {"presentation": "dashboard"},
                "blocks": [
                    {"type": "metric", "value": 1},
                    {"type": "status", "status": "Healthy"},
                ],
            }
        )

    assert exc_info.value.reason == "invalid_dashboard_composition"
    assert exc_info.value.path == "$.blocks"


_APP_BLOCK = {
    "type": "custom",
    "title": "Advent calendar",
    "source": "<div id='app'></div>",
    "fallback": "Calendar",
    "height": 600,
}


@pytest.mark.parametrize(
    "document",
    [
        {"blocks": [_APP_BLOCK]},
        {
            "pages": [
                {"id": "app", "title": "App", "blocks": [_APP_BLOCK]},
                {
                    "id": "overview",
                    "title": "Overview",
                    "blocks": [
                        {"type": "metric", "label": "Rated", "value": 3},
                        {"type": "metric", "label": "Average", "value": 4.5},
                    ],
                },
            ]
        },
        {
            "blocks": [
                {"type": "metric", "label": "Rated", "value": 3},
                {"type": "metric", "label": "Average", "value": 4.5},
                {
                    "type": "data_table",
                    "row_key": "day",
                    "columns": [{"key": "day", "label": "Day"}],
                    "rows": [{"day": 1}],
                },
            ]
        },
    ],
    ids=["custom-only", "custom-and-metrics-on-pages", "metrics-and-data-table"],
)
def test_dashboard_accepts_micro_apps_and_data_tables(document: dict[str, Any]) -> None:
    payload, _ = normalize_rich_payload(
        {"title": "Coffee calendar", "metadata": {"presentation": "dashboard"}, **document}
    )

    assert payload is not None
    assert payload["metadata"]["presentation"] == "dashboard"


def test_micro_app_dashboard_still_rejects_long_prose() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "title": "Coffee calendar",
                "metadata": {"presentation": "dashboard"},
                "blocks": [_APP_BLOCK, *_markdown_blocks(3)],
            }
        )

    assert exc_info.value.reason == "invalid_dashboard_composition"
    assert exc_info.value.expected == "concise dashboard content instead of long-form prose"


def _markdown_blocks(count: int) -> list[dict[str, Any]]:
    return [{"type": "markdown", "content": f"block {index}"} for index in range(count)]


def _pages(*blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "title": "Large dashboard",
        "pages": [
            {"id": f"p{index}", "title": f"Page {index}", "blocks": page_blocks}
            for index, page_blocks in enumerate(blocks)
        ],
    }


def _limit_error(payload: dict[str, Any]) -> RichPayloadValidationError:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(payload)
    return exc_info.value


def test_rich_block_limit_is_80_per_page_and_512_per_document() -> None:
    normalize_rich_payload({"blocks": _markdown_blocks(80)})
    normalize_rich_payload(_pages(*[_markdown_blocks(80) for _ in range(6)]))

    unpaged = _limit_error({"blocks": _markdown_blocks(81)})
    assert (unpaged.reason, unpaged.path) == ("rich_block_count_exceeded", "$.blocks[80]")
    page = _limit_error(_pages(_markdown_blocks(10), _markdown_blocks(81)))
    assert (page.reason, page.path) == ("rich_block_count_exceeded", "$.pages[1].blocks[80]")
    # Nested blocks count toward their page: a grid holding 80 blocks is 81.
    nested = _limit_error(_pages([{"type": "grid", "blocks": _markdown_blocks(80)}], []))
    assert nested.path == "$.pages[0].blocks[0].blocks[79]"
    # Seven full pages pass every page limit but not the document limit (block 513).
    document = _limit_error(_pages(*[_markdown_blocks(80) for _ in range(7)]))
    assert (document.reason, document.path) == (
        "rich_block_count_exceeded",
        "$.pages[6].blocks[32]",
    )
    assert "512 blocks per document" in document.expected


def test_rich_block_nesting_is_limited_to_64_levels() -> None:
    def chain(depth: int) -> dict[str, Any]:
        block: dict[str, Any] = {"type": "markdown", "content": "leaf"}
        for _ in range(depth - 1):
            block = {"type": "section", "title": "Level", "blocks": [block]}
        return block

    normalize_rich_payload({"blocks": [chain(64)]})
    error = _limit_error({"blocks": [chain(65)]})
    assert error.reason == "rich_block_depth_exceeded"
    assert error.path == "$.blocks[0]" + ".blocks[0]" * 64
    # Far deeper JSON fails as a validation error before any recursive walk.
    assert _limit_error({"blocks": [chain(2000)]}).reason == "rich_payload_too_deep"


def test_rich_sql_query_limit_is_80_per_page_and_512_per_document() -> None:
    def metrics(count: int) -> list[dict[str, Any]]:
        query = {"query": "SELECT 1 AS value"}
        return [
            {"type": "metric", "label": f"M{index}", "value": query, "delta": query}
            for index in range(count)
        ]

    sources = {"data_sources": {"tx": {"artifact": "art_" + "0" * 32}}}
    # 40 metrics with two SQL fields are 80 queries on 40 blocks.
    normalize_rich_payload({**sources, "blocks": metrics(40)})
    normalize_rich_payload({**sources, **_pages(*[metrics(40) for _ in range(6)])})

    page = _limit_error({**sources, "blocks": metrics(41)})
    assert (page.reason, page.path) == ("rich_query_count_exceeded", "$.blocks[40]")
    # Six pages hold 480 queries; the 17th metric of a seventh page reaches query 514.
    document = _limit_error({**sources, **_pages(*[metrics(40) for _ in range(7)])})
    assert (document.reason, document.path) == (
        "rich_query_count_exceeded",
        "$.pages[6].blocks[16]",
    )


def test_rich_payload_limit_is_one_million_compact_utf8_bytes() -> None:
    def payload(size: int) -> dict[str, Any]:
        blocks = [{"type": "markdown", "content": "x" * 14_250} for _ in range(70)]
        value = {"blocks": blocks}
        missing = size - len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        blocks[-1]["content"] += "x" * missing
        assert len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) == size
        return value

    normalize_rich_payload(payload(1_000_000))
    assert _limit_error(payload(1_000_001)).reason == "rich_payload_too_large"


def test_rich_payload_normalization_enforces_dataset_row_cap() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "blocks": [{"type": "markdown", "content": "table"}],
                "datasets": [
                    {
                        "id": "rows",
                        "rows": [
                            {"value": index}
                            for index in range(RICH_DELIVERABLE_MAX_DATASET_ROWS + 1)
                        ],
                    }
                ],
            }
        )

    assert exc_info.value.reason == "rich_dataset_rows_exceeded"


def test_rich_payload_normalization_enforces_per_string_cap() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "blocks": [
                    {
                        "type": "markdown",
                        "content": "x" * (RICH_DELIVERABLE_MAX_STRING_LENGTH + 1),
                    }
                ]
            }
        )

    assert exc_info.value.reason == "rich_string_too_long"


@pytest.mark.parametrize("field", ["source", "code", "content"])
def test_rich_payload_normalization_accepts_mermaid_source_aliases(field: str) -> None:
    payload, warnings = normalize_rich_payload(
        {"blocks": [{"type": "mermaid", field: "flowchart LR\n  A --> B"}]}
    )

    assert warnings == []
    assert payload is not None
    assert payload["blocks"][0]["source"] == "flowchart LR\n  A --> B"
    assert "code" not in payload["blocks"][0]


@pytest.mark.parametrize("content", [None, "", "   ", 1])
def test_rich_payload_normalization_rejects_invalid_markdown_content(content: Any) -> None:
    block = {"type": "markdown"}
    if content is not None:
        block["content"] = content

    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload({"blocks": [block]})

    assert exc_info.value.reason == "missing_markdown_content"
    assert exc_info.value.path == "$.blocks[0].content"


def test_rich_payload_normalization_rejects_empty_mermaid_source() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload({"blocks": [{"type": "mermaid", "title": "Empty"}]})

    assert exc_info.value.reason == "missing_mermaid_source"
    assert exc_info.value.path == "$.blocks[0].source"


@pytest.mark.parametrize(
    ("block", "expected_path"),
    [
        ({"type": "mermaid", "source": "", "code": "flowchart LR; A-->B"}, "$.blocks[0].source"),
        (
            {"type": "mermaid", "code": "   ", "content": "flowchart LR; A-->B"},
            "$.blocks[0].code",
        ),
    ],
)
def test_rich_payload_normalization_rejects_invalid_present_mermaid_aliases(
    block: dict[str, Any],
    expected_path: str,
) -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload({"blocks": [block]})

    assert exc_info.value.reason == "invalid_mermaid_source"
    assert exc_info.value.path == expected_path


def test_rich_payload_normalization_accepts_structured_source_list_reference() -> None:
    payload, warnings = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "source_list",
                    "sources": [{"source_id": " sweet ", "label": "Sweet blindness"}],
                }
            ],
            "sources": [
                {
                    "id": "sweet",
                    "title": "Sweet-receptor research",
                    "url": "https://example.test/sweet",
                }
            ],
        }
    )

    assert warnings == []
    assert payload is not None


def test_rich_payload_normalization_rejects_unknown_source_list_reference() -> None:
    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload(
            {
                "blocks": [
                    {
                        "type": "source_list",
                        "sources": [{"source_id": "missing", "label": "Missing"}],
                    }
                ],
                "sources": [{"id": "known", "title": "Known"}],
            }
        )

    assert exc_info.value.reason == "invalid_rich_source_reference"
    assert exc_info.value.path == "$.blocks[0].sources[0]"


def test_rich_payload_normalization_accepts_complete_canonical_range_chart() -> None:
    chart = _canonical_chart()

    payload, warnings = normalize_rich_payload({"blocks": [chart]})

    assert warnings == []
    assert payload is not None
    assert payload["blocks"][0] == chart


@pytest.mark.parametrize("legacy_field", ["data", "x_key", "y_key", "series_key"])
def test_rich_payload_normalization_rejects_every_legacy_chart_field(
    legacy_field: str,
) -> None:
    chart = _canonical_chart()
    chart[legacy_field] = [] if legacy_field == "data" else "legacy"

    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload({"blocks": [chart]})

    issue = exc_info.value.issues[0]
    assert issue["reason"] == "legacy_chart_field"
    assert issue["path"] == f"$.blocks[0].{legacy_field}"
    assert "migrate to cognis.chart.v1" in issue["expected"]
    assert "series[].points[].x/y" in issue["expected"]


@pytest.mark.parametrize(
    ("field_path", "value", "expected_path", "expected"),
    [
        (("spec_version",), "v0", "$.blocks[0].spec_version", "'cognis.chart.v1'"),
        (("chart_type",), "pie", "$.blocks[0].chart_type", "one of"),
        (("chart_type",), [], "$.blocks[0].chart_type", "one of"),
        (("x_axis", "type"), "log", "$.blocks[0].x_axis.type", "one of"),
        (("y_axis", "min"), True, "$.blocks[0].y_axis.min", "finite number"),
        (("series", 0, "stack"), 1, "$.blocks[0].series[0].stack", "string"),
        (
            ("series", 0, "points", 0, "x"),
            False,
            "$.blocks[0].series[0].points[0].x",
            "ISO 8601",
        ),
        (
            ("series", 0, "points", 0, "y"),
            15,
            "$.blocks[0].series[0].points[0].y",
            "two-item array",
        ),
        (
            ("series", 0, "points", 0, "y", 0),
            10**400,
            "$.blocks[0].series[0].points[0].y",
            "two-item array",
        ),
        (("stack",), "yes", "$.blocks[0].stack", "boolean"),
        (("legend_position",), "left", "$.blocks[0].legend_position", "one of"),
        (("palette_token",), "neon", "$.blocks[0].palette_token", "one of"),
        (("source_ids",), "metrics", "$.blocks[0].source_ids", "array"),
        (("source",), 1, "$.blocks[0].source", "string"),
        (("title",), None, "$.blocks[0].title", "string or omitted"),
        (("unexpected",), "value", "$.blocks[0].unexpected", "remove unknown chart fields"),
    ],
)
def test_canonical_chart_validation_reports_precise_path_and_expected_type(
    field_path: tuple[str | int, ...],
    value: Any,
    expected_path: str,
    expected: str,
) -> None:
    chart = deepcopy(_canonical_chart())
    _set_nested(chart, field_path, value)

    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload({"blocks": [chart]})

    issue = exc_info.value.issues[0]
    assert issue["path"] == expected_path
    assert expected in issue["expected"]


def test_non_range_chart_rejects_range_y_with_precise_point_path() -> None:
    chart = _canonical_chart(chart_type="line")

    with pytest.raises(RichPayloadValidationError) as exc_info:
        normalize_rich_payload({"blocks": [chart]})

    issue = exc_info.value.issues[0]
    assert issue["path"] == "$.blocks[0].series[0].points[0].y"
    assert issue["expected"] == (
        "finite number; two-item y ranges are only valid for chart_type='range'"
    )


def test_day_agenda_normalization_filters_aliases_and_malformed_entries() -> None:
    payload, warnings = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "day_agenda",
                    "timezone": "Europe/Prague",
                    "now": "2026-10-25T02:15:00+02:00",
                    "now_iso": "2026-10-25T09:00:00+01:00",
                    "events": [
                        None,
                        "invalid",
                        {"title": "All day", "allDay": True},
                        {"label": "Valid", "start_time": "2026-10-25T03:00:00+01:00"},
                        {"title": "Invalid", "start": "09:00"},
                    ],
                    "tasks": [None, 1, {"content": "Task alias"}],
                }
            ]
        }
    )
    assert warnings == []
    agenda = payload["blocks"][0]
    assert agenda["timezone"] == "Europe/Prague"
    assert agenda["now"] == "2026-10-25T02:15:00+02:00"
    assert "now_iso" not in agenda
    assert "events" not in agenda
    assert agenda["items"] == [
        {"title": "All day", "all_day": True, "kind": "event"},
        {
            "title": "Valid",
            "all_day": False,
            "start": "2026-10-25T03:00:00+01:00",
            "kind": "event",
        },
    ]
    assert agenda["tasks"] == [{"title": "Task alias"}]


def test_day_agenda_normalization_requires_full_offset_iso_timestamps() -> None:
    payload, _ = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "day_agenda",
                    "date": "2026-03-29",
                    "timezone": "Europe/Prague",
                    "now_iso": "2026-03-29T01:45:00+01:00",
                    "items": [
                        {"title": "Valid instant", "start": "2026-03-29T01:30:00+01:00"},
                        {"title": "Naive rejected", "start": "2026-03-29T01:30:00"},
                        {"title": "Space rejected", "start": "2026-03-29 03:30:00+02:00"},
                        {"title": "Date rejected", "start": "2026-03-29"},
                        {"title": "All day survives", "all_day": True, "start": None},
                    ],
                    "tasks": [
                        {"title": "Invalid due survives", "due": "not-a-time"},
                        {"title": "Valid due", "due_at": "2026-03-29T03:30:00+02:00"},
                    ],
                }
            ]
        }
    )
    agenda = payload["blocks"][0]
    assert agenda["date"] == "2026-03-29"
    assert agenda["now"] == "2026-03-29T01:45:00+01:00"
    assert [item["title"] for item in agenda["items"]] == ["Valid instant", "All day survives"]
    assert agenda["items"][0]["start"] == "2026-03-29T01:30:00+01:00"
    assert agenda["tasks"] == [
        {"title": "Invalid due survives"},
        {"title": "Valid due", "due": "2026-03-29T03:30:00+02:00"},
    ]


@pytest.mark.parametrize("canonical_items", [None, False, "", {}])
def test_day_agenda_canonical_items_presence_suppresses_events_alias(canonical_items) -> None:
    payload, _ = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "day_agenda",
                    "items": canonical_items,
                    "events": [{"title": "Must not leak", "all_day": True}],
                }
            ]
        }
    )
    assert payload["blocks"][0]["items"] == []


def test_day_agenda_canonical_invalid_fields_suppress_valid_aliases() -> None:
    payload, _ = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "day_agenda",
                    "now": None,
                    "now_iso": "2026-07-12T09:00:00Z",
                    "items": [
                        {"title": None, "label": "Hidden", "all_day": True},
                        {
                            "title": "Timed",
                            "all_day": False,
                            "allDay": True,
                            "start": "",
                            "start_iso": "2026-07-12T10:00:00Z",
                        },
                    ],
                    "tasks": [{"title": "", "content": "Hidden task"}],
                }
            ]
        }
    )
    agenda = payload["blocks"][0]
    assert agenda["now"] is None
    assert agenda["items"] == []
    assert agenda["tasks"] == []


@pytest.mark.parametrize(
    "timezone",
    ["/usr/share/zoneinfo/UTC", "../UTC", "Europe\x00/Prague", r"Europe\Prague", "Unknown/Zone"],
)
def test_day_agenda_rejects_unsafe_or_unknown_timezone_keys(timezone: str) -> None:
    payload, _ = normalize_rich_payload(
        {"blocks": [{"type": "day_agenda", "timezone": timezone, "items": []}]}
    )
    assert payload["blocks"][0]["timezone"] is None


def test_rich_deliverables_migration_adds_conversation_scope_unique_constraint(
    tmp_path,
) -> None:
    migration = importlib.import_module("cognis.store.migrations.versions.073_rich_deliverables_v1")
    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration.db")
    metadata = sa.MetaData()
    sa.Table("step_runs", metadata, sa.Column("step_run_id", sa.String, primary_key=True))
    sa.Table(
        "conversations",
        metadata,
        sa.Column("conversation_id", sa.String, primary_key=True),
    )
    sa.Table("sessions", metadata, sa.Column("session_id", sa.String, primary_key=True))
    sa.Table(
        "deliverables",
        metadata,
        sa.Column("deliverable_id", sa.String, primary_key=True),
        sa.Column(
            "step_run_id",
            sa.String,
            sa.ForeignKey("step_runs.step_run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer, nullable=False, default=1),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("format", sa.String, nullable=False),
        sa.Column("status", sa.String, nullable=False),
        sa.UniqueConstraint("step_run_id", "version", name="uq_deliverables_step_run_version"),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        original_op = migration.op
        try:
            migration.op = Operations(context)
            migration.upgrade()
        finally:
            migration.op = original_op

        inspector = sa.inspect(connection)
        columns = {column["name"]: column for column in inspector.get_columns("deliverables")}
        assert {
            "conversation_id",
            "session_id",
            "turn_id",
            "rich_payload",
            "validation_warnings",
            "render_metadata",
            "export_metadata",
        }.issubset(columns)
        assert columns["step_run_id"]["nullable"] is True
        assert "ix_deliverables_conversation_scope" in {
            index["name"] for index in inspector.get_indexes("deliverables")
        }
        assert "uq_deliverables_conversation_scope_version" in {
            constraint["name"] for constraint in inspector.get_unique_constraints("deliverables")
        }
        foreign_keys = inspector.get_foreign_keys("deliverables")
        assert any(
            key["constrained_columns"] == ["conversation_id"]
            and key["referred_table"] == "conversations"
            for key in foreign_keys
        )
        assert any(
            key["constrained_columns"] == ["session_id"] and key["referred_table"] == "sessions"
            for key in foreign_keys
        )

        connection.execute(
            sa.text(
                """
                INSERT INTO deliverables (
                    deliverable_id,
                    step_run_id,
                    conversation_id,
                    session_id,
                    turn_id,
                    version,
                    content,
                    format,
                    status
                )
                VALUES (
                    'dlv_direct',
                    NULL,
                    'conv',
                    'sess',
                    'turn',
                    1,
                    'Fallback',
                    'rich',
                    'buffered'
                )
                """
            )
        )

        migration.op = Operations(context)
        try:
            migration.downgrade()
        finally:
            migration.op = original_op
        assert "uq_deliverables_conversation_scope_version" not in {
            constraint["name"]
            for constraint in sa.inspect(connection).get_unique_constraints("deliverables")
        }


def test_rich_deliverables_repair_migration_handles_already_applied_old_073(
    tmp_path,
) -> None:
    migration = importlib.import_module(
        "cognis.store.migrations.versions.074_repair_rich_deliverables_step_run_nullable"
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path}/repair-migration.db")
    metadata = sa.MetaData()
    sa.Table("step_runs", metadata, sa.Column("step_run_id", sa.String, primary_key=True))
    sa.Table(
        "conversations",
        metadata,
        sa.Column("conversation_id", sa.String, primary_key=True),
    )
    sa.Table("sessions", metadata, sa.Column("session_id", sa.String, primary_key=True))
    sa.Table(
        "deliverables",
        metadata,
        sa.Column("deliverable_id", sa.String, primary_key=True),
        sa.Column(
            "step_run_id",
            sa.String,
            sa.ForeignKey("step_runs.step_run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("conversation_id", sa.String, nullable=True),
        sa.Column("session_id", sa.String, nullable=True),
        sa.Column("turn_id", sa.String, nullable=True),
        sa.Column("version", sa.Integer, nullable=False, default=1),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("format", sa.String, nullable=False),
        sa.Column("status", sa.String, nullable=False),
        sa.Column("rich_payload", sa.JSON, nullable=True),
        sa.Column("validation_warnings", sa.JSON, nullable=True),
        sa.Column("render_metadata", sa.JSON, nullable=True),
        sa.Column("export_metadata", sa.JSON, nullable=True),
        sa.UniqueConstraint("step_run_id", "version", name="uq_deliverables_step_run_version"),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        original_op = migration.op
        try:
            migration.op = Operations(context)
            migration.upgrade()
        finally:
            migration.op = original_op

        inspector = sa.inspect(connection)
        columns = {column["name"]: column for column in inspector.get_columns("deliverables")}
        assert columns["step_run_id"]["nullable"] is True
        assert "uq_deliverables_conversation_scope_version" in {
            constraint["name"] for constraint in inspector.get_unique_constraints("deliverables")
        }
        foreign_keys = inspector.get_foreign_keys("deliverables")
        assert any(
            key["constrained_columns"] == ["conversation_id"]
            and key["referred_table"] == "conversations"
            for key in foreign_keys
        )
        assert any(
            key["constrained_columns"] == ["session_id"] and key["referred_table"] == "sessions"
            for key in foreign_keys
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO deliverables (
                    deliverable_id,
                    step_run_id,
                    conversation_id,
                    session_id,
                    turn_id,
                    version,
                    content,
                    format,
                    status
                )
                VALUES (
                    'dlv_direct',
                    NULL,
                    'conv',
                    'sess',
                    'turn',
                    1,
                    'Fallback',
                    'rich',
                    'buffered'
                )
                """
            )
        )


def test_migration_075_moves_deliverables_to_object_store_metadata(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    migration_075 = importlib.import_module(
        "cognis.store.migrations.versions.075_deliverable_object_store_payloads"
    )

    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration-075.db")
    metadata = sa.MetaData()
    sa.Table(
        "deliverables",
        metadata,
        sa.Column("deliverable_id", sa.String, primary_key=True),
        sa.Column("step_run_id", sa.String, nullable=True),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("rich_payload", sa.JSON, nullable=True),
        sa.Column("format", sa.String, nullable=False),
        sa.Column("status", sa.String, nullable=False),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO deliverables "
                "(deliverable_id, content, rich_payload, format, status) "
                "VALUES ('dlv_old', 'payload', '{\"blocks\": []}', 'rich', 'buffered')"
            )
        )
        context = MigrationContext.configure(connection)
        op_obj = Operations(context)
        original_op = migration_075.op
        try:
            migration_075.op = op_obj
            migration_075.upgrade()
        finally:
            migration_075.op = original_op
        columns = {column["name"] for column in sa.inspect(connection).get_columns("deliverables")}
        count = connection.execute(sa.text("SELECT COUNT(*) FROM deliverables")).scalar_one()

    captured = capsys.readouterr()
    assert "deleting 1 existing deliverable rows" in captured.out
    assert count == 0
    assert "content" not in columns
    assert "rich_payload" not in columns
    assert {
        "storage_namespace",
        "storage_object_id",
        "content_key",
        "content_mime",
        "content_size",
        "content_hash",
        "rich_key",
        "rich_size",
        "rich_hash",
        "outputs_key",
        "outputs_mime",
        "outputs_size",
        "outputs_hash",
        "html_cache_key",
        "pdf_cache_key",
    }.issubset(columns)


def test_migration_076_repairs_legacy_content_constraint(tmp_path) -> None:
    migration = importlib.import_module(
        "cognis.store.migrations.versions.076_repair_legacy_deliverable_content_nullable"
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration-076.db")
    metadata = sa.MetaData()
    sa.Table(
        "deliverables",
        metadata,
        sa.Column("deliverable_id", sa.String, primary_key=True),
        sa.Column("content", sa.Text, nullable=False),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        original_op = migration.op
        try:
            migration.op = Operations(context)
            migration.upgrade()
        finally:
            migration.op = original_op

        columns = {
            column["name"]: column for column in sa.inspect(connection).get_columns("deliverables")
        }
        connection.execute(
            sa.text("INSERT INTO deliverables (deliverable_id) VALUES ('dlv_metadata_only')")
        )

    assert columns["content"]["nullable"] is True


@pytest.mark.asyncio
async def test_direct_chat_rich_deliverable_scope_and_versions(tmp_path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/rich.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    store = _artifact_store(tmp_path)

    async with factory() as session:
        session.add(User(email="owner@example.com", name="Owner", role="user"))
        await session.flush()
        session.add(Agent(agent_id="agent", owner_email="owner@example.com", name="Agent"))
        await session.flush()
        session.add(
            Conversation(
                conversation_id="conv",
                user_email="owner@example.com",
                agent_id="agent",
                context_type="direct",
            )
        )
        session.add(
            Session(
                session_id="sess",
                conversation_id="conv",
                user_email="owner@example.com",
                agent_id="agent",
            )
        )
        await session.flush()
        first = await create_deliverable(
            session,
            conversation_id="conv",
            session_id="sess",
            turn_id="turn",
            content="Fallback",
            format="rich",
            rich={"blocks": [{"type": "card", "title": "Card", "content": "Body"}]},
            artifact_store=store,
        )
        second = await create_deliverable(
            session,
            conversation_id="conv",
            session_id="sess",
            turn_id="turn",
            content="Fallback 2",
            format="rich",
            rich={"blocks": [{"type": "markdown", "content": "Second"}]},
            artifact_store=store,
        )
        rows = await list_deliverables_for_conversation_scope(
            session, conversation_id="conv", session_id="sess", turn_id="turn"
        )
        await session.commit()

    await engine.dispose()

    assert first.version == 1
    assert second.version == 2
    assert first.status == "buffered"
    assert rows[0].deliverable_id == second.deliverable_id
    await hydrate_deliverable_payload(first, store)
    assert first.rich_payload["blocks"][0]["type"] == "card"
    await hydrate_deliverable_payload(rows[0], store)
    assert rows[0].rich_payload["blocks"][0]["type"] == "markdown"
    assert rows[0].render_metadata["schema"] == "cognis.rich_deliverable.v1"


def test_rich_payload_validation_accepts_gallery_items_without_block_type() -> None:
    payload, warnings = normalize_rich_payload(
        {
            "blocks": [
                {
                    "type": "gallery",
                    "items": [{"url": "https://example.test/a.png", "caption": "A"}],
                }
            ]
        }
    )

    assert warnings == []
    assert payload is not None
    assert payload["blocks"][0]["items"][0]["url"] == "https://example.test/a.png"


@pytest.mark.asyncio
async def test_direct_chat_blob_rollback_preserves_previous_outputs(tmp_path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/rich-rollback.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    store = _artifact_store(tmp_path)

    async with factory() as session:
        session.add(User(email="owner@example.com", name="Owner", role="user"))
        await session.flush()
        session.add(Agent(agent_id="agent", owner_email="owner@example.com", name="Agent"))
        await session.flush()
        session.add(
            Conversation(
                conversation_id="conv",
                user_email="owner@example.com",
                agent_id="agent",
                context_type="direct",
            )
        )
        await session.flush()
        first = await create_deliverable(
            session,
            conversation_id="conv",
            content="First",
            format="markdown",
            artifact_store=store,
        )
        first_id = first.deliverable_id
        await session.commit()

        second = await create_deliverable(
            session,
            conversation_id="conv",
            content="Second",
            format="markdown",
            artifact_store=store,
        )
        second_id = second.deliverable_id
        await store.async_load("deliverables", first_id, "content.md")
        await store.async_load("deliverables", second_id, "content.md")
        await session.rollback()

        await store.async_load("deliverables", first_id, "content.md")
        with pytest.raises(FileNotFoundError):
            await store.async_load("deliverables", second_id, "content.md")

        replacement = await create_deliverable(
            session,
            conversation_id="conv",
            content="Replacement",
            format="markdown",
            artifact_store=store,
        )
        replacement_id = replacement.deliverable_id
        await session.commit()

    await store.async_load("deliverables", first_id, "content.md")
    await store.async_load("deliverables", replacement_id, "content.md")
    await engine.dispose()


@pytest.mark.asyncio
async def test_conversation_scoped_deliverable_access_checks_owner(tmp_path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/rich-auth.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    store = _artifact_store(tmp_path)

    async with factory() as session:
        session.add_all(
            [
                User(email="owner@example.com", name="Owner", role="user"),
                User(email="other@example.com", name="Other", role="user"),
            ]
        )
        await session.flush()
        session.add(Agent(agent_id="agent", owner_email="owner@example.com", name="Agent"))
        await session.flush()
        session.add(
            Conversation(
                conversation_id="conv",
                user_email="owner@example.com",
                agent_id="agent",
                context_type="direct",
            )
        )
        session.add(
            Session(
                session_id="sess",
                conversation_id="conv",
                user_email="owner@example.com",
                agent_id="agent",
            )
        )
        await session.flush()
        row = await create_deliverable(
            session,
            deliverable_id="dlv_direct_auth",
            conversation_id="conv",
            session_id="sess",
            turn_id="turn",
            content="Private fallback",
            format="rich",
            rich={"blocks": [{"type": "markdown", "content": "private"}]},
            artifact_store=store,
            published_owner_email="owner@example.com",
        )
        published = await get_artifact_record(session, row.deliverable_id)
        assert published is not None
        assert published.owner_email == "owner@example.com"
        assert published.conversation_id == "conv"
        assert published.session_id == "sess"
        assert published.owner_agent_id == "agent"
        assert published.purpose == "conversation_deliverable"
        assert (
            await get_accessible_conversation_deliverable(
                session, row.deliverable_id, "owner@example.com"
            )
        ) is not None
        assert (
            await get_accessible_conversation_deliverable(
                session, row.deliverable_id, "other@example.com"
            )
        ) is None
        replacement = await create_deliverable(
            session,
            conversation_id="conv",
            session_id="sess",
            turn_id="turn",
            content="Replacement",
            format="markdown",
            artifact_store=store,
            published_owner_email="owner@example.com",
        )
        old_published = await get_artifact_record(session, row.deliverable_id)
        new_published = await get_artifact_record(session, replacement.deliverable_id)
        assert old_published is not None
        assert old_published.status == "attached"
        assert old_published.deleted_at is None
        assert new_published is not None
        assert new_published.status == "attached"

    await engine.dispose()


@pytest.mark.asyncio
async def test_oversized_rich_payload_is_guarded_not_projected(tmp_path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/rich-oversized.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    oversized = {"blocks": [{"type": "markdown", "content": "x" * RICH_DELIVERABLE_MAX_BYTES}]}

    store = _artifact_store(tmp_path)

    async with factory() as session:
        session.add(User(email="owner@example.com", name="Owner", role="user"))
        await session.flush()
        session.add(Agent(agent_id="agent", owner_email="owner@example.com", name="Agent"))
        await session.flush()
        session.add(
            Conversation(
                conversation_id="conv",
                user_email="owner@example.com",
                agent_id="agent",
                context_type="direct",
            )
        )
        await session.flush()
        with pytest.raises(RichPayloadValidationError):
            await create_deliverable(
                session,
                conversation_id="conv",
                content="Fallback survives oversized payload",
                format="rich",
                rich=oversized,
                artifact_store=store,
            )

    await engine.dispose()


@pytest.mark.asyncio
async def test_workflow_task_rich_deliverable_and_lightweight_projection(tmp_path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/rich-workflow.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    large_payload = {
        "blocks": [{"type": "markdown", "content": "x" * 15_000} for _ in range(5)],
        "exports": [{"type": "pdf", "status": "planned"}],
    }
    store = _artifact_store(tmp_path)

    async with factory() as session:
        session.add(User(email="owner@example.com", name="Owner", role="user"))
        await session.flush()
        session.add(Agent(agent_id="agent", owner_email="owner@example.com", name="Agent"))
        await session.flush()
        task = await create_task(
            session,
            task_id="task-rich",
            created_by="owner@example.com",
            agent_id="agent",
            title="Rich task",
        )
        step_run = await create_step_run(
            session,
            step_run_id="sr-rich",
            task_id=task.task_id,
            step_name="execute",
            step_type="direct",
            agent_id="agent",
        )
        row = await create_deliverable(
            session,
            step_run_id=step_run.step_run_id,
            content="Workflow fallback",
            format="rich",
            title="Workflow rich",
            rich=large_payload,
            artifact_store=store,
        )
        assert await get_artifact_record(session, row.deliverable_id) is None

    await engine.dispose()

    await hydrate_deliverable_payload(row, store)
    full = deliverable_to_response(row, include_rich_payload=True)
    light = deliverable_to_response(row, include_rich_payload=False)
    assert full.rich_payload == row.rich_payload
    assert light.rich_payload is not None
    assert light.rich_payload["metadata"]["projection_truncated"] is True
    assert light.rich_payload["metadata"]["full_payload_required"] is True
    assert light.content == ""
    assert light.render_metadata["schema"] == "cognis.rich_deliverable.v1"


@pytest.mark.asyncio
async def test_deliverable_requires_exactly_one_owner_scope(tmp_path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/rich-scope.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)

    async with factory() as session:
        with pytest.raises(ValueError, match="exactly one owner scope"):
            await create_deliverable(session, content="No owner")
        with pytest.raises(ValueError, match="exactly one owner scope"):
            await create_deliverable(
                session,
                step_run_id="sr",
                conversation_id="conv",
                content="Two owners",
            )

    await engine.dispose()
