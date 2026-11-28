"""Process-owned cache of executor tool catalogs for deterministic workflow steps.

A deterministic ``tool_call`` step on an executor or MCP tool read the
executor's catalog on every step and run, a cross-controller round trip when
another controller owns the executor connection. This cache keeps the catalog
per physical connection on the requesting controller, under the same contract as
the owner's own catalog cache: only catalogs the executor promises to announce
changes of are kept.

Invalidation:

* entries belong to one connection object and its lease owner and epoch; a
  reconnect or ownership change selects another connection and misses;
* catalog changes on the owning connection (``executor.tools_changed``,
  reconfiguration, MCP recovery) invalidate locally and are published as
  ``EXECUTOR_STATE_CHANGED`` so other controllers drop their entries too;
* every ``EXECUTOR_STATE_CHANGED`` signal invalidates that executor;
* a registry rebuild after a stale tool contract invalidates the executor;
* entries expire after a bounded TTL and the cache is LRU-bounded.

Only the executor-level catalog is cached. Everything user-, agent- or
credential-dependent (filters, MCP credential bindings, Intaris MCP tools,
executor selection, eligibility, authorization) is resolved per call.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import weakref
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from time import monotonic
from typing import Any

from cognis.core.events import Event, EventBus, EventType

logger = logging.getLogger(__name__)

CatalogChangePublisher = Callable[[str, str], Coroutine[Any, Any, Any]]


@dataclass(frozen=True, slots=True)
class _Key:
    executor_id: str
    owner_id: str | None
    epoch: int | None


@dataclass(slots=True)
class _Entry:
    connection: weakref.ref[Any]
    generation: int
    expires_at: float
    catalog: list[dict[str, Any]]


def _key(executor_id: str, connection: Any) -> _Key:
    owner = getattr(connection, "owner_id", None)
    epoch = getattr(connection, "epoch", None)
    return _Key(
        executor_id=executor_id,
        owner_id=owner if isinstance(owner, str) else None,
        epoch=epoch if isinstance(epoch, int) else None,
    )


class ExecutorCatalogCache:
    """Bounded LRU+TTL cache of notification-backed executor catalogs, per connection."""

    def __init__(
        self,
        *,
        event_bus: EventBus | None = None,
        max_entries: int = 128,
        ttl_seconds: float = 300.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._event_bus = event_bus
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._entries: OrderedDict[_Key, _Entry] = OrderedDict()
        # Bumped on every invalidation; a catalog read under an older generation
        # is never stored, even if its put raced with the invalidation.
        self._generations: dict[str, int] = {}
        self._publisher: CatalogChangePublisher | None = None
        self._publishes: set[asyncio.Task[Any]] = set()
        self._subscribed = False

    def start(self) -> None:
        """Subscribe to executor invalidation signals."""
        if self._event_bus is not None and not self._subscribed:
            self._event_bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, self._on_signal)
            self._subscribed = True

    def attach_catalog_publisher(self, publisher: CatalogChangePublisher) -> None:
        """Set how local catalog changes reach other controllers."""
        self._publisher = publisher

    async def close(self) -> None:
        """Stop listening, cancel and join pending publishes and drop all entries."""
        if self._event_bus is not None and self._subscribed:
            self._event_bus.unsubscribe(EventType.CLUSTER_SCOPE_INVALIDATED, self._on_signal)
            self._subscribed = False
        self._publisher = None
        tasks = list(self._publishes)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._entries.clear()

    def generation(self, executor_id: str) -> int:
        """Current invalidation generation; read it before reading a catalog."""
        return self._generations.get(executor_id, 0)

    def get(self, executor_id: str, connection: Any) -> list[dict[str, Any]] | None:
        """Return a private copy of the cached catalog of this exact connection."""
        key = _key(executor_id, connection)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if (
            entry.connection() is not connection
            or entry.generation != self.generation(executor_id)
            or entry.expires_at <= self._clock()
        ):
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return copy.deepcopy(entry.catalog)

    def put(
        self,
        executor_id: str,
        connection: Any,
        catalog: list[dict[str, Any]],
        generation: int,
    ) -> None:
        """Store a catalog read while ``generation`` was current."""
        if generation != self.generation(executor_id):
            return
        key = _key(executor_id, connection)
        self._entries[key] = _Entry(
            connection=weakref.ref(connection),
            generation=generation,
            expires_at=self._clock() + self._ttl_seconds,
            catalog=copy.deepcopy(catalog),
        )
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def invalidate_executor(self, executor_id: str) -> None:
        """Drop every entry of one executor and fence in-flight reads."""
        self._generations[executor_id] = self.generation(executor_id) + 1
        for key in [key for key in self._entries if key.executor_id == executor_id]:
            del self._entries[key]

    def executor_catalog_changed(self, executor_id: str, revision: str) -> None:
        """Handle a catalog change on a connection this controller owns.

        Called synchronously by the connection; invalidates here at once and
        publishes the change for the other controllers.
        """
        self.invalidate_executor(executor_id)
        if self._publisher is None:
            return
        task = asyncio.get_running_loop().create_task(
            self._publisher(executor_id, revision),
            name=f"executor-catalog-change-{executor_id}",
        )
        self._publishes.add(task)
        task.add_done_callback(self._publish_done)

    def _publish_done(self, task: asyncio.Task[Any]) -> None:
        self._publishes.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "executor_catalog_cache: catalog change publish failed",
                exc_info=task.exception(),
            )

    async def _on_signal(self, event: Event) -> None:
        from cognis.core.cluster_signals import ClusterSignalKind

        if event.data.get("kind") != ClusterSignalKind.EXECUTOR_STATE_CHANGED:
            return
        scope = event.data.get("scope")
        executor_id = scope.get("executor_id") if isinstance(scope, dict) else None
        if isinstance(executor_id, str) and executor_id:
            self.invalidate_executor(executor_id)
