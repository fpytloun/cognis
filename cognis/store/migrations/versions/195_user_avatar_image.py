"""Add avatar_image_id to users.

Revision ID: 195_user_avatar_image
Revises: 194_remove_compaction_threshold_setting
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "195_user_avatar_image"
down_revision = "194_remove_compaction_threshold_setting"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("users")
    return any(column["name"] == "avatar_image_id" for column in columns)


def upgrade() -> None:
    # Startup bootstrap may already have added the column.
    if not _has_column():
        op.add_column("users", sa.Column("avatar_image_id", sa.String(), nullable=True))


def downgrade() -> None:
    if _has_column():
        op.drop_column("users", "avatar_image_id")
