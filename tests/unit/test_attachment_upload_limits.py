from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import starlette.formparsers
from fastapi.testclient import TestClient

from cognis.api.app import create_app
from cognis.api.middleware import UploadBodyLimitMiddleware
from cognis.core.artifact_authoring import UPLOAD_MAX_BYTES as LIBRARY_UPLOAD_MAX_BYTES
from cognis.store.queries import create_user

MIB = 1024 * 1024


class _SpoolProbe:
    """Count bytes the multipart parser writes into upload spools."""

    def __init__(self) -> None:
        self.files = 0
        self.bytes_written = 0
        self.spools: list[Any] = []

    def factory(self, *args: Any, **kwargs: Any) -> Any:
        probe = self
        self.files += 1
        spool = tempfile.SpooledTemporaryFile(*args, **kwargs)  # noqa: SIM115
        self.spools.append(spool)
        original_write = spool.write

        def write(data: bytes) -> int:
            probe.bytes_written += len(data)
            return original_write(data)

        spool.write = write  # type: ignore[method-assign]
        return spool


@pytest.fixture
def spool_probe(monkeypatch: pytest.MonkeyPatch) -> _SpoolProbe:
    probe = _SpoolProbe()
    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", probe.factory)
    return probe


ALLOWED_ORIGIN = "https://app.example.test"


def _client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, max_mb: int = 1) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    monkeypatch.setenv("COGNIS_CORS_ORIGINS", ALLOWED_ORIGIN)
    monkeypatch.setenv("COGNIS_ATTACHMENT_UPLOAD_MAX_SIZE_MB", str(max_mb))
    return TestClient(create_app())


async def _seed_user(app: Any) -> None:
    async with app.state.session_factory() as session:
        await create_user(
            session,
            email="user@example.com",
            name="User",
            password_hash=app.state.password_hasher.hash("password123"),
            role="user",
        )
        await session.commit()


def _headers(app: Any) -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token("user@example.com", "User", "user")
    return {"Authorization": f"Bearer {token}"}


def _streamed_multipart(size: int, boundary: str = "cognis-test") -> Iterator[bytes]:
    yield (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="big.zip"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode()
    chunk = b"z" * (256 * 1024)
    sent = 0
    while sent < size:
        part = chunk[: min(len(chunk), size - sent)]
        sent += len(part)
        yield part
    yield f"\r\n--{boundary}--\r\n".encode()


def test_upload_limits_are_advertised_to_signed_in_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path, max_mb=3) as client:
        client.portal.call(_seed_user, client.app)
        assert client.get("/api/v1/artifacts/upload/limits").status_code == 401
        response = client.get("/api/v1/artifacts/upload/limits", headers=_headers(client.app))

    assert response.status_code == 200
    assert response.json() == {
        "max_upload_bytes": 3 * MIB,
        "max_attachments_per_message": 20,
    }


def test_declared_oversized_upload_is_rejected_before_any_spool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spool_probe: _SpoolProbe
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)
        response = client.post(
            "/api/v1/artifacts/upload",
            headers=_headers(client.app),
            files={"file": ("big.zip", b"z" * (3 * MIB), "application/zip")},
        )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "content_too_large"
    assert spool_probe.files == 0
    assert spool_probe.bytes_written == 0


def test_streamed_oversized_upload_stops_at_the_body_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spool_probe: _SpoolProbe
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)
        response = client.post(
            "/api/v1/artifacts/upload",
            headers={
                **_headers(client.app),
                "Content-Type": "multipart/form-data; boundary=cognis-test",
            },
            content=_streamed_multipart(8 * MIB),
        )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "content_too_large"
    # 1 MB file limit plus 1 MiB multipart allowance.
    assert spool_probe.bytes_written <= 2 * MIB


@pytest.mark.parametrize(
    "declared_length",
    [None, b"1024"],
    ids=["chunked", "under-declared-content-length"],
)
async def test_streamed_body_stops_at_the_limit_and_closes_partial_spools(
    spool_probe: _SpoolProbe, declared_length: bytes | None
) -> None:
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def upload(request: Request) -> JSONResponse:
        form = await request.form()
        return JSONResponse({"fields": len(form)})

    limit = 2 * MIB
    app = UploadBodyLimitMiddleware(
        Starlette(routes=[Route("/upload", upload, methods=["POST"])]), limits={"/upload": limit}
    )
    chunks = list(_streamed_multipart(8 * MIB))
    delivered = 0

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        body = chunks.pop(0)
        delivered += len(body)
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/upload",
        "headers": [
            (b"content-type", b"multipart/form-data; boundary=cognis-test"),
            # A small declared length passes the header check; the byte count still stops it.
            *([(b"content-length", declared_length)] if declared_length else []),
        ],
        "query_string": b"",
    }
    await app(scope, receive, send)

    assert sent[0]["status"] == 413
    assert b"content_too_large" in sent[1]["body"]
    # Reading stopped one chunk past the limit; the rest was never received.
    assert delivered <= limit + 256 * 1024
    assert chunks
    assert 0 < spool_probe.bytes_written <= limit
    assert spool_probe.spools and all(spool.closed for spool in spool_probe.spools)


def test_cross_origin_clients_can_read_the_size_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)
        response = client.post(
            "/api/v1/artifacts/upload",
            headers={**_headers(client.app), "Origin": ALLOWED_ORIGIN},
            files={"file": ("big.zip", b"z" * (3 * MIB), "application/zip")},
        )

    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN


async def test_unrelated_route_errors_propagate_through_the_guard() -> None:
    async def failing_app(scope: Any, receive: Any, send: Any) -> None:
        await receive()
        raise ValueError("route bug")

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"small", "more_body": False}

    async def send(message: Any) -> None:
        raise AssertionError("the guard must not answer for the route")

    guard = UploadBodyLimitMiddleware(failing_app, limits={"/upload": 1024})
    scope = {"type": "http", "method": "POST", "path": "/upload", "headers": []}
    with pytest.raises(ValueError, match="route bug"):
        await guard(scope, receive, send)


def test_file_over_limit_within_multipart_allowance_is_rejected_by_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)
        response = client.post(
            "/api/v1/artifacts/upload",
            headers=_headers(client.app),
            files={"file": ("big.zip", b"z" * (MIB + 1), "application/zip")},
        )
        accepted = client.post(
            "/api/v1/artifacts/upload",
            headers=_headers(client.app),
            files={"file": ("ok.zip", b"z" * MIB, "application/zip")},
        )

    assert response.status_code == 413
    assert response.json()["error"]["message"] == "Files must be 1 MB or smaller."
    assert accepted.status_code == 200
    assert accepted.json()["size_bytes"] == MIB


def test_library_upload_rejects_declared_oversized_body_before_any_spool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spool_probe: _SpoolProbe
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)
        response = client.post(
            "/api/v1/library/artifacts/upload",
            headers=_headers(client.app),
            files={"file": ("big.bin", b"z" * (LIBRARY_UPLOAD_MAX_BYTES + 2 * MIB), "x/y")},
        )

    assert response.status_code == 413
    assert spool_probe.files == 0
