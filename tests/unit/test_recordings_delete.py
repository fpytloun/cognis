"""Recording delete: owner-only, whole family, revoked playback, settled byte reclamation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.core.recordings import service as recording_service
from cognis.store.models import (
    ArtifactRecordRow,
    RecordingRow,
    RecordingSegmentPartRow,
    RecordingSegmentRow,
)
from tests.unit.recording_fixtures import (
    OTHER,
    OWNER,
    create_payload,
    headers,
    make_client,
    seed_users,
    upload_segment,
)

AUDIO = b"RIFF" + b"\x00" * 4000


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    with make_client(monkeypatch, tmp_path) as test_client:
        seed_users(test_client, OWNER, OTHER)
        yield test_client


def _db(client, fn):
    app: Any = client.app

    async def run():
        async with app.state.session_factory() as session:
            result = await fn(session)
            await session.commit()
            return result

    return client.portal.call(run)


def _finalized(client) -> tuple[str, str]:
    created = client.post("/api/v1/recordings", json=create_payload(), headers=headers(client))
    recording_id = created.json()["recording_id"]
    upload_segment(client, recording_id, AUDIO)
    client.post(f"/api/v1/recordings/{recording_id}/finalize", json={}, headers=headers(client))
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    return recording_id, view["segments"][0]["audio_url"]


def _family(client, recording_id: str) -> list[ArtifactRecordRow]:
    async def load(db):
        return (
            await db.scalars(
                sa.select(ArtifactRecordRow).where(
                    sa.or_(
                        ArtifactRecordRow.artifact_id == recording_id,
                        ArtifactRecordRow.source_anchor == recording_id,
                    )
                )
            )
        ).all()

    return list(_db(client, load))


def _maintenance(client) -> None:
    app: Any = client.app
    service = ArtifactMaintenanceService(
        session_factory=app.state.session_factory,
        artifact_store=app.state.artifact_store,
        recordings=app.state.recordings,
    )
    client.portal.call(service.run_once)


def test_owner_delete_removes_the_family_and_revokes_playback(client) -> None:
    recording_id, audio_url = _finalized(client)
    path = audio_url.split("://", 1)[1].split("/", 1)[1]
    played = client.get("/" + path, headers={"Range": "bytes=0-9"})
    assert played.status_code == 206
    assert played.headers["cache-control"] == "private, no-store"

    deleted = client.delete(f"/api/v1/recordings/{recording_id}", headers=headers(client))
    assert deleted.status_code == 204
    assert (
        client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).status_code == 404
    )
    assert (
        client.delete(f"/api/v1/recordings/{recording_id}", headers=headers(client)).status_code
        == 404
    )
    assert client.get("/" + path).status_code == 404
    assert client.get("/" + path, headers={"Range": "bytes=0-9"}).status_code == 404

    family = _family(client, recording_id)
    assert family and {row.status for row in family} == {"deleted"}

    async def rows(db):
        return (
            await db.get(RecordingRow, recording_id),
            (await db.scalars(sa.select(RecordingSegmentRow))).all(),
            (await db.scalars(sa.select(RecordingSegmentPartRow))).all(),
        )

    recording, segments, parts = _db(client, rows)
    assert recording is None and list(segments) == [] and list(parts) == []


def test_only_the_owner_may_delete(client, monkeypatch: pytest.MonkeyPatch) -> None:
    recording_id, _ = _finalized(client)
    stranger = client.delete(f"/api/v1/recordings/{recording_id}", headers=headers(client, OTHER))
    assert stranger.status_code == 404

    async def reader(db, row, email):
        return email in {OWNER, OTHER}

    monkeypatch.setattr(recording_service, "person_may_read_document", reader)
    shared = client.delete(f"/api/v1/recordings/{recording_id}", headers=headers(client, OTHER))
    assert shared.status_code == 403
    assert (
        client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).status_code == 200
    )


def test_a_late_writer_leaves_no_bytes_after_the_settle_pass(client) -> None:
    recording_id, _ = _finalized(client)
    segment = next(r for r in _family(client, recording_id) if r.purpose == "recording_segment")
    client.delete(f"/api/v1/recordings/{recording_id}", headers=headers(client))
    app: Any = client.app
    store = app.state.artifact_store

    _maintenance(client)
    # Tombstones stay until writes have settled.
    assert {row.status for row in _family(client, recording_id)} == {"deleted"}
    assert not client.portal.call(
        store.async_exists, segment.namespace, segment.object_id, segment.filename
    )

    # A worker that died after its storage call wrote bytes under the prefix.
    client.portal.call(
        store.async_save,
        segment.namespace,
        segment.object_id,
        segment.filename,
        b"late bytes",
        "audio/wav",
    )

    async def backdate(db):
        # 31 minutes pass: the delete and the parked second-pass time are both behind us.
        await db.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.status == "deleted")
            .values(
                deleted_at=datetime.now(UTC) - timedelta(minutes=31),
                updated_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )

    _db(client, backdate)
    _maintenance(client)
    assert not client.portal.call(
        store.async_exists, segment.namespace, segment.object_id, segment.filename
    )
    assert _family(client, recording_id) == []


def test_a_new_delete_is_reclaimed_behind_a_backlog_of_settling_tombstones(client) -> None:
    # More fresh tombstones than one sweep takes, all older than the new delete.
    older = datetime.now(UTC) - timedelta(minutes=5)

    async def backlog(db):
        db.add_all(
            ArtifactRecordRow(
                artifact_id=f"art_backlog{i:05d}",
                namespace="recordings",
                object_id=f"art_backlog{i:05d}",
                filename="segment-0000.wav",
                purpose="recording_segment",
                mime_type="audio/wav",
                status="deleted",
                deleted_at=older,
                updated_at=older,
            )
            for i in range(650)
        )

    _db(client, backlog)
    recording_id, _ = _finalized(client)
    segment = next(r for r in _family(client, recording_id) if r.purpose == "recording_segment")
    client.delete(f"/api/v1/recordings/{recording_id}", headers=headers(client))
    app: Any = client.app
    store = app.state.artifact_store
    assert client.portal.call(
        store.async_exists, segment.namespace, segment.object_id, segment.filename
    )

    _maintenance(client)
    _maintenance(client)
    assert not client.portal.call(
        store.async_exists, segment.namespace, segment.object_id, segment.filename
    )
