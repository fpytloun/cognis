"""Document last access and labels, kept apart from the content rows.

Revision ID: 207_content_access_labels
Revises: 206_storage_stored_bytes
"""

from alembic import op

from cognis.store.content_metadata_schema import CONTENT_METADATA_TABLES, ensure_content_metadata

revision = "207_content_access_labels"
down_revision = "206_storage_stored_bytes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_content_metadata(op.get_bind())


def downgrade() -> None:
    for name in reversed(CONTENT_METADATA_TABLES):
        op.drop_table(name)
