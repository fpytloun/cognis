"""Hash-verified resumable part uploads on the filesystem store and on S3 (opt-in MinIO)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import uuid
from urllib.parse import urlsplit

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig, UploadedPart

PART = 5 * 1024 * 1024


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


async def _upload(store: ArtifactStore, object_id: str, parts: list[bytes]) -> tuple[str, list]:
    upload_id = await store.async_create_part_upload("recordings", object_id, "a.m4a", "audio/mp4")
    stored = []
    for number, value in enumerate(parts, start=1):
        etag = await store.async_put_part(
            "recordings",
            object_id,
            "a.m4a",
            upload_id,
            number,
            io.BytesIO(value),
            len(value),
            _sha(value),
        )
        stored.append(UploadedPart(number=number, etag=etag, sha256=_sha(value)))
    return upload_id, stored


@pytest.fixture
def fs_store(tmp_path) -> ArtifactStore:
    return ArtifactStore(ArtifactStoreConfig(backend="filesystem", path=str(tmp_path)))


@pytest.mark.asyncio
async def test_filesystem_parts_publish_in_order_and_digest_matches(fs_store, tmp_path) -> None:
    parts = [os.urandom(1000), os.urandom(700), os.urandom(5)]
    upload_id, stored = await _upload(fs_store, "art_seg", parts)
    # Re-sending a part with the same bytes is harmless.
    await fs_store.async_put_part(
        "recordings", "art_seg", "a.m4a", upload_id, 2, io.BytesIO(parts[1]), 700, _sha(parts[1])
    )
    whole = b"".join(parts)
    await fs_store.async_complete_part_upload(
        "recordings", "art_seg", "a.m4a", upload_id, stored, "audio/mp4", "o@test.local", len(whole)
    )
    assert await fs_store.async_object_digest("recordings", "art_seg", "a.m4a") == (
        len(whole),
        _sha(whole),
    )
    assert sorted(p.name for p in (tmp_path / "recordings" / "art_seg").iterdir()) == [
        ".metadata.json",
        "a.m4a",
    ]


@pytest.mark.asyncio
async def test_filesystem_part_with_wrong_bytes_leaves_nothing(fs_store, tmp_path) -> None:
    upload_id = await fs_store.async_create_part_upload(
        "recordings", "art_bad", "a.m4a", "audio/mp4"
    )
    with pytest.raises(ValueError, match="reserved hash"):
        await fs_store.async_put_part(
            "recordings", "art_bad", "a.m4a", upload_id, 1, io.BytesIO(b"x" * 10), 10, _sha(b"y")
        )
    assert list((tmp_path / "recordings" / "art_bad").iterdir()) == []
    assert await fs_store.async_object_digest("recordings", "art_bad", "a.m4a") is None


@pytest.mark.asyncio
async def test_discard_removes_unpublished_filesystem_parts(fs_store, tmp_path) -> None:
    await _upload(fs_store, "art_gone", [b"abc"])
    await fs_store.async_discard_staged_object("recordings", "art_gone")
    assert not (tmp_path / "recordings" / "art_gone").exists()


@pytest.mark.skipif(
    not os.environ.get("COGNIS_BINARY_TEST_S3_ENDPOINT"),
    reason="Requires an explicitly task-owned loopback S3 service",
)
@pytest.mark.asyncio
async def test_loopback_s3_checksums_lost_ack_and_abort() -> None:
    endpoint = os.environ["COGNIS_BINARY_TEST_S3_ENDPOINT"]
    assert urlsplit(endpoint).hostname in {"127.0.0.1", "localhost"}
    bucket = "recording-parts-" + uuid.uuid4().hex[:12]
    sdk = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ.get("COGNIS_BINARY_TEST_S3_ACCESS_KEY", "test"),
        aws_secret_access_key=os.environ.get("COGNIS_BINARY_TEST_S3_SECRET_KEY", "test"),
        region_name="us-east-1",
        config=Config(signature_version="s3v4"),
    )
    await asyncio.to_thread(sdk.create_bucket, Bucket=bucket)
    store = ArtifactStore(
        ArtifactStoreConfig(
            backend="s3",
            s3_endpoint=endpoint,
            s3_bucket=bucket,
            s3_access_key=os.environ.get("COGNIS_BINARY_TEST_S3_ACCESS_KEY", "test"),
            s3_secret_key=os.environ.get("COGNIS_BINARY_TEST_S3_SECRET_KEY", "test"),
            s3_region="us-east-1",
        )
    )
    first, second = os.urandom(PART), os.urandom(1234)
    upload_id, stored = await _upload(store, "art_s3", [first, second])

    # S3 and MinIO refuse bytes that do not match the reserved hash; simulators such as moto
    # do not verify checksums, so this check runs only against a verifying service.
    if os.environ.get("COGNIS_BINARY_TEST_S3_VERIFIES_CHECKSUMS") == "1":
        with pytest.raises(ClientError):
            await store.async_put_part(
                "recordings",
                "art_s3",
                "a.m4a",
                upload_id,
                2,
                io.BytesIO(b"z" * 1234),
                1234,
                _sha(second),
            )

    whole = first + second
    await store.async_complete_part_upload(
        "recordings", "art_s3", "a.m4a", upload_id, stored, "audio/mp4", None, len(whole)
    )
    # A repeated completion after a lost acknowledgment may fail; the object is authoritative.
    try:
        await store.async_complete_part_upload(
            "recordings", "art_s3", "a.m4a", upload_id, stored, "audio/mp4", None, len(whole)
        )
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == "NoSuchUpload"
    assert await store.async_object_digest("recordings", "art_s3", "a.m4a") == (
        len(whole),
        _sha(whole),
    )

    # Aborting by prefix fences a late part write to an unfinished upload.
    late_id, _ = await _upload(store, "art_late", [b"q" * 10])
    await store.async_discard_staged_object("recordings", "art_late")
    with pytest.raises(ClientError):
        await store.async_put_part(
            "recordings", "art_late", "a.m4a", late_id, 2, io.BytesIO(b"r"), 1, _sha(b"r")
        )
    # Superseded uploads of one object go; the live one keeps working.
    stale_id, _ = await _upload(store, "art_two", [b"s" * 10])
    live_id, _ = await _upload(store, "art_two", [b"t" * 10])
    await store.async_abort_superseded_uploads("recordings", "art_two", live_id)
    open_uploads = await asyncio.to_thread(
        sdk.list_multipart_uploads, Bucket=bucket, Prefix="recordings/art_two/"
    )
    assert [u["UploadId"] for u in open_uploads.get("Uploads", [])] == [live_id]
    assert stale_id != live_id
    await store.async_discard_staged_object("recordings", "art_two")
    await store.async_discard_staged_object("recordings", "art_s3")
    listed = await asyncio.to_thread(sdk.list_objects_v2, Bucket=bucket)
    assert not listed.get("Contents")
