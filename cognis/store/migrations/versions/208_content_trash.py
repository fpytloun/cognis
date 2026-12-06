"""Restorable Trash for artifacts and deliverables, and the payload reference index.

Revision ID: 208_content_trash
Revises: 207_content_access_labels
"""

from alembic import op
from sqlalchemy import text

from cognis.store.content_trash_schema import (
    CONTENT_TRASH_TABLES,
    TRASH_COLUMNS,
    TRASH_INDEXES,
    VIDEO_INPUT_COLUMN,
    ensure_content_trash,
)

revision = "208_content_trash"
down_revision = "207_content_access_labels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_content_trash(op.get_bind())


def downgrade() -> None:
    # Earlier releases have no Trash: give trashed content back rather than strand it.
    # Purged deliverable tombstones stay non-readable; their bytes are not reaped there.
    for table in TRASH_COLUMNS:
        op.execute(
            text(
                f"UPDATE {table} SET status = pre_trash_status "
                "WHERE status = 'trashed' AND pre_trash_status IS NOT NULL"
            )
        )
    for name in reversed(CONTENT_TRASH_TABLES):
        op.drop_table(name)
    table, column, _ddl = VIDEO_INPUT_COLUMN
    op.drop_column(table, column)
    for table, columns in TRASH_COLUMNS.items():
        op.drop_index(TRASH_INDEXES[table], table_name=table)
        for name, _ddl in reversed(columns):
            op.drop_column(table, name)
