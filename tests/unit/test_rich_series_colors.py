"""Document-wide chart series colours: assignment, author pins, validation and export."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup

from cognis.core.rich_composition import composition_hints
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.rendering.chart_colors import (
    CHART_HUE_TOKENS,
    PALETTE_SLOTS,
    SERIES_COLORS_KEY,
    STATIC_HUE_COLORS,
    static_palette,
)
from cognis.rendering.deliverables import render_standalone_html
from cognis.rendering.rich_visuals import document_series_colors


def validate_rich_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized, _warnings = normalize_rich_payload(payload)
    assert normalized is not None
    return normalized


def render_deliverable_html(title: str, payload: dict[str, Any]) -> str:
    return render_standalone_html(
        SimpleNamespace(title=title, content="", format="rich", rich_payload=payload)
    )


def _chart(*names: str, chart_type: str = "bar", **extra: object) -> dict[str, object]:
    return {
        "type": "chart",
        "spec_version": "cognis.chart.v1",
        "chart_type": chart_type,
        "x_axis": {"type": "category"},
        "series": [
            {"id": f"s{index}", "label": name, "points": [{"x": "A", "y": index + 1}]}
            for index, name in enumerate(names)
        ],
        **extra,
    }


def _donut(*categories: str) -> dict[str, object]:
    return {
        "type": "chart",
        "spec_version": "cognis.chart.v1",
        "chart_type": "donut",
        "x_axis": {"type": "category"},
        "series": [
            {
                "id": "share",
                "label": "Share",
                "points": [{"x": name, "y": 10 + index} for index, name in enumerate(categories)],
            }
        ],
    }


# Sixteen categories: well beyond what one chart's own assignment keeps apart.
CATEGORIES = [
    "Jídlo a potraviny",
    "Bydlení",
    "Doprava",
    "Zdraví",
    "Děti",
    "Oblečení",
    "Zábava",
    "Restaurace",
    "Energie",
    "Pojištění",
    "Dárky",
    "Domácnost",
    "Vzdělávání",
    "Sport",
    "Cestování",
    "Elektronika",
]


def test_every_key_gets_one_distinct_slot_across_charts_and_pages() -> None:
    payload = {
        "title": "Výdaje",
        "pages": [
            {"id": "overview", "title": "Přehled", "blocks": [_donut(*CATEGORIES[:8])]},
            {
                "id": "detail",
                "title": "Detail",
                "blocks": [
                    {"type": "section", "title": "Měsíce", "blocks": [_chart(*CATEGORIES[4:])]},
                    _chart("Jídlo a potraviny", "Cestování", chart_type="line"),
                ],
            },
        ],
    }

    colors = document_series_colors(payload)

    assert set(colors) == {
        "jidlo a potraviny",
        "bydleni",
        "doprava",
        "zdravi",
        "deti",
        "obleceni",
        "zabava",
        "restaurace",
        "energie",
        "pojisteni",
        "darky",
        "domacnost",
        "vzdelavani",
        "sport",
        "cestovani",
        "elektronika",
    }
    slots = list(colors.values())
    assert all(isinstance(slot, int) and 0 <= slot < PALETTE_SLOTS for slot in slots)
    assert len(set(slots)) == len(slots)
    # Chart order and page structure do not matter, only the set of keys.
    reordered = {"blocks": [_chart(*reversed(CATEGORIES))]}
    assert document_series_colors(reordered) == colors


def test_adding_a_series_keeps_every_existing_assignment_when_it_lands_free() -> None:
    base = document_series_colors({"blocks": [_chart(*CATEGORIES[:10])]})
    used = set(base.values())
    extra = next(
        f"Nová kategorie {index}"
        for index in range(200)
        if document_series_colors({"blocks": [_chart(f"Nová kategorie {index}")]}).popitem()[1]
        not in used
    )

    grown = document_series_colors({"blocks": [_chart(*CATEGORIES[:10]), _chart(extra)]})

    assert {key: grown[key] for key in base} == base
    assert grown[next(key for key in grown if key not in base)] not in used


def test_pins_win_and_unpinned_keys_avoid_nothing_but_slots() -> None:
    payload = {
        "chart_colors": {"Jídlo a potraviny": "cyan", "Bydlení": "#7c3aed"},
        "blocks": [_chart(*CATEGORIES[:6]), _donut("Bydlení", "Doprava")],
    }

    colors = document_series_colors(payload)

    assert colors["jidlo a potraviny"] == "cyan"
    assert colors["bydleni"] == "#7c3aed"
    unpinned = [
        value for key, value in colors.items() if key not in {"jidlo a potraviny", "bydleni"}
    ]
    assert all(isinstance(value, int) for value in unpinned)
    assert len(set(unpinned)) == 4


def test_evaluated_series_are_assigned_around_literal_ones() -> None:
    chart = _chart("Bydlení", "Doprava")
    literal = document_series_colors({"blocks": [chart]})

    colors = document_series_colors(
        {"blocks": [chart, {**_chart("placeholder"), "series": {"query": "SELECT 1"}}]},
        {"$.blocks[1]": {"series": _chart("Zdraví", "Bydlení")["series"]}},
    )

    assert {key: colors[key] for key in literal} == literal
    assert colors["zdravi"] not in literal.values()


def test_an_evaluated_series_keeps_its_slot_whichever_page_produced_what() -> None:
    queried = {**_chart("placeholder"), "series": {"query": "SELECT 1"}}
    payload = {
        "pages": [
            {"id": "a", "title": "A", "blocks": [_chart("Doprava"), queried]},
            {"id": "b", "title": "B", "blocks": [queried]},
        ]
    }
    # "Bydlení" and "Elektronika" hash to the same slot.
    page_a = document_series_colors(
        payload, {"$.pages[0].blocks[1]": {"series": _chart("Elektronika")["series"]}}
    )
    page_b = document_series_colors(
        payload,
        {"$.pages[1].blocks[0]": {"series": _chart("Bydlení", "Elektronika")["series"]}},
    )

    assert page_a["elektronika"] == page_b["elektronika"]
    assert page_a["doprava"] == page_b["doprava"]
    # Both evaluated on their own, they share a slot; a chart showing both draws them apart.
    assert page_b["bydleni"] == page_b["elektronika"]
    (fills,) = _chart_fills(
        render_deliverable_html(
            "Výdaje",
            validate_rich_payload({"title": "Výdaje", "blocks": [_chart("Bydlení", "Elektronika")]})
            | {SERIES_COLORS_KEY: page_b},
        )
    )
    assert fills["Bydlení"] != fills["Elektronika"]
    # The series order a query returns does not swap them.
    (reordered,) = _chart_fills(
        render_deliverable_html(
            "Výdaje",
            validate_rich_payload({"title": "Výdaje", "blocks": [_chart("Elektronika", "Bydlení")]})
            | {SERIES_COLORS_KEY: page_b},
        )
    )
    assert reordered == fills


def test_a_shared_slot_goes_to_the_series_the_browser_picks_on_an_exact_hash_tie() -> None:
    # Both keys hash to 0x8fdb968f; the browser orders ties by UTF-16 code units,
    # where the emoji's surrogate 0xD83D sorts before 0xFFFD.
    emoji, replacement = "\U0001f60015599", "\ufffd200c2"
    payload = validate_rich_payload({"title": "T", "blocks": [_chart(replacement, emoji)]})

    (fills,) = _chart_fills(
        render_deliverable_html("T", payload | {SERIES_COLORS_KEY: {emoji: 7, replacement: 7}})
    )

    # The legend renders the emoji in its own element, so read the fills in series order.
    replacement_fill, emoji_fill = fills.values()
    assert emoji_fill == static_palette("default")[7]
    assert replacement_fill != emoji_fill


def test_a_pin_matches_a_label_with_trailing_control_whitespace_in_exports() -> None:
    payload = validate_rich_payload(
        {
            "title": "T",
            "chart_colors": {"Sales\u0085": "#b91c1c"},
            "blocks": [_chart("Sales\u0085", "Costs")],
        }
    )

    (fills,) = _chart_fills(render_deliverable_html("T", payload))

    assert fills["Sales"] == "#b91c1c"


def test_series_names_match_the_browser_whitespace_rules() -> None:
    from cognis.rendering.chart_colors import series_key

    # JavaScript's \s, which the browser uses, includes U+FEFF and U+00A0.
    assert series_key(" Jídlo\ufeffa\u00a0potraviny ") == "jidlo a potraviny"


def test_authors_cannot_supply_the_evaluated_colour_map() -> None:
    with pytest.raises(RichPayloadValidationError) as error:
        validate_rich_payload({"title": "T", SERIES_COLORS_KEY: {}, "blocks": [_chart("A")]})
    assert error.value.reason == "reserved_series_colors"


def test_series_named_like_bindings_can_be_pinned() -> None:
    payload = validate_rich_payload(
        {"title": "T", "blocks": [_chart("query", "bind", series_colors={"query": "teal"})]}
    )
    assert payload["blocks"][0]["series_colors"] == {"query": "teal"}


@pytest.mark.parametrize(
    ("colors", "reason"),
    [
        ({"Jídlo": "turquoise"}, "invalid_chart_color"),
        ({"Jídlo": "#12345"}, "invalid_chart_color"),
        ({"Jídlo": "#gg0000"}, "invalid_chart_color"),
        ({"Jídlo": 3}, "invalid_chart_color"),
        ({"": "red"}, "invalid_chart_colors"),
        (["red"], "invalid_chart_colors"),
    ],
)
def test_invalid_chart_colors_are_rejected(colors: object, reason: str) -> None:
    with pytest.raises(RichPayloadValidationError) as document_error:
        validate_rich_payload({"title": "T", "chart_colors": colors, "blocks": [_chart("Jídlo")]})
    assert document_error.value.reason == reason
    with pytest.raises(RichPayloadValidationError) as block_error:
        validate_rich_payload({"title": "T", "blocks": [_chart("Jídlo", series_colors=colors)]})
    assert block_error.value.reason == reason


def test_valid_pins_are_kept_by_the_validator() -> None:
    pins = {token: token for token in CHART_HUE_TOKENS} | {"Brand": "#E30613"}

    payload = validate_rich_payload(
        {
            "title": "T",
            "chart_colors": pins,
            "blocks": [_chart("Brand", series_colors={"Brand": "red"})],
        }
    )

    assert payload["chart_colors"] == pins
    assert payload["blocks"][0]["series_colors"] == {"Brand": "red"}


def test_exact_colour_with_poor_contrast_gets_a_hint() -> None:
    payload = validate_rich_payload(
        {
            "title": "T",
            "chart_colors": {"Pale": "#fafafa", "Ink": "#0a0a0a", "Mid": "#2f80ed"},
            "blocks": [_chart("Pale", "Ink", "Mid", series_colors={"Night": "#111111"})],
        }
    )

    hints = [
        hint for hint in composition_hints(payload) if hint["code"] == "low_contrast_chart_color"
    ]

    assert sorted(hint["path"] for hint in hints) == [
        "$.blocks[0].series_colors.Night",
        "$.chart_colors.Ink",
        "$.chart_colors.Pale",
    ]
    assert "light" in next(hint for hint in hints if hint["path"].endswith("Pale"))["message"]


def _chart_fills(html: str) -> list[dict[str, str]]:
    """Series label -> fill colour, per chart, from the static export."""
    charts = []
    for svg in BeautifulSoup(html, "html.parser").select("svg.chart-svg"):
        stops = {
            gradient["id"].rsplit("-", 1)[-1]: gradient.select_one('stop[offset="0%"]')[
                "stop-color"
            ]
            for gradient in svg.select("linearGradient")
        }
        labels = [item.get_text(" ", strip=True) for item in svg.select(".chart-legend-item")]
        charts.append({label: stops[str(index + 1)] for index, label in enumerate(labels)})
    return charts


def test_static_export_uses_the_evaluation_map_and_resolves_pins() -> None:
    payload = validate_rich_payload(
        {
            "title": "Výdaje",
            "chart_colors": {"Doprava": "teal", "Zdraví": "#b91c1c"},
            "blocks": [
                _chart("Jídlo a potraviny", "Bydlení", "Doprava"),
                _chart(
                    "Bydlení", "Zdraví", "Jídlo a potraviny", series_colors={"Bydlení": "amber"}
                ),
            ],
        }
    )
    evaluated = {**payload, SERIES_COLORS_KEY: document_series_colors(payload)}

    first, second = _chart_fills(render_deliverable_html("Výdaje", evaluated))

    palette = static_palette("default")
    slots = evaluated[SERIES_COLORS_KEY]
    assert (
        first["Jídlo a potraviny"]
        == second["Jídlo a potraviny"]
        == palette[slots["jidlo a potraviny"]]
    )
    assert first["Bydlení"] == palette[slots["bydleni"]]
    assert second["Bydlení"] == STATIC_HUE_COLORS["amber"]
    assert first["Doprava"] == STATIC_HUE_COLORS["teal"]
    assert second["Zdraví"] == "#b91c1c"


def test_static_export_without_evaluation_derives_the_same_map() -> None:
    payload = validate_rich_payload(
        {"title": "T", "blocks": [_chart(*CATEGORIES[:9]), _chart(*CATEGORIES[5:12])]}
    )

    first, second = _chart_fills(render_deliverable_html("T", payload))
    with_map = _chart_fills(
        render_deliverable_html(
            "T", {**payload, SERIES_COLORS_KEY: document_series_colors(payload)}
        )
    )

    for label in set(first) & set(second):
        assert first[label] == second[label]
    assert [first, second] == with_map
    assert len(set(first.values()) | set(second.values())) == 12
