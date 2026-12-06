"""A lineage head is its highest live revision, also when a middle revision is not live.

Each test builds revisions 1, 2 and 3 of one document, then gives revision 2 a
status outside the live lists. Revision 1 then has no live direct successor, but
it is not a head: revision 3 is the only head on every surface that shows
"the latest revision".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from cognis.models.deliverable import DeliverableRevisionError
from cognis.store.models import Agent, ArtifactRecordRow, DeliverableRow
from cognis.store.project_queries import (
    latest_visible_projects_activity,
    list_project_artifacts,
    list_project_deliverables,
)
from cognis.store.queries import (
    create_artifact_record,
    create_deliverable,
    create_step_run,
    create_task,
    discover_task_deliverables,
    get_artifact_lineage_head,
    get_deliverable_lineage_head,
    get_deliverable_lineage_summaries,
    list_recent_artifact_records,
    search_artifact_records,
)
from tests.unit.test_library import OWNER, library_app  # noqa: F401 - pytest fixture

PROJECT = "library-project"
NOT_LIVE = "parked"
HEADERS = {"x-library-user": OWNER}
# Revision 1 is the newest by time, so a second head would win every recency order.
OLD_ROOT_TIME = datetime(2030, 1, 1, tzinfo=UTC)


async def _deliverable_lineage(app, *, task: bool) -> list[str]:
    ids: list[str] = []
    async with app.state.session_factory() as session:
        step_run_id = None
        if task:
            row = await create_task(
                session,
                created_by=OWNER,
                agent_id="library-author",
                title="Head rule task",
                project_id=PROJECT,
            )
            step = await create_step_run(
                session,
                task_id=row.task_id,
                step_name="report",
                step_type="run",
                agent_id="library-author",
            )
            step_run_id = step.step_run_id
        for index in range(3):
            created = await create_deliverable(
                session,
                step_run_id=step_run_id,
                conversation_id=None if task else "library-shared",
                content=f"# Head rule {index + 1}",
                title="Head rule report",
                artifact_store=app.state.artifact_store,
                published_owner_email=OWNER,
                supersedes_deliverable_id=ids[-1] if ids else None,
                project_id=PROJECT,
            )
            created.status = "delivered"
            await session.flush()
            ids.append(created.deliverable_id)
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == ids[0])
            .values(created_at=OLD_ROOT_TIME)
        )
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == ids[1])
            .values(status=NOT_LIVE)
        )
        await session.commit()
    return ids


async def _artifact_lineage(app) -> list[str]:
    ids = [f"art_head_rule_{index}" for index in range(1, 4)]
    async with app.state.session_factory() as session:
        for index, ref in enumerate(ids, start=1):
            await create_artifact_record(
                session,
                artifact_id=ref,
                namespace="artifacts",
                object_id=ref,
                filename="head-rule.txt",
                owner_email=OWNER,
                owner_agent_id="library-author",
                purpose="artifact_publish",
                kind="file",
                mime_type="text/plain",
                size_bytes=4,
                status="attached",
                message_role="assistant",
                conversation_id="library-shared",
                lineage_id=ids[0],
                revision=index,
                supersedes_artifact_id=ids[index - 2] if index > 1 else None,
                project_id=PROJECT,
            )
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == ids[0])
            .values(created_at=OLD_ROOT_TIME)
        )
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == ids[1])
            .values(status=NOT_LIVE)
        )
        await session.commit()
    return ids


async def test_deliverable_head_resolution_and_summary(library_app):  # noqa: F811
    app, _ = library_app
    first, _, third = await _deliverable_lineage(app, task=False)
    async with app.state.session_factory() as session:
        head = await get_deliverable_lineage_head(session, first)
        root = await session.get(DeliverableRow, first)
        summary = (await get_deliverable_lineage_summaries(session, [root]))[first]
    assert head.deliverable_id == third
    assert (summary.latest_deliverable_id, summary.revision_count) == (third, 2)


async def test_revision_target_must_be_the_head(library_app):  # noqa: F811
    app, _ = library_app
    first, _, third = await _deliverable_lineage(app, task=False)
    async with app.state.session_factory() as session:
        with pytest.raises(DeliverableRevisionError) as denied:
            await create_deliverable(
                session,
                conversation_id="library-shared",
                content="# Fork",
                artifact_store=app.state.artifact_store,
                published_owner_email=OWNER,
                supersedes_deliverable_id=first,
            )
    assert denied.value.code == "supersedes_not_latest"
    assert denied.value.latest_deliverable_id == third


async def test_library_lists_one_deliverable_head(library_app):  # noqa: F811
    app, client = library_app
    first, _, third = await _deliverable_lineage(app, task=False)
    items = (await client.get("/api/v1/library/items?kind=deliverable", headers=HEADERS)).json()
    ids = {item["id"] for item in items["items"]}
    assert third in ids and first not in ids


async def test_artifact_discovery_hides_older_deliverable_revisions(library_app):  # noqa: F811
    app, _ = library_app
    first, middle, third = await _deliverable_lineage(app, task=False)
    async with app.state.session_factory() as session:
        recent = await list_recent_artifact_records(session, owner_email=OWNER, limit=50)
        found = await search_artifact_records(session, owner_email=OWNER, query="head rule")
    for rows in (recent, found):
        ids = {row.artifact_id for row in rows}
        # The middle revision's mirror artifact is live; its deliverable is not.
        assert third in ids and first not in ids and middle not in ids


async def test_task_deliverable_discovery_finds_one_head(library_app):  # noqa: F811
    app, _ = library_app
    first, _, third = await _deliverable_lineage(app, task=True)
    async with app.state.session_factory() as session:
        found = await discover_task_deliverables(
            session, owner_email=OWNER, access_predicate=sa.true()
        )
    assert [row.deliverable_id for row in found] == [third]


async def test_project_deliverables_and_activity_use_one_head(library_app):  # noqa: F811
    app, _ = library_app
    async with app.state.session_factory() as session:
        # The fixture's documents and chats must not mask the lineage under test.
        await session.execute(sa.update(DeliverableRow).values(project_id=None))
        await session.execute(
            sa.update(Agent).where(Agent.agent_id == "library-author").values(status="active")
        )
        await session.commit()
    first, _, third = await _deliverable_lineage(app, task=False)
    async with app.state.session_factory() as session:
        listed = await list_project_deliverables(session, PROJECT, viewer_email=OWNER)
        activity = await latest_visible_projects_activity(session, [PROJECT], viewer_email=OWNER)
    ids = [row.deliverable_id for row, _ in listed]
    assert third in ids and first not in ids
    assert activity[PROJECT] < OLD_ROOT_TIME - timedelta(days=1)


async def test_artifact_heads_skip_a_non_live_middle_revision(library_app):  # noqa: F811
    app, client = library_app
    first, _, third = await _artifact_lineage(app)
    async with app.state.session_factory() as session:
        head = await get_artifact_lineage_head(session, first)
        project = await list_project_artifacts(session, PROJECT, viewer_email=OWNER)
        recent = await list_recent_artifact_records(session, owner_email=OWNER, limit=50)
        activity = await latest_visible_projects_activity(session, [PROJECT], viewer_email=OWNER)
    assert head.artifact_id == third
    for rows in (project, recent):
        ids = {row.artifact_id for row in rows}
        assert third in ids and first not in ids
    assert activity[PROJECT] < OLD_ROOT_TIME - timedelta(days=1)
    library = (await client.get("/api/v1/library/items?kind=artifact", headers=HEADERS)).json()
    assert [item["id"] for item in library["items"]] == [third]


async def test_a_root_without_lineage_id_is_its_own_head(library_app):  # noqa: F811
    app, _ = library_app
    async with app.state.session_factory() as session:
        document = await create_deliverable(
            session,
            conversation_id="library-shared",
            content="# Legacy root",
            artifact_store=app.state.artifact_store,
            published_owner_email=OWNER,
        )
        document.status = "delivered"
        await create_artifact_record(
            session,
            artifact_id="art_legacy_root",
            namespace="artifacts",
            object_id="art_legacy_root",
            filename="legacy.txt",
            owner_email=OWNER,
            owner_agent_id="library-author",
            purpose="artifact_publish",
            kind="file",
            mime_type="text/plain",
            size_bytes=4,
            status="attached",
            message_role="assistant",
            conversation_id="library-shared",
        )
        await session.flush()
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == document.deliverable_id)
            .values(lineage_id=None)
        )
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == "art_legacy_root")
            .values(lineage_id=None)
        )
        await session.commit()
        document_id = document.deliverable_id
    async with app.state.session_factory() as session:
        document_head = await get_deliverable_lineage_head(session, document_id)
        artifact_head = await get_artifact_lineage_head(session, "art_legacy_root")
    assert document_head is not None and document_head.deliverable_id == document_id
    assert artifact_head is not None and artifact_head.artifact_id == "art_legacy_root"
