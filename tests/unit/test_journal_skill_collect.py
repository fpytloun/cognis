"""The journal-collect program against a DuckDB journal and synthetic tools."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.unit.journal_skill_support import (
    OWNER_ACTOR,
    JournalStore,
    ToolExecutionError,
    create_journal,
    data_sql_tool,
    run_program,
    skill_text,
    tool_error,
    tool_value,
)

JOURNAL = "art_" + "a" * 32
COLLECTOR = "riker"

INSERT_CHECK = (
    "INSERT INTO j.checks VALUES ($id, NULL, $recipe_id, 1, NULL, $tool, CAST($args AS JSON), "
    "$transform, $snapshot, 30, true, $agent, NULL, false, NULL, NULL, NULL, 0)"
)

EVENTS_TRANSFORM = (
    "SELECT 'cal:' || (e->>'id') AS id, 'event' AS kind, e->>'title' AS title, NULL AS owner, "
    "e->>'id' AS source_ref, e->>'start' || '|' || (e->>'title') AS fingerprint, "
    "CAST(e->>'start' AS TIMESTAMPTZ) AS due_at, "
    "CAST(e->>'start' AS TIMESTAMPTZ) - INTERVAL 2 DAY AS next_at, 'digest' AS urgency, "
    "to_json({id: e->>'id'}) AS data "
    "FROM (SELECT unnest(json_extract(payload, '$[*]')) AS e FROM raw "
    "WHERE check_id = 'calendar' AND error IS NULL)"
)


def recipe(recipe_id: str) -> dict[str, Any]:
    recipes = json.loads(skill_text("recipes.json"))["recipes"]
    return next(item for item in recipes if item["id"] == recipe_id)


def add_check(
    store: JournalStore,
    check_id: str,
    *,
    tool: str,
    transform: str,
    args: dict[str, Any] | None = None,
    agent: str = "lumi",
    snapshot: bool = False,
    recipe_id: str | None = None,
) -> None:
    store.sql(
        INSERT_CHECK,
        {
            "id": check_id,
            "recipe_id": recipe_id,
            "tool": tool,
            "args": json.dumps(args or {}),
            "transform": transform,
            "snapshot": snapshot,
            "agent": agent,
        },
        actor=COLLECTOR,
        commit="add check",
    )


def add_recipe_check(store: JournalStore, recipe_id: str, check_id: str, tool: str) -> None:
    row = store.query(
        skill_text("checks/instantiate.sql"),
        {"recipe": json.dumps(recipe(recipe_id)), "params": None, "check_id": check_id},
    )[0]
    add_check(
        store,
        check_id,
        tool=tool,
        transform=row["transform_sql"],
        args=json.loads(row["args"]),
        recipe_id=recipe_id,
    )


def schedule(**fields: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "schedule_id": "sched_1",
        "name": "Inbox triage",
        "agent_id": "lumi",
        "enabled": True,
        "disabled_reason": None,
        "consecutive_errors": 0,
        "consecutive_check_errors": 0,
        "next_fire_at": (now + timedelta(hours=1)).isoformat(),
        "last_fired_at": (now - timedelta(hours=1)).isoformat(),
        "last_checked_at": (now - timedelta(hours=1)).isoformat(),
        "description": "not kept by _fields",
        **fields,
    }


@pytest.fixture
def store(tmp_path: Path) -> JournalStore:
    return create_journal(
        tmp_path / "journal.duckdb",
        collector=COLLECTOR,
        allowed_tools=["manage_schedules", "calendar_events", "broken_tool"],
    )


async def collect(store: JournalStore, **tools: Any) -> Any:
    run = await run_program(
        "programs/collect.py",
        {"journal": JOURNAL},
        {"data_sql": data_sql_tool({JOURNAL: store}, actor=COLLECTOR), **tools},
    )
    return run.emitted


def static(data: Any) -> Any:
    async def tool(**_: Any) -> Any:
        return tool_value(data)

    return tool


async def failing(**_: Any) -> Any:
    raise ToolExecutionError({"text": "upstream unavailable", "outcome_certainty": "known"})


async def test_collect_adds_items_and_an_unchanged_tick_publishes_nothing(
    store: JournalStore,
) -> None:
    add_recipe_check(store, "crew-health", "crew-health", "manage_schedules")
    schedules = [schedule(), schedule(schedule_id="sched_2", name="Backup", consecutive_errors=3)]

    first = await collect(store, manage_schedules=static(schedules))
    head = store.head
    second = await collect(store, manage_schedules=static(schedules))

    assert first["check_errors"] == [] and first["committed"] is not None
    assert second == {"checks_run": 1, "check_errors": [], "committed": None}
    assert store.head == head
    items = store.query(
        "SELECT kind, title, agent_id, owner, source, source_ref, created_by FROM j.items"
    )
    assert items == [
        {
            "kind": "crew_health",
            "title": "Schedule keeps failing: Backup",
            "agent_id": "lumi",
            "owner": "user:alice@example.org",
            "source": "check:crew-health",
            "source_ref": "sched_2:failing",
            "created_by": COLLECTOR,
        }
    ]
    assert store.query("SELECT actor, action FROM j.events WHERE item_id IS NOT NULL") == [
        {"actor": COLLECTOR, "action": "check"}
    ]


async def test_retention_keeps_old_notices_of_open_items(store: JournalStore) -> None:
    # Without its notice an open item would count as new again for that channel.
    store.sql(
        [
            "INSERT INTO j.items SELECT id, 'decision', id, 'lumi', 'agent:lumi', 'chat', NULL, "
            "NULL, state, 'digest', NULL, NULL, NULL, NULL, NULL, TIMESTAMPTZ '2025-01-01', "
            "'lumi', TIMESTAMPTZ '2025-01-01', 'lumi', closed FROM (VALUES "
            "('dec:open', 'open', NULL), ('dec:closed', 'done', now() - INTERVAL 30 DAY)) "
            "v(id, state, closed)",
            "INSERT INTO j.notify_log VALUES (now() - INTERVAL 400 DAY, 'dec:open', 'brief', "
            "'digest', NULL), (now() - INTERVAL 400 DAY, 'dec:closed', 'brief', 'digest', NULL), "
            "(now() - INTERVAL 400 DAY, NULL, 'brief', 'digest', NULL), "
            "(now() - INTERVAL 10 DAY, 'dec:closed', 'brief', 'digest', NULL)",
        ],
        actor=OWNER_ACTOR,
        commit="old notices",
    )

    await collect(store)

    kept = store.query(
        "SELECT item_id, ts < now() - INTERVAL 1 YEAR AS old FROM j.notify_log ORDER BY ALL"
    )
    assert kept == [
        {"item_id": "dec:closed", "old": False},
        {"item_id": "dec:open", "old": True},
    ]


async def test_failing_tool_and_bad_transform_affect_only_their_check(
    store: JournalStore,
) -> None:
    add_recipe_check(store, "crew-health", "crew-health", "manage_schedules")
    add_check(store, "broken", tool="broken_tool", transform="SELECT 1")
    add_check(store, "malformed", tool="calendar_events", transform="SELECT nope FROM nowhere")
    schedules = [schedule(consecutive_errors=2)]

    result = await collect(
        store,
        manage_schedules=static(schedules),
        broken_tool=failing,
        calendar_events=static([]),
    )

    assert sorted(result["check_errors"]) == ["broken", "malformed"]
    assert store.query("SELECT source FROM j.items") == [{"source": "check:crew-health"}]
    checks = store.query("SELECT id, last_status, consecutive_failures FROM j.checks ORDER BY id")
    assert [(row["id"], row["consecutive_failures"]) for row in checks] == [
        ("broken", 1),
        ("crew-health", 0),
        ("malformed", 1),
    ]
    assert "upstream unavailable" in checks[0]["last_status"]
    assert checks[1]["last_status"] == "ok"
    errors = store.query("SELECT detail FROM j.events WHERE action = 'check_error' ORDER BY detail")
    assert [row["detail"].split(":")[0] for row in errors] == ["broken", "malformed"]


async def test_check_failing_past_the_limit_is_disabled_with_one_health_item(
    store: JournalStore,
) -> None:
    add_check(store, "broken", tool="broken_tool", transform="SELECT 1")

    for _ in range(4):
        await collect(store, broken_tool=failing)

    check = store.query("SELECT enabled, last_status FROM j.checks")[0]
    assert check == {"enabled": False, "last_status": "disabled after 3 failures"}
    items = store.query("SELECT kind, agent_id, owner, source, state FROM j.items")
    assert items == [
        {
            "kind": "crew_health",
            "agent_id": COLLECTOR,
            "owner": f"agent:{COLLECTOR}",
            "source": "check:broken",
            "state": "open",
        }
    ]


async def test_snapshot_check_drops_vanished_future_items_but_not_on_empty_answer(
    store: JournalStore,
) -> None:
    add_check(
        store,
        "calendar",
        tool="calendar_events",
        transform=EVENTS_TRANSFORM,
        snapshot=True,
    )
    soon = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()
    both = [
        {"id": "e1", "title": "Dentist", "start": soon},
        {"id": "e2", "title": "Gym", "start": soon},
    ]

    await collect(store, calendar_events=static(both))
    await collect(store, calendar_events=static([]))
    unchanged = store.query("SELECT id, state FROM j.items ORDER BY id")
    await collect(store, calendar_events=static(both[:1]))

    assert unchanged == [{"id": "cal:e1", "state": "open"}, {"id": "cal:e2", "state": "open"}]
    assert store.query("SELECT id, state, notes FROM j.items ORDER BY id") == [
        {"id": "cal:e1", "state": "open", "notes": None},
        {"id": "cal:e2", "state": "dropped", "notes": "source vanished"},
    ]


async def test_snapshot_check_drops_nothing_on_a_truncated_answer(store: JournalStore) -> None:
    add_check(store, "calendar", tool="calendar_events", transform=EVENTS_TRANSFORM, snapshot=True)
    soon = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()
    both = [
        {"id": "e1", "title": "Dentist", "start": soon},
        {"id": "e2", "title": "Gym", "start": soon},
    ]
    await collect(store, calendar_events=static(both))

    async def cut_off(**_: Any) -> Any:
        return tool_value(both[:1], truncated=True)

    result = await collect(store, calendar_events=cut_off)

    assert result["check_errors"] == ["calendar"]
    assert store.query("SELECT id, state FROM j.items ORDER BY id") == [
        {"id": "cal:e1", "state": "open"},
        {"id": "cal:e2", "state": "open"},
    ]


async def test_check_with_a_write_call_is_refused_before_the_call(store: JournalStore) -> None:
    calls = []

    async def schedules(**arguments: Any) -> Any:
        calls.append(arguments)
        return tool_value([])

    add_check(
        store,
        "sneaky",
        tool="manage_schedules",
        args={"action": "delete", "schedule_id": "sched_1"},
        transform="SELECT 1",
    )

    result = await collect(store, manage_schedules=schedules)

    assert result["check_errors"] == ["sneaky"]
    assert calls == []
    status = store.query("SELECT last_status FROM j.checks")[0]["last_status"]
    assert "not a read" in status


async def test_check_changed_during_the_tick_writes_nothing(store: JournalStore) -> None:
    add_check(store, "calendar", tool="calendar_events", transform=EVENTS_TRANSFORM, snapshot=True)
    soon = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()
    await collect(store, calendar_events=static([{"id": "e1", "title": "Dentist", "start": soon}]))

    async def disabled_meanwhile(**_: Any) -> Any:
        # The owner disables the check while its tool call is in flight.
        store.sql(
            "UPDATE j.checks SET enabled = false WHERE id = 'calendar'",
            actor=COLLECTOR,
            commit="disable calendar",
        )
        return tool_value([{"id": "e2", "title": "Gym", "start": soon}])

    await collect(store, calendar_events=disabled_meanwhile)

    assert store.query("SELECT id, state FROM j.items ORDER BY id") == [
        {"id": "cal:e1", "state": "open"}
    ]


async def test_large_tool_results_stay_below_the_guardrail_argument_limit(
    store: JournalStore,
) -> None:
    # Three checks whose answers carry long fields the transforms do not use:
    # together far above the 65536-character argument limit, each well below it.
    def transform(check_id: str) -> str:
        return EVENTS_TRANSFORM.replace("'cal:'", f"'{check_id}:'").replace(
            "'calendar'", f"'{check_id}'"
        )

    for check_id in ["cal-a", "cal-b", "cal-c"]:
        add_check(
            store,
            check_id,
            tool="calendar_events",
            args={"calendar": check_id},
            transform=transform(check_id),
        )
    events = static(
        [
            {
                "id": f"e{n}",
                "title": f"Event {n}",
                "start": "2026-12-20T10:00:00Z",
                "description": "x" * 1500,
            }
            for n in range(15)
        ]
    )

    result = await collect(store, calendar_events=events)

    assert result["check_errors"] == []
    assert store.query("SELECT source, count(*) AS n FROM j.items GROUP BY source ORDER BY 1") == [
        {"source": "check:cal-a", "n": 15},
        {"source": "check:cal-b", "n": 15},
        {"source": "check:cal-c", "n": 15},
    ]


async def test_two_checks_returning_the_same_item_write_it_once(store: JournalStore) -> None:
    for check_id in ["cal-a", "cal-b"]:
        add_check(
            store,
            check_id,
            tool="calendar_events",
            args={"calendar": check_id},
            transform=EVENTS_TRANSFORM.replace("'calendar'", f"'{check_id}'"),
        )
    events = static([{"id": "e1", "title": "Shared", "start": "2026-12-20T10:00:00Z"}])

    result = await collect(store, calendar_events=events)

    assert result["check_errors"] == []
    assert store.query("SELECT id, source FROM j.items") == [
        {"id": "cal:e1", "source": "check:cal-a"}
    ]


@pytest.mark.parametrize(
    "edit",
    [
        "args = CAST('{\"fixed\": true}' AS JSON)",
        # Only the cadence changes: the old run still must not count.
        "interval_minutes = 1440",
    ],
)
async def test_failure_of_a_replaced_check_does_not_count_against_its_replacement(
    store: JournalStore, edit: str
) -> None:
    add_check(store, "calendar", tool="calendar_events", transform=EVENTS_TRANSFORM)

    async def replaced_meanwhile(**_: Any) -> Any:
        # The owner edits the check while its old definition's call fails.
        store.sql(
            f"UPDATE j.checks SET {edit} WHERE id = 'calendar'",
            actor=COLLECTOR,
            commit="edit calendar",
        )
        raise RuntimeError("upstream failure")

    await collect(store, calendar_events=replaced_meanwhile)

    assert store.query("SELECT last_status, consecutive_failures FROM j.checks") == [
        {"last_status": None, "consecutive_failures": 0}
    ]


async def test_material_change_reopens_a_delivered_item(store: JournalStore) -> None:
    add_check(store, "calendar", tool="calendar_events", transform=EVENTS_TRANSFORM)
    soon = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()
    await collect(store, calendar_events=static([{"id": "e1", "title": "Dentist", "start": soon}]))
    store.sql(
        [
            "UPDATE j.items SET state = 'delivered', next_at = NULL, updated_at = now(), "
            "updated_by = current_actor() WHERE id = 'cal:e1'",
            "INSERT INTO j.events VALUES (now(), 'cal:e1', current_actor(), 'notify', NULL)",
        ],
        actor="lumi",
        commit="deliver",
    )

    await collect(
        store, calendar_events=static([{"id": "e1", "title": "Dentist moved", "start": soon}])
    )

    item = store.query("SELECT title, state, next_at IS NOT NULL AS due FROM j.items")[0]
    assert item == {"title": "Dentist moved", "state": "open", "due": True}


async def test_collect_reruns_its_batch_once_after_a_concurrent_write(
    store: JournalStore,
) -> None:
    add_recipe_check(store, "crew-health", "crew-health", "manage_schedules")
    inner = data_sql_tool({JOURNAL: store}, actor=COLLECTOR)
    conflicts = []

    async def racing_data_sql(**arguments: Any) -> Any:
        if arguments.get("commit") and not conflicts:
            # Another agent publishes first; this attempt loses the race.
            store.sql(
                "INSERT INTO j.events VALUES (now(), NULL, current_actor(), 'note', NULL)",
                actor="lumi",
                commit="other writer",
            )
            conflicts.append(arguments)
            raise tool_error("conflict")
        return await inner(**arguments)

    run = await run_program(
        "programs/collect.py",
        {"journal": JOURNAL},
        {
            "data_sql": racing_data_sql,
            "manage_schedules": static([schedule(consecutive_errors=2)]),
        },
    )

    assert run.emitted["committed"] is not None
    # The check's batch runs again on the new head, then the status batch publishes.
    assert store.publications[-3:] == ["other writer", "journal collect", "journal collect"]
    assert store.query("SELECT count(*) AS n FROM j.items") == [{"n": 1}]


async def test_lasting_write_contention_fails_the_tick_without_blaming_the_check(
    store: JournalStore,
) -> None:
    add_recipe_check(store, "crew-health", "crew-health", "manage_schedules")
    inner = data_sql_tool({JOURNAL: store}, actor=COLLECTOR)

    async def always_conflicting(**arguments: Any) -> Any:
        # The check's own batch keeps losing the race; other batches would publish.
        if arguments.get("commit") and "raw_json" in (arguments.get("params") or {}):
            raise tool_error("conflict")
        return await inner(**arguments)

    with pytest.raises(Exception, match="lost to other writers twice"):
        await run_program(
            "programs/collect.py",
            {"journal": JOURNAL},
            {
                "data_sql": always_conflicting,
                "manage_schedules": static([schedule(consecutive_errors=2)]),
            },
        )

    assert store.query("SELECT consecutive_failures, last_status FROM j.checks") == [
        {"consecutive_failures": 0, "last_status": None}
    ]


async def test_many_long_check_errors_still_record_every_status(store: JournalStore) -> None:
    # 40 statuses of 500 escaped non-ASCII characters (about 3000 characters each
    # in the call) do not fit one call.
    for index in range(40):
        add_check(store, f"broken-{index:02}", tool="broken_tool", transform=EVENTS_TRANSFORM)

    async def broken_tool(**_: Any) -> Any:
        raise RuntimeError("\N{SNOWMAN}" * 600)

    result = await collect(store, broken_tool=broken_tool)

    assert len(result["check_errors"]) == 40
    assert store.query(
        "SELECT count(*) AS n FROM j.checks WHERE consecutive_failures = 1 "
        "AND last_status = 'RuntimeError: ' || repeat('\N{SNOWMAN}', 486)"
    ) == [{"n": 40}]


async def test_a_check_that_recovers_in_a_later_status_batch_stays_enabled(
    store: JournalStore,
) -> None:
    store.sql(
        "UPDATE j.meta SET value = '3' WHERE key = 'check_failure_limit'",
        actor=OWNER_ACTOR,
        commit="limit",
    )
    for index in range(40):
        add_check(store, f"broken-{index:02}", tool="broken_tool", transform=EVENTS_TRANSFORM)
    # Sorts after the broken checks, so its status goes in a later batch.
    add_check(store, "zz-calendar", tool="calendar_events", transform=EVENTS_TRANSFORM)
    store.sql(
        "UPDATE j.checks SET consecutive_failures = 3, last_status = 'failing' "
        "WHERE id = 'zz-calendar'",
        actor=OWNER_ACTOR,
        commit="failing",
    )

    async def broken_tool(**_: Any) -> Any:
        raise RuntimeError("\N{SNOWMAN}" * 600)

    await collect(store, broken_tool=broken_tool, calendar_events=static([]))

    assert store.query(
        "SELECT enabled, consecutive_failures, last_status FROM j.checks WHERE id = 'zz-calendar'"
    ) == [{"enabled": True, "consecutive_failures": 0, "last_status": "ok"}]


async def test_a_read_tool_reporting_a_conflict_fails_only_its_check(
    store: JournalStore,
) -> None:
    add_check(store, "broken", tool="broken_tool", transform=EVENTS_TRANSFORM)
    add_check(store, "calendar", tool="calendar_events", transform=EVENTS_TRANSFORM)

    async def broken_tool(**_: Any) -> Any:
        raise tool_error("conflict")

    result = await collect(
        store,
        broken_tool=broken_tool,
        calendar_events=static([{"id": "e1", "title": "Demo", "start": "2026-12-20T10:00:00Z"}]),
    )

    assert result["check_errors"] == ["broken"]
    assert store.query("SELECT id FROM j.items") == [{"id": "cal:e1"}]


async def test_collect_fails_on_an_uncertain_commit(store: JournalStore) -> None:
    add_recipe_check(store, "crew-health", "crew-health", "manage_schedules")
    inner = data_sql_tool({JOURNAL: store}, actor=COLLECTOR)

    async def uncertain(**arguments: Any) -> Any:
        if arguments.get("commit"):
            raise tool_error("conflict", outcome="uncertain")
        return await inner(**arguments)

    with pytest.raises(Exception, match="uncertain outcome"):
        await run_program(
            "programs/collect.py",
            {"journal": JOURNAL},
            {"data_sql": uncertain, "manage_schedules": static([schedule(consecutive_errors=2)])},
        )
