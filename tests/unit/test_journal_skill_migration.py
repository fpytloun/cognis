"""journal_migrate on synthetic v1 journals."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from tests.unit.journal_skill_support import (
    OWNER,
    OWNER_ACTOR,
    JournalStore,
    ToolExecutionError,
    data_sql_tool,
    run_program,
    skill_text,
)

JOURNAL = "art_" + "c" * 32
ASSETS = [
    "schema/v2.sql",
    "schema/guard.sql",
    "schema/export.sql",
    "schema/notice.sql",
    "schema/migrations/1_to_2.sql",
]

V1_SCHEMA = """
CREATE TABLE j.items (
  id VARCHAR PRIMARY KEY, kind VARCHAR NOT NULL, title VARCHAR NOT NULL,
  agent_id VARCHAR NOT NULL, owner VARCHAR, source VARCHAR, source_ref VARCHAR,
  fingerprint VARCHAR, state VARCHAR NOT NULL DEFAULT 'open',
  urgency VARCHAR NOT NULL DEFAULT 'digest', due_at TIMESTAMPTZ, next_at TIMESTAMPTZ,
  dlv_id VARCHAR, data JSON, notes VARCHAR,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  closed_at TIMESTAMPTZ, seen_at TIMESTAMPTZ);
CREATE TABLE j.events (ts TIMESTAMPTZ NOT NULL DEFAULT now(), item_id VARCHAR,
  agent_id VARCHAR NOT NULL, action VARCHAR NOT NULL, detail VARCHAR);
CREATE TABLE j.checks (id VARCHAR PRIMARY KEY, enabled BOOLEAN NOT NULL DEFAULT true,
  description VARCHAR NOT NULL, tool VARCHAR NOT NULL, args JSON NOT NULL,
  transform_sql VARCHAR NOT NULL, interval_minutes INTEGER NOT NULL DEFAULT 30,
  agent_id VARCHAR NOT NULL, last_run_at TIMESTAMPTZ, last_status VARCHAR, item_id VARCHAR,
  one_shot BOOLEAN DEFAULT false, expires_at TIMESTAMPTZ);
CREATE TABLE j.notify_log (ts TIMESTAMPTZ NOT NULL DEFAULT now(), item_id VARCHAR,
  channel VARCHAR NOT NULL, urgency VARCHAR NOT NULL, dlv_id VARCHAR);
CREATE TABLE j.meta (key VARCHAR PRIMARY KEY, value VARCHAR);
INSERT INTO j.meta VALUES ('schema_version', '1'), ('timezone', 'Europe/Prague'),
  ('quiet_hours', '22-7'), ('immediate_daily_cap', '3'), ('todoist_cursor', 'cursor-7');
INSERT INTO j.items (id, kind, title, agent_id, owner, source, source_ref, state, urgency,
  created_at, updated_at, closed_at, seen_at) VALUES
  ('wait:quote', 'waiting_for', 'Quote from the plumber', 'laforge', 'Plumber', 'chat', NULL,
   'open', 'digest', '2026-11-01 10:00:00+00', '2026-11-02 10:00:00+00', NULL, NULL),
  ('rem:tyres', 'reminder', 'Change tyres', 'user', 'user', 'chat', NULL, 'open', 'digest',
   '2026-11-01 10:00:00+00', '2026-11-01 10:00:00+00', NULL, NULL),
  ('cal:ev1', 'event', 'Dentist', 'lumi', 'user', 'check:calendar', 'ev1', 'done', 'digest',
   '2026-11-01 10:00:00+00', '2026-11-03 10:00:00+00', NULL, '2026-11-02 10:00:00+00'),
  ('health:x', 'crew_health', 'Backup fails', 'riker', 'laforge', 'check:crew-health', 'x',
   'open', 'digest', '2026-11-01 10:00:00+00', '2026-11-01 10:00:00+00', NULL, NULL);
INSERT INTO j.events VALUES
  ('2026-11-01 10:00:00+00', 'wait:quote', 'riker', 'add', NULL),
  ('2026-11-02 10:00:00+00', 'wait:quote', 'laforge', 'update', NULL),
  ('2026-11-03 10:00:00+00', 'cal:ev1', 'system', 'check_error', NULL),
  ('2026-11-03 11:00:00+00', NULL, 'system', 'check_error', 'calendar: timeout');
INSERT INTO j.checks (id, enabled, description, tool, args, transform_sql, interval_minutes,
  agent_id) VALUES
  ('calendar', true, 'Calendar', 'calendar_events', '{}',
   'SELECT ''cal:x'' AS id FROM raw WHERE false', 30, 'lumi'),
  ('old', false, 'Old check', 'retired_tool', '{}', 'SELECT 1 WHERE false', 60, 'riker');
INSERT INTO j.notify_log VALUES ('2026-11-02 08:00:00+00', 'rem:tyres', 'daily_brief',
  'digest', NULL);
"""

V1_CHAT = """
ALTER TABLE j.checks ADD COLUMN snapshot BOOLEAN;
UPDATE j.checks SET snapshot = true WHERE id = 'calendar';
CREATE TABLE j.chat_rooms (room_id VARCHAR NOT NULL, name VARCHAR, policy VARCHAR NOT NULL,
  note VARCHAR, updated_at TIMESTAMPTZ);
CREATE TABLE j.chat_cursor (room_id VARCHAR NOT NULL, last_time TIMESTAMPTZ NOT NULL);
INSERT INTO j.chat_rooms VALUES ('!a:example.org', 'Family', 'mentions', 'busy', NULL),
  ('!b:example.org', NULL, 'exclude', NULL, NULL);
INSERT INTO j.chat_cursor VALUES ('!a:example.org', '2026-12-01 09:30:00+00');
"""


def v1_journal(path: Path, *, chat: bool) -> JournalStore:
    connection = duckdb.connect()
    connection.execute(f"ATTACH '{path}' AS j")
    for statement in connection.extract_statements(V1_SCHEMA + (V1_CHAT if chat else "")):
        connection.execute(statement)
    connection.close()
    return JournalStore(path)


def migrate_inputs(**extra: Any) -> dict[str, Any]:
    return {
        "journal": JOURNAL,
        "owner_email": OWNER,
        "agents": ["riker", "laforge", "lumi"],
        "primary_agent": "riker",
        "_assets": {name: skill_text(name) for name in ASSETS},
        **extra,
    }


async def migrate(store: JournalStore, **extra: Any) -> Any:
    run = await run_program(
        "tools/journal_migrate.cognis.py",
        migrate_inputs(**extra),
        {"data_sql": data_sql_tool({JOURNAL: store}, actor="riker")},
    )
    return run.emitted


def counts(store: JournalStore) -> list[dict[str, Any]]:
    return store.query("SELECT kind, state, count(*) AS n FROM j.items GROUP BY ALL ORDER BY ALL")


@pytest.mark.parametrize("chat", [True, False])
async def test_migration_keeps_items_and_maps_owners(tmp_path: Path, chat: bool) -> None:
    store = v1_journal(tmp_path / "journal.duckdb", chat=chat)
    before = counts(store)
    head = store.head

    result = await migrate(store, expected_head=head)

    assert result["applied"] is True and result["head"] == head
    assert store.publications == ["journal schema 1 -> 2"]
    assert counts(store) == before
    assert store.query(
        "SELECT id, agent_id, owner, created_by, updated_by, closed_at IS NOT NULL AS closed "
        "FROM j.items ORDER BY id"
    ) == [
        {
            "id": "cal:ev1",
            "agent_id": "lumi",
            "owner": OWNER_ACTOR,
            "created_by": "lumi",
            "updated_by": "lumi",
            "closed": True,
        },
        {
            "id": "health:x",
            "agent_id": "riker",
            "owner": "agent:laforge",
            "created_by": "riker",
            "updated_by": "riker",
            "closed": False,
        },
        {
            "id": "rem:tyres",
            "agent_id": "riker",
            "owner": OWNER_ACTOR,
            "created_by": OWNER_ACTOR,
            "updated_by": OWNER_ACTOR,
            "closed": False,
        },
        {
            "id": "wait:quote",
            "agent_id": "laforge",
            "owner": "ext:Plumber",
            "created_by": "riker",
            "updated_by": "laforge",
            "closed": False,
        },
    ]
    columns = store.query(
        "SELECT list(column_name ORDER BY column_name) AS c FROM information_schema.columns "
        "WHERE table_catalog = 'j' AND table_name = 'items'"
    )[0]["c"]
    assert "seen_at" not in columns and "created_by" in columns
    tables = store.query(
        "SELECT list(table_name ORDER BY table_name) AS t FROM information_schema.tables "
        "WHERE table_catalog = 'j'"
    )[0]["t"]
    assert tables == [
        "checks",
        "cognis_guard",
        "cursors",
        "events",
        "items",
        "meta",
        "notify_log",
        "source_rules",
        "v_export_markdown",
        "v_notice",
    ]
    meta = {row["key"]: row["value"] for row in store.query("SELECT key, value FROM j.meta")}
    assert meta["schema_version"] == "2"
    assert meta["owner"] == OWNER_ACTOR and meta["collector"] == "riker"
    assert meta["allowed_tools"] == '["calendar_events"]'
    assert "todoist_cursor" not in meta and meta["immediate_daily_cap"] == "3"
    expected_cursors = [{"source": "todoist", "key": "activity", "value": "cursor-7"}]
    if chat:
        expected_cursors.insert(
            0, {"source": "matrix", "key": "!a:example.org", "value": "2026-12-01T09:30:00Z"}
        )
        assert store.query("SELECT key, policy, note FROM j.source_rules ORDER BY key") == [
            {"key": "!a:example.org", "policy": "mentions", "note": "Family - busy"},
            {"key": "!b:example.org", "policy": "exclude", "note": None},
        ]
    assert (
        store.query("SELECT source, key, value FROM j.cursors ORDER BY source, key")
        == expected_cursors
    )
    assert store.query("SELECT id, snapshot, consecutive_failures FROM j.checks ORDER BY id") == [
        {"id": "calendar", "snapshot": chat, "consecutive_failures": 0},
        {"id": "old", "snapshot": False, "consecutive_failures": 0},
    ]


async def test_migrated_journal_accepts_guarded_writes(tmp_path: Path) -> None:
    store = v1_journal(tmp_path / "journal.duckdb", chat=True)
    await migrate(store)

    store.sql(
        [
            "UPDATE j.items SET state = 'done', closed_at = now(), updated_at = now(), "
            "updated_by = current_actor() WHERE id = 'wait:quote'",
            "INSERT INTO j.events VALUES (now(), 'wait:quote', current_actor(), 'close', NULL)",
        ],
        actor="laforge",
        commit="close",
    )

    assert store.query("SELECT state FROM j.items WHERE id = 'wait:quote'") == [{"state": "done"}]


async def test_dry_run_reports_without_publishing(tmp_path: Path) -> None:
    store = v1_journal(tmp_path / "journal.duckdb", chat=True)
    head = store.head

    result = await migrate(store, dry_run=True)

    assert result["applied"] is False and store.head == head
    assert result["report"]["checks"] == 2 and result["report"]["cursors"] == 2
    assert store.query("SELECT value FROM j.meta WHERE key = 'schema_version'") == [{"value": "1"}]


async def test_migration_refuses_a_moved_head(tmp_path: Path) -> None:
    store = v1_journal(tmp_path / "journal.duckdb", chat=False)

    with pytest.raises(RuntimeError, match="not the expected"):
        await migrate(store, expected_head="art_" + "f" * 32)

    assert store.publications == []


async def test_second_migration_is_a_no_op(tmp_path: Path) -> None:
    store = v1_journal(tmp_path / "journal.duckdb", chat=False)
    await migrate(store)
    head = store.head

    result = await migrate(store)

    assert result == {"from_version": "2", "to_version": "2", "applied": False, "head": head}


async def test_count_guard_aborts_a_migration_that_loses_items(tmp_path: Path) -> None:
    store = v1_journal(tmp_path / "journal.duckdb", chat=False)
    lossy = skill_text("schema/migrations/1_to_2.sql").replace(
        ") w ON w.item_id = i.id;", ") w ON w.item_id = i.id WHERE i.state <> 'done';"
    )
    assert lossy != skill_text("schema/migrations/1_to_2.sql")
    inputs = migrate_inputs()
    inputs["_assets"]["schema/migrations/1_to_2.sql"] = lossy

    with pytest.raises(ToolExecutionError, match="migration changed item counts"):
        await run_program(
            "tools/journal_migrate.cognis.py",
            inputs,
            {"data_sql": data_sql_tool({JOURNAL: store}, actor="riker")},
        )

    assert store.publications == []
    assert store.query("SELECT value FROM j.meta WHERE key = 'schema_version'") == [{"value": "1"}]
