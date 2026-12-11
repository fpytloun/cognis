"""Video block contract: accepted sources, validation, bindings and export fallbacks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.channels.rich_markdown import render_rich_markdown
from cognis.models.deliverable import RichPayloadValidationError, normalize_required_rich_payload
from cognis.rendering.deliverables import render_standalone_html
from cognis.rendering.rich_video import parse_video_source

FIXTURE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "rich_video_sources.json").read_text()
)


@pytest.mark.parametrize("case", FIXTURE, ids=[repr(case["input"]) for case in FIXTURE])
def test_video_sources_match_the_shared_fixture(case: dict[str, Any]) -> None:
    source = parse_video_source(case["input"])
    expected = case["expected"]
    if expected is None:
        assert source is None
        return
    assert source is not None
    assert (source.provider, source.id, source.hash, source.start) == (
        expected["provider"],
        expected["id"],
        expected["hash"],
        expected["start"],
    )
    assert source.embed_url() == expected["embed"]
    assert source.watch_url() == expected["watch"]


def _row(payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        deliverable_id="dlv_" + "a" * 32,
        owner_email="owner@example.com",
        version=1,
        format="rich",
        title="Advent",
        content="Advent",
        content_hash="h",
        rich_hash="h",
        rich_payload=payload,
        render_metadata={},
        export_metadata={},
    )


def test_a_video_block_normalizes_and_keeps_only_given_fields() -> None:
    payload, _ = normalize_required_rich_payload(
        {
            "blocks": [
                {"type": "video", "video": " https://youtu.be/dQw4w9WgXcQ "},
                {
                    "type": "video",
                    "title": "Day 2",
                    "video": "https://vimeo.com/76979871",
                    "caption": "Washed **Kenya**",
                    "start": 30,
                    "aspect_ratio": "4:3",
                },
                {"type": "video", "video": {"bind": "{{ params.video }}"}},
                {"type": "video", "video": None},
            ],
            "params": {"video": {"type": "text", "max_length": 200}},
        }
    )
    assert payload["blocks"] == [
        {"type": "video", "video": "https://youtu.be/dQw4w9WgXcQ"},
        {
            "type": "video",
            "title": "Day 2",
            "video": "https://vimeo.com/76979871",
            "caption": "Washed **Kenya**",
            "start": 30,
            "aspect_ratio": "4:3",
        },
        {"type": "video", "video": {"bind": "{{ params.video }}"}},
        {"type": "video", "video": None},
    ]


@pytest.mark.parametrize(
    ("block", "reason", "path"),
    [
        ({"type": "video"}, "invalid_video_block", "$.blocks[0].video"),
        (
            {"type": "video", "video": "https://example.org/watch?v=dQw4w9WgXcQ"},
            "invalid_video_block",
            "$.blocks[0].video",
        ),
        (
            {"type": "video", "video": "dQw4w9WgXcQ", "start": -1},
            "invalid_video_block",
            "$.blocks[0].start",
        ),
        (
            {"type": "video", "video": "dQw4w9WgXcQ", "aspect_ratio": "3:2"},
            "invalid_video_block",
            "$.blocks[0].aspect_ratio",
        ),
        (
            {"type": "video", "video": "dQw4w9WgXcQ", "autoplay": True},
            "invalid_video_block",
            "$.blocks[0].autoplay",
        ),
        (
            {"type": "video", "video": {"query": "SELECT 'dQw4w9WgXcQ' AS video"}},
            "invalid_video_block",
            "$.blocks[0].video",
        ),
    ],
)
def test_malformed_video_blocks_are_rejected_with_a_path(
    block: dict[str, Any], reason: str, path: str
) -> None:
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload({"blocks": [block]})
    assert (caught.value.reason, caught.value.path) == (reason, path)


def test_the_write_tool_schema_offers_the_video_block() -> None:
    from cognis.tools.builtin.workflow import _GENERIC_RICH_BLOCK_SCHEMA

    assert "video" in _GENERIC_RICH_BLOCK_SCHEMA["properties"]["type"]["enum"]


@pytest.mark.parametrize("target", ["html", "pdf"])
def test_static_exports_link_to_the_video_and_never_embed_a_player(target: str) -> None:
    payload, _ = normalize_required_rich_payload(
        {
            "language": "cs",
            "blocks": [
                {
                    "type": "video",
                    "title": "Den 1",
                    "video": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "start": 75,
                    "caption": "Etiopie **Guji**",
                },
                {"type": "video", "title": "Den 2", "video": None},
            ],
        }
    )
    page = render_standalone_html(_row(payload), render_target=target)
    assert "<iframe" not in page
    assert (
        'href="https://www.youtube.com/watch?v=dQw4w9WgXcQ&amp;t=75s">Přehrát na YouTube</a>'
        in page
    )
    assert "<strong>Guji</strong>" in page
    assert "Žádné video." in page


def test_markdown_export_links_to_the_video() -> None:
    payload, _ = normalize_required_rich_payload(
        {
            "blocks": [
                {"type": "video", "title": "Day 1", "video": "https://vimeo.com/76979871#t=1m"},
                {"type": "video", "title": "Day 2", "video": ""},
                # An explicit 0 starts from the beginning despite the URL's t=.
                {"type": "video", "video": "https://youtu.be/dQw4w9WgXcQ?t=90", "start": 0},
            ]
        }
    )
    text = render_rich_markdown(
        payload,
        title="Advent",
        full_view_link=None,
        deliverable_id="dlv_" + "a" * 32,
        fallback_text="Advent",
    )
    assert "[Watch on Vimeo](https://vimeo.com/76979871#t=60s)" in text
    assert "No video." in text
    assert "(https://www.youtube.com/watch?v=dQw4w9WgXcQ)" in text
