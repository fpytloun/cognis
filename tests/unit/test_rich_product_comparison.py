from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.channels.rich_markdown import render_rich_markdown
from cognis.core.rich_composition import composition_hints
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.rendering.deliverables import render_standalone_html

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "ui"
    / "e2e"
    / "fixtures"
    / "rich-products"
    / "beds-product-comparison.json"
)


def _payload(**product: Any) -> dict[str, Any]:
    return {
        "blocks": [
            {
                "type": "product_comparison",
                "title": "Beds",
                "criteria": [
                    {"key": "parent", "label": "Bedtime", "kind": "rating"},
                    {"key": "price", "label": "Price", "kind": "price"},
                    {"key": "risk", "label": "Watch out", "kind": "text"},
                ],
                "products": [
                    {
                        "id": "lucky",
                        "title": "Benlemi LUCKY",
                        "media": [{"ref": "att_lucky", "alt": "House bed"}],
                        "price": {"from": 8491, "to": 11090, "currency": "CZK"},
                        "href": "https://www.benlemi.cz/lucky/",
                        "recommended": True,
                        "values": {
                            "parent": {
                                "score": 5,
                                "label": "Excellent",
                                "note": "Lie down next to",
                            },
                            "risk": "Space",
                        },
                        **product,
                    },
                    {
                        "id": "slakt",
                        "title": "IKEA SLÄKT",
                        "media": [{"ref": "att_slakt", "alt": "White bed"}],
                        "price": {"from": 6790, "currency": "CZK"},
                        "values": {"parent": {"score": 3}},
                    },
                ],
            }
        ]
    }


def test_bed_fixture_is_a_valid_product_comparison_without_product_hints() -> None:
    payload, warnings = normalize_rich_payload(json.loads(FIXTURE.read_text(encoding="utf-8")))
    assert warnings == []
    assert payload is not None
    block = payload["blocks"][1]
    assert block["type"] == "product_comparison"
    assert [product["id"] for product in block["products"] if product.get("recommended")] == [
        "lucky"
    ]
    assert [hint for hint in composition_hints(payload) if "product" in hint["code"]] == []


@pytest.mark.parametrize(
    ("change", "reason", "path"),
    [
        (
            {"href": "javascript:alert(1)"},
            "unsafe_rich_url",
            "$.blocks[0].products[0].href",
        ),
        ({"href": "/relative"}, "unsafe_rich_url", "$.blocks[0].products[0].href"),
        (
            {"price": {"from": 10, "currency": "czk"}},
            "invalid_product_comparison",
            "$.blocks[0].products[0].price.currency",
        ),
        (
            {"price": {"from": "8 491 Kč", "currency": "CZK"}},
            "invalid_product_comparison",
            "$.blocks[0].products[0].price.from",
        ),
        (
            {"price": {"from": 100, "to": 50, "currency": "CZK"}},
            "invalid_product_price_range",
            "$.blocks[0].products[0].price.to",
        ),
        (
            {"values": {"comfort": "High"}},
            "unknown_product_criterion",
            "$.blocks[0].products[0].values.comfort",
        ),
        (
            {"values": {"parent": {"score": 6}}},
            "invalid_product_rating",
            "$.blocks[0].products[0].values.parent",
        ),
        (
            {"values": {"parent": "Excellent"}},
            "invalid_product_rating",
            "$.blocks[0].products[0].values.parent",
        ),
        (
            {"values": {"price": "cheap"}},
            "product_price_value_not_allowed",
            "$.blocks[0].products[0].values.price",
        ),
        (
            {"media": [{"src": "https://shop.example/bed.jpg", "alt": "Bed"}]},
            "invalid_product_comparison",
            "$.blocks[0].products[0].media[0]",
        ),
        (
            {"media": [{"ref": "att_lucky", "source_url": "javascript:alert(1)"}]},
            "unsafe_rich_url",
            "$.blocks[0].products[0].media[0].source_url",
        ),
        ({"id": "slakt"}, "duplicate_product_id", "$.blocks[0].products[1].id"),
        ({"html": "<b>x</b>"}, "invalid_product_comparison", "$.blocks[0].products[0]"),
    ],
)
def test_invalid_products_are_rejected_with_a_correctable_path(
    change: dict[str, Any], reason: str, path: str
) -> None:
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(_payload(**change))
    assert (error.value.reason, error.value.path) == (reason, path)


def test_products_without_image_or_price_get_composition_hints() -> None:
    payload = _payload()
    bare = deepcopy(payload["blocks"][0]["products"][1])
    del bare["media"], bare["price"]
    payload["blocks"][0]["products"][1] = bare
    normalized, _ = normalize_rich_payload(payload)
    codes = {(hint["code"], hint["path"]) for hint in composition_hints(normalized)}
    assert ("product_without_image", "$.blocks[0].products[1].media") in codes
    assert ("product_without_price", "$.blocks[0].products[1].price") in codes


def test_markdown_fallback_keeps_each_product_whole_then_compares() -> None:
    payload, _ = normalize_rich_payload(json.loads(FIXTURE.read_text(encoding="utf-8")))
    markdown = render_rich_markdown(
        payload,
        title="Beds",
        full_view_link=None,
        deliverable_id="dlv_beds",
        fallback_text="Beds",
    )
    lucky = markdown.index("### Benlemi LUCKY 120×200 \\+ přistýlka SLEEP — Doporučení")
    plotty = markdown.index("### Benlemi PLOTTY")
    lucky_card = markdown[lucky:plotty]
    assert "**8\u00a0491–11\u00a0090\u00a0CZK** (+ SLEEP 2 889–3 290 Kč, teď −10 %)" in lucky_card
    assert (
        "[benlemi\\.cz ↗](https://www.benlemi.cz/detska-postel-domecek-lucky-s-bocnim-stitem/)"
        in (lucky_card)
    )
    assert "- Uspávání s rodičem: 5/5 Výborné — rodič si lehne přímo vedle" in lucky_card
    assert "- ✗ Zábrana i přistýlka se dokupují zvlášť" in lucky_card
    table = markdown.index("|  | Benlemi LUCKY 120×200 + přistýlka SLEEP | Benlemi PLOTTY")
    assert table > markdown.index("### IKEA SLÄKT s přistýlkou")
    assert (
        "| Cena | 8\u00a0491–11\u00a0090\u00a0CZK | 36\u00a0590–42\u00a0890\u00a0CZK |" in markdown
    )


def test_static_export_renders_cards_before_a_highlighted_table() -> None:
    payload, _ = normalize_rich_payload(_payload())
    html = render_standalone_html(
        SimpleNamespace(format="rich", title="Beds", content="Beds", rich_payload=payload)
    )
    cards = html.index('<div class="product-cards">')
    table = html.index('<table class="product-table">')
    assert cards < table
    assert '<article class="product-card recommended">' in html
    assert '<th class="recommended" scope="col">Benlemi LUCKY</th>' in html
    assert '<td class="recommended">5/5 Excellent</td>' in html
    assert "<strong>5/5 Excellent</strong> <small>Lie down next to</small>" in html
    assert '<strong class="product-price">8\u00a0491–11\u00a0090\u00a0CZK</strong>' in html
    assert '<a class="product-link" href="https://www.benlemi.cz/lucky/">benlemi.cz ↗</a>' in html
    assert "<td>3/5</td>" in html
    assert "<td>—</td>" in html
