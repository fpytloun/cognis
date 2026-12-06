"""Author-scoped publication authority and immutable source-vector resolution."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.artifact_access import artifact_authorized_for_conversation
from cognis.models.deliverable import RichPayloadValidationError
from cognis.store.models import ArtifactRecordRow


async def resolve_sources(
    session: AsyncSession,
    declarations: dict[str, Any],
    *,
    owner_email: str,
    agent_id: str | None,
    conversation_id: str | None,
) -> dict[str, ArtifactRecordRow]:
    """Resolve all heads in one SQL snapshot, then authorize the author, not viewer."""
    ids = {d["artifact"] for d in declarations.values()}
    declared = {
        row.artifact_id: row
        for row in (
            await session.scalars(
                sa.select(ArtifactRecordRow).where(ArtifactRecordRow.artifact_id.in_(ids))
            )
        ).all()
    }
    # A declared ID whose row is gone still names its lineage when it was the
    # lineage root (lineage IDs are root IDs), so thinning the root breaks nothing.
    lineages = {r.lineage_id or r.artifact_id for r in declared.values()} | {
        d["artifact"] for d in declarations.values() if d["artifact"] not in declared
    }
    # Rank every row, trashed and tombstoned ones too: a head that is in Trash or
    # deleted must not resurrect its predecessor (a head goes only with its document).
    ranked = (
        sa.select(
            ArtifactRecordRow.artifact_id,
            sa.func.row_number()
            .over(
                partition_by=sa.func.coalesce(
                    ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id
                ),
                order_by=(ArtifactRecordRow.revision.desc(), ArtifactRecordRow.created_at.desc()),
            )
            .label("rank"),
        )
        .where(
            sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id).in_(
                lineages
            )
        )
        .subquery()
    )
    pins = {d["pinned"] for d in declarations.values() if d.get("pinned")}
    head_ids = sa.select(ranked.c.artifact_id).where(ranked.c.rank == 1)
    rows = (
        await session.execute(
            sa.select(
                ArtifactRecordRow, ArtifactRecordRow.artifact_id.in_(head_ids).label("is_head")
            ).where(
                sa.or_(
                    ArtifactRecordRow.artifact_id.in_(head_ids),
                    ArtifactRecordRow.artifact_id.in_(pins),
                )
            )
        )
    ).all()
    by_id = {r.artifact_id: r for r, _ in rows}
    heads = {r.lineage_id or r.artifact_id: r for r, is_head in rows if is_head}
    result: dict[str, ArtifactRecordRow] = {}
    for name, declaration in declarations.items():
        base = declared.get(declaration["artifact"])
        lineage = (base.lineage_id or base.artifact_id) if base else declaration["artifact"]
        row = by_id.get(declaration["pinned"]) if declaration.get("pinned") else heads.get(lineage)
        authorized = (
            row is not None
            and (row.lineage_id or row.artifact_id) == lineage
            and await artifact_authorized_for_conversation(
                session,
                artifact=row,
                owner_email=owner_email,
                conversation_id=conversation_id,
                agent_id=agent_id,
            )
        )
        if not authorized or row is None:
            raise RichPayloadValidationError(
                reason="rich_source_unavailable",
                path=f"$.data_sources.{name}",
                expected="active artifact accessible to the authoring agent and conversation",
            )
        result[name] = row
    return result
