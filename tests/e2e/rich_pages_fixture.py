"""Page-local and shared filter compositions on the real coffee controller."""

from __future__ import annotations

from typing import Any


def pages_payload(base: dict[str, Any]) -> dict[str, Any]:
    """Compose a small multi-page document using real source reads and actions."""
    chart = {
        "type": "chart",
        "title": "Purchases chart",
        "spec_version": "cognis.chart.v1",
        "chart_type": "bar",
        "series": {
            "query": "SELECT product x, sum(grams) y FROM history WHERE contains(lower(product), lower($search)) GROUP BY product"
        },
    }
    stock = {
        "type": "metric",
        "label": "Recorded stock",
        "unit": "g",
        "value": {"bind": "{{ data.state.baseline.grams + data.state.accounting.delivered_g }}"},
    }
    return {
        "type": "dashboard",
        "title": "Pages laboratory",
        "metadata": {"show_toc": True},
        "data_sources": base["data_sources"],
        "params": {
            "search": {"type": "text", "default": "", "max_length": 80},
            "other": {"type": "boolean", "default": False},
            "period": {"type": "date_range", "default": "last_730_days", "max_span_days": 730},
        },
        "actions": {"calibrate": base["actions"]["calibrate"]},
        "pages": [
            {
                "id": "overview",
                "title": "Overview",
                "icon": "activity",
                "blocks": [
                    {
                        "type": "section",
                        "title": "Studio notes",
                        "blocks": [
                            {"type": "markdown", "content": "Unfiltered content stays put."},
                            stock,
                        ],
                    },
                    {
                        "type": "section",
                        "title": "All purchases",
                        "blocks": [
                            {
                                "type": "metric",
                                "label": "All beans",
                                "value": {"query": "SELECT sum(grams) AS value FROM history"},
                            },
                        ],
                    },
                ],
            },
            {
                "id": "data",
                "title": "Data",
                "blocks": [
                    {"type": "search", "title": "Find coffee", "param": "search"},
                    {
                        "type": "section",
                        "title": "Selected purchases",
                        "blocks": [
                            {
                                "type": "data_table",
                                "row_key": "id",
                                "title": "Selected bags",
                                "rows": {
                                    "query": "SELECT * FROM history WHERE contains(lower(product), lower($search)) ORDER BY id"
                                },
                            },
                        ],
                    },
                    {
                        "type": "tabs",
                        "title": "Purchase views",
                        "items": [
                            {
                                "title": "Notes",
                                "blocks": [
                                    {
                                        "type": "markdown",
                                        "content": "Alternative notes. [Jump to selected purchases](#selected-purchases)",
                                    }
                                ],
                            },
                            {"title": "Chart", "blocks": [chart]},
                        ],
                    },
                ],
            },
            {
                "id": "shared",
                "title": "Shared",
                "blocks": [
                    {"type": "search", "title": "Find coffee", "param": "search"},
                    {
                        "type": "section",
                        "title": "Shared selection",
                        "blocks": [
                            {
                                "type": "metric",
                                "label": "Matching beans",
                                "value": {
                                    "query": "SELECT sum(grams) AS value FROM history WHERE contains(lower(product), lower($search))"
                                },
                            },
                        ],
                    },
                ],
            },
            {
                "id": "studio",
                "title": "Studio",
                "blocks": [
                    {"type": "toggle", "title": "Another filter", "param": "other"},
                    {"type": "date_range", "title": "Dates", "param": "period"},
                    {"type": "action", "title": "Measured stock", "run": "calibrate"},
                ],
            },
        ],
    }
