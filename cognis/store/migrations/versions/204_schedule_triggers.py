"""Persist schedule artifact triggers and the pending re-check.

Revision ID: 204_schedule_triggers
Revises: 203_schedule_precheck
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "204_schedule_triggers"
down_revision = "203_schedule_precheck"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("schedules")}
    if "trigger_lineages" not in columns:
        op.add_column("schedules", sa.Column("trigger_lineages", sa.JSON(), nullable=True))
    if "recheck_requested_at" not in columns:
        op.add_column(
            "schedules",
            sa.Column("recheck_requested_at", sa.TIMESTAMP(timezone=True), nullable=True),
        )


def downgrade() -> None:
    # Older releases know no trigger-only schedules: keep them, disabled, as a
    # type they can read.
    op.execute(
        sa.text(
            "UPDATE schedules SET schedule_type = 'interval', interval_seconds = 86400, "
            "enabled = false, next_fire_at = NULL, disabled_reason = 'trigger_schedule_downgraded' "
            "WHERE schedule_type = 'trigger'"
        )
    )
    op.drop_column("schedules", "recheck_requested_at")
    op.drop_column("schedules", "trigger_lineages")
