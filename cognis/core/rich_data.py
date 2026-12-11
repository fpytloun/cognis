"""Authorized immutable evaluation, bounded response cache and last-good data."""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import json
import logging
import os
import shutil
import tempfile
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, perf_counter
from typing import Any

from cognis.core.evaluation_runtime import MAX_RESULT_BYTES, EvaluationError, EvaluationRuntime
from cognis.core.rich_sources import resolve_sources
from cognis.models.deliverable import RichPayloadValidationError
from cognis.models.rich_data import (
    BlockData,
    DeliverableDataResponse,
    SourceRevision,
    block_definitions,
)
from cognis.models.rich_live import LIVE_BLOCKS, photo_refs
from cognis.rendering.chart_colors import SERIES_COLORS_KEY
from cognis.rendering.rich_visuals import document_series_colors

EVALUATOR_VERSION = "rich-data-2"
# Exports, previews and authoring checks evaluate every page of a document in one
# job. A 6-page dashboard with 60 blocks and 49 queries per page took about 2.2 s
# on a loaded host, against the runtime's 5 s default for one viewer page.
DOCUMENT_EVALUATION_TIMEOUT_SECONDS = 20.0

logger = logging.getLogger(__name__)

# Staged source files are immutable copies of immutable artifact revisions.
_STAGED_MAX_BYTES = 256_000_000
_STAGED_MAX_ENTRIES = 128
_STAGED_IDLE_SECONDS = 600


@dataclass
class _Staged:
    path: str
    format: str
    size: int
    users: int = 0
    used_at: float = 0.0


def source_format(source: Any, content: bytes) -> str:
    """The evaluation format of one source revision: the file type, by content first."""
    format = Path(source.filename).suffix.lower().lstrip(".")
    if source.mime_type == "application/json":
        format = "json"
    if content.startswith(b"SQLite format 3\0"):
        format = "sqlite"
    elif content[8:12] == b"DUCK":
        format = "duckdb"
    elif content[:4] == b"PAR1":
        format = "parquet"
    return format


def _write_atomically(path: Path, content: bytes) -> None:
    partial = path.with_name(path.name + ".partial")
    try:
        partial.write_bytes(content)
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def for_viewer(result: DeliverableDataResponse, shared_choices: bool) -> DeliverableDataResponse:
    """The data response a viewer reads: shared choice lists only when it asks for them.

    Viewers loaded before shared lists (open tabs during a deploy) read one list
    per input in `action_options`. Expanding them is bounded like the evaluator's
    own result, so it never returns more than such a viewer got before. Remove
    this form in the release after the one that introduced shared lists.
    """
    if shared_choices:
        return result
    sizes = [
        len(json.dumps(choices, separators=(",", ":"))) for choices in result.action_choice_sets
    ]
    expanded = sum(
        sizes[index] for inputs in result.action_choices.values() for index in inputs.values()
    )
    if expanded > MAX_RESULT_BYTES:
        raise EvaluationError("evaluation_output_limit")
    options = {
        action: {name: result.action_choice_sets[index] for name, index in inputs.items()}
        for action, inputs in result.action_choices.items()
    }
    return result.model_copy(
        update={"action_options": options, "action_choices": {}, "action_choice_sets": []}
    )


def data_service(session_factory: Any) -> RichDataService:
    """Get the explicitly configured controller service without a DB checkout."""
    session = session_factory()
    service = session.info.get("rich_data_service")
    if not isinstance(service, RichDataService):
        raise EvaluationError("evaluation_unavailable")
    return service


def _key(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _bound_blocks(payload: dict[str, Any], page: str | None = None) -> dict[str, dict[str, Any]]:
    result = {}

    def visit(items: list[dict[str, Any]], path: str) -> None:
        for index, block in enumerate(items):
            address = f"{path}[{index}]"
            if any(block_definitions(block)):
                result[address] = block
            for key in ("blocks", "children", "items"):
                if isinstance(block.get(key), list):
                    visit(
                        [item if isinstance(item, dict) else {} for item in block[key]],
                        f"{address}.{key}",
                    )

    from cognis.rendering.rich_pages import rich_page_roots

    for blocks, path in rich_page_roots(payload, page):
        visit(blocks, path)
    return result


class RichDataService:
    """Controller-local service; caches are reconstructable and never grant access."""

    def __init__(
        self, session_factory: Any, artifact_store: Any, runtime: EvaluationRuntime
    ) -> None:
        self.session_factory = session_factory
        self.artifact_store = artifact_store
        self.runtime = runtime
        self._cache: OrderedDict[str, tuple[float, str, DeliverableDataResponse]] = OrderedDict()
        self._good: OrderedDict[str, tuple[float, str, DeliverableDataResponse]] = OrderedDict()
        # Staged copies are reused only after fresh source authorization of each
        # evaluation; the evaluation worker opens them read-only. Files live in a
        # private directory and change only through this service, so pinning and
        # registration never await: cancellation cannot strand a pin or a file.
        self._staged: OrderedDict[tuple[str, str], _Staged] = OrderedDict()
        # One staging per source revision; entries leave when no caller holds them.
        self._staging: dict[tuple[str, str], tuple[asyncio.Lock, list[int]]] = {}
        # Created once and owned by the service even if its first caller is cancelled.
        self._directory_task: asyncio.Future[str] | None = None
        # Files of cancelled or failed stagings, deleted on the next release.
        self._orphans: list[str] = []

    async def close(self) -> None:
        """Remove staged source copies; the service is not used afterwards."""
        task, self._directory_task = self._directory_task, None
        self._staged.clear()
        self._orphans.clear()
        if task is not None:
            directory = await asyncio.gather(task, return_exceptions=True)
            if isinstance(directory[0], str):
                await asyncio.to_thread(shutil.rmtree, directory[0], True)

    @property
    def _staged_directory(self) -> str | None:
        task = self._directory_task
        if task is None or not task.done() or task.cancelled() or task.exception():
            return None
        return task.result()

    async def _directory(self) -> str:
        task = self._directory_task
        if task is None or (task.done() and (task.cancelled() or task.exception())):
            task = asyncio.ensure_future(
                asyncio.to_thread(tempfile.mkdtemp, prefix="cognis-rich-sources-")
            )
            self._directory_task = task
        return await asyncio.shield(task)

    async def _stage(self, source: Any) -> tuple[_Staged, bool]:
        """Pin a staged copy of one authorized immutable source revision."""
        key = (source.artifact_id, source.content_hash or f"object:{source.object_id}")
        lock, holders = self._staging.setdefault(key, (asyncio.Lock(), [0]))
        holders[0] += 1
        try:
            async with lock:
                entry = self._staged.get(key)
                if entry is not None:
                    entry.users += 1
                    entry.used_at = monotonic()
                    self._staged.move_to_end(key)
                    return entry, True
                directory = await self._directory()
                content, _mime = await self.artifact_store.async_load(
                    source.namespace, source.object_id, source.filename
                )
                if len(content) > 128_000_000:
                    raise EvaluationError("evaluation_input_limit")
                # A unique name: an evicted copy of the same revision may still
                # be awaiting deletion.
                path = Path(directory) / uuid.uuid4().hex
                write = asyncio.ensure_future(asyncio.to_thread(_write_atomically, path, content))
                try:
                    await asyncio.shield(write)
                except BaseException:
                    # The thread may still finish the file after cancellation.
                    write.add_done_callback(lambda done: self._orphaned(done, str(path)))
                    raise
                entry = _Staged(
                    path=str(path),
                    format=source_format(source, content),
                    size=len(content),
                    users=1,
                    used_at=monotonic(),
                )
                del content
                self._staged[key] = entry
                return entry, False
        finally:
            holders[0] -= 1
            if not holders[0]:
                del self._staging[key]

    def _orphaned(self, write: asyncio.Future[None], path: str) -> None:
        if not write.cancelled():
            write.exception()
        self._orphans.append(path)

    async def _release(self, entries: list[_Staged]) -> None:
        now = monotonic()
        for entry in entries:
            entry.users -= 1
            entry.used_at = now
        total = sum(entry.size for entry in self._staged.values())
        removed, self._orphans = self._orphans, []
        for key, entry in list(self._staged.items()):
            over = total > _STAGED_MAX_BYTES or len(self._staged) > _STAGED_MAX_ENTRIES
            if entry.users or not (over or now - entry.used_at > _STAGED_IDLE_SECONDS):
                continue
            del self._staged[key]
            total -= entry.size
            removed.append(entry.path)
        for path in removed:
            await asyncio.to_thread(Path(path).unlink, True)

    def evict(self, deliverable_id: str) -> None:
        """Access loss deletes response and last-good entries, never serves stale."""
        for cache in (self._cache, self._good):
            for key, (_, owner, _) in list(cache.items()):
                if owner == deliverable_id:
                    del cache[key]

    def _bound(self) -> None:
        for cache in (self._cache, self._good):
            while (
                len(cache) > 64
                or sum(
                    len(json.dumps(value[2], default=lambda v: v.model_dump()).encode())
                    for value in cache.values()
                )
                > 32_000_000
            ):
                cache.popitem(last=False)

    async def describe_source(self, source: Any, name: str) -> dict[str, Any]:
        """Describe one already authorized source revision in the worker."""
        async with self.runtime.admit() as execute:
            directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="cognis-rich-")
            pinned: list[_Staged] = []
            try:
                if (source.size_bytes or 0) > 128_000_000:
                    raise EvaluationError("evaluation_input_limit")
                entry, _ = await self._stage(source)
                pinned.append(entry)
                result: dict[str, Any] = await execute(
                    {
                        "operation": "describe_source",
                        "name": name,
                        "source": {"path": entry.path, "format": entry.format},
                        "directory": directory.name,
                    }
                )
                return result
            finally:
                await self._release(pinned)
                await asyncio.to_thread(directory.cleanup)

    async def sources_containing(self, sources: list[Any], needles: list[str]) -> set[str]:
        """Needles that occur in any value of these source revisions, searched in the worker."""
        async with self.runtime.admit() as execute:
            directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="cognis-find-")
            entries: list[_Staged] = []
            try:
                if sum(row.size_bytes or 0 for row in sources) > 128_000_000:
                    raise EvaluationError("evaluation_input_limit")
                descriptors = {}
                for index, row in enumerate(sources):
                    entry, _ = await self._stage(row)
                    entries.append(entry)
                    descriptors[f"source_{index}"] = {"path": entry.path, "format": entry.format}
                result = await execute(
                    {
                        "operation": "find_strings",
                        "sources": descriptors,
                        "needles": needles,
                        "directory": directory.name,
                    }
                )
                return set(result["found"])
            finally:
                await self._release(entries)
                await asyncio.to_thread(directory.cleanup)

    async def sql_job(
        self,
        sources: dict[str, Any],
        job: dict[str, Any],
        *,
        pinned: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, Any], dict[str, bytes], bytes | None]:
        """Stage authorized sources and collect bounded private SQL outputs."""
        async with self.runtime.admit() as execute:
            directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="cognis-sql-")
            entries: list[_Staged] = []
            try:
                if sum(row.size_bytes or 0 for row in sources.values()) > 128_000_000:
                    raise EvaluationError("evaluation_input_limit")
                descriptors = {}
                for name, row in sources.items():
                    entry, _ = await self._stage(row)
                    entries.append(entry)
                    descriptors[name] = {
                        "path": entry.path,
                        "format": entry.format,
                        "writable": name not in pinned,
                    }
                if sum(entry.size for entry in entries) > 128_000_000:
                    raise EvaluationError("evaluation_input_limit")
                result = await execute(
                    {
                        **job,
                        "operation": "data_sql",
                        "directory": directory.name,
                        "sources": descriptors,
                    }
                )
                written = {
                    name: Path(directory.name) / filename
                    for name, filename in result.pop("written").items()
                }
                dataset = result.pop("dataset")
                dataset_path = Path(directory.name) / dataset if dataset else None
                paths = list(written.values()) + ([dataset_path] if dataset_path else [])
                if (
                    await asyncio.to_thread(lambda: sum(path.stat().st_size for path in paths))
                    > 128_000_000
                ):
                    raise EvaluationError("evaluation_output_limit")
                return (
                    result,
                    {
                        name: await asyncio.to_thread(path.read_bytes)
                        for name, path in written.items()
                    },
                    await asyncio.to_thread(dataset_path.read_bytes) if dataset_path else None,
                )
            finally:
                await self._release(entries)
                await asyncio.to_thread(directory.cleanup)

    async def live_catalog(self, row: Any) -> tuple[bytes, dict[str, Any], list[str]]:
        """Write the document's evaluation catalog for a live export.

        Sources are authorized with the author's authority, like evaluation. Returns
        the catalog file, what the browser needs to query it (see
        ``rich_evaluation.export_catalog``) and the source artifacts it contains.
        """
        payload = row.rich_payload
        async with self.session_factory() as session:
            sources = await resolve_sources(
                session,
                payload.get("data_sources", {}),
                owner_email=row.author_email or row.owner_email,
                agent_id=row.author_agent_id or row.owner_agent_id,
                conversation_id=row.conversation_id,
            )
        async with self.runtime.admit() as execute:
            directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="cognis-live-")
            entries: list[_Staged] = []
            try:
                staged = {}
                for name, source in sources.items():
                    if (source.size_bytes or 0) > 128_000_000:
                        raise EvaluationError("evaluation_input_limit")
                    entry, _ = await self._stage(source)
                    entries.append(entry)
                    staged[name] = {"path": entry.path, "format": entry.format}
                if sum(entry.size for entry in entries) > 256_000_000:
                    raise EvaluationError("evaluation_input_limit")
                result: dict[str, Any] = await execute(
                    {
                        "operation": "export_catalog",
                        "payload": payload,
                        "sources": staged,
                        "directory": directory.name,
                    },
                    timeout=DOCUMENT_EVALUATION_TIMEOUT_SECONDS,
                )
                catalog = await asyncio.to_thread(
                    (Path(directory.name) / result.pop("catalog")).read_bytes
                )
                return catalog, result, [source.artifact_id for source in sources.values()]
            finally:
                await self._release(entries)
                await asyncio.to_thread(directory.cleanup)

    async def evaluate(
        self,
        row: Any,
        supplied: dict[str, Any],
        *,
        strict: bool = False,
        action: str | None = None,
        inputs: dict[str, Any] | None = None,
        page: str | None = None,
        timeout: float | None = None,
        viewer_email: str | None = None,
        last_good: bool = True,
    ) -> DeliverableDataResponse:
        """Caller authorizes the deliverable first; source authority is always fresh.

        ``page`` evaluates only that page of a ``pages`` document (plus the header
        block a viewer shows above it); ``None`` evaluates the whole document.
        ``timeout`` replaces the runtime's per-job default. ``viewer_email`` is the
        authenticated reader, bound only in family tree ``home`` queries.
        ``last_good=False`` never shows earlier results in place of a failure: a failed
        block stays failed and a failed evaluation raises ``EvaluationError``.
        """
        if page is not None:
            from cognis.rendering.rich_pages import rich_page_roots

            try:
                rich_page_roots(row.rich_payload, page)
            except ValueError as exc:
                raise EvaluationError("invalid_page") from exc
        async with self.runtime.admit() as execute:
            response = await self._evaluate(
                row,
                supplied,
                functools.partial(execute, timeout=timeout),
                strict=strict,
                action=action,
                inputs=inputs,
                page=page,
                viewer_email=viewer_email,
                last_good=last_good,
            )
        if action is None:
            response.series_colors = document_series_colors(
                row.rich_payload,
                {
                    path: block.fields
                    for path, block in response.blocks.items()
                    if block.status in {"fresh", "stale"}
                },
            )
        if action is None and getattr(row, "lineage_id", None):
            from cognis.core.deliverable_media import resolve_table_images

            async with self.session_factory() as session:
                await resolve_table_images(session, row, response)
        return response

    async def _evaluate(
        self,
        row: Any,
        supplied: dict[str, Any],
        execute: Callable[[dict[str, Any]], Awaitable[Any]],
        *,
        strict: bool,
        action: str | None = None,
        inputs: dict[str, Any] | None = None,
        page: str | None = None,
        viewer_email: str | None = None,
        last_good: bool = True,
    ) -> DeliverableDataResponse:
        payload = row.rich_payload
        # Only a family tree's home query reads the reader, so only such documents
        # evaluate (and cache) per reader.
        viewer = (viewer_email or "").lower() if _reads_viewer(payload) else ""
        now = datetime.now(UTC).isoformat()
        vector = {}
        stages: dict[str, float] = {}
        started = mark = perf_counter()
        staged_hits = staged_misses = 0
        pinned: list[_Staged] = []

        def stage_done(name: str) -> None:
            nonlocal mark
            now_mark = perf_counter()
            stages[name] = round(now_mark - mark, 4)
            mark = now_mark

        try:
            async with self.session_factory() as session:
                sources = await resolve_sources(
                    session,
                    payload.get("data_sources", {}),
                    owner_email=row.author_email or row.owner_email,
                    agent_id=row.author_agent_id or row.owner_agent_id,
                    conversation_id=row.conversation_id,
                )
            vector = {
                name: SourceRevision(
                    lineage_id=source.lineage_id or source.artifact_id,
                    artifact_id=source.artifact_id,
                    revision=source.revision or 1,
                    source_time=source.created_at.isoformat(),
                )
                for name, source in sources.items()
            }
            stage_done("resolve")
        except RichPayloadValidationError:
            self.evict(row.deliverable_id)
            if strict:
                raise
            return DeliverableDataResponse(
                deliverable_id=row.deliverable_id,
                source_vector={},
                params=supplied,
                blocks={
                    path: BlockData(status="unavailable", error="source_unavailable")
                    for path in _bound_blocks(payload, page)
                },
                evaluated_at=now,
                evaluator_version=EVALUATOR_VERSION,
            )
        # The per-job directory holds only DuckDB spill files.
        directory = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="cognis-rich-")
        try:
            staged, total = {}, 0
            for name, source in sources.items():
                size = source.size_bytes or 0
                if size > 128_000_000:
                    raise EvaluationError("evaluation_input_limit")
                entry, hit = await self._stage(source)
                pinned.append(entry)
                staged_hits += hit
                staged_misses += not hit
                total += entry.size
                if total > 256_000_000:
                    raise EvaluationError("evaluation_input_limit")
                staged[name] = {"path": entry.path, "format": entry.format}
            stage_done("stage")
            job = {
                "payload": payload,
                "sources": staged,
                "directory": directory.name,
                "params": supplied,
                "now": now,
                "operation": "parameters",
                "action": action,
                "inputs": inputs or {},
                "page": page,
                "viewer_email": viewer,
            }
            prepared = await execute(job)
            stage_done("parameters")
            canonical = prepared["params"]
            if action is not None:
                return DeliverableDataResponse(
                    deliverable_id=row.deliverable_id,
                    source_vector=vector,
                    params=canonical,
                    options=prepared["options"],
                    action_choices=prepared["action_choices"],
                    action_choice_sets=prepared["action_choice_sets"],
                    action_defaults=prepared["action_defaults"],
                    inputs=prepared["inputs"],
                    blocks={},
                    evaluated_at=now,
                    evaluator_version=EVALUATOR_VERSION,
                )
            cache_key = _key(
                [
                    row.deliverable_id,
                    {n: r.model_dump() for n, r in vector.items()},
                    canonical,
                    EVALUATOR_VERSION,
                    page,
                    viewer,
                ]
            )
            old = self._cache.get(cache_key)
            if old and monotonic() - old[0] < 60:
                self._cache.move_to_end(cache_key)
                stages["response_cache"] = 1
                return old[2].model_copy(deep=True)
            good_key = _key([row.deliverable_id, canonical, page, viewer])
            try:
                evaluated = await execute(
                    {
                        **job,
                        "operation": "evaluate",
                        "params": canonical,
                    }
                )
                stage_done("evaluate")
            except EvaluationError as exc:
                if not last_good:
                    raise
                evaluated = {
                    **prepared,
                    "blocks": {
                        path: {"status": "failed", "error": str(exc)}
                        for path in _bound_blocks(payload, page)
                    },
                }
            previous = self._good.get(good_key) if last_good else None
            blocks = {}
            for path, result in evaluated["blocks"].items():
                block = BlockData.model_validate(result)
                block.source_time = max((r.source_time for r in vector.values()), default=now)
                if block.status == "failed" and previous and monotonic() - previous[0] < 300:
                    last = previous[2].blocks.get(path)
                    if last is not None:
                        block.fields = copy.deepcopy(last.fields)
                        block.status = "stale"
                        block.source_time = last.source_time
                blocks[path] = block
            if strict:
                # The author's write: name every failed block and the evaluator's reason,
                # such as a forbidden construct or an undefined value.
                issues = [
                    {
                        "reason": "rich_binding_failed",
                        "path": path,
                        "expected": "binding that evaluates to the concrete field contract"
                        + (
                            f" (evaluation failed: {block.diagnostic[:300]})"
                            if block.diagnostic
                            else ""
                        ),
                    }
                    for path, block in blocks.items()
                    if block.status in {"failed", "stale", "unavailable"}
                ]
                if issues:
                    raise RichPayloadValidationError(
                        reason="rich_binding_failed",
                        path=issues[0]["path"],
                        expected=issues[0]["expected"],
                        issues=issues,
                    )
            response = DeliverableDataResponse(
                deliverable_id=row.deliverable_id,
                source_vector=vector,
                params=canonical,
                options=prepared["options"],
                action_choices=prepared.get("action_choices", {}),
                action_choice_sets=prepared.get("action_choice_sets", []),
                action_defaults=prepared.get("action_defaults", {}),
                default_params=prepared["default_params"],
                invalid_params=prepared["invalid_params"],
                blocks=blocks,
                evaluated_at=now,
                evaluator_version=EVALUATOR_VERSION,
            )
            if all(block.status in {"fresh", "empty"} for block in blocks.values()):
                self._cache[cache_key] = (
                    monotonic(),
                    row.deliverable_id,
                    response.model_copy(deep=True),
                )
                self._good[good_key] = (
                    monotonic(),
                    row.deliverable_id,
                    response.model_copy(deep=True),
                )
            self._bound()
            return response
        except EvaluationError as exc:
            if str(exc) == "invalid_parameters" or not last_good:
                raise
            if strict:
                raise RichPayloadValidationError(
                    reason="rich_binding_failed",
                    path="$.data_sources",
                    expected="sources and definitions that evaluate within resource limits",
                ) from exc
            candidates = [
                item
                for item in self._good.values()
                if item[1] == row.deliverable_id and monotonic() - item[0] < 300
            ]
            candidate = candidates[-1][2] if candidates else None
            canonical = supplied
            previous = None
            if candidate is not None:
                definitions = copy.deepcopy(payload.get("params", {}))
                for name, definition in definitions.items():
                    if isinstance(definition.get("options"), dict):
                        definition["options"] = candidate.options.get(name, [])
                # Resolve dates/types without reopening the failed source. Old bound
                # options are only used to locate the exact same last-good selection.
                prepared = await execute(
                    {
                        "operation": "parameters",
                        "payload": {
                            "blocks": [],
                            "params": definitions,
                            "timezone": payload.get("timezone", "UTC"),
                        },
                        "params": supplied,
                        "now": now,
                        "sources": {},
                        "directory": directory.name,
                    }
                )
                canonical = prepared["params"]
                # Options never depend on the reader (only a tree's home query does), so
                # any reader's candidate may locate the selection; its rows stay per reader.
                previous = self._good.get(_key([row.deliverable_id, canonical, page, viewer]))
            blocks = {}
            for path in _bound_blocks(payload, page):
                last = (
                    previous[2].blocks.get(path)
                    if previous and monotonic() - previous[0] < 300
                    else None
                )
                blocks[path] = BlockData(
                    status="stale" if last else "failed",
                    error=str(exc),
                    fields=copy.deepcopy(last.fields) if last else {},
                    source_time=last.source_time if last else None,
                )
            return DeliverableDataResponse(
                deliverable_id=row.deliverable_id,
                source_vector=vector,
                params=canonical,
                options=previous[2].options if previous else {},
                invalid_params=previous[2].invalid_params if previous else [],
                blocks=blocks,
                evaluated_at=now,
                evaluator_version=EVALUATOR_VERSION,
            )
        except FileNotFoundError:
            self.evict(row.deliverable_id)
            if strict:
                raise
            return DeliverableDataResponse(
                deliverable_id=row.deliverable_id,
                source_vector=vector,
                params=supplied,
                blocks={
                    path: BlockData(status="unavailable", error="source_unavailable")
                    for path in _bound_blocks(payload, page)
                },
                evaluated_at=now,
                evaluator_version=EVALUATOR_VERSION,
            )
        finally:
            await asyncio.to_thread(directory.cleanup)
            await self._release(pinned)
            logger.info(
                "rich data: evaluation stages",
                extra={
                    "extra_data": {
                        "deliverable_id": row.deliverable_id,
                        "purpose": "action" if action is not None else "data",
                        "scope": "document" if page is None else "page",
                        "strict": strict,
                        "sources": len(vector),
                        "staged_hits": staged_hits,
                        "staged_misses": staged_misses,
                        "stage_seconds": stages,
                        "duration_seconds": round(perf_counter() - started, 4),
                    }
                },
            )


def _reads_viewer(payload: Any) -> bool:
    return isinstance(payload, dict) and any(
        block.get("type") == "family_tree" and "home" in block
        for block in _bound_blocks(payload).values()
    )


def evaluated_payload(
    payload: dict[str, Any], response: DeliverableDataResponse, *, keep_filter_blocks: bool = False
) -> dict[str, Any]:
    """Apply transient values to a copy for UI/export; definitions remain immutable."""
    result = copy.deepcopy(payload)
    bound = _bound_blocks(result)
    # Genealogy rows and photos stay in the live viewer: exports show the blocks' fallback,
    # so a photo only a genealogy block shows never enters an exported file.
    live_only = {
        "media_" + ref.removeprefix("art_")
        for path, block in bound.items()
        if block.get("type") in LIVE_BLOCKS and path in response.blocks
        for ref in photo_refs(block["type"], response.blocks[path].fields)
    } - {
        "media_" + cell.removeprefix("art_")
        for path, block in bound.items()
        if block.get("type") == "data_table" and path in response.blocks
        for column in block.get("columns", [])
        if isinstance(column, dict) and column.get("format") == "image"
        for row in response.blocks[path].fields.get("rows", [])
        if isinstance(row, dict) and isinstance(cell := row.get(column.get("key")), str)
    }
    result["media_manifest"] = {
        **result.get("media_manifest", {}),
        **{key: item for key, item in response.media_manifest.items() if key not in live_only},
    }
    # Static renderers colour charts with the evaluation's document map.
    result[SERIES_COLORS_KEY] = dict(response.series_colors)
    for path, block in bound.items():
        if block.get("type") == "custom" or block.get("type") in LIVE_BLOCKS:
            # Static views never run custom code or show a family's rows; they render the
            # declared fallback.
            continue
        data = response.blocks.get(path)
        if data and data.status in {"fresh", "stale"}:
            block.update(data.fields)
        else:
            block.clear()
            block.update(
                type="markdown",
                content=(
                    "No data for this selection."
                    if data and data.status == "empty"
                    else "Source unavailable."
                    if data and data.status == "unavailable"
                    else "Data evaluation failed."
                ),
            )

    def snapshot_controls(blocks: list[dict[str, Any]]) -> None:
        for block in blocks:
            if block.get("type") in {"select", "date_range", "toggle", "search", "segmented"}:
                value = response.params.get(block["param"])
                if keep_filter_blocks:
                    block["value"] = value
                    continue
                label = block.get("title") or block["param"]
                block.clear()
                block.update(type="key_value", items=[{"label": label, "value": value}])
            else:
                for key in ("blocks", "children", "items"):
                    if isinstance(block.get(key), list):
                        snapshot_controls([item for item in block[key] if isinstance(item, dict)])

    from cognis.rendering.rich_pages import rich_block_roots

    for blocks, _path in rich_block_roots(result):
        snapshot_controls(blocks)
    return result
