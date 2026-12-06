"""Both schema paths add the Trash columns and tables, keep rows, and converge."""

from __future__ import annotations

import importlib
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from cognis.store.content_trash_schema import (
    CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY,
    CHAT_ATTACHMENTS_BACKFILLED_KEY,
    ensure_chat_attachments,
    ensure_content_trash,
    ensure_trash_chat_flag,
    mark_chat_attachments_backfilled_if_new,
)
from tests.unit.test_schedule_triggers_migration import _engines

MIGRATION = "cognis.store.migrations.versions.208_content_trash"
ADDED = {
    "artifacts": {"trash_id", "pre_trash_status"},
    "deliverables": {"trash_id", "pre_trash_status", "references_version"},
    "video_jobs": {"input_artifact_ids"},
}
TRASH_COLUMNS = {
    "trash_id": False,
    "kind": False,
    "lineage_id": False,
    "scope": False,
    "owner_email": False,
    "project_id": True,
    "title": True,
    "item_count": False,
    "original_bytes": False,
    "stored_bytes": True,
    "actor_kind": False,
    "actor_email": True,
    "actor_agent_id": True,
    "rule_id": True,
    "run_id": True,
    "reason": True,
    # Migration 210; tables created from the current model have it from the start.
    "chat_attachments_allowed": False,
    "state": False,
    "trashed_at": False,
    "purge_after": False,
    "restored_at": True,
    "restored_by": True,
    "purged_at": True,
    "object_keys": False,
}
REFERENCE_COLUMNS = {
    "reference_id": False,
    "source_kind": False,
    "source_id": False,
    "source_lineage_id": False,
    "ref_kind": False,
    "target_kind": False,
    "target_id": True,
    "target_lineage_id": True,
    "target_owner": True,
    "target_purpose": True,
    "extractor_version": False,
    "created_at": False,
}
INDEXES = {
    "artifacts": {"ix_artifacts_trash_id": ["trash_id"]},
    "deliverables": {"ix_deliverables_trash_id": ["trash_id"]},
    "content_trash": {
        "ix_content_trash_state_purge": ["state", "purge_after"],
        "ix_content_trash_owner": ["owner_email", "state", "trashed_at"],
        "ix_content_trash_project": ["project_id", "state"],
        "ix_content_trash_lineage": ["kind", "lineage_id"],
    },
    "content_references": {
        "ix_content_references_target": ["target_id"],
        "ix_content_references_target_lineage": ["target_lineage_id"],
        "ix_content_references_purpose": ["target_owner", "target_purpose"],
        "ix_content_references_source": ["source_id"],
    },
}


def _assert_current(conn) -> None:
    inspector = inspect(conn)
    for table, added in ADDED.items():
        columns = {column["name"]: column for column in inspector.get_columns(table)}
        assert added <= set(columns)
        assert all(columns[name]["nullable"] for name in added)
    for table, expected in (
        ("content_trash", TRASH_COLUMNS),
        ("content_references", REFERENCE_COLUMNS),
    ):
        assert {
            column["name"]: column["nullable"] for column in inspector.get_columns(table)
        } == expected
    assert inspector.get_pk_constraint("content_trash")["constrained_columns"] == ["trash_id"]
    assert inspector.get_pk_constraint("content_references")["constrained_columns"] == [
        "reference_id"
    ]
    (foreign_key,) = inspector.get_foreign_keys("content_references")
    assert foreign_key["referred_table"] == "deliverables"
    assert foreign_key["constrained_columns"] == ["source_id"]
    assert foreign_key["options"].get("ondelete") == "CASCADE"
    for table, indexes in INDEXES.items():
        found = {index["name"]: index["column_names"] for index in inspector.get_indexes(table)}
        for name, columns in indexes.items():
            assert found[name] == columns


def _rows(conn) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT 'a', artifact_id, status FROM artifacts "
                "UNION ALL SELECT 'd', deliverable_id, status FROM deliverables "
                "UNION ALL SELECT 'v', job_id, status FROM video_jobs ORDER BY 2"
            )
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_content_trash_migration(tmp_path, backend, upgrade_path):
    schema = f"content_trash_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)
    migration = importlib.import_module(MIGRATION)

    def upgrade(conn) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def exercise(conn):
        # The previous schema (207) with populated rows.
        conn.execute(
            text(
                "CREATE TABLE artifacts (artifact_id VARCHAR PRIMARY KEY, "
                "status VARCHAR NOT NULL, updated_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE deliverables (deliverable_id VARCHAR PRIMARY KEY, "
                "status VARCHAR NOT NULL, updated_at TIMESTAMP)"
            )
        )
        conn.execute(
            text("CREATE TABLE video_jobs (job_id VARCHAR PRIMARY KEY, status VARCHAR NOT NULL)")
        )
        conn.execute(text("INSERT INTO video_jobs VALUES ('vjob_old', 'queued')"))
        conn.execute(text("INSERT INTO artifacts VALUES ('art_old', 'attached', NULL)"))
        conn.execute(text("INSERT INTO deliverables VALUES ('dlv_old', 'delivered', NULL)"))
        seeded = _rows(conn)
        if upgrade_path != "alembic":
            ensure_content_trash(conn)
            ensure_content_trash(conn)
        if upgrade_path != "bootstrap":
            upgrade(conn)
            upgrade(conn)
        _assert_current(conn)
        assert _rows(conn) == seeded
        assert conn.execute(text("SELECT references_version FROM deliverables")).all() == [(None,)]
        # A running job from before the index has unknown inputs until indexed.
        assert conn.execute(text("SELECT input_artifact_ids FROM video_jobs")).all() == [(None,)]
        # A document in Trash survives another bootstrap and migration run.
        conn.execute(
            text(
                "UPDATE deliverables SET status = 'trashed', pre_trash_status = 'delivered', "
                "trash_id = 'trash_1', references_version = 1"
            )
        )
        conn.execute(
            text(
                "INSERT INTO content_trash (trash_id, kind, lineage_id, scope, owner_email, "
                "item_count, original_bytes, actor_kind, state, trashed_at, purge_after, "
                "object_keys) VALUES ('trash_1', 'deliverable', 'dlv_old', 'document', "
                "'alice@example.com', 1, 10, 'person', 'trashed', '2026-12-01 08:00:00+00:00', "
                "'2026-12-08 08:00:00+00:00', '[]')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO content_references (reference_id, source_kind, source_id, "
                "source_lineage_id, ref_kind, target_kind, target_id, extractor_version, "
                "created_at) VALUES ('cref_1', 'deliverable', 'dlv_old', 'dlv_old', 'media', "
                "'artifact', 'art_old', 1, '2026-12-01 08:00:00+00:00')"
            )
        )
        ensure_content_trash(conn)
        upgrade(conn)
        assert conn.execute(text("SELECT status, trash_id FROM deliverables")).one() == (
            "trashed",
            "trash_1",
        )
        assert conn.execute(text("SELECT state FROM content_trash")).scalar_one() == "trashed"
        assert conn.execute(text("SELECT target_id FROM content_references")).scalar_one() == (
            "art_old"
        )
        if upgrade_path == "bootstrap":
            return

        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        inspector = inspect(conn)
        assert not {"content_trash", "content_references"} & set(inspector.get_table_names())
        for table, added in ADDED.items():
            assert not added & {column["name"] for column in inspector.get_columns(table)}
        # An earlier release has no Trash: the document is given back, not stranded.
        assert _rows(conn) == seeded
        ensure_content_trash(conn)
        ensure_content_trash(conn)
        upgrade(conn)
        _assert_current(conn)
        assert _rows(conn) == seeded

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
async def test_chat_attachments_migration(tmp_path, backend, upgrade_path):
    schema = f"chat_attachments_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)
    migration = importlib.import_module("cognis.store.migrations.versions.209_chat_attachments")

    def upgrade(conn) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def exercise(conn):
        # The tables it refers to, as in the previous schema (208), with rows.
        conn.execute(text("CREATE TABLE conversations (conversation_id VARCHAR PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE artifacts (artifact_id VARCHAR PRIMARY KEY)"))
        conn.execute(text("INSERT INTO conversations VALUES ('conv_1')"))
        conn.execute(text("INSERT INTO artifacts VALUES ('art_1')"))
        for _ in range(2):
            if upgrade_path != "alembic":
                ensure_chat_attachments(conn)
            if upgrade_path != "bootstrap":
                upgrade(conn)
        inspector = inspect(conn)
        assert {
            column["name"]: column["nullable"]
            for column in inspector.get_columns("chat_attachments")
        } == {"conversation_id": False, "artifact_id": False, "created_at": False}
        assert inspector.get_pk_constraint("chat_attachments")["constrained_columns"] == [
            "conversation_id",
            "artifact_id",
        ]
        foreign_keys = {
            key["referred_table"]: (key["constrained_columns"], key["options"].get("ondelete"))
            for key in inspector.get_foreign_keys("chat_attachments")
        }
        assert foreign_keys == {
            "conversations": (["conversation_id"], "CASCADE"),
            "artifacts": (["artifact_id"], "CASCADE"),
        }
        assert {
            index["name"]: index["column_names"]
            for index in inspector.get_indexes("chat_attachments")
        } == {"ix_chat_attachments_artifact": ["artifact_id"]}
        conn.execute(
            text(
                "INSERT INTO chat_attachments VALUES ('conv_1', 'art_1', "
                "'2026-12-01 08:00:00+00:00')"
            )
        )
        ensure_chat_attachments(conn)
        if upgrade_path != "bootstrap":
            upgrade(conn)
        assert conn.execute(text("SELECT artifact_id FROM chat_attachments")).scalar_one() == (
            "art_1"
        )
        if upgrade_path == "bootstrap":
            return
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        assert "chat_attachments" not in inspect(conn).get_table_names()
        upgrade(conn)
        assert "chat_attachments" in inspect(conn).get_table_names()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("upgrade_path", ["bootstrap", "alembic", "bootstrap_then_alembic"])
@pytest.mark.parametrize("chats", [True, False], ids=["upgraded", "new"])
async def test_trash_chat_flag_migration(tmp_path, backend, upgrade_path, chats):
    schema = f"trash_chat_flag_{uuid.uuid4().hex}"
    admin, engine = await _engines(tmp_path, backend, schema)
    migration = importlib.import_module("cognis.store.migrations.versions.210_trash_chat_flag")

    def upgrade(conn) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def flags(conn) -> dict[str, bool]:
        rows = conn.execute(
            text("SELECT trash_id, chat_attachments_allowed FROM content_trash ORDER BY trash_id")
        )
        return {trash_id: bool(flag) for trash_id, flag in rows}

    def settings(conn) -> set[str]:
        return set(conn.execute(text("SELECT key FROM settings")).scalars())

    def exercise(conn):
        # The previous schema (209): an entry, the settings, maybe chats.
        conn.execute(text("CREATE TABLE content_trash (trash_id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO content_trash VALUES ('trash_before')"))
        conn.execute(text("CREATE TABLE conversations (conversation_id VARCHAR PRIMARY KEY)"))
        conn.execute(
            text(
                "CREATE TABLE settings (key VARCHAR PRIMARY KEY, value JSON NOT NULL, "
                "category VARCHAR NOT NULL, updated_by VARCHAR, "
                "updated_at TIMESTAMP WITH TIME ZONE NOT NULL)"
            )
        )
        if chats:
            conn.execute(text("INSERT INTO conversations VALUES ('conv_1')"))
        for _ in range(2):
            if upgrade_path != "alembic":
                ensure_trash_chat_flag(conn)
                mark_chat_attachments_backfilled_if_new(conn)
            if upgrade_path != "bootstrap":
                upgrade(conn)
        # Only a database without chats needs no backfill, in either schema mode.
        assert settings(conn) == (set() if chats else {CHAT_ATTACHMENTS_BACKFILLED_KEY})
        column = next(
            item
            for item in inspect(conn).get_columns("content_trash")
            if item["name"] == "chat_attachments_allowed"
        )
        assert column["nullable"] is False
        # Earlier entries, and entries written without the flag, are not Q14 deletes.
        conn.execute(text("INSERT INTO content_trash (trash_id) VALUES ('trash_after')"))
        assert flags(conn) == {"trash_after": False, "trash_before": False}
        if upgrade_path == "bootstrap":
            return
        # A completed backfill (with chats) and the place of a later, interrupted run.
        missing = {CHAT_ATTACHMENTS_BACKFILLED_KEY, CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY}
        for key in sorted(missing - settings(conn)):
            conn.execute(
                text(
                    "INSERT INTO settings (key, value, category, updated_at) "
                    "VALUES (:key, '\"x\"', 'internal', CURRENT_TIMESTAMP)"
                ).bindparams(key=key)
            )
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        columns = {item["name"] for item in inspect(conn).get_columns("content_trash")}
        assert "chat_attachments_allowed" not in columns
        # The earlier release does not record forks: chats must be read again.
        assert settings(conn) == set()
        upgrade(conn)
        assert flags(conn) == {"trash_after": False, "trash_before": False}
        assert settings(conn) == (set() if chats else {CHAT_ATTACHMENTS_BACKFILLED_KEY})

    try:
        async with engine.begin() as conn:
            await conn.run_sync(exercise)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()
