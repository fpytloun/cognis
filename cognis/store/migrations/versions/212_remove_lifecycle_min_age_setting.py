"""Remove the retired content.lifecycle_min_age_days setting.

Lifecycle rules state their own age conditions; the instance-wide minimum age no
longer has a reader.

Revision ID: 212_remove_lifecycle_min_age_setting
Revises: 211_content_lifecycle_rules
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "212_remove_lifecycle_min_age_setting"
down_revision = "211_content_lifecycle_rules"
branch_labels = None
depends_on = None

_KEY = "content.lifecycle_min_age_days"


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
                key=_KEY, category="content", value=7, updated_at=datetime.now(UTC)
            )
        )
