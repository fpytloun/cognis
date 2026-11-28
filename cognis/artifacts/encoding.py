"""Transparent storage encoding for artifact bytes.

A compressed object is stored beside its logical name under ``{filename}~zst``.
The suffix cannot collide with a logical filename because ``~`` is rejected by
artifact path validation, and it survives any plain copy of the bucket, so the
stored form stays self-describing in backups. Readers always decode, whatever
the write configuration is.
"""

from __future__ import annotations

from typing import Any, BinaryIO

import zstandard
from prometheus_client import Counter

from cognis.logging import get_logger

logger = get_logger(__name__)

ZSTD = "zstd"
COMPRESSION_MODES = frozenset({"none", ZSTD})
ENCODED_SUFFIX = "~zst"
ZSTD_LEVEL = 3
# Smaller objects occupy one filesystem block either way.
MIN_COMPRESS_BYTES = 4 * 1024
# Keep the encoded form only when it saves at least a fifth of the bytes.
MAX_STORED_RATIO = 0.8
# Streamed writes choose their form from this much of the input.
STREAM_SAMPLE_BYTES = 64 * 1024
# Common filesystem limit for one path component (NAME_MAX).
MAX_NAME_BYTES = 255
# S3 object key limit.
MAX_KEY_BYTES = 1024

_COMPRESSIBLE_APPLICATION_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/ecmascript",
        "application/x-ndjson",
        "application/ndjson",
        "application/jsonl",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/sql",
        "application/graphql",
        "application/x-sh",
        "application/x-python",
        "application/x-tex",
    }
)

COMPRESSION_WRITES = Counter(
    "cognis_artifact_compression_writes_total",
    "Artifact writes by storage-encoding outcome while compression is enabled.",
    ["namespace", "outcome"],
)
COMPRESSION_BYTES = Counter(
    "cognis_artifact_compression_bytes_total",
    "Original and stored bytes of artifact writes stored compressed.",
    ["namespace", "kind"],
)


class ArtifactDecodeError(OSError):
    """A stored encoded object could not be decoded."""


def encoded_filename(filename: str) -> str:
    """Storage filename of the compressed form of ``filename``."""
    return f"{filename}{ENCODED_SUFFIX}"


def has_encoded_form(namespace: str, object_id: str, filename: str) -> bool:
    """Whether a logical file can have an encoded sibling on every backend.

    The sibling must fit a filesystem name component and an S3 key. Files
    without room for the suffix are only ever stored raw.
    """
    name = encoded_filename(filename.rsplit("/", 1)[-1])
    key = encoded_filename(f"{namespace}/{object_id}/{filename}")
    return len(name.encode()) <= MAX_NAME_BYTES and len(key.encode()) <= MAX_KEY_BYTES


def is_compressible_type(content_type: str) -> bool:
    """Whether a MIME type is text-like and normally compresses well."""
    base = content_type.split(";", 1)[0].strip().lower()
    if base.startswith("text/"):
        return True
    if base in _COMPRESSIBLE_APPLICATION_TYPES:
        return True
    return base.endswith(("+json", "+xml"))


def is_worth_storing(original_size: int, stored_size: int) -> bool:
    """Whether the encoded form saves meaningful space."""
    return stored_size <= original_size * MAX_STORED_RATIO


def compress_bytes(content: bytes) -> bytes:
    """Compress a complete payload into one zstd frame that records its size."""
    return zstandard.ZstdCompressor(level=ZSTD_LEVEL).compress(content)


def compress_file(source: BinaryIO, destination: BinaryIO, size: int) -> int:
    """Stream-compress ``source`` into ``destination``; return the stored size."""
    _read, written = zstandard.ZstdCompressor(level=ZSTD_LEVEL).copy_stream(
        source, destination, size=size
    )
    return int(written)


def stream_compressor(size: int) -> zstandard.ZstdCompressionObj:
    """Incremental compressor for a stream of known total size."""
    return zstandard.ZstdCompressor(level=ZSTD_LEVEL).compressobj(size=size)


def decompress_bytes(content: bytes, *, key: str) -> bytes:
    """Decode a complete stored object."""
    try:
        with zstandard.ZstdDecompressor().stream_reader(content, read_across_frames=True) as reader:
            return reader.read()
    except zstandard.ZstdError as exc:
        logger.error(
            "artifact decode failed",
            extra={"extra_data": {"key": key, "encoding": ZSTD}},
        )
        raise ArtifactDecodeError(f"Stored artifact cannot be decoded: {key}") from exc


class DecodingRangeReader:
    """Decoded bytes of an encoded object, starting at a logical offset."""

    def __init__(self, source: Any, start: int, *, key: str) -> None:
        """Wrap a readable stored object (local file or S3 body); the reader owns it."""
        self._key = key
        try:
            self._reader: Any = zstandard.ZstdDecompressor().stream_reader(
                source, read_across_frames=True, closefd=True
            )
        except BaseException:
            source.close()
            raise
        try:
            remaining = start
            while remaining > 0:
                skipped = self.read(min(1024 * 1024, remaining))
                if not skipped:
                    break
                remaining -= len(skipped)
        except BaseException:
            self.close()
            raise

    def read(self, size: int = -1, /) -> bytes:
        """Read decoded bytes."""
        try:
            return bytes(self._reader.read(size))
        except zstandard.ZstdError as exc:
            logger.error(
                "artifact decode failed",
                extra={"extra_data": {"key": self._key, "encoding": ZSTD}},
            )
            raise ArtifactDecodeError(f"Stored artifact cannot be decoded: {self._key}") from exc

    def close(self) -> None:
        """Close the decoder and its source."""
        self._reader.close()


def record_write(namespace: str, outcome: str, original: int = 0, stored: int = 0) -> None:
    """Record one write decision made while compression is enabled."""
    COMPRESSION_WRITES.labels(namespace=namespace, outcome=outcome).inc()
    if outcome == ZSTD:
        COMPRESSION_BYTES.labels(namespace=namespace, kind="original").inc(original)
        COMPRESSION_BYTES.labels(namespace=namespace, kind="stored").inc(stored)
