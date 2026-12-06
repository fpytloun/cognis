"""Portable, idempotent bootstrap shared with the content Trash migration (208)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy import inspect, text
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from cognis.store.models import Base, Setting

CONTENT_TRASH_TABLES = ("content_trash", "content_references")
TRASH_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "artifacts": (("trash_id", "VARCHAR"), ("pre_trash_status", "VARCHAR")),
    "deliverables": (
        ("trash_id", "VARCHAR"),
        ("pre_trash_status", "VARCHAR"),
        ("references_version", "INTEGER"),
    ),
}
TRASH_INDEXES = {"artifacts": "ix_artifacts_trash_id", "deliverables": "ix_deliverables_trash_id"}
# Inputs of video jobs, protected from Trash while the job runs.
VIDEO_INPUT_COLUMN = ("video_jobs", "input_artifact_ids", "JSON")


def ensure_content_trash(connection: Connection) -> None:
    """Add the Trash columns and indexes, then the Trash and reference tables."""
    inspector = cast(Any, inspect(connection))
    tables = set(inspector.get_table_names())
    for table, columns in TRASH_COLUMNS.items():
        if table not in tables:
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, ddl in columns:
            if name not in existing:
                connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        index_name = TRASH_INDEXES[table]
        if index_name not in {index["name"] for index in inspector.get_indexes(table)}:
            index = next(
                index for index in Base.metadata.tables[table].indexes if index.name == index_name
            )
            index.create(connection)
    table, name, ddl = VIDEO_INPUT_COLUMN
    if table in tables and name not in {column["name"] for column in inspector.get_columns(table)}:
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    for name in CONTENT_TRASH_TABLES:
        Base.metadata.tables[name].create(connection, checkfirst=True)


CHAT_ATTACHMENTS_TABLE = "chat_attachments"
# When the chat attachments backfill first completed: every chat a file was
# attached to before migration 209 is recorded in ``chat_attachments`` since.
CHAT_ATTACHMENTS_BACKFILLED_KEY = "internal.chat_attachments_backfilled_at"
# The last conversation an interrupted backfill read without a failure.
CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY = "internal.chat_attachments_backfill_cursor"


def ensure_chat_attachments(connection: Connection) -> None:
    """Add the table of chats each file was attached to (migration 209)."""
    Base.metadata.tables[CHAT_ATTACHMENTS_TABLE].create(connection, checkfirst=True)


# A Trash entry's explicit chat-attachment delete (decision Q14), migration 210.
TRASH_CHAT_FLAG = ("content_trash", "chat_attachments_allowed")


def ensure_trash_chat_flag(connection: Connection) -> None:
    """Add the Q14 flag to Trash entries; existing entries are not Q14 deletes.

    No release before 210 called Trash with that exception, so every existing
    entry keeps its chats checked at purge.
    """
    table, column = TRASH_CHAT_FLAG
    inspector = cast(Any, inspect(connection))
    if table not in set(inspector.get_table_names()):
        return
    if column not in {item["name"] for item in inspector.get_columns(table)}:
        connection.execute(
            text(f"ALTER TABLE {table} ADD COLUMN {column} BOOLEAN NOT NULL DEFAULT FALSE")
        )


def mark_chat_attachments_backfilled_if_new(connection: Connection) -> None:
    """A database without conversations has no earlier chat attachments to backfill.

    Bootstrap of a new installation marks the backfill complete, so deleting files
    never waits for a command nobody needs to run. Any conversation, deleted ones
    included, leaves the marker to the backfill.
    """
    if connection.execute(text("SELECT 1 FROM conversations LIMIT 1")).first() is not None:
        return
    insert = postgresql_insert if connection.dialect.name == "postgresql" else sqlite_insert
    now = datetime.now(UTC)
    connection.execute(
        insert(cast(sa.Table, Setting.__table__))
        .values(
            key=CHAT_ATTACHMENTS_BACKFILLED_KEY,
            value=now.isoformat(),
            category="internal",
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["key"])
    )
