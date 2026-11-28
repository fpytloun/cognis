from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from cognis.core.deliverable_media import icon_dominant_hue
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.tools.builtin.workflow import _GENERIC_RICH_PAYLOAD_SCHEMA


def _payload(identity: dict) -> dict:
    return {
        "title": "Káva",
        "metadata": {"viewer_identity": identity},
        "blocks": [{"type": "markdown", "content": "x"}],
    }


def _png(color: str, size: int = 64, background: str | None = None) -> bytes:
    image = Image.new("RGBA", (size, size), background or (0, 0, 0, 0))
    inner = Image.new("RGBA", (size // 2, size // 2), color)
    image.paste(inner, (size // 4, size // 4))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@pytest.mark.parametrize(
    ("accent", "expected"),
    [("teal", "teal"), ("#C8A27A", "#c8a27a"), ("none", "none")],
)
def test_accent_accepts_hue_token_hex_and_none(accent: str, expected: str) -> None:
    payload, _ = normalize_rich_payload(_payload({"label": "Káva", "accent": accent}))
    assert payload["metadata"]["viewer_identity"]["accent"] == expected


def test_accent_alone_and_header_choice_are_valid_identity() -> None:
    payload, _ = normalize_rich_payload(_payload({"accent": "amber", "header": "plain"}))
    assert payload["metadata"]["viewer_identity"] == {"accent": "amber", "header": "plain"}


@pytest.mark.parametrize(
    ("identity", "reason"),
    [
        ({"label": "Káva", "accent": "brown"}, "invalid_viewer_identity_accent"),
        ({"label": "Káva", "accent": "#abc"}, "invalid_viewer_identity_accent"),
        ({"label": "Káva", "accent": "url(x)"}, "invalid_viewer_identity_accent"),
        ({"label": "Káva", "header": "banner"}, "invalid_viewer_identity_header"),
        ({"label": "Káva", "color": "teal"}, "unknown_viewer_identity_field"),
    ],
)
def test_accent_rejects_free_form_values(identity: dict, reason: str) -> None:
    with pytest.raises(RichPayloadValidationError, match=reason):
        normalize_rich_payload(_payload(identity))


def test_llm_schema_declares_accent_and_header() -> None:
    identity = _GENERIC_RICH_PAYLOAD_SCHEMA["properties"]["metadata"]["properties"][
        "viewer_identity"
    ]["oneOf"][1]
    assert "accent" in identity["properties"]
    assert identity["properties"]["header"]["enum"] == ["tint", "plain"]


@pytest.mark.parametrize(
    ("color", "expected"),
    [("#2563eb", "blue"), ("#16a34a", "green"), ("#dc2626", "red"), ("#7c3aed", "violet")],
)
def test_icon_dominant_hue_snaps_to_the_nearest_token(color: str, expected: str) -> None:
    assert icon_dominant_hue(_png(color)) == expected


def test_icon_dominant_hue_prefers_vivid_mark_over_neutral_background() -> None:
    assert icon_dominant_hue(_png("#d97706", background="#f4f4f4")) == "orange"


def test_icon_dominant_hue_is_none_for_grey_and_for_undecodable_bytes() -> None:
    assert icon_dominant_hue(_png("#808080", background="#ffffff")) is None
    assert icon_dominant_hue(b"not an image") is None


def test_icon_dominant_hue_is_deterministic_and_large_icons_are_not_decoded() -> None:
    large = _png("#0d9488", size=1900)
    assert icon_dominant_hue(large) == icon_dominant_hue(large) == "teal"
    # Above the pixel cap the image is skipped before decoding, whatever its colour.
    assert icon_dominant_hue(_png("#0d9488", size=2100)) is None
