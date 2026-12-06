"""Trash and a new reference race on PostgreSQL: whoever commits second sees the first.

Either the reference commits first and the Trash is refused as in use, or the
Trash commits first and the write naming the trashed file fails. Never both.
"""

from __future__ import annotations

import asyncio

import pytest

from cognis.core import content_lifecycle
from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.core.content_lifecycle import ContentInUseError
from cognis.models.deliverable import RichPayloadValidationError
from cognis.store.document_locks import lock_document_lineages
from cognis.store.models import ArtifactRecordRow
from cognis.store.queries import create_artifact_record, create_deliverable
from tests.unit.content_trash_env import CHAT, OWNER, art_id, person, postgres_env


@pytest.fixture
async def pg_env(tmp_path):
    # SQLite takes a database-wide writer lock instead of row locks.
    async with postgres_env(tmp_path) as env:
        yield env


def _payload(html: str) -> dict:
    return {"type": "report", "blocks": [{"type": "custom", "title": "A", "source_artifact": html}]}


async def _blocked(task: asyncio.Task, seconds: float = 0.5) -> bool:
    done, _ = await asyncio.wait({task}, timeout=seconds)
    return not done


async def test_a_reference_committing_first_blocks_the_trash(pg_env):
    env = pg_env
    html = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    async with env.factory() as writer:
        # The write is recorded but not committed: its reference holds a share lock.
        await create_deliverable(
            writer,
            conversation_id=CHAT,
            content="# Uses the file",
            format="rich",
            rich=_payload(html),
            title="Writer",
            artifact_store=env.store,
            published_owner_email=OWNER,
        )
        trash = asyncio.create_task(env.service.trash(person(), "artifact", html))
        assert await _blocked(trash)
        await writer.commit()
    with pytest.raises(ContentInUseError):
        await trash
    assert await env.status(html) == "attached"


async def test_a_trash_committing_first_fails_the_reference(pg_env, monkeypatch):
    env = pg_env
    html = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    locked, release = asyncio.Event(), asyncio.Event()
    check = content_lifecycle.content_uses

    async def paused_check(*args, **kwargs):
        # The Trash holds its row locks here, before it decides and commits.
        uses = await check(*args, **kwargs)
        locked.set()
        await release.wait()
        return uses

    monkeypatch.setattr(content_lifecycle, "content_uses", paused_check)
    trash = asyncio.create_task(env.service.trash(person(), "artifact", html))
    write: asyncio.Task | None = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=10)
        write = asyncio.create_task(env.document(rich=_payload(html), title="Late writer"))
        writer_waited = await _blocked(write)
    finally:
        # Never leave the Trash holding its locks, even when an assertion fails.
        release.set()
    await trash
    assert writer_waited
    assert write is not None
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await write
    assert await env.status(html) == "trashed"


async def test_a_purged_first_revision_still_serializes_its_document(pg_env):
    env = pg_env
    root = await env.file(content=b"v1", mime="text/plain", kind="file")
    second = await env.file(
        content=b"v2", mime="text/plain", kind="file", lineage_id=root, revision=2, supersedes=root
    )
    entry = await env.service.trash(person(), "artifact", root, scope="revision")
    await env.service.purge_now(person(), entry.entry.trash_id)
    await ArtifactMaintenanceService(
        session_factory=env.factory, artifact_store=env.store
    ).run_once()
    assert await env.status(root) == "gone"

    third = art_id()
    async with env.factory() as writer:
        # A revision writer holds the lineage while it adds revision 3.
        await lock_document_lineages(writer, ArtifactRecordRow, [root])
        await create_artifact_record(
            writer,
            artifact_id=third,
            namespace="artifacts",
            object_id=third,
            filename="v3.txt",
            owner_email=OWNER,
            purpose="artifact_write",
            kind="file",
            mime_type="text/plain",
            size_bytes=2,
            status="attached",
            lineage_id=root,
            revision=3,
            supersedes_artifact_id=second,
        )
        trash = asyncio.create_task(env.service.trash(person(), "artifact", second))
        try:
            waited = await _blocked(trash)
        finally:
            await writer.commit()
    result = await trash
    assert waited
    # The whole document went, including the revision committed meanwhile.
    assert sorted(item.id for item in result.items) == sorted([second, third])
    assert (await env.status(second), await env.status(third)) == ("trashed", "trashed")


async def test_a_document_following_data_waits_for_its_trash_after_the_root_is_gone(
    pg_env, monkeypatch
):
    env = pg_env
    root = await env.file(content=b"a\n1\n", mime="text/csv", kind="file")
    head = await env.file(
        content=b"a\n2\n",
        mime="text/csv",
        kind="file",
        lineage_id=root,
        revision=2,
        supersedes=root,
    )
    entry = await env.service.trash(person(), "artifact", root, scope="revision")
    await env.service.purge_now(person(), entry.entry.trash_id)
    await ArtifactMaintenanceService(
        session_factory=env.factory, artifact_store=env.store
    ).run_once()
    assert await env.status(root) == "gone"

    locked, release = asyncio.Event(), asyncio.Event()
    check = content_lifecycle.content_uses

    async def paused_check(*args, **kwargs):
        uses = await check(*args, **kwargs)
        locked.set()
        await release.wait()
        return uses

    monkeypatch.setattr(content_lifecycle, "content_uses", paused_check)
    trash = asyncio.create_task(env.service.trash(person(), "artifact", head))
    write: asyncio.Task | None = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=10)
        # The data source names the lineage by its first revision, which is gone.
        write = asyncio.create_task(
            env.document(
                rich={
                    "type": "report",
                    "data_sources": {"rows": {"artifact": root}},
                    "blocks": [{"type": "metric", "label": "Rows", "value": {"query": "SELECT 1"}}],
                },
                title="Follows the data",
            )
        )
        writer_waited = await _blocked(write)
    finally:
        release.set()
    await trash
    assert writer_waited
    assert write is not None
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await write
    assert await env.status(head) == "trashed"


async def test_publishing_media_and_a_latest_embed_of_one_image_never_deadlocks_with_trash(
    pg_env, monkeypatch
):
    from cognis.store import document_locks

    env = pg_env
    image = await env.file()
    rich = {"type": "report", "blocks": [{"type": "figure", "media": {"ref": image}}]}
    content = f"![latest](/api/v1/artifacts/latest/{image}/view?exp=1&sig=s)"
    paused, resume = asyncio.Event(), asyncio.Event()
    lock = document_locks.lock_document_lineages

    async def pausing_lock(session, model, lineage_ids, *, shared=False):
        if shared and lineage_ids and not paused.is_set():
            # The publication is about to lock the image's lineage.
            paused.set()
            await resume.wait()
        await lock(session, model, lineage_ids, shared=shared)

    monkeypatch.setattr(document_locks, "lock_document_lineages", pausing_lock)
    write = asyncio.create_task(env.document(rich=rich, content=content, title="Writer"))
    try:
        await asyncio.wait_for(paused.wait(), timeout=10)
        # Trash runs to completion: the publication holds no lock on the image yet.
        await asyncio.wait_for(env.service.trash(person(), "artifact", image), timeout=10)
    finally:
        resume.set()
    # The publication then sees the image in Trash instead of deadlocking.
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await write
    assert await env.status(image) == "trashed"


async def test_upload_expiry_and_publication_never_both_win(pg_env, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import sqlalchemy as sa

    from cognis.store import document_locks, queries

    env = pg_env
    cleanup = ArtifactMaintenanceService(session_factory=env.factory, artifact_store=env.store)

    async def upload(expires_in: float) -> str:
        ref = await env.file(status="temporary")
        async with env.factory() as session:
            await session.execute(
                sa.update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id == ref)
                .values(expires_at=datetime.now(UTC) + timedelta(seconds=expires_in))
            )
            await session.commit()
        return ref

    def figure(ref: str) -> dict:
        return {"type": "report", "blocks": [{"type": "figure", "media": {"ref": ref}}]}

    # Expiry first: the upload expires while the publication waits for its locks.
    early = await upload(1.0)
    paused, resume = asyncio.Event(), asyncio.Event()
    lock = document_locks.lock_document_lineages

    async def pausing_lock(session, model, lineage_ids, *, shared=False):
        if shared and lineage_ids and not paused.is_set():
            paused.set()
            await resume.wait()
        await lock(session, model, lineage_ids, shared=shared)

    monkeypatch.setattr(document_locks, "lock_document_lineages", pausing_lock)
    write = asyncio.create_task(env.document(rich=figure(early), title="Too late"))
    try:
        await asyncio.wait_for(paused.wait(), timeout=10)
        await asyncio.sleep(1.2)
        await asyncio.wait_for(cleanup.run_once(), timeout=10)
    finally:
        resume.set()
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await write
    assert await env.status(early) == "gone"
    monkeypatch.undo()

    # Publication first: expiry waits and then finds the upload retained.
    late = await upload(1.0)
    retaining, resume = asyncio.Event(), asyncio.Event()
    retain = queries.mark_artifacts_attached

    async def pausing_retain(*args, **kwargs):
        retaining.set()
        await resume.wait()
        return await retain(*args, **kwargs)

    monkeypatch.setattr(queries, "mark_artifacts_attached", pausing_retain)
    write = asyncio.create_task(env.document(rich=figure(late), title="In time"))
    try:
        await asyncio.wait_for(retaining.wait(), timeout=10)
        await asyncio.sleep(1.2)
        sweep = asyncio.create_task(cleanup.run_once())
        expiry_waited = await _blocked(sweep)
    finally:
        resume.set()
    await write
    await sweep
    assert expiry_waited
    assert await env.status(late) == "attached"


async def test_media_reaped_before_indexing_fails_the_publication(pg_env, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import sqlalchemy as sa

    from cognis.core import content_references

    env = pg_env
    upload = await env.file(status="temporary")
    async with env.factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == upload)
            .values(expires_at=datetime.now(UTC) + timedelta(seconds=1))
        )
        await session.commit()
    paused, resume = asyncio.Event(), asyncio.Event()
    resolve = content_references.resolve_references

    async def pausing_resolve(*args, **kwargs):
        paused.set()
        await resume.wait()
        return await resolve(*args, **kwargs)

    monkeypatch.setattr(content_references, "resolve_references", pausing_resolve)
    rich = {"type": "report", "blocks": [{"type": "figure", "media": {"ref": upload}}]}
    write = asyncio.create_task(env.document(rich=rich, title="Authorized, then reaped"))
    try:
        await asyncio.wait_for(paused.wait(), timeout=10)
        await asyncio.sleep(1.2)
        cleanup = ArtifactMaintenanceService(session_factory=env.factory, artifact_store=env.store)
        await asyncio.wait_for(cleanup.run_once(), timeout=10)
        assert await env.status(upload) == "gone"
    finally:
        resume.set()
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await write


async def test_expiry_and_publication_lock_several_uploads_in_one_order(pg_env, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import sqlalchemy as sa

    from cognis.core import artifact_maintenance
    from cognis.store import document_locks

    env = pg_env
    # The upload with the higher ID expires first.
    low, high = "art_" + "0" * 31 + "1", "art_" + "f" * 32
    now = datetime.now(UTC)
    for ref, expires_in in ((low, 1.0), (high, 0.9)):
        await env.file(ref, status="temporary")
        async with env.factory() as session:
            await session.execute(
                sa.update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id == ref)
                .values(expires_at=now + timedelta(seconds=expires_in))
            )
            await session.commit()

    paused, resume = asyncio.Event(), asyncio.Event()
    lock = document_locks.lock_document_lineages

    async def pausing_lock(session, model, lineage_ids, *, shared=False):
        if shared and lineage_ids and not paused.is_set():
            paused.set()
            await resume.wait()
        await lock(session, model, lineage_ids, shared=shared)

    claimed, go = asyncio.Event(), asyncio.Event()
    claim = artifact_maintenance.claim_artifact_cleanup

    async def pausing_claim(session, row, *, now):
        result = await claim(session, row, now=now)
        if not claimed.is_set():
            claimed.set()
            await go.wait()
        return result

    monkeypatch.setattr(document_locks, "lock_document_lineages", pausing_lock)
    monkeypatch.setattr(artifact_maintenance, "claim_artifact_cleanup", pausing_claim)
    rich = {
        "type": "report",
        "blocks": [
            {"type": "figure", "media": {"ref": low}},
            {"type": "figure", "media": {"ref": high}},
        ],
    }
    write = asyncio.create_task(env.document(rich=rich, title="Two uploads"))
    sweep: asyncio.Task | None = None
    try:
        await asyncio.wait_for(paused.wait(), timeout=10)
        await asyncio.sleep(1.2)
        cleanup = ArtifactMaintenanceService(session_factory=env.factory, artifact_store=env.store)
        sweep = asyncio.create_task(cleanup.run_once())
        await asyncio.wait_for(claimed.wait(), timeout=10)
        resume.set()
        await asyncio.sleep(0.3)
    finally:
        resume.set()
        go.set()
    assert sweep is not None
    await asyncio.wait_for(sweep, timeout=15)
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await asyncio.wait_for(write, timeout=15)
    assert (await env.status(low), await env.status(high)) == ("gone", "gone")
