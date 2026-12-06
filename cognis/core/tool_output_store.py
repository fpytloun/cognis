"""Full tool outputs, found by call_id within the caller's conversation lineage.

The complete output of a tool call is one temporary ``toolout_*`` artifact:
its text is the artifact object and its anchor manifest is on the artifact
row, so both expire, are attached and are deleted together. The LLM explores
it through ``read_tool_output``, ``search_tool_output`` and the anchor tools.
Providers can reuse call IDs, so every reader names the conversation it reads
for and finds only outputs saved in that conversation's lineage.

Earlier releases saved the same artifact without a manifest; its anchors are
parsed from the text. They also kept a copy in the legacy tool-output store
(``{call_id}.txt`` plus ``.anchors.json``, filesystem or S3 backend), which
records no owner and is therefore never read; those files only expire through
their own TTL/size-cap maintenance. Remove
the legacy backends, their maintenance and ``COGNIS_TOOL_OUTPUT_BACKEND`` /
``_S3_*`` / ``_MAX_SIZE_MB`` once every deployment has run this release for
longer than the tool-output TTL (7 days by default).

Readers load the full text into memory for line-based operations, which is
acceptable for tool outputs (typically < 1 MB).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from cognis import json_codec as json
from cognis.artifacts.store import sanitize_artifact_filename
from cognis.core.anchored_output import markdown_heading_anchors
from cognis.logging import get_logger
from cognis.store.content_liveness import artifact_row_is_live

logger = get_logger(__name__)

TOOL_OUTPUT_NAMESPACE = "tool-outputs"
_TOOL_OUTPUT_MIME_TYPE = "text/plain; charset=utf-8"


@dataclass
class RetentionResult:
    expired_deleted: int = 0
    size_cap_deleted: int = 0
    cleanup_failed: bool = False
    size_cap_failed: bool = False


async def _maintenance_thread(operation: Any) -> RetentionResult:
    stopped = threading.Event()
    try:
        return await asyncio.to_thread(operation, stopped)
    finally:
        # asyncio cancellation does not stop a worker thread. Check this before
        # each subsequent deletion so lease loss stops issuing new requests.
        stopped.set()


class ToolOutputIntegrityError(RuntimeError):
    """Raised when a tool output cannot be saved and verified exactly."""


@dataclass(frozen=True, slots=True)
class SavedToolOutput:
    """A saved full output: its artifact and the anchors recorded for it."""

    artifact_id: str
    anchors: list[dict[str, Any]]


@dataclass(slots=True)
class ReadResult:
    """Result of reading lines from a stored tool output."""

    content: str
    total_lines: int
    offset: int
    limit: int
    has_more: bool


@dataclass(slots=True)
class SearchMatch:
    """A single search match with context."""

    line_number: int
    line: str
    context_before: list[str] = field(default_factory=list)
    context_after: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SearchResult:
    """Result of searching within a stored tool output."""

    matches: list[SearchMatch]
    total_matches: int
    truncated: bool = False


@dataclass(slots=True)
class OutputAnchor:
    """Named section within a stored tool output."""

    anchor: str
    label: str | None
    kind: str
    start_line: int | None
    end_line: int | None
    artifact_candidate: dict[str, Any] | None = None
    anchor_id: str | None = None
    format: str = "text"
    summary: str | None = None
    locator: dict[str, Any] | None = None
    recovery_op: str = "read_lines"
    priority: int = 50
    promote: bool = False
    lazy_artifact_ref: str | None = None


@dataclass(slots=True)
class AnchorReadResult:
    """Result of reading a stored anchored section."""

    anchor: OutputAnchor
    content: str


_MAX_SEARCH_MATCHES = 100
_MAX_LINE_LENGTH = 2000
_ANCHOR_LINE_RE = re.compile(r"^\[\[(?P<anchor>[^\]]+)\]\]$")


def _parse_inline_anchors(content: str) -> list[OutputAnchor]:
    """Parse inline ``[[anchor]]`` markers from stored output text."""
    lines = content.splitlines()
    found: list[tuple[str, int]] = []
    for index, line in enumerate(lines, start=1):
        match = _ANCHOR_LINE_RE.fullmatch(line.strip())
        if match:
            found.append((match.group("anchor"), index))

    anchors: list[OutputAnchor] = []
    for position, (anchor, start_line) in enumerate(found):
        next_start = found[position + 1][1] if position + 1 < len(found) else len(lines) + 1
        label = None
        for candidate in lines[start_line : next_start - 1]:
            stripped = candidate.strip()
            if stripped and not _ANCHOR_LINE_RE.fullmatch(stripped):
                label = stripped[:120]
                break
        anchors.append(
            OutputAnchor(
                anchor=anchor,
                label=label,
                kind=_anchor_kind(anchor),
                start_line=start_line,
                end_line=next_start - 1,
                artifact_candidate=None,
            )
        )
    return anchors


def _augment_with_markdown_heading_anchors(
    content: str,
    anchors: list[OutputAnchor],
) -> list[OutputAnchor]:
    """Add Markdown heading anchors to stored output anchor metadata."""

    heading_anchors = markdown_heading_anchors(
        content,
        existing_anchors=[
            {
                "anchor": item.anchor,
                "label": item.label,
                "kind": item.kind,
                "start_line": item.start_line,
                "end_line": item.end_line,
            }
            for item in anchors
        ],
    )
    if not heading_anchors:
        return anchors
    result = list(anchors)
    for item in heading_anchors:
        anchor = item.get("anchor")
        kind = item.get("kind")
        start_line = item.get("start_line")
        end_line = item.get("end_line")
        if (
            not isinstance(anchor, str)
            or not isinstance(kind, str)
            or not isinstance(start_line, int)
            or not isinstance(end_line, int)
        ):
            continue
        label = item.get("label")
        result.append(
            OutputAnchor(
                anchor=anchor,
                label=label if isinstance(label, str) else None,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                artifact_candidate=None,
            )
        )
    return sorted(
        result,
        key=lambda item: (
            item.start_line if item.start_line is not None else 10**9,
            item.end_line if item.end_line is not None else 10**9,
        ),
    )


def _anchor_kind(anchor: str) -> str:
    """Infer a generic section kind from an anchor name."""
    prefix, _, _ = anchor.partition(":")
    if anchor == "answer":
        return "answer"
    if prefix == "result":
        return "search_result"
    return prefix or "section"


# ---------------------------------------------------------------------------
# Backend protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class ToolOutputBackend(Protocol):
    """Legacy store of outputs saved before tool outputs became artifacts.

    It records no owner, so it is never read; it is only expired.
    """

    async def maintain(self, ttl_seconds: int, max_size_bytes: int) -> RetentionResult: ...


# ---------------------------------------------------------------------------
# Filesystem backend
# ---------------------------------------------------------------------------


class FilesystemToolOutputBackend:
    """Legacy tool outputs on the local filesystem."""

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir / "tool-outputs"
        self._base_dir.mkdir(parents=True, exist_ok=True)

    def _sync_cleanup_expired(
        self, ttl_seconds: int, stopped: threading.Event | None = None
    ) -> int:
        deleted = 0
        now = time.time()
        try:
            for path in self._base_dir.iterdir():
                if stopped is not None and stopped.is_set():
                    break
                try:
                    if not path.is_file():
                        continue
                    if path.name.endswith(".anchors.json"):
                        # Normally removed with its text; a stray sidecar expires alone.
                        text = self._base_dir / (path.name.removesuffix(".anchors.json") + ".txt")
                        if not text.exists() and (now - path.stat().st_mtime) > ttl_seconds:
                            path.unlink(missing_ok=True)
                        continue
                    if not path.name.endswith(".txt"):
                        continue
                    if (now - path.stat().st_mtime) > ttl_seconds:
                        path.unlink(missing_ok=True)
                        deleted += 1
                        if stopped is not None and stopped.is_set():
                            break
                        self._base_dir.joinpath(path.stem + ".anchors.json").unlink(missing_ok=True)
                except OSError:
                    if stopped is not None:
                        raise
                    continue
        except OSError:
            if stopped is not None:
                raise
            logger.warning("tool_output_store: cleanup_expired failed", exc_info=True)
        return deleted

    def _sync_enforce_size_cap(
        self, max_size_bytes: int, stopped: threading.Event | None = None
    ) -> int:
        files: list[tuple[float, Path]] = []
        try:
            for path in self._base_dir.iterdir():
                try:
                    if path.is_file() and path.name.endswith(".txt"):
                        files.append((path.stat().st_mtime, path))
                except OSError:
                    if stopped is not None:
                        raise
                    continue
        except OSError:
            if stopped is not None:
                raise
            return 0
        files.sort(key=lambda item: item[0])

        total_size = 0
        existing_files: list[Path] = []
        for _, path in files:
            try:
                total_size += path.stat().st_size
                anchors_path = self._base_dir / f"{path.stem}.anchors.json"
                if anchors_path.exists():
                    total_size += anchors_path.stat().st_size
                existing_files.append(path)
            except OSError:
                if stopped is not None:
                    raise
                continue
        deleted = 0
        for path in existing_files:
            if stopped is not None and stopped.is_set():
                break
            if total_size <= max_size_bytes:
                break
            try:
                file_size = path.stat().st_size
                path.unlink(missing_ok=True)
                total_size -= file_size
                if stopped is not None and stopped.is_set():
                    break
                anchors_path = self._base_dir / f"{path.stem}.anchors.json"
                if anchors_path.exists():
                    anchor_size = anchors_path.stat().st_size
                    anchors_path.unlink(missing_ok=True)
                    total_size -= anchor_size
                deleted += 1
            except OSError:
                if stopped is not None:
                    raise
                pass
        return deleted

    async def maintain(self, ttl_seconds: int, max_size_bytes: int) -> RetentionResult:
        def run(stopped: threading.Event) -> RetentionResult:
            result = RetentionResult()
            try:
                result.expired_deleted = self._sync_cleanup_expired(ttl_seconds, stopped)
            except Exception:
                result.cleanup_failed = True
                logger.warning("Tool-output TTL cleanup failed", exc_info=True)
            if not stopped.is_set():
                try:
                    result.size_cap_deleted = self._sync_enforce_size_cap(max_size_bytes, stopped)
                except Exception:
                    result.size_cap_failed = True
                    logger.warning("Tool-output size-cap cleanup failed", exc_info=True)
            return result

        return await _maintenance_thread(run)


# ---------------------------------------------------------------------------
# S3 backend
# ---------------------------------------------------------------------------


class S3ToolOutputBackend:
    """Legacy tool outputs in S3/MinIO-compatible object storage.

    Objects are stored as UTF-8 text under the key
    ``tool-outputs/{safe_call_id}.txt``.  TTL cleanup uses object
    ``LastModified`` timestamps.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        region: str = "",
    ) -> None:
        import boto3
        from botocore.config import Config as BotoConfig

        kwargs: dict[str, Any] = {
            "endpoint_url": endpoint,
            "aws_access_key_id": access_key,
            "aws_secret_access_key": secret_key,
            "config": BotoConfig(signature_version="s3v4"),
        }
        if region:
            kwargs["region_name"] = region

        self._client = boto3.client("s3", **kwargs)
        self._bucket = bucket
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except Exception:
            try:
                self._client.create_bucket(Bucket=self._bucket)
                logger.info(
                    "tool_output_store: created S3 bucket",
                    extra={"extra_data": {"bucket": self._bucket}},
                )
            except Exception:
                logger.warning(
                    "tool_output_store: failed to create S3 bucket",
                    extra={"extra_data": {"bucket": self._bucket}},
                    exc_info=True,
                )

    async def maintain(self, ttl_seconds: int, max_size_bytes: int) -> RetentionResult:
        def run(stopped: threading.Event) -> RetentionResult:
            from cognis.core.retention_inventory import retention_inventory

            result = RetentionResult()
            try:
                with retention_inventory() as inventory:
                    paginator = self._client.get_paginator("list_objects_v2")
                    for page in paginator.paginate(Bucket=self._bucket, Prefix="tool-outputs/"):
                        for obj in page.get("Contents", []):
                            if stopped.is_set():
                                return result
                            key = obj["Key"].removeprefix("tool-outputs/")
                            suffix = ".anchors.json" if key.endswith(".anchors.json") else ".txt"
                            # Legacy keys are flat; nested keys are artifacts
                            # (`tool-outputs/<artifact_id>/...`) when a bucket is shared.
                            if "/" not in key and key.endswith(suffix):
                                inventory.add(
                                    key.removesuffix(suffix),
                                    text=suffix == ".txt",
                                    size=obj["Size"],
                                    modified=obj["LastModified"].timestamp(),
                                )
                    if stopped.is_set():
                        return result
                    total_size = inventory.finish()
                    now = time.time()
                    for phase in ("ttl", "size"):
                        candidates = inventory.candidates(
                            expired_before=now - ttl_seconds if phase == "ttl" else None
                        )
                        with contextlib.closing(candidates):
                            for pair in candidates:
                                if stopped.is_set():
                                    return result
                                if phase == "size" and total_size <= max_size_bytes:
                                    break
                                try:
                                    self._client.delete_object(
                                        Bucket=self._bucket, Key=f"tool-outputs/{pair.key}.txt"
                                    )
                                    total_size -= pair.text_size
                                    if stopped.is_set():
                                        return result
                                    self._client.delete_object(
                                        Bucket=self._bucket,
                                        Key=f"tool-outputs/{pair.key}.anchors.json",
                                    )
                                    total_size -= pair.anchor_size
                                except Exception:
                                    if phase == "ttl":
                                        result.cleanup_failed = True
                                    else:
                                        result.size_cap_failed = True
                                    logger.warning(
                                        "Tool-output pair deletion failed", exc_info=True
                                    )
                                else:
                                    if phase == "ttl":
                                        result.expired_deleted += 1
                                    else:
                                        result.size_cap_deleted += 1
                                # Failed pairs are not retried in the size phase;
                                # successful text deletions still reduce total_size.
                                inventory.skip(pair.key)
            except Exception:
                logger.warning("Tool-output retention inventory failed", exc_info=True)
                result.cleanup_failed = result.size_cap_failed = True
            return result

        return await _maintenance_thread(run)


# ---------------------------------------------------------------------------
# High-level store (backend-agnostic)
# ---------------------------------------------------------------------------


class ToolOutputStore:
    """Full tool outputs as temporary artifacts, found by call_id and conversation.

    The artifact store owns the text; the artifact row owns the anchor
    manifest. ``legacy`` is the legacy store, which is only expired.
    """

    def __init__(
        self,
        artifact_store: Any,
        session_factory: Any,
        *,
        legacy: ToolOutputBackend | None = None,
        ttl_hours: int = 168,
        max_size_mb: int = 500,
    ) -> None:
        self._artifacts = artifact_store
        self._session_factory = session_factory
        self._legacy = legacy
        self._ttl_seconds = ttl_hours * 3600
        self._legacy_max_size_bytes = max_size_mb * 1024 * 1024
        self._cleanups: set[asyncio.Future[None]] = set()

    @property
    def ttl_seconds(self) -> int:
        """Configured retention window for saved tool outputs."""

        return self._ttl_seconds

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def save(
        self,
        call_id: str,
        output: str,
        *,
        anchors: list[dict[str, Any]] | None = None,
        anchor_manifest: dict[str, Any] | None = None,
        owner_email: str | None = None,
        conversation_id: str | None = None,
        session_id: str | None = None,
    ) -> SavedToolOutput:
        """Save the output as a temporary artifact carrying its anchor manifest.

        The bytes are verified by read-back before the row is committed, so no
        reader or artifact listing ever sees a row without its bytes. A failure
        before the commit is sent removes the written object; when the commit
        outcome is unknown the object is kept. Either way the error is raised.
        """
        from cognis.store.queries import create_artifact_record

        encoded = output.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        manifest = dict(anchor_manifest) if anchor_manifest is not None else {}
        manifest.setdefault("anchors", list(anchors or []))
        artifact_id = str(self._artifacts.generate_id("toolout"))
        filename = sanitize_artifact_filename(f"{call_id}.txt", default="tool-output.txt")
        expires_at = datetime.now(UTC) + timedelta(seconds=max(60, self._ttl_seconds))
        write = asyncio.ensure_future(
            self._artifacts.async_save(
                TOOL_OUTPUT_NAMESPACE,
                artifact_id,
                filename,
                encoded,
                _TOOL_OUTPUT_MIME_TYPE,
                owner_email=owner_email,
            )
        )
        commit_sent = False
        try:
            await asyncio.shield(write)
            stored, _ = await self._artifacts.async_load(
                TOOL_OUTPUT_NAMESPACE, artifact_id, filename
            )
            if hashlib.sha256(stored).hexdigest() != digest:
                raise ToolOutputIntegrityError(
                    f"Stored tool output failed integrity verification for call_id {call_id!r}."
                )
            async with self._session_factory() as session:
                await create_artifact_record(
                    session,
                    artifact_id=artifact_id,
                    namespace=TOOL_OUTPUT_NAMESPACE,
                    object_id=artifact_id,
                    filename=filename,
                    owner_email=owner_email,
                    purpose="tool_output",
                    kind="file",
                    mime_type=_TOOL_OUTPUT_MIME_TYPE,
                    size_bytes=len(encoded),
                    status="temporary",
                    expires_at=expires_at,
                    conversation_id=conversation_id,
                    session_id=session_id,
                    message_role="tool",
                    content_hash=digest,
                    source_tool_call_id=call_id,
                    anchor_manifest=manifest,
                )
                commit_sent = True
                await session.commit()
        except BaseException:
            if commit_sent:
                # The row may have committed, or may still commit, although this
                # call failed; another connection cannot tell yet. Keep the bytes.
                logger.warning(
                    "tool_output_store: save outcome unknown; object kept",
                    extra={"extra_data": {"call_id": call_id, "artifact_id": artifact_id}},
                )
                raise
            # Nothing was committed. Cancellation does not stop the write's worker
            # thread, so the cleanup waits for it before deleting the object; it
            # finishes even if this save is cancelled again.
            cleanup = asyncio.ensure_future(self._discard_unwritten(write, artifact_id))
            self._cleanups.add(cleanup)
            cleanup.add_done_callback(self._cleanups.discard)
            with contextlib.suppress(BaseException):
                await asyncio.shield(cleanup)
            raise
        saved_anchors = manifest["anchors"] if anchors else []
        return SavedToolOutput(
            artifact_id=artifact_id,
            anchors=[item for item in saved_anchors if isinstance(item, dict)],
        )

    async def _discard_unwritten(self, write: asyncio.Future[Any], artifact_id: str) -> None:
        """Delete the object of a save that committed no row, once its write settled."""
        await asyncio.wait([write])
        try:
            await self._artifacts.async_delete_object(TOOL_OUTPUT_NAMESPACE, artifact_id)
        except Exception:
            logger.warning(
                "tool_output_store: failed save cleanup failed; object left unreferenced",
                extra={"extra_data": {"artifact_id": artifact_id}},
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def _load(
        self, call_id: str, *, conversation_id: str, with_anchors: bool = False
    ) -> tuple[str, object | None] | None:
        """Return the output text and its raw anchor manifest; failures raise.

        Only an output saved in the lineage of ``conversation_id`` is found;
        providers can reuse call IDs across users and conversations.
        """
        from cognis.store.queries import find_saved_tool_output

        async with self._session_factory() as session:
            row = await find_saved_tool_output(
                session, source_tool_call_id=call_id, conversation_id=conversation_id
            )
            if row is None:
                return None
            expires_at = row.expires_at
            if expires_at is not None and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            live = artifact_row_is_live(row) and (
                expires_at is None or expires_at > datetime.now(UTC)
            )
            if not live:
                # The newest save was removed; an older save must not answer for it.
                return None
            namespace, object_id, filename = row.namespace, row.object_id, row.filename
            manifest: object | None = row.anchor_manifest
        try:
            content, _ = await self._artifacts.async_load(namespace, object_id, filename)
        except FileNotFoundError:
            # The sweeper deletes objects only after tombstoning the row, so
            # this is a deletion racing this read or lost bytes.
            logger.warning(
                "tool_output_store: saved output object missing",
                extra={"extra_data": {"call_id": call_id, "object_id": object_id}},
            )
            return None
        # Rows of earlier releases have no manifest; their anchors are parsed
        # from the text. The legacy sidecar files carry no owner, so they are
        # never read.
        return content.decode("utf-8"), manifest

    async def _load_or_none(
        self, call_id: str, *, conversation_id: str, with_anchors: bool = False
    ) -> tuple[str, object | None] | None:
        """Line readers report an unreadable output as absent, as before."""
        try:
            return await self._load(
                call_id, conversation_id=conversation_id, with_anchors=with_anchors
            )
        except Exception:
            logger.warning(
                "tool_output_store: load failed",
                extra={"extra_data": {"call_id": call_id}},
                exc_info=True,
            )
            return None

    async def fetch(self, call_id: str, *, conversation_id: str) -> str | None:
        """Return the complete stored output, or ``None`` if it does not exist.

        Unlike the line readers, a storage failure raises instead of looking absent.
        """
        loaded = await self._load(call_id, conversation_id=conversation_id)
        return None if loaded is None else loaded[0]

    async def read(
        self,
        call_id: str,
        *,
        conversation_id: str,
        offset: int = 1,
        limit: int = 200,
    ) -> ReadResult | None:
        """Read lines from stored output (1-indexed offset).

        Returns ``None`` if the output does not exist.
        """
        loaded = await self._load_or_none(call_id, conversation_id=conversation_id)
        if loaded is None:
            return None
        content = loaded[0]

        all_lines = content.splitlines()
        total_lines = len(all_lines)
        start_idx = max(0, offset - 1)
        end_idx = start_idx + limit
        selected = all_lines[start_idx:end_idx]

        # Number each line and truncate long lines
        numbered: list[str] = []
        for i, line in enumerate(selected, start=start_idx + 1):
            if len(line) > _MAX_LINE_LENGTH:
                line = line[:_MAX_LINE_LENGTH] + "... (line truncated)"
            numbered.append(f"{i}: {line}")

        return ReadResult(
            content="\n".join(numbered),
            total_lines=total_lines,
            offset=offset,
            limit=limit,
            has_more=end_idx < total_lines,
        )

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    async def search(
        self,
        call_id: str,
        pattern: str,
        *,
        conversation_id: str,
        context_lines: int = 3,
    ) -> SearchResult | None:
        """Regex search within stored output.

        Returns ``None`` if the output does not exist.
        """
        loaded = await self._load_or_none(call_id, conversation_id=conversation_id)
        if loaded is None:
            return None

        all_lines = loaded[0].splitlines()

        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error:
            return SearchResult(matches=[], total_matches=0)

        matches: list[SearchMatch] = []
        total_matches = 0

        for i, line in enumerate(all_lines):
            if regex.search(line):
                total_matches += 1
                if len(matches) < _MAX_SEARCH_MATCHES:
                    display_line = line
                    if len(display_line) > _MAX_LINE_LENGTH:
                        display_line = display_line[:_MAX_LINE_LENGTH] + "..."
                    ctx_before = [
                        all_lines[j][:_MAX_LINE_LENGTH] for j in range(max(0, i - context_lines), i)
                    ]
                    ctx_after = [
                        all_lines[j][:_MAX_LINE_LENGTH]
                        for j in range(i + 1, min(len(all_lines), i + 1 + context_lines))
                    ]
                    matches.append(
                        SearchMatch(
                            line_number=i + 1,
                            line=display_line,
                            context_before=ctx_before,
                            context_after=ctx_after,
                        )
                    )

        return SearchResult(
            matches=matches,
            total_matches=total_matches,
            truncated=total_matches > _MAX_SEARCH_MATCHES,
        )

    async def list_anchors(
        self, call_id: str, *, conversation_id: str
    ) -> list[OutputAnchor] | None:
        """Return stored anchors for a tool output."""
        loaded = await self._load_or_none(
            call_id, conversation_id=conversation_id, with_anchors=True
        )
        if loaded is None:
            return None
        return _stored_anchors(*loaded)

    async def read_anchor(
        self,
        call_id: str,
        anchor: str,
        *,
        conversation_id: str,
        before_lines: int = 0,
        after_lines: int = 0,
    ) -> AnchorReadResult | None:
        """Read a stored anchored section with optional surrounding context."""
        loaded = await self._load_or_none(
            call_id, conversation_id=conversation_id, with_anchors=True
        )
        if loaded is None:
            return None
        content = loaded[0]
        selected = next((item for item in _stored_anchors(*loaded) if item.anchor == anchor), None)
        if selected is None:
            return None

        locator = selected.locator or {}
        locator_type = locator.get("type")
        if locator_type == "stored_json":
            try:
                value: Any = json.loads(content)
                for token in str(locator.get("pointer") or "").lstrip("/").split("/"):
                    token = token.replace("~1", "/").replace("~0", "~")
                    value = value[int(token)] if isinstance(value, list) else value[token]
                rendered = json.dumps(value, indent=2, ensure_ascii=False)
            except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError):
                return None
            return AnchorReadResult(anchor=selected, content=rendered)
        if locator_type == "artifact_part":
            return AnchorReadResult(
                anchor=selected,
                content=json.dumps({"artifact_part": locator}, ensure_ascii=False),
            )
        all_lines = content.splitlines()
        if locator_type == "stored_rows":
            start_row = int(locator.get("start_row") or 1)
            end_row = int(locator.get("end_row") or start_row)
            selected_lines = all_lines[start_row - 1 : end_row]
            return AnchorReadResult(anchor=selected, content="\n".join(selected_lines))
        if selected.start_line is None or selected.end_line is None:
            return None
        start_idx = max(0, selected.start_line - 1 - before_lines)
        end_idx = min(len(all_lines), selected.end_line + after_lines)
        numbered: list[str] = []
        for i, line in enumerate(all_lines[start_idx:end_idx], start=start_idx + 1):
            if len(line) > _MAX_LINE_LENGTH:
                line = line[:_MAX_LINE_LENGTH] + "... (line truncated)"
            numbered.append(f"{i}: {line}")
        return AnchorReadResult(anchor=selected, content="\n".join(numbered))

    async def maintain(self) -> RetentionResult:
        """Expire legacy outputs; saved artifacts expire with their rows."""
        if self._legacy is None:
            return RetentionResult()
        return await self._legacy.maintain(self._ttl_seconds, self._legacy_max_size_bytes)


def _stored_anchors(content: str, raw: object | None) -> list[OutputAnchor]:
    """Anchors from a stored manifest, else inline markers, plus Markdown headings."""
    if raw is None:
        return _augment_with_markdown_heading_anchors(content, _parse_inline_anchors(content))
    if isinstance(raw, dict):
        raw = raw.get("anchors")
    if not isinstance(raw, list):
        return _augment_with_markdown_heading_anchors(content, _parse_inline_anchors(content))
    anchors: list[OutputAnchor] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        anchor = item.get("anchor")
        kind = item.get("kind")
        start_line = item.get("start_line")
        end_line = item.get("end_line")
        if not isinstance(anchor, str) or not isinstance(kind, str):
            continue
        locator = item.get("locator")
        valid_lines = isinstance(start_line, int) and isinstance(end_line, int)
        if not valid_lines and not isinstance(locator, dict):
            continue
        label = item.get("label")
        format_name = item.get("format")
        recovery_op = item.get("recovery_op")
        priority = item.get("priority")
        anchors.append(
            OutputAnchor(
                anchor=anchor,
                label=label if isinstance(label, str) else None,
                kind=kind,
                start_line=start_line if isinstance(start_line, int) else None,
                end_line=end_line if isinstance(end_line, int) else None,
                artifact_candidate=item.get("artifact_candidate")
                if isinstance(item.get("artifact_candidate"), dict)
                else None,
                anchor_id=item.get("anchor_id") if isinstance(item.get("anchor_id"), str) else None,
                format=format_name if isinstance(format_name, str) else "text",
                summary=item.get("summary") if isinstance(item.get("summary"), str) else None,
                locator=item.get("locator") if isinstance(item.get("locator"), dict) else None,
                recovery_op=recovery_op if isinstance(recovery_op, str) else "read_lines",
                priority=priority if isinstance(priority, int) else 50,
                promote=item.get("promote") is True,
                lazy_artifact_ref=item.get("lazy_artifact_ref")
                if isinstance(item.get("lazy_artifact_ref"), str)
                else None,
            )
        )
    if not anchors:
        anchors = _parse_inline_anchors(content)
    return _augment_with_markdown_heading_anchors(content, anchors)
