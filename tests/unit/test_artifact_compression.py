"""Transparent artifact compression through the real store backends and HTTP routes.

The S3 variants run when a task-owned loopback S3 service is supplied through
``COGNIS_BINARY_TEST_S3_ENDPOINT`` (for example a disposable MinIO container).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import httpx
import pytest
from botocore.config import Config
from fastapi import FastAPI

from cognis.api.routes.artifacts import router as artifact_router
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.store.database import create_engine, create_session_factory
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.models import Base
from cognis.store.queries import (
    create_agent,
    create_artifact_record,
    create_conversation,
    create_deliverable,
    create_user,
)

S3_ENDPOINT = os.environ.get("COGNIS_BINARY_TEST_S3_ENDPOINT")
S3_ACCESS_KEY = os.environ.get("COGNIS_BINARY_TEST_S3_ACCESS_KEY", "test")
S3_SECRET_KEY = os.environ.get("COGNIS_BINARY_TEST_S3_SECRET_KEY", "test")
BASE_URL = "http://cognis.test"
OWNER = "owner@compression.test"


def json_payload(size: int) -> bytes:
    rows, data = [], b""
    while len(data) < size:
        rows.append({"id": len(rows), "name": f"row {len(rows)}", "status": "ready"})
        data = json.dumps(rows).encode()
    return data


JSON = json_payload(96 * 1024)
NOISE = os.urandom(96 * 1024)


@dataclass
class Location:
    """One storage location that stores with different settings can share."""

    backend: str
    make: Callable[[str], ArtifactStore]
    files: Callable[[str, str], dict[str, bytes]]
    s3: object | None = None
    bucket: str = ""


def _filesystem(tmp_path: Path) -> Location:
    root = tmp_path / "artifacts"

    def make(compression: str) -> ArtifactStore:
        return ArtifactStore(
            ArtifactStoreConfig(
                path=str(root),
                base_url=BASE_URL,
                signing_secret="compression-secret",
                compression=compression,
            )
        )

    def files(namespace: str, object_id: str) -> dict[str, bytes]:
        directory = root / namespace / object_id
        if not directory.is_dir():
            return {}
        return {
            path.name: path.read_bytes()
            for path in directory.iterdir()
            if path.name != ".metadata.json"
        }

    return Location("filesystem", make, files)


def _s3() -> Location:
    assert S3_ENDPOINT is not None
    assert urlsplit(S3_ENDPOINT).hostname in {"127.0.0.1", "localhost"}
    bucket = "artifact-compression-" + uuid.uuid4().hex[:12]
    sdk = boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name="us-east-1",
        config=Config(signature_version="s3v4"),
    )
    sdk.create_bucket(Bucket=bucket)

    def make(compression: str) -> ArtifactStore:
        return ArtifactStore(
            ArtifactStoreConfig(
                backend="s3",
                s3_endpoint=S3_ENDPOINT,
                s3_bucket=bucket,
                s3_access_key=S3_ACCESS_KEY,
                s3_secret_key=S3_SECRET_KEY,
                s3_region="us-east-1",
                base_url=BASE_URL,
                signing_secret="compression-secret",
                compression=compression,
            )
        )

    def files(namespace: str, object_id: str) -> dict[str, bytes]:
        prefix = f"{namespace}/{object_id}/"
        listing = sdk.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
        return {
            item["Key"].removeprefix(prefix): sdk.get_object(Bucket=bucket, Key=item["Key"])[
                "Body"
            ].read()
            for item in listing
            if not item["Key"].endswith("/.metadata.json")
        }

    return Location("s3", make, files, sdk, bucket)


def _cleanup_bucket(location: Location) -> None:
    sdk = location.s3
    assert sdk is not None
    paginator = sdk.get_paginator("list_objects_v2")  # type: ignore[attr-defined]
    for page in paginator.paginate(Bucket=location.bucket):
        for item in page.get("Contents", []):
            sdk.delete_object(Bucket=location.bucket, Key=item["Key"])  # type: ignore[attr-defined]
    sdk.delete_bucket(Bucket=location.bucket)  # type: ignore[attr-defined]


BACKENDS = [
    "filesystem",
    pytest.param(
        "s3",
        marks=pytest.mark.skipif(
            not S3_ENDPOINT, reason="Requires an explicitly task-owned loopback S3 service"
        ),
    ),
]


@pytest.fixture(params=BACKENDS)
def location(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Location]:
    if request.param == "filesystem":
        yield _filesystem(tmp_path)
        return
    created = _s3()
    try:
        yield created
    finally:
        _cleanup_bucket(created)


async def chunks(value: bytes, size: int = 16 * 1024) -> AsyncIterator[bytes]:
    for offset in range(0, len(value), size):
        yield value[offset : offset + size]


async def read_range_of(
    store: ArtifactStore, object_id: str, filename: str, start: int, end: int
) -> bytes:
    blocks = store.async_read_range("attachments", object_id, filename, start, end)
    return b"".join([block async for block in blocks])


async def read_range(store: ArtifactStore, object_id: str, start: int, end: int) -> bytes:
    return await read_range_of(store, object_id, "f", start, end)


async def test_compressible_write_is_stored_encoded_and_reads_back_original(
    location: Location,
) -> None:
    store = location.make("zstd")
    await store.async_save("attachments", "art_json", "f", JSON, "application/json", OWNER)

    stored = location.files("attachments", "art_json")
    assert set(stored) == {"f~zst"}
    assert len(stored["f~zst"]) < len(JSON) * 0.8
    assert await store.async_load("attachments", "art_json", "f") == (JSON, "application/json")
    metadata = await store.async_load_metadata("attachments", "art_json", "f")
    assert metadata is not None and metadata.size == len(JSON)
    assert await store.async_exists("attachments", "art_json", "f")


@pytest.mark.parametrize(
    ("content", "content_type"),
    [
        (NOISE, "text/plain"),
        (JSON[:2048], "application/json"),
        (JSON, "image/png"),
        (JSON, "application/zip"),
        (JSON, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        (b"PK\x03\x04" + JSON, "application/octet-stream"),
        (b"\x1f\x8b\x08\x00" + JSON, "text/plain"),
    ],
    ids=["low-ratio", "too-small", "media", "archive", "office", "zip-bytes", "gzip-bytes"],
)
async def test_other_writes_stay_raw(location: Location, content: bytes, content_type: str) -> None:
    store = location.make("zstd")
    await store.async_save("attachments", "art_raw", "f", content, content_type, OWNER)

    assert location.files("attachments", "art_raw") == {"f": content}
    assert (await store.async_load("attachments", "art_raw", "f"))[0] == content


async def test_toggling_compression_keeps_both_forms_readable(location: Location) -> None:
    await location.make("zstd").async_save(
        "attachments", "art_on", "f", JSON, "application/json", OWNER
    )
    await location.make("none").async_save(
        "attachments", "art_off", "f", JSON, "application/json", OWNER
    )
    assert set(location.files("attachments", "art_off")) == {"f"}

    for compression in ("none", "zstd"):
        reader = location.make(compression)
        for object_id in ("art_on", "art_off"):
            assert (await reader.async_load("attachments", object_id, "f"))[0] == JSON
            assert await read_range(reader, object_id, 0, len(JSON) - 1) == JSON


async def test_rewrites_switch_form_and_leave_only_the_latest(location: Location) -> None:
    store = location.make("zstd")
    await store.async_save("attachments", "art_rw", "f", JSON, "text/plain", OWNER)
    await store.async_save("attachments", "art_rw", "f", NOISE, "text/plain", OWNER)
    assert location.files("attachments", "art_rw") == {"f": NOISE}

    second = JSON[::-1]
    await store.async_save("attachments", "art_rw", "f", second, "text/plain", OWNER)
    assert set(location.files("attachments", "art_rw")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_rw", "f"))[0] == second

    await location.make("none").async_save("attachments", "art_rw", "f", JSON, "text/plain", OWNER)
    assert location.files("attachments", "art_rw") == {"f": JSON}


@pytest.mark.parametrize(
    ("start", "end"),
    [(0, 0), (0, 99), (5000, 70000), (len(JSON) - 1, len(JSON) - 1), (0, len(JSON) - 1)],
)
async def test_range_reads_of_encoded_objects_return_original_slices(
    location: Location, start: int, end: int
) -> None:
    store = location.make("zstd")
    await store.async_save("attachments", "art_range", "f", JSON, "application/json", OWNER)

    assert await read_range(store, "art_range", start, end) == JSON[start : end + 1]


@pytest.mark.parametrize(
    ("content", "encoded"),
    [(JSON, True), (JSON[: 10 * 1024], True), (NOISE, False)],
    ids=["multi-chunk", "below-sample", "low-ratio-sample"],
)
async def test_received_streams_choose_their_form_and_keep_the_original_digest(
    location: Location, content: bytes, encoded: bool
) -> None:
    store = location.make("zstd")
    size, digest = await store.async_receive_stream(
        "attachments",
        "art_stream",
        "f",
        chunks(content),
        "text/plain",
        OWNER,
        expected_size=len(content),
    )

    assert (size, digest) == (len(content), hashlib.sha256(content).hexdigest())
    assert set(location.files("attachments", "art_stream")) == {"f~zst" if encoded else "f"}
    assert (await store.async_load("attachments", "art_stream", "f"))[0] == content
    metadata = await store.async_load_metadata("attachments", "art_stream", "f")
    assert metadata is not None and metadata.size == len(content)


async def test_truncated_stream_leaves_neither_form(location: Location) -> None:
    store = location.make("zstd")
    with pytest.raises(ValueError, match="truncated"):
        await store.async_receive_stream(
            "attachments",
            "art_cut",
            "f",
            chunks(JSON),
            "application/json",
            OWNER,
            expected_size=len(JSON) + 1,
        )

    assert location.files("attachments", "art_cut") == {}
    assert not await store.async_exists("attachments", "art_cut", "f")


async def test_spooled_streams_are_compressed(location: Location) -> None:
    store = location.make("zstd")
    size, digest = await store.async_save_stream(
        "attachments", "art_spool", "f", chunks(JSON), "text/markdown", OWNER, max_bytes=len(JSON)
    )

    assert (size, digest) == (len(JSON), hashlib.sha256(JSON).hexdigest())
    assert set(location.files("attachments", "art_spool")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_spool", "f")) == (JSON, "text/markdown")


async def test_delete_removes_either_form(location: Location) -> None:
    store = location.make("zstd")
    await store.async_save("attachments", "art_del", "f", JSON, "application/json", OWNER)
    await store.async_delete("attachments", "art_del", "f")

    assert location.files("attachments", "art_del") == {}
    assert not await store.async_exists("attachments", "art_del", "f")
    with pytest.raises(FileNotFoundError):
        await store.async_load("attachments", "art_del", "f")


async def test_signed_urls_route_encoded_objects_through_the_controller(
    location: Location,
) -> None:
    store = location.make("zstd")
    await store.async_save("images", "img_raw", "image", NOISE, "image/png", OWNER)
    await store.async_save("images", "img_svg", "image", JSON, "image/svg+xml", OWNER)

    encoded_url = await store.async_get_signed_url("images", "img_svg", "image")
    raw_url = await store.async_get_signed_url("images", "img_raw", "image")

    assert encoded_url.startswith(f"{BASE_URL}/api/v1/artifacts/content/images/img_svg/image?")
    if location.backend == "s3":
        assert S3_ENDPOINT is not None and raw_url.startswith(S3_ENDPOINT)
        async with httpx.AsyncClient() as client:
            assert (await client.get(raw_url)).content == NOISE


@pytest.mark.skipif(not S3_ENDPOINT, reason="Requires an explicitly task-owned loopback S3 service")
async def test_s3_encoded_object_is_self_describing_and_streams_in_parts() -> None:
    location = _s3()
    try:
        store = location.make("zstd")
        # Hex text compresses to about half, so the stored stream still spans parts.
        content = os.urandom(10 * 1024 * 1024).hex().encode()
        size, digest = await store.async_receive_stream(
            "attachments",
            "art_parts",
            "f",
            chunks(content, 1024 * 1024),
            "text/plain",
            OWNER,
            expected_size=len(content),
        )
        assert (size, digest) == (len(content), hashlib.sha256(content).hexdigest())
        head = location.s3.head_object(  # type: ignore[union-attr]
            Bucket=location.bucket, Key="attachments/art_parts/f~zst"
        )
        assert head["ContentEncoding"] == "zstd"
        assert head["ContentType"] == "text/plain"
        assert head["ContentLength"] > 8 * 1024 * 1024
        start = len(content) - 5000
        assert await read_range(store, "art_parts", start, len(content) - 1) == content[start:]
    finally:
        _cleanup_bucket(location)


def test_failed_removal_of_the_stale_form_fails_the_write(tmp_path: Path) -> None:
    store = _filesystem(tmp_path).make("zstd")
    # A directory where the encoded form lives cannot be unlinked.
    (tmp_path / "artifacts" / "attachments" / "art_stale" / "f~zst").mkdir(parents=True)

    with pytest.raises(IsADirectoryError):
        store.save("attachments", "art_stale", "f", NOISE, "text/plain", OWNER)


@pytest.mark.parametrize("chunk_size", [4 * 1024, 64 * 1024 + 1, 1024 * 1024])
async def test_stream_form_depends_only_on_the_first_sample(
    location: Location, chunk_size: int
) -> None:
    # Compressible first 64 KiB, incompressible remainder.
    content = JSON[: 64 * 1024] + os.urandom(512 * 1024)
    store = location.make("zstd")
    await store.async_receive_stream(
        "attachments",
        "art_sample",
        "f",
        chunks(content, chunk_size),
        "text/plain",
        OWNER,
        expected_size=len(content),
    )

    assert set(location.files("attachments", "art_sample")) == {"f~zst"}
    assert (await store.async_load("attachments", "art_sample", "f"))[0] == content


async def test_concurrent_opposite_form_writes_never_lose_the_object(location: Location) -> None:
    compressed, raw = location.make("zstd"), location.make("none")
    for round_number in range(25):
        object_id = f"art_race_{round_number}"
        await asyncio.gather(
            compressed.async_save("attachments", object_id, "f", JSON, "text/plain", OWNER),
            raw.async_save("attachments", object_id, "f", JSON, "text/plain", OWNER),
        )
        assert (await raw.async_load("attachments", object_id, "f"))[0] == JSON


async def test_names_without_room_for_the_suffix_stay_raw(location: Location) -> None:
    filename = "n" * 254
    for compression in ("none", "zstd"):
        store = location.make(compression)
        await store.async_save("attachments", "art_long", filename, JSON, "text/plain", OWNER)
        assert location.files("attachments", "art_long") == {filename: JSON}
        assert (await store.async_load("attachments", "art_long", filename))[0] == JSON
        assert await store.async_exists("attachments", "art_long", filename)
        await store.async_receive_stream(
            "attachments",
            "art_long_stream",
            filename,
            chunks(JSON),
            "text/plain",
            OWNER,
            expected_size=len(JSON),
        )
        assert location.files("attachments", "art_long_stream") == {filename: JSON}
    await store.async_delete("attachments", "art_long", filename)
    assert location.files("attachments", "art_long") == {}


async def test_keys_without_room_for_the_suffix_stay_raw(location: Location) -> None:
    # Short last component, but "attachments/art_key/" + filename is 1022 bytes.
    filename = ("d" * 200 + "/") * 4 + "x" * 198
    store = location.make("zstd")
    await store.async_save("attachments", "art_key", filename, JSON, "text/plain", OWNER)

    assert (await store.async_load("attachments", "art_key", filename))[0] == JSON
    assert await read_range_of(store, "art_key", filename, 10, 99) == JSON[10:100]


@pytest.mark.skipif(not S3_ENDPOINT, reason="Requires an explicitly task-owned loopback S3 service")
async def test_s3_spooled_write_republishes_after_a_concurrent_opposite_delete() -> None:
    location = _s3()
    try:
        store = location.make("zstd")
        sdk = store._backend._client  # type: ignore[attr-defined]
        original_delete = sdk.delete_object
        encoded_key = "attachments/art_republish/f~zst"

        def delete_object(**kwargs):
            result = original_delete(**kwargs)
            if kwargs["Key"] == "attachments/art_republish/f":
                # A concurrent raw writer removes our freshly published form.
                original_delete(Bucket=kwargs["Bucket"], Key=encoded_key)
            return result

        sdk.delete_object = delete_object
        await store.async_save_stream(
            "attachments",
            "art_republish",
            "f",
            chunks(JSON),
            "text/plain",
            OWNER,
            max_bytes=len(JSON),
        )
        sdk.delete_object = original_delete

        assert set(location.files("attachments", "art_republish")) == {"f~zst"}
        assert (await store.async_load("attachments", "art_republish", "f"))[0] == JSON
    finally:
        _cleanup_bucket(location)


def test_unknown_compression_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported artifact compression"):
        _filesystem(tmp_path).make("gzip")


@pytest.fixture
async def http_app(
    tmp_path: Path,
) -> AsyncIterator[tuple[ArtifactStore, httpx.AsyncClient, object]]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/compression.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app = FastAPI()
    app.state.session_factory = create_session_factory(engine)
    app.state.artifact_store = _filesystem(tmp_path).make("zstd")
    app.include_router(artifact_router)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            yield app.state.artifact_store, client, app.state.session_factory
    finally:
        await engine.dispose()


async def test_http_downloads_and_ranges_serve_original_bytes(http_app) -> None:
    store, client, factory = http_app
    await store.async_save("attachments", "art_http", "data.json", JSON, "application/json", OWNER)
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id="art_http",
            namespace="attachments",
            object_id="art_http",
            filename="data.json",
            owner_email=OWNER,
            purpose="attachment",
            kind="file",
            mime_type="application/json",
            size_bytes=len(JSON),
            status="attached",
        )
        await session.commit()
    url = store.get_public_url("attachments", "art_http", "data.json")

    full = await client.get(url)
    assert full.status_code == 200
    assert full.content == JSON
    assert full.headers["content-length"] == str(len(JSON))
    assert "content-encoding" not in full.headers

    partial = await client.get(url, headers={"Range": "bytes=10-99"})
    assert partial.status_code == 206
    assert partial.content == JSON[10:100]
    assert partial.headers["content-range"] == f"bytes 10-99/{len(JSON)}"


async def test_compressed_deliverable_hydrates_and_verifies(http_app, tmp_path: Path) -> None:
    store, _client, factory = http_app
    content = "# Report\n\n" + "A paragraph of the report body.\n" * 400
    async with factory() as session:
        await create_user(session, email=OWNER, name=OWNER, password_hash="test")
        await create_agent(session, agent_id="writer", owner_email=OWNER, name="Writer")
        await create_conversation(
            session,
            conversation_id="conv_report",
            user_email=OWNER,
            agent_id="writer",
            context_type="web",
        )
        row = await create_deliverable(
            session,
            conversation_id="conv_report",
            content=content,
            title="Compressed report",
            artifact_store=store,
            published_owner_email=OWNER,
        )
        await session.commit()

    stored = _filesystem(tmp_path).files(row.storage_namespace, row.storage_object_id)
    assert any(name.endswith("~zst") for name in stored)
    hydrated = await hydrate_deliverable_payload(row, store)
    assert hydrated.content == content
