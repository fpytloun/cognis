"""Lifecycle (ILM) rules, their run ledger, and the hold a restore sets.

Revision ID: 211_content_lifecycle_rules
Revises: 210_trash_chat_flag
"""

from alembic import op

from cognis.store.content_lifecycle_rules_schema import (
    HOLD_COLUMN,
    HOLD_TABLES,
    LIFECYCLE_RULE_TABLES,
    ensure_content_lifecycle_rules,
)

revision = "211_content_lifecycle_rules"
down_revision = "210_trash_chat_flag"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_content_lifecycle_rules(op.get_bind())


def downgrade() -> None:
    for name in reversed(LIFECYCLE_RULE_TABLES):
        op.drop_table(name)
    for table in HOLD_TABLES:
        op.drop_column(table, HOLD_COLUMN)
