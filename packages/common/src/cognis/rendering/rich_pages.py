"""Document roots shared by Rich validation, evaluation and rendering."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

# Block types the viewer can show as the document header of a `pages` document.
_HEADER_BLOCK_TYPES = frozenset({"hero", "section_header", "markdown"})
# What exports say instead of an interactive block without a fallback.
# A person_profile is the viewer's side panel and never appears in exports.
LIVE_BLOCK_STATIC_NOTES = {
    "map": "The interactive map is available in the live document.",
    "calendar": "The interactive calendar is available in the live document.",
    "family_tree": "Interactive family tree. Open the live document to use it.",
    "person_grid": "People of the family tree. Open the live document to browse them.",
    "photo_grid": "Family photos. Open the live document to view them.",
}
_CZECH_NOTES = {
    "map": "Interaktivní mapa je k dispozici v živém dokumentu.",
    "calendar": "Interaktivní kalendář je k dispozici v živém dokumentu.",
}


def live_block_static_note(block_type: str, language: str | None) -> str:
    """Return the export note for a live-only block."""
    if language == "cs" and block_type in _CZECH_NOTES:
        return _CZECH_NOTES[block_type]
    return LIVE_BLOCK_STATIC_NOTES[block_type]


def rich_block_roots(payload: dict[str, Any]) -> Iterator[tuple[list[Any], str]]:
    """Yield authored block lists with stable JSON evaluation addresses."""
    if "pages" in payload:
        for index, page in enumerate(payload["pages"]):
            yield page["blocks"], f"$.pages[{index}].blocks"
    else:
        yield payload.get("blocks", []), "$.blocks"


def rich_page_roots(payload: dict[str, Any], page: str | None) -> list[tuple[list[Any], str]]:
    """Return the block lists one viewer page shows, or every root for ``None``.

    A viewer can hoist the first block of the first page above every page as the
    document header, so a later page also includes that block when it can be one.
    Raises ``ValueError`` for a page the document does not declare.
    """
    if page is None:
        return list(rich_block_roots(payload))
    pages = payload.get("pages") or []
    index = next((i for i, item in enumerate(pages) if item.get("id") == page), None)
    if index is None:
        raise ValueError("unknown page")
    roots = [(pages[index]["blocks"], f"$.pages[{index}].blocks")]
    header = pages[0]["blocks"][:1]
    if index and header and header[0].get("type") in _HEADER_BLOCK_TYPES:
        roots.insert(0, (header, "$.pages[0].blocks"))
    return roots


def rich_export_blocks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Expose all pages, in order, to non-interactive block renderers."""
    if "pages" not in payload:
        return list(payload.get("blocks", []))
    return [
        block
        for page in payload["pages"]
        for block in [
            {"type": "markdown", "content": f"# {page['title']}"},
            *page["blocks"],
        ]
    ]
