"""Conversation drivers: timers that start turns in a conversation (/loop)."""

from alembic import op

from cognis.store.conversation_drivers_schema import ensure_conversation_drivers

revision = "199_conversation_drivers"
down_revision = "198_step_profiles_table"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_conversation_drivers(op.get_bind())


def downgrade() -> None:
    op.drop_table("conversation_drivers")
