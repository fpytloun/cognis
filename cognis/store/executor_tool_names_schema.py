"""Executor tool names stored beside the catalog, shared by bootstrap and migration 201.

``executors.observed_tool_names`` holds ``executor_observed_tool_names`` of the
``observed_tools`` catalog so routing reads names without decoding the
multi-megabyte catalog. Catalog writers set the names and increment
``observed_tool_names_revision`` in the same UPDATE. A trigger clears the names
and increments the revision when a catalog write leaves the revision unchanged,
which is what a controller release that does not know the column does during a
rolling upgrade. Every catalog write therefore advances the revision, which is
what lets a names repair detect any write since its read. Readers
treat NULL names as "derive from the catalog", so a cleared projection costs a
catalog read, never a wrong answer. The trigger compares integers only: the
database never parses the catalog, whose JSON it may not be able to read back.
"""

from __future__ import annotations

from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from cognis.store.models import ExecutorRow, executor_observed_tool_names

_SQLITE_TRIGGER = "executor_observed_tool_names_stale"


def ensure_executor_observed_tool_names(connection: Connection) -> None:
    """Install the columns and trigger, then derive names for stored catalogs."""

    inspector = sa.inspect(connection)
    if not inspector.has_table("executors"):
        return  # create_all creates the table; bootstrap calls this again after it
    columns = {column["name"] for column in inspector.get_columns("executors")}
    if "observed_tool_names" not in columns:
        connection.execute(sa.text("ALTER TABLE executors ADD COLUMN observed_tool_names JSON"))
    if "observed_tool_names_revision" not in columns:
        connection.execute(
            sa.text(
                "ALTER TABLE executors ADD COLUMN observed_tool_names_revision "
                "INTEGER NOT NULL DEFAULT 0"
            )
        )
    if connection.dialect.name == "postgresql":
        connection.execute(
            sa.text(
                "CREATE OR REPLACE FUNCTION executor_observed_tool_names_v1() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.observed_tool_names_revision = OLD.observed_tool_names_revision THEN "
                "NEW.observed_tool_names := NULL; "
                "NEW.observed_tool_names_revision := OLD.observed_tool_names_revision + 1; "
                "END IF; RETURN NEW; END $$"
            )
        )
        connection.execute(
            sa.text(
                "CREATE OR REPLACE TRIGGER executor_observed_tool_names "
                "BEFORE UPDATE OF observed_tools ON executors "
                "FOR EACH ROW EXECUTE FUNCTION executor_observed_tool_names_v1()"
            )
        )
    else:
        # Never dropped and recreated: a previous-release writer could commit a
        # catalog in between and leave names that no longer match it. A changed
        # body needs a new trigger name.
        connection.execute(
            sa.text(
                f"CREATE TRIGGER IF NOT EXISTS {_SQLITE_TRIGGER} "
                "AFTER UPDATE OF observed_tools ON executors "
                "WHEN NEW.observed_tool_names_revision = OLD.observed_tool_names_revision "
                "BEGIN UPDATE executors SET observed_tool_names = NULL, "
                "observed_tool_names_revision = OLD.observed_tool_names_revision + 1 "
                "WHERE executor_id = NEW.executor_id; END"
            )
        )
    table = cast(Any, ExecutorRow.__table__)
    # One catalog at a time: catalogs reach megabytes each.
    pending = connection.scalars(
        sa.select(table.c.executor_id).where(
            table.c.observed_tool_names.is_(None), table.c.observed_tools.is_not(None)
        )
    ).all()
    for executor_id in pending:
        # Same guard as queries.repair_executor_observed_tool_names: on
        # PostgreSQL the lock holds back a previous-release controller that may
        # still rewrite this catalog during the upgrade; the revision and NULL
        # checks keep a catalog written in between from getting these names.
        read = connection.execute(
            sa.select(table.c.observed_tools, table.c.observed_tool_names_revision)
            .where(table.c.executor_id == executor_id)
            .with_for_update()
        ).one_or_none()
        if read is None:
            continue
        catalog, revision = read
        names = executor_observed_tool_names(catalog)
        if names is not None:
            # Names only: the trigger watches the catalog, and raw SQL leaves
            # updated_at, the configuration compare-and-swap token, unchanged.
            connection.execute(
                sa.update(table)
                .where(
                    table.c.executor_id == executor_id,
                    table.c.observed_tool_names.is_(None),
                    table.c.observed_tool_names_revision == revision,
                )
                .values(observed_tool_names=names, updated_at=table.c.updated_at)
            )


def uninstall_executor_observed_tool_names(connection: Connection) -> None:
    """Remove the trigger before the columns are dropped on downgrade."""

    if connection.dialect.name == "postgresql":
        connection.execute(
            sa.text("DROP TRIGGER IF EXISTS executor_observed_tool_names ON executors")
        )
        connection.execute(sa.text("DROP FUNCTION IF EXISTS executor_observed_tool_names_v1()"))
        return
    connection.execute(sa.text(f"DROP TRIGGER IF EXISTS {_SQLITE_TRIGGER}"))
