"""Private mutable document drafts."""

from alembic import op

from cognis.store.document_drafts_schema import ensure_document_drafts

revision = "191_document_drafts"
down_revision = "190_document_write_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_document_drafts(op.get_bind())


def downgrade() -> None:
    op.drop_table("document_drafts")
