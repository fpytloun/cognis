"""Device-bound recording uploader keys (D13, D13a) through the HTTP API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from cognis.store.queries import create_browser_session, create_native_session
from tests.unit.recording_fixtures import (
    create_payload,
    make_client,
    seed_users,
    upload_segment,
)
from tests.unit.recording_fixtures import headers as _headers

# The login route validates addresses, so these use a deliverable domain.
OWNER = "owner@example.com"
OTHER = "other@example.com"


def headers(client, email: str = OWNER) -> dict[str, str]:
    return _headers(client, email)


DEVICE = "6F1C2D3E-0000-4000-8000-00000000A001"
UPLOADER = "/api/v1/recordings/uploader-credentials"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    with make_client(monkeypatch, tmp_path) as test_client:
        seed_users(test_client, OWNER, OTHER)
        yield test_client


def _native_login(client, email: str = OWNER) -> dict[str, Any]:
    response = client.post(
        "/api/auth/login", json={"email": email, "password": "password123", "mode": "native"}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _exchange(client, login: dict[str, Any], *, device: str = DEVICE, refresh: str | None = None):
    return client.post(
        UPLOADER,
        json={
            "refresh_token": refresh or login["refresh_token"],
            "device_id": device,
            "device_name": "Filip's MacBook",
        },
        headers={"Authorization": f"Bearer {login['token']}"},
    )


def _key(client, email: str = OWNER, device: str = DEVICE) -> dict[str, str]:
    response = _exchange(client, _native_login(client, email), device=device)
    assert response.status_code == 201, response.text
    return {"X-API-Key": response.json()["api_key"]}


def _native_refresh(client, refresh_token: str) -> int:
    return client.post(
        "/api/auth/refresh", json={"mode": "native", "refresh_token": refresh_token}
    ).status_code


def test_exchange_spends_the_native_session_once(client) -> None:
    login = _native_login(client)
    first = _exchange(client, login)
    assert first.status_code == 201, first.text
    assert first.headers["cache-control"] == "no-store"
    assert first.json()["api_key"].startswith("cognis_")
    # The refresh credential is spent: neither a refresh nor a second exchange works.
    assert _native_refresh(client, login["refresh_token"]) == 401
    again = _exchange(client, login)
    assert again.status_code == 401
    keys = client.get("/api/v1/auth/api-keys", headers=headers(client)).json()
    assert [key["key_id"] for key in keys] == [first.json()["key_id"]]


def test_exchange_refuses_foreign_and_expired_sessions_without_spending_them(client) -> None:
    other = _native_login(client, OTHER)
    owner = _native_login(client)
    foreign = _exchange(client, owner, refresh=other["refresh_token"])
    assert foreign.status_code == 401
    assert _native_refresh(client, other["refresh_token"]) == 200

    app: Any = client.app

    async def expired() -> str:
        async with app.state.session_factory() as session:
            _, token = await create_native_session(
                session,
                user_email=OWNER,
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
                auth_version=0,
            )
            await session.commit()
            return token

    assert _exchange(client, owner, refresh=client.portal.call(expired)).status_code == 401
    assert client.get("/api/v1/auth/api-keys", headers=headers(client)).json() == []


def test_exchange_refuses_cookie_and_api_key_callers(client) -> None:
    login = _native_login(client)
    body = {"refresh_token": login["refresh_token"], "device_id": DEVICE, "device_name": "Mac"}
    app: Any = client.app

    async def cookie() -> str:
        async with app.state.session_factory() as session:
            _, raw = await create_browser_session(
                session,
                user_email=OWNER,
                expires_at=datetime.now(UTC) + timedelta(days=1),
                auth_version=0,
            )
            await session.commit()
            return raw

    client.cookies.set("cognis_session", client.portal.call(cookie))
    assert client.post(UPLOADER, json=body).status_code == 403
    client.cookies.clear()
    general = client.post(
        "/api/v1/auth/api-keys", json={"name": "cli"}, headers=headers(client)
    ).json()["api_key"]
    assert client.post(UPLOADER, json=body, headers={"X-API-Key": general}).status_code == 403
    uploader = _key(client, device="6F1C2D3E-0000-4000-8000-00000000B002")
    assert client.post(UPLOADER, json=body, headers=uploader).status_code == 403
    # None of the refused calls spent the credential.
    assert _native_refresh(client, login["refresh_token"]) == 200


def test_uploader_key_drives_the_upload_and_sees_only_the_upload_view(client) -> None:
    key = _key(client)
    created = client.post(
        "/api/v1/recordings", json=create_payload(title="Board meeting"), headers=key
    )
    assert created.status_code == 201, created.text
    recording = created.json()
    assert set(recording) == {"recording_id", "client_recording_id", "status", "uploads"}
    recording_id = recording["recording_id"]
    upload_segment(client, recording_id, b"RIFF" + b"\0" * 2048, auth=key)
    finalized = client.post(f"/api/v1/recordings/{recording_id}/finalize", json={}, headers=key)
    assert finalized.status_code == 200, finalized.text
    assert "title" not in client.get(f"/api/v1/recordings/{recording_id}", headers=key).json()

    # Owned by the key's user: the human sees the full view.
    human = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client))
    assert human.status_code == 200
    assert human.json()["title"] == "Board meeting"
    assert (
        client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client, OTHER)).status_code
        == 404
    )

    base = f"/api/v1/recordings/{recording_id}"
    for method, path in [
        ("DELETE", base),
        ("PATCH", base),
        ("GET", f"{base}/transcript"),
        ("POST", f"{base}/transcriptions"),
        ("POST", f"{base}/cancel"),
        ("GET", "/api/v1/agents"),
        ("GET", "/api/v1/auth/api-keys"),
        # Near misses of allowed routes.
        ("GET", f"{base}/"),
        ("GET", f"{base}/transcript?format=json"),
        ("PUT", base),
        ("GET", "/api/v1/recordings"),
        ("GET", "/api/v1/recordings/"),
    ]:
        assert client.request(method, path, json={}, headers=key).status_code == 403, path


def test_uploader_key_cannot_see_recordings_it_did_not_create(client) -> None:
    web = client.post("/api/v1/recordings", json=create_payload(), headers=headers(client)).json()
    key = _key(client)
    assert client.get(f"/api/v1/recordings/{web['recording_id']}", headers=key).status_code == 404
    other_key = _key(client, device="6F1C2D3E-0000-4000-8000-00000000C003")
    mine = client.post("/api/v1/recordings", json=create_payload(), headers=key).json()
    assert (
        client.get(f"/api/v1/recordings/{mine['recording_id']}", headers=other_key).status_code
        == 404
    )


def test_reexchange_revokes_the_old_key_and_keeps_the_device_queue(client) -> None:
    old = _key(client)
    payload = create_payload()
    recording = client.post("/api/v1/recordings", json=payload, headers=old).json()
    new = _key(client)
    assert (
        client.get(f"/api/v1/recordings/{recording['recording_id']}", headers=old).status_code
        == 401
    )
    # The same device reconciles its uncertain create with the replacement key.
    again = client.post("/api/v1/recordings", json=payload, headers=new)
    assert again.status_code == 201
    assert again.json()["recording_id"] == recording["recording_id"]
    keys = client.get("/api/v1/auth/api-keys", headers=headers(client)).json()
    assert len(keys) == 1
