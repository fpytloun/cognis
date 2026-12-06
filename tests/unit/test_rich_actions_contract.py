"""Actions are part of the real Rich authoring contract, not executable blocks."""

import pytest

from cognis.models.deliverable import RichPayloadValidationError, normalize_required_rich_payload
from cognis.models.rich_actions import action_datetime


def test_datetime_now_is_an_authoring_default_not_a_submitted_datetime():
    payload, _ = normalize_required_rich_payload(
        {
            "actions": {
                "calibrate": {
                    "label": "Calibrate stock",
                    "chat": "Record the calibration.",
                    "inputs": {"as_of": {"type": "datetime", "default": "now"}},
                }
            },
            "blocks": [{"type": "action", "run": "calibrate"}],
        }
    )
    assert payload["actions"]["calibrate"]["inputs"]["as_of"]["default"] == "now"
    assert action_datetime("2030-07-02T07:05:00+02:00") == "2030-07-02T07:05:00+02:00"
    for value in ("now", "2030-07-02T07:05:00"):
        with pytest.raises(ValueError):
            action_datetime(value)


def test_mixed_read_only_and_executable_actions_preserve_contract():
    payload = {
        "actions": {
            "update": {
                "label": "Record stock",
                "confirm": True,
                "inputs": {
                    "weight": {"type": "number", "min": 1, "max": 1000, "default": 10},
                    "at": {"type": "datetime"},
                },
                "workflow": {
                    "steps": [{"name": "update", "type": "run", "prompt": "Record the inputs."}]
                },
            }
        },
        "blocks": [
            {"type": "action", "title": "Record stock", "run": "update"},
            {"type": "action", "title": "Read instructions", "href": "https://cognis.example/docs"},
        ],
    }
    actual, _ = normalize_required_rich_payload(payload)
    assert actual["actions"]["update"]["label"] == "Record stock"
    assert actual["actions"]["update"]["inputs"]["weight"]["default"] == 10
    assert actual["actions"]["update"]["workflow"]["steps"][0]["prompt"] == "Record the inputs."
    assert actual["blocks"][0]["run"] == "update"
    assert actual["blocks"][1]["href"] == "https://cognis.example/docs"


@pytest.mark.parametrize(
    "action",
    [
        {"label": "No target"},
        {"label": "Two targets", "chat": "Refresh", "workflow": "wf_stock"},
        {"label": "Unknown setting", "chat": "Refresh", "act": True},
        {
            "label": "Bad inputs",
            "chat": "Refresh",
            "inputs": {"weight": {"type": "number", "min": 10, "max": 1, "default": 5}},
        },
        {
            "label": "Naive date",
            "chat": "Refresh",
            "inputs": {"at": {"type": "datetime", "default": "2026-11-14T12:00:00"}},
        },
    ],
)
def test_invalid_action_definitions_fail_authoring(action):
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload({"actions": {"record": action}, "blocks": []})


def test_document_declares_up_to_128_actions_all_available_to_chat():
    def payload(count):
        names = [f"action_{index}" for index in range(count)]
        return {
            "actions": {name: {"label": name, "chat": f"Run {name}"} for name in names},
            "chat": {"actions": names},
            # An actions panel shows at most 12 buttons.
            "blocks": [
                {"type": "actions", "items": [{"run": name} for name in names[start : start + 12]]}
                for start in range(0, count, 12)
            ],
        }

    actual, _ = normalize_required_rich_payload(payload(128))
    assert len(actual["actions"]) == 128
    assert actual["chat"]["actions"][-1] == "action_127"
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload(payload(129))


def test_undeclared_run_reference_fails_authoring():
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload({"blocks": [{"type": "action", "run": "missing"}]})


def test_star_presentation_survives_authoring():
    payload, _ = normalize_required_rich_payload(
        {
            "actions": {
                "rate": {
                    "label": "Rate purchase",
                    "chat": "Record the rating.",
                    "inputs": {
                        "stars": {
                            "type": "number",
                            "min": 1,
                            "max": 5,
                            "default": 3,
                            "display": "stars",
                        }
                    },
                }
            },
            "blocks": [],
        }
    )
    # Stars are whole numbers, so authoring marks the input integer.
    assert payload["actions"]["rate"]["inputs"]["stars"] == {
        "type": "number",
        "min": 1,
        "max": 5,
        "default": 3,
        "display": "stars",
        "integer": True,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"min": 0},
        {"max": 11},
        {"max": 4.5},
        {"default": 2.5},
        {"display": "slider"},
        {"type": "text", "max_length": 10},
    ],
)
def test_invalid_rating_presentation_fails_authoring(changes):
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload(
            {
                "actions": {
                    "rate": {
                        "label": "Rate purchase",
                        "chat": "Record the rating.",
                        "inputs": {
                            "stars": {
                                "type": "number",
                                "min": 1,
                                "max": 5,
                                "default": 3,
                                "display": "stars",
                                **changes,
                            }
                        },
                    }
                },
                "blocks": [],
            }
        )


@pytest.mark.parametrize("kind", ["table", "data_table"])
def test_row_action_preserves_declared_input_binding(kind):
    payload, _ = normalize_required_rich_payload(
        {
            "actions": {
                "rate": {
                    "label": "Rate purchase",
                    "chat": "Record the rating from the inputs.",
                    "inputs": {"purchase": {"type": "text", "max_length": 40}},
                }
            },
            "blocks": [
                {
                    "type": kind,
                    "row_key": "id",
                    "rows": [{"id": "bag-1"}],
                    "row_action": {"run": "rate", "input": "purchase"},
                }
            ],
        }
    )
    assert payload["blocks"][0]["row_action"] == {"run": "rate", "input": "purchase"}


@pytest.mark.parametrize(
    "changes",
    [
        {"row_key": None},
        {"row_action": {"run": "missing", "input": "purchase"}},
        {"row_action": {"run": "rate", "input": "undeclared"}},
        {"row_action": {"run": "rate", "input": "purchase", "path": "/other"}},
        {"type": "markdown", "content": "Not a table"},
    ],
)
def test_invalid_row_action_fails_authoring(changes):
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload(
            {
                "actions": {
                    "rate": {
                        "label": "Rate",
                        "chat": "Record rating.",
                        "inputs": {"purchase": {"type": "text", "max_length": 40}},
                    }
                },
                "blocks": [
                    {
                        "type": "table",
                        "row_key": "id",
                        "rows": [{"id": "bag-1"}],
                        "row_action": {"run": "rate", "input": "purchase"},
                        **changes,
                    }
                ],
            }
        )


def _purchase_payload(**block_changes):
    return {
        "actions": {
            "edit_purchase": {
                "label": "Upravit nákup",
                "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Save it."}]},
                "inputs": {
                    "kava": {"type": "text", "max_length": 80, "required": True},
                    "gramy": {"type": "number", "min": 0, "max": 5000},
                    "cena_kc": {"type": "number", "min": 0, "max": 5000, "required": False},
                    "foto": {"type": "file", "required": False},
                    "datum": {"type": "datetime"},
                    "obdobi": {
                        "type": "date_range",
                        "default": "this_month",
                        "max_span_days": 31,
                    },
                },
            }
        },
        "blocks": [
            {
                "type": "data_table",
                "row_key": "id",
                "rows": [{"id": "p1", "bag": "Kenya", "grams": 250, "source": "manual"}],
                "row_actions": [
                    {
                        "run": "edit_purchase",
                        "label": "Upravit",
                        "icon": "pencil",
                        "inputs": {"kava": "bag", "gramy": "grams", "cena_kc": "price"},
                        "when": {"column": "source", "equals": "manual"},
                    }
                ],
                **block_changes,
            }
        ],
    }


def test_row_actions_map_columns_and_coexist_with_row_action():
    payload, _ = normalize_required_rich_payload(
        _purchase_payload(row_action={"run": "edit_purchase", "input": "kava"})
    )
    block = payload["blocks"][0]
    assert block["row_action"] == {"run": "edit_purchase", "input": "kava"}
    assert block["row_actions"] == [
        {
            "run": "edit_purchase",
            "label": "Upravit",
            "icon": "pencil",
            "inputs": {"kava": "bag", "gramy": "grams", "cena_kc": "price"},
            "when": {"column": "source", "equals": "manual"},
        }
    ]
    payload, _ = normalize_required_rich_payload(
        _purchase_payload(
            row_actions=[
                {"run": "edit_purchase", "when": {"column": "source", "in": ["manual", 2]}}
            ]
        )
    )
    assert payload["blocks"][0]["row_actions"] == [
        {"run": "edit_purchase", "inputs": {}, "when": {"column": "source", "in": ["manual", 2]}}
    ]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"row_key": None}, "row_key"),
        (
            {"type": "markdown", "content": "Purchases"},
            "row_actions is only supported on table and data_table",
        ),
        ({"row_actions": []}, "at least 1 item"),
        ({"row_actions": [{"run": "missing"}]}, "'missing' must name a declared action"),
        *(
            (
                {"row_actions": [{"run": "edit_purchase", "inputs": {name: "bag"}}]},
                f"input {name!r} must be a declared number, text, boolean, enum or image_crop input",
            )
            for name in ("nope", "foto", "datum", "obdobi")
        ),
        (
            {"row_actions": [{"run": "edit_purchase", "when": {"column": "source"}}]},
            "exactly one of equals or in",
        ),
        (
            {
                "row_actions": [
                    {"run": "edit_purchase", "when": {"column": "s", "equals": 1, "in": [1]}}
                ]
            },
            "exactly one of equals or in",
        ),
        (
            {"row_actions": [{"run": "edit_purchase", "when": {"column": "s", "equals": None}}]},
            "equals must be a string, number or boolean",
        ),
        ({"row_actions": [{"run": "edit_purchase", "icon": "rocket"}]}, "icon"),
        ({"row_actions": [{"run": "edit_purchase", "path": "/x"}]}, "path"),
    ],
)
def test_invalid_row_actions_fail_authoring(changes, message):
    with pytest.raises(RichPayloadValidationError) as exc:
        normalize_required_rich_payload(_purchase_payload(**changes))
    assert message in str(exc.value)
