"""Persist schedule precheck state.

Revision ID: 203_schedule_precheck
Revises: 202_workflow_configuring_agent
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "203_schedule_precheck"
down_revision = "202_workflow_configuring_agent"
branch_labels = None
depends_on = None

_OLD_STATUS = "status IN ('claimed', 'dispatched', 'skipped', 'failed')"
_NEW_STATUS = "status IN ('claimed', 'dispatched', 'skipped', 'failed', 'idle')"


def _replace_status_check(expression: str) -> None:
    bind = op.get_bind()
    triggers = []
    if bind.dialect.name == "sqlite":
        triggers = list(
            bind.execute(
                sa.text(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='schedule_fires' AND sql IS NOT NULL"
                )
            ).scalars()
        )
    with op.batch_alter_table("schedule_fires") as batch:
        batch.drop_constraint("ck_schedule_fires_status", type_="check")
        batch.create_check_constraint("ck_schedule_fires_status", expression)
    for trigger in triggers:
        bind.exec_driver_sql(trigger)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("schedules")}
    for column in (
        sa.Column("precheck", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_checked_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_check_outcome", sa.String(), nullable=True),
        sa.Column("last_check_summary", sa.Text(), nullable=True),
        sa.Column("consecutive_check_errors", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("idle_checks_since_run", sa.Integer(), nullable=False, server_default="0"),
    ):
        if column.name not in columns:
            op.add_column("schedules", column)
    if "precheck" not in {c["name"] for c in inspector.get_columns("schedule_fires")}:
        op.add_column("schedule_fires", sa.Column("precheck", sa.JSON(), nullable=True))
    checks = inspector.get_check_constraints("schedule_fires")
    status_check = next(c["sqltext"] for c in checks if c["name"] == "ck_schedule_fires_status")
    if "'idle'" not in status_check:
        _replace_status_check(_NEW_STATUS)


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM schedule_fires WHERE status = 'idle'"))
    _replace_status_check(_OLD_STATUS)
    op.drop_column("schedule_fires", "precheck")
    for name in (
        "idle_checks_since_run",
        "consecutive_check_errors",
        "last_check_summary",
        "last_check_outcome",
        "last_checked_at",
        "precheck",
    ):
        op.drop_column("schedules", name)
