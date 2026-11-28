"""Per-view document dependencies, reconciled by events rather than a timer."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from cognis.core.cluster_signals import ClusterSignalKind
from cognis.core.events import Event, EventBus, EventType
from cognis.core.rich_sources import resolve_sources
from cognis.models.deliverable import RichPayloadValidationError
from cognis.models.rich_data import WatchDocument
from cognis.store.deliverable_storage import hydrate_deliverable_payload

logger = logging.getLogger(__name__)

# Scope-free invalidations of these kinds describe task, chat, executor, channel,
# notification and usage state. None of them changes who may read a document or
# which source revisions it resolves, so they never re-read watched documents.
# Unknown and access-relevant kinds (sidebar/conversation removal, reconcile)
# still reconcile every watch.
_ACCESS_NEUTRAL_KINDS = frozenset(
    {
        ClusterSignalKind.CHAT_SCOPE_CHANGED,
        ClusterSignalKind.CHANNEL_OUTBOX_CHANGED,
        ClusterSignalKind.TASK_PROGRESS_CHANGED,
        ClusterSignalKind.TASK_QUEUE_CHANGED,
        ClusterSignalKind.NOTIFICATION_STATE_CHANGED,
        ClusterSignalKind.INBOX_CHANGED,
        ClusterSignalKind.SIDE_THREAD_CHANGED,
        ClusterSignalKind.SCHEDULE_ACTION_CHANGED,
        ClusterSignalKind.EXECUTOR_STATE_CHANGED,
        ClusterSignalKind.EXECUTOR_MONITOR_CHANGED,
        ClusterSignalKind.EVENT_STORE_SESSION_INVALIDATED,
        ClusterSignalKind.WORK_INVALIDATED,
        ClusterSignalKind.TURN_CANCEL_REQUESTED,
        ClusterSignalKind.USAGE_CHANGED,
        ClusterSignalKind.USAGE_PRICING_CHANGED,
    }
)
_MAX_DECLARATIONS = 512
# Re-read before notifying when a relevant commit raced the read, but never
# withhold a notification indefinitely; the pending re-read still follows.
_MAX_RETRIES_BEFORE_SEND = 3


@dataclass
class _Watch:
    definition: WatchDocument
    resolve: Callable[[], Awaitable[Any]]
    send: Callable[[dict[str, Any]], Awaitable[None]]
    heads: dict[str, str | None] = field(default_factory=dict)
    dependencies: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: bool = False
    action_runs_changed: bool = False
    reading: bool = False
    # Lineages changed during a read, before that read's dependencies are known.
    observed: dict[str, bool] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None


class DocumentWatches:
    """Own only live connections; authorization is rechecked for every snapshot.

    Event delivery never waits for a snapshot: events only mark affected watches
    and wake one reconciler task per watch, which this service owns and cancels
    on unwatch and close.
    """

    def __init__(self, session_factory: Any, bus: EventBus, artifact_store: Any) -> None:
        self.factory = session_factory
        self._bus = bus
        self._store = artifact_store
        self._watches: dict[tuple[str, str], _Watch] = {}
        # Every reconciler, including those of removed views still unwinding.
        self._tasks: set[asyncio.Task[None]] = set()
        # Revision payloads are immutable per (deliverable, stored rich object).
        self._declarations: OrderedDict[tuple[str, str | None], dict[str, Any]] = OrderedDict()
        bus.subscribe_all(self._event, resilient=True)

    async def watch(
        self,
        connection_id: str,
        definition: WatchDocument,
        resolve: Callable[[], Awaitable[Any]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Install a view and deliver its initial snapshot before returning."""
        key = connection_id, definition.view_id
        if key not in self._watches and (
            sum(owner == connection_id for owner, _ in self._watches) >= 32
            or len(self._watches) >= 2048
        ):
            raise ValueError("document_watch_limit")
        previous = self._watches.get(key)
        if previous is not None:
            self._cancel(previous)
        watch = _Watch(definition, resolve, send)
        # Install first: a concurrent commit can only add a redundant reconciliation.
        self._watches[key] = watch
        await self._reconcile(key, watch, initial=True)

    def unwatch(self, connection_id: str, view_id: str | None = None) -> None:
        """Remove views and cancel their reconciliation without awaiting it."""
        for key in list(self._watches):
            if key[0] == connection_id and (view_id is None or key[1] == view_id):
                self._cancel(self._watches.pop(key))

    async def close(self) -> None:
        """Stop receiving events, then cancel and join every reconciler."""
        self._bus.unsubscribe_all(self._event)
        self._watches.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _cancel(watch: _Watch) -> None:
        task = watch.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _event(self, event: Event) -> None:
        if event.type == EventType.DOCUMENT_RECONCILE:
            kind, lineage = None, None
        elif event.type == EventType.CLUSTER_SCOPE_INVALIDATED:
            kind = event.data.get("kind")
            lineage = event.data.get("scope", {}).get("lineage_id")
            if not lineage and kind in _ACCESS_NEUTRAL_KINDS:
                return
        else:
            return
        action = kind == ClusterSignalKind.ACTION_RUN_CHANGED
        for key, watch in list(self._watches.items()):
            if not lineage or lineage in watch.dependencies:
                watch.pending = True
                watch.action_runs_changed = watch.action_runs_changed or action
                self._schedule(key, watch)
            elif watch.reading:
                watch.observed[lineage] = watch.observed.get(lineage, False) or action

    def _schedule(self, key: tuple[str, str], watch: _Watch) -> None:
        if watch.task is None or watch.task.done():
            task = asyncio.create_task(
                self._background(key, watch), name=f"document-watch:{key[1]}"
            )
            watch.task = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _background(self, key: tuple[str, str], watch: _Watch) -> None:
        try:
            await self._reconcile(key, watch)
        except Exception:
            # The view keeps its last delivered heads; the next event retries.
            logger.exception(
                "Document watch reconciliation failed",
                extra={"extra_data": {"deliverable_id": watch.definition.deliverable_id}},
            )

    async def _reconcile(
        self, key: tuple[str, str], watch: _Watch, *, initial: bool = False
    ) -> None:
        async with watch.lock:
            retries = 0
            while self._watches.get(key) is watch and (initial or watch.pending):
                action = watch.action_runs_changed
                watch.pending = watch.action_runs_changed = False
                snapshot = await self._read(watch)
                if self._watches.get(key) is not watch:
                    return
                if snapshot is None:
                    await self._unavailable(key, watch)
                    return
                lineage, head_id, heads, dependencies = snapshot
                raced = [run for changed, run in watch.observed.items() if changed in dependencies]
                watch.observed.clear()
                if raced:
                    watch.pending = True
                    watch.action_runs_changed = watch.action_runs_changed or any(raced)
                if watch.pending and retries < _MAX_RETRIES_BEFORE_SEND:
                    # A relevant commit landed during the read; re-read before notifying.
                    retries += 1
                    watch.action_runs_changed = watch.action_runs_changed or action
                    continue
                retries = 0
                changed = heads != watch.heads
                watch.heads, watch.dependencies = heads, dependencies
                if initial or changed or action:
                    await watch.send(
                        {
                            "type": "document_changed",
                            "view_id": watch.definition.view_id,
                            "lineage_id": lineage,
                            "head_id": head_id,
                            "heads": heads,
                            "action_runs_changed": action,
                        }
                    )
                initial = False

    async def _read(self, watch: _Watch) -> tuple[str, str, dict[str, str | None], set[str]] | None:
        """Resolve the authorized document and its source heads; None when unavailable."""
        watch.reading = True
        watch.observed.clear()
        try:
            row = await watch.resolve()
            if row is None:
                return None
            lineage = row.lineage_id or row.deliverable_id
            heads: dict[str, str | None] = {lineage: row.deliverable_id}
            declarations = await self._data_sources(row)
            async with self.factory() as session:
                sources = await resolve_sources(
                    session,
                    declarations,
                    owner_email=row.author_email or row.owner_email,
                    agent_id=row.author_agent_id or row.owner_agent_id,
                    conversation_id=row.conversation_id,
                )
            # Pins do not follow revisions, but deletion must still revoke them.
            dependencies = {lineage}
            for name, source in sources.items():
                source_lineage = source.lineage_id or source.artifact_id
                if source_lineage not in heads or not declarations[name].get("pinned"):
                    heads[source_lineage] = source.artifact_id
                dependencies.add(source_lineage)
            return lineage, row.deliverable_id, heads, dependencies
        except (PermissionError, RichPayloadValidationError):
            return None
        finally:
            watch.reading = False

    async def _data_sources(self, row: Any) -> dict[str, Any]:
        key = row.deliverable_id, getattr(row, "rich_key", None)
        declarations = self._declarations.get(key)
        if declarations is not None:
            self._declarations.move_to_end(key)
            return declarations
        payload = row.rich_payload
        if not isinstance(payload, dict):
            await hydrate_deliverable_payload(row, self._store)
            payload = row.rich_payload or {}
        declarations = dict(payload.get("data_sources", {}))
        self._declarations[key] = declarations
        while len(self._declarations) > _MAX_DECLARATIONS:
            self._declarations.popitem(last=False)
        return declarations

    async def _unavailable(self, key: tuple[str, str], watch: _Watch) -> None:
        from cognis.core.rich_data import data_service

        service = data_service(self.factory)
        service.evict(watch.definition.deliverable_id)
        for head in watch.heads.values():
            if head and head.startswith("dlv_"):
                service.evict(head)
        del self._watches[key]
        await watch.send(
            {
                "type": "document_changed",
                "view_id": watch.definition.view_id,
                "lineage_id": "",
                "head_id": None,
                "heads": {},
                "unavailable": True,
            }
        )
