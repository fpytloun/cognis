"""Record stored (compressed) bytes per artifact and deliverable, and daily storage snapshots.

Revision ID: 206_storage_stored_bytes
Revises: 205_artifact_tool_output_manifest
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "206_storage_stored_bytes"
down_revision = "205_artifact_tool_output_manifest"
branch_labels = None
depends_on = None

_COUNTS = (
    "objects",
    "original_bytes",
    "stored_bytes",
    "measured_objects",
    "measured_original_bytes",
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in ("artifacts", "deliverables"):
        if "stored_bytes" not in {column["name"] for column in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("stored_bytes", sa.BigInteger(), nullable=True))
    if "storage_usage_daily" not in inspector.get_table_names():
        op.create_table(
            "storage_usage_daily",
            sa.Column("day", sa.String(10), nullable=False),
            sa.Column("scope_kind", sa.String(16), nullable=False),
            sa.Column("scope_id", sa.String(255), nullable=False),
            sa.Column("content_kind", sa.String(16), nullable=False),
            sa.Column("category", sa.String(16), nullable=False),
            *(sa.Column(name, sa.BigInteger(), nullable=False) for name in _COUNTS),
            sa.Column("computed_at", sa.TIMESTAMP(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("day", "scope_kind", "scope_id", "content_kind", "category"),
        )
    indexes = {
        index["name"] for index in sa.inspect(op.get_bind()).get_indexes("storage_usage_daily")
    }
    if "ix_storage_usage_daily_scope" not in indexes:
        op.create_index(
            "ix_storage_usage_daily_scope", "storage_usage_daily", ["scope_kind", "scope_id", "day"]
        )


def downgrade() -> None:
    # Measurements are derived from object storage; the next inventory recreates them.
    op.drop_table("storage_usage_daily")
    op.drop_column("deliverables", "stored_bytes")
    op.drop_column("artifacts", "stored_bytes")
