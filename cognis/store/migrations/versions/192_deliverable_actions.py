"""Deliverable actions, sharing capability and bound public principals."""

from alembic import op

from cognis.store.deliverable_actions_schema import ensure_deliverable_actions

revision = "192_deliverable_actions"
down_revision = "191_document_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_deliverable_actions(op.get_bind())


def downgrade() -> None:
    op.drop_table("deliverable_action_runs")
    op.drop_column("feedback_guest_sessions", "principal_email")
    op.drop_column("feedback_shares", "allow_actions")
    op.drop_column("document_user_grants", "allow_actions")
