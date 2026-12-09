"""journal_setup, journal_add_check and journal_export against synthetic nested tools."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from tests.unit.journal_skill_platform import GMAIL, HANDLERS, Platform
from tests.unit.journal_skill_support import (
    CONVERSATION,
    OWNER_ACTOR,
    JournalStore,
    create_journal,
    skill_text,
    tool_value,
)

JOURNAL = "art_" + "e" * 32
EXPORT = "art_" + "f" * 32


async def setup(platform: Platform, **inputs: Any) -> dict[str, Any]:
    return await platform.journal_setup(**inputs)


async def test_setup_creates_a_working_journal_and_is_idempotent(tmp_path: Path) -> None:
    stores: dict[str, JournalStore] = {}
    platform = Platform(tmp_path, stores, actor="riker")

    first = await setup(platform, timezone="Europe/Prague")

    journal = first["journal"]
    store = stores[journal]
    meta = {row["key"]: row["value"] for row in store.query("SELECT key, value FROM j.meta")}
    assert meta["schema_version"] == "2" and meta["timezone"] == "Europe/Prague"
    assert meta["owner"] == OWNER_ACTOR and meta["collector"] == "riker"
    assert meta["collect_workflow"] == first["workflows"]["collect"]
    assert meta["dashboard"].startswith("dlv_")
    assert set(platform.workflows) == {first["workflows"]["handler"], first["workflows"]["collect"]}
    collect = platform.workflows[first["workflows"]["collect"]]["steps"][0]["program"]
    assert collect["code"] == skill_text("programs/collect.py")
    assert collect["tools"] == ["builtin:data_sql"]
    schedules = sorted(platform.schedules.values(), key=lambda row: row["name"])
    assert [(row["name"], row["agent_id"], row["vars"]) for row in schedules] == [
        ("Journal collect", "riker", {"journal": journal}),
        (
            "Journal handler - lumi",
            "lumi",
            {"journal": journal, "active_days": [1, 2, 3, 4, 5]},
        ),
        (
            "Journal handler - riker",
            "riker",
            {"journal": journal, "active_days": [1, 2, 3, 4, 5, 6, 7]},
        ),
    ]
    assert all(row["precheck"] and row["timezone"] == "Europe/Prague" for row in schedules)
    assert schedules[1]["trigger_lineages"] == [journal]
    assert schedules[0]["trigger_lineages"] == []
    assert platform.shares[journal] == {"lumi": "write"}
    # The created journal accepts a guarded write from a handler.
    store.sql(
        [
            "INSERT INTO j.items VALUES ('rem:1', 'reminder', 'Call', 'lumi', "
            f"'{OWNER_ACTOR}', 'chat', '{CONVERSATION}', NULL, 'open', 'digest', NULL, NULL, "
            "NULL, NULL, "
            "NULL, now(), current_actor(), now(), current_actor(), NULL)",
            "INSERT INTO j.events VALUES (now(), 'rem:1', current_actor(), 'add', NULL)",
        ],
        actor="lumi",
        commit="add",
    )
    head = store.head
    platform.mutations.clear()

    second = await setup(platform, journal=journal)

    assert second["changes"] == []
    assert platform.mutations == []
    assert store.head == head


async def test_setup_adds_an_export_schedule_that_only_disable_schedules_stops(
    tmp_path: Path,
) -> None:
    stores: dict[str, JournalStore] = {}
    platform = Platform(tmp_path, stores, actor="riker")
    journal = (await setup(platform, timezone="Europe/Prague"))["journal"]

    with_export = await setup(platform, journal=journal, export_target=EXPORT)

    export_id = with_export["workflows"]["export"]
    program = platform.workflows[export_id]["steps"][0]["program"]
    assert program["code"] == skill_text("tools/journal_export.cognis.py")
    [schedule] = [row for row in platform.schedules.values() if row["workflow_id"] == export_id]
    assert schedule["vars"] == {"journal": journal, "export": EXPORT} and schedule["enabled"]
    platform.mutations.clear()

    kept = await setup(platform, journal=journal)

    assert kept["changes"] == [] and platform.mutations == []
    assert platform.schedules[schedule["schedule_id"]]["enabled"] is True

    await setup(platform, journal=journal, export_cron="0 5 * * *")

    assert platform.schedules[schedule["schedule_id"]]["cron_expr"] == "0 5 * * *"
    assert platform.schedules[schedule["schedule_id"]]["vars"]["export"] == EXPORT

    await setup(platform, journal=journal, disable_schedules=[schedule["schedule_id"]])

    assert platform.schedules[schedule["schedule_id"]]["enabled"] is False
    again = await setup(platform, journal=journal)
    assert again["changes"] == []
    assert again["disabled_schedules"] == [schedule["schedule_id"]]


async def test_a_new_journal_can_be_previewed(tmp_path: Path) -> None:
    stores: dict[str, JournalStore] = {}
    platform = Platform(tmp_path, stores, actor="riker")

    preview = await setup(platform, timezone="Europe/Prague", export_target=EXPORT, dry_run=True)

    assert preview["applied"] is False and preview["created_journal"] is True
    assert stores == {} and platform.mutations == []
    planned = sorted((change["kind"], change["action"]) for change in preview["changes"])
    # Before the journal exists, every handler is planned a grant; the creating agent
    # then owns it and needs none.
    assert planned == [
        ("dashboard", "create"),
        ("grant", "write"),
        ("grant", "write"),
        ("journal", "create"),
        ("meta", "set"),
        ("meta", "set"),
        ("meta", "set"),
        ("meta", "set"),
        ("meta", "set"),
        ("meta", "set"),
        ("schedule", "create"),
        ("schedule", "create"),
        ("schedule", "create"),
        ("schedule", "create"),
        ("workflow", "create"),
        ("workflow", "create"),
        ("workflow", "create"),
    ]


async def test_rerunning_setup_keeps_schedule_settings_it_was_not_given(tmp_path: Path) -> None:
    stores: dict[str, JournalStore] = {}
    platform = Platform(tmp_path, stores, actor="riker")
    journal = (
        await setup(
            platform,
            timezone="Europe/Prague",
            collect_cron="*/30 6-22 * * *",
            handlers=[{"agent_id": "riker", "active_days": [6, 7]}],
        )
    )["journal"]
    by_name = {row["name"]: row["schedule_id"] for row in platform.schedules.values()}
    platform.mutations.clear()

    # The owner's handlers list without active_days, no crons.
    rerun = await setup(platform, journal=journal, handlers=[{"agent_id": "riker"}])

    assert rerun["changes"] == [] and platform.mutations == []
    collect = platform.schedules[by_name["Journal collect"]]
    handler = platform.schedules[by_name["Journal handler - riker"]]
    assert collect["cron_expr"] == "*/30 6-22 * * *"
    assert handler["cron_expr"] == "0 7-21 * * *"
    assert handler["vars"] == {"journal": journal, "active_days": [6, 7]}

    changed = await setup(
        platform, journal=journal, handlers=[{"agent_id": "riker", "active_days": [1]}]
    )

    assert changed["changes"] == [
        {
            "kind": "schedule",
            "id": by_name["Journal handler - riker"],
            "action": "update",
            "detail": ["vars"],
        }
    ]
    assert platform.schedules[by_name["Journal handler - riker"]]["vars"]["active_days"] == [1]


async def test_setup_from_the_owners_chat_repairs_bypassed_prechecks(tmp_path: Path) -> None:
    stores: dict[str, JournalStore] = {}
    platform = Platform(tmp_path, stores, actor="riker")
    # First set up from a chat that does not act for the owner.
    platform.origin = "agent_composed"
    first = await setup(platform, timezone="Europe/Prague")
    journal = first["journal"]
    ids = sorted(platform.schedules)
    assert first["precheck_bypassed"] == ids

    elsewhere = await setup(platform, journal=journal)

    assert elsewhere["precheck_bypassed"] == ids

    platform.origin = "owner_delegated"
    preview = await setup(platform, journal=journal, dry_run=True)

    assert {(c["id"], c["action"]) for c in preview["changes"]} >= {
        (schedule_id, "repair_provenance") for schedule_id in ids
    }
    assert preview["precheck_bypassed"] == ids

    # Only one handler listed: the other handler's schedule is repaired too, unchanged.
    repaired = await setup(platform, journal=journal, handlers=[HANDLERS[0]])

    assert repaired["precheck_bypassed"] == []
    assert all(row["creation_origin"] == "owner_delegated" for row in platform.schedules.values())
    assert (await setup(platform, journal=journal))["changes"] == []


async def test_setup_reconciles_a_migrated_journal(tmp_path: Path) -> None:
    store = create_journal(
        tmp_path / "journal.duckdb",
        allowed_tools=["mcp_googleworkspace__search_gmail_messages"],
        meta={"owner": OWNER_ACTOR},
    )
    store.sql(
        "INSERT INTO j.checks VALUES ('mail', 'Mail', NULL, NULL, NULL, "
        "'mcp_googleworkspace__search_gmail_messages', '{}', 'SELECT 1 WHERE false', false, 30, "
        "true, 'riker', NULL, false, NULL, 'ok', NULL, 0)",
        actor="riker",
        commit="check",
    )
    stores = {JOURNAL: store}
    platform = Platform(tmp_path, stores, actor="riker")
    platform.schedules["sched_old"] = {"schedule_id": "sched_old", "enabled": True, "name": "Old"}
    head = store.head

    preview = await setup(platform, journal=JOURNAL, dry_run=True, disable_schedules=["sched_old"])

    assert preview["applied"] is False
    assert platform.mutations == [] and store.head == head
    planned = {(change["kind"], change["action"]) for change in preview["changes"]}
    assert ("check_tool", "rename") in planned and ("schedule", "disable") in planned

    await setup(platform, journal=JOURNAL, disable_schedules=["sched_old"], dashboard=False)

    assert store.query("SELECT tool FROM j.checks") == [{"tool": GMAIL}]
    meta = {row["key"]: row["value"] for row in store.query("SELECT key, value FROM j.meta")}
    assert meta["allowed_tools"] == json.dumps([GMAIL])
    assert "dashboard" not in meta
    collect_id = meta["collect_workflow"]
    assert platform.workflows[collect_id]["steps"][0]["program"]["tools"] == [
        "builtin:data_sql",
        GMAIL,
    ]
    assert platform.schedules["sched_old"]["enabled"] is False


TRIAGE_ITEM = [
    "INSERT INTO j.items VALUES ('mail:t1:m1', 'triage', 'Mail: Parcel', 'riker', "
    "'agent:riker', 'check:gmail-triage', 't1', 'm1', 'open', 'silent', NULL, now(), NULL, "
    "NULL, NULL, now(), current_actor(), now(), current_actor(), NULL)",
    "INSERT INTO j.events VALUES (now(), 'mail:t1:m1', current_actor(), 'add', NULL)",
]


async def test_setup_brings_an_older_guard_up_to_date_and_sets_triage_rules(
    tmp_path: Path,
) -> None:
    store = create_journal(tmp_path / "journal.duckdb", meta={"owner": OWNER_ACTOR})
    # A journal created before triage items existed.
    old_guard = skill_text("schema/guard.sql").replace(", 'triage'", "")
    store.sql(old_guard, actor="riker", commit="old guard")
    with pytest.raises(Exception, match="unknown kind triage"):
        store.sql(TRIAGE_ITEM, actor="riker", commit="triage")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")

    await setup(platform, journal=JOURNAL, dashboard=False, triage_rules="  Titles in Czech.  ")

    store.sql(TRIAGE_ITEM, actor="riker", commit="triage")
    [rules] = store.query("SELECT value FROM j.meta WHERE key = 'triage_rules'")
    assert rules == {"value": "Titles in Czech."}
    assert (await setup(platform, journal=JOURNAL, dashboard=False))["changes"] == []

    await setup(platform, journal=JOURNAL, dashboard=False, triage_rules="")

    assert store.query("SELECT value FROM j.meta WHERE key = 'triage_rules'") == [{"value": ""}]


async def test_setup_installs_the_chat_source_rule_over_older_chat_items(tmp_path: Path) -> None:
    store = create_journal(tmp_path / "journal.duckdb", meta={"owner": OWNER_ACTOR})
    # A journal whose guard predates the rule, holding a chat item without its conversation.
    old_guard = re.sub(
        r"-- A handler task reads.*?UNION ALL\n(?=SELECT 'item ' \|\| id \|\| ': closed)",
        "",
        skill_text("schema/guard.sql"),
        flags=re.S,
    )
    assert "source chat" not in old_guard
    store.sql(old_guard, actor="riker", commit="old guard")
    store.sql(
        [
            "INSERT INTO j.items VALUES ('rem:old', 'reminder', 'Call', 'riker', "
            f"'{OWNER_ACTOR}', 'chat', NULL, NULL, 'open', 'digest', NULL, NULL, NULL, NULL, "
            "NULL, now(), current_actor(), now(), current_actor(), NULL)",
            "INSERT INTO j.events VALUES (now(), 'rem:old', current_actor(), 'add', NULL)",
        ],
        actor="riker",
        commit="old item",
    )
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")

    result = await setup(platform, journal=JOURNAL, dashboard=False)

    assert {"kind": "meta", "id": "guard_digest", "action": "set"} in result["changes"]
    assert store.query("SELECT id, source_ref FROM j.items") == [
        {"id": "rem:old", "source_ref": None}
    ]
    with pytest.raises(Exception, match="source chat needs source_ref"):
        store.sql(
            [
                "INSERT INTO j.items VALUES ('rem:new', 'reminder', 'Call', 'riker', "
                f"'{OWNER_ACTOR}', 'chat', NULL, NULL, 'open', 'digest', NULL, NULL, NULL, "
                "NULL, NULL, now(), current_actor(), now(), current_actor(), NULL)",
                "INSERT INTO j.events VALUES (now(), 'rem:new', current_actor(), 'add', NULL)",
            ],
            actor="riker",
            commit="new item",
        )


async def test_setup_turns_on_the_review_and_installs_the_notice_view_on_an_existing_journal(
    tmp_path: Path,
) -> None:
    store = create_journal(tmp_path / "journal.duckdb", meta={"owner": OWNER_ACTOR})
    # A v2 journal set up before the notice view and the review existed.
    store.sql("DROP VIEW j.v_notice", actor="riker", commit="older journal")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")

    result = await setup(
        platform,
        journal=JOURNAL,
        dashboard=False,
        review={"enabled": True, "cron": "0 18 * * 0", "agent_id": "laforge"},
    )

    assert store.query("SELECT count(*) AS n FROM j.v_notice") == [{"n": 0}]
    review_id = result["workflows"]["review"]
    workflow = platform.workflows[review_id]
    assert [item["name"] for item in workflow["steps"]] == [
        "signals",
        "has_signals",
        "idle",
        "proposals",
        "propose",
    ]
    [schedule] = [row for row in platform.schedules.values() if row["workflow_id"] == review_id]
    assert schedule["agent_id"] == "laforge" and schedule["enabled"] is True
    assert schedule["cron_expr"] == "0 18 * * 0" and schedule["timezone"] == "Europe/Prague"
    assert schedule["vars"] == {"journal": JOURNAL} and schedule["precheck"] is True
    # The review agent writes its proposals into the journal.
    assert platform.shares[JOURNAL]["laforge"] == "write"
    platform.mutations.clear()

    kept = await setup(platform, journal=JOURNAL, dashboard=False)

    assert kept["changes"] == [] and platform.mutations == []

    off = await setup(platform, journal=JOURNAL, dashboard=False, review={"enabled": False})

    assert platform.schedules[schedule["schedule_id"]]["enabled"] is False
    assert off["disabled_schedules"] == [schedule["schedule_id"]]
    assert (await setup(platform, journal=JOURNAL, dashboard=False))["disabled_schedules"] == [
        schedule["schedule_id"]
    ]

    # Turned on again without an agent: the collector runs it, laforge's stays off.
    await setup(platform, journal=JOURNAL, dashboard=False, review={"enabled": True})

    reviews = {
        row["agent_id"]: row
        for row in platform.schedules.values()
        if row["workflow_id"] == review_id
    }
    assert reviews["laforge"]["enabled"] is False
    assert reviews["riker"]["enabled"] is True and reviews["riker"]["cron_expr"] == "0 18 * * 0"

    await setup(
        platform, journal=JOURNAL, dashboard=False, review={"enabled": True, "agent_id": "laforge"}
    )

    assert reviews["laforge"]["enabled"] is True and reviews["riker"]["enabled"] is False


async def test_setup_refuses_a_v1_journal(tmp_path: Path) -> None:
    store = create_journal(tmp_path / "journal.duckdb", meta={"schema_version": "1"})
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")

    with pytest.raises(RuntimeError, match="run journal_migrate first"):
        await setup(platform, journal=JOURNAL)

    assert platform.mutations == []


async def add_check(platform: Platform, **inputs: Any) -> dict[str, Any]:
    run = await platform.run(
        "journal_add_check", {"journal": JOURNAL, "agent_id": "riker", **inputs}
    )
    return run.emitted


async def test_add_check_from_recipe_updates_check_allowlist_and_collect_tools(
    tmp_path: Path,
) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    await setup(platform, journal=JOURNAL, dashboard=False)
    collect_id = store.query("SELECT value FROM j.meta WHERE key = 'collect_workflow'")[0]["value"]

    result = await add_check(platform, check_id="crew-health", recipe="crew-health")

    assert result["changed"] is True and result["tool"] == "builtin:manage_schedules"
    assert result["collect_workflow"] == "updated"
    row = store.query("SELECT recipe_id, tool, interval_minutes, enabled FROM j.checks")
    assert row == [
        {
            "recipe_id": "crew-health",
            "tool": "builtin:manage_schedules",
            "interval_minutes": 60,
            "enabled": True,
        }
    ]
    allowed = store.query("SELECT value FROM j.meta WHERE key = 'allowed_tools'")[0]["value"]
    assert json.loads(allowed) == ["builtin:manage_schedules"]
    assert platform.workflows[collect_id]["steps"][0]["program"]["tools"] == [
        "builtin:data_sql",
        "builtin:manage_schedules",
    ]
    head = store.head
    platform.mutations.clear()

    again = await add_check(platform, check_id="crew-health", recipe="crew-health")

    assert again["changed"] is False and again["collect_workflow"] == "unchanged"
    assert store.head == head and platform.mutations == []


async def test_add_check_turns_a_custom_check_into_a_recipe_and_keeps_its_state(
    tmp_path: Path,
) -> None:
    store = create_journal(tmp_path / "journal.duckdb", allowed_tools=["manage_schedules"])
    store.sql(
        "INSERT INTO j.checks VALUES ('crew-health', 'old', NULL, NULL, NULL, 'manage_schedules', "
        "'{}', 'SELECT 1 WHERE false', false, 30, true, 'riker', NULL, false, NULL, "
        "'ok: 0 items', '2026-01-01 00:00:00+00', 2)",
        actor="riker",
        commit="custom",
    )
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")

    await add_check(platform, check_id="crew-health", recipe="crew-health")

    assert store.query(
        "SELECT recipe_id, tool, last_status, consecutive_failures FROM j.checks"
    ) == [
        {
            "recipe_id": "crew-health",
            "tool": "builtin:manage_schedules",
            "last_status": "ok: 0 items",
            "consecutive_failures": 0,
        }
    ]


async def test_a_check_whose_tool_was_removed_can_be_disabled_by_id(tmp_path: Path) -> None:
    store = create_journal(
        tmp_path / "journal.duckdb", allowed_tools=["builtin:manage_schedules", "mcp:gone:tool"]
    )
    # A definition larger than one query result: disabling must not need to read it.
    store.sql(
        "INSERT INTO j.checks VALUES ('removed', 'old', NULL, NULL, NULL, 'mcp:gone:tool', "
        "'{}', 'SELECT 1 WHERE false -- ' || repeat('x', 300000), false, 30, true, 'riker', "
        "NULL, false, '2026-12-31 10:11:12.345+00', NULL, NULL, 3)",
        actor="riker",
        commit="custom",
    )
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    await setup(platform, journal=JOURNAL, dashboard=False)
    collect_id = store.query("SELECT value FROM j.meta WHERE key = 'collect_workflow'")[0]["value"]
    assert "mcp:gone:tool" in platform.workflows[collect_id]["steps"][0]["program"]["tools"]

    result = await add_check(platform, check_id="removed", enabled=False)

    assert result["changed"] is True and result["collect_workflow"] == "updated"
    assert store.query(
        "SELECT enabled, tool, length(transform_sql) AS size, consecutive_failures, "
        "CAST(expires_at AS VARCHAR) AS expires_at FROM j.checks"
    ) == [
        {
            "enabled": False,
            "tool": "mcp:gone:tool",
            "size": 300024,
            "consecutive_failures": 3,
            "expires_at": "2026-12-31 10:11:12.345+00",
        }
    ]
    assert platform.workflows[collect_id]["steps"][0]["program"]["tools"] == ["builtin:data_sql"]


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"enabled": False}, "there is no check"),
        ({"recipe": "nope"}, "unknown recipe nope"),
        (
            {
                "tool": "manage_schedules",
                "args": {"action": "list"},
                "transform_sql": "SELECT 1",
                "one_shot": True,
            },
            "a one-shot check needs expires_at",
        ),
        ({"tool": "manage_schedules"}, "a custom check needs args"),
        ({"args": {}, "transform_sql": "SELECT 1"}, "a custom check needs tool"),
        (
            {"tool": "mcp:other:list_things", "args": {}, "transform_sql": "SELECT 1"},
            "give its canonical ID and test_payload",
        ),
        (
            {
                "tool": "manage_schedules",
                "args": {"action": "list"},
                "transform_sql": "SELECT 1",
                "empty_pattern": "(",
            },
            "empty_pattern is not a valid regex",
        ),
        # Asking for a sample never calls a tool that is not a read.
        (
            {"tool": "manage_schedules", "args": {"action": "update", "enabled": False}},
            "manage_schedules with these args is not a read",
        ),
        (
            {
                "tool": "manage_schedules",
                "args": {"action": "list"},
                "transform_sql": (
                    "SELECT 'x' AS id, 'note' AS kind, 'x' AS title, NULL AS owner, "
                    "'x' AS source_ref, 'x' AS fingerprint, NULL AS due_at, now() AS next_at, "
                    "'silent' AS urgency, 'not json' AS data FROM raw"
                ),
            },
            "transform_sql fails on the tool's output",
        ),
        (
            {
                "tool": "manage_schedules",
                "args": {"action": "list"},
                "transform_sql": (
                    "SELECT NULL AS id, 'note' AS kind, 'x' AS title, NULL AS owner, "
                    "'x' AS source_ref, 'x' AS fingerprint, NULL AS due_at, now() AS next_at, "
                    "'silent' AS urgency, NULL AS data FROM raw"
                ),
            },
            "rows without id, kind, title or urgency",
        ),
        (
            {"tool": "mcp_other__thing", "args": {}, "transform_sql": "SELECT 1"},
            "not available",
        ),
        (
            {"tool": "manage_schedules", "args": {"action": "delete"}, "transform_sql": "SELECT 1"},
            "manage_schedules with these args is not a read",
        ),
        (
            {
                "tool": "manage_schedules",
                "args": {"action": "list"},
                "transform_sql": "SELECT 'x' AS id, 'event' AS kind FROM raw",
            },
            "transform_sql must be a SELECT over raw returning id, kind, title, owner",
        ),
    ],
)
async def test_add_check_rejects_invalid_checks(
    tmp_path: Path, inputs: dict[str, Any], message: str
) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    head = store.head

    with pytest.raises(Exception, match=re.escape(message)):
        await add_check(platform, check_id="c1", **inputs)

    assert store.head == head and platform.mutations == []


LISTING = (
    "Found 1 messages matching 'newer_than:2d':\n\n📧 MESSAGES:\n"
    "  1. Message ID: a1\n     Subject: Parcel ready\n     From: Post <post@example.org>\n"
    "     Web Link: https://mail.example.org/#all/a1\n     Thread ID: t1\n"
)


def gmail_answers(platform: Platform, answer: str) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def search_gmail_messages(**arguments: Any) -> Any:
        calls.append(arguments)
        return tool_value(None, text=answer)

    platform.tools[GMAIL] = search_gmail_messages
    return calls


async def test_add_check_tests_a_text_recipe_on_the_live_tool_output(tmp_path: Path) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    calls = gmail_answers(platform, LISTING)

    result = await add_check(
        platform, check_id="parcels", recipe="gmail-search", params={"query": "parcel"}
    )

    assert calls == [{"query": "parcel", "page_size": 50, "include_headers": True}]
    assert result["changed"] is True and result["tool"] == GMAIL
    assert result["test"]["source"] == "live" and result["test"]["rows"] == 1
    assert result["test"]["sample_rows"][0]["id"] == "parcels:t1"
    [check] = store.query("SELECT args FROM j.checks")
    assert json.loads(check["args"])["_empty_pattern"] == "^No messages found"


async def test_add_check_refuses_output_its_transform_does_not_understand(
    tmp_path: Path,
) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    gmail_answers(platform, "1. Msg a1 (thread t1): Parcel ready")
    head = store.head

    with pytest.raises(Exception, match="output not understood"):
        await add_check(
            platform, check_id="parcels", recipe="gmail-search", params={"query": "parcel"}
        )

    assert store.head == head and platform.mutations == []


async def test_a_custom_check_starts_from_a_sample_of_the_tool_output(tmp_path: Path) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    gmail_answers(platform, LISTING)
    head = store.head

    result = await add_check(
        platform, check_id="parcels", tool=GMAIL, args={"query": "parcel {now-2d}"}
    )

    assert result["sample"] == LISTING and result["applied"] is False
    assert store.head == head and platform.mutations == []


async def test_add_check_takes_any_tool_with_its_output_as_test_payload(tmp_path: Path) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    await setup(platform, journal=JOURNAL, dashboard=False)
    collect_id = store.query("SELECT value FROM j.meta WHERE key = 'collect_workflow'")[0]["value"]
    other = "mcp:mcp_0000000000bb:list_things"
    transform = (
        "SELECT 'thing:' || x AS id, 'note' AS kind, x AS title, NULL AS owner, x AS source_ref, "
        "x AS fingerprint, NULL AS due_at, now() AS next_at, 'silent' AS urgency, "
        "NULL::JSON AS data FROM (SELECT unnest(regexp_extract_all(payload, 'thing (\\w+)', 1)) "
        "AS x FROM raw WHERE check_id = 'things')"
    )

    result = await add_check(
        platform,
        check_id="things",
        tool=other,
        args={"limit": 5},
        transform_sql=transform,
        empty_pattern="^Nothing here",
        test_payload="Things:\n- thing alpha\n- thing beta\n",
    )

    assert result["test"] == {
        "source": "test_payload",
        "rows": 2,
        "sample_rows": [
            {
                "id": "thing:alpha",
                "kind": "note",
                "title": "alpha",
                "due_at": None,
                "next_at": result["test"]["sample_rows"][0]["next_at"],
                "urgency": "silent",
            },
            {
                "id": "thing:beta",
                "kind": "note",
                "title": "beta",
                "due_at": None,
                "next_at": result["test"]["sample_rows"][1]["next_at"],
                "urgency": "silent",
            },
        ],
        "empty_answer": False,
        "guarded": True,
    }
    [check] = store.query("SELECT tool, args FROM j.checks")
    assert check["tool"] == other
    assert json.loads(check["args"]) == {"limit": 5, "_empty_pattern": "^Nothing here"}
    program = platform.workflows[collect_id]["steps"][0]["program"]
    assert program["tools"] == ["builtin:data_sql", other]


async def test_export_writes_only_when_the_journal_changed(tmp_path: Path) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    platform.documents[EXPORT] = [
        {"artifact_id": EXPORT, "content": "old", "mime_type": "text/markdown"}
    ]

    first = (await platform.run("journal_export", {"journal": JOURNAL, "target": EXPORT})).emitted
    second = (await platform.run("journal_export", {"journal": JOURNAL, "target": EXPORT})).emitted

    assert first["changed"] is True and second["changed"] is False
    assert second["artifact_id"] == first["artifact_id"]
    assert platform.documents[EXPORT][-1]["content"] == "# Journal\n\nNothing open.\n"
    assert len(platform.documents[EXPORT]) == 2


@pytest.mark.parametrize("edited_between_pieces", [False, True])
async def test_export_of_a_journal_larger_than_one_query_result(
    tmp_path: Path, edited_between_pieces: bool
) -> None:
    store = create_journal(tmp_path / "journal.duckdb")
    store.sql(
        [
            "INSERT INTO j.items SELECT 'rem:' || i, 'reminder', 'Žluťoučký kůň číslo ' || i, "
            f"'lumi', '{OWNER_ACTOR}', 'chat', '{CONVERSATION}', NULL, 'open', 'digest', NULL, "
            "NULL, NULL, NULL, NULL, now(), current_actor(), now(), current_actor(), NULL "
            "FROM range(600) r(i)",
            "INSERT INTO j.events SELECT now(), 'rem:' || i, current_actor(), 'add', NULL "
            "FROM range(600) r(i)",
        ],
        actor="lumi",
        commit="many",
    )
    platform = Platform(tmp_path, {JOURNAL: store}, actor="riker")
    read = platform.tools["builtin:data_sql"]
    reads = 0

    async def read_while_an_item_is_added(**arguments: Any) -> Any:
        nonlocal reads
        reads += 1
        if reads == 2:
            # A new first item shifts every later piece of the text.
            store.sql(
                [
                    "INSERT INTO j.items VALUES ('rem:-', 'reminder', 'Added meanwhile', 'lumi', "
                    f"'{OWNER_ACTOR}', 'chat', '{CONVERSATION}', NULL, 'open', 'digest', NULL, "
                    "NULL, NULL, NULL, NULL, now(), current_actor(), now(), current_actor(), NULL)",
                    "INSERT INTO j.events VALUES (now(), 'rem:-', current_actor(), 'add', NULL)",
                ],
                actor="lumi",
                commit="meanwhile",
            )
        return await read(**arguments)

    if edited_between_pieces:
        platform.tools["builtin:data_sql"] = read_while_an_item_is_added

    result = (await platform.run("journal_export", {"journal": JOURNAL})).emitted

    with duckdb.connect(str(store.path), read_only=True) as connection:
        expected = connection.execute("SELECT markdown FROM v_export_markdown").fetchone()[0]
    assert len(expected.encode()) > 60_000
    [written] = [
        revisions[-1]
        for revisions in platform.documents.values()
        if revisions[-1]["artifact_id"] == result["artifact_id"]
    ]
    assert written["content"] == expected
