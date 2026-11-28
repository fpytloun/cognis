"""Reference step profiles from tasks, schedules and conversations.

Each table gains a nullable ``step_profile_id``. A null value keeps today's
behaviour (no task, schedule or conversation level). The runtime bootstrap
adds the same columns through ``_ensure_step_profile_reference_columns``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "200_step_profile_references"
down_revision = "199_conversation_drivers"
branch_labels = None
depends_on = None

_TABLES = ("tasks", "schedules", "conversations")


def upgrade() -> None:
    """Add the nullable step profile reference columns when missing."""
    inspector = sa.inspect(op.get_bind())
    for table in _TABLES:
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "step_profile_id" not in columns:
            op.add_column(table, sa.Column("step_profile_id", sa.String(), nullable=True))


def downgrade() -> None:
    """Drop the step profile reference columns."""
    inspector = sa.inspect(op.get_bind())
    for table in _TABLES:
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "step_profile_id" in columns:
            with op.batch_alter_table(table) as batch:
                batch.drop_column("step_profile_id")
