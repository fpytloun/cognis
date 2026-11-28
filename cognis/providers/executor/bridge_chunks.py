"""Chunked canonical-JSON transfers over the controller executor bridge.

One bridge frame carries at most 1 MiB. A larger object travels as a start
frame, base64 chunks of its canonical JSON bytes in strict order, and an end
frame. The receiver accepts it only when the lengths, the order, the SHA-256
digest and the canonical encoding all match, and it bounds how many transfers
it holds at once.
"""

from __future__ import annotations

import base64
import hashlib
import math
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any

from cognis import json_codec as json

BRIDGE_CHUNKED_MAX_BYTES = 32 * 1024 * 1024
BRIDGE_CHUNK_BYTES = 180 * 1024
# One base64 chunk of BRIDGE_CHUNK_BYTES and its envelope stay below this.
BRIDGE_CHUNK_FRAME_BYTES = 256 * 1024
BRIDGE_MAX_CHUNKS = math.ceil(BRIDGE_CHUNKED_MAX_BYTES / BRIDGE_CHUNK_BYTES)
BRIDGE_ASSEMBLY_TIMEOUT_SECONDS = 30.0
BRIDGE_MAX_ACTIVE_ASSEMBLIES = 32
BRIDGE_ASSEMBLY_AGGREGATE_MAX_BYTES = 64 * 1024 * 1024

_ENCODING = "base64"
_SERIALIZATION = "canonical-json-v1"


class BridgeChunkError(ValueError):
    """A chunked transfer broke the protocol; the receiver discards it."""


def capitalized_label(label: str) -> str:
    """Return a transfer label as the start of an error message."""

    return label[:1].upper() + label[1:]


def canonical_json_bytes(value: dict[str, Any]) -> bytes:
    """Return the canonical encoding that a chunked transfer carries."""

    return json.encode(value, sort_keys=True)


def chunk_frames(
    prefix: str,
    call_id: str,
    data: bytes,
    *,
    label: str,
    chunk_bytes: int,
    max_chunks: int,
    frame_ceiling: int,
    start_fields: dict[str, Any] | None = None,
    frame_fields: dict[str, Any] | None = None,
) -> Generator[dict[str, Any]]:
    """Yield the ``<prefix>_start``, ``_chunk`` and ``_end`` frames carrying ``data``.

    ``frame_fields`` go into every frame so that a receiver can route each one;
    ``start_fields`` go into the start frame only. Neither may use the chunk
    fields (``sequence``, ``chunk_count`` and so on).
    """

    digest = hashlib.sha256(data).hexdigest()
    chunk_count = math.ceil(len(data) / chunk_bytes)
    if chunk_count > max_chunks:
        raise BridgeChunkError(f"{capitalized_label(label)} chunk count exceeds maximum")
    routing = frame_fields or {}
    yield {
        **(start_fields or {}),
        **routing,
        "type": f"{prefix}_start",
        "call_id": call_id,
        "sequence": 0,
        "chunk_count": chunk_count,
        "byte_length": len(data),
        "sha256": digest,
        "encoding": _ENCODING,
        "serialization": _SERIALIZATION,
    }
    for sequence in range(chunk_count):
        frame = {
            **routing,
            "type": f"{prefix}_chunk",
            "call_id": call_id,
            "sequence": sequence,
            "payload": base64.b64encode(
                data[sequence * chunk_bytes : (sequence + 1) * chunk_bytes]
            ).decode("ascii"),
        }
        if len(json.dumps(frame, separators=(",", ":")).encode("utf-8")) >= frame_ceiling:
            raise BridgeChunkError(f"{capitalized_label(label)} chunk frame exceeds safety ceiling")
        yield frame
    yield {
        **routing,
        "type": f"{prefix}_end",
        "call_id": call_id,
        "chunk_count": chunk_count,
        "byte_length": len(data),
        "sha256": digest,
    }


@dataclass(slots=True)
class ChunkAssembly:
    """Receiver state of one chunked transfer, accepted strictly in order."""

    label: str
    chunk_bytes: int
    chunk_count: int
    byte_length: int
    sha256: str
    chunks: list[bytes] = field(default_factory=list)
    received_bytes: int = 0

    @classmethod
    def start(
        cls,
        frame: dict[str, Any],
        *,
        label: str,
        chunk_bytes: int,
        max_bytes: int,
        max_chunks: int,
    ) -> ChunkAssembly:
        """Validate a start frame before any memory is reserved for the transfer."""

        chunk_count = frame.get("chunk_count")
        byte_length = frame.get("byte_length")
        digest = frame.get("sha256")
        if (
            not isinstance(chunk_count, int)
            or isinstance(chunk_count, bool)
            or chunk_count < 1
            or chunk_count > max_chunks
            or not isinstance(byte_length, int)
            or isinstance(byte_length, bool)
            or byte_length < 2
            or byte_length > max_bytes
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or frame.get("sequence") != 0
            or frame.get("encoding") != _ENCODING
            or frame.get("serialization") != _SERIALIZATION
            or chunk_count != math.ceil(byte_length / chunk_bytes)
        ):
            raise BridgeChunkError(f"Malformed {label} start")
        return cls(label, chunk_bytes, chunk_count, byte_length, digest)

    def add(self, frame: dict[str, Any]) -> None:
        """Accept the next chunk; anything out of order or oversized is rejected."""

        sequence = frame.get("sequence")
        payload = frame.get("payload")
        if (
            not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or sequence != len(self.chunks)
            or sequence >= self.chunk_count
            or not isinstance(payload, str)
            or len(payload) > 4 * math.ceil(self.chunk_bytes / 3)
        ):
            raise BridgeChunkError(f"Malformed or out-of-order {self.label} chunk")
        try:
            decoded = base64.b64decode(payload, validate=True)
        except Exception as exc:
            raise BridgeChunkError(f"Invalid base64 in {self.label} chunk") from exc
        expected_length = (
            self.chunk_bytes
            if sequence < self.chunk_count - 1
            else self.byte_length - self.chunk_bytes * (self.chunk_count - 1)
        )
        if len(decoded) != expected_length or self.received_bytes + len(decoded) > self.byte_length:
            raise BridgeChunkError(f"{capitalized_label(self.label)} chunk length exceeds metadata")
        self.chunks.append(decoded)
        self.received_bytes += len(decoded)

    def finish(self, frame: dict[str, Any]) -> bytes:
        """Check the end frame against the start frame and return the transfer bytes."""

        if (
            frame.get("chunk_count") != self.chunk_count
            or frame.get("byte_length") != self.byte_length
            or frame.get("sha256") != self.sha256
            or len(self.chunks) != self.chunk_count
            or self.received_bytes != self.byte_length
        ):
            raise BridgeChunkError(f"Incomplete or inconsistent {self.label}")
        data = b"".join(self.chunks)
        self.chunks.clear()
        return data


def decode_canonical_object(data: bytes, sha256: str, *, label: str) -> dict[str, Any]:
    """Return the JSON object ``data`` carries after verifying digest and encoding."""

    if hashlib.sha256(data).hexdigest() != sha256:
        raise BridgeChunkError(f"{capitalized_label(label)} digest mismatch")
    try:
        value = json.loads(data)
    except Exception as exc:
        raise BridgeChunkError(f"Invalid canonical JSON {label}") from exc
    if not isinstance(value, dict):
        raise BridgeChunkError(f"{capitalized_label(label)} must be an object")
    try:
        canonical = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise BridgeChunkError(f"Invalid canonical JSON {label}: {exc}") from exc
    if canonical != data:
        raise BridgeChunkError(f"Non-canonical JSON {label}")
    return value
