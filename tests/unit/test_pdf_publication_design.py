"""Print composition keeps semantic content and uses offline publication fonts."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from fontTools.ttLib import TTFont
from pypdf import PdfReader
from weasyprint import HTML
from weasyprint.text.fonts import FontConfiguration

from cognis.rendering import deliverables
from cognis.rendering.deliverables import (
    _blocked_url_fetcher,
    _render_intro,
    _render_pdf_sync,
    render_standalone_html,
)
from cognis.rendering.rich_visuals import normalize_chart, render_chart_svg


def test_semantic_badges_take_precedence_over_topic_tags():
    intro = _render_intro(
        {
            "title": "Review",
            "tags": ["Topic"],
            "badges": [{"label": "Verified", "tone": "success"}],
        },
        fallback_title="Report",
    )
    assert "Verified" in intro
    assert "Topic" not in intro
    assert intro.index("Verified") < intro.index("<h1")


@pytest.mark.parametrize("name", ["archivo", "jetbrains-mono"])
def test_publication_fonts_are_vendored_and_allowlisted(name):
    resource = _blocked_url_fetcher(f"cognis-asset:{name}")
    assert resource["mime_type"] == "font/woff2"
    assert resource["string"][:4] == b"wOF2"
    with pytest.raises(ValueError):
        _blocked_url_fetcher(f"cognis-asset:{name}/../../secret")


def test_czech_diacritics_use_publication_fonts_in_every_weight():
    pangram = "Příliš žluťoučký kůň úpěl ďábelské ódy"
    upper = pangram.upper()
    row = SimpleNamespace(
        title=pangram,
        format="rich",
        content="",
        rich_payload={
            "blocks": [
                {"type": "hero", "title": pangram, "subtitle": upper},
                {
                    "type": "section",
                    "title": pangram,
                    "blocks": [
                        {"type": "markdown", "content": f"**{pangram}** {pangram}\n\n`{upper}`"},
                        {"type": "table", "columns": [upper, pangram], "rows": [[pangram, upper]]},
                        {
                            "type": "key_value",
                            "variant": "summary",
                            "items": [{"label": upper, "value": pangram}],
                        },
                        {
                            "type": "tabs",
                            "items": [
                                {"type": "section", "title": upper, "blocks": []},
                                {"type": "section", "title": pangram, "blocks": []},
                            ],
                        },
                    ],
                },
            ]
        },
    )
    reader = PdfReader(BytesIO(_render_pdf_sync(render_standalone_html(row, render_target="pdf"))))
    fonts = {
        str(font.get_object().get("/BaseFont"))
        for page in reader.pages
        for font in page["/Resources"]["/Font"].values()
    }
    assert pangram in "".join(page.extract_text() for page in reader.pages)
    assert fonts
    assert all("Archivo" in font or "JetBrains" in font for font in fonts), fonts


def test_print_summary_grid_and_short_table_pagination():
    row = SimpleNamespace(
        title="Cost review",
        format="rich",
        content="",
        rich_payload={
            "blocks": [
                {"type": "hero", "title": "Cost review"},
                {
                    "type": "key_value",
                    "variant": "summary",
                    "items": [{"label": f"Metric {i}", "value": f"${i}"} for i in range(6)],
                },
                {"type": "markdown", "content": "\n\n".join(["A measured observation. " * 8] * 8)},
                {
                    "type": "table",
                    "title": "Accelerator costs",
                    "columns": ["Component", "Cost"],
                    "rows": [["Fixed fee", "$18"], ["Premium", "$1,366"], ["Total", "~$1,384"]],
                },
            ]
        },
    )
    source = render_standalone_html(row, render_target="pdf")
    assert BeautifulSoup(source, "html.parser").select_one("table.short-table")
    document = HTML(string=source, url_fetcher=_blocked_url_fetcher).render(
        font_config=FontConfiguration()
    )
    cells = [
        box
        for page in document.pages
        for box in page._page_box.descendants()
        if box.element_tag == "div"
        and box.element is not None
        and box.element.find("dt") is not None
    ]
    assert len(cells) == 6
    assert len({round(cell.position_x) for cell in cells}) == 3
    assert len({round(cell.position_y) for cell in cells}) == 2
    reader = PdfReader(BytesIO(_render_pdf_sync(source)))
    pages = [page.extract_text() for page in reader.pages]
    assert any("Accelerator costs" in page and "~$1,384" in page for page in pages)
    fonts = [
        str(font.get_object().get("/BaseFont"))
        for page in reader.pages
        for font in page["/Resources"]["/Font"].values()
    ]
    assert any("Archivo" in font for font in fonts)
    assert any("JetBrains" in font for font in fonts)


def _km_chart(title: str, **extra) -> dict:
    return {
        "type": "chart",
        "spec_version": "cognis.chart.v1",
        "chart_type": "stacked_bar",
        "title": title,
        "description": title,
        "y_axis": {"type": "linear", "unit": "km", "label": "Distance driven"},
        "time_bucket": {"interval": "1y", "aggregate": "sum", "fill": "zero"},
        "series": [
            {
                "label": "Fuel",
                "points": [{"x": "2021-03-01", "y": 12000}, {"x": "2025-02-01", "y": 1650000}],
            },
            {"label": "Service and maintenance", "points": [{"x": "2025-07-01", "y": 18000}]},
            {"label": "Tyres", "points": [{"x": "2022-04-01", "y": 3000}]},
            {"label": "Insurance", "points": [{"x": "2023-04-01", "y": 9500}]},
        ],
        **extra,
    }


def _glyph_width(font_size: float):
    font = TTFont(Path(deliverables.__file__).parent / "assets/publication/archivo.woff2")
    advances = font["hmtx"].metrics
    glyphs = font.getBestCmap()
    em = font["head"].unitsPerEm

    def width(text: str) -> float:
        # Glyphs missing from the subset fall back to another face; count a full em.
        return (
            sum(advances[glyphs[ord(char)]][0] if ord(char) in glyphs else em for char in text)
            * font_size
            / em
        )

    return width


@pytest.mark.parametrize("presentation", ["report", "pulse"])
def test_print_charts_in_columns_keep_readable_unclipped_axis_text(presentation):
    """Half-width print charts are drawn at their column size: axis and legend text keep
    their 12px/11px CSS size instead of shrinking to 5-6px, and no label leaves the chart."""

    row = SimpleNamespace(
        title="Car costs",
        format="rich",
        content="",
        rich_payload={
            "type": presentation,
            "number_format": {"locale": "cs-CZ"},
            "blocks": [
                _km_chart("Full width", legend_position="right"),
                {"type": "grid", "blocks": [_km_chart("Half"), _km_chart("Half right")]},
                {
                    "type": "columns",
                    "blocks": [
                        _km_chart("Column", surface="outlined"),
                        {"type": "markdown", "content": "Beside the chart."},
                    ],
                },
                {
                    "type": "grid",
                    "columns": 3,
                    "blocks": [_km_chart(f"Third {i}") for i in range(3)],
                },
                # A titled block: its heading must not take the first chart track.
                {
                    "type": "columns",
                    "title": "Titled columns",
                    "blocks": [
                        {"type": "markdown", "content": "Text first."},
                        _km_chart("Second track"),
                    ],
                },
                # Intro text sits in its own full row, so the chart keeps the first track.
                {
                    "type": "columns",
                    "title": "Intro columns",
                    "content": "Intro text",
                    "blocks": [
                        _km_chart("First track"),
                        {"type": "markdown", "content": "Beside."},
                    ],
                },
                # Metrics in narrow tracks and a chart spanning the row: nothing stacks.
                {
                    "type": "grid",
                    "columns": 4,
                    "blocks": [
                        *({"type": "metric", "label": f"M{i}", "value": i} for i in range(4)),
                        _km_chart("Spanning", span=4),
                    ],
                },
                _km_chart(
                    "Hundred legend",
                    chart_type="donut",
                    legend_position="right",
                    y_axis=None,
                    time_bucket=None,
                    series=[
                        {
                            "label": "Share",
                            "points": [{"x": f"Category {i:03d}", "y": i + 1} for i in range(100)],
                        }
                    ],
                ),
                {
                    "type": "dashboard",
                    "title": "Dashboard",
                    "blocks": [
                        {"type": "metric", "label": "Cars", "value": 2},
                        _km_chart("Dashboard chart"),
                        _km_chart("Dashboard wrapped chart", surface="subtle"),
                    ],
                },
                {"type": "grid", "columns": 1, "blocks": [_km_chart("One track", span=2)]},
                # A span wider than the two print tracks is clamped to them.
                {
                    "type": "card_grid",
                    "blocks": [
                        _km_chart("Wide span", span=3),
                        {"type": "markdown", "content": "Next row."},
                    ],
                },
                # Nested grids would leave about 80px per chart; they print stacked.
                {
                    "type": "grid",
                    "columns": 3,
                    "blocks": [
                        {"type": "grid", "blocks": [_km_chart("Nested"), _km_chart("Nested 2")]},
                        {"type": "markdown", "content": "Second."},
                        {"type": "markdown", "content": "Third."},
                    ],
                },
                {
                    "type": "grid",
                    "blocks": [
                        {
                            "type": "chart",
                            "spec_version": "cognis.chart.v1",
                            "chart_type": "donut",
                            "title": "Long legend",
                            "description": "Long legend",
                            "series": [
                                {
                                    "label": "Share",
                                    "points": [
                                        {"x": f"Wide category WWW MMM {i:02d}", "y": i + 1}
                                        for i in range(40)
                                    ],
                                }
                            ],
                        },
                        {
                            "type": "chart",
                            "spec_version": "cognis.chart.v1",
                            "chart_type": "line",
                            "title": "Narrow range",
                            "description": "Narrow range",
                            "y_axis": {"type": "linear", "unit": "km", "label": "Odometer"},
                            "series": [
                                {
                                    "label": "km",
                                    "points": [
                                        {"x": "2025-01-01", "y": 100},
                                        {"x": "2025-06-01", "y": 104},
                                    ],
                                }
                            ],
                        },
                    ],
                },
            ],
        },
    )
    source = render_standalone_html(row, render_target="pdf")
    soup = BeautifulSoup(source, "html.parser")
    svgs = soup.select("svg.chart-svg")
    spanning = soup.find("svg", attrs={"aria-label": "Spanning"})
    assert not spanning.find_parent(attrs={"data-print-stack": True})
    more = soup.find("svg", attrs={"aria-label": "Hundred legend"}).select_one(".chart-legend-more")
    assert more is not None and more.get_text().startswith("+")
    document = HTML(string=source, url_fetcher=_blocked_url_fetcher).render(
        font_config=FontConfiguration()
    )
    boxes = [
        box
        for page in document.pages
        for box in page._page_box.descendants()
        if type(getattr(box, "replacement", None)).__name__ == "SVGImage"
    ]
    # Pages can place a grid's items out of document order; pair them by chart label.
    by_label = {svg["aria-label"]: svg for svg in svgs}
    assert len(boxes) == len(by_label) == len(svgs) == 19
    # The A4 content height between the 18mm top and 19mm bottom margins, in px.
    page_height = (297 - 18 - 19) * 96 / 25.4

    axis_width, legend_width = _glyph_width(12), _glyph_width(11)
    for box in boxes:
        svg = by_label[box.element.get("aria-label")]
        view_width, view_height = (float(value) for value in svg["viewbox"].split()[2:])
        scale = min(box.width / view_width, box.height / view_height)
        # Text is 12px (axis) and 11px (legend) in SVG units, so this keeps it >= 9px.
        assert 11 * scale >= 9, (presentation, view_width, box.width, box.height)
        # Each chart is drawn for exactly the cell it lands in, not a wider or narrower one.
        assert abs(box.width - view_width) < 1, (presentation, svg["aria-label"], box.width)
        assert box.height <= page_height, (presentation, svg["aria-label"], box.height)
        y_ticks = [
            label.get_text() for label in svg.select('text.chart-axis-label[text-anchor="end"]')
        ]
        assert len(set(y_ticks)) == len(y_ticks), y_ticks
        for label in svg.select("text.chart-axis-label"):
            x = float(label["x"])
            text_width = axis_width(label.get_text())
            if label.get("text-anchor") == "end":
                left, right = x - text_width, x
            else:
                left, right = x - text_width / 2, x + text_width / 2
            assert left >= 0, (label.get_text(), left)
            assert right <= view_width, (label.get_text(), right, view_width)
        for item in svg.select(".chart-legend-item text"):
            right = float(item["x"]) + legend_width(item.get_text())
            assert right <= view_width, (item.get_text(), right, view_width)


def test_long_progress_legend_keeps_its_overflow_count_when_bars_grow_the_chart():
    model = normalize_chart(
        {
            "type": "chart",
            "spec_version": "cognis.chart.v1",
            "chart_type": "progress",
            "series": [
                {"label": f"Goal number {i:02d}", "points": [{"x": "Done", "y": i}]}
                for i in range(40)
            ],
        }
    )
    svg = BeautifulSoup(render_chart_svg(model, width=300), "html.parser")

    shown = len(svg.select(".chart-legend-item"))
    more = svg.select_one(".chart-legend-more")
    assert more is not None
    assert more.get_text() == f"+{40 - shown} …"
