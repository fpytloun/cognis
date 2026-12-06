"""Recipe fixtures: tool output (JSON or text) in, expected journal items out."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.unit.journal_skill_support import (
    JournalStore,
    SQLFailure,
    create_journal,
    data_sql_tool,
    run_program,
    skill_text,
    tool_value,
)

JOURNAL = "art_" + "b" * 32
RECIPES = json.loads(skill_text("recipes.json"))["recipes"]
NOW = datetime.now(UTC).replace(microsecond=0)


def iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat().replace("+00:00", "Z")


def recipe(recipe_id: str) -> dict[str, Any]:
    return next(item for item in RECIPES if item["id"] == recipe_id)


def instantiate(
    store: JournalStore, recipe_id: str, params: dict[str, Any] | None
) -> dict[str, Any]:
    return store.query(
        skill_text("checks/instantiate.sql"),
        {
            "recipe": json.dumps(recipe(recipe_id)),
            "params": None if params is None else json.dumps(params),
            "check_id": recipe_id,
        },
    )[0]


def install(
    tmp_path: Path,
    recipe_id: str,
    params: dict[str, Any] | None,
    *,
    setup: list[str] = (),  # type: ignore[assignment]
) -> JournalStore:
    """A journal with one check instantiated from the recipe, as journal_add_check stores it."""
    store = create_journal(tmp_path / "journal.duckdb", allowed_tools=["source_tool"])
    if setup:
        store.sql(list(setup), actor="riker", commit="setup")
    row = instantiate(store, recipe_id, params)
    store.sql(
        "INSERT INTO j.checks VALUES ($id, NULL, $id, 1, CAST($params AS JSON), 'source_tool', "
        "CAST($args AS JSON), $transform, $snapshot, 30, true, 'riker', NULL, false, NULL, NULL, "
        "NULL, 0)",
        {
            "id": recipe_id,
            "params": row["params"],
            "args": row["args"],
            "transform": row["transform_sql"],
            "snapshot": recipe(recipe_id)["snapshot"],
        },
        actor="riker",
        commit="check",
    )
    return store


async def collect(store: JournalStore, payload: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One collect run whose check tool answers payload (text for a str, else JSON)."""
    calls: list[dict[str, Any]] = []

    async def source_tool(**arguments: Any) -> Any:
        calls.append(arguments)
        if isinstance(payload, str):
            return tool_value(None, text=payload)
        return tool_value(payload)

    run = await run_program(
        "programs/collect.py",
        {"journal": JOURNAL},
        {"data_sql": data_sql_tool({JOURNAL: store}, actor="riker"), "source_tool": source_tool},
    )
    return run.emitted, calls


async def run_recipe(
    tmp_path: Path,
    recipe_id: str,
    params: dict[str, Any] | None,
    payload: Any,
    *,
    setup: list[str] = (),  # type: ignore[assignment]
) -> tuple[JournalStore, list[dict[str, Any]]]:
    store = install(tmp_path, recipe_id, params, setup=setup)
    emitted, calls = await collect(store, payload)
    assert emitted["check_errors"] == []
    return store, calls


def test_every_recipe_has_a_transform() -> None:
    assert {item["id"] for item in RECIPES} == {
        "crew-health",
        "calendar",
        "gmail-replies",
        "gmail-search",
        "gmail-triage",
        "todoist-activity",
        "matrix-chats",
    }
    for item in RECIPES:
        assert item["transform_sql"], item["id"]
        assert "status" not in item, item["id"]


@pytest.mark.parametrize(
    ("recipe_id", "params", "problem"),
    [
        ("gmail-search", {}, "parameter query is required"),
        ("matrix-chats", {"limit": "9"}, "limit must be integer"),
        ("matrix-chats", {"mention": "Alice"}, "unknown parameter mention"),
    ],
)
def test_recipe_parameters_are_validated(
    tmp_path: Path, recipe_id: str, params: dict[str, Any], problem: str
) -> None:
    store = create_journal(tmp_path / "journal.duckdb")

    with pytest.raises(SQLFailure, match=problem):
        instantiate(store, recipe_id, params)


async def test_crew_health_reports_each_problem_once(tmp_path: Path) -> None:
    def schedule(schedule_id: str, **fields: Any) -> dict[str, Any]:
        return {
            "schedule_id": schedule_id,
            "name": schedule_id.title(),
            "agent_id": "lumi",
            "enabled": True,
            "disabled_reason": None,
            "consecutive_errors": 0,
            "consecutive_check_errors": 0,
            "next_fire_at": iso(timedelta(hours=1)),
            "last_fired_at": iso(-timedelta(hours=1)),
            "last_checked_at": iso(-timedelta(hours=1)),
            **fields,
        }

    payload = [
        schedule("healthy"),
        schedule("failing", consecutive_errors=2),
        schedule("precheck", consecutive_check_errors=3),
        schedule("stuck", next_fire_at=iso(-timedelta(hours=3))),
        schedule("disabled", enabled=False, disabled_reason="auto_precheck_failures:5"),
        schedule(
            "old-disabled",
            enabled=False,
            disabled_reason="auto_errors:3",
            last_fired_at=iso(-timedelta(days=30)),
            last_checked_at=iso(-timedelta(days=30)),
        ),
        schedule("paused", enabled=False, disabled_reason="user"),
    ]

    store, calls = await run_recipe(tmp_path, "crew-health", None, payload)

    assert calls == [{"action": "list"}]
    rows = store.query("SELECT source_ref, title, urgency, state FROM j.items ORDER BY source_ref")
    assert rows == [
        {
            "source_ref": "disabled:auto_disabled",
            "title": "Schedule disabled after failures: Disabled",
            "urgency": "digest",
            "state": "open",
        },
        {
            "source_ref": "failing:failing",
            "title": "Schedule keeps failing: Failing",
            "urgency": "digest",
            "state": "open",
        },
        {
            "source_ref": "precheck:precheck_failing",
            "title": "Schedule precheck keeps failing: Precheck",
            "urgency": "digest",
            "state": "open",
        },
        {
            "source_ref": "stuck:stuck",
            "title": "Schedule stopped firing: Stuck",
            "urgency": "digest",
            "state": "open",
        },
    ]


def handle(store: JournalStore, item_id: str, handled_until: str, state: str = "done") -> None:
    """What the handler does with a triage item: record what it read, then close or wait."""
    closed = state in ("done", "dropped")
    store.sql(
        [
            "UPDATE j.items SET state = $state, "
            "data = json_merge_patch(data, json_object('handled_until', $until)), "
            "next_at = CASE WHEN $closed THEN NULL ELSE now() + INTERVAL 1 DAY END, "
            "closed_at = CASE WHEN $closed THEN now() END, "
            "updated_at = now(), updated_by = current_actor() WHERE id = $id",
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'triage', NULL)",
        ],
        {"id": item_id, "until": handled_until, "state": state, "closed": closed},
        actor="riker",
        commit="triage",
    )


def triage_items(store: JournalStore) -> list[dict[str, Any]]:
    rows = store.query(
        "SELECT id, kind, title, owner, source_ref, fingerprint, state, urgency, data "
        "FROM j.items ORDER BY id"
    )
    for row in rows:
        row["data"] = json.loads(row["data"] or "null")
    return rows


def todoist_event(
    event_id: str, task_id: str, when: timedelta, *, completed: bool = False, notes: int = 1
) -> dict[str, Any]:
    """A find-activity event: a comment added to task_id, or task_id completed."""
    if completed:
        return {
            "id": event_id,
            "objectType": "task",
            "objectId": task_id,
            "eventType": "completed",
            "eventDate": iso(when),
            "parentProjectId": "p1",
            "initiatorId": "u1",
            "extraData": {"content": "Book the service", "noteCount": notes},
        }
    return {
        "id": event_id,
        "objectType": "comment",
        "objectId": "c" + event_id,
        "eventType": "added",
        "eventDate": iso(when),
        "parentProjectId": "p1",
        "parentItemId": task_id,
        "initiatorId": "u1",
        "extraData": {"content": "Quote received: 120 EUR", "noteCount": 1},
    }


def activity(*events: dict[str, Any]) -> dict[str, Any]:
    return {
        "events": list(events),
        "totalCount": len(events),
        "hasMore": False,
        "appliedFilters": {"objectType": "comment", "eventType": "added", "limit": 50},
    }


async def test_todoist_activity_makes_one_triage_item_per_task(tmp_path: Path) -> None:
    payload = activity(
        todoist_event("2", "t1", -timedelta(hours=1)),
        todoist_event("1", "t1", -timedelta(hours=2)),
        todoist_event("3", "t-old", -timedelta(days=5)),
        # Older than the floor that an earlier ingest left in j.cursors.
        todoist_event("4", "t-seen", -timedelta(hours=5)),
        todoist_event("5", "t-done", -timedelta(hours=3), completed=True, notes=2),
        todoist_event("6", "t-bare", -timedelta(hours=3), completed=True, notes=0),
    )
    floor = (
        f"INSERT INTO j.cursors VALUES ('todoist', 'activity', '{iso(-timedelta(hours=4))}', now())"
    )

    store, calls = await run_recipe(tmp_path, "todoist-activity", None, payload, setup=[floor])

    assert calls == [{"objectType": "comment", "eventType": "added", "limit": 25}]
    rows = triage_items(store)
    assert [(row["source_ref"], row["kind"], row["title"]) for row in rows] == [
        ("t-done", "triage", "Todoist: task completed with comments: Book the service"),
        ("t1", "triage", "Todoist: new comment on task t1"),
    ]
    t1 = rows[1]
    assert (t1["owner"], t1["urgency"], t1["fingerprint"]) == (
        "agent:riker",
        "silent",
        iso(-timedelta(hours=1)),
    )
    assert t1["data"]["comments"] == 2
    assert t1["data"]["handled_until"] == iso(-timedelta(hours=4))
    assert "Quote received" not in json.dumps(rows)


async def test_todoist_activity_after_the_item_was_handled_raises_a_new_item(
    tmp_path: Path,
) -> None:
    first = activity(todoist_event("1", "t1", -timedelta(hours=2)))
    store, _ = await run_recipe(tmp_path, "todoist-activity", None, first)
    [item] = triage_items(store)
    handle(store, item["id"], item["fingerprint"])

    # The same activity again is already handled.
    await collect(store, first)
    assert [row["state"] for row in triage_items(store)] == ["done"]

    await collect(
        store, activity(todoist_event("2", "t1", -timedelta(minutes=5)), *first["events"])
    )

    rows = triage_items(store)
    assert [row["state"] for row in rows] == ["done", "open"]
    assert rows[1]["data"]["handled_until"] == iso(-timedelta(hours=2))
    assert rows[1]["data"]["comments"] == 1


async def test_todoist_activity_keeps_the_floor_to_the_millisecond(tmp_path: Path) -> None:
    base = NOW - timedelta(hours=1)
    floor = base.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    early, late = todoist_event("1", "t1", timedelta()), todoist_event("2", "t1", timedelta())
    early["eventDate"] = (base - timedelta(milliseconds=200)).isoformat(timespec="milliseconds")
    late["eventDate"] = (base + timedelta(milliseconds=200)).isoformat(timespec="milliseconds")
    setup = [f"INSERT INTO j.cursors VALUES ('todoist', 'activity', '{floor}', now())"]

    store, _ = await run_recipe(
        tmp_path, "todoist-activity", None, activity(late, early), setup=setup
    )

    [row] = triage_items(store)
    assert row["id"] == "todoist:t1:" + (base + timedelta(milliseconds=200)).strftime(
        "%Y%m%dT%H%M%S200"
    )
    assert row["data"]["handled_until"] == floor
    assert row["data"]["comments"] == 1


async def test_an_open_item_of_an_older_check_version_is_left_alone(tmp_path: Path) -> None:
    # A note that version 1 of the check wrote and nobody handled yet.
    note = [
        "INSERT INTO j.items VALUES ('chat:!bob:old', 'note', 'Chat: Bob', 'riker', "
        "'user:alice@example.org', 'check:matrix-chats', '!bob:example.org', "
        f"'{iso(-timedelta(hours=2))}', 'open', 'silent', NULL, now(), NULL, NULL, NULL, now(), "
        "'riker', now(), 'riker', NULL)",
        "INSERT INTO j.events VALUES (now(), 'chat:!bob:old', 'riker', 'add', NULL)",
    ]

    store, _ = await run_recipe(
        tmp_path,
        "matrix-chats",
        None,
        rooms(matrix_room("!bob:example.org", -timedelta(minutes=5))),
        setup=note,
    )

    rows = {row["kind"]: row for row in triage_items(store)}
    assert rows["note"]["fingerprint"] == iso(-timedelta(hours=2))
    assert rows["triage"]["owner"] == "agent:riker"
    assert rows["triage"]["data"]["handled_until"] == iso(-timedelta(hours=2))


def matrix_room(room_id: str, when: timedelta, **fields: Any) -> dict[str, Any]:
    """A list_rooms entry as the Matrix MCP returns it."""
    return {
        "room_id": room_id,
        "name": room_id.strip("!").split(":")[0].title(),
        "network": "whatsapp",
        "kind": "dm",
        "topic": "WhatsApp private chat",
        "members": 3,
        "encrypted": False,
        "last_activity": iso(when),
        "last_sender": "Bob Example",
        "last_message": "Are we still on for Friday?",
        **fields,
    }


def rooms(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"pending_invites": [], "rooms": list(entries) or None, "total": len(entries)}


async def test_matrix_chats_make_one_triage_item_per_room_with_new_messages(
    tmp_path: Path,
) -> None:
    payload = rooms(
        matrix_room("!bob:example.org", -timedelta(minutes=10)),
        matrix_room("!team:example.org", -timedelta(minutes=20), kind="group"),
        matrix_room("!muted:example.org", -timedelta(minutes=5)),
        matrix_room("!bridge:example.org", -timedelta(minutes=5), kind="bridge_bot"),
        matrix_room("!seen:example.org", -timedelta(hours=3)),
        matrix_room("!carol:example.org", -timedelta(minutes=30)),
    )
    setup = [
        "INSERT INTO j.source_rules VALUES ('matrix', '!team:example.org', 'mentions', NULL)",
        "INSERT INTO j.source_rules VALUES ('matrix', '!muted:example.org', 'exclude', NULL)",
        # Floors an earlier ingest left: one room has nothing newer, one has.
        f"INSERT INTO j.cursors VALUES ('matrix', '!seen:example.org', '{iso(-timedelta(hours=3))}', now())",
        f"INSERT INTO j.cursors VALUES ('matrix', '!carol:example.org', '{iso(-timedelta(hours=1))}', now())",
    ]

    store, calls = await run_recipe(tmp_path, "matrix-chats", None, payload, setup=setup)

    assert calls[0]["limit"] == 100 and calls[0]["active_after"].endswith("Z")
    rows = triage_items(store)
    assert [(row["source_ref"], row["kind"], row["title"]) for row in rows] == [
        ("!bob:example.org", "triage", "Chat: Bob"),
        ("!carol:example.org", "triage", "Chat: Carol"),
        ("!team:example.org", "triage", "Chat: Team"),
    ]
    assert rows[0]["data"]["handled_until"] is None
    assert rows[1]["data"]["handled_until"] == iso(-timedelta(hours=1))
    assert rows[2]["data"]["policy"] == "mentions"
    assert all(row["owner"] == "agent:riker" and row["urgency"] == "silent" for row in rows)
    assert "Are we still" not in json.dumps(rows)


async def test_a_new_chat_message_updates_the_open_triage_item(tmp_path: Path) -> None:
    store, _ = await run_recipe(
        tmp_path, "matrix-chats", None, rooms(matrix_room("!bob:example.org", -timedelta(hours=2)))
    )
    [item] = triage_items(store)
    # The handler read part of the room and waits for more.
    handle(store, item["id"], iso(-timedelta(hours=2)), state="snoozed")

    await collect(store, rooms(matrix_room("!bob:example.org", -timedelta(minutes=1))))

    [row] = triage_items(store)
    assert row["id"] == item["id"]
    assert (row["state"], row["fingerprint"]) == ("open", iso(-timedelta(minutes=1)))
    assert row["data"]["handled_until"] == iso(-timedelta(hours=2))
    [due] = store.query(f"SELECT next_at <= now() AS due FROM j.items WHERE id = '{item['id']}'")
    assert due == {"due": True}


async def test_a_chat_message_after_the_item_was_handled_raises_a_new_item(
    tmp_path: Path,
) -> None:
    first = rooms(matrix_room("!bob:example.org", -timedelta(hours=2)))
    store, _ = await run_recipe(tmp_path, "matrix-chats", None, first)
    [item] = triage_items(store)
    handle(store, item["id"], item["fingerprint"])

    await collect(store, first)
    assert len(triage_items(store)) == 1

    await collect(store, rooms(matrix_room("!bob:example.org", -timedelta(minutes=1))))

    rows = triage_items(store)
    assert [row["state"] for row in rows] == ["done", "open"]
    assert rows[1]["data"]["handled_until"] == iso(-timedelta(hours=2))


async def test_an_excluded_room_makes_nothing(tmp_path: Path) -> None:
    store = install(
        tmp_path,
        "matrix-chats",
        None,
        setup=[
            "INSERT INTO j.source_rules VALUES ('matrix', '!muted:example.org', 'exclude', NULL)"
        ],
    )

    emitted, _ = await collect(
        store, rooms(matrix_room("!muted:example.org", -timedelta(minutes=1)))
    )

    assert emitted["check_errors"] == []
    assert store.query("SELECT id FROM j.items") == []


# Text listings in the shape the Google Workspace MCP returns them.
PRAGUE = timezone(timedelta(hours=1))
DENTIST = (NOW + timedelta(days=2)).astimezone(PRAGUE)
SYNC = (NOW + timedelta(days=3)).astimezone(PRAGUE)


def calendar_event(
    title: str, start: datetime, event_id: str, location: str, description: str
) -> str:
    end = start + timedelta(hours=1)
    return (
        f'- "{title}" (Starts: {start.isoformat()} [Europe/Prague; weekday: Monday; '
        f"ISO weekday: 1], Ends: {end.isoformat()} [Europe/Prague; weekday: Monday; "
        "ISO weekday: 1])\n"
        f"  Description: {description}\n"
        f"  Location: {location}\n"
        "  Color ID: None\n"
        "  Creator: <alice@example.org>\n"
        "  Organizer: <alice@example.org>\n"
        "  Attendees: alice@example.org, bob@example.org\n"
        "  Attendee Details: alice@example.org: accepted (organizer)\n"
        "    bob@example.org: needsAction\n"
        f"  ID: {event_id} | Link: https://calendar.example.org/event?eid={event_id}\n"
    )


def calendar_listing(*events: str, more: bool = False) -> str:
    return (
        f"Successfully retrieved {len(events)} events from calendar 'primary' for "
        "alice@example.org:\n"
        + "".join(events)
        + ("\nNext page token: QUJD\nPagination time_min: 2026-12-07T00:00:00Z\n" if more else "")
    )


CALENDAR = calendar_listing(
    calendar_event("Dentist ", DENTIST, "ev1abc", "Main Street 1,\nExample City", "Check-up"),
    # Event text that looks like the pagination footer is not a next page.
    calendar_event(
        "Team sync", SYNC, "ev2def", "Next page token: room 2", "Agenda:\nNext page token: discuss"
    ),
)
CALENDAR_EMPTY = (
    "No events found in calendar 'primary' for alice@example.org for the specified time range."
)


def gmail_listing(messages: list[tuple[str, str, str, str]], *, headers: bool) -> str:
    """messages: (message id, thread id, subject, sender)."""
    lines = [f"Found {len(messages)} messages matching 'newer_than:2d':", "", "📧 MESSAGES:"]
    for number, (message, thread, subject, sender) in enumerate(messages, start=1):
        lines.append(f"  {number}. Message ID: {message}")
        if headers:
            lines += [
                f"     Subject: {subject}",
                f"     From: {sender}",
                "     Date: Mon, 07 Dec 2026 10:00:00 +0100",
            ]
        lines += [
            f"     Web Link: https://mail.example.org/#all/{message}",
            f"     Thread ID: {thread}",
            f"     Thread Link: https://mail.example.org/#all/{thread}",
            "",
        ]
    lines += ["💡 USAGE:", "  • Pass the Message IDs to get_gmail_messages_content_batch()"]
    return "\n".join(lines)


# Newest first, as Gmail lists them.
MESSAGES = [
    ("a3", "t1", "Re: Your booking 123", "Hotel <stay@example.org>"),
    ("a2", "t2", "Parcel ready", "Post <post@example.org>"),
    ("a1", "t1", "Your booking 123", "Hotel <stay@example.org>"),
]


async def test_calendar_reads_the_text_listing(tmp_path: Path) -> None:
    store, calls = await run_recipe(tmp_path, "calendar", None, CALENDAR)

    assert calls[0]["detailed"] is True and calls[0]["time_max"].endswith("Z")
    assert calls[0]["max_results"] == 100
    assert "_empty_pattern" not in calls[0]
    rows = store.query(
        "SELECT id, kind, title, source_ref, urgency, due_at, next_at, data FROM j.items ORDER BY id"
    )
    assert [(row["id"], row["kind"], row["title"], row["source_ref"]) for row in rows] == [
        ("cal:ev1abc", "event", "Dentist", "ev1abc"),
        ("cal:ev2def", "event", "Team sync", "ev2def"),
    ]
    assert all(row["urgency"] == "silent" for row in rows)
    assert datetime.fromisoformat(rows[0]["due_at"]) == DENTIST
    assert datetime.fromisoformat(rows[0]["next_at"]) == DENTIST - timedelta(hours=48)
    assert json.loads(rows[0]["data"]) == {
        "start": DENTIST.isoformat(),
        "location": "Main Street 1,\nExample City",
        "description": "Check-up",
        "attendees": "alice@example.org, bob@example.org",
    }
    assert json.loads(rows[1]["data"])["location"] == "Next page token: room 2"


async def test_gmail_search_makes_one_item_per_thread(tmp_path: Path) -> None:
    store, calls = await run_recipe(
        tmp_path,
        "gmail-search",
        {"query": "subject:booking newer_than:2d", "kind": "deadline", "title_prefix": "Check: "},
        gmail_listing(MESSAGES, headers=True),
    )

    assert calls == [
        {"query": "subject:booking newer_than:2d", "page_size": 50, "include_headers": True}
    ]
    rows = store.query("SELECT id, kind, title, source_ref, urgency, data FROM j.items ORDER BY id")
    assert [(row["id"], row["kind"], row["title"], row["urgency"]) for row in rows] == [
        ("gmail-search:t1", "deadline", "Check: Re: Your booking 123", "silent"),
        ("gmail-search:t2", "deadline", "Check: Parcel ready", "silent"),
    ]
    assert json.loads(rows[1]["data"]) == {
        "check_id": "gmail-search",
        "subject": "Parcel ready",
        "sender": "Post <post@example.org>",
        "thread": "t2",
    }

    newer = [("a4", "t1", "Booking 123 cancelled", "Hotel <stay@example.org>"), *MESSAGES]
    emitted, _ = await collect(store, gmail_listing(newer, headers=True))

    assert emitted["check_errors"] == []
    [row] = store.query("SELECT title FROM j.items WHERE id = 'gmail-search:t1'")
    assert row == {"title": "Check: Booking 123 cancelled"}


# Gmail message IDs grow with arrival time; the listing is newest first.
INBOX = [
    ("19a0000000000004", "thhotel", "Re: Your booking 123", "Hotel <stay@example.org>"),
    ("19a0000000000003", "thschool", "Parents' evening", "School <office@example.org>"),
    ("19a0000000000002", "thhotel", "Your booking 123", "Hotel <stay@example.org>"),
    ("19a0000000000001", "thold", "Invoice", "Shop <shop@example.org>"),
    ("19a0000000000005", "thwaiting", "Quote", "Garage <garage@example.org>"),
]


async def test_gmail_triage_makes_one_triage_item_per_new_thread(tmp_path: Path) -> None:
    setup = [
        # Mail up to message 1 was triaged before this check existed.
        "INSERT INTO j.cursors VALUES ('gmail', 'gmail-triage', '19a0000000000001', now())",
        # Another item already tracks this thread.
        "INSERT INTO j.items VALUES ('wait:garage', 'waiting_for', 'Quote from the garage', "
        "'riker', 'ext:garage', 'chat', 'thwaiting', NULL, 'open', 'digest', NULL, "
        "now() + INTERVAL 1 DAY, NULL, NULL, NULL, now(), 'riker', now(), 'riker', NULL)",
        "INSERT INTO j.events VALUES (now(), 'wait:garage', 'riker', 'add', NULL)",
    ]

    store, calls = await run_recipe(
        tmp_path, "gmail-triage", None, gmail_listing(INBOX, headers=True), setup=setup
    )

    assert calls[0]["include_headers"] is True and "-from:me" in calls[0]["query"]
    rows = [row for row in triage_items(store) if row["kind"] == "triage"]
    assert [(row["id"], row["title"], row["fingerprint"]) for row in rows] == [
        ("mail:thhotel:19a0000000000004", "Mail: Re: Your booking 123", "19a0000000000004"),
        ("mail:thschool:19a0000000000003", "Mail: Parents' evening", "19a0000000000003"),
    ]
    assert rows[0]["data"] == {
        "source": "gmail",
        "thread": "thhotel",
        "subject": "Re: Your booking 123",
        "sender": "Hotel <stay@example.org>",
        "newest_message": "19a0000000000004",
        "new_messages": 2,
        "handled_until": "19a0000000000001",
    }
    assert rows[0]["owner"] == "agent:riker"


async def test_a_new_mail_updates_the_open_triage_item_and_later_raises_a_new_one(
    tmp_path: Path,
) -> None:
    first = gmail_listing(INBOX[2:4], headers=True)
    store, _ = await run_recipe(tmp_path, "gmail-triage", None, first)
    hotel = "mail:thhotel:19a0000000000002"

    await collect(store, gmail_listing(INBOX[:4], headers=True))

    rows = {row["source_ref"]: row for row in triage_items(store)}
    assert set(rows) == {"thhotel", "thold", "thschool"}
    assert rows["thhotel"]["id"] == hotel
    assert rows["thhotel"]["fingerprint"] == "19a0000000000004"
    assert rows["thhotel"]["title"] == "Mail: Re: Your booking 123"

    handle(store, hotel, "19a0000000000004")
    await collect(store, gmail_listing(INBOX[:4], headers=True))
    assert len(triage_items(store)) == 3

    newer = [("19a0000000000006", "thhotel", "Booking cancelled", "Hotel <stay@example.org>")]
    await collect(store, gmail_listing(newer + INBOX[:4], headers=True))

    [reopened] = [
        row
        for row in triage_items(store)
        if row["source_ref"] == "thhotel" and row["state"] == "open"
    ]
    assert reopened["id"] == "mail:thhotel:19a0000000000006"
    assert reopened["data"]["handled_until"] == "19a0000000000004"
    assert reopened["data"]["new_messages"] == 1


MORE_PAGES = (
    "\n\n📄 PAGINATION: To get the next page, call search_gmail_messages again with "
    "page_token='0042'"
)


async def test_a_full_mail_page_with_a_gap_raises_one_item_to_read_the_rest(
    tmp_path: Path,
) -> None:
    setup = ["INSERT INTO j.cursors VALUES ('gmail', 'gmail-triage', '19a0000000000001', now())"]
    # The page ends at message 3; message 2 may be on a later page.
    page = gmail_listing(INBOX[:2], headers=True) + MORE_PAGES

    store, _ = await run_recipe(tmp_path, "gmail-triage", None, page, setup=setup)

    [gap] = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    assert (gap["id"], gap["fingerprint"]) == (
        "mail-more:gmail-triage:19a0000000000003",
        "19a0000000000003",
    )
    assert gap["data"]["handled_until"] == "19a0000000000001"

    assert gap["data"]["page_newest"] == "19a0000000000004"

    # The handler read the rest; a full page that reaches mail already seen has no gap.
    close_gap(store, gap["id"], "19a0000000000004")
    await collect(store, gmail_listing(INBOX[:4], headers=True) + MORE_PAGES)

    gaps = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    assert [row["state"] for row in gaps] == ["done"]


def close_gap(store: JournalStore, item_id: str, read_page_newest: str) -> None:
    """The handler's close of a gap it read, decided in the write against the current row."""
    same = "data->>'page_newest' = $read"
    store.sql(
        [
            f"UPDATE j.items SET state = CASE WHEN {same} THEN 'done' ELSE 'open' END, "
            f"data = json_merge_patch(data, CASE WHEN {same} "
            "THEN json_object('handled_until', data->>'before_message', 'covered_until', $read) "
            "ELSE json_object('handled_until', $read) END), "
            f"next_at = CASE WHEN {same} THEN NULL ELSE now() END, "
            f"closed_at = CASE WHEN {same} THEN now() END, "
            "updated_at = now(), updated_by = current_actor() WHERE id = $id",
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'triage', NULL)",
        ],
        {"id": item_id, "read": read_page_newest},
        actor="riker",
        commit="gap",
    )


async def test_a_gap_widened_while_it_was_handled_stays_queued(tmp_path: Path) -> None:
    store, _ = await run_recipe(
        tmp_path, "gmail-triage", None, gmail_listing(INBOX[2:4], headers=True) + MORE_PAGES
    )
    [gap] = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    read_page_newest = gap["data"]["page_newest"]
    # New mail fills the next page before the handler finishes the gap.
    newer = [(f"19a000000000000{n}", f"th{n}", "Hello", "a@example.org") for n in (9, 8, 7)]
    await collect(store, gmail_listing(newer, headers=True) + MORE_PAGES)

    close_gap(store, gap["id"], read_page_newest)
    # The rest has aged out of the search window: no next page any more.
    await collect(store, gmail_listing(newer, headers=True))

    [gap] = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    assert (gap["state"], gap["fingerprint"]) == ("open", "19a0000000000007")
    assert gap["data"]["handled_until"] == "19a0000000000002"


async def test_a_closed_gap_certifies_what_the_handler_read(tmp_path: Path) -> None:
    store, _ = await run_recipe(
        tmp_path, "gmail-triage", None, gmail_listing(INBOX[1:3], headers=True) + MORE_PAGES
    )
    [gap] = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    close_gap(store, gap["id"], gap["data"]["page_newest"])
    [closed] = [row for row in triage_items(store) if row["id"] == gap["id"]]
    assert closed["data"]["handled_until"] == "19a0000000000002"
    assert closed["data"]["covered_until"] == "19a0000000000003"

    # A full page whose oldest message is message 3 starts no new gap; one at message 4 does.
    await collect(store, gmail_listing(INBOX[0:2], headers=True) + MORE_PAGES)
    assert len([row for row in triage_items(store) if row["source_ref"] == "more-mail"]) == 1
    await collect(store, gmail_listing(INBOX[0:1], headers=True) + MORE_PAGES)

    gaps = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    assert [row["state"] for row in gaps] == ["done", "open"]
    assert gaps[1]["data"]["handled_until"] == "19a0000000000003"


FLOOR = "INSERT INTO j.cursors VALUES ('gmail', 'gmail-triage', '19a0000000000001', now())"
HOTEL_REPLY = [("19a0000000000006", "thhotel", "Re: Your booking 123", "Hotel <stay@example.org>")]


async def test_a_new_reply_on_an_open_thread_does_not_hide_the_gap(tmp_path: Path) -> None:
    store, _ = await run_recipe(
        tmp_path, "gmail-triage", None, gmail_listing(INBOX[2:3], headers=True), setup=[FLOOR]
    )

    # A full page: a new reply on the open hotel thread; older mail does not fit.
    await collect(store, gmail_listing(HOTEL_REPLY + INBOX[:1], headers=True) + MORE_PAGES)

    rows = {row["source_ref"]: row for row in triage_items(store)}
    assert rows["thhotel"]["fingerprint"] == "19a0000000000006"
    assert rows["more-mail"]["fingerprint"] == "19a0000000000004"
    assert rows["more-mail"]["data"]["handled_until"] == "19a0000000000001"


async def test_reading_one_thread_does_not_hide_the_gap_in_others(tmp_path: Path) -> None:
    store, _ = await run_recipe(
        tmp_path, "gmail-triage", None, gmail_listing(INBOX[2:3], headers=True), setup=[FLOOR]
    )
    # The handler read the hotel thread up to its newest message.
    handle(store, "mail:thhotel:19a0000000000002", "19a0000000000006")

    await collect(store, gmail_listing(HOTEL_REPLY + INBOX[:1], headers=True) + MORE_PAGES)

    [gap] = [row for row in triage_items(store) if row["source_ref"] == "more-mail"]
    assert (gap["state"], gap["data"]["handled_until"]) == ("open", "19a0000000000001")


async def test_an_open_item_of_an_older_mail_check_covers_its_thread(tmp_path: Path) -> None:
    # An open item that gmail-search wrote under the same check ID, with a hash fingerprint.
    legacy = [
        "INSERT INTO j.items VALUES ('mail:legacy', 'mail', 'Mail: Invoice', 'riker', "
        "'user:alice@example.org', 'check:gmail-triage', 'thold', "
        "'f3a1c2d4e5b6a7980123456789abcdef', 'open', 'silent', NULL, now() + INTERVAL 1 DAY, "
        "NULL, NULL, NULL, now(), 'riker', now(), 'riker', NULL)",
        "INSERT INTO j.events VALUES (now(), 'mail:legacy', 'riker', 'add', NULL)",
    ]

    store, _ = await run_recipe(
        tmp_path, "gmail-triage", None, gmail_listing(INBOX[1:4], headers=True), setup=legacy
    )

    rows = triage_items(store)
    assert [(row["source_ref"], row["kind"]) for row in rows] == [
        ("thold", "mail"),
        ("thhotel", "triage"),
        ("thschool", "triage"),
    ]
    assert rows[1]["data"]["handled_until"] is None


async def test_gmail_replies_reopens_the_waiting_item_of_a_thread(tmp_path: Path) -> None:
    waiting = (
        "INSERT INTO j.items VALUES ('wait:1', 'waiting_for', 'Answer from the hotel', 'riker', "
        "'user:alice@example.org', 'chat', 't1', NULL, 'snoozed', 'digest', NULL, "
        "now() + INTERVAL 3 DAY, NULL, NULL, NULL, now(), 'riker', now(), 'riker', NULL)"
    )
    store, _ = await run_recipe(
        tmp_path,
        "gmail-replies",
        None,
        gmail_listing(MESSAGES, headers=False),
        setup=[waiting, "INSERT INTO j.events VALUES (now(), 'wait:1', 'riker', 'add', NULL)"],
    )

    [row] = store.query("SELECT id, state, urgency, next_at <= now() AS due FROM j.items")
    assert row == {"id": "wait:1", "state": "open", "urgency": "digest", "due": True}


@pytest.mark.parametrize(
    ("recipe_id", "params", "empty"),
    [
        ("calendar", None, CALENDAR_EMPTY),
        ("gmail-search", {"query": "x"}, "No messages found for query: 'x'"),
        ("gmail-replies", None, "No messages found for query: 'in:inbox'"),
        # A listing without a waiting thread: well-formed, so nothing to report.
        ("gmail-replies", None, gmail_listing(MESSAGES, headers=False)),
        ("gmail-triage", None, "No messages found for query: '-from:me'"),
        ("todoist-activity", None, activity()),
        ("matrix-chats", None, rooms()),
        # Well-formed answers whose entries the sweep skips.
        ("todoist-activity", None, activity(todoist_event("1", "t1", -timedelta(days=5)))),
        (
            "matrix-chats",
            None,
            rooms(matrix_room("!bob:example.org", -timedelta(hours=1), kind="bridge_bot")),
        ),
    ],
)
async def test_the_tools_empty_answer_is_an_ok_empty_result(
    tmp_path: Path, recipe_id: str, params: dict[str, Any] | None, empty: Any
) -> None:
    store = install(tmp_path, recipe_id, params)

    emitted, _ = await collect(store, empty)

    assert emitted["check_errors"] == []
    assert store.query("SELECT last_status, consecutive_failures FROM j.checks") == [
        {"last_status": "ok", "consecutive_failures": 0}
    ]
    assert store.query("SELECT id FROM j.items") == []


@pytest.mark.parametrize(
    ("recipe_id", "params", "changed"),
    [
        # The listing became JSON, or its lines were renamed.
        ("calendar", None, json.dumps({"events": [{"id": "ev1abc", "summary": "Dentist"}]})),
        ("gmail-search", {"query": "x"}, "1. Msg: a1 | thread t1 | Your booking 123"),
        ("gmail-replies", None, "Found 1 message:\n  1. Msg a1 (thread t1)"),
        ("gmail-triage", None, "1. Msg: a1 | thread t1 | Your booking 123"),
        ("todoist-activity", None, {"items": [{"task": "t1", "at": "2026-12-07T10:00:00Z"}]}),
        ("matrix-chats", None, {"chats": [{"id": "!bob:example.org", "updated": "now"}]}),
    ],
)
async def test_a_changed_output_format_fails_the_check(
    tmp_path: Path, recipe_id: str, params: dict[str, Any] | None, changed: str
) -> None:
    store = install(tmp_path, recipe_id, params)

    emitted, _ = await collect(store, changed)

    assert emitted["check_errors"] == [recipe_id]
    [check] = store.query("SELECT last_status, consecutive_failures FROM j.checks")
    assert "output not understood; the tool's format may have changed" in check["last_status"]
    assert check["consecutive_failures"] == 1


async def test_a_parse_failure_keeps_the_calendar_snapshot(tmp_path: Path) -> None:
    store = install(tmp_path, "calendar", None)
    emitted, _ = await collect(store, CALENDAR)
    assert emitted["check_errors"] == []
    head = store.head

    emitted, _ = await collect(store, CALENDAR.replace("Starts:", "Begins:"))

    assert emitted["check_errors"] == ["calendar"]
    assert store.query("SELECT id, state FROM j.items ORDER BY id") == [
        {"id": "cal:ev1abc", "state": "open"},
        {"id": "cal:ev2def", "state": "open"},
    ]
    # Only the check's status changed.
    assert store.query("SELECT count(*) AS n FROM j.events WHERE action = 'check_error'") == [
        {"n": 1}
    ]
    assert store.head != head


async def test_a_calendar_listing_with_more_pages_drops_nothing(tmp_path: Path) -> None:
    store = install(tmp_path, "calendar", None)
    await collect(store, CALENDAR)

    # The second event moved to the next page.
    first_page = calendar_listing(
        calendar_event("Dentist ", DENTIST, "ev1abc", "Main Street 1,\nExample City", "Check-up"),
        more=True,
    )
    emitted, _ = await collect(store, first_page)

    assert emitted["check_errors"] == ["calendar"]
    [check] = store.query("SELECT last_status FROM j.checks")
    assert "more pages" in check["last_status"]
    assert store.query("SELECT id, state FROM j.items ORDER BY id") == [
        {"id": "cal:ev1abc", "state": "open"},
        {"id": "cal:ev2def", "state": "open"},
    ]
