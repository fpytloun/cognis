"""Portable, idempotent installation of the action audit and sharing fields."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.schema import CreateColumn

from cognis.store import feedback_models  # noqa: F401
from cognis.store.models import Base


def ensure_deliverable_actions(connection: Connection) -> None:
    """Preserve populated grants and sessions while adding action capabilities."""
    for name, column_name in (
        ("document_user_grants", "allow_actions"),
        ("feedback_shares", "allow_actions"),
        ("feedback_guest_sessions", "principal_email"),
    ):
        inspector = sa.inspect(connection)
        if inspector.has_table(name) and column_name not in {
            column["name"] for column in inspector.get_columns(name)
        }:
            column = Base.metadata.tables[name].c[column_name]
            ddl = str(CreateColumn(column).compile(dialect=connection.dialect))
            connection.execute(sa.text(f"ALTER TABLE {name} ADD COLUMN {ddl}"))
    table = Base.metadata.tables["deliverable_action_runs"]
    table.create(connection, checkfirst=True)
    for index in table.indexes:
        index.create(connection, checkfirst=True)
