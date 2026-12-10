"""Artifact storage with filesystem and S3 backends.

Follows the same pattern as Mnemory's ArtifactBackend — a Protocol
interface with pluggable backends selected by configuration.

Storage layout: {namespace}/{object_id}/{filename}; compressed objects use
{namespace}/{object_id}/{filename}~zst (see ``cognis.artifacts.encoding``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, BinaryIO, Protocol, runtime_checkable
from urllib.parse import quote

from cognis import json_codec as json
from cognis.artifacts import encoding as codec
from cognis.artifacts.json_validation import JSONStreamValidator, is_json_mime_type
from cognis.artifacts.streaming import (
    EncodingStreamWriter,
    FilesystemStreamWriter,
    S3StreamWriter,
    StreamWriter,
    storage_io,
    write_stream,
)
from cognis.logging import get_logger

logger = get_logger(__name__)

# Safe path component pattern — rejects traversal attempts
_SAFE_PATH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@/-]*$")
_MAX_ARTIFACT_SIZE_DEFAULT = 50 * 1024 * 1024  # 50 MB


@dataclass(frozen=True)
class ArtifactStoreConfig:
    """Configuration for the artifact store."""

    backend: str = "filesystem"  # "filesystem" or "s3"
    path: str = ""  # filesystem base path
    s3_endpoint: str = "http://localhost:9000"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = "cognis-artifacts"
    s3_region: str = ""
    max_size_bytes: int = _MAX_ARTIFACT_SIZE_DEFAULT
    base_url: str = ""
    signing_secret: str = ""
    signed_url_ttl_seconds: int = 3600
    # Encoding for new writes: "none" or "zstd". Reads decode either form.
    compression: str = "none"


@dataclass(frozen=True)
class ArtifactMetadata:
    """Metadata stored alongside an artifact."""

    content_type: str
    size: int
    owner_email: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "content_type": self.content_type,
            "size": self.size,
            "owner_email": self.owner_email,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtifactMetadata:
        return cls(
            content_type=str(data.get("content_type", "application/octet-stream")),
            size=int(data.get("size", 0)),
            owner_email=data.get("owner_email"),
        )


def _validate_path_component(component: str) -> None:
    """Validate a path component to prevent traversal attacks."""
    if not component:
        raise ValueError("Empty path component")
    if ".." in component:
        raise ValueError(f"Path traversal detected: {component}")
    if not _SAFE_PATH_RE.match(component):
        raise ValueError(f"Unsafe path component: {component}")


def sanitize_artifact_filename(filename: str | None, *, default: str = "attachment") -> str:
    """Return a safe storage filename derived from a user-facing filename."""
    fallback = re.sub(r"[^a-zA-Z0-9._:@-]+", "_", default).strip("._") or "attachment"
    raw = (filename or "").replace("\\", "/").strip()
    candidate = Path(raw).name if raw else fallback
    sanitized = re.sub(r"[^a-zA-Z0-9._:@-]+", "_", candidate).strip("._")
    if not sanitized:
        sanitized = fallback
    if not sanitized[0].isalnum():
        sanitized = f"{fallback}_{sanitized}"
    _validate_path_component(sanitized)
    return sanitized


class RangeReader(Protocol):
    """Common readable boundary for local files and S3 response bodies."""

    def read(self, size: int = -1, /) -> bytes: ...

    def close(self) -> None: ...


@runtime_checkable
class ArtifactBackend(Protocol):
    """Protocol for artifact storage backends.

    Storage path: {namespace}/{object_id}/{filename}

    Write methods receive bytes already in the stored ``encoding`` (``None`` is
    raw); ``size`` is always the logical size. Publishing one form removes the
    other form of the same file. Read methods resolve either form and return
    logical bytes. ``save_file`` reads a seekable ``source`` from offset 0 and
    may read it twice. ``stream_writer`` destinations are freshly reserved
    upload slots: an aborted stream removes what it published.
    """

    def stream_writer(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        size: int,
        content_type: str = "application/octet-stream",
        encoding: str | None = None,
    ) -> StreamWriter: ...

    def save(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: bytes,
        content_type: str,
        owner_email: str | None,
        *,
        size: int,
        encoding: str | None = None,
    ) -> None: ...

    def load(self, namespace: str, object_id: str, filename: str) -> tuple[bytes, str]:
        """Load logical artifact content and content_type."""
        ...

    def load_metadata(
        self, namespace: str, object_id: str, filename: str
    ) -> ArtifactMetadata | None:
        """Load artifact metadata without content."""
        ...

    def save_file(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        source: BinaryIO,
        size: int,
        content_type: str,
        owner_email: str | None,
        encoding: str | None = None,
    ) -> None: ...

    def open_range(
        self, namespace: str, object_id: str, filename: str, start: int, end: int
    ) -> RangeReader: ...

    def delete(self, namespace: str, object_id: str, filename: str) -> None: ...

    def delete_object(self, namespace: str, object_id: str) -> None:
        """Delete all files for an object."""
        ...

    def abort_uploads(self, namespace: str, object_id: str, keep: str | None = None) -> None:
        """Abort incomplete uploads for a storage object, except the ``keep`` upload id."""
        ...

    def exists(self, namespace: str, object_id: str, filename: str) -> bool: ...

    def is_stored(self, namespace: str, object_id: str, filename: str) -> bool:
        """Whether a stored form exists; storage errors other than absence raise."""
        ...

    def iter_objects(self) -> Iterator[StoredObject]:
        """Yield every object in the store, in any order."""
        ...

    def object_size(self, namespace: str, object_id: str, filename: str) -> int | None:
        """Return the raw-form stored size, or None when it does not exist.

        Part uploads are never encoded, so their objects always have a raw form.
        """
        ...

    def create_part_upload(
        self, namespace: str, object_id: str, filename: str, content_type: str
    ) -> str:
        """Start a resumable part upload and return its upload id."""
        ...

    def put_part(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        part_number: int,
        source: BinaryIO,
        size: int,
        sha256: str,
    ) -> str:
        """Store one part whose bytes must match sha256; return its ETag."""
        ...

    def complete_part_upload(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        parts: list[UploadedPart],
        content_type: str,
        owner_email: str | None,
        size: int,
    ) -> None:
        """Publish the parts, in order, as the object."""
        ...

    def get_signed_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int,
    ) -> str | None: ...

    def recompress(
        self, namespace: str, object_id: str, filename: str, *, publish: bool
    ) -> Recompression:
        """Convert an existing raw object to its encoded form (operator backfill).

        Creates the encoded form beside the raw one only if no encoded form
        exists (an existing one is adopted when it holds the same bytes),
        verifies that the stored copy decodes to the raw bytes, and deletes the
        raw form only if it did not change meanwhile. A raw form rewritten
        meanwhile makes it withdraw its own copy. Readers find a valid form at
        every step. Without ``publish`` it only measures.
        """
        ...

    def withdraw_encoded(self, namespace: str, object_id: str, filename: str, token: str) -> None:
        """Delete the encoded form if it is still the copy identified by ``token``."""
        ...


# Largest object a single S3 PutObject accepts.
S3_SINGLE_PUT_MAX_BYTES = 5 * 1024**3


@dataclass(frozen=True)
class StoredObject:
    """One object as the backend lists it: stored key, stored size, last write."""

    key: str
    size: int
    modified_at: datetime


@dataclass(frozen=True)
class Recompression:
    """Outcome of converting one stored raw object to its encoded form.

    ``outcome`` is ``compressed``, ``would_compress`` (measured only),
    ``low_ratio``, ``already_compressed``, ``already_encoded``, ``missing``,
    ``changed`` (rewritten meanwhile), ``raw_gone`` (the verified encoded copy
    is in place but the raw form disappeared meanwhile, through another
    conversion or a deletion), ``conflict`` (a different encoded form exists
    beside the raw one; both are left alone), ``too_large`` (S3: the encoded
    form exceeds a single PUT) or ``name_too_long``. ``token``
    identifies the verified encoded copy for ``withdraw_encoded``.
    """

    outcome: str
    original: int = 0
    stored: int = 0
    token: str | None = None


def _compress_raw(source: Any, spool: IO[bytes], size: int) -> tuple[Recompression, str]:
    """Compress raw bytes of ``size`` into ``spool``; return the outcome and raw digest.

    The outcome is ``would_compress`` when the encoded form is worth storing.
    """
    head = source.read(codec.SIGNATURE_BYTES)
    if codec.has_compressed_signature(head):
        return Recompression(codec.ALREADY_COMPRESSED, size), ""
    digest = hashlib.sha256(head)
    total = len(head)
    compressor = codec.stream_compressor(size)
    spool.write(compressor.compress(head))
    while block := source.read(1024 * 1024):
        digest.update(block)
        total += len(block)
        if total > size:
            break
        spool.write(compressor.compress(block))
    if total != size:
        return Recompression("changed", size), ""
    spool.write(compressor.flush())
    stored = spool.tell()
    outcome = "would_compress" if codec.is_worth_storing(size, stored) else "low_ratio"
    return Recompression(outcome, size, stored), digest.hexdigest()


def _decodes_to(source: Any, expected: tuple[int, str], *, key: str) -> bool:
    """Whether a stored encoded object decodes to bytes of the expected size and digest."""
    try:
        return codec.decoded_digest(source, key=key) == expected
    except codec.ArtifactDecodeError:
        return False


@dataclass(frozen=True)
class UploadedPart:
    """A stored part of a resumable upload."""

    number: int
    etag: str
    sha256: str


def _part_filename(upload_id: str, part_number: int) -> str:
    return f"part-{upload_id}-{part_number:05d}"


class FilesystemArtifactBackend:
    """Store artifacts on the local filesystem.

    Layout: {base_path}/{namespace}/{object_id}/{filename}
    Metadata: {base_path}/{namespace}/{object_id}/.metadata.json
    """

    def __init__(self, base_path: Path) -> None:
        self._base = base_path
        self._base.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, namespace: str, object_id: str, filename: str) -> Path:
        _validate_path_component(namespace)
        _validate_path_component(object_id)
        _validate_path_component(filename)
        path = self._base / namespace / object_id / filename
        resolved = path.resolve()
        if not resolved.is_relative_to(self._base.resolve()):
            raise ValueError("Path traversal detected")
        return resolved

    def _metadata_path(self, namespace: str, object_id: str) -> Path:
        return self._base / namespace / object_id / ".metadata.json"

    def _forms(
        self, namespace: str, object_id: str, filename: str, encoding: str | None
    ) -> tuple[Path, Path | None]:
        """Return the (target, stale) paths for a write in ``encoding``.

        A raw name too long for an encoded sibling has no encoded form (``None``).
        """
        raw = self._resolve_path(namespace, object_id, filename)
        if not codec.has_encoded_form(namespace, object_id, filename):
            return raw, None
        encoded = raw.with_name(codec.encoded_filename(raw.name))
        return (encoded, raw) if encoding == codec.ZSTD else (raw, encoded)

    def _publish(self, path: Path, stale: Path | None, write: Callable[[], None]) -> None:
        """Write one form, remove the other, and keep at least one form under races.

        A concurrent writer of the opposite form may delete ours after we delete
        theirs; republishing once leaves the last finishing writer's form in place.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        write()
        if stale is not None:
            stale.unlink(missing_ok=True)
            if not path.exists():
                write()

    def stream_writer(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        size: int,
        content_type: str = "application/octet-stream",
        encoding: str | None = None,
    ) -> StreamWriter:
        """Create a private, atomically committed streaming destination."""
        target, stale = self._forms(namespace, object_id, filename, encoding)
        return FilesystemStreamWriter(target, self._metadata_path(namespace, object_id), stale)

    def save(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: bytes,
        content_type: str,
        owner_email: str | None,
        *,
        size: int,
        encoding: str | None = None,
    ) -> None:
        path, stale = self._forms(namespace, object_id, filename, encoding)

        def write() -> None:
            path.write_bytes(content)

        self._publish(path, stale, write)
        # Write metadata sidecar
        meta = ArtifactMetadata(
            content_type=content_type,
            size=size,
            owner_email=owner_email,
        )
        meta_path = self._metadata_path(namespace, object_id)
        meta_path.write_text(json.dumps(meta.to_dict()), encoding="utf-8")

    def load(self, namespace: str, object_id: str, filename: str) -> tuple[bytes, str]:
        raw, encoded = self._forms(namespace, object_id, filename, None)
        logical = f"{namespace}/{object_id}/{filename}"
        try:
            content = raw.read_bytes()
        except FileNotFoundError:
            if encoded is None:
                raise FileNotFoundError(f"Artifact not found: {logical}") from None
            try:
                content = codec.decompress_bytes(encoded.read_bytes(), key=logical)
            except FileNotFoundError:
                # An encoded-to-raw rewrite may have published raw meanwhile.
                try:
                    content = raw.read_bytes()
                except FileNotFoundError:
                    raise FileNotFoundError(f"Artifact not found: {logical}") from None
        meta = self.load_metadata(namespace, object_id, filename)
        content_type = meta.content_type if meta else "application/octet-stream"
        return content, content_type

    def save_file(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        source: BinaryIO,
        size: int,
        content_type: str,
        owner_email: str | None,
        encoding: str | None = None,
    ) -> None:
        path, stale = self._forms(namespace, object_id, filename, encoding)

        def write() -> None:
            source.seek(0)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staging:
                staging_path = Path(staging.name)
                try:
                    shutil.copyfileobj(source, staging, 256 * 1024)
                    staging.flush()
                    os.fsync(staging.fileno())
                    staging.close()
                    staging_path.replace(path)
                finally:
                    staging_path.unlink(missing_ok=True)

        self._publish(path, stale, write)
        meta = ArtifactMetadata(content_type=content_type, size=size, owner_email=owner_email)
        self._metadata_path(namespace, object_id).write_text(json.dumps(meta.to_dict()))

    def open_range(
        self, namespace: str, object_id: str, filename: str, start: int, end: int
    ) -> RangeReader:
        raw, encoded = self._forms(namespace, object_id, filename, None)
        try:
            source = raw.open("rb")
        except FileNotFoundError:
            if encoded is None:
                raise
            try:
                stored = encoded.open("rb")
            except FileNotFoundError:
                # An encoded-to-raw rewrite may have published raw meanwhile.
                source = raw.open("rb")
            else:
                return codec.DecodingRangeReader(
                    stored, start, key=f"{namespace}/{object_id}/{filename}"
                )
        source.seek(start)
        return source

    def load_metadata(
        self, namespace: str, object_id: str, filename: str
    ) -> ArtifactMetadata | None:
        _validate_path_component(namespace)
        _validate_path_component(object_id)
        meta_path = self._metadata_path(namespace, object_id)
        if not meta_path.exists():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return ArtifactMetadata.from_dict(data)
        except (json.JSONDecodeError, KeyError):
            return None

    def delete(self, namespace: str, object_id: str, filename: str) -> None:
        for path in self._forms(namespace, object_id, filename, None):
            if path is not None:
                path.unlink(missing_ok=True)

    def delete_object(self, namespace: str, object_id: str) -> None:
        _validate_path_component(namespace)
        _validate_path_component(object_id)
        obj_dir = self._base / namespace / object_id
        resolved = obj_dir.resolve()
        if resolved.is_relative_to(self._base.resolve()) and resolved.is_dir():
            shutil.rmtree(resolved)

    def abort_uploads(self, namespace: str, object_id: str, keep: str | None = None) -> None:
        """Remove the part files of every upload but ``keep``."""
        directory = self._resolve_path(namespace, object_id, "x").parent
        if not directory.is_dir():
            return
        for path in directory.glob("part-*"):
            if keep is None or not path.name.startswith(f"part-{keep}-"):
                path.unlink(missing_ok=True)

    def exists(self, namespace: str, object_id: str, filename: str) -> bool:
        try:
            raw, encoded = self._forms(namespace, object_id, filename, None)
        except ValueError:
            return False
        return raw.exists() or (encoded is not None and encoded.exists())

    def is_stored(self, namespace: str, object_id: str, filename: str) -> bool:
        raw, encoded = self._forms(namespace, object_id, filename, None)
        return raw.is_file() or (encoded is not None and encoded.is_file())

    def iter_objects(self) -> Iterator[StoredObject]:
        for directory, _subdirectories, files in os.walk(self._base):
            relative = Path(directory).relative_to(self._base)
            for name in files:
                try:
                    found = os.stat(os.path.join(directory, name))
                except FileNotFoundError:  # removed while listing
                    continue
                yield StoredObject(
                    (relative / name).as_posix(),
                    found.st_size,
                    datetime.fromtimestamp(found.st_mtime, UTC),
                )

    def object_size(self, namespace: str, object_id: str, filename: str) -> int | None:
        path = self._resolve_path(namespace, object_id, filename)
        return path.stat().st_size if path.is_file() else None

    def create_part_upload(
        self, namespace: str, object_id: str, filename: str, content_type: str
    ) -> str:
        """Part files live in the object directory, so deleting the object reclaims them."""
        self._resolve_path(namespace, object_id, filename).parent.mkdir(parents=True, exist_ok=True)
        return f"fs{uuid.uuid4().hex}"

    def put_part(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        part_number: int,
        source: BinaryIO,
        size: int,
        sha256: str,
    ) -> str:
        path = self._resolve_path(namespace, object_id, _part_filename(upload_id, part_number))
        path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staging:
            staging_path = Path(staging.name)
            try:
                while block := source.read(256 * 1024):
                    digest.update(block)
                    staging.write(block)
                staging.flush()
                os.fsync(staging.fileno())
                staging.close()
                if digest.hexdigest() != sha256:
                    raise ValueError("Part content does not match its reserved hash")
                # Same-hash writers race only to publish identical bytes.
                staging_path.replace(path)
            finally:
                staging_path.unlink(missing_ok=True)
        return sha256

    def complete_part_upload(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        parts: list[UploadedPart],
        content_type: str,
        owner_email: str | None,
        size: int,
    ) -> None:
        path = self._resolve_path(namespace, object_id, filename)
        part_paths = [
            self._resolve_path(namespace, object_id, _part_filename(upload_id, part.number))
            for part in parts
        ]
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staging:
            staging_path = Path(staging.name)
            try:
                for part_path in part_paths:
                    with part_path.open("rb") as source:
                        shutil.copyfileobj(source, staging, 1024 * 1024)
                staging.flush()
                os.fsync(staging.fileno())
                staging.close()
                staging_path.replace(path)
            finally:
                staging_path.unlink(missing_ok=True)
        meta = ArtifactMetadata(content_type=content_type, size=size, owner_email=owner_email)
        self._metadata_path(namespace, object_id).write_text(json.dumps(meta.to_dict()))
        for part_path in part_paths:
            part_path.unlink(missing_ok=True)

    def get_signed_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int,
    ) -> str | None:
        return None

    @staticmethod
    def _token(stat: os.stat_result) -> str:
        return f"{stat.st_ino}:{stat.st_mtime_ns}"

    def recompress(
        self, namespace: str, object_id: str, filename: str, *, publish: bool
    ) -> Recompression:
        raw, encoded = self._forms(namespace, object_id, filename, None)
        if encoded is None:
            return Recompression("name_too_long")
        logical = f"{namespace}/{object_id}/{filename}"
        try:
            source = raw.open("rb")
        except FileNotFoundError:
            return Recompression("already_encoded" if encoded.exists() else "missing")
        created: str | None = None
        with source:
            before = os.fstat(source.fileno())
            with tempfile.NamedTemporaryFile(dir=raw.parent, delete=False) as spool:
                spool_path = Path(spool.name)
                try:
                    result, digest = _compress_raw(source, spool, before.st_size)
                    if result.outcome != "would_compress" or not publish:
                        return result
                    spool.flush()
                    os.fsync(spool.fileno())
                    spool.close()
                    # Create, never replace: an existing encoded form can be a
                    # writer's newer bytes. Both forms now hold the same bytes.
                    with contextlib.suppress(FileExistsError):
                        os.link(spool_path, encoded)
                        created = self._token(os.stat(spool_path))
                finally:
                    spool_path.unlink(missing_ok=True)
        try:
            stored = encoded.open("rb")
        except FileNotFoundError:
            return Recompression("changed", before.st_size)
        token = self._token(os.fstat(stored.fileno()))
        if created is not None and token != created:
            stored.close()
            return Recompression("changed", before.st_size)
        if not _decodes_to(stored, (before.st_size, digest), key=logical):
            if created is None:
                return Recompression("conflict", before.st_size)
            self.withdraw_encoded(namespace, object_id, filename, token)
            raise codec.ArtifactDecodeError(f"Encoded copy does not match the original: {logical}")
        try:
            current = raw.stat()
        except FileNotFoundError:
            return Recompression("raw_gone", result.original, result.stored, token)
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ):
            self.withdraw_encoded(namespace, object_id, filename, token)
            return Recompression("changed", before.st_size)
        raw.unlink(missing_ok=True)
        return Recompression("compressed", result.original, result.stored, token)

    def withdraw_encoded(self, namespace: str, object_id: str, filename: str, token: str) -> None:
        _raw, encoded = self._forms(namespace, object_id, filename, None)
        if encoded is None:
            return
        with contextlib.suppress(FileNotFoundError):
            if self._token(encoded.stat()) == token:
                encoded.unlink()


class S3ArtifactBackend:
    """Store artifacts in S3 (or MinIO-compatible storage).

    Object key: {namespace}/{object_id}/{filename}
    Metadata stored as S3 object metadata.
    """

    def __init__(self, config: ArtifactStoreConfig) -> None:
        import boto3
        from botocore.config import Config as BotoConfig

        kwargs: dict[str, Any] = {
            "endpoint_url": config.s3_endpoint,
            "aws_access_key_id": config.s3_access_key,
            "aws_secret_access_key": config.s3_secret_key,
            "config": BotoConfig(signature_version="s3v4"),
        }
        if config.s3_region:
            kwargs["region_name"] = config.s3_region

        self._client = boto3.client("s3", **kwargs)
        self._bucket = config.s3_bucket
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except Exception:
            try:
                self._client.create_bucket(Bucket=self._bucket)
                logger.info("Created S3 bucket", extra={"extra_data": {"bucket": self._bucket}})
            except Exception:
                logger.warning(
                    "Failed to create S3 bucket",
                    extra={"extra_data": {"bucket": self._bucket}},
                )

    def _key(self, namespace: str, object_id: str, filename: str) -> str:
        _validate_path_component(namespace)
        _validate_path_component(object_id)
        _validate_path_component(filename)
        return f"{namespace}/{object_id}/{filename}"

    def _meta_key(self, namespace: str, object_id: str) -> str:
        return f"{namespace}/{object_id}/.metadata.json"

    def _forms(
        self, namespace: str, object_id: str, filename: str, encoding: str | None
    ) -> tuple[str, str | None]:
        """Return the (target, stale) keys for a write in ``encoding``.

        A raw name too long for an encoded sibling has no encoded form (``None``).
        """
        raw = self._key(namespace, object_id, filename)
        if not codec.has_encoded_form(namespace, object_id, filename):
            return raw, None
        encoded = codec.encoded_filename(raw)
        return (encoded, raw) if encoding == codec.ZSTD else (raw, encoded)

    def _publish(self, key: str, stale: str | None, write: Callable[[], None]) -> None:
        """Write one form, remove the other, and keep at least one form under races.

        A concurrent writer of the opposite form may delete ours after we delete
        theirs; republishing once leaves the last finishing writer's form in place.
        """
        write()
        if stale is None:
            return
        self._client.delete_object(Bucket=self._bucket, Key=stale)
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            if not self._is_missing(exc):
                raise
            write()

    @staticmethod
    def _object_args(content_type: str, encoding: str | None) -> dict[str, Any]:
        args: dict[str, Any] = {"ContentType": content_type}
        if encoding is not None:
            args["ContentEncoding"] = encoding
        return args

    def _is_missing(self, exc: Exception) -> bool:
        from botocore.exceptions import ClientError

        return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in {
            "404",
            "NoSuchKey",
            "NotFound",
        }

    def stream_writer(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        size: int,
        content_type: str = "application/octet-stream",
        encoding: str | None = None,
    ) -> StreamWriter:
        """Create a bounded-memory parallel multipart destination."""
        target, stale = self._forms(namespace, object_id, filename, encoding)
        return S3StreamWriter(
            self._client,
            self._bucket,
            target,
            self._meta_key(namespace, object_id),
            size,
            content_type,
            stale_key=stale,
            content_encoding=encoding,
        )

    def save(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: bytes,
        content_type: str,
        owner_email: str | None,
        *,
        size: int,
        encoding: str | None = None,
    ) -> None:
        key, stale = self._forms(namespace, object_id, filename, encoding)

        def write() -> None:
            self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=content,
                **self._object_args(content_type, encoding),
            )

        self._publish(key, stale, write)
        # Store metadata as separate JSON object
        meta = ArtifactMetadata(
            content_type=content_type,
            size=size,
            owner_email=owner_email,
        )
        self._client.put_object(
            Bucket=self._bucket,
            Key=self._meta_key(namespace, object_id),
            Body=json.dumps(meta.to_dict()).encode(),
            ContentType="application/json",
        )

    def load(self, namespace: str, object_id: str, filename: str) -> tuple[bytes, str]:
        key, encoded_key = self._forms(namespace, object_id, filename, None)
        missing = self._client.exceptions.NoSuchKey
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
            content = response["Body"].read()
        except missing:
            if encoded_key is None:
                raise FileNotFoundError(f"Artifact not found: {key}") from None
            try:
                response = self._client.get_object(Bucket=self._bucket, Key=encoded_key)
                content = codec.decompress_bytes(response["Body"].read(), key=key)
            except missing:
                # An encoded-to-raw rewrite may have published raw meanwhile.
                try:
                    response = self._client.get_object(Bucket=self._bucket, Key=key)
                except missing:
                    raise FileNotFoundError(f"Artifact not found: {key}") from None
                content = response["Body"].read()
        content_type = response.get("ContentType", "application/octet-stream")
        return content, content_type

    def save_file(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        source: BinaryIO,
        size: int,
        content_type: str,
        owner_email: str | None,
        encoding: str | None = None,
    ) -> None:
        key, stale = self._forms(namespace, object_id, filename, encoding)

        def write() -> None:
            # The transfer manager closes the file it is given; hand it a
            # duplicate descriptor so a republish can read the source again.
            with os.fdopen(os.dup(source.fileno()), "rb") as handle:
                handle.seek(0)
                self._client.upload_fileobj(
                    handle,
                    self._bucket,
                    key,
                    ExtraArgs=self._object_args(content_type, encoding),
                )

        self._publish(key, stale, write)
        meta = ArtifactMetadata(content_type=content_type, size=size, owner_email=owner_email)
        self._client.put_object(
            Bucket=self._bucket,
            Key=self._meta_key(namespace, object_id),
            Body=json.dumps(meta.to_dict()).encode(),
            ContentType="application/json",
        )

    def open_range(
        self, namespace: str, object_id: str, filename: str, start: int, end: int
    ) -> RangeReader:
        key, encoded_key = self._forms(namespace, object_id, filename, None)
        try:
            return self._client.get_object(
                Bucket=self._bucket, Key=key, Range=f"bytes={start}-{end}"
            )["Body"]
        except self._client.exceptions.NoSuchKey:
            if encoded_key is None:
                raise
            try:
                body = self._client.get_object(Bucket=self._bucket, Key=encoded_key)["Body"]
            except self._client.exceptions.NoSuchKey:
                # An encoded-to-raw rewrite may have published raw meanwhile.
                return self._client.get_object(
                    Bucket=self._bucket, Key=key, Range=f"bytes={start}-{end}"
                )["Body"]
            return codec.DecodingRangeReader(body, start, key=key)

    def load_metadata(
        self, namespace: str, object_id: str, filename: str
    ) -> ArtifactMetadata | None:
        meta_key = self._meta_key(namespace, object_id)
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=meta_key)
            data = json.loads(response["Body"].read())
            return ArtifactMetadata.from_dict(data)
        except Exception:
            return None

    def delete(self, namespace: str, object_id: str, filename: str) -> None:
        for key in self._forms(namespace, object_id, filename, None):
            if key is not None:
                self._client.delete_object(Bucket=self._bucket, Key=key)

    def delete_object(self, namespace: str, object_id: str) -> None:
        _validate_path_component(namespace)
        _validate_path_component(object_id)
        prefix = f"{namespace}/{object_id}/"
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            objects = page.get("Contents", [])
            if not objects:
                continue
            for obj in objects:
                self._client.delete_object(Bucket=self._bucket, Key=obj["Key"])

    def abort_uploads(self, namespace: str, object_id: str, keep: str | None = None) -> None:
        """Reclaim multipart state even when its creating controller has crashed."""
        from botocore.exceptions import ClientError

        _validate_path_component(namespace)
        _validate_path_component(object_id)
        prefix = f"{namespace}/{object_id}/"
        paginator = self._client.get_paginator("list_multipart_uploads")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            for upload in page.get("Uploads", []):
                if not upload["Key"].startswith(prefix) or upload["UploadId"] == keep:
                    continue
                try:
                    self._client.abort_multipart_upload(
                        Bucket=self._bucket, Key=upload["Key"], UploadId=upload["UploadId"]
                    )
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                        raise

    def exists(self, namespace: str, object_id: str, filename: str) -> bool:
        for key in self._forms(namespace, object_id, filename, None):
            if key is None:
                continue
            try:
                self._client.head_object(Bucket=self._bucket, Key=key)
                return True
            except Exception:
                continue
        return False

    def is_stored(self, namespace: str, object_id: str, filename: str) -> bool:
        keys = self._forms(namespace, object_id, filename, None)
        return any(self._head(key) is not None for key in keys if key is not None)

    def iter_objects(self) -> Iterator[StoredObject]:
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket):
            for item in page.get("Contents", []):
                yield StoredObject(str(item["Key"]), int(item["Size"]), item["LastModified"])

    def object_size(self, namespace: str, object_id: str, filename: str) -> int | None:
        from botocore.exceptions import ClientError

        try:
            head = self._client.head_object(
                Bucket=self._bucket, Key=self._key(namespace, object_id, filename)
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        return int(head["ContentLength"])

    def create_part_upload(
        self, namespace: str, object_id: str, filename: str, content_type: str
    ) -> str:
        """S3 itself rejects a part whose bytes do not match the declared SHA-256."""
        response = self._client.create_multipart_upload(
            Bucket=self._bucket,
            Key=self._key(namespace, object_id, filename),
            ContentType=content_type,
            ChecksumAlgorithm="SHA256",
        )
        return str(response["UploadId"])

    def put_part(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        part_number: int,
        source: BinaryIO,
        size: int,
        sha256: str,
    ) -> str:
        response = self._client.upload_part(
            Bucket=self._bucket,
            Key=self._key(namespace, object_id, filename),
            UploadId=upload_id,
            PartNumber=part_number,
            Body=source,
            ContentLength=size,
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=_b64_sha256(sha256),
        )
        return str(response["ETag"])

    def complete_part_upload(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        parts: list[UploadedPart],
        content_type: str,
        owner_email: str | None,
        size: int,
    ) -> None:
        self._client.complete_multipart_upload(
            Bucket=self._bucket,
            Key=self._key(namespace, object_id, filename),
            UploadId=upload_id,
            MultipartUpload={
                "Parts": [
                    {
                        "PartNumber": part.number,
                        "ETag": part.etag,
                        "ChecksumSHA256": _b64_sha256(part.sha256),
                    }
                    for part in parts
                ]
            },
        )
        meta = ArtifactMetadata(content_type=content_type, size=size, owner_email=owner_email)
        self._client.put_object(
            Bucket=self._bucket,
            Key=self._meta_key(namespace, object_id),
            Body=json.dumps(meta.to_dict()).encode(),
            ContentType="application/json",
        )

    def get_signed_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int,
    ) -> str | None:
        """Presign the raw form; encoded objects must be decoded by the controller."""
        key = self._key(namespace, object_id, filename)
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            if self._is_missing(exc):
                return None
            raise
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=ttl_seconds,
        )

    @staticmethod
    def _is_replaced(exc: Exception) -> bool:
        """Whether a conditional request failed because the object changed."""
        from botocore.exceptions import ClientError

        return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in {
            "412",
            "PreconditionFailed",
        }

    def _head(self, key: str) -> dict[str, Any] | None:
        try:
            return dict(self._client.head_object(Bucket=self._bucket, Key=key))
        except Exception as exc:
            if self._is_missing(exc):
                return None
            raise

    @staticmethod
    def _token(response: Mapping[str, Any]) -> str:
        modified = response["LastModified"]
        return f"{response['ETag']}@{modified.isoformat()}"

    def recompress(
        self, namespace: str, object_id: str, filename: str, *, publish: bool
    ) -> Recompression:
        from botocore.exceptions import ClientError

        raw, encoded = self._forms(namespace, object_id, filename, None)
        if encoded is None:
            return Recompression("name_too_long")
        before = self._head(raw)
        if before is None:
            return Recompression(
                "already_encoded" if self._head(encoded) is not None else "missing"
            )
        size = int(before["ContentLength"])
        try:
            body = self._client.get_object(Bucket=self._bucket, Key=raw, IfMatch=before["ETag"])[
                "Body"
            ]
        except ClientError as exc:
            if self._is_missing(exc) or self._is_replaced(exc):
                return Recompression("changed", size)
            raise
        created: str | None = None
        with tempfile.TemporaryFile() as spool:
            try:
                result, digest = _compress_raw(body, spool, size)
            finally:
                body.close()
            if result.outcome == "would_compress" and result.stored > S3_SINGLE_PUT_MAX_BYTES:
                # Create-only publication is a single conditional PUT.
                return Recompression("too_large", result.original, result.stored)
            if result.outcome != "would_compress" or not publish:
                return result
            spool.seek(0)
            content_type = str(before.get("ContentType") or "application/octet-stream")
            # Create, never replace: an existing encoded form can be a writer's
            # newer bytes. Both forms now hold the same bytes.
            try:
                created = self._client.put_object(
                    Bucket=self._bucket,
                    Key=encoded,
                    Body=spool,
                    IfNoneMatch="*",
                    **self._object_args(content_type, codec.ZSTD),
                )["ETag"]
            except ClientError as exc:
                if not self._is_replaced(exc):
                    raise
        try:
            stored = (
                self._client.get_object(Bucket=self._bucket, Key=encoded, IfMatch=created)
                if created
                else self._client.get_object(Bucket=self._bucket, Key=encoded)
            )
        except ClientError as exc:
            if self._is_missing(exc) or self._is_replaced(exc):
                return Recompression("changed", size)
            raise
        token = self._token(stored)
        if not _decodes_to(stored["Body"], (size, digest), key=raw):
            if created is None:
                return Recompression("conflict", size)
            self.withdraw_encoded(namespace, object_id, filename, token)
            raise codec.ArtifactDecodeError(f"Encoded copy does not match the original: {raw}")
        current = self._head(raw)
        if current is None:
            return Recompression("raw_gone", result.original, result.stored, token)
        if (current["ETag"], current["LastModified"]) != (before["ETag"], before["LastModified"]):
            self.withdraw_encoded(namespace, object_id, filename, token)
            return Recompression("changed", size)
        self._client.delete_object(Bucket=self._bucket, Key=raw)
        return Recompression("compressed", result.original, result.stored, token)

    def withdraw_encoded(self, namespace: str, object_id: str, filename: str, token: str) -> None:
        _raw, encoded = self._forms(namespace, object_id, filename, None)
        if encoded is None:
            return
        current = self._head(encoded)
        if current is not None and self._token(current) == token:
            self._client.delete_object(Bucket=self._bucket, Key=encoded)


def _b64_sha256(hex_digest: str) -> str:
    import base64

    return base64.b64encode(bytes.fromhex(hex_digest)).decode()


class ArtifactStore:
    """High-level artifact store with backend selection and size limits.

    All public methods are synchronous (backends use blocking I/O).
    Callers in async contexts MUST use the ``async_*`` methods which
    wrap operations in ``asyncio.to_thread()``.
    """

    def __init__(self, config: ArtifactStoreConfig) -> None:
        self._config = config
        if config.compression not in codec.COMPRESSION_MODES:
            raise ValueError(f"Unsupported artifact compression: {config.compression}")
        if config.backend == "s3":
            self._backend: ArtifactBackend = S3ArtifactBackend(config)
        elif config.backend == "filesystem":
            self._backend = FilesystemArtifactBackend(Path(config.path))
        else:
            raise ValueError(f"Unsupported artifact backend: {config.backend}")

    @property
    def base_url(self) -> str:
        """Public controller origin used for scoped media transfer callbacks."""
        return self._config.base_url

    @property
    def signed_url_ttl_seconds(self) -> int:
        """Default lifetime used when generating artifact URLs."""
        return self._config.signed_url_ttl_seconds

    def sign_sql_session(self, body: bytes) -> str:
        """Authenticate a controller-issued working-copy binding, not access to bytes."""
        if not self._config.signing_secret:
            raise ValueError("SQL sessions require the artifact signing secret")
        return hmac.new(
            self._config.signing_secret.encode(), b"cognis-data-sql\0" + body, hashlib.sha256
        ).hexdigest()

    @staticmethod
    def generate_id(prefix: str = "img") -> str:
        """Generate a unique artifact ID."""
        return f"{prefix}_{uuid.uuid4().hex}"

    def _eligible(
        self, namespace: str, object_id: str, filename: str, content_type: str, size: int
    ) -> bool:
        """Whether a write should try compression; records skipped outcomes."""
        if self._config.compression != codec.ZSTD:
            return False
        if codec.is_compressed_type(content_type):
            codec.record_write(namespace, codec.ALREADY_COMPRESSED)
            return False
        if size < codec.MIN_COMPRESS_BYTES:
            codec.record_write(namespace, "too_small")
            return False
        if not codec.has_encoded_form(namespace, object_id, filename):
            codec.record_write(namespace, "name_too_long")
            return False
        return True

    def save(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: bytes,
        content_type: str,
        owner_email: str | None = None,
    ) -> int:
        """Save an already materialized artifact (sync), without a size ceiling.

        Returns the bytes the file occupies in storage (its compressed size when
        stored compressed), excluding the object's metadata sidecar.
        """
        stored, encoding = content, None
        if self._eligible(
            namespace, object_id, filename, content_type, len(content)
        ) and not codec.skip_signature(namespace, content[: codec.SIGNATURE_BYTES]):
            encoded = codec.compress_bytes(content)
            if codec.is_worth_storing(len(content), len(encoded)):
                stored, encoding = encoded, codec.ZSTD
                codec.record_write(namespace, codec.ZSTD, len(content), len(encoded))
            else:
                codec.record_write(namespace, "low_ratio")
        self._backend.save(
            namespace,
            object_id,
            filename,
            stored,
            content_type,
            owner_email,
            size=len(content),
            encoding=encoding,
        )
        return len(stored)

    def _save_file(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        source: BinaryIO,
        size: int,
        content_type: str,
        owner_email: str | None,
    ) -> None:
        """Publish a seekable local file, compressing it through a second spool if eligible."""
        eligible = self._eligible(namespace, object_id, filename, content_type, size)
        if eligible:
            source.seek(0)
            eligible = not codec.skip_signature(namespace, source.read(codec.SIGNATURE_BYTES))
            source.seek(0)
        if not eligible:
            self._backend.save_file(
                namespace, object_id, filename, source, size, content_type, owner_email
            )
            return
        with tempfile.TemporaryFile() as encoded:
            stored = codec.compress_file(source, encoded, size)
            if codec.is_worth_storing(size, stored):
                codec.record_write(namespace, codec.ZSTD, size, stored)
                encoded.seek(0)
                self._backend.save_file(
                    namespace,
                    object_id,
                    filename,
                    encoded,
                    size,
                    content_type,
                    owner_email,
                    encoding=codec.ZSTD,
                )
                return
        codec.record_write(namespace, "low_ratio")
        source.seek(0)
        self._backend.save_file(
            namespace, object_id, filename, source, size, content_type, owner_email
        )

    def load(self, namespace: str, object_id: str, filename: str) -> tuple[bytes, str]:
        """Load artifact content and content_type (sync)."""
        return self._backend.load(namespace, object_id, filename)

    def load_metadata(
        self, namespace: str, object_id: str, filename: str
    ) -> ArtifactMetadata | None:
        """Load artifact metadata without content (sync)."""
        return self._backend.load_metadata(namespace, object_id, filename)

    def delete(self, namespace: str, object_id: str, filename: str) -> None:
        """Delete a single artifact file (sync)."""
        self._backend.delete(namespace, object_id, filename)

    def delete_object(self, namespace: str, object_id: str) -> None:
        """Delete all files for an object (sync)."""
        self._backend.delete_object(namespace, object_id)

    def iter_objects(self) -> Iterator[StoredObject]:
        """Yield every stored object (sync; lists the whole store, run it off the loop)."""
        return self._backend.iter_objects()

    def is_stored(self, namespace: str, object_id: str, filename: str) -> bool:
        """Whether a stored form exists; storage errors other than absence raise (sync)."""
        return self._backend.is_stored(namespace, object_id, filename)

    def exists(self, namespace: str, object_id: str, filename: str) -> bool:
        """Check if an artifact exists (sync)."""
        return self._backend.exists(namespace, object_id, filename)

    def _filesystem_signature(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        exp: int,
        *,
        mode: str = "download",
    ) -> str:
        if mode == "download":
            payload = f"{namespace}:{object_id}:{filename}:{exp}".encode()
        else:
            payload = f"{namespace}:{object_id}:{filename}:{exp}:{mode}".encode()
        secret = self._config.signing_secret.encode("utf-8")
        return hmac.new(secret, payload, hashlib.sha256).hexdigest()

    def get_signed_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int | None = None,
    ) -> str:
        """Generate a signed URL for an artifact.

        S3 backends use native presigned URLs. Filesystem backends return an
        application URL signed with HMAC.
        """
        ttl = ttl_seconds or self._config.signed_url_ttl_seconds
        backend_url = self._backend.get_signed_url(
            namespace,
            object_id,
            filename,
            ttl_seconds=ttl,
        )
        if backend_url is not None:
            return backend_url
        if not self._config.base_url or not self._config.signing_secret:
            raise ValueError("Artifact signing requires base_url and signing_secret")
        exp = int(time.time()) + ttl
        sig = self._filesystem_signature(namespace, object_id, filename, exp)
        path = f"/api/v1/artifacts/content/{quote(namespace)}/{quote(object_id)}/{quote(filename)}"
        return f"{self._config.base_url}{path}?exp={exp}&sig={sig}"

    def get_public_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int | None = None,
        mode: str = "download",
        expires_at: datetime | None = None,
    ) -> str:
        """Generate a Cognis-served signed URL for an artifact.

        Unlike ``get_signed_url()``, this always uses the controller-facing
        Cognis URL instead of backend-native presigned URLs. Use this for any
        user-facing or channel-facing artifact delivery where internal backend
        hostnames may not be reachable.
        """
        if mode not in {"download", "view"}:
            raise ValueError(f"Unsupported artifact URL mode: {mode}")
        if not self._config.base_url or not self._config.signing_secret:
            raise ValueError("Artifact public URLs require base_url and signing_secret")
        ttl = ttl_seconds or self._config.signed_url_ttl_seconds
        now = int(time.time())
        if expires_at is not None:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            remaining_seconds = int(expires_at.timestamp()) - now
            if remaining_seconds < 1:
                raise ValueError("Artifact has expired")
            ttl = min(ttl, remaining_seconds)
        exp = now + ttl
        sig = self._filesystem_signature(namespace, object_id, filename, exp, mode=mode)
        route = "content" if mode == "download" else "view"
        path = f"/api/v1/artifacts/{route}/{quote(namespace)}/{quote(object_id)}/{quote(filename)}"
        return f"{self._config.base_url}{path}?exp={exp}&sig={sig}"

    def _document_link_signature(self, artifact_id: str, exp: int, mode: str) -> str:
        # A domain-separated key keeps document links from ever verifying as exact-object URLs.
        key = hmac.new(
            self._config.signing_secret.encode("utf-8"),
            b"cognis-artifact-document-link-v1",
            hashlib.sha256,
        ).digest()
        return hmac.new(key, f"{artifact_id}\n{exp}\n{mode}".encode(), hashlib.sha256).hexdigest()

    def get_document_link_url(
        self, artifact_id: str, *, ttl_seconds: int, mode: str = "download"
    ) -> str:
        """Sign a public link that always serves the newest revision of the artifact's document.

        Unlike ``get_public_url()``, which addresses one stored revision, the route resolves the
        revision chain at request time; internal revision-exact URLs are unaffected.
        """
        if mode not in {"download", "view"}:
            raise ValueError(f"Unsupported artifact URL mode: {mode}")
        if not self._config.base_url or not self._config.signing_secret:
            raise ValueError("Artifact public URLs require base_url and signing_secret")
        exp = int(time.time()) + ttl_seconds
        sig = self._document_link_signature(artifact_id, exp, mode)
        token = base64.urlsafe_b64encode(f"{artifact_id}.{exp}.{mode}.{sig}".encode())
        return f"{self._config.base_url}/s/{token.rstrip(b'=').decode('ascii')}"

    def verified_document_link(self, token: str) -> tuple[str, str] | None:
        """Verify a /s/ document link token; return its artifact ID and signed route."""
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
            artifact_id, exp, mode, sig = raw.split(".")
        except ValueError:
            return None
        if (
            # Artifact records include deliverable mirrors (dlv_), so any content ID shape.
            re.fullmatch(r"[a-z]{2,12}_[A-Za-z0-9_]+", artifact_id) is None
            or not exp.isdigit()
            or not self.verify_document_link(artifact_id, exp=int(exp), sig=sig, mode=mode)
        ):
            return None
        return artifact_id, f"/api/v1/artifacts/latest/{artifact_id}/{mode}?exp={exp}&sig={sig}"

    def verify_document_link(self, artifact_id: str, *, exp: int, sig: str, mode: str) -> bool:
        """Check a document link signature and expiry."""
        if exp < int(time.time()) or not self._config.signing_secret:
            return False
        return hmac.compare_digest(self._document_link_signature(artifact_id, exp, mode), sig)

    def verify_signed_request(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        exp: int,
        sig: str,
        mode: str = "download",
        allow_expired: bool = False,
    ) -> bool:
        if not allow_expired and exp < int(time.time()):
            return False
        if not self._config.signing_secret:
            return False
        expected = self._filesystem_signature(namespace, object_id, filename, exp, mode=mode)
        return hmac.compare_digest(expected, sig)

    # ------------------------------------------------------------------
    # Async wrappers — use these from async route handlers and tools
    # ------------------------------------------------------------------

    async def async_save(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: bytes,
        content_type: str,
        owner_email: str | None = None,
    ) -> int:
        """Save an artifact (async, thread-safe); returns its stored bytes, see ``save``."""
        import asyncio

        return await asyncio.to_thread(
            self.save, namespace, object_id, filename, content, content_type, owner_email
        )

    async def async_load(self, namespace: str, object_id: str, filename: str) -> tuple[bytes, str]:
        """Load artifact content and content_type (async)."""
        import asyncio

        return await asyncio.to_thread(self.load, namespace, object_id, filename)

    async def async_abort_superseded_uploads(
        self, namespace: str, object_id: str, keep: str | None
    ) -> None:
        """Abort every incomplete upload of an object but the live one (none if ``keep`` is None)."""
        await storage_io(self._backend.abort_uploads, namespace, object_id, keep)

    async def async_discard_staged_object(self, namespace: str, object_id: str) -> None:
        """Reclaim abandoned streams and bytes after durable deletion fencing."""
        await storage_io(self._backend.abort_uploads, namespace, object_id)
        await storage_io(self._backend.delete_object, namespace, object_id)

    async def async_save_stream(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: AsyncIterator[bytes],
        content_type: str,
        owner_email: str,
        *,
        max_bytes: int,
    ) -> tuple[int, str]:
        """Bounded-memory staging and backend publication of a media stream."""
        total = 0
        digest = hashlib.sha256()
        source = await asyncio.to_thread(tempfile.TemporaryFile)
        try:
            async for chunk in content:
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Artifact exceeds its authorized transfer limit")
                digest.update(chunk)
                await asyncio.to_thread(source.write, chunk)
            if not total:
                raise ValueError("Empty artifact stream")
            await asyncio.to_thread(source.seek, 0)
            await asyncio.to_thread(
                self._save_file,
                namespace,
                object_id,
                filename,
                source,
                total,
                content_type,
                owner_email,
            )
            return total, digest.hexdigest()
        finally:
            await asyncio.to_thread(source.close)

    async def async_receive_stream(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        content: AsyncIterator[bytes],
        content_type: str,
        owner_email: str,
        *,
        expected_size: int,
        check_current: Callable[[], Awaitable[None]] | None = None,
        validate_json: bool = False,
    ) -> tuple[int, str]:
        """Store exact raw bytes without a file-size ceiling or whole-file buffers."""
        writer: StreamWriter
        if self._eligible(namespace, object_id, filename, content_type, expected_size):

            def open_writer(encoding: str | None) -> StreamWriter:
                return self._backend.stream_writer(
                    namespace, object_id, filename, expected_size, content_type, encoding
                )

            writer = EncodingStreamWriter(
                open_writer, namespace=namespace, expected_size=expected_size
            )
        else:
            writer = await storage_io(
                self._backend.stream_writer,
                namespace,
                object_id,
                filename,
                expected_size,
                content_type,
            )
        return await write_stream(
            writer,
            content,
            expected_size=expected_size,
            content_type=content_type,
            owner_email=owner_email,
            check_current=check_current,
            validator=JSONStreamValidator()
            if validate_json and is_json_mime_type(content_type)
            else None,
        )

    async def async_raw_size(self, namespace: str, object_id: str, filename: str) -> int | None:
        """Stored size of the raw (unencoded) form, or None when it does not exist."""
        return await storage_io(self._backend.object_size, namespace, object_id, filename)

    async def async_recompress(
        self, namespace: str, object_id: str, filename: str, *, publish: bool
    ) -> Recompression:
        """Convert one existing raw object to its encoded form; see ``ArtifactBackend``."""
        if self._config.compression != codec.ZSTD:
            raise ValueError("Recompression requires artifact compression set to zstd")
        return await storage_io(
            self._backend.recompress, namespace, object_id, filename, publish=publish
        )

    async def async_withdraw_encoded(
        self, namespace: str, object_id: str, filename: str, token: str
    ) -> None:
        """Delete a backfilled encoded copy if it is still the one ``token`` names."""
        await storage_io(self._backend.withdraw_encoded, namespace, object_id, filename, token)

    async def async_read_range(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        start: int,
        end: int,
    ) -> AsyncIterator[bytes]:
        """Stream an inclusive byte range without loading the whole object."""
        source: RangeReader | None = None

        def open_source() -> None:
            nonlocal source
            source = self._backend.open_range(namespace, object_id, filename, start, end)

        remaining = end - start + 1
        try:
            await storage_io(open_source)
            assert source is not None
            while remaining > 0:
                chunk = await storage_io(source.read, min(1024 * 1024, remaining))
                if not chunk:
                    raise OSError("Artifact truncated during streaming")
                remaining -= len(chunk)
                yield chunk
        finally:
            if source is not None:
                await storage_io(source.close)

    async def async_create_part_upload(
        self, namespace: str, object_id: str, filename: str, content_type: str
    ) -> str:
        """Start a resumable upload; callers reserve its generation in the DB first."""
        return await storage_io(
            self._backend.create_part_upload, namespace, object_id, filename, content_type
        )

    async def async_put_part(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        part_number: int,
        source: BinaryIO,
        size: int,
        sha256: str,
    ) -> str:
        """Store a hash-verified part from a seekable local file; returns its ETag."""
        return await storage_io(
            self._backend.put_part,
            namespace,
            object_id,
            filename,
            upload_id,
            part_number,
            source,
            size,
            sha256,
        )

    async def async_complete_part_upload(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        upload_id: str,
        parts: list[UploadedPart],
        content_type: str,
        owner_email: str | None,
        size: int,
    ) -> None:
        """Publish the parts; a lost acknowledgment is resolved by async_object_digest."""
        await storage_io(
            self._backend.complete_part_upload,
            namespace,
            object_id,
            filename,
            upload_id,
            parts,
            content_type,
            owner_email,
            size,
        )

    async def async_object_digest(
        self, namespace: str, object_id: str, filename: str
    ) -> tuple[int, str] | None:
        """Size and SHA-256 of the stored object in one streamed pass, or None if absent."""
        size = await storage_io(self._backend.object_size, namespace, object_id, filename)
        if size is None:
            return None
        digest = hashlib.sha256()
        if size:
            async for block in self.async_read_range(namespace, object_id, filename, 0, size - 1):
                digest.update(block)
        return size, digest.hexdigest()

    async def async_load_metadata(
        self, namespace: str, object_id: str, filename: str
    ) -> ArtifactMetadata | None:
        """Load artifact metadata without content (async)."""
        import asyncio

        return await asyncio.to_thread(self.load_metadata, namespace, object_id, filename)

    async def async_delete(self, namespace: str, object_id: str, filename: str) -> None:
        """Delete a single artifact file (async)."""
        import asyncio

        await asyncio.to_thread(self.delete, namespace, object_id, filename)

    async def async_delete_object(self, namespace: str, object_id: str) -> None:
        """Delete all files for an object (async)."""
        import asyncio

        await asyncio.to_thread(self.delete_object, namespace, object_id)

    async def async_exists(self, namespace: str, object_id: str, filename: str) -> bool:
        """Check if an artifact exists (async)."""
        import asyncio

        return await asyncio.to_thread(self.exists, namespace, object_id, filename)

    async def async_get_signed_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int | None = None,
    ) -> str:
        import asyncio

        return await asyncio.to_thread(
            self.get_signed_url, namespace, object_id, filename, ttl_seconds=ttl_seconds
        )

    async def async_get_public_url(
        self,
        namespace: str,
        object_id: str,
        filename: str,
        *,
        ttl_seconds: int | None = None,
        mode: str = "download",
        expires_at: datetime | None = None,
    ) -> str:
        import asyncio

        return await asyncio.to_thread(
            self.get_public_url,
            namespace,
            object_id,
            filename,
            ttl_seconds=ttl_seconds,
            mode=mode,
            expires_at=expires_at,
        )
