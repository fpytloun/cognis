"""Share a project agent with project members only when the assignment says so.

Revision ID: 213_project_agent_sharing
Revises: 212_remove_lifecycle_min_age_setting
"""

from alembic import op

from cognis.store.project_agent_sharing_schema import (
    PROJECT_AGENT_SHARING,
    ensure_project_agent_sharing,
)

revision = "213_project_agent_sharing"
down_revision = "212_remove_lifecycle_min_age_setting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_project_agent_sharing(op.get_bind())


def downgrade() -> None:
    # Earlier releases share every project agent with all members.
    table, column = PROJECT_AGENT_SHARING
    op.drop_column(table, column)
