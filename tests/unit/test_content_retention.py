"""Automatic expiry never removes an upload that something uses.

A temporary upload expires after a day unless something holds it. A document that
shows it as a custom view or only links to it holds it like a formal attachment.
Uses recorded before that rule existed are found by the expiry pass itself, which
waits while any document revision is not yet indexed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.store.models import ArtifactRecordRow
from tests.unit.content_trash_env import trash_env  # noqa: F401 - fixture
from tests.unit.test_content_references import _stored_revision


async def _upload(env, *, content: bytes, mime: str, expires_in: timedelta) -> str:
    ref = await env.file(content=content, mime=mime, kind="file", status="temporary")
    async with env.factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == ref)
            .values(expires_at=datetime.now(UTC) + expires_in)
        )
        await session.commit()
    return ref


async def _state(env, ref: str) -> tuple[str, datetime | None] | str:
    async with env.factory() as session:
        row = await session.get(ArtifactRecordRow, ref)
        return "gone" if row is None else (row.status, row.expires_at)


async def test_a_document_holds_the_uploads_it_shows_or_links(trash_env):  # noqa: F811
    env = trash_env
    view = await _upload(
        env, content=b"<p>view</p>", mime="text/html", expires_in=timedelta(days=1)
    )
    linked = await _upload(env, content=b"notes", mime="text/plain", expires_in=timedelta(days=1))
    stray = await _upload(
        env, content=b"stray", mime="text/plain", expires_in=-timedelta(minutes=1)
    )
    await env.document(
        rich={
            "type": "report",
            "blocks": [{"type": "custom", "title": "View", "source_artifact": view}],
        },
        content=f"[notes](/api/v1/artifacts/{linked}/bytes)",
    )
    assert await _state(env, view) == ("attached", None)
    assert await _state(env, linked) == ("attached", None)

    await ArtifactMaintenanceService(
        session_factory=env.factory, artifact_store=env.store
    ).run_once()
    assert await _state(env, view) == ("attached", None)
    assert await _state(env, linked) == ("attached", None)
    assert await _state(env, stray) == "gone"


async def test_expiry_keeps_an_expired_upload_that_an_older_document_uses(trash_env):  # noqa: F811
    env = trash_env
    expired = -timedelta(minutes=1)
    linked = await _upload(env, content=b"notes", mime="text/plain", expires_in=expired)
    stray = await _upload(env, content=b"stray", mime="text/plain", expires_in=expired)
    # Written by an earlier release: never indexed, and the upload never held.
    await _stored_revision(
        env, rich=None, content=f"[notes](/api/v1/artifacts/{linked}/bytes)", status="delivered"
    )
    # A draft replaced by an earlier release lost its payload; it must not stall the index.
    lost = await _stored_revision(env, rich=None, content="# Lost", status="superseded")
    await env.store.async_delete_object("deliverables", lost)
    maintenance = ArtifactMaintenanceService(session_factory=env.factory, artifact_store=env.store)

    # Until the index knows every use, nothing expires.
    await maintenance.run_once()
    assert (await _state(env, linked))[0] == "temporary"
    assert (await _state(env, stray))[0] == "temporary"

    # The Trash sweep indexes what is pending, then expiry finds the link.
    swept = await env.service.run_once()
    assert swept.indexed == 2
    await maintenance.run_once()
    assert await _state(env, linked) == ("attached", None)
    assert await _state(env, stray) == "gone"
