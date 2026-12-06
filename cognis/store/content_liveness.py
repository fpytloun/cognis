"""Positive liveness rules for artifact and deliverable rows.

A row is live only when its status is listed in ``cognis.store.models``, so a
status added later is invisible on every read path until a path opts in.
Paths that must see non-live rows (the tombstone reaper, account deletion)
state their own status condition instead of using these helpers.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from cognis.store.models import (
    ARTIFACT_LIVE_STATUSES,
    DELIVERABLE_LIVE_STATUSES,
    DELIVERABLE_READABLE_STATUSES,
    ArtifactRecordRow,
    DeliverableRow,
)

DELIVERABLE_MIRROR_PURPOSE = "conversation_deliverable"


def artifact_live_clause(model: Any = ArtifactRecordRow) -> Any:
    """SQL condition for artifact rows that are live revisions of their lineage."""
    return sa.and_(model.status.in_(ARTIFACT_LIVE_STATUSES), model.deleted_at.is_(None))


def artifact_row_is_live(row: Any) -> bool:
    """Python equivalent of :func:`artifact_live_clause` for a loaded row or record."""
    return row.status in ARTIFACT_LIVE_STATUSES and getattr(row, "deleted_at", None) is None


def deliverable_live_clause(model: Any = DeliverableRow) -> Any:
    """SQL condition for deliverable rows that are live revisions of their lineage."""
    return model.status.in_(DELIVERABLE_LIVE_STATUSES)


def artifact_has_newer_live_revision(model: Any = ArtifactRecordRow) -> Any:
    """SQL condition: the lineage of ``model`` has a live revision above it.

    The head of a lineage is its highest live revision, so a live row is the
    head exactly when this is false, even when a middle revision is not live.
    """
    newer = aliased(ArtifactRecordRow)
    return sa.exists().where(
        newer.lineage_id == sa.func.coalesce(model.lineage_id, model.artifact_id),
        newer.revision > model.revision,
        artifact_live_clause(newer),
    )


def deliverable_has_newer_live_revision(model: Any = DeliverableRow) -> Any:
    """SQL condition: the lineage of ``model`` has a live revision above it.

    The head of a lineage is its highest live revision, so a live row is the
    head exactly when this is false, even when a middle revision is not live.
    """
    newer = aliased(DeliverableRow)
    return sa.exists().where(
        newer.lineage_id == sa.func.coalesce(model.lineage_id, model.deliverable_id),
        newer.revision > model.revision,
        deliverable_live_clause(newer),
    )


def artifact_in_lineage(lineage_id: str, model: Any = ArtifactRecordRow) -> Any:
    """SQL condition for rows of one lineage; a root without ``lineage_id`` is its own."""
    return sa.or_(
        model.lineage_id == lineage_id,
        sa.and_(model.lineage_id.is_(None), model.artifact_id == lineage_id),
    )


def deliverable_in_lineage(lineage_id: str, model: Any = DeliverableRow) -> Any:
    """SQL condition for rows of one lineage; a root without ``lineage_id`` is its own."""
    return sa.or_(
        model.lineage_id == lineage_id,
        sa.and_(model.lineage_id.is_(None), model.deliverable_id == lineage_id),
    )


def deliverable_readable_clause(model: Any = DeliverableRow) -> Any:
    """SQL condition for deliverable rows readable by exact reference."""
    return model.status.in_(DELIVERABLE_READABLE_STATUSES)


def deliverable_row_is_readable(row: Any) -> bool:
    """Python equivalent of :func:`deliverable_readable_clause`."""
    return row.status in DELIVERABLE_READABLE_STATUSES


def artifact_mirror_readable_clause(model: Any = ArtifactRecordRow) -> Any:
    """SQL condition excluding deliverable mirrors whose deliverable is not readable.

    A published deliverable has an artifact row with the same ID that serves its
    bytes, so that row is readable only while the deliverable is.
    """
    return sa.not_(
        sa.and_(
            model.purpose == DELIVERABLE_MIRROR_PURPOSE,
            sa.exists().where(
                DeliverableRow.deliverable_id == model.artifact_id,
                sa.not_(deliverable_readable_clause()),
            ),
        )
    )


async def artifact_mirror_is_readable(session: AsyncSession, row: ArtifactRecordRow) -> bool:
    """Python equivalent of :func:`artifact_mirror_readable_clause` for one row."""
    if row.purpose != DELIVERABLE_MIRROR_PURPOSE:
        return True
    document = await session.get(DeliverableRow, row.artifact_id)
    return document is None or deliverable_row_is_readable(document)
