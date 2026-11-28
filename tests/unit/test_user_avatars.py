from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy import inspect, text

from cognis.api.app import create_app
from cognis.bootstrap import _ensure_user_management_columns
from cognis.store.database import create_engine
from cognis.store.queries import create_agent, create_user, disable_user, get_user

ALICE = "alice@avatars.example.com"
BOB = "bob@avatars.example.com"
ADMIN = "admin@avatars.example.com"
CAROL = "carol@avatars.example.com"


def _png(color: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (4, 4), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _headers(app: Any, email: str, role: str = "user") -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token(email, email.split("@")[0].title(), role)
    return {"Authorization": f"Bearer {token}"}


def _upload(client: TestClient, email: str, data: bytes, role: str = "user") -> str:
    response = client.post(
        "/api/v1/images/upload",
        headers=_headers(client.app, email, role),
        files={"file": ("face.png", data, "image/png")},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["image_id"])


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    with TestClient(create_app()) as client:

        async def seed() -> None:
            async with client.app.state.session_factory() as session:
                for email, role in ((ALICE, "user"), (BOB, "user"), (ADMIN, "admin")):
                    await create_user(session, email=email, name=None, password_hash="!", role=role)
                await session.commit()

        client.portal.call(seed)
        yield client


def test_user_sets_and_removes_own_avatar_visible_to_signed_in_users(client: TestClient) -> None:
    alice, bob = _headers(client.app, ALICE), _headers(client.app, BOB)
    face = _png("blue")
    upload = _upload(client, ALICE, face)

    # Another user's private upload can never become someone's avatar.
    assert (
        client.patch("/api/auth/me", headers=bob, json={"avatar_image_id": upload}).status_code
        == 404
    )
    response = client.patch("/api/auth/me", headers=alice, json={"avatar_image_id": upload})
    assert response.status_code == 200, response.text
    avatar_url = response.json()["avatar_url"]
    assert avatar_url.startswith("/api/v1/images/img_") and upload not in avatar_url
    assert client.get("/api/auth/me", headers=alice).json()["avatar_url"] == avatar_url
    # Changing only the name keeps the avatar.
    renamed = client.patch("/api/auth/me", headers=alice, json={"name": "Alice"}).json()
    assert renamed["avatar_url"] == avatar_url

    for url in (avatar_url, f"/api/v1/users/{ALICE}/avatar"):
        served = client.get(url, headers=bob)
        assert served.status_code == 200, url
        assert served.content == face
    # The original upload stays private to its owner.
    assert client.get(f"/api/v1/images/{upload}", headers=bob).status_code == 404
    assert client.get(f"/api/v1/users/{BOB}/avatar", headers=alice).status_code == 404
    assert (
        client.get("/api/v1/users/nobody@avatars.example.com/avatar", headers=alice).status_code
        == 404
    )
    assert client.get(f"/api/v1/users/{ALICE}/avatar").status_code == 401

    cleared = client.patch("/api/auth/me", headers=alice, json={"avatar_image_id": None})
    assert cleared.json()["avatar_url"] is None
    assert client.get(f"/api/v1/users/{ALICE}/avatar", headers=bob).status_code == 404
    assert client.get(avatar_url, headers=bob).status_code == 404


def test_large_avatars_are_served_at_display_size(client: TestClient) -> None:
    alice, bob = _headers(client.app, ALICE), _headers(client.app, BOB)
    buffer = BytesIO()
    Image.new("RGB", (1024, 1024), "blue").save(buffer, format="PNG")
    face = buffer.getvalue()
    upload = _upload(client, ALICE, face)
    avatar_url = client.patch(
        "/api/auth/me", headers=alice, json={"avatar_image_id": upload}
    ).json()["avatar_url"]

    shown = client.get(avatar_url, headers=bob)
    assert shown.headers["content-type"] == "image/webp"
    assert shown.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert Image.open(BytesIO(shown.content)).size == (256, 256)
    assert client.get(avatar_url.split("?")[0], headers=bob).content == face
    assert client.get(avatar_url.replace("size=256", "size=64"), headers=bob).status_code == 400

    by_email = client.get(f"/api/v1/users/{ALICE}/avatar", headers=bob)
    assert by_email.content == shown.content
    assert by_email.headers["cache-control"] == "private, max-age=300"
    revalidated = client.get(
        f"/api/v1/users/{ALICE}/avatar",
        headers={**bob, "If-None-Match": by_email.headers["etag"]},
    )
    assert revalidated.status_code == 304
    assert revalidated.content == b""


def test_admin_sets_avatar_on_create_and_update(client: TestClient) -> None:
    admin = _headers(client.app, ADMIN, "admin")
    store = client.app.state.artifact_store
    upload = _upload(client, ADMIN, _png("red"), "admin")

    created = client.post(
        "/api/v1/admin/users",
        headers=admin,
        json={
            "email": CAROL,
            "password": "password123",
            "role": "user",
            "avatar_image_id": upload,
        },
    )
    assert created.status_code == 201, created.text
    avatar_id = created.json()["avatar_image_id"]
    assert avatar_id != upload
    assert created.json()["avatar_url"] == f"/api/v1/images/{avatar_id}?size=256"
    # The user receives their own copy rather than a reference to the admin's upload.
    meta = client.portal.call(store.async_load_metadata, "avatars", avatar_id, "image")
    assert meta.owner_email == CAROL
    assert client.get(
        f"/api/v1/users/{CAROL}/avatar", headers=_headers(client.app, BOB)
    ).content == _png("red")
    # Only administrators manage other users' avatars.
    assert (
        client.patch(
            f"/api/v1/admin/users/{BOB}",
            headers=_headers(client.app, ALICE),
            json={"avatar_image_id": _upload(client, ALICE, _png("green"))},
        ).status_code
        == 403
    )

    second = _upload(client, ADMIN, _png("white"), "admin")
    updated = client.patch(
        f"/api/v1/admin/users/{BOB}", headers=admin, json={"avatar_image_id": second}
    )
    assert updated.status_code == 200, updated.text
    bob_avatar = updated.json()["avatar_image_id"]
    assert bob_avatar and bob_avatar != second
    renamed = client.patch(f"/api/v1/admin/users/{BOB}", headers=admin, json={"name": "Bob"})
    assert renamed.json()["avatar_image_id"] == bob_avatar
    listed = client.get("/api/v1/admin/users", headers=admin).json()["items"]
    assert {item["email"]: item["avatar_image_id"] for item in listed}[BOB] == bob_avatar
    removed = client.patch(
        f"/api/v1/admin/users/{BOB}", headers=admin, json={"avatar_image_id": None}
    )
    assert removed.json()["avatar_image_id"] is None
    assert (
        client.post(
            "/api/v1/admin/users",
            headers=admin,
            json={
                "email": "dave@avatars.example.com",
                "password": "password123",
                "avatar_image_id": "x",
            },
        ).status_code
        == 404
    )


def test_signed_and_email_avatar_urls_follow_the_current_active_user(client: TestClient) -> None:
    alice = _headers(client.app, ALICE)
    upload = _upload(client, ALICE, _png("blue"))
    avatar_id = (
        client.patch("/api/auth/me", headers=alice, json={"avatar_image_id": upload})
        .json()["avatar_url"]
        .rsplit("/", 1)[1]
        .split("?")[0]
    )
    store = client.app.state.artifact_store
    signed = urlsplit(store.get_public_url("avatars", avatar_id, "image", mode="view"))
    # Public-link guests load it without a session; the signature is the capability.
    assert client.get(f"{signed.path}?{signed.query}").content == _png("blue")
    # A signature never revives a private upload that is no one's avatar.
    private = urlsplit(store.get_public_url("avatars", upload, "image", mode="view"))
    assert client.get(f"{private.path}?{private.query}").status_code == 404

    async def disable() -> None:
        async with client.app.state.session_factory() as session:
            await disable_user(session, ALICE, disabled_by=ADMIN)
            await session.commit()
            assert (await get_user(session, ALICE)).avatar_image_id == avatar_id

    client.portal.call(disable)
    bob = _headers(client.app, BOB)
    assert client.get(f"/api/v1/users/{ALICE}/avatar", headers=bob).status_code == 404
    assert client.get(f"/api/v1/images/{avatar_id}", headers=bob).status_code == 404
    assert client.get(f"{signed.path}?{signed.query}").status_code == 404


def test_removing_an_agent_avatar_never_deletes_a_user_avatar(client: TestClient) -> None:
    alice, bob = _headers(client.app, ALICE), _headers(client.app, BOB)
    face = _png("blue")
    upload = _upload(client, ALICE, face)
    avatar_id = (
        client.patch("/api/auth/me", headers=alice, json={"avatar_image_id": upload})
        .json()["avatar_url"]
        .rsplit("/", 1)[1]
        .split("?")[0]
    )

    async def link_bobs_agent() -> None:
        async with client.app.state.session_factory() as session:
            await create_agent(
                session,
                agent_id="bobs-agent",
                owner_email=BOB,
                name="Bob's agent",
                avatar_image_id=avatar_id,
            )
            await session.commit()

    client.portal.call(link_bobs_agent)
    response = client.delete("/api/v1/agents/bobs-agent/avatar", headers=bob)
    assert response.status_code == 200, response.text
    assert client.get(f"/api/v1/users/{ALICE}/avatar", headers=bob).content == face


def test_email_avatar_route_handles_slash_in_local_part(client: TestClient) -> None:
    slashed = "team/ops@avatars.example.com"

    async def seed() -> None:
        async with client.app.state.session_factory() as session:
            await create_user(session, email=slashed, name=None, password_hash="!")
            await session.commit()

    client.portal.call(seed)
    upload = _upload(client, slashed, _png("red"))
    assert (
        client.patch(
            "/api/auth/me", headers=_headers(client.app, slashed), json={"avatar_image_id": upload}
        ).status_code
        == 200
    )
    served = client.get(
        "/api/v1/users/team%2Fops@avatars.example.com/avatar", headers=_headers(client.app, BOB)
    )
    assert served.status_code == 200
    assert served.content == _png("red")


def test_migration_195_upgrades_a_bootstrapped_users_table(tmp_path: Path) -> None:
    database_path = tmp_path / "user-avatar-migration.db"
    config = Config("cognis/store/migrations/alembic.ini")
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{database_path}")
    command.upgrade(config, "194_remove_compaction_threshold_setting")

    def avatar_columns() -> list[str]:
        engine = create_sync_engine(f"sqlite:///{database_path}")
        try:
            columns = inspect(engine).get_columns("users")
        finally:
            engine.dispose()
        return [column["name"] for column in columns if column["name"] == "avatar_image_id"]

    command.upgrade(config, "195_user_avatar_image")
    assert avatar_columns() == ["avatar_image_id"]
    command.downgrade(config, "194_remove_compaction_threshold_setting")
    assert avatar_columns() == []

    # Startup bootstrap may add the column before Alembic runs.
    engine = create_sync_engine(f"sqlite:///{database_path}")
    try:
        with engine.begin() as connection:
            _ensure_user_management_columns(connection)
    finally:
        engine.dispose()
    command.upgrade(config, "195_user_avatar_image")
    assert avatar_columns() == ["avatar_image_id"]


@pytest.mark.asyncio
async def test_bootstrap_adds_user_avatar_column_to_previous_schema(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'users.db'}")
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("CREATE TABLE users (email VARCHAR PRIMARY KEY, name VARCHAR)")
            )
            await connection.execute(text("INSERT INTO users VALUES ('a@x.test', 'A')"))
            await connection.run_sync(_ensure_user_management_columns)
            await connection.run_sync(_ensure_user_management_columns)
            columns = await connection.run_sync(lambda conn: inspect(conn).get_columns("users"))
            rows = (
                await connection.execute(text("SELECT email, avatar_image_id FROM users"))
            ).all()
    finally:
        await engine.dispose()
    avatar = next(column for column in columns if column["name"] == "avatar_image_id")
    assert avatar["nullable"] is True
    assert rows == [("a@x.test", None)]
