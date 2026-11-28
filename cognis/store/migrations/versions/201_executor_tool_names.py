"""Keep executor tool names beside the tool catalog.

Routing reads ``executors.observed_tool_names`` instead of decoding the
multi-megabyte ``observed_tools`` catalog on every turn. A trigger clears the
names when a controller release that does not know them rewrites the catalog,
so a rolling upgrade can only cost a catalog read, never stale routing.

Revision ID: 201_executor_tool_names
Revises: 200_step_profile_references
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from cognis.store.executor_tool_names_schema import (
    ensure_executor_observed_tool_names,
    uninstall_executor_observed_tool_names,
)

revision = "201_executor_tool_names"
down_revision = "200_step_profile_references"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Startup bootstrap may already have installed the columns and trigger.
    ensure_executor_observed_tool_names(op.get_bind())


def downgrade() -> None:
    uninstall_executor_observed_tool_names(op.get_bind())
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("executors")}
    for column in ("observed_tool_names_revision", "observed_tool_names"):
        if column in columns:
            op.drop_column("executors", column)
