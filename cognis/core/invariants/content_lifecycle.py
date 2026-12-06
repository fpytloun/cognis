"""Read-only checks of Trash state; ContentLifecycleService is the only writer.

Violations are reported, never repaired automatically: a guessed repair could
make trashed content readable or purge something restorable.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa

from cognis.store.content_liveness import DELIVERABLE_MIRROR_PURPOSE
from cognis.store.models import (
    CONTENT_DELETED_STATUS,
    CONTENT_TRASHED_STATUS,
    ArtifactRecordRow,
    ContentTrashRow,
    DeliverableRow,
)


async def count_mirror_pair_mismatches(session: Any) -> int:
    """Deliverables and their mirror artifact rows that are not in Trash together."""
    a, d = ArtifactRecordRow, DeliverableRow
    # A replaced draft's mirror is already a tombstone; its trashed row is consistent.
    trashed_alone = sa.or_(
        sa.and_(
            d.status == CONTENT_TRASHED_STATUS,
            a.status.not_in((CONTENT_TRASHED_STATUS, CONTENT_DELETED_STATUS)),
        ),
        sa.and_(a.status == CONTENT_TRASHED_STATUS, d.status != CONTENT_TRASHED_STATUS),
        sa.and_(
            d.status == CONTENT_TRASHED_STATUS,
            a.status == CONTENT_TRASHED_STATUS,
            a.trash_id != d.trash_id,
        ),
    )
    return int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(a)
            .join(d, d.deliverable_id == a.artifact_id)
            .where(a.purpose == DELIVERABLE_MIRROR_PURPOSE, trashed_alone)
        )
        or 0
    )


async def count_trashed_rows_without_open_entry(session: Any) -> int:
    """Trashed rows whose Trash entry is missing or no longer restorable."""
    total = 0
    for model in (ArtifactRecordRow, DeliverableRow):
        open_entry = sa.exists().where(
            ContentTrashRow.trash_id == model.trash_id, ContentTrashRow.state == "trashed"
        )
        total += int(
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(model)
                .where(model.status == CONTENT_TRASHED_STATUS, sa.not_(open_entry))
            )
            or 0
        )
    return total


async def count_open_entries_without_rows(session: Any) -> int:
    """Restorable Trash entries that no longer hold any row."""
    held = sa.or_(
        sa.exists().where(
            ArtifactRecordRow.trash_id == ContentTrashRow.trash_id,
            ArtifactRecordRow.status == CONTENT_TRASHED_STATUS,
        ),
        sa.exists().where(
            DeliverableRow.trash_id == ContentTrashRow.trash_id,
            DeliverableRow.status == CONTENT_TRASHED_STATUS,
        ),
    )
    return int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ContentTrashRow)
            .where(ContentTrashRow.state == "trashed", sa.not_(held))
        )
        or 0
    )
