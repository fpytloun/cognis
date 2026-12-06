"""Keep saved tool-output anchors on the artifact row and find it by call ID.

Revision ID: 205_artifact_tool_output_manifest
Revises: 204_schedule_triggers
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "205_artifact_tool_output_manifest"
down_revision = "204_schedule_triggers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("artifacts")}
    if "anchor_manifest" not in columns:
        op.add_column("artifacts", sa.Column("anchor_manifest", sa.JSON(), nullable=True))
    indexes = {index["name"] for index in inspector.get_indexes("artifacts")}
    if "ix_artifacts_source_call" not in indexes:
        op.create_index("ix_artifacts_source_call", "artifacts", ["source_tool_call_id"])


def downgrade() -> None:
    # Older releases read tool outputs from their own store; outputs saved by
    # this release stay readable as artifacts but not through read_tool_output.
    op.drop_index("ix_artifacts_source_call", table_name="artifacts")
    op.drop_column("artifacts", "anchor_manifest")
