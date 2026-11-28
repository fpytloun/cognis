"""Definition contracts for Rich live data."""

import pytest

from cognis.models.deliverable import RichPayloadValidationError, normalize_required_rich_payload


def test_bindings_preserve_definitions_and_citations() -> None:
    payload = {
        "title": "Stock",
        "data_sources": {"state": {"artifact": "art_" + "a" * 32}},
        "sources": [{"id": "stock", "title": "Inventory"}],
        "blocks": [
            {"type": "metric", "value": {"bind": "{{ data.state.stock }}"}},
            {
                "type": "chart",
                "spec_version": "cognis.chart.v1",
                "chart_type": "line",
                "series": {"query": "SELECT day AS x, stock AS y FROM state"},
            },
        ],
    }
    result, _ = normalize_required_rich_payload(payload)
    assert result["blocks"] == payload["blocks"]
    assert result["data_sources"] == payload["data_sources"]
    assert result["sources"] == payload["sources"]


@pytest.mark.parametrize(
    "block",
    [
        {"type": "metric", "value": {"bind": "{{ 1 }}", "query": "SELECT 1"}},
        {"type": "markdown", "content": {"query": "SELECT 1"}},
        {"type": "metric", "title": {"bind": "{{ 1 }}"}, "value": 1},
        {"type": "select", "param": "missing"},
    ],
)
def test_invalid_definition_rejected(block: dict) -> None:
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload({"blocks": [block]})


def test_controls_require_matching_parameter_and_bounded_names() -> None:
    result, _ = normalize_required_rich_payload(
        {
            "params": {"coffee": {"type": "enum", "options": ["espresso"], "multiple": True}},
            "blocks": [{"type": "select", "param": "coffee"}],
        }
    )
    assert result["params"]["coffee"]["options"] == ["espresso"]
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload(
            {
                "data_sources": {"../state": {"artifact": "art_" + "a" * 32}},
                "blocks": [],
            }
        )


def test_value_formatting_fields_are_preserved() -> None:
    payload = {
        "number_format": {"locale": "cs-CZ", "grouping": "."},
        "blocks": [
            {"type": "metric", "value": 1, "unit": "Kč", "decimals": 0, "tone": "positive"},
            {
                "type": "metric",
                "value": 1,
                "unit": "currencyCZK",
                "number_format": {"locale": "en"},
            },
            {
                "type": "chart",
                "spec_version": "cognis.chart.v1",
                "chart_type": "bar",
                "y_axis": {"type": "linear", "unit": "kg", "decimals": 1},
                "series": [{"id": "a", "unit": "suffix: Kč/m²", "points": [{"x": "A", "y": 1}]}],
            },
            {
                "type": "data_table",
                "row_key": "id",
                "columns": [
                    {"key": "id"},
                    {"key": "amount", "unit": "si:kW", "decimals": 2, "footer": "avg"},
                ],
                "rows": [{"id": 1, "amount": 2}],
            },
        ],
    }
    result, _ = normalize_required_rich_payload(payload)
    assert result["number_format"] == payload["number_format"]
    assert result["blocks"] == payload["blocks"]


@pytest.mark.parametrize(
    "payload",
    [
        {"number_format": {"locale": "cs-CZ", "grouping": "1"}, "blocks": []},
        {"number_format": {"locale": "not a locale!"}, "blocks": []},
        {"blocks": [{"type": "metric", "value": 1, "tone": "red"}]},
        {"blocks": [{"type": "metric", "value": 1, "decimals": 11}]},
        {
            "blocks": [
                {
                    "type": "chart",
                    "spec_version": "cognis.chart.v1",
                    "chart_type": "bar",
                    "series": [{"id": "a", "unit": "currencyXX", "points": [{"x": "A", "y": 1}]}],
                }
            ]
        },
        {"blocks": [{"type": "table", "columns": [{"key": "a", "unit": "bananas"}], "rows": []}]},
        {"blocks": [{"type": "table", "columns": [{"key": "a", "footer": "median"}], "rows": []}]},
    ],
)
def test_invalid_value_formatting_is_rejected(payload: dict) -> None:
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload(payload)


def test_table_layout_hints_are_preserved() -> None:
    payload = {
        "blocks": [
            {
                "type": table_type,
                "row_key": "id",
                "sticky_header": table_type == "table",
                "freeze_first_column": False,
                "columns": [
                    {"key": "id", "wrap": False},
                    {"key": "note", "wrap": True, "max_width": 120},
                    {"key": "code", "max_width": 8},
                ],
                "rows": [{"id": 1, "note": "text"}],
            }
            for table_type in ("table", "data_table")
        ]
    }
    result, _ = normalize_required_rich_payload(payload)
    assert result["blocks"] == payload["blocks"]


@pytest.mark.parametrize(
    ("layout", "path"),
    [
        ({"sticky_header": "yes"}, "$.blocks[0].sticky_header"),
        ({"freeze_first_column": 1}, "$.blocks[0].freeze_first_column"),
        ({"columns": [{"key": "a", "wrap": "true"}]}, "$.blocks[0].columns[0].wrap"),
        ({"columns": [{"key": "a", "max_width": 7}]}, "$.blocks[0].columns[0].max_width"),
        ({"columns": [{"key": "a", "max_width": 121}]}, "$.blocks[0].columns[0].max_width"),
        ({"columns": [{"key": "a", "max_width": True}]}, "$.blocks[0].columns[0].max_width"),
        ({"columns": [{"key": "a", "max_width": 20.5}]}, "$.blocks[0].columns[0].max_width"),
    ],
)
@pytest.mark.parametrize("table_type", ["table", "data_table"])
def test_invalid_table_layout_is_rejected(table_type: str, layout: dict, path: str) -> None:
    block = {"type": table_type, "row_key": "a", "columns": [{"key": "a"}], "rows": [{"a": 1}]}
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_required_rich_payload({"blocks": [{**block, **layout}]})
    assert error.value.reason == "invalid_rich_table_layout"
    assert error.value.path == path


@pytest.mark.parametrize("priority", [0, 4, True, "1", 1.5, None])
def test_data_table_rejects_invalid_column_priority(priority: object) -> None:
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload(
            {
                "blocks": [
                    {
                        "type": "data_table",
                        "row_key": "id",
                        "columns": [{"key": "id", "priority": priority}],
                        "rows": [{"id": 1}],
                    }
                ]
            }
        )


def test_data_table_preserves_priorities_and_requires_phone_column() -> None:
    block = {
        "type": "data_table",
        "row_key": "id",
        "columns": [
            {"key": "id", "priority": 1},
            {"key": "coffee", "priority": 2},
            {"key": "review", "priority": 3, "format": "flag"},
        ],
        "rows": [{"id": 1, "coffee": "Alpha", "review": True}],
    }
    result, _ = normalize_required_rich_payload({"blocks": [block]})
    assert result["blocks"][0]["columns"] == block["columns"]
    block["columns"][0]["priority"] = 2
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload({"blocks": [block]})


@pytest.mark.parametrize(
    ("detail_columns", "accepted"),
    [
        (["review", "coffee"], True),
        ([], False),
        (["coffee", "coffee"], False),
        (["price"], False),
        ("coffee", False),
    ],
)
def test_data_table_detail_columns_name_declared_columns(
    detail_columns: object, accepted: bool
) -> None:
    payload = {
        "blocks": [
            {
                "type": "data_table",
                "row_key": "id",
                "columns": [{"key": "id"}, {"key": "coffee"}, {"key": "review"}],
                "detail_columns": detail_columns,
                "rows": [{"id": 1, "coffee": "Alpha", "review": True}],
            }
        ]
    }
    if accepted:
        result, _ = normalize_required_rich_payload(payload)
        assert result["blocks"][0]["detail_columns"] == detail_columns
    else:
        with pytest.raises(RichPayloadValidationError):
            normalize_required_rich_payload(payload)
