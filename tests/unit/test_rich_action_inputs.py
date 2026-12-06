"""Action input defaults, optional values and cross-field rules through HTTP admission."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from cognis.core.evaluation_runtime import EvaluationError
from cognis.core.rich_data import for_viewer
from cognis.core.rich_evaluation import evaluate_job
from cognis.models.rich_actions import ACTION_ADAPTER
from cognis.models.rich_data import DeliverableDataResponse
from cognis.tools.builtin.workflow import _GENERIC_RICH_PAYLOAD_SCHEMA
from tests.unit.test_feedback_runtime import OWNER, harness  # noqa: F401
from tests.unit.test_rich_actions_runtime import actions, publish  # noqa: F401

HEADERS = {"x-test-user": OWNER}


def test_integer_evaluation_at_action_boundary(tmp_path) -> None:
    definitions = {
        "rating": {"type": "number", "min": 0, "max": 100, "integer": True},
        "stars": {"type": "number", "min": 1, "max": 5, "default": 4, "display": "stars"},
        "bounded": {"type": "number", "min": 1, "max": 5, "default": 4},
        "decimal": {"type": "number", "min": 0, "max": 100},
        "bound": {
            "type": "number",
            "min": 0,
            "max": 100,
            "integer": True,
            "default": {"bind": "{{ data.source.value }}"},
        },
    }
    source = tmp_path / "source.json"
    source.write_text('{"value": 4.0}')
    job = {
        "payload": {"actions": {"rate": {"inputs": definitions}}, "params": {}},
        "sources": {"source": {"format": "json", "path": str(source)}},
        "directory": str(tmp_path),
        "now": "2026-11-16T06:00:00+00:00",
        "action": "rate",
        "inputs": {"rating": 4.0, "stars": 4.0, "bounded": 4.0, "decimal": 3.5},
    }
    result = evaluate_job(job)
    assert result["inputs"] == {"rating": 4, "stars": 4, "bounded": 4, "decimal": 3.5, "bound": 4}
    assert all(
        type(result["inputs"][name]) is int for name in ("rating", "stars", "bounded", "bound")
    )
    assert type(result["action_defaults"]["rate"]["bound"]) is int
    for name, value in (("rating", 3.5), ("rating", "4.5"), ("rating", "x"), ("stars", 3.5)):
        invalid = {**job, "inputs": {**job["inputs"], name: value}}
        with pytest.raises(ValueError, match="invalid_parameters"):
            evaluate_job(invalid)
    source.write_text('{"value": 4.5}')
    with pytest.raises(ValueError, match="invalid_parameters"):
        evaluate_job(job)


def test_action_run_evaluates_only_its_own_action(tmp_path) -> None:
    source = tmp_path / "source.json"
    source.write_text('{"tags": ["red", "green"], "broken": "not a list"}')
    declared = {
        "tag": {"inputs": {"tag": {"type": "enum", "options": {"bind": "{{ data.source.tags }}"}}}},
        "other": {
            "inputs": {"pick": {"type": "enum", "options": {"bind": "{{ data.source.broken }}"}}}
        },
    }
    job = {
        "payload": {"actions": declared, "params": {}},
        "sources": {"source": {"format": "json", "path": str(source)}},
        "directory": str(tmp_path),
        "now": "2026-11-16T06:00:00+00:00",
        "action": "tag",
        "inputs": {"tag": "green"},
    }
    result = evaluate_job(job)
    assert result["inputs"] == {"tag": "green"}
    assert result["action_choices"] == {"tag": {"tag": 0}}
    assert result["action_choice_sets"] == [["red", "green"]]
    # The reader's form data still covers every action, so the broken one fails there.
    with pytest.raises(RuntimeError, match="invalid enum options"):
        evaluate_job({**job, "action": None, "operation": "parameters"})


def test_many_actions_binding_one_list_send_it_once(tmp_path) -> None:
    people = [f"Person {index:04d} " + "x" * 66 for index in range(1000)]
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"people": people}))
    picker = {"type": "enum", "options": {"bind": "{{ data.source.people }}"}}
    declared = {f"edit_{index}": {"inputs": {"person": picker}} for index in range(128)}
    declared["rate"] = {"inputs": {"stars": {"type": "enum", "options": ["1", "2", "3"]}}}
    result = evaluate_job(
        {
            "payload": {"actions": declared, "params": {}},
            "sources": {"source": {"format": "json", "path": str(source)}},
            "directory": str(tmp_path),
            "now": "2026-11-16T06:00:00+00:00",
            "operation": "parameters",
        }
    )
    assert result["action_choice_sets"] == [people, ["1", "2", "3"]]
    assert result["action_choices"]["edit_127"] == {"person": 0}
    assert result["action_choices"]["rate"] == {"stars": 1}
    # 128 copies of an 80 KB list would be about 10 MB; one copy stays far below 2 MB.
    assert len(json.dumps(result)) < 200_000

    response = DeliverableDataResponse(
        deliverable_id="dlv_a",
        source_vector={},
        blocks={},
        evaluated_at="2026-11-16T06:00:00+00:00",
        evaluator_version="rich-data-2",
        params=result["params"],
        action_choices=result["action_choices"],
        action_choice_sets=result["action_choice_sets"],
    )
    assert for_viewer(response, shared_choices=True) is response
    # A viewer that cannot read shared lists would need all 10 MB, like before.
    with pytest.raises(EvaluationError, match="evaluation_output_limit"):
        for_viewer(response, shared_choices=False)
    few = response.model_copy(
        update={"action_choices": {"edit_0": {"person": 0}, "rate": {"stars": 1}}}
    )
    legacy = for_viewer(few, shared_choices=False)
    assert legacy.action_options == {
        "edit_0": {"person": people},
        "rate": {"stars": ["1", "2", "3"]},
    }
    assert legacy.action_choices == {}
    assert legacy.action_choice_sets == []


@pytest.mark.parametrize("field", ["min", "max", "default"])
def test_integer_declarations_require_whole_values(field: str) -> None:
    number = {"type": "number", "min": 0, "max": 10, "default": 4, "integer": True}
    number[field] = 6.5 if field == "max" else 3.5
    with pytest.raises(ValidationError, match="whole"):
        ACTION_ADAPTER.validate_python(
            {"rate": {"label": "Rate", "inputs": {"rating": number}, "workflow": "wf"}}
        )


@pytest.mark.asyncio
async def test_integer_action_admission(actions):  # noqa: F811
    h, _, client = actions
    document = await publish(
        h,
        body={
            "type": "report",
            "title": "Ratings",
            "actions": {
                "rate": {
                    "label": "Rate",
                    "inputs": {
                        "rating": {"type": "number", "min": 0, "max": 100, "integer": True},
                        "stars": {
                            "type": "number",
                            "min": 1,
                            "max": 5,
                            "default": 4,
                            "display": "stars",
                        },
                        "bounded": {"type": "number", "min": 1, "max": 5, "default": 4},
                        "decimal": {"type": "number", "min": 0, "max": 100},
                    },
                    "workflow": {"steps": [{"name": "record", "type": "run", "prompt": "Record."}]},
                }
            },
            "blocks": [{"type": "action", "run": "rate"}],
        },
    )
    url = f"/api/v1/deliverables/{document.deliverable_id}/actions/rate/runs"
    for index, rating in enumerate((4, 4.0)):
        response = await client.post(
            url,
            headers=HEADERS,
            json={
                "idempotency_key": f"valid-{index}",
                "inputs": {
                    "rating": rating,
                    "stars": 4.0,
                    "bounded": 4.0,
                    "decimal": 3.5,
                },
            },
        )
        assert response.status_code == 200, response.text
        values = response.json()["inputs"]
        assert values == {"rating": 4, "stars": 4, "bounded": 4, "decimal": 3.5}
        assert all(type(values[name]) is int for name in ("rating", "stars", "bounded"))
    for index, rating in enumerate((3.5, "4.5", "x")):
        response = await client.post(
            url,
            headers=HEADERS,
            json={
                "idempotency_key": f"invalid-{index}",
                "inputs": {
                    "rating": rating,
                    "decimal": 3.5,
                },
            },
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "invalid_inputs"


def test_stars_imply_integer() -> None:
    action = ACTION_ADAPTER.validate_python(
        {
            "rate": {
                "label": "Rate",
                "inputs": {
                    "stars": {
                        "type": "number",
                        "min": 1,
                        "max": 5,
                        "default": 4,
                        "display": "stars",
                    }
                },
                "workflow": "wf",
            }
        }
    )
    assert action["rate"].inputs["stars"].integer is True


def bag_action() -> dict[str, object]:
    return {
        "label": "Přidat balíček",
        "inputs": {
            "fotka_etikety": {
                "type": "file",
                "accept": ["image/*"],
                "required": False,
                "label": "Fotka etikety",
            },
            "cena_kc": {
                "type": "number",
                "min": 0,
                "max": 5000,
                "required": False,
                "label": "Cena (Kč)",
                "placeholder": "např. 320",
            },
            "gramy_doma": {
                "type": "number",
                "min": 0,
                "max": 5000,
                "default": {"bind": "{{ data.stock.grams }}"},
                "label": "Gramy doma",
                "description": "Předvyplněno podle aktuální zásoby.",
            },
            "odhad": {
                "type": "number",
                "min": 0,
                "max": 10,
                "required": False,
                "default": {"bind": "{{ data.stock.missing.deep }}"},
            },
            "nazev": {
                "type": "text",
                "max_length": 80,
                "advanced": True,
                "label": "Název",
            },
            "puvod": {
                "type": "text",
                "max_length": 80,
                "advanced": True,
                "default": {"bind": "{{ data.stock.origin }}"},
            },
        },
        "require_any": [["fotka_etikety", "nazev"]],
        "workflow": {"steps": [{"name": "record", "type": "run", "prompt": "Record the bag."}]},
    }


async def publish_bag(h):
    source = await h.source(
        b'{"grams": 340, "origin": "Ethiopia"}', "application/json", "stock.json"
    )
    return await publish(
        h,
        body={
            "type": "report",
            "title": "Káva",
            "data_sources": {"stock": {"artifact": source.source.content_ref}},
            "actions": {"add_bag": bag_action()},
            "blocks": [{"type": "action", "run": "add_bag"}],
        },
    )


def run_url(document) -> str:
    return f"/api/v1/deliverables/{document.deliverable_id}/actions/add_bag/runs"


@pytest.mark.asyncio
async def test_bound_defaults_prefill_and_fill_omitted_inputs(actions):  # noqa: F811
    h, _, client = actions
    document = await publish_bag(h)

    data = await client.get(f"/api/v1/deliverables/{document.deliverable_id}/data", headers=HEADERS)
    assert data.status_code == 200, data.text
    # The broken binding only loses its prefill; the other inputs still evaluate.
    assert data.json()["action_defaults"] == {"add_bag": {"gramy_doma": 340, "puvod": "Ethiopia"}}

    run = await client.post(
        run_url(document),
        headers=HEADERS,
        json={"idempotency_key": "manual", "inputs": {"nazev": "Yirgacheffe"}},
    )
    assert run.status_code == 200, run.text
    assert run.json()["inputs"] == {
        "fotka_etikety": [],
        "cena_kc": None,
        "gramy_doma": 340,
        "odhad": None,
        "nazev": "Yirgacheffe",
        "puvod": "Ethiopia",
    }


@pytest.mark.asyncio
async def test_bound_default_computes_with_the_evaluation_time(actions, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime

    import cognis.core.rich_data as rich_data

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 11, 17, 12, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(rich_data, "datetime", FrozenClock)
    h, _, client = actions
    source = await h.source(
        b'{"grams": 1000, "as_of": "2026-11-10T12:00:00Z", "g_day": 20}',
        "application/json",
        "stock.json",
    )
    remaining = "{{ data.stock.grams - days_between(data.stock.as_of, now()) * data.stock.g_day }}"
    document = await publish(
        h,
        body={
            "type": "report",
            "title": "Káva",
            "data_sources": {"stock": {"artifact": source.source.content_ref}},
            "actions": {
                "add_bag": {
                    "label": "Přidat balíček",
                    "inputs": {
                        "gramy_doma": {
                            "type": "number",
                            "min": 0,
                            "max": 5000,
                            "default": {"bind": remaining},
                        },
                        "zapsano": {
                            "type": "text",
                            "max_length": 40,
                            "default": {"bind": "{{ now('Europe/Prague') }}"},
                        },
                    },
                    "workflow": {"steps": [{"name": "r", "type": "run", "prompt": "Record."}]},
                }
            },
            "blocks": [
                {"type": "metric", "label": "Doma", "value": {"bind": remaining}},
                {"type": "action", "run": "add_bag"},
            ],
        },
    )

    data = await client.get(f"/api/v1/deliverables/{document.deliverable_id}/data", headers=HEADERS)
    assert data.status_code == 200, data.text
    # Seven days at 20 g/day since the 1000 g baseline, in the evaluation's own clock.
    expected = {"gramy_doma": 860.0, "zapsano": "2026-11-17T13:00:00+01:00"}
    assert data.json()["action_defaults"] == {"add_bag": expected}
    assert [block["fields"] for block in data.json()["blocks"].values()] == [{"value": 860.0}]

    run = await client.post(
        run_url(document), headers=HEADERS, json={"idempotency_key": "now", "inputs": {}}
    )
    assert run.status_code == 200, run.text
    assert run.json()["inputs"] == expected


@pytest.mark.asyncio
async def test_explicit_zero_is_kept_and_required_number_cannot_be_empty(actions):  # noqa: F811
    h, _, client = actions
    document = await publish_bag(h)

    zero = await client.post(
        run_url(document),
        headers=HEADERS,
        json={"idempotency_key": "zero", "inputs": {"nazev": "Kenya", "cena_kc": 0}},
    )
    assert zero.status_code == 200, zero.text
    assert zero.json()["inputs"]["cena_kc"] == 0

    empty = await client.post(
        run_url(document),
        headers=HEADERS,
        json={"idempotency_key": "empty", "inputs": {"nazev": "Kenya", "gramy_doma": None}},
    )
    assert empty.status_code == 422, empty.text
    assert empty.json()["detail"]["code"] == "invalid_inputs"


@pytest.mark.asyncio
async def test_require_any_rejects_submission_without_photo_or_name(actions):  # noqa: F811
    h, _, client = actions
    document = await publish_bag(h)

    response = await client.post(
        run_url(document),
        headers=HEADERS,
        json={"idempotency_key": "nothing", "inputs": {"nazev": "   ", "cena_kc": 320}},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "missing_inputs"
    assert response.json()["detail"]["message"] == "Provide at least one of: Fotka etikety, Název."


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"require_any": [["cena_kc", "missing"]]},
            "require_any input 'missing' must be a declared number, text or file input",
        ),
        ({"require_any": [["nazev"]]}, "require_any groups need 2 to 8 distinct input names"),
        (
            {"inputs": {"fotka": {"type": "file", "advanced": True}}},
            "advanced input 'fotka' must be optional or have a default",
        ),
        (
            {
                "inputs": {
                    "hodnoceni": {
                        "type": "number",
                        "min": 1,
                        "max": 5,
                        "display": "stars",
                        "default": {"bind": "{{ data.stock.rating }}"},
                    }
                }
            },
            "Stars require",
        ),
    ],
)
def test_invalid_input_declarations_are_rejected(change: dict[str, object], message: str) -> None:
    action = bag_action()
    inputs = {**action["inputs"], **change.get("inputs", {})}  # type: ignore[dict-item]
    action = {**action, **change, "inputs": inputs}
    with pytest.raises(ValidationError, match=message):
        ACTION_ADAPTER.validate_python({"add_bag": action})


def test_write_deliverable_schema_exposes_input_presentation_and_require_any() -> None:
    schema = _GENERIC_RICH_PAYLOAD_SCHEMA["properties"]["actions"]

    def find(node: object, predicate) -> list[dict]:
        found = []
        if isinstance(node, dict):
            if predicate(node):
                found.append(node)
            for value in node.values():
                found.extend(find(value, predicate))
        elif isinstance(node, list):
            for value in node:
                found.extend(find(value, predicate))
        return found

    [number] = find(
        schema,
        lambda node: node.get("properties", {}).get("type", {}).get("const") == "number",
    )
    assert {"label", "description", "advanced", "required", "placeholder"} <= set(
        number["properties"]
    )
    assert find(schema, lambda node: "require_any" in node.get("properties", {}))
