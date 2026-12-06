"""Transparent storage encoding for artifact bytes.

A compressed object is stored beside its logical name under ``{filename}~zst``.
The suffix cannot collide with a logical filename because ``~`` is rejected by
artifact path validation, and it survives any plain copy of the bucket, so the
stored form stays self-describing in backups. Readers always decode, whatever
the write configuration is.
"""

from __future__ import annotations

import hashlib
from typing import Any, BinaryIO

import zstandard
from prometheus_client import Counter

from cognis.logging import get_logger

logger = get_logger(__name__)

ZSTD = "zstd"
# Write outcome for content whose format is compressed already.
ALREADY_COMPRESSED = "already_compressed"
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

# Media families whose formats carry their own compression.
_COMPRESSED_FAMILIES = ("image/", "audio/", "video/", "font/")
# Members of those families that store samples or markup uncompressed.
_UNCOMPRESSED_MEDIA_TYPES = frozenset(
    {
        "image/bmp",
        "image/x-bmp",
        "image/x-ms-bmp",
        "image/tiff",
        "image/svg+xml",
        "image/x-portable-anymap",
        "image/x-portable-bitmap",
        "image/x-portable-graymap",
        "image/x-portable-pixmap",
        "image/vnd.microsoft.icon",
        "image/x-icon",
        "audio/wav",
        "audio/wave",
        "audio/x-wav",
        "audio/vnd.wave",
        "audio/aiff",
        "audio/x-aiff",
        "audio/l8",
        "audio/l16",
        "audio/l20",
        "audio/l24",
        "audio/basic",
        "video/x-msvideo",
        "video/avi",
        "audio/pcm",
        "font/ttf",
        "font/otf",
        "font/collection",
    }
)
# Archives, compressed streams and zip containers (office documents, packages).
_COMPRESSED_APPLICATION_TYPES = frozenset(
    {
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/x-bzip2",
        "application/x-xz",
        "application/x-lzma",
        "application/x-lz4",
        "application/x-lzip",
        "application/x-compress",
        "application/zstd",
        "application/x-zstd",
        "application/x-brotli",
        "application/x-7z-compressed",
        "application/vnd.rar",
        "application/x-rar-compressed",
        "application/x-apple-diskimage",
        "application/java-archive",
        "application/vnd.android.package-archive",
        "application/x-xpinstall",
        "application/vnd.google-earth.kmz",
        "application/vnd.apple.pkpass",
        "application/vnd.apple.keynote",
        "application/vnd.apple.pages",
        "application/vnd.apple.numbers",
        "application/font-woff",
        "application/x-font-woff",
    }
)
# OOXML and ODF documents are zip containers.
_COMPRESSED_APPLICATION_PREFIXES = (
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.oasis.opendocument.",
    "application/vnd.ms-excel.sheet.",
    "application/vnd.ms-word.document.",
    "application/vnd.ms-powerpoint.presentation.",
)
# Leading bytes of compressed formats, for content stored under a generic type.
_COMPRESSED_SIGNATURES = (
    b"PK\x03\x04",  # zip and zip containers
    b"PK\x05\x06",  # empty zip
    b"\x1f\x8b",  # gzip
    b"BZh",  # bzip2
    b"\xfd7zXZ\x00",  # xz
    b"\x28\xb5\x2f\xfd",  # zstd
    b"\x04\x22\x4d\x18",  # lz4
    b"7z\xbc\xaf\x27\x1c",  # 7z
    b"Rar!\x1a\x07",  # rar
    b"\x89PNG\r\n\x1a\n",  # png
    b"\xff\xd8\xff",  # jpeg
    b"GIF8",  # gif
    b"OggS",  # ogg
    b"fLaC",  # flac
    b"\x1a\x45\xdf\xa3",  # matroska, webm
    b"wOFF",  # woff
    b"wOF2",  # woff2
)
# Bytes a sniff needs to see.
SIGNATURE_BYTES = 16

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


def is_compressed_type(content_type: str) -> bool:
    """Whether a MIME type names a format that is already compressed."""
    base = content_type.split(";", 1)[0].strip().lower()
    if base.startswith(_COMPRESSED_FAMILIES):
        return base not in _UNCOMPRESSED_MEDIA_TYPES
    if base in _COMPRESSED_APPLICATION_TYPES:
        return True
    if base.startswith(_COMPRESSED_APPLICATION_PREFIXES):
        return True
    return base.endswith(("+zip", "+gzip", "+zstd"))


def has_compressed_signature(head: bytes) -> bool:
    """Whether leading content bytes identify a compressed format."""
    if head.startswith(_COMPRESSED_SIGNATURES):
        return True
    if head.startswith(b"ID3") and head[3:4] in {b"\x02", b"\x03", b"\x04"}:
        return True  # mp3
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return True
    # ISO base media: mp4, mov, m4a, heic, avif.
    return head[4:8] == b"ftyp"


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


class HashingReader:
    """Readable view of ``source`` that digests and counts what passes through."""

    def __init__(self, source: Any) -> None:
        """Wrap a readable stored object; the caller keeps ownership of it."""
        self._source = source
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1, /) -> bytes:
        """Read bytes from the source."""
        block = bytes(self._source.read(size))
        self.digest.update(block)
        self.size += len(block)
        return block


def decoded_digest(source: Any, *, key: str) -> tuple[int, str]:
    """Size and SHA-256 of the logical bytes of a stored encoded object."""
    decoder = DecodingRangeReader(source, 0, key=key)
    reader = HashingReader(decoder)
    try:
        while reader.read(1024 * 1024):
            pass
    finally:
        decoder.close()
    return reader.size, reader.digest.hexdigest()


def skip_signature(namespace: str, head: bytes) -> bool:
    """Whether to store content raw because its leading bytes are a compressed format."""
    if has_compressed_signature(head):
        record_write(namespace, ALREADY_COMPRESSED)
        return True
    return False


def record_write(namespace: str, outcome: str, original: int = 0, stored: int = 0) -> None:
    """Record one write decision made while compression is enabled."""
    COMPRESSION_WRITES.labels(namespace=namespace, outcome=outcome).inc()
    if outcome == ZSTD:
        COMPRESSION_BYTES.labels(namespace=namespace, kind="original").inc(original)
        COMPRESSION_BYTES.labels(namespace=namespace, kind="stored").inc(stored)
