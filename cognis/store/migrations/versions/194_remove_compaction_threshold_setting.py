"""Remove the retired session.compaction_threshold setting.

The context projection rule owns the 85% trigger as a code constant; the setting no
longer has a reader.

Revision ID: 194_remove_compaction_threshold_setting
Revises: 193_usage_attempt_owner_subject_index
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "194_remove_compaction_threshold_setting"
down_revision = "193_usage_attempt_owner_subject_index"
branch_labels = None
depends_on = None

_KEY = "session.compaction_threshold"


def _settings_table() -> sa.TableClause:
    return sa.table(
        "settings",
        sa.column("key", sa.String()),
        sa.column("category", sa.String()),
        sa.column("value", sa.JSON()),
        sa.column("updated_at", sa.TIMESTAMP(timezone=True)),
    )


def upgrade() -> None:
    settings = _settings_table()
    op.get_bind().execute(settings.delete().where(settings.c.key == _KEY))


def downgrade() -> None:
    bind = op.get_bind()
    settings = _settings_table()
    exists = bind.execute(sa.select(settings.c.key).where(settings.c.key == _KEY)).first()
    if exists is None:
        bind.execute(
            settings.insert().values(
                key=_KEY, category="session", value=0.85, updated_at=datetime.now(UTC)
            )
        )
