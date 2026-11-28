"""Shared helpers for recording API tests."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cognis.api.app import create_app
from cognis.store.queries import create_user

OWNER = "owner@test.local"
OTHER = "other@test.local"


def make_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    return TestClient(create_app())


def seed_users(client: TestClient, *emails: str) -> None:
    app: Any = client.app

    async def seed() -> None:
        async with app.state.session_factory() as session:
            for email in emails:
                await create_user(
                    session,
                    email=email,
                    name=email.split("@")[0],
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
            await session.commit()

    client.portal.call(seed)


def headers(client: TestClient, email: str = OWNER) -> dict[str, str]:
    app: Any = client.app
    token = app.state.auth_provider.sign_access_token(email, email.split("@")[0], "user")
    return {"Authorization": f"Bearer {token}"}


def create_payload(**overrides: Any) -> dict[str, Any]:
    return {
        "client_recording_id": uuid.uuid4().hex,
        "source_client": "upload",
        "started_at": "2026-11-25T10:00:00Z",
        "duration_ms": 1000,
        "tracks": [{"track_id": "mic", "kind": "microphone"}],
        **overrides,
    }


def upload_segment(
    client: TestClient,
    recording_id: str,
    data: bytes,
    *,
    sequence: int = 0,
    mime_type: str = "audio/wav",
    email: str = OWNER,
    auth: dict[str, str] | None = None,
) -> str:
    """Declare, upload every part and complete one segment; returns its id."""
    auth = auth or headers(client, email)
    response = client.post(
        f"/api/v1/recordings/{recording_id}/segments",
        json={
            "sequence": sequence,
            "offset_ms": 0,
            "mime_type": mime_type,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        headers=auth,
    )
    assert response.status_code == 201, response.text
    session = response.json()
    size = session["part_size"]
    for number in range(1, session["part_count"] + 1):
        part = data[(number - 1) * size : number * size]
        put = client.put(
            f"/api/v1/recordings/{recording_id}/segments/{session['segment_id']}/parts/{number}",
            content=part,
            headers={
                **auth,
                "X-Cognis-Part-SHA256": hashlib.sha256(part).hexdigest(),
            },
        )
        assert put.status_code == 200, put.text
    done = client.post(
        f"/api/v1/recordings/{recording_id}/segments/{session['segment_id']}/complete",
        headers=auth,
    )
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "completed"
    return str(session["segment_id"])
