"""Bound project-scoped usage readiness witnesses with project indexes."""

from alembic import op
from sqlalchemy.schema import CreateIndex

import cognis.store.usage.models  # noqa: F401 - registers the usage tables
from cognis.store.models import Base

revision = "196_usage_project_witness_indexes"
down_revision = "195_user_avatar_image"
branch_labels = None
depends_on = None

INDEXES = {
    "usage_attempts": "ix_usage_owner_day_project_time",
    "usage_request_stats": "ix_usage_request_project_time",
}


def upgrade() -> None:
    """Create from the model so the request JSON expression matches each dialect's query."""
    for table, name in INDEXES.items():
        index = next(item for item in Base.metadata.tables[table].indexes if item.name == name)
        # Bootstrap may already have installed it; SQLite cannot reflect expression indexes.
        op.get_bind().execute(CreateIndex(index, if_not_exists=True))


def downgrade() -> None:
    """Remove only the query accelerators, never retained usage facts."""
    for table, name in INDEXES.items():
        op.drop_index(name, table_name=table)
