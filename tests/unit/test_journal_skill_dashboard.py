"""The dashboard journal_setup renders: valid Rich, working queries and actions, per language."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from cognis.core.workflow_rendering import WorkflowRenderer
from tests.unit.journal_skill_platform import Platform
from tests.unit.journal_skill_support import (
    OWNER_ACTOR,
    JournalStore,
    SQLFailure,
    create_journal,
    skill_text,
)

JOURNAL = "art_" + "a" * 32
LANGUAGES = ["en", "cs"]


def strings(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value


def queries(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        if isinstance(value.get("query"), str):
            yield value["query"]
        for item in value.values():
            yield from queries(item)
    elif isinstance(value, list):
        for item in value:
            yield from queries(item)


@pytest.fixture
def store(tmp_path: Path) -> JournalStore:
    journal = create_journal(tmp_path / "journal.duckdb", meta={"timezone": "Europe/Prague"})
    journal.sql(
        [
            "INSERT INTO j.items VALUES "
            f"('rem:1', 'reminder', 'Call the bank', 'riker', '{OWNER_ACTOR}', 'task', NULL, NULL, "
            "'open', 'digest', NULL, now(), NULL, NULL, NULL, now(), current_actor(), now(), "
            "current_actor(), NULL), "
            "('wait:1', 'waiting_for', 'Quote', 'riker', 'ext:Plumber', 'task', NULL, NULL, "
            "'open', 'digest', NULL, NULL, NULL, NULL, NULL, now(), current_actor(), now(), "
            "current_actor(), NULL)",
            "INSERT INTO j.events SELECT now(), id, current_actor(), 'add', NULL FROM j.items",
        ],
        actor="riker",
        commit="seed",
    )
    return journal


async def rendered(tmp_path: Path, store: JournalStore, language: str) -> dict[str, Any]:
    """The dashboard journal_setup writes for this journal (Rich-validated on write).

    Setup runs on a copy, so its own settings writes leave the test journal as seeded.
    """
    copy = tmp_path / f"setup-{language}.duckdb"
    shutil.copyfile(store.path, copy)
    platform = Platform(tmp_path, {JOURNAL: JournalStore(copy)}, actor="riker")
    result = await platform.journal_setup(journal=JOURNAL, language=language)
    return platform.deliverable(result["dashboard"])


def test_label_tables_cover_every_template_key() -> None:
    labels = json.loads(skill_text("dashboard/labels.json"))
    template = skill_text("dashboard/dashboard.rich.json")
    used = {
        part.split("}", 1)[0] for marker in ("${t:", "${q:") for part in template.split(marker)[1:]
    }

    assert sorted(labels) == sorted(LANGUAGES)
    for language, table in labels.items():
        assert set(table) == used | {"locale"}, language


@pytest.mark.parametrize("language", LANGUAGES)
async def test_rendered_dashboard_has_no_placeholders_and_every_query_runs(
    tmp_path: Path, store: JournalStore, language: str
) -> None:
    payload = await rendered(tmp_path, store, language)
    connection = duckdb.connect()
    connection.execute("SET TimeZone = 'UTC'")
    connection.execute(f"ATTACH '{store.path}' AS journal (READ_ONLY)")
    found = list(queries(payload["pages"]))

    assert not [text for text in strings(payload) if "${" in text]
    assert payload["params"]["agent"]["options"] == ["lumi", "riker"]
    for query in found:
        params = {
            name: value
            for name, value in {"search": "", "agent": ["riker"]}.items()
            if f"${name}" in query
        }
        connection.execute(query, params).fetchall()
    assert len(found) >= 10


async def test_czech_dashboard_keeps_the_deník_wording(tmp_path: Path, store: JournalStore) -> None:
    payload = await rendered(tmp_path, store, "cs")

    assert payload["title"] == "Deník"
    assert [page["title"] for page in payload["pages"]] == [
        "Pro tebe",
        "Agenti",
        "Historie",
        "Kontroly",
    ]
    assert {name: action["label"] for name, action in payload["actions"].items()} == {
        "done": "Hotovo",
        "snooze": "Odložit",
        "drop": "Zahodit",
        "remind": "Nová připomínka",
    }
    connection = duckdb.connect()
    connection.execute("SET TimeZone = 'UTC'")
    connection.execute(f"ATTACH '{store.path}' AS journal (READ_ONLY)")
    waiting = payload["pages"][0]["blocks"][3]["rows"]["query"]
    rows = connection.execute(waiting, {"search": ""}).fetchall()
    # Labels are rendered, titles stay data as written.
    assert [(row[1], row[2]) for row in rows] == [("Připomínka", "Call the bank")]


async def run_action(
    tmp_path: Path, store: JournalStore, name: str, inputs: dict[str, Any], language: str = "en"
) -> None:
    payload = await rendered(tmp_path, store, language)
    step = payload["actions"][name]["workflow"]["steps"][0]["tool_call"]
    args = WorkflowRenderer().render_native(step["args"], {"inputs": inputs})
    assert args["sources"] == {"j": JOURNAL} and step["allow_side_effects"] is True
    store.sql(args["sql"], args["params"], actor=OWNER_ACTOR, commit=f"journal: {name}")


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    return tmp_path


@pytest.mark.parametrize(("action", "state"), [("done", "done"), ("drop", "dropped")])
async def test_person_closes_any_item_from_the_dashboard(
    workdir: Path, store: JournalStore, action: str, state: str
) -> None:
    await run_action(workdir, store, action, {"id": "wait:1"}, "cs")

    assert store.query(
        "SELECT state, updated_by, closed_at IS NOT NULL AS closed FROM j.items WHERE id = 'wait:1'"
    ) == [{"state": state, "updated_by": OWNER_ACTOR, "closed": True}]
    assert store.query(
        "SELECT actor, action FROM j.events WHERE item_id = 'wait:1' ORDER BY ts DESC LIMIT 1"
    ) == [{"actor": OWNER_ACTOR, "action": "close" if action == "done" else "drop"}]


async def test_closing_a_closed_item_writes_nothing(workdir: Path, store: JournalStore) -> None:
    await run_action(workdir, store, "done", {"id": "wait:1"})
    head = store.head

    await run_action(workdir, store, "done", {"id": "wait:1"})

    assert store.head == head


async def test_snooze_moves_next_at(workdir: Path, store: JournalStore) -> None:
    await run_action(workdir, store, "snooze", {"id": "rem:1", "days": 2}, "cs")

    assert store.query(
        "SELECT next_at > now() + INTERVAL 47 HOUR AS later, updated_by FROM j.items "
        "WHERE id = 'rem:1'"
    ) == [{"later": True, "updated_by": OWNER_ACTOR}]


@pytest.mark.parametrize(
    ("language", "message"),
    [("en", "Say when to remind you"), ("cs", "Vyplň, kdy ti to mám připomenout")],
)
async def test_reminder_is_added_once_and_needs_a_time(
    workdir: Path, store: JournalStore, language: str, message: str
) -> None:
    inputs = {"title": "Buy flowers", "when": "2030-05-01T17:00:00+02:00", "note": None}

    await run_action(workdir, store, "remind", inputs, language)
    head = store.head
    await run_action(workdir, store, "remind", inputs, language)

    assert store.head == head
    assert store.query(
        "SELECT kind, agent_id, owner, created_by, urgency FROM j.items WHERE title = 'Buy flowers'"
    ) == [
        {
            "kind": "reminder",
            "agent_id": "riker",
            "owner": OWNER_ACTOR,
            "created_by": OWNER_ACTOR,
            "urgency": "immediate",
        }
    ]
    with pytest.raises(SQLFailure, match=message):
        await run_action(
            workdir, store, "remind", {"title": "Later", "when": "", "note": None}, language
        )
