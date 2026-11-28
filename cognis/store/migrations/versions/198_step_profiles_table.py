"""Store step profiles in their own table.

System rows are seeded and the legacy settings documents are imported by the
runtime bootstrap (``cognis.store.step_profiles.seed_step_profiles``) on every
controller start, so this migration only owns the table. Downgrade merges
custom and customized rows into the legacy settings documents before it drops
the table, so the previous release reads the same profiles; documents that a
controller never imported stay as they are.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

from cognis import json_codec as json

revision = "198_step_profiles_table"
down_revision = "197_recordings"
branch_labels = None
depends_on = None

_LEGACY_OVERRIDES = "workflow.step_profile_overrides"
_LEGACY_CUSTOM = "workflow.step_profiles_custom"


def upgrade() -> None:
    """Create the step profile table when bootstrap has not created it yet."""
    if sa.inspect(op.get_bind()).has_table("step_profiles"):
        return
    op.create_table(
        "step_profiles",
        sa.Column("profile_id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("customized", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )


def _document(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    return dict(value) if isinstance(value, dict) else {}


def downgrade() -> None:
    """Merge custom and customized profiles back into the legacy settings documents."""
    bind = op.get_bind()
    profiles = sa.table(
        "step_profiles",
        sa.column("profile_id", sa.String()),
        sa.column("name", sa.String()),
        sa.column("mode", sa.String()),
        sa.column("config", sa.JSON()),
        sa.column("is_system", sa.Boolean()),
        sa.column("customized", sa.Boolean()),
    )
    settings = sa.table(
        "settings",
        sa.column("key", sa.String()),
        sa.column("value", sa.JSON()),
        sa.column("category", sa.String()),
        sa.column("updated_at", sa.TIMESTAMP(timezone=True)),
    )
    existing = {
        key: _document(value)
        for key, value in bind.execute(
            sa.select(settings.c.key, settings.c.value).where(
                settings.c.key.in_((_LEGACY_OVERRIDES, _LEGACY_CUSTOM))
            )
        )
    }
    documents = {key: dict(existing.get(key, {})) for key in (_LEGACY_OVERRIDES, _LEGACY_CUSTOM)}
    rows = list(bind.execute(sa.select(profiles)).mappings())
    conflicts: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        if row["is_system"] and not row["customized"]:
            continue
        payload = {"name": row["name"], "mode": row["mode"], "config": row["config"]}
        # The previous release ignores override IDs it does not seed (system:default),
        # so they ride along unchanged until the next upgrade imports them again.
        document = documents[_LEGACY_OVERRIDES if row["is_system"] else _LEGACY_CUSTOM]
        current = document.get(row["profile_id"])
        if current is None or current == payload:
            document[row["profile_id"]] = payload
        else:
            conflicts.append((row["profile_id"], payload))
    # An old controller also edited these profiles and the previous release keeps
    # reading its versions; the stored versions survive as custom profiles. Every
    # existing profile ID is reserved first, so references keep their profile.
    custom = documents[_LEGACY_CUSTOM]
    reserved = set(custom) | {row["profile_id"] for row in rows}
    for profile_id, payload in conflicts:
        edit = json.dumps([profile_id, payload], sort_keys=True).encode("utf-8")
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", profile_id).strip("-")[:48]
        base_id = f"stored-{slug}-{hashlib.sha256(edit).hexdigest()[:16]}"
        archived = {**payload, "name": f"{payload['name']} (stored edit)"}
        copy_id, attempt = base_id, 0
        # An occupied ID is reused only for the identical archive (never overwritten).
        while copy_id in reserved and custom.get(copy_id) != archived:
            attempt += 1
            copy_id = f"{base_id}-{attempt}"
        custom[copy_id] = archived
        reserved.add(copy_id)
    for key, document in documents.items():
        if document == existing.get(key, {}):
            continue
        bind.execute(sa.delete(settings).where(settings.c.key == key))
        bind.execute(
            sa.insert(settings).values(
                key=key, value=document, category="workflow", updated_at=datetime.now(UTC)
            )
        )
    op.drop_table("step_profiles")
