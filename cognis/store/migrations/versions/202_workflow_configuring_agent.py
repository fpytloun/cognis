"""Record which agent configured a task's or schedule's origin.

Audit only: a task or schedule that an agent created or changed names that
agent. Existing rows stay NULL; nothing is inferred.

Revision ID: 202_workflow_configuring_agent
Revises: 201_executor_tool_names
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "202_workflow_configuring_agent"
down_revision = "201_executor_tool_names"
branch_labels = None
depends_on = None

_TABLES = ("tasks", "schedules")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in _TABLES:
        # Startup bootstrap may already have added the column.
        if "configured_by_agent_id" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("configured_by_agent_id", sa.String(), nullable=True))


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "configured_by_agent_id")
