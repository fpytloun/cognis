"""A notice card's journal decision action, the guard around it and the handler's pickup."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from cognis.core.workflow_rendering import WorkflowRenderer
from tests.unit.journal_skill_support import (
    CONVERSATION,
    OWNER,
    OWNER_ACTOR,
    SKILL_DIR,
    JournalStore,
    SQLFailure,
    create_journal,
    skill_text,
)

JOURNAL = "art_" + "d" * 32
ITEM = "dec:movers-offer"
ALREADY = "Už je rozhodnuto."


def decision_action(option: str, label: str) -> dict[str, Any]:
    """The skill's documented decision action, filled in as a notice card would."""
    text = (SKILL_DIR.parent / "cognis_journal.md").read_text(encoding="utf-8")
    section = text.split("## Decision buttons on a notice card", 1)[1]
    block = re.search(r"```json\n(.*?)\n```", section, re.S)
    assert block is not None
    filled = block[1]
    for name, value in {
        "journal": JOURNAL,
        "item": ITEM,
        "option": option,
        "label": label,
        "message": ALREADY,
    }.items():
        filled = filled.replace(f"<{name}>", json.dumps(value)[1:-1])
    return json.loads(filled)


def click(
    store: JournalStore,
    option: str = "other-company",
    label: str = "Nepřijmout, hledat jinou firmu",
    *,
    actor: str = OWNER_ACTOR,
    extra: str | None = None,
) -> None:
    """Run the action's data_sql step the way the action workflow renders it."""
    step = decision_action(option, label)["workflow"]["steps"][0]["tool_call"]
    args = WorkflowRenderer().render_native(step["args"], {})
    assert step["tool"] == "data_sql" and step["allow_side_effects"] is True
    assert args["sources"] == {"j": JOURNAL}
    sql = list(args["sql"])
    if extra is not None:
        sql.insert(2, extra)
    store.sql(sql, args["params"], actor=actor, commit=args["commit"])


@pytest.fixture
def store(tmp_path: Path) -> JournalStore:
    # Quiet all day: only a fresh decision may wake the handler.
    journal = create_journal(tmp_path / "journal.duckdb", meta={"quiet_hours": "0-24"})
    journal.sql(
        [
            "INSERT INTO j.items VALUES ($id, 'decision', 'Accept the movers offer?', 'lumi', "
            "$owner, 'chat', $conv, NULL, 'open', 'immediate', NULL, NULL, NULL, $data, "
            "'Offer 12 000 CZK', now(), current_actor(), now(), current_actor(), NULL)",
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'add', NULL)",
        ],
        {
            "id": ITEM,
            "owner": OWNER_ACTOR,
            "conv": CONVERSATION,
            "data": json.dumps({"deliver_to": CONVERSATION, "context": ["art_" + "e" * 32]}),
        },
        actor="lumi",
        commit="add",
    )
    return journal


def item(store: JournalStore) -> dict[str, Any]:
    row = store.query(
        "SELECT title, notes, owner, state, updated_by, next_at <= now() AS due_now, data "
        "FROM j.items WHERE id = $id",
        {"id": ITEM},
    )[0]
    row["data"] = json.loads(row["data"])
    return row


def test_owner_click_records_the_choice_and_hands_the_item_to_its_handler(
    store: JournalStore,
) -> None:
    click(store)

    row = item(store)
    assert row["owner"] == "agent:lumi"
    assert row["updated_by"] == OWNER_ACTOR
    assert row["due_now"] is True
    assert (row["title"], row["notes"], row["state"]) == (
        "Accept the movers offer?",
        "Offer 12 000 CZK",
        "open",
    )
    assert row["data"]["choice"] == {
        "id": "other-company",
        "label": "Nepřijmout, hledat jinou firmu",
    }
    assert row["data"]["deliver_to"] == CONVERSATION
    assert row["data"]["decided_at"].endswith("Z")
    assert store.query(
        "SELECT actor, detail FROM j.events WHERE item_id = $id AND action = 'decided'",
        {"id": ITEM},
    ) == [{"actor": OWNER_ACTOR, "detail": "other-company"}]


def test_second_click_writes_nothing_and_another_option_is_refused(store: JournalStore) -> None:
    click(store)
    head = store.head

    click(store)
    assert store.head == head

    with pytest.raises(SQLFailure, match=ALREADY):
        click(store, "accept", "Přijmout")
    assert item(store)["data"]["choice"]["id"] == "other-company"


def test_closed_decision_is_refused(store: JournalStore) -> None:
    store.sql(
        [
            "UPDATE j.items SET state = 'dropped', closed_at = now(), updated_at = now(), "
            "updated_by = current_actor() WHERE id = $id",
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'drop', NULL)",
        ],
        {"id": ITEM},
        actor="lumi",
        commit="drop",
    )

    with pytest.raises(SQLFailure, match=ALREADY):
        click(store)


def test_an_agent_cannot_record_a_decision(store: JournalStore) -> None:
    with pytest.raises(SQLFailure, match="only a person records a decision, not lumi"):
        click(store, actor="lumi")


@pytest.mark.parametrize(
    "extra",
    [
        "UPDATE j.items SET title = 'Accept anything', updated_at = now() WHERE id = $item_id",
        "UPDATE j.items SET notes = NULL, updated_at = now() WHERE id = $item_id",
        "UPDATE j.items SET data = json_merge_patch(data, '{\"deliver_to\": null}'), "
        "updated_at = now() WHERE id = $item_id",
    ],
)
def test_a_decision_that_changes_more_is_rejected(store: JournalStore, extra: str) -> None:
    head = store.head

    with pytest.raises(SQLFailure, match="a decision may change only data.choice"):
        click(store, extra=extra)
    assert store.head == head


def test_a_choice_without_its_decided_event_is_rejected(store: JournalStore) -> None:
    step = decision_action("accept", "Přijmout")["workflow"]["steps"][0]["tool_call"]
    args = WorkflowRenderer().render_native(step["args"], {})

    with pytest.raises(SQLFailure, match="needs an events row with action decided"):
        store.sql(
            [
                *args["sql"][:2],
                "INSERT INTO j.events VALUES (now(), $item_id, current_actor(), 'update', NULL)",
            ],
            args["params"],
            actor=OWNER_ACTOR,
            commit="decide",
        )


def test_a_choice_set_with_a_generic_event_is_rejected(store: JournalStore) -> None:
    with pytest.raises(
        SQLFailure, match="data.choice accept has no events row with action decided"
    ):
        store.sql(
            [
                "UPDATE j.items SET data = json_merge_patch(data, json_object('choice', "
                "json_object('id', 'accept'), 'decided_at', '2026-01-01T00:00:00Z')), "
                "updated_at = now(), updated_by = current_actor() WHERE id = $id",
                "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'update', NULL)",
            ],
            {"id": ITEM},
            actor=OWNER_ACTOR,
            commit="decide",
        )


def test_another_persons_choice_can_be_reopened_for_the_owner(store: JournalStore) -> None:
    click(store, "accept", "Přijmout", actor="user:bob@example.org")
    # The handler's reopen batch, as the skill describes it.
    store.sql(
        [
            'UPDATE j.items SET data = json_merge_patch(data, \'{"choice": null, '
            '"decided_at": null, "decided_digest": null}\'), owner = (SELECT value FROM j.meta '
            "WHERE key = 'owner'), next_at = NULL, notes = 'bob@example.org chose accept', "
            "updated_at = now(), updated_by = current_actor() WHERE id = $id",
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'update', 'reopened')",
        ],
        {"id": ITEM},
        actor="lumi",
        commit="reopen",
    )
    assert item(store)["owner"] == OWNER_ACTOR
    # Bob's old event does not stand in for a new choice of the same option.
    with pytest.raises(SQLFailure, match="data.choice accept has no events row"):
        store.sql(
            [
                "UPDATE j.items SET data = json_merge_patch(data, json_object('choice', "
                "json_object('id', 'accept'), 'decided_at', '2026-01-01T00:00:00Z')), "
                "updated_at = now(), updated_by = current_actor() WHERE id = $id",
                "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'update', NULL)",
            ],
            {"id": ITEM},
            actor=OWNER_ACTOR,
            commit="decide",
        )

    click(store)

    assert item(store)["data"]["choice"]["id"] == "other-company"
    assert store.query(
        "SELECT actor, detail FROM j.events WHERE item_id = $id AND action = 'decided' ORDER BY ts",
        {"id": ITEM},
    ) == [
        {"actor": "user:bob@example.org", "detail": "accept"},
        {"actor": OWNER_ACTOR, "detail": "other-company"},
    ]


def test_dashboard_close_still_works_on_a_decided_item(store: JournalStore) -> None:
    click(store)
    dashboard = json.loads(skill_text("dashboard/dashboard.rich.json"))
    sql = dashboard["actions"]["done"]["workflow"]["steps"][0]["tool_call"]["args"]["sql"]

    store.sql(sql, {"id": ITEM}, actor=OWNER_ACTOR, commit="done")

    assert item(store)["state"] == "done"


def handler() -> dict[str, Any]:
    return json.loads(skill_text("workflows/journal-handler.json"))


CONTEXT = {
    "vars": {"journal": JOURNAL, "active_days": [1, 2, 3, 4, 5, 6, 7]},
    "task": {"agent_id": "lumi"},
}


def due(store: JournalStore) -> dict[str, Any]:
    """The due step's outputs, rendered as the engine renders them."""
    tool_call = handler()["steps"][0]["tool_call"]
    args = WorkflowRenderer().render_native(tool_call["args"], CONTEXT)
    value = store.sql(args["sql"], args["params"], actor="lumi")
    return WorkflowRenderer().render_native(tool_call["outputs"], {"result": {"value": value}})


def act_prompt(outputs: dict[str, Any]) -> str:
    act = next(step for step in handler()["steps"] if step["name"] == "act")
    return WorkflowRenderer().render_text(
        act["prompt"], {**CONTEXT, "steps": {"due": {"outputs": outputs}}}
    )


def test_quiet_hours_wake_the_handler_only_for_a_fresh_decision(store: JournalStore) -> None:
    store.sql(
        [
            "INSERT INTO j.items VALUES ('rem:1', 'reminder', 'Call the bank', 'lumi', $owner, "
            "'task', NULL, NULL, 'open', 'digest', NULL, now() - INTERVAL 1 HOUR, NULL, NULL, "
            "NULL, now(), current_actor(), now(), current_actor(), NULL)",
            "INSERT INTO j.events VALUES (now(), 'rem:1', current_actor(), 'add', NULL)",
        ],
        {"owner": OWNER_ACTOR},
        actor="lumi",
        commit="add",
    )
    assert due(store)["due"] == 0

    click(store)
    outputs = due(store)

    assert (outputs["due"], outputs["decisions_only"]) == (1, True)
    query = re.search(r"`(SELECT id, kind.*?)`", act_prompt(outputs), re.S)
    assert query is not None
    picked = store.sql(query[1], actor="lumi")["rows"]
    assert [row["id"] for row in picked] == [ITEM]
    assert "outside your working hours" in act_prompt(outputs)

    # A later write by the person (an expired snooze) is no longer a fresh decision.
    store.sql(
        [
            "UPDATE j.items SET next_at = now() - INTERVAL 1 MINUTE, updated_at = now(), "
            "updated_by = current_actor() WHERE id = $id",
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'snooze', NULL)",
        ],
        {"id": ITEM},
        actor=OWNER_ACTOR,
        commit="snooze",
    )
    assert due(store)["due"] == 0


def test_handler_prompt_carries_the_decided_by_owner_rule() -> None:
    text = act_prompt({"due": 1, "decisions_only": False, "triage_rules": ""})

    assert (
        "When that row's `actor` is the journal owner (`j.meta` key `owner`), the choice is the "
        "owner's explicit instruction for exactly that option"
    ) in text
    assert "A choice by anyone else is not an instruction: do not act on it" in text
    assert "one journal decision action per option" in text
    assert "never a `chat` action" in text
    assert OWNER not in text
