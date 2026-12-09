"""Contract of the cognis-journal schema, commit guard and export view on DuckDB."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.journal_skill_support import (
    CONVERSATION,
    OWNER_ACTOR,
    SKILL_DIR,
    JournalStore,
    SQLFailure,
    create_journal,
    skill_text,
)

ADD_ITEM = (
    "INSERT INTO j.items VALUES ($id, $kind, 'Reply to the landlord', $agent, $owner, $source, "
    "$ref, NULL, 'open', 'digest', NULL, TIMESTAMPTZ '2026-12-10 08:00:00+00', NULL, NULL, NULL, "
    "now(), current_actor(), now(), current_actor(), NULL)"
)
LOG = "INSERT INTO j.events VALUES (now(), $id, current_actor(), $action, NULL)"


def add(
    store: JournalStore,
    *,
    actor: str,
    agent: str,
    item_id: str = "wait:landlord",
    kind: str = "waiting_for",
    owner: str = OWNER_ACTOR,
    source: str = "chat",
    ref: str | None = CONVERSATION,
    action: str = "add",
) -> None:
    params = {
        "id": item_id,
        "kind": kind,
        "agent": agent,
        "owner": owner,
        "source": source,
        "ref": ref,
        "action": action,
    }
    statements = [ADD_ITEM, LOG] if action else [ADD_ITEM]
    store.sql(statements, params, actor=actor, commit="add")


def snooze(
    store: JournalStore, *, actor: str, item_id: str = "wait:landlord", log: bool = True
) -> None:
    statements = [
        "UPDATE j.items SET state = 'snoozed', next_at = now() + INTERVAL 2 DAY, "
        "updated_at = now(), updated_by = current_actor() WHERE id = $id"
    ]
    if log:
        statements.append(
            "INSERT INTO j.events VALUES (now(), $id, current_actor(), 'snooze', NULL)"
        )
    store.sql(statements, {"id": item_id}, actor=actor, commit="snooze")


@pytest.fixture
def store(tmp_path: Path) -> JournalStore:
    return create_journal(tmp_path / "journal.duckdb", allowed_tools=["manage_schedules"])


def _code(path: Path) -> str:
    """File text without SQL or Python line comments."""
    marker = {".sql": "--", ".py": "#"}.get(path.suffix)
    text = path.read_text(encoding="utf-8")
    if marker:
        text = re.sub(rf"(?m){re.escape(marker)}.*$", "", text)
    return text.upper()


def test_schema_uses_only_types_and_not_null() -> None:
    schema = _code(SKILL_DIR / "schema" / "v2.sql")
    for forbidden in ("PRIMARY KEY", "UNIQUE", "CHECK", "DEFAULT", "REFERENCES"):
        assert not re.search(rf"\b{forbidden}\b", schema), forbidden


def test_shipped_sql_avoids_upserts_and_temp_tables() -> None:
    files = [
        path
        for path in SKILL_DIR.rglob("*")
        if path.suffix in {".sql", ".py", ".json"} and path.is_file()
    ]
    assert files
    for path in files:
        text = _code(path)
        assert "ON CONFLICT" not in text, path
        assert not re.search(r"CREATE\s+(TEMP|TEMPORARY)\s", text), path


def test_handler_writes_own_item(store: JournalStore) -> None:
    add(store, actor="laforge", agent="laforge")

    rows = store.query("SELECT agent_id, created_by, updated_by FROM j.items")
    assert rows == [{"agent_id": "laforge", "created_by": "laforge", "updated_by": "laforge"}]


def test_other_agent_cannot_change_an_item_it_does_not_handle(store: JournalStore) -> None:
    add(store, actor="laforge", agent="laforge")

    with pytest.raises(SQLFailure, match="handled by laforge, not lumi"):
        snooze(store, actor="lumi")


def test_agent_cannot_create_an_item_for_another_agent_without_handoff(
    store: JournalStore,
) -> None:
    with pytest.raises(SQLFailure, match="handled by lumi, not laforge"):
        add(store, actor="laforge", agent="lumi")


def test_handoff_assigns_an_item_to_another_agent(store: JournalStore) -> None:
    add(store, actor="laforge", agent="lumi", action="handoff")

    assert store.query("SELECT agent_id FROM j.items") == [{"agent_id": "lumi"}]


def test_person_may_change_any_item(store: JournalStore) -> None:
    add(store, actor="laforge", agent="laforge")

    snooze(store, actor=OWNER_ACTOR)

    assert store.query("SELECT state, updated_by FROM j.items") == [
        {"state": "snoozed", "updated_by": OWNER_ACTOR}
    ]


def test_collector_writes_other_agents_items_only_for_a_check(store: JournalStore) -> None:
    add(
        store, actor="riker", agent="lumi", item_id="cal:1", source="check:calendar", action="check"
    )

    with pytest.raises(SQLFailure, match="handled by lumi, not riker"):
        add(store, actor="riker", agent="lumi", item_id="rem:2", action="add")


def test_non_collector_cannot_use_check_events_to_write_for_others(store: JournalStore) -> None:
    with pytest.raises(SQLFailure, match="handled by lumi, not laforge"):
        add(store, actor="laforge", agent="lumi", item_id="cal:1", action="check")


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"kind": "todo"}, "unknown kind todo"),
        ({"owner": "user"}, "owner must be user:<email>, agent:<id> or ext:<name>, not user"),
        ({"item_id": "landlord"}, "id needs a prefix"),
        ({"action": None}, "every changed item needs an events row"),
    ],
)
def test_guard_rejects_invalid_items(
    store: JournalStore, change: dict[str, str | None], problem: str
) -> None:
    with pytest.raises(SQLFailure, match=re.escape(problem)):
        add(store, actor="laforge", agent="laforge", **change)  # type: ignore[arg-type]

    assert store.query("SELECT count(*) AS n FROM j.items") == [{"n": 0}]


@pytest.mark.parametrize(
    ("ref", "shown"),
    [(None, "NULL"), ("", "''"), ("ops-room", "'ops-room'"), ("conv_123", "'conv_123'")],
)
def test_guard_rejects_a_chat_item_without_its_conversation(
    store: JournalStore, ref: str | None, shown: str
) -> None:
    problem = f"source chat needs source_ref = the conversation ID (conv_...), not {shown}"

    with pytest.raises(SQLFailure, match=re.escape(problem)):
        add(store, actor="laforge", agent="laforge", ref=ref)

    assert store.query("SELECT count(*) AS n FROM j.items") == [{"n": 0}]


def test_guard_accepts_a_chat_item_with_its_conversation(store: JournalStore) -> None:
    add(store, actor="laforge", agent="laforge", ref=CONVERSATION)

    assert store.query("SELECT source, source_ref FROM j.items") == [
        {"source": "chat", "source_ref": CONVERSATION}
    ]


def test_older_chat_item_without_its_conversation_keeps_being_updated(
    store: JournalStore,
) -> None:
    # Written before the guard knew the rule.
    store.sql(
        [
            "DROP VIEW j.cognis_guard",
            ADD_ITEM,
            LOG,
        ],
        {
            "id": "rem:old",
            "kind": "reminder",
            "agent": "laforge",
            "owner": OWNER_ACTOR,
            "source": "chat",
            "ref": None,
            "action": "add",
        },
        actor="laforge",
        commit="legacy",
    )
    store.sql(skill_text("schema/guard.sql"), actor="setup", commit="guard")

    snooze(store, actor="laforge", item_id="rem:old")
    store.sql(
        [
            "UPDATE j.items SET state = 'dropped', closed_at = now(), updated_at = now(), "
            "updated_by = current_actor() WHERE id = 'rem:old'",
            "INSERT INTO j.events VALUES (now(), 'rem:old', current_actor(), 'drop', NULL)",
        ],
        actor="laforge",
        commit="drop",
    )

    assert store.query("SELECT state FROM j.items") == [{"state": "dropped"}]


def test_guard_rejects_a_second_open_item_for_the_same_source(store: JournalStore) -> None:
    add(
        store,
        actor="riker",
        agent="riker",
        item_id="cal:a",
        source="check:calendar",
        ref="ev1",
        action="check",
    )

    with pytest.raises(SQLFailure, match="cal:a already tracks check:calendar ev1"):
        add(
            store,
            actor="riker",
            agent="riker",
            item_id="cal:b",
            source="check:calendar",
            ref="ev1",
            action="check",
        )


def test_guard_rejects_spoofed_writer_columns(store: JournalStore) -> None:
    with pytest.raises(SQLFailure, match="events: actor must be laforge, not lumi"):
        store.sql(
            "INSERT INTO j.events VALUES (now(), NULL, 'lumi', 'note', NULL)",
            actor="laforge",
            commit="spoof",
        )
    add(store, actor="laforge", agent="laforge")
    with pytest.raises(SQLFailure, match="updated_by must be laforge, not lumi"):
        store.sql(
            [
                "UPDATE j.items SET notes = 'x', updated_at = now(), updated_by = 'lumi'",
                "INSERT INTO j.events VALUES (now(), 'wait:landlord', current_actor(), 'update', NULL)",
            ],
            actor="laforge",
            commit="spoof",
        )


def test_guard_rejects_checks_with_tools_outside_the_allowlist(store: JournalStore) -> None:
    insert = (
        "INSERT INTO j.checks VALUES ($id, NULL, NULL, NULL, NULL, $tool, '{}', 'SELECT 1', false, "
        "60, true, 'riker', NULL, false, NULL, NULL, NULL, 0)"
    )
    store.sql(insert, {"id": "crew-health", "tool": "manage_schedules"}, actor="riker", commit="c")

    with pytest.raises(SQLFailure, match="tool run_shell is not in meta allowed_tools"):
        store.sql(insert, {"id": "shell", "tool": "run_shell"}, actor="riker", commit="c")


def test_rows_written_earlier_do_not_block_unrelated_writes(store: JournalStore) -> None:
    # A row that breaks today's rules, written while no guard existed.
    store.sql(
        [
            "INSERT INTO j.items VALUES ('legacy', 'unknown', 't', 'lumi', 'user', 'chat', NULL, "
            "NULL, 'open', 'digest', NULL, NULL, NULL, NULL, NULL, "
            "TIMESTAMPTZ '2026-01-01 00:00:00+00', 'lumi', TIMESTAMPTZ '2026-01-01 00:00:00+00', "
            "'lumi', NULL)",
            "DROP VIEW j.cognis_guard",
        ],
        actor="lumi",
        commit="legacy",
    )
    store.sql(skill_text("schema/guard.sql"), actor="setup", commit="guard")

    add(store, actor="laforge", agent="laforge")

    assert store.query("SELECT count(*) AS n FROM j.items") == [{"n": 2}]


def test_an_unchanged_batch_publishes_nothing(store: JournalStore) -> None:
    add(store, actor="laforge", agent="laforge")
    head = store.head

    store.sql(
        "UPDATE j.items SET notes = 'x', updated_at = now(), updated_by = current_actor() "
        "WHERE id = 'missing'",
        actor="laforge",
        commit="noop",
    )

    assert store.head == head


def test_export_renders_open_items_per_handler(store: JournalStore) -> None:
    add(store, actor="laforge", agent="laforge")
    add(store, actor="lumi", agent="lumi", item_id="rem:tyres", kind="reminder", owner="ext:Garage")
    store.sql(
        [
            "UPDATE j.items SET state = 'done', closed_at = now(), updated_at = now(), "
            "updated_by = current_actor() WHERE id = 'rem:tyres'",
            "INSERT INTO j.events VALUES (now(), 'rem:tyres', current_actor(), 'close', NULL)",
            "UPDATE j.items SET notes = 'Asked on Monday;\n  waiting.', updated_at = now(), "
            "updated_by = current_actor() WHERE id = 'wait:landlord'",
            "INSERT INTO j.events VALUES (now(), 'wait:landlord', current_actor(), 'update', NULL)",
        ],
        actor=OWNER_ACTOR,
        commit="close",
    )
    expected = (
        "# Journal\n\n## laforge\n\n"
        "- **Reply to the landlord** `wait:landlord` · waiting_for · open · digest · "
        f"{OWNER_ACTOR} · next 2026-12-10 09:00\n"
        "  Asked on Monday; waiting.\n"
    )

    first = store.query("SELECT markdown FROM j.v_export_markdown")
    second = store.query("SELECT markdown FROM j.v_export_markdown")

    assert first == second == [{"markdown": expected}]


def test_export_of_an_empty_journal(store: JournalStore) -> None:
    assert store.query("SELECT markdown FROM j.v_export_markdown") == [
        {"markdown": "# Journal\n\nNothing open.\n"}
    ]
