"""Both schema paths add the lifecycle rule tables and the hold column, keep rows, converge."""

from __future__ import annotations

import importlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from cognis.store.content_lifecycle_rules_schema import ensure_content_lifecycle_rules
from tests.unit.test_schedule_triggers_migration import _engines

MIGRATION = "cognis.store.migrations.versions.211_content_lifecycle_rules"
RULE_COLUMNS = {
    "rule_id": False,
    "level": False,
    "owner_email": True,
    "mode": True,
    "state": False,
    "name": False,
    "position": False,
    "conditions": False,
    "action": False,
    "revision": False,
    "monitor_since": True,
    "created_by": True,
    "created_at": False,
    "updated_by": True,
    "updated_at": False,
}
RUN_COUNTS = (
    "matched",
    "planned",
    "trashed",
    "would_trash",
    "bytes",
    "stored_bytes",
    "skipped_in_use",
    "skipped_held",
    "skipped_not_ready",
    "skipped_changed",
    "failed",
    "capped",
    "regex_timeouts",
    "items_truncated",
    "duration_ms",
)
RUN_COLUMNS = {
    "run_id": False,
    "sweep_id": False,
    "rule_id": False,
    "rule_revision": False,
    "level": False,
    "owner_email": True,
    "state": False,
    "action": False,
    "outcome": False,
    "started_at": False,
    "finished_at": True,
    **dict.fromkeys(RUN_COUNTS, False),
}
ITEM_COLUMNS = {
    "item_id": False,
    "run_id": False,
    "content_kind": False,
    "lineage_id": False,
    "target_id": False,
    "owner_email": True,
    "action": False,
    "outcome": False,
    "reason": True,
    "uses": True,
    "trash_id": True,
    "revision": True,
    "original_bytes": False,
    "created_at": False,
}
INDEXES = {
    "content_lifecycle_rules": {
        "ix_content_lifecycle_rules_scope": ["level", "owner_email", "position"]
    },
    "content_lifecycle_runs": {
        "ix_content_lifecycle_runs_rule": ["rule_id", "started_at"],
        "ix_content_lifecycle_runs_started": ["started_at"],
    },
    "content_lifecycle_run_items": {
        "ix_content_lifecycle_run_items_run": ["run_id", "outcome"],
    },
}
FOREIGN_KEYS = {
    "content_lifecycle_runs": ("content_lifecycle_rules", ["rule_id"]),
    "content_lifecycle_run_items": ("content_lifecycle_runs", ["run_id"]),
}


def _assert_current(conn) -> None:
    inspector = inspect(conn)
    for table in ("artifacts", "deliverables"):
        columns = {column["name"]: column for column in inspector.get_columns(table)}
        hold = columns["retention_hold_until"]
        assert hold["nullable"]
        assert "TIMESTAMP" in str(hold["type"]).upper()
    for table, expected in (
        ("content_lifecycle_rules", RULE_COLUMNS),
        ("content_lifecycle_runs", RUN_COLUMNS),
        ("content_lifecycle_run_items", ITEM_COLUMNS),
    ):
        assert {
            column["name"]: column["nullable"] for column in inspector.get_columns(table)
        } == expected
    assert inspector.get_pk_constraint("content_lifecycle_rules")["constrained_columns"] == [
        "rule_id"
    ]
    for table, (parent, columns) in FOREIGN_KEYS.items():
        (foreign_key,) = inspector.get_foreign_keys(table)
        assert foreign_key["referred_table"] == parent
        assert foreign_key["constrained_columns"] == columns
        assert foreign_key["options"].get("ondelete") == "CASCADE"
    for table, indexes in INDEXES.items():
        found = {index["name"]: index["column_names"] for index in inspector.get_indexes(table)}
        assert found == indexes


def _content(conn) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT 'a', artifact_id, status FROM artifacts "
                "UNION ALL SELECT 'd', deliverable_id, status FROM deliverables ORDER BY 2"
            )
        )
    ]


def _seed_rule(conn) -> None:
    conn.execute(
        text(
            "INSERT INTO content_lifecycle_rules (rule_id, level, owner_email, mode, state, name, "
            "position, conditions, action, revision, monitor_since, created_by, created_at, "
            "updated_by, updated_at) VALUES ('lcr_1', 'user', 'alice@example.com', NULL, "
            '\'monitor\', \'Old images\', 0, \'{"field": "kind", "op": "eq", "value": '
            '"image"}\', \'{"type": "trash_documents"}\', 3, \'2026-12-01 08:00:00+00:00\', '
            "'alice@example.com', '2026-12-01 08:00:00+00:00', 'alice@example.com', "
            "'2026-12-01 08:00:00+00:00')"
        )
    )
    conn.execute(
        text(
            "INSERT INTO content_lifecycle_runs (run_id, sweep_id, rule_id, rule_revision, level, "
            "owner_email, state, action, outcome, started_at, finished_at, matched, planned, "
            "trashed, would_trash, bytes, stored_bytes, skipped_in_use, skipped_held, "
            "skipped_not_ready, skipped_changed, failed, capped, regex_timeouts, "
            "items_truncated, duration_ms) VALUES ('lcrun_1', 'lcs_1', 'lcr_1', 3, 'user', "
            "'alice@example.com', 'monitor', 'trash_documents', 'completed', "
            "'2026-12-02 08:00:00+00:00', '2026-12-02 08:00:01+00:00', 2, 2, 0, 1, 10, 8, 1, 0, "
            "0, 0, 0, 0, 0, 0, 900)"
        )
    )
    conn.execute(
        text(
            "INSERT INTO content_lifecycle_run_items (item_id, run_id, content_kind, lineage_id, "
            "target_id, owner_email, action, outcome, original_bytes, created_at) VALUES "
            "('lcrun_1:000000', 'lcrun_1', 'artifact', 'art_old', 'art_old', "
            "'alice@example.com', 'trash_documents', 'would_trash', 10, "
            "'2026-12-02 08:00:01+00:00')"
        )
    )


def _ledger(conn) -> list[tuple]:
    return [
        *conn.execute(text("SELECT rule_id, revision, state FROM content_lifecycle_rules")),
        *conn.execute(text("SELECT run_id, rule_id, would_trash FROM content_lifecycle_runs")),
        *conn.execute(text("SELECT item_id, run_id, outcome FROM content_lifecycle_run_items")),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_content_lifecycle_rules_migration(tmp_path, backend, upgrade_path):
    schema = f"lifecycle_rules_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)
    migration = importlib.import_module(MIGRATION)

    def upgrade(conn) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def exercise(conn):
        # The previous schema (209) with populated rows.
        conn.execute(
            text(
                "CREATE TABLE artifacts (artifact_id VARCHAR PRIMARY KEY, "
                "status VARCHAR NOT NULL, trash_id VARCHAR, updated_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE deliverables (deliverable_id VARCHAR PRIMARY KEY, "
                "status VARCHAR NOT NULL, trash_id VARCHAR, updated_at TIMESTAMP)"
            )
        )
        conn.execute(text("INSERT INTO artifacts VALUES ('art_old', 'attached', NULL, NULL)"))
        conn.execute(
            text("INSERT INTO deliverables VALUES ('dlv_old', 'trashed', 'trash_1', NULL)")
        )
        seeded = _content(conn)
        if upgrade_path != "alembic":
            ensure_content_lifecycle_rules(conn)
            ensure_content_lifecycle_rules(conn)
        if upgrade_path != "bootstrap":
            upgrade(conn)
            upgrade(conn)
        _assert_current(conn)
        assert _content(conn) == seeded
        assert conn.execute(
            text(
                "SELECT retention_hold_until FROM artifacts UNION ALL "
                "SELECT retention_hold_until FROM deliverables"
            )
        ).all() == [(None,), (None,)]
        # A rule, its run and a held restore survive another bootstrap and migration run.
        _seed_rule(conn)
        conn.execute(
            text("UPDATE artifacts SET retention_hold_until = '2027-01-01 08:00:00+00:00'")
        )
        ledger = _ledger(conn)
        ensure_content_lifecycle_rules(conn)
        upgrade(conn)
        _assert_current(conn)
        assert _ledger(conn) == ledger
        assert conn.execute(
            text("SELECT retention_hold_until IS NOT NULL FROM artifacts")
        ).scalar_one()
        if upgrade_path == "bootstrap":
            return

        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        inspector = inspect(conn)
        assert not {
            "content_lifecycle_rules",
            "content_lifecycle_runs",
            "content_lifecycle_run_items",
        } & set(inspector.get_table_names())
        for table in ("artifacts", "deliverables"):
            assert "retention_hold_until" not in {
                column["name"] for column in inspector.get_columns(table)
            }
        assert _content(conn) == seeded
        ensure_content_lifecycle_rules(conn)
        ensure_content_lifecycle_rules(conn)
        upgrade(conn)
        _assert_current(conn)
        assert _content(conn) == seeded

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
