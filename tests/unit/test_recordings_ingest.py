"""Recording ingest through the HTTP API: idempotency, reserved parts, completion, sweep."""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from cognis.core.recordings.service import PART_SIZE
from cognis.store.models import (
    ArtifactRecordRow,
    RecordingRow,
    RecordingSegmentPartRow,
    RecordingSegmentRow,
    RecordingTranscriptionRow,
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


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    with make_client(monkeypatch, tmp_path) as test_client:
        seed_users(test_client, OWNER, OTHER)
        yield test_client


def _create(client, **overrides: Any) -> dict[str, Any]:
    response = client.post(
        "/api/v1/recordings", json=create_payload(**overrides), headers=headers(client)
    )
    assert response.status_code == 201, response.text
    return response.json()


def _declare(client, recording_id: str, data: bytes) -> dict[str, Any]:
    response = client.post(
        f"/api/v1/recordings/{recording_id}/segments",
        json={
            "sequence": 0,
            "offset_ms": 0,
            "mime_type": "audio/wav",
            "size_bytes": len(data),
            "sha256": _sha(data),
        },
        headers=headers(client),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _put(client, recording_id: str, segment_id: str, number: int, part: bytes, sha: str):
    return client.put(
        f"/api/v1/recordings/{recording_id}/segments/{segment_id}/parts/{number}",
        content=part,
        headers={**headers(client), "X-Cognis-Part-SHA256": sha},
    )


def _db(client, fn):
    app: Any = client.app

    async def run():
        async with app.state.session_factory() as session:
            result = await fn(session)
            await session.commit()
            return result

    return client.portal.call(run)


def test_create_is_idempotent_and_conflicts_on_other_payload(client) -> None:
    payload = create_payload()
    first = client.post("/api/v1/recordings", json=payload, headers=headers(client))
    again = client.post("/api/v1/recordings", json=payload, headers=headers(client))
    assert first.status_code == again.status_code == 201
    assert first.json()["recording_id"] == again.json()["recording_id"]
    assert first.json()["status"] == "awaiting_audio"
    changed = client.post(
        "/api/v1/recordings", json={**payload, "duration_ms": 5}, headers=headers(client)
    )
    assert changed.status_code == 409
    other = client.get(
        f"/api/v1/recordings/{first.json()['recording_id']}", headers=headers(client, OTHER)
    )
    assert other.status_code == 404


def test_multi_part_upload_resumes_after_a_dropped_part_and_finalizes(client) -> None:
    recording = _create(client)
    data = os.urandom(PART_SIZE + 4321)
    session = _declare(client, recording["recording_id"], data)
    assert session["part_count"] == 2 and session["received_parts"] == []
    second = data[PART_SIZE:]
    assert (
        _put(
            client, recording["recording_id"], session["segment_id"], 2, second, _sha(second)
        ).status_code
        == 200
    )
    # A body shorter than the part is rejected and leaves the part free to retry.
    first = data[:PART_SIZE]
    short = _put(
        client, recording["recording_id"], session["segment_id"], 1, first[:100], _sha(first)
    )
    assert short.status_code == 422
    status = client.get(
        f"/api/v1/recordings/{recording['recording_id']}/segments/{session['segment_id']}",
        headers=headers(client),
    ).json()
    assert status["received_parts"] == [2]
    incomplete = client.post(
        f"/api/v1/recordings/{recording['recording_id']}/segments/{session['segment_id']}/complete",
        headers=headers(client),
    )
    assert incomplete.status_code == 409
    assert (
        _put(
            client, recording["recording_id"], session["segment_id"], 1, first, _sha(first)
        ).status_code
        == 200
    )
    # Duplicate with the same bytes is a no-op.
    assert (
        _put(
            client, recording["recording_id"], session["segment_id"], 1, first, _sha(first)
        ).status_code
        == 200
    )
    done = client.post(
        f"/api/v1/recordings/{recording['recording_id']}/segments/{session['segment_id']}/complete",
        headers=headers(client),
    )
    assert done.json()["state"] == "completed"
    app: Any = client.app
    stored = client.portal.call(
        app.state.artifact_store.async_object_digest,
        "recordings",
        session["segment_id"],
        "segment-0000.wav",
    )
    assert stored == (len(data), _sha(data))
    late = _put(client, recording["recording_id"], session["segment_id"], 1, first, _sha(first))
    assert late.status_code == 409

    final = client.post(
        f"/api/v1/recordings/{recording['recording_id']}/finalize", json={}, headers=headers(client)
    )
    assert final.status_code == 200, final.text
    body = final.json()
    assert body["status"] == "queued"
    assert body["segments"][0]["audio_url"]
    queued = _db(
        client,
        lambda s: s.scalar(
            sa.select(sa.func.count()).where(
                RecordingTranscriptionRow.recording_id == recording["recording_id"]
            )
        ),
    )
    assert queued == 1


def test_finalize_never_commits_a_manifest_that_omits_a_segment(client, monkeypatch) -> None:
    recording = _create(client)
    recording_id = recording["recording_id"]
    data = os.urandom(1000)
    session = _declare(client, recording_id, data)
    _put(client, recording_id, session["segment_id"], 1, data, _sha(data))
    client.post(
        f"/api/v1/recordings/{recording_id}/segments/{session['segment_id']}/complete",
        headers=headers(client),
    )
    app: Any = client.app
    store = app.state.artifact_store
    save = store.async_save
    late = os.urandom(500)
    declared: list[str] = []

    async def save_while_a_segment_arrives(namespace, object_id, filename, *args, **kwargs):
        if object_id == recording_id and filename.startswith("manifest-"):
            # Another client declares a segment while this manifest is being stored.
            response = await asyncio.to_thread(
                client.post,
                f"/api/v1/recordings/{recording_id}/segments",
                json={
                    "sequence": 1,
                    "offset_ms": 1000,
                    "mime_type": "audio/wav",
                    "size_bytes": len(late),
                    "sha256": _sha(late),
                },
                headers=headers(client),
            )
            declared.append(response.json()["segment_id"])
        return await save(namespace, object_id, filename, *args, **kwargs)

    transcript = {
        "transcript": {
            "schema": "cognis.recording.transcript/v1",
            "provenance": {"producer": "client", "created_at": "2026-11-25T10:00:00Z"},
            "segments": [{"segment_id": "s1", "start_ms": 0, "end_ms": 900, "text": "Hi"}],
        }
    }
    monkeypatch.setattr(store, "async_save", save_while_a_segment_arrives)
    raced = client.post(
        f"/api/v1/recordings/{recording_id}/finalize", json=transcript, headers=headers(client)
    )
    assert raced.status_code == 409
    monkeypatch.setattr(store, "async_save", save)
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    # A refused finalize publishes no transcript.
    assert (view["status"], view["transcript_artifact_id"]) == ("awaiting_audio", None)

    second = declared[0]
    _put(client, recording_id, second, 1, late, _sha(late))
    client.post(
        f"/api/v1/recordings/{recording_id}/segments/{second}/complete", headers=headers(client)
    )
    final = client.post(
        f"/api/v1/recordings/{recording_id}/finalize", json=transcript, headers=headers(client)
    )
    assert final.status_code == 200, final.text
    assert final.json()["status"] == "transcribed"
    shown = client.get(f"/api/v1/recordings/{recording_id}/transcript", headers=headers(client))
    assert [s["text"] for s in shown.json()["segments"]] == ["Hi"]
    row = _db(client, lambda s: s.get(ArtifactRecordRow, recording_id))
    stored = client.portal.call(store.async_object_digest, "recordings", recording_id, row.filename)
    assert stored == (row.size_bytes, row.content_hash)
    manifest = client.portal.call(store.async_load, "recordings", recording_id, row.filename)[0]
    assert '"sequence": 1' in manifest.decode()


def test_a_reclaimed_initiation_leaves_no_untracked_upload(client) -> None:
    recording_id = _create(client)["recording_id"]
    data = os.urandom(1000)
    app: Any = client.app
    store = app.state.artifact_store
    original = store.async_create_part_upload
    orphans: list[str] = []

    async def creator_dies_after_the_storage_call(namespace, object_id, filename, mime):
        upload_id = await original(namespace, object_id, filename, mime)
        orphans.append(upload_id)
        # Bytes of a part the dead creator sent before it was superseded.
        part = store._backend._resolve_path(namespace, object_id, f"part-{upload_id}-00001")
        part.write_bytes(b"stale audio")
        raise ConnectionError("controller died")

    store.async_create_part_upload = creator_dies_after_the_storage_call
    with pytest.raises(ConnectionError):
        _declare(client, recording_id, data)
    store.async_create_part_upload = original

    async def stale(db):
        await db.execute(
            sa.update(RecordingSegmentRow).values(
                claim_updated_at=datetime.now(UTC) - timedelta(hours=1)
            )
        )

    _db(client, stale)
    session = _declare(client, recording_id, data)
    segment_dir = store._backend._resolve_path("recordings", session["segment_id"], "x").parent
    _put(client, recording_id, session["segment_id"], 1, data, _sha(data))
    done = client.post(
        f"/api/v1/recordings/{recording_id}/segments/{session['segment_id']}/complete",
        headers=headers(client),
    )
    assert done.json()["state"] == "completed"
    final = client.post(
        f"/api/v1/recordings/{recording_id}/finalize", json={}, headers=headers(client)
    )
    assert final.status_code == 200, final.text
    # The upload the dead creator never recorded is gone; the recording plays.
    assert not list(segment_dir.glob(f"part-{orphans[0]}-*"))
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    assert view["segments"][0]["audio_url"]


def test_conflicting_part_hash_keeps_the_first_reservation(client) -> None:
    recording = _create(client)
    data = os.urandom(2048)
    session = _declare(client, recording["recording_id"], data)
    assert (
        _put(
            client, recording["recording_id"], session["segment_id"], 1, data, _sha(data)
        ).status_code
        == 200
    )
    forged = os.urandom(2048)
    conflict = _put(
        client, recording["recording_id"], session["segment_id"], 1, forged, _sha(forged)
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "part_conflict"
    assert (
        client.post(
            f"/api/v1/recordings/{recording['recording_id']}/segments/{session['segment_id']}/complete",
            headers=headers(client),
        ).json()["state"]
        == "completed"
    )


def test_wrong_bytes_for_the_declared_hash_are_rejected_before_storage(client, tmp_path) -> None:
    recording = _create(client)
    data = os.urandom(1000)
    session = _declare(client, recording["recording_id"], data)
    bad = _put(
        client, recording["recording_id"], session["segment_id"], 1, os.urandom(1000), _sha(data)
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "part_hash_mismatch"
    directory = Path(tmp_path) / "artifacts" / "recordings" / session["segment_id"]
    assert (
        not any(p.name.startswith("part-") for p in directory.rglob("*"))
        if directory.exists()
        else True
    )
    state = _db(
        client,
        lambda s: s.scalar(
            sa.select(RecordingSegmentPartRow.state).where(
                RecordingSegmentPartRow.segment_id == session["segment_id"]
            )
        ),
    )
    assert state == "failed"
    # The same hash may be retried with the right bytes.
    assert (
        _put(
            client, recording["recording_id"], session["segment_id"], 1, data, _sha(data)
        ).status_code
        == 200
    )


def test_concurrent_conflicting_parts_store_exactly_one_hash(client) -> None:
    recording = _create(client)
    a, b = os.urandom(4096), os.urandom(4096)
    session = _declare(client, recording["recording_id"], a)
    app: Any = client.app
    service = app.state.recordings
    from cognis.core.recordings.service import RecordingError, RecordingPrincipal

    principal = RecordingPrincipal(email=OWNER)
    release = asyncio.Event()

    def body(value: bytes):
        async def stream():
            await release.wait()
            yield value

        return stream()

    async def attempt(value: bytes):
        try:
            return await service.put_part(
                principal,
                recording["recording_id"],
                session["segment_id"],
                1,
                sha256=_sha(value),
                content_length=len(value),
                body=body(value),
            )
        except RecordingError as exc:
            return exc.code

    async def race():
        tasks = [asyncio.create_task(attempt(a)), asyncio.create_task(attempt(b))]
        await asyncio.sleep(0.2)
        release.set()
        return await asyncio.gather(*tasks)

    results = client.portal.call(race)
    codes = [r for r in results if isinstance(r, str)]
    assert codes == ["part_conflict"]
    rows = _db(
        client,
        lambda s: s.scalars(
            sa.select(RecordingSegmentPartRow).where(
                RecordingSegmentPartRow.segment_id == session["segment_id"]
            )
        ),
    )
    stored = [row for row in rows.all() if row.state == "stored"]
    assert len(stored) == 1 and stored[0].sha256 in {_sha(a), _sha(b)}


def test_lost_completion_acknowledgment_reconciles_to_completed(client, monkeypatch) -> None:
    recording = _create(client)
    data = os.urandom(3000)
    session = _declare(client, recording["recording_id"], data)
    _put(client, recording["recording_id"], session["segment_id"], 1, data, _sha(data))
    app: Any = client.app
    store = app.state.artifact_store
    original = store.async_complete_part_upload

    async def complete_then_lose_ack(*args, **kwargs):
        await original(*args, **kwargs)
        raise TimeoutError("acknowledgment lost")

    monkeypatch.setattr(store, "async_complete_part_upload", complete_then_lose_ack)
    done = client.post(
        f"/api/v1/recordings/{recording['recording_id']}/segments/{session['segment_id']}/complete",
        headers=headers(client),
    )
    assert done.status_code == 200
    assert done.json()["state"] == "completed"


def test_completion_whose_object_does_not_match_fails_and_removes_it(client, monkeypatch) -> None:
    recording = _create(client)
    data = os.urandom(3000)
    session = _declare(client, recording["recording_id"], data)
    _put(client, recording["recording_id"], session["segment_id"], 1, data, _sha(data))
    app: Any = client.app
    store = app.state.artifact_store

    async def wrong_object(namespace, object_id, filename, *args, **kwargs):
        await store.async_save(namespace, object_id, filename, b"not the audio", "audio/wav")

    monkeypatch.setattr(store, "async_complete_part_upload", wrong_object)
    done = client.post(
        f"/api/v1/recordings/{recording['recording_id']}/segments/{session['segment_id']}/complete",
        headers=headers(client),
    )
    assert done.json()["state"] == "failed"
    assert done.json()["error_code"] == "hash_mismatch"
    assert (
        client.portal.call(
            store.async_object_digest, "recordings", session["segment_id"], "segment-0000.wav"
        )
        is None
    )


def test_sweep_removes_abandoned_uploads_but_keeps_active_ones(client) -> None:
    abandoned = _create(client)
    active = _create(client)
    data = os.urandom(500)
    _declare(client, abandoned["recording_id"], data)
    session = _declare(client, active["recording_id"], data)
    old = datetime.now(UTC) - timedelta(hours=25)

    async def age(db):
        await db.execute(
            sa.update(RecordingRow)
            .where(
                RecordingRow.recording_id.in_([abandoned["recording_id"], active["recording_id"]])
            )
            .values(last_activity_at=old)
        )

    _db(client, age)
    # A part reservation after the recording looked abandoned refreshes activity.
    assert (
        _put(client, active["recording_id"], session["segment_id"], 1, data, _sha(data)).status_code
        == 200
    )
    app: Any = client.app
    assert client.portal.call(app.state.recordings.sweep) == 1

    async def state(db):
        rows = (await db.scalars(sa.select(RecordingRow.recording_id))).all()
        tomb = await db.get(ArtifactRecordRow, abandoned["recording_id"])
        segments = (
            await db.scalars(
                sa.select(RecordingSegmentRow.recording_id).where(
                    RecordingSegmentRow.recording_id == abandoned["recording_id"]
                )
            )
        ).all()
        return set(rows), tomb.status, segments

    rows, tomb_status, segments = _db(client, state)
    assert rows == {active["recording_id"]}
    assert tomb_status == "deleted" and segments == []


def test_unsupported_container_is_rejected_at_declaration(client) -> None:
    recording = _create(client)
    response = client.post(
        f"/api/v1/recordings/{recording['recording_id']}/segments",
        json={
            "sequence": 0,
            "offset_ms": 0,
            "mime_type": "application/vnd.apple.mpegurl",
            "size_bytes": 10,
            "sha256": "0" * 64,
        },
        headers=headers(client),
    )
    assert response.status_code == 415


def test_library_lists_recording_with_title_and_hides_segments(client) -> None:
    recording = _create(client, title="Weekly sync")
    segment_id = upload_segment(client, recording["recording_id"], os.urandom(800))
    client.post(
        f"/api/v1/recordings/{recording['recording_id']}/finalize", json={}, headers=headers(client)
    )
    page = client.get("/api/v1/library/items?kind=artifact", headers=headers(client)).json()
    ids = {item["id"]: item for item in page["items"]}
    assert recording["recording_id"] in ids and segment_id not in ids
    item = ids[recording["recording_id"]]
    assert item["title"] == "Weekly sync"
    # The background runner may already have claimed the job.
    assert item["recording"]["status"] in {"queued", "transcribing"}
    exact = client.get(f"/api/v1/library/items/artifact/{segment_id}", headers=headers(client))
    assert exact.status_code == 404
