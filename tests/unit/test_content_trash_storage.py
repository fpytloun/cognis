"""Trash keeps bytes; purge releases them only through the store, after the period.

Runs on the filesystem store and, with ``COGNIS_BINARY_TEST_S3_ENDPOINT`` set, on a
task-owned loopback S3 service (MinIO). The storage inventory keeps reporting only:
trashed rows are neither orphans nor missing, and it deletes nothing.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from cognis.core import storage_inventory
from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.core.storage_inventory import StorageInventoryService
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.models import DeliverableRow, Task
from cognis.store.queries import create_deliverable, create_step_run, create_task
from tests.unit.content_trash_env import AGENT, OWNER, build_env, person
from tests.unit.test_storage_inventory import location  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def no_grace(monkeypatch):
    # Everything in the fixture was written before the inventory runs.
    monkeypatch.setattr(storage_inventory, "GRACE", timedelta(0))


def _keys(listing: dict[str, int], prefix: str) -> set[str]:
    return {key for key in listing if key.startswith(f"{prefix}/")}


async def test_purge_releases_bytes_through_the_store_only_after_the_period(
    tmp_path,
    location,  # noqa: F811
):
    env = await build_env(tmp_path, store=location.store)
    html = await env.file(content=b"<p>only here</p>", mime="text/html", kind="file")
    kept = await env.file(content=b"<p>stays</p>", mime="text/html", kind="file")
    report = await env.document(
        rich={
            "type": "report",
            "blocks": [{"type": "custom", "title": "A", "source_artifact": html}],
        }
    )
    written = location.listing()
    assert _keys(written, f"deliverables/{report}") and _keys(written, f"artifacts/{html}")

    trashed = await env.service.trash(
        person(), "deliverable", report, include_exclusive_dependencies=True
    )
    await env.service.trash(person(), "artifact", kept)
    assert location.listing() == written

    inventory = StorageInventoryService(session_factory=env.factory, artifact_store=env.store)
    found = await inventory.run_once()
    # Trashed rows still own their prefixes: no stray, nothing missing, nothing removed.
    assert (found.orphan_objects, found.missing_rows) == (0, 0)
    assert location.listing() == written

    reaper = ArtifactMaintenanceService(session_factory=env.factory, artifact_store=env.store)
    await env.service.run_once(now=trashed.entry.purge_after - timedelta(seconds=1))
    await reaper.run_once()
    assert location.listing() == written

    # The file was trashed later, so its own period has not ended yet.
    swept = await env.service.run_once(now=trashed.entry.purge_after)
    assert swept.purged == 1
    # Purge only tombstones: bytes stay until the reaper releases them.
    assert location.listing() == written
    await reaper.run_once()
    remaining = location.listing()
    assert not _keys(remaining, f"deliverables/{report}")
    assert not _keys(remaining, f"artifacts/{html}")
    # The file trashed on its own is still restorable, with its bytes.
    assert _keys(remaining, f"artifacts/{kept}") == _keys(written, f"artifacts/{kept}")
    for ref in (report, html):
        assert await env.status(ref) == "gone"
    assert await env.status(kept) == "trashed"

    after = await inventory.run_once()
    assert (after.orphan_objects, after.missing_rows) == (0, 0)


async def test_a_replaced_draft_keeps_its_payload_while_a_document_uses_it(
    tmp_path,
    location,  # noqa: F811
):
    env = await build_env(tmp_path, store=location.store)
    async with env.factory() as session:
        await create_task(
            session, task_id="task-drafts", created_by=OWNER, agent_id=AGENT, title="Drafts"
        )
        drafts: dict[str, str] = {}
        # The cited draft links to the chained one, which nothing else uses.
        for step_run_id, content in (
            ("sr-plain", "# First"),
            ("sr-chained", "# First"),
            ("sr-cited", "See [the other draft](/api/v1/deliverables/{chained})"),
        ):
            await create_step_run(
                session,
                step_run_id=step_run_id,
                task_id="task-drafts",
                step_name=step_run_id,
                step_type="direct",
                agent_id=AGENT,
            )
            row = await create_deliverable(
                session,
                step_run_id=step_run_id,
                content=content.format(chained=drafts.get("sr-chained")),
                artifact_store=env.store,
            )
            drafts[step_run_id] = row.deliverable_id
        await session.commit()
    cited, chained, plain = drafts["sr-cited"], drafts["sr-chained"], drafts["sr-plain"]
    # Another document only links to one draft; a link is a use too.
    citing = await env.document(content=f"See [the draft](/api/v1/deliverables/{cited})")
    async with env.factory() as session:
        for step_run_id in drafts:
            await create_deliverable(
                session, step_run_id=step_run_id, content="# Second", artifact_store=env.store
            )
        await session.commit()
    for ref in drafts.values():
        assert await env.status(ref) == "superseded"
        # Replacing a draft no longer deletes its payload.
        assert _keys(location.listing(), f"deliverables/{ref}")

    reaper = ArtifactMaintenanceService(session_factory=env.factory, artifact_store=env.store)
    # While its task runs, the task may still use its drafts.
    assert (await env.service.run_once()).released_drafts == 0
    async with env.factory() as session:
        await session.execute(
            sa.update(Task).where(Task.task_id == "task-drafts").values(status="completed")
        )
        await session.commit()
    swept = await env.service.run_once()
    await reaper.run_once()
    # In one batch: the cited draft stays, and so does the draft it links to.
    assert swept.released_drafts == 1
    assert await env.status(plain) == "gone"
    assert not _keys(location.listing(), f"deliverables/{plain}")
    async with env.factory() as session:
        for ref in (cited, chained):
            kept = await session.get(DeliverableRow, ref)
            assert kept is not None and kept.status == "superseded"
            await hydrate_deliverable_payload(kept, env.store)
            assert kept.content.startswith(("# First", "See "))

    # Once the citing document is gone, the sweep releases both through the reaper.
    entry = await env.service.trash(person(), "deliverable", citing)
    await env.service.purge_now(person(), entry.entry.trash_id)
    assert (await env.service.run_once()).released_drafts == 2
    assert _keys(location.listing(), f"deliverables/{cited}")
    await reaper.run_once()
    for ref in (cited, chained):
        assert await env.status(ref) == "gone"
        assert not _keys(location.listing(), f"deliverables/{ref}")


async def test_a_trashed_row_without_bytes_is_not_reported_missing(
    tmp_path,
    location,  # noqa: F811
):
    env = await build_env(tmp_path, store=location.store)
    lost = await env.file(content=b"gone soon", mime="text/plain", kind="file")
    await env.service.trash(person(), "artifact", lost)
    await env.store.async_delete_object("artifacts", lost)
    found = await StorageInventoryService(
        session_factory=env.factory, artifact_store=env.store
    ).run_once()
    assert found.missing_rows == 0
