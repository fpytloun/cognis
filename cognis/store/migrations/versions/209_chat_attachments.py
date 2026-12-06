"""Every chat a file was attached to, so Trash sees a file reused in another chat.

Revision ID: 209_chat_attachments
Revises: 208_content_trash
"""

from alembic import op

from cognis.store.content_trash_schema import CHAT_ATTACHMENTS_TABLE, ensure_chat_attachments

revision = "209_chat_attachments"
down_revision = "208_content_trash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_chat_attachments(op.get_bind())


def downgrade() -> None:
    op.drop_table(CHAT_ATTACHMENTS_TABLE)
