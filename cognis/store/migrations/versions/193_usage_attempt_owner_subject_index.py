"""Bound per-subject usage readiness witnesses with an owner/day/subject index."""

from alembic import op
from sqlalchemy import inspect

revision = "193_usage_attempt_owner_subject_index"
down_revision = "192_deliverable_actions"
branch_labels = None
depends_on = None

INDEX = "ix_usage_owner_day_subject_time"


def upgrade() -> None:
    """Bootstrap may already have installed this non-partial index."""
    if INDEX not in {item["name"] for item in inspect(op.get_bind()).get_indexes("usage_attempts")}:
        op.create_index(
            INDEX,
            "usage_attempts",
            ["owner_key", "bucket_day", "usage_subject_key", "started_at_observed"],
            unique=False,
        )


def downgrade() -> None:
    """Remove only the query accelerator, never retained attempt facts."""
    op.drop_index(INDEX, table_name="usage_attempts")
