"""Advisory composition feedback; never a persistence or validity gate."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, TypedDict

from cognis.rendering.chart_colors import HEX_COLOR_RE, low_contrast_modes


class CompositionHint(TypedDict):
    """One actionable observation about an authored block."""

    code: str
    path: str
    message: str


MARKDOWN_DOMINANCE_RATIO = 0.7
MARKDOWN_DOMINANCE_MIN_CHARS = 1200
LONG_PROSE_CHARS = 1800
NUMERIC_TABLE_MIN_ROWS = 8
NUMERIC_TABLE_MIN_COLUMNS = 2
CHART_MIN_POINTS = 3
CUSTOM_BLOCKS_ADVISED_MAX = 2
# Advice starts before the validation limits of 80 blocks per page and 512 per document.
PAGE_BLOCKS_ADVISED_MAX = 64
UNPAGED_DASHBOARD_ADVISED_MAX = 40

EXPECTED_SLOTS = {
    "report": {
        "opening": {"hero"},
        "key_figures": {"metric", "figure", "chart", "product_comparison"},
        "evidence": {
            "chart",
            "figure",
            "table",
            "comparison_matrix",
            "product_comparison",
            "source_list",
            "evidence_report",
        },
        "next_step": {"callout", "steps", "checklist", "action"},
    },
    "dashboard": {
        "orientation": {"hero", "section_header"},
        "signals": {"metric", "status_grid"},
        "evidence": {"chart", "table", "data_table"},
        "next_step": {"callout", "steps", "action"},
    },
    "pulse": {
        "opening": {"hero"},
        "signals": {"metric"},
        "stories": {"section", "columns", "card_grid", "day_agenda"},
        "next_step": {"callout"},
        "sources": {"source_list"},
    },
}
STRUCTURED_TYPES = {
    "data_table",
    "select",
    "date_range",
    "toggle",
    "search",
    "segmented",
    "figure",
    "video",
    "mermaid",
    "gallery",
    "chart",
    "metric",
    "table",
    "comparison_matrix",
    "decision_matrix",
    "product_comparison",
    "key_value",
    "kv",
    "status_grid",
    "steps",
    "timeline",
    "day_agenda",
    "checklist",
    "research_answer",
    "evidence_report",
    "claim_cards",
    "custom",
    "family_tree",
    "person_profile",
    "person_grid",
    "photo_grid",
}
TEXT_FIELDS = {"title", "label", "content", "text", "body", "summary", "dek", "description"}


def _blocks(value: Any, path: str = "$.blocks") -> Iterator[tuple[dict[str, Any], str]]:
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _blocks(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        if isinstance(value.get("type"), str):
            yield value, path
        for key in ("blocks", "children", "items"):
            if key in value:
                yield from _blocks(value[key], f"{path}.{key}")


def composition_hints(payload: dict[str, Any] | None) -> list[CompositionHint]:
    """Return stable, non-blocking hints for a normalized Rich payload."""
    if payload is None:
        return []
    from cognis.rendering.rich_pages import rich_block_roots

    blocks = [entry for root, path in rich_block_roots(payload) for entry in _blocks(root, path)]
    types = {block.get("type") for block, _ in blocks}
    hints: list[CompositionHint] = []

    def hint(code: str, path: str, message: str) -> None:
        hints.append({"code": code, "path": path, "message": message})

    def color_hints(colors: Any, path: str) -> None:
        if not isinstance(colors, dict):
            return
        for name, pin in colors.items():
            if isinstance(pin, str) and HEX_COLOR_RE.fullmatch(pin):
                modes = low_contrast_modes(pin)
                if modes:
                    hint(
                        "low_contrast_chart_color",
                        f"{path}.{name}",
                        f"{pin} is hard to see on the {' and '.join(modes)} theme. Use a hue "
                        "token such as 'blue' so each theme picks a readable shade, or a colour "
                        "with more contrast.",
                    )

    color_hints(payload.get("chart_colors"), "$.chart_colors")

    markdown_chars = sum(
        len(block.get("content", ""))
        for block, _ in blocks
        if block.get("type") == "markdown" and isinstance(block.get("content"), str)
    )
    text_chars = sum(
        len(value)
        for block, _ in blocks
        for key, value in block.items()
        if key in TEXT_FIELDS and isinstance(value, str)
    )
    if (
        markdown_chars >= MARKDOWN_DOMINANCE_MIN_CHARS
        and markdown_chars / max(1, text_chars) >= MARKDOWN_DOMINANCE_RATIO
    ):
        hint(
            "markdown_dominant",
            "$.blocks",
            "Most text is in Markdown. Give evidence, comparisons or sequences their own structured blocks.",
        )
    if not types.intersection(STRUCTURED_TYPES):
        hint(
            "no_structured_content",
            "$.blocks",
            "Add a structured or visual block only where it helps the reader understand or decide.",
        )
    for block, path in blocks:
        kind = block.get("type")
        if kind == "data_table" and not block.get("row_key"):
            hint("missing_row_key", path, "Declare a stable row_key so live rows retain identity.")
        if (
            payload.get("data_sources")
            and kind in {"metric", "chart", "table", "data_table"}
            and not any(
                isinstance(value, dict) and ("bind" in value or "query" in value)
                for value in block.values()
            )
        ):
            hint(
                "static_data_block",
                path,
                "This value is literal. Bind it to a declared data source if it should refresh.",
            )
        prose = max(
            (
                len(block.get(key, ""))
                for key in ("content", "text", "body")
                if isinstance(block.get(key), str)
            ),
            default=0,
        )
        if kind != "code" and prose > LONG_PROSE_CHARS:
            hint(
                "long_prose",
                path,
                "This prose block is long. Split at meaningful headings or extract its evidence into structured blocks.",
            )
        if kind == "table":
            rows = block.get("rows") or block.get("data", [])
            if isinstance(rows, list) and len(rows) >= NUMERIC_TABLE_MIN_ROWS:
                numeric_columns: set[str | int] = set()
                for row in rows:
                    cells = (
                        row.items()
                        if isinstance(row, dict)
                        else enumerate(row)
                        if isinstance(row, list)
                        else ()
                    )
                    numeric_columns.update(
                        key
                        for key, value in cells
                        if isinstance(value, (int, float)) and not isinstance(value, bool)
                    )
                if len(numeric_columns) >= NUMERIC_TABLE_MIN_COLUMNS:
                    hint(
                        "numeric_table",
                        path,
                        "Several numeric columns across many rows may be easier to compare in a sourced chart.",
                    )
        if kind == "product_comparison":
            for index, product in enumerate(block.get("products", [])):
                product_path = f"{path}.products[{index}]"
                if not product.get("media"):
                    hint(
                        "product_without_image",
                        f"{product_path}.media",
                        "Add a product photo; readers recognize products by their image first.",
                    )
                if not product.get("price"):
                    hint(
                        "product_without_price",
                        f"{product_path}.price",
                        "Add the price (from/to and ISO currency) so products can be compared.",
                    )
        if kind == "custom":
            if not block.get("fallback") and not block.get("media"):
                hint(
                    "custom_without_fallback",
                    f"{path}.fallback",
                    "Add a fallback text or image; PDF, HTML and Markdown exports never run custom code.",
                )
            if not any(block.get(key) for key in ("height", "aspect_ratio", "fill")):
                hint(
                    "custom_without_size",
                    f"{path}.height",
                    "Declare a height or aspect_ratio so the page keeps its layout while the frame loads.",
                )
        if kind == "chart":
            color_hints(block.get("series_colors"), f"{path}.series_colors")
            series = block.get("series", [])
            points = max(
                (len(item.get("points", [])) for item in series if isinstance(item, dict)),
                default=0,
            )
            if points < CHART_MIN_POINTS:
                hint(
                    "short_chart",
                    path,
                    "Fewer than three points rarely justify a chart; use a metric or comparison instead.",
                )
            if not any(block.get(key) for key in ("source", "source_ids", "source_url")):
                hint(
                    "unsourced_chart",
                    f"{path}.source",
                    "Give the chart a source so its evidence can be checked.",
                )
    if sum(block.get("type") == "custom" for block, _ in blocks) > CUSTOM_BLOCKS_ADVISED_MAX:
        hint(
            "many_custom_blocks",
            "$.blocks",
            "Use a custom block only where no existing block fits; built-in blocks export, search and theme themselves.",
        )
    if sum(block.get("type") == "callout" for block, _ in blocks) > 1:
        hint(
            "multiple_callouts",
            "$.blocks",
            "Keep one callout for the primary decision or next step.",
        )
    payload_type = (
        payload.get("type") or payload.get("metadata", {}).get("presentation") or "report"
    )
    if payload_type != "dashboard" and payload.get("pages"):
        hint(
            "pages_outside_dashboard",
            "$.pages",
            "Pages are meant for dashboards and microapps. For alternatives inside a document, use tabs within a section.",
        )
    identity = payload.get("metadata", {}).get("viewer_identity")
    if (payload_type == "dashboard" or payload.get("pages")) and not (
        isinstance(identity, dict) and identity.get("icon")
    ):
        hint(
            "missing_icon",
            "$.metadata.viewer_identity.icon",
            "Give this dashboard or app an icon (a small SVG or generated image ref, with alt) "
            "so readers can tell it apart in the Library, chat and browser tabs.",
        )
    for root, root_path in rich_block_roots(payload):
        count = sum(1 for _ in _blocks(root, root_path))
        if count > PAGE_BLOCKS_ADVISED_MAX:
            hint(
                "page_near_block_limit",
                root_path,
                f"This page holds {count} of at most 80 blocks, nested blocks included. Move a "
                "working area to its own page; a document holds up to 8 pages and 512 blocks.",
            )
    if (
        payload_type == "dashboard"
        and not payload.get("pages")
        and payload.get("data_sources")
        and len(blocks) > UNPAGED_DASHBOARD_ADVISED_MAX
    ):
        hint(
            "large_dashboard_without_pages",
            "$.blocks",
            "A viewer evaluates and renders one page at a time. Split separate working areas "
            "of a large dashboard into pages so each opens quickly.",
        )
    # A micro app's custom block carries its own orientation, evidence and next step.
    is_app = payload_type == "dashboard" and "custom" in types
    for slot, accepted in EXPECTED_SLOTS[payload_type].items():
        if not is_app and not types.intersection(accepted):
            hint(
                "missing_slot",
                "$.blocks",
                f"{payload_type.title()} is missing its {slot.replace('_', ' ')} slot.",
            )
    return hints
