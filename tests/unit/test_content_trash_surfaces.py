"""Trashed content is unavailable on every read surface, and comes back on restore.

People who could see it get an honest ``in_trash`` answer with the restore
deadline; everyone else keeps the existing not-found answer.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import sqlalchemy as sa

from cognis.api.routes.artifacts import router as artifacts_router
from cognis.core.artifact_access import unavailable_content_message
from cognis.core.content_lifecycle import ContentLifecycleService, LifecycleActor
from cognis.core.rich_sources import resolve_sources
from cognis.models.deliverable import RichPayloadValidationError
from cognis.store.models import ArtifactRecordRow, DeliverableRow
from cognis.store.queries import create_artifact_record
from tests.unit.test_content_liveness import (
    _activate_author,
    _artifact_surfaces,
    _deliverable_surfaces,
)
from tests.unit.test_library import OUTSIDER, OWNER, READER, library_app  # noqa: F401

HEADERS = {"x-library-user": OWNER}
OWNER_PERSON = LifecycleActor(kind="person", email=OWNER)


def _relative(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


def _service(app) -> ContentLifecycleService:
    return ContentLifecycleService(
        session_factory=app.state.session_factory, artifact_store=app.state.artifact_store
    )


async def _file(app, ref: str, *, lineage_id: str | None = None, revision: int = 1) -> None:
    app.state.artifact_store.save("artifacts", ref, "trash.txt", b"trash me", "text/plain", OWNER)
    async with app.state.session_factory() as session:
        await create_artifact_record(
            session,
            artifact_id=ref,
            namespace="artifacts",
            object_id=ref,
            filename="trash.txt",
            owner_email=OWNER,
            purpose="artifact_publish",
            kind="file",
            mime_type="text/plain",
            size_bytes=8,
            status="attached",
            lineage_id=lineage_id or ref,
            revision=revision,
            supersedes_artifact_id=lineage_id if revision > 1 else None,
            owner_agent_id="library-author",
            project_id="library-project",
        )
        await session.commit()


async def _error(client, url: str, user: str) -> tuple[int, str]:
    response = await client.get(url, headers={"x-library-user": user})
    body = response.json()
    return response.status_code, body.get("detail", body).get("code")


async def test_a_trashed_file_is_unavailable_everywhere_until_restored(library_app):  # noqa: F811
    app, client = library_app
    app.include_router(artifacts_router)
    await _activate_author(app)
    ref = "art_trash_surfaces"
    await _file(app, ref)
    before = await _artifact_surfaces(app, client, ref)
    signed = app.state.artifact_store.get_public_url("artifacts", ref, "trash.txt", ttl_seconds=600)

    entry = (await _service(app).trash(OWNER_PERSON, "artifact", ref)).entry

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
    # A signed URL issued before the delete no longer redeems.
    assert (await client.get(_relative(signed))).status_code == 404
    # People who could see it learn it is in Trash; others learn nothing.
    for user in (OWNER, READER):
        assert await _error(client, f"/api/v1/library/items/artifact/{ref}", user) == (
            404,
            "in_trash",
        )
        assert await _error(client, f"/api/v1/artifacts/{ref}/bytes", user) == (404, "in_trash")
    assert await _error(client, f"/api/v1/library/items/artifact/{ref}", OUTSIDER) == (
        404,
        "not_found",
    )
    deadline = entry.purge_after.strftime("%Y-%m-%d %H:%M UTC")
    agent_message = await unavailable_content_message(
        app.state.session_factory,
        ref,
        user_email=OWNER,
        agent_id="library-author",
        conversation_id="library-shared",
    )
    assert agent_message == (
        f"Access denied: {ref} is in Trash, restorable until {deadline}. Its owner can restore it."
    )

    await _service(app).restore(OWNER_PERSON, entry.trash_id)
    assert await _artifact_surfaces(app, client, ref) == before


async def test_a_trashed_document_is_unavailable_everywhere_until_restored(library_app):  # noqa: F811
    app, client = library_app
    app.include_router(artifacts_router)
    await _activate_author(app)
    ref = app.state.ids["shared"]
    before = await _deliverable_surfaces(app, client, ref)
    # A document link issued for the mirror while the deliverable was readable.
    mirror_link = app.state.artifact_store.get_document_link_url(
        ref, ttl_seconds=600, mode="download"
    )
    redirect = await client.get(_relative(mirror_link))
    assert redirect.headers["location"].startswith(f"/api/v1/artifacts/latest/{ref}/download?")

    entry = (await _service(app).trash(OWNER_PERSON, "deliverable", ref)).entry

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
    for url in (
        f"/api/v1/deliverables/{ref}",
        f"/api/v1/library/deliverables/{ref}/content",
        f"/api/v1/deliverables/{ref}/media/media_{'0' * 24}",
    ):
        assert await _error(client, url, OWNER) == (404, "in_trash"), url
        assert await _error(client, url, OUTSIDER) == (404, "not_found"), url

    await _service(app).restore(OWNER_PERSON, entry.trash_id)
    assert await _deliverable_surfaces(app, client, ref) == before


async def test_a_raw_signed_mirror_url_needs_a_readable_document(library_app):  # noqa: F811
    app, client = library_app
    app.include_router(artifacts_router)
    ref = app.state.ids["shared"]
    async with app.state.session_factory() as session:
        mirror = await session.get(ArtifactRecordRow, ref)
        raw = app.state.artifact_store.get_public_url(
            "deliverables", ref, mirror.filename, ttl_seconds=600
        )
        # Only the deliverable leaves; its mirror row is still attached.
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == ref)
            .values(status="trashed")
        )
        await session.commit()
    assert (await client.get(_relative(raw))).status_code == 404


async def test_a_data_source_never_falls_back_to_an_older_revision(library_app):  # noqa: F811
    app, _client = library_app
    root, head = "art_" + "1" * 32, "art_" + "2" * 32
    await _file(app, root)
    await _file(app, head, lineage_id=root, revision=2)
    declarations = {"rows": {"artifact": root}}
    context = {"owner_email": OWNER, "agent_id": "library-author", "conversation_id": None}
    await _activate_author(app)
    async with app.state.session_factory() as session:
        resolved = await resolve_sources(session, declarations, **context)
    assert resolved["rows"].artifact_id == head
    # The root revision may go (nothing pins it); the source still reads the head.
    await _service(app).trash(OWNER_PERSON, "artifact", root, scope="revision")
    async with app.state.session_factory() as session:
        resolved = await resolve_sources(session, declarations, **context)
    assert resolved["rows"].artifact_id == head
    # A head in Trash makes the source unavailable instead of resurrecting the root.
    async with app.state.session_factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id.in_([root, head]))
            .values(status="attached")
        )
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == head)
            .values(status="trashed")
        )
        await session.commit()
        try:
            await resolve_sources(session, declarations, **context)
        except RichPayloadValidationError as exc:
            assert exc.reason == "rich_source_unavailable"
        else:
            raise AssertionError("a trashed head must not resolve to an older revision")
