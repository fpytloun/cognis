"""Schema for sharing a project agent with project members (migration 213)."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

PROJECT_AGENT_SHARING = ("project_agents", "shared_with_members")


def ensure_project_agent_sharing(connection: Connection) -> None:
    """Add the member-sharing flag to project agent assignments.

    Before it, every assignment shared the agent with all members. Only
    assignments in projects that have members keep that; the others become
    unshared, so adding a member later no longer hands them the agent.
    """

    table, column = PROJECT_AGENT_SHARING
    inspector = cast(Any, inspect(connection))
    if table not in set(inspector.get_table_names()):
        return
    if column in {item["name"] for item in inspector.get_columns(table)}:
        return
    # The column's existence marks the backfill as done, so both commit together.
    # The savepoint opens a real transaction even where pysqlite would run the
    # ALTER in autocommit.
    with connection.begin_nested():
        connection.execute(
            text(f"ALTER TABLE {table} ADD COLUMN {column} BOOLEAN NOT NULL DEFAULT FALSE")
        )
        connection.execute(
            text(
                f"UPDATE {table} SET {column} = TRUE WHERE project_id IN "
                "(SELECT project_id FROM project_grants WHERE revoked_at IS NULL)"
            )
        )
