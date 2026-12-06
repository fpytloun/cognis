"""Common lock order for revision creation, lineage-wide grants and new references."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.store.content_liveness import (
    artifact_live_clause,
    deliverable_live_clause,
    deliverable_readable_clause,
)
from cognis.store.models import SUPERSEDED_DRAFT_STATUS, ArtifactRecordRow, DeliverableRow


async def lock_document_lineages(
    session: AsyncSession, model: Any, lineage_ids: list[str], *, shared: bool = False
) -> None:
    """Lock lineages before revision rows, until the caller commits.

    On PostgreSQL a transaction advisory lock per lineage comes first: Trash can
    purge a lineage's first revision while later ones live on, and a root row
    that is gone would lock nothing. The root row lock is kept for callers that
    read it. ``shared`` is for writers that reference the lineage and must see no
    new revision and no Trash of it until they commit; revision writers and
    Trash take the exclusive lock. A shared lock takes no row lock, so its holder
    may still update the lineage's rows without upgrading a row lock.
    """
    key = model.deliverable_id if hasattr(model, "deliverable_id") else model.artifact_id
    if lineage_ids:
        if session.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Take its writer transaction before
            # re-reading head and grants, rather than authorizing a stale read.
            await session.execute(
                sa.update(model)
                .where(key.in_(sorted(set(lineage_ids))))
                .values({key.key: key, "updated_at": model.updated_at})
                .execution_options(synchronize_session=False)
            )
            return
        # One statement, in key order, so concurrent lockers never deadlock here.
        function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        await session.execute(
            sa.text(
                f"SELECT {function}(lock_key) FROM ("
                "SELECT DISTINCT hashtext(:table || ':' || lineage) AS lock_key "
                "FROM unnest(CAST(:lineages AS text[])) AS lineage) AS keys ORDER BY lock_key"
            ),
            {"table": model.__tablename__, "lineages": sorted(set(lineage_ids))},
        )
        if not shared:
            # NO KEY UPDATE: a writer that links to a replaced draft key-share locks
            # it, and that draft may be this lineage's root.
            await session.execute(
                sa.select(key)
                .where(key.in_(sorted(set(lineage_ids))))
                .order_by(key)
                .with_for_update(key_share=True)
            )


async def lock_content_rows(
    session: AsyncSession, model: Any, ids: list[str], *, shared: bool = False
) -> None:
    """Lock exact artifact or deliverable rows until the caller commits.

    Trash takes exclusive locks after its lineage roots; a writer that records a
    reference takes shared locks on the referenced rows and then re-reads them, so
    a new reference and a Trash of its target never both commit unseen.
    """
    key = model.deliverable_id if hasattr(model, "deliverable_id") else model.artifact_id
    if not ids:
        return
    if session.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE/SHARE: take the writer transaction instead.
        await session.execute(
            sa.update(model)
            .where(key.in_(sorted(set(ids))))
            .values({key.key: key, "updated_at": model.updated_at})
            .execution_options(synchronize_session=False)
        )
        return
    await session.execute(
        sa.select(key).where(key.in_(sorted(set(ids)))).order_by(key).with_for_update(read=shared)
    )


class ContentUnavailableError(ValueError):
    """Content a new reference names was deleted or moved to Trash before it committed."""

    def __init__(self, refs: list[str]) -> None:
        self.refs = refs
        super().__init__(f"{refs[0]} was deleted or moved to Trash")


def _lineage_key(model: Any) -> Any:
    key = model.deliverable_id if model is DeliverableRow else model.artifact_id
    return sa.func.coalesce(model.lineage_id, key)


async def _keys(session: AsyncSession, column: Any, *where: Any) -> set[str]:
    return set(await session.scalars(sa.select(column).where(*where).distinct()))


async def hold_content(
    session: AsyncSession,
    *,
    exact: Iterable[str] = (),
    lineages: Iterable[str] = (),
    links: Iterable[str] = (),
    retained: Iterable[str] = (),
) -> list[str]:
    """Hold the content a new reference names until the caller commits.

    Every writer of a reference takes the order Trash, purge and the replaced
    draft sweep lock in: document lineages (shared; they take them exclusively),
    document rows, file lineages (shared), then file rows, exclusively and in ID
    order (upload expiry claims rows in ID order and takes no lineage lock). The
    targets are re-read afterwards: a removal that committed meanwhile fails the
    write, and one that starts meanwhile waits and then sees the reference.

    ``exact`` names revisions that must be readable, ``lineages`` documents that
    must keep a live revision, and ``links`` revisions that are held only if they
    exist, because a plain link never requires its target (decision Q15); nothing
    automatic removes what a link names, though. A ``dlv_`` ID is a document, any
    other ID a file.

    Returns the IDs of ``exact`` and ``lineages`` that are unavailable. Otherwise
    every held temporary upload becomes an attachment without expiry, so automatic
    expiry never removes what a reference names; ``retained`` names uploads the
    caller attaches itself in the same transaction.
    """
    exact_ids, lineage_ids = set(exact), set(lineages)
    files = sorted(ref for ref in exact_ids if not ref.startswith("dlv_"))
    documents = sorted(ref for ref in exact_ids if ref.startswith("dlv_"))
    followed_files = sorted(ref for ref in lineage_ids if not ref.startswith("dlv_"))
    followed_documents = sorted(ref for ref in lineage_ids if ref.startswith("dlv_"))
    link_ids = set(links) - exact_ids
    linked = sorted(ref for ref in link_ids if not ref.startswith("dlv_"))
    linked_documents = sorted(ref for ref in link_ids if ref.startswith("dlv_"))
    artifact_lineage, deliverable_lineage = (
        _lineage_key(ArtifactRecordRow),
        _lineage_key(DeliverableRow),
    )
    document_lineages = set(followed_documents)
    if documents:
        document_lineages |= await _keys(
            session, deliverable_lineage, DeliverableRow.deliverable_id.in_(documents)
        )
    file_lineages = set(followed_files)
    if files:
        file_lineages |= await _keys(
            session, artifact_lineage, ArtifactRecordRow.artifact_id.in_(files)
        )
    await lock_document_lineages(session, DeliverableRow, sorted(document_lineages), shared=True)
    if linked_documents:
        # Of linked documents only step drafts can go automatically: replaced (FOR
        # UPDATE on the draft), then released by the draft sweep (FOR UPDATE).
        # Only those rows are key-share locked, so a link waits for neither a
        # revision of a live document nor a lineage lock, and two documents that
        # link to each other can be revised at once.
        await session.execute(
            sa.select(DeliverableRow.deliverable_id)
            .where(
                DeliverableRow.deliverable_id.in_(linked_documents),
                sa.or_(
                    DeliverableRow.status == SUPERSEDED_DRAFT_STATUS,
                    sa.and_(
                        DeliverableRow.step_run_id.is_not(None),
                        DeliverableRow.status.in_(("buffered", "approved")),
                    ),
                ),
            )
            .order_by(DeliverableRow.deliverable_id)
            .with_for_update(read=True, key_share=True)
        )
    await lock_document_lineages(session, ArtifactRecordRow, sorted(file_lineages), shared=True)
    expiring: set[str] = set()
    if followed_files:
        expiring = await _keys(
            session,
            ArtifactRecordRow.artifact_id,
            artifact_lineage.in_(followed_files),
            ArtifactRecordRow.status == "temporary",
            ArtifactRecordRow.expires_at.is_not(None),
        )
    held = sorted(set(files) | set(linked) | expiring)
    await lock_content_rows(session, ArtifactRecordRow, held)
    missing: set[str] = set()
    if files:
        missing |= set(files) - await _keys(
            session,
            ArtifactRecordRow.artifact_id,
            ArtifactRecordRow.artifact_id.in_(files),
            artifact_live_clause(),
        )
    if documents:
        missing |= set(documents) - await _keys(
            session,
            DeliverableRow.deliverable_id,
            DeliverableRow.deliverable_id.in_(documents),
            deliverable_readable_clause(),
        )
    if followed_files:
        missing |= set(followed_files) - await _keys(
            session, artifact_lineage, artifact_lineage.in_(followed_files), artifact_live_clause()
        )
    if followed_documents:
        missing |= set(followed_documents) - await _keys(
            session,
            deliverable_lineage,
            deliverable_lineage.in_(followed_documents),
            deliverable_live_clause(),
        )
    if missing:
        return sorted(missing)
    promoted = sorted(set(held) - set(retained))
    if promoted:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(
                ArtifactRecordRow.artifact_id.in_(promoted),
                ArtifactRecordRow.status == "temporary",
                ArtifactRecordRow.expires_at.is_not(None),
            )
            .values(status="attached", expires_at=None, updated_at=datetime.now(UTC))
        )
    return []
