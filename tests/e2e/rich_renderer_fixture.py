"""Small fixture for shared Rich renderer acceptance."""

from __future__ import annotations

from typing import Any


def renderer_payload(state_ref: str, image_ref: str, actions: dict[str, Any]) -> dict[str, Any]:
    """Exercise layout, controls, disclosure and authorized table media."""
    return {
        "type": "dashboard",
        "title": "Rich renderer acceptance",
        "metadata": {"presentation": "dashboard"},
        "data_sources": {"state": {"artifact": state_ref}},
        "params": {
            "dates": {"type": "date_range", "default": "last_30_days", "max_span_days": 90},
            "origin": {
                "type": "enum",
                "multiple": True,
                "options": ["Brazil", "Kenya"],
                "default": [],
            },
            "process": {"type": "enum", "options": ["All", "Washed", "Natural"], "default": "All"},
            "rated": {"type": "boolean", "default": False},
            "search": {"type": "text", "max_length": 100, "default": ""},
        },
        "actions": {
            "check": actions["check"],
            "next": {
                "label": "Draft a reorder",
                "workflow": {
                    "steps": [
                        {"name": "draft", "type": "condition", "condition": {"if": "{{ true }}"}}
                    ]
                },
            },
        },
        "blocks": [
            {
                "type": "hero",
                "title": "A compact living dashboard",
                "content": "Shared renderer acceptance",
            },
            {
                "type": "columns",
                "columns": 2,
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Estimated stock",
                        "value": 568,
                        "delta": -272,
                        "tone": "success",
                    },
                    {
                        "type": "metric",
                        "label": "Coffee spend",
                        "value": 2043.13,
                        "delta": 28.89,
                        "tone": "warning",
                    },
                ],
            },
            {
                "type": "grid",
                "columns": 2,
                "blocks": [
                    {"type": "date_range", "title": "Dates", "param": "dates"},
                    {"type": "select", "title": "Origins", "param": "origin"},
                    {"type": "segmented", "title": "Process", "param": "process"},
                    {"type": "toggle", "title": "Rated only", "param": "rated"},
                    {"type": "search", "title": "Find a roaster", "param": "search"},
                ],
            },
            {
                "type": "columns",
                "columns": 2,
                "blocks": [
                    {
                        "type": "action",
                        "title": "Measured stock",
                        "content": "Weigh the beans, then set a new baseline.",
                        "run": "check",
                    },
                    {
                        "type": "action",
                        "title": "The next bag",
                        "content": "Create an order draft.",
                        "run": "next",
                    },
                ],
            },
            {
                "type": "data_table",
                "row_key": "coffee",
                "title": "Label photos",
                "columns": [
                    {"key": "coffee", "label": "Coffee"},
                    {
                        "key": "photo_artifact",
                        "label": "Label photo",
                        "format": "image",
                        "images": [{"ref": image_ref, "alt": "House blend label"}],
                    },
                ],
                "rows": [
                    {"coffee": "House blend", "photo_artifact": image_ref},
                    {"coffee": "No photo yet", "photo_artifact": None},
                ],
            },
            {
                "type": "table",
                "title": "Stock baseline",
                "columns": ["Measure", "Value"],
                "rows": [["Grams", 568]],
            },
            {
                "type": "accordion",
                "items": [
                    {
                        "title": "Sources · live after every write",
                        "content": "Synthetic source ledger.",
                        "blocks": [
                            {
                                "type": "accordion",
                                "items": [
                                    {"title": "Source details", "content": "Nested source notes."}
                                ],
                            }
                        ],
                    },
                    {
                        "title": "Coming next · Add a bag",
                        "content": "Add a label photo to your next bag.",
                    },
                ],
            },
        ],
    }
