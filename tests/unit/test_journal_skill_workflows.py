"""The journal workflow templates validate and render as the engine renders them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cognis.core.management import validate_workflow_definition
from cognis.core.workflow_rendering import WorkflowRenderer
from tests.unit.journal_skill_support import (
    CONVERSATION,
    OWNER_ACTOR,
    JournalStore,
    create_journal,
    skill_text,
)

JOURNAL = "art_" + "d" * 32
TEMPLATES = ["journal-handler", "journal-collect", "journal-export", "journal-review"]


def template(name: str) -> dict[str, Any]:
    definition = json.loads(skill_text(f"workflows/{name}.json"))
    if name == "journal-collect":
        # journal_setup stores the packaged program as the step's code.
        definition["steps"][0]["program"]["code"] = skill_text("programs/collect.py")
    if name == "journal-export":
        definition["steps"][0]["program"]["code"] = skill_text("tools/journal_export.cognis.py")
    return definition


def step(definition: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in definition["steps"] if item["name"] == name)


@pytest.mark.parametrize("name", TEMPLATES)
def test_templates_are_valid_workflows(name: str) -> None:
    definition = template(name)

    normalized = validate_workflow_definition(definition)

    assert normalized["workflow_id"] == name
    for item in definition["steps"]:
        if item["type"] in {"tool_call", "program"}:
            assert item[item["type"]]["allow_side_effects"] is True, item["name"]


@pytest.mark.parametrize("state", ["open", "delivered"])
def test_handler_due_query_renders_and_runs(tmp_path: Path, state: str) -> None:
    # A delivered item with a follow-up time is due again at that time.
    store = create_journal(tmp_path / "journal.duckdb")
    store.sql(
        [
            "INSERT INTO j.items VALUES ('rem:1', 'reminder', 'Call the bank', 'lumi', "
            f"'{OWNER_ACTOR}', 'chat', '{CONVERSATION}', NULL, '{state}', 'digest', NULL, "
            "now() - INTERVAL 1 HOUR, NULL, NULL, NULL, now(), current_actor(), now(), "
            "current_actor(), NULL)",
            "INSERT INTO j.events VALUES (now(), 'rem:1', current_actor(), 'add', NULL)",
        ],
        actor="lumi",
        commit="add",
    )
    context = {
        "vars": {"journal": JOURNAL, "active_days": [1, 2, 3, 4, 5, 6, 7]},
        "task": {"agent_id": "lumi"},
    }
    tool_call = step(template("journal-handler"), "due")["tool_call"]

    args = WorkflowRenderer().render_native(tool_call["args"], context)

    assert args["sources"] == {"j": JOURNAL}
    assert args["params"] == {"agent": "lumi", "active_days": [1, 2, 3, 4, 5, 6, 7]}
    row = due(store, args)
    hour = store.query("SELECT hour(timezone('Europe/Prague', now())) AS h")[0]["h"]
    quiet = hour >= 22 or hour < 7
    assert row["due"] == (0 if quiet else 1)
    assert row["next_wake_at"] != ""
    other = due(store, {**args, "params": {**args["params"], "agent": "laforge"}})
    assert other == {"due": 0, "decisions_only": True, "next_wake_at": "", "triage_rules": ""}


def due(store: JournalStore, args: dict[str, Any]) -> dict[str, Any]:
    return store.sql(args["sql"], args["params"], actor="lumi")["rows"][0]


def test_handler_condition_routes_on_due_count() -> None:
    condition = step(template("journal-handler"), "has_due")["condition"]
    renderer = WorkflowRenderer()

    assert renderer.render_expression(condition["if"], {"steps": {"due": {"outputs": {"due": 2}}}})
    assert not renderer.render_expression(
        condition["if"], {"steps": {"due": {"outputs": {"due": 0}}}}
    )


def test_handler_prompt_names_the_handler_and_journal() -> None:
    prompt = step(template("journal-handler"), "act")["prompt"]

    text = WorkflowRenderer().render_text(
        prompt,
        {
            "vars": {"journal": JOURNAL},
            "task": {"agent_id": "lumi"},
            "steps": {"due": {"outputs": {"due": 1, "decisions_only": False, "triage_rules": ""}}},
        },
    )

    assert f"`{JOURNAL}`" in text and "agent_id = 'lumi'" in text
    assert "triage rules" not in text
    assert (
        "For an item with `source = 'chat'`, before acting read the end of its source "
        "conversation with `read_conversation_messages` (`conversation_id` = `source_ref`"
    ) in text
    assert "only when `source_ref` starts with `conv_`" in text
    assert "read every reference in `data.context`" in text
    assert "delivers to `data.deliver_to` when it is set" in text


def test_triage_items_are_due_and_the_users_triage_rules_reach_the_handler(
    tmp_path: Path,
) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    rules = 'Write titles in "plain" Czech.\nAdd settled appointments to Bob\'s calendar.'
    store.sql(
        [
            "INSERT INTO j.items VALUES ('chat:!bob:20261207T100000', 'triage', 'Chat: Bob', "
            "'lumi', 'agent:lumi', 'check:matrix-chats', '!bob:example.org', "
            "'2026-12-07T10:00:00Z', 'open', 'silent', NULL, now(), NULL, NULL, NULL, now(), "
            "current_actor(), now(), current_actor(), NULL)",
            "INSERT INTO j.events VALUES (now(), 'chat:!bob:20261207T100000', current_actor(), "
            "'add', NULL)",
        ],
        actor="lumi",
        commit="add",
    )
    store.sql(
        "INSERT INTO j.meta VALUES ('triage_rules', $rules)",
        {"rules": rules},
        actor=OWNER_ACTOR,
        commit="rules",
    )
    handler = template("journal-handler")
    context = {
        "vars": {"journal": JOURNAL, "active_days": [1, 2, 3, 4, 5, 6, 7]},
        "task": {"agent_id": "lumi"},
    }
    args = WorkflowRenderer().render_native(step(handler, "due")["tool_call"]["args"], context)

    value = store.sql(args["sql"], args["params"], actor="lumi")

    hour = store.query("SELECT hour(timezone('Europe/Prague', now())) AS h")[0]["h"]
    outputs = WorkflowRenderer().render_native(
        step(handler, "due")["tool_call"]["outputs"], {"result": {"value": value}}
    )
    assert outputs["due"] == (0 if hour >= 22 or hour < 7 else 1)
    assert outputs["triage_rules"] == rules
    text = WorkflowRenderer().render_text(
        step(handler, "act")["prompt"], {**context, "steps": {"due": {"outputs": outputs}}}
    )
    assert text.endswith(rules)


def test_collect_and_export_inputs_render_from_vars() -> None:
    renderer = WorkflowRenderer()
    context = {"vars": {"journal": JOURNAL, "export": "art_" + "e" * 32}}

    inputs = renderer.render_native(
        step(template("journal-collect"), "collect")["program"]["inputs"], context
    )
    export = renderer.render_native(
        step(template("journal-export"), "export")["program"]["inputs"], context
    )

    assert inputs == {"journal": JOURNAL}
    assert export == {"journal": JOURNAL, "target": "art_" + "e" * 32}
