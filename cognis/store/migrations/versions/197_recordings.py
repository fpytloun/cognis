"""Add recordings, segment uploads, transcription attempts and the chunk dispatch ledger.

Revision ID: 197_recordings
Revises: 196_usage_project_witness_indexes
"""

import sqlalchemy as sa
from alembic import op

from cognis.store.models import Base

revision = "197_recordings"
down_revision = "196_usage_project_witness_indexes"
branch_labels = None
depends_on = None

TABLES = (
    "recordings",
    "recording_segments",
    "recording_segment_parts",
    "recording_transcriptions",
    "recording_transcription_chunks",
)


def upgrade() -> None:
    """Create from the model, matching the idempotent create_all startup bootstrap."""
    bind = op.get_bind()
    for name in TABLES:
        Base.metadata.tables[name].create(bind, checkfirst=True)


def downgrade() -> None:
    """Remove only this revision's tables; artifact rows and bytes are untouched."""
    inspector = sa.inspect(op.get_bind())
    for name in reversed(TABLES):
        if inspector.has_table(name):
            op.drop_table(name)
