"""Liveness is a positive list: a status nobody listed is invisible on every read surface.

A future lifecycle status (for example a trash state) must not become readable
just because a read path only excluded ``deleted``.
"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

import pytest
import sqlalchemy as sa

from cognis.api.routes.artifacts import router as artifacts_router
from cognis.core.artifact_access import readable_artifact_ids, readable_deliverable_ids
from cognis.core.deliverable_links import signed_deliverable_view_link
from cognis.core.deliverable_reads import readable_deliverables
from cognis.core.project_access import can_project_read_artifact, can_project_read_deliverable
from cognis.store.document_people import person_may_read_document
from cognis.store.models import Agent, ArtifactRecordRow, DeliverableRow
from cognis.store.queries import (
    create_artifact_record,
    get_artifact_lineage_head,
    get_deliverable_lineage_head,
    list_artifact_lineage,
    list_deliverable_lineage,
    list_recent_artifact_records,
    search_artifact_records,
)
from tests.unit.test_library import OWNER, READER, library_app  # noqa: F401 - pytest fixture

UNLISTED = "parked"
HEADERS = {"x-library-user": OWNER}
# The owning agent reading from the document's own chat.
AGENT_CONTEXT = {
    "owner_email": OWNER,
    "agent_id": "library-author",
    "conversation_id": "library-shared",
}


def _relative(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


async def _activate_author(app) -> None:
    async with app.state.session_factory() as session:
        await session.execute(
            sa.update(Agent).where(Agent.agent_id == "library-author").values(status="active")
        )
        await session.commit()


async def _set_status(app, model, key, ref: str, status: str) -> None:
    async with app.state.session_factory() as session:
        await session.execute(sa.update(model).where(key == ref).values(status=status))
        await session.commit()


async def _artifact_surfaces(app, client, ref: str) -> dict[str, object]:
    store = app.state.artifact_store
    async with app.state.session_factory() as session:
        row = await session.get(ArtifactRecordRow, ref)
        namespace, object_id, filename = row.namespace, row.object_id, row.filename
        head = await get_artifact_lineage_head(session, ref)
        revisions = await list_artifact_lineage(session, ref)
        recent = await list_recent_artifact_records(session, owner_email=OWNER, limit=50)
        found = await search_artifact_records(session, owner_email=OWNER, query="liveness")
        readable = await readable_artifact_ids(session, [ref], **AGENT_CONTEXT)
        project_reader = await can_project_read_artifact(session, row, READER)
    signed = store.get_public_url(namespace, object_id, filename, ttl_seconds=600)
    document_link = store.get_document_link_url(ref, ttl_seconds=600, mode="download")
    library = (await client.get("/api/v1/library/items?kind=artifact", headers=HEADERS)).json()
    return {
        "head": head.artifact_id if head else None,
        "revisions": [r.artifact_id for r in revisions],
        "recent": ref in {r.artifact_id for r in recent},
        "search": ref in {r.artifact_id for r in found},
        "readable": ref in readable,
        "project_reader": project_reader,
        "library": ref in {item["id"] for item in library["items"]},
        "library_item": (
            await client.get(f"/api/v1/library/items/artifact/{ref}", headers=HEADERS)
        ).status_code,
        "bytes": (await client.get(f"/api/v1/artifacts/{ref}/bytes", headers=HEADERS)).status_code,
        "signed_url": (
            await client.get(f"/api/v1/artifacts/{ref}/signed-url", headers=HEADERS)
        ).status_code,
        "signed_bytes": (await client.get(_relative(signed))).status_code,
        "document_link": (
            await client.get(_relative(document_link), follow_redirects=True)
        ).status_code,
    }


async def test_unlisted_artifact_status_is_invisible_on_every_read_surface(library_app):  # noqa: F811
    app, client = library_app
    app.include_router(artifacts_router)
    await _activate_author(app)
    ref = "art_liveness_report"
    async with app.state.session_factory() as session:
        app.state.artifact_store.save(
            "artifacts", ref, "liveness.txt", b"liveness", "text/plain", OWNER
        )
        await create_artifact_record(
            session,
            artifact_id=ref,
            namespace="artifacts",
            object_id=ref,
            filename="liveness.txt",
            owner_email=OWNER,
            purpose="artifact_publish",
            kind="file",
            mime_type="text/plain",
            size_bytes=8,
            status="attached",
            message_role="assistant",
            lineage_id=ref,
            owner_agent_id="library-author",
            conversation_id="library-shared",
        )
        await session.commit()

    assert await _artifact_surfaces(app, client, ref) == {
        "head": ref,
        "revisions": [ref],
        "recent": True,
        "search": True,
        "readable": True,
        "project_reader": True,
        "library": True,
        "library_item": 200,
        "bytes": 200,
        "signed_url": 200,
        "signed_bytes": 200,
        "document_link": 200,
    }

    await _set_status(app, ArtifactRecordRow, ArtifactRecordRow.artifact_id, ref, UNLISTED)

    assert await _artifact_surfaces(app, client, ref) == {
        "head": None,
        "revisions": [],
        "recent": False,
        "search": False,
        "readable": False,
        "project_reader": False,
        "library": False,
        "library_item": 404,
        "bytes": 404,
        "signed_url": 404,
        "signed_bytes": 404,
        "document_link": 404,
    }


async def _deliverable_surfaces(app, client, ref: str) -> dict[str, object]:
    async with app.state.session_factory() as session:
        row = await session.get(DeliverableRow, ref)
        lineage = row.lineage_id or ref
        head = await get_deliverable_lineage_head(session, lineage)
        revisions = await list_deliverable_lineage(session, lineage)
        grouped = await readable_deliverables(session, [ref], OWNER, allow_unscoped_ref=True)
        readable = await readable_deliverable_ids(session, [ref], **AGENT_CONTEXT)
        project_reader = await can_project_read_deliverable(session, row, READER)
        # The deliverable's artifact mirror serves the same bytes to people.
        mirror = await session.get(ArtifactRecordRow, ref)
        mirror_readable = await person_may_read_document(session, mirror, OWNER)
        mirror_agent = await readable_artifact_ids(session, [ref], **AGENT_CONTEXT)
    library = (await client.get("/api/v1/library/items?kind=deliverable", headers=HEADERS)).json()
    share = signed_deliverable_view_link(app.state.artifact_store, ref)
    token = unquote(share.url.rsplit("/", 1)[1])
    return {
        "head": head.deliverable_id if head else None,
        "revisions": [r.deliverable_id for r in revisions],
        "readable_deliverables": ref in grouped,
        "readable": ref in readable,
        "project_reader": project_reader,
        "library": ref in {item["id"] for item in library["items"]},
        "library_item": (
            await client.get(f"/api/v1/library/items/deliverable/{ref}", headers=HEADERS)
        ).status_code,
        "library_content": (
            await client.get(f"/api/v1/library/deliverables/{ref}/content", headers=HEADERS)
        ).status_code,
        "document": (await client.get(f"/api/v1/deliverables/{ref}", headers=HEADERS)).status_code,
        "revision_history": (
            await client.get(f"/api/v1/deliverables/{ref}/revisions", headers=HEADERS)
        ).status_code,
        "public_view": (await client.get(f"/api/v1/deliverables/share/{token}/view")).status_code,
        "signed_url": (
            await client.get(f"/api/v1/artifacts/{ref}/signed-url", headers=HEADERS)
        ).status_code,
        "mirror_readable": mirror_readable,
        "mirror_agent": ref in mirror_agent,
    }


async def test_unlisted_deliverable_status_is_invisible_on_every_read_surface(library_app):  # noqa: F811
    app, client = library_app
    app.include_router(artifacts_router)
    await _activate_author(app)
    ref = app.state.ids["shared"]
    before = await _deliverable_surfaces(app, client, ref)
    # Every exact-reference surface serves the document before the status change.
    assert before["readable_deliverables"] and before["readable"] and before["project_reader"]
    assert before["library_item"] == before["library_content"] == before["document"] == 200
    assert before["revision_history"] == before["public_view"] == before["signed_url"] == 200
    assert before["mirror_readable"] and before["mirror_agent"]
    # A document link issued for the mirror while the deliverable was readable.
    mirror_link = app.state.artifact_store.get_document_link_url(
        ref, ttl_seconds=600, mode="download"
    )
    redirect = await client.get(_relative(mirror_link))
    assert redirect.headers["location"].startswith(f"/api/v1/artifacts/latest/{ref}/download?")

    await _set_status(app, DeliverableRow, DeliverableRow.deliverable_id, ref, UNLISTED)

    assert await _deliverable_surfaces(app, client, ref) == {
        "head": None,
        "revisions": [],
        "readable_deliverables": False,
        "readable": False,
        "project_reader": False,
        "library": False,
        "library_item": 404,
        "library_content": 404,
        "document": 404,
        "revision_history": 404,
        "public_view": 404,
        "signed_url": 404,
        "mirror_readable": False,
        "mirror_agent": False,
    }
    assert (await client.get(_relative(mirror_link), follow_redirects=True)).status_code == 404


@pytest.mark.parametrize("status", ["superseded", "rejected"])
async def test_replaced_and_rejected_outputs_stay_readable_by_exact_reference(
    library_app,  # noqa: F811
    status,
):
    app, client = library_app
    app.include_router(artifacts_router)
    await _activate_author(app)
    ref = app.state.ids["shared"]
    await _set_status(app, DeliverableRow, DeliverableRow.deliverable_id, ref, status)

    surfaces = await _deliverable_surfaces(app, client, ref)
    # Not a live head, but still openable by its exact dlv_ reference.
    assert (surfaces["head"], surfaces["library"]) == (None, False)
    assert surfaces["readable_deliverables"] and surfaces["readable"] and surfaces["project_reader"]
    assert surfaces["library_item"] == surfaces["document"] == 200
    assert surfaces["revision_history"] == surfaces["signed_url"] == 200
    assert surfaces["mirror_readable"] and surfaces["mirror_agent"]
