"""Portable, idempotent bootstrap shared with the lifecycle rules migration (211)."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import TIMESTAMP, inspect, text
from sqlalchemy.engine import Connection

from cognis.store.models import Base

LIFECYCLE_RULE_TABLES = (
    "content_lifecycle_rules",
    "content_lifecycle_runs",
    "content_lifecycle_run_items",
)
HOLD_COLUMN = "retention_hold_until"
HOLD_TABLES = ("artifacts", "deliverables")


def ensure_content_lifecycle_rules(connection: Connection) -> None:
    """Add the hold column to content rows, then the rule, run and run item tables."""
    inspector = cast(Any, inspect(connection))
    tables = set(inspector.get_table_names())
    ddl = TIMESTAMP(timezone=True).compile(dialect=connection.dialect)
    for table in HOLD_TABLES:
        if table not in tables:
            continue
        if HOLD_COLUMN not in {column["name"] for column in inspector.get_columns(table)}:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {HOLD_COLUMN} {ddl}"))
    for name in LIFECYCLE_RULE_TABLES:
        Base.metadata.tables[name].create(connection, checkfirst=True)
