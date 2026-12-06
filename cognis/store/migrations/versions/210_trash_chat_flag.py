"""Record on a Trash entry whether a rule deleted chat attachments explicitly.

Also marks the chat attachments backfill complete on a database without chats,
as bootstrap does: a new installation never waits for it.

Revision ID: 210_trash_chat_flag
Revises: 209_chat_attachments
"""

import sqlalchemy as sa
from alembic import op

from cognis.store.content_trash_schema import (
    CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY,
    CHAT_ATTACHMENTS_BACKFILLED_KEY,
    TRASH_CHAT_FLAG,
    ensure_trash_chat_flag,
    mark_chat_attachments_backfilled_if_new,
)

revision = "210_trash_chat_flag"
down_revision = "209_chat_attachments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    ensure_trash_chat_flag(connection)
    mark_chat_attachments_backfilled_if_new(connection)


def downgrade() -> None:
    # Earlier releases do not record the files a fork shows: after them, a later
    # upgrade must read every chat again before files can be deleted.
    op.execute(
        sa.text("DELETE FROM settings WHERE key IN (:marker, :cursor)").bindparams(
            marker=CHAT_ATTACHMENTS_BACKFILLED_KEY, cursor=CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY
        )
    )
    table, column = TRASH_CHAT_FLAG
    op.drop_column(table, column)
