"""Unit-aware Rich value formatting shared with the browser renderer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cognis.rendering.value_format import (
    UNIT_CATEGORIES,
    NumberFormat,
    format_percent_share,
    format_value,
    legacy_axis_unit,
    number_format_error,
    table_footer,
    unit_error,
)

_ROOT = Path(__file__).parents[2]
_GOLDEN = json.loads((_ROOT / "tests/fixtures/rich_value_format_golden.json").read_text())
_UI_CATALOG = json.loads((_ROOT / "ui/src/lib/rich-value-units.json").read_text())


@pytest.mark.parametrize(
    "case", _GOLDEN["cases"], ids=lambda case: f"{case['unit']}-{case['value']}"
)
def test_golden_cases_match_browser_contract(case: dict[str, Any]) -> None:
    fmt = case["number_format"]
    assert (
        format_value(
            case["value"],
            case["unit"],
            decimals=case.get("decimals"),
            number_format=NumberFormat(fmt["locale"], fmt.get("grouping")),
            compact=case.get("compact", False),
            time_zone=_GOLDEN["time_zone"],
        )
        == case["expected"]
    )


@pytest.mark.parametrize("case", _GOLDEN["percent_shares"])
def test_golden_percent_shares(case: dict[str, Any]) -> None:
    fmt = case["number_format"]
    assert format_percent_share(case["share"], NumberFormat(fmt["locale"])) == case["expected"]


@pytest.mark.parametrize("case", _GOLDEN["footers"], ids=lambda case: case["expected"] or "empty")
def test_golden_footer_aggregates(case: dict[str, Any]) -> None:
    fmt = case["number_format"]
    column = {"key": "v", "footer": case["aggregate"], **case["column"]}
    footer = table_footer(
        [{"key": "label"}, column],
        [[None, value] for value in case["values"]],
        NumberFormat(fmt["locale"], fmt.get("grouping")),
    )
    assert footer is not None and footer[1] == case["expected"]


def test_browser_unit_catalog_matches_python_catalog() -> None:
    python_catalog = [
        [category, [[unit, list(spec)] for unit, spec in units]]
        for category, units in UNIT_CATEGORIES
    ]
    assert json.loads(json.dumps(python_catalog)) == _UI_CATALOG


def test_filip_finance_amount_formats_with_dot_grouping() -> None:
    fmt = NumberFormat("cs-CZ", ".")
    assert format_value(9349277, "currencyCZK", number_format=fmt) == "9.349.277\u00a0Kč"
    assert (
        format_value(9349277, "currencyCZK", number_format=fmt, compact=True)
        == "9,3\u00a0mil.\u00a0Kč"
    )


@pytest.mark.parametrize(
    "unit",
    [
        "currencyCZK",
        "currencyHUF",
        "bytes",
        "µs",
        "suffix: Kč/m²",
        "si:kW",
        "currency:financial:€:suffix",
    ],
)
def test_valid_units(unit: str) -> None:
    assert unit_error(unit) is None


@pytest.mark.parametrize("unit", ["currencyCZX", "kilowatts", "unit:Kč", "suffix:", ""])
def test_invalid_units_report_errors(unit: str) -> None:
    assert unit_error(unit)


def test_legacy_axis_unit_falls_back_to_suffix_label() -> None:
    assert legacy_axis_unit("tis. Kč") == ("fixed", "tis. Kč")
    assert legacy_axis_unit("percent") == ("percent",)


def test_number_format_validation() -> None:
    assert number_format_error({"locale": "cs-CZ", "grouping": "."}) is None
    assert number_format_error({"locale": "xx-NOPE"})
    assert number_format_error({"locale": "en-US", "grouping": "."})
    assert number_format_error({"locale": "cs-CZ", "separator": "."})
