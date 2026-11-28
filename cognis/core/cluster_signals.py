"""Best-effort PostgreSQL cluster invalidation signals.

Signals contain only bounded control-plane pointers. Canonical state remains in
PostgreSQL and the configured session event store; delivery is healed by the
periodic subscribed-scope reconciliation loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import random
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from time import monotonic
from typing import Any, Protocol

from prometheus_client import Counter, Gauge, Histogram
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from cognis import json_codec as json
from cognis.core.agent_registry import SYSTEM_AGENTS
from cognis.core.events import Event, EventBus, EventType
from cognis.logging import get_logger
from cognis.providers.guardrails.events import EventStoreAuthority
from cognis.runtime_context import scoped_runtime_context
from cognis.store.models import (
    Agent,
    Conversation,
    DirectTurnRequestRow,
    ExecutorRow,
    NotificationRow,
    Session,
    StepRun,
    Task,
)
from cognis.store.work_live_invalidation import read_live_work_revision

logger = get_logger(__name__)

CHANNEL = "cognis_cluster_v1"
MAX_PAYLOAD_BYTES = 2048
MAX_PENDING_SIGNALS = 512
MAX_DEDUP_ENTRIES = 2048
MAX_RECONCILE_SCOPES = 256
MAX_RECONCILE_CONCURRENCY = 8
RECONCILE_SCOPE_TIMEOUT_SECONDS = 3.0
MAX_SIGNAL_REVISION_LENGTH = 160
MAX_DISPATCH_CONCURRENCY = 32
MAX_DISPATCH_LANES = 2048
MAX_OBSERVED_WORK_REVISIONS = 4096

CLUSTER_SIGNAL_PUBLISH_DURATION = Histogram(
    "cognis_cluster_signal_publish_duration_seconds",
    "Duration of PostgreSQL cluster signal publication.",
    ["kind", "outcome"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2),
)
CLUSTER_SIGNAL_DISPATCH_DURATION = Histogram(
    "cognis_cluster_signal_dispatch_duration_seconds",
    "Duration of local cluster signal dispatch.",
    ["kind"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)
CLUSTER_SIGNAL_QUEUE_DEPTH = Gauge(
    "cognis_cluster_signal_queue_depth",
    "Pending remote cluster signals.",
)
CLUSTER_SIGNAL_DROPPED = Counter(
    "cognis_cluster_signal_dropped_total",
    "Remote cluster signals dropped before dispatch.",
    ["reason"],
)


def _bounded_revision(revision: str | int | datetime) -> str:
    value = revision.isoformat() if isinstance(revision, datetime) else str(revision)
    if len(value) <= MAX_SIGNAL_REVISION_LENGTH:
        return value
    return f"sha256:{hashlib.sha256(value.encode()).hexdigest()}"


class ClusterSignalKind(StrEnum):
    ACTION_RUN_CHANGED = "action_run_changed"
    LINEAGE_CHANGED = "lineage_changed"
    CHAT_SCOPE_CHANGED = "chat_scope_changed"
    CHANNEL_OUTBOX_CHANGED = "channel_outbox_changed"
    TASK_PROGRESS_CHANGED = "task_progress_changed"
    TASK_QUEUE_CHANGED = "task_queue_changed"
    NOTIFICATION_STATE_CHANGED = "notification_state_changed"
    INBOX_CHANGED = "inbox_changed"
    SIDE_THREAD_CHANGED = "side_thread_changed"
    SCHEDULE_ACTION_CHANGED = "schedule_action_changed"
    EXECUTOR_STATE_CHANGED = "executor_state_changed"
    EXECUTOR_MONITOR_CHANGED = "executor_monitor_changed"
    SIDEBAR_CHANGED = "sidebar_changed"
    EVENT_STORE_SESSION_INVALIDATED = "event_store_session_invalidated"
    WORK_INVALIDATED = "work_invalidated"
    TURN_CANCEL_REQUESTED = "turn_cancel_requested"
    USAGE_CHANGED = "usage_changed"
    USAGE_PRICING_CHANGED = "usage_pricing_changed"


class ClusterEventStoreId(StrEnum):
    INTARIS = "intaris"


LINEAGE_ID_PATTERN = r"^(art|dlv)_[0-9a-f]{32}$"


class ClusterSignalScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = Field(default=None, max_length=160)
    session_id: str | None = Field(default=None, max_length=160)
    task_id: str | None = Field(default=None, max_length=160)
    schedule_id: str | None = Field(default=None, max_length=160)
    step_run_id: str | None = Field(default=None, max_length=160)
    notification_id: str | None = Field(default=None, max_length=160)
    executor_id: str | None = Field(default=None, max_length=160)
    lineage_id: str | None = Field(default=None, pattern=LINEAGE_ID_PATTERN)
    owner_token: str | None = Field(default=None, min_length=32, max_length=64)
    event_store_id: ClusterEventStoreId | None = None
    event_session_token: str | None = Field(default=None, min_length=64, max_length=64)
    work_scope_key: str | None = Field(default=None, min_length=1, max_length=320)
    work_materialized: bool | None = None
    direct_request_id: str | None = Field(default=None, min_length=1, max_length=160)


class ClusterSignal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(default=1, ge=1, le=1)
    kind: ClusterSignalKind
    origin_controller_id: str = Field(min_length=1, max_length=160)
    scope: ClusterSignalScope
    revision: str = Field(min_length=1, max_length=160)

    @model_validator(mode="after")
    def _validate_event_store_scope(self) -> ClusterSignal:
        if self.kind == ClusterSignalKind.LINEAGE_CHANGED:
            import re

            if (
                self.scope.model_dump(exclude_none=True).keys() != {"lineage_id"}
                or re.fullmatch(r"(art|dlv)_[0-9a-f]{32}|deleted", self.revision) is None
            ):
                raise ValueError("lineage_changed requires only lineage and revision")
        elif self.kind == ClusterSignalKind.ACTION_RUN_CHANGED:
            import re

            if (
                self.scope.model_dump(exclude_none=True).keys() != {"lineage_id"}
                or re.fullmatch(r"run_[0-9a-f]{32}:[a-zA-Z0-9:.+ _-]{1,80}", self.revision) is None
            ):
                raise ValueError("action_run_changed requires only lineage and run watermark")
        elif self.scope.lineage_id is not None:
            raise ValueError("lineage scope is reserved for lineage_changed")
        if self.kind in (
            ClusterSignalKind.USAGE_CHANGED,
            ClusterSignalKind.USAGE_PRICING_CHANGED,
        ) and self.scope.model_dump(exclude_none=True):
            raise ValueError("Usage wake scope must be identity-free")
        event_scope = (self.scope.event_store_id, self.scope.event_session_token)
        if self.kind == ClusterSignalKind.EVENT_STORE_SESSION_INVALIDATED:
            if any(value is None for value in event_scope):
                raise ValueError("Event-store invalidation requires store and session token")
            if any(
                (
                    self.scope.conversation_id,
                    self.scope.session_id,
                    self.scope.task_id,
                    self.scope.schedule_id,
                    self.scope.step_run_id,
                    self.scope.notification_id,
                    self.scope.executor_id,
                    self.scope.owner_token,
                    self.scope.work_scope_key,
                    self.scope.work_materialized,
                    self.scope.direct_request_id,
                )
            ):
                raise ValueError("Event-store invalidation scope must be identity-free")
        elif any(value is not None for value in event_scope):
            raise ValueError("Event-store scope is reserved for event-store invalidation")
        return self

    def encoded(self) -> str:
        payload = self.model_dump_json(exclude_none=True)
        if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("Cluster signal exceeds 2 KiB")
        return payload


class ClusterSignalTransport(Protocol):
    async def listen(self, channel: str, callback: Any) -> Any: ...

    async def publish(self, channel: str, payload: str) -> None: ...

    async def close(self) -> None: ...


class AsyncpgClusterSignalTransport:
    """Dedicated asyncpg LISTEN connection plus short-lived publishers."""

    def __init__(self, database_url: str) -> None:
        url = make_url(database_url)
        self._dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
        self._connection: Any = None
        self._publisher_connection: Any = None
        self._publisher_lock = asyncio.Lock()

    async def listen(self, channel: str, callback: Any) -> Any:
        import asyncpg  # type: ignore[import-untyped]

        await self.close()
        self._connection = await asyncpg.connect(self._dsn)

        def _received(_connection: Any, _pid: int, _channel: str, payload: str) -> None:
            callback(payload)

        await self._connection.add_listener(channel, _received)
        return self._connection

    async def publish(self, channel: str, payload: str) -> None:
        import asyncpg

        async with self._publisher_lock:
            if self._publisher_connection is None or self._publisher_connection.is_closed():
                self._publisher_connection = await asyncpg.connect(self._dsn)
            try:
                await self._publisher_connection.execute(
                    "SELECT pg_notify($1, $2)", channel, payload
                )
            except Exception:
                with contextlib.suppress(Exception):
                    await self._publisher_connection.close()
                self._publisher_connection = None
                raise

    async def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            await connection.close()
        publisher, self._publisher_connection = self._publisher_connection, None
        if publisher is not None:
            await publisher.close()


class ClusterSignalService:
    """Publish, receive, coalesce, and reconcile selective cluster invalidations."""

    def __init__(
        self,
        *,
        database_url: str,
        controller_id: str,
        session_factory: Any,
        event_bus: EventBus,
        scope_provider: Any,
        transport: ClusterSignalTransport | None = None,
        reconcile_interval_seconds: float = 15.0,
        enabled: bool = True,
        event_store: Any = None,
        owner_token_secret: str = "",
        usage_waker: Callable[[], None] | None = None,
        usage_pricing_waker: Callable[[], None] | None = None,
    ) -> None:
        self.enabled = enabled and database_url.startswith(
            ("postgresql://", "postgresql+asyncpg://")
        )
        self.controller_id = controller_id
        self._session_factory = session_factory
        self._event_bus = event_bus
        self._scope_provider = scope_provider
        self._event_store = event_store
        self._usage_waker = usage_waker
        self._usage_pricing_waker = usage_pricing_waker
        self._owner_token_secret = owner_token_secret.encode("utf-8")
        self._transport = transport or (
            AsyncpgClusterSignalTransport(database_url) if self.enabled else None
        )
        self._reconcile_interval_seconds = max(1.0, reconcile_interval_seconds)
        self._pending: asyncio.Queue[ClusterSignal] = asyncio.Queue(MAX_PENDING_SIGNALS)
        self._dedup: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._watermarks: dict[str, str] = {}
        # Per owner token: the Work revision up to which every revision was
        # delivered here (live or healed), and revisions delivered above it.
        self._work_delivered: dict[str, int] = {}
        self._work_observed: dict[str, set[int]] = {}
        self._reconcile_offset = 0
        self._listener_task: asyncio.Task[None] | None = None
        self._dispatch_task: asyncio.Task[None] | None = None
        self._dispatch_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._reconcile_task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._reconcile_now = asyncio.Event()
        self._document_reconcile_task: asyncio.Task[None] | None = None
        self._document_reconcile_requested = False

    def owner_token(self, user_email: str) -> str:
        """Return a non-reversible stable routing token for one principal."""
        if not self._owner_token_secret:
            raise RuntimeError("Cluster owner token secret is not configured")
        return hmac.new(
            self._owner_token_secret,
            user_email.strip().lower().encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def owner_token_matches(self, user_email: str, token: str) -> bool:
        return hmac.compare_digest(self.owner_token(user_email), token)

    async def start(self) -> None:
        if not self.enabled or self._listener_task is not None:
            return
        self._stopping.clear()
        self._listener_task = asyncio.create_task(
            self._listen_loop(), name="cluster-signal-listener"
        )
        self._dispatch_task = asyncio.create_task(
            self._dispatch_loop(), name="cluster-signal-dispatch"
        )
        self._reconcile_task = asyncio.create_task(
            self._reconcile_loop(), name="cluster-signal-reconcile"
        )

    async def begin_drain(self) -> None:
        self._stopping.set()

    async def stop(self) -> None:
        self._stopping.set()
        tasks = [
            task
            for task in (
                self._listener_task,
                self._dispatch_task,
                self._reconcile_task,
                self._document_reconcile_task,
            )
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._listener_task = self._dispatch_task = self._reconcile_task = None
        self._dispatch_locks.clear()
        if self._transport is not None:
            with contextlib.suppress(Exception):
                await self._transport.close()

    async def publish(
        self,
        kind: ClusterSignalKind,
        *,
        scope: ClusterSignalScope,
        revision: str | int | datetime,
    ) -> bool:
        if not self.enabled or self._transport is None:
            return True
        signal = ClusterSignal(
            kind=kind,
            origin_controller_id=self.controller_id,
            scope=scope,
            revision=_bounded_revision(revision),
        )
        payload = signal.encoded()
        started = monotonic()
        try:
            async with asyncio.timeout(2.0):
                await self._transport.publish(CHANNEL, payload)
            CLUSTER_SIGNAL_PUBLISH_DURATION.labels(kind=kind, outcome="success").observe(
                monotonic() - started
            )
            return True
        except Exception:
            CLUSTER_SIGNAL_PUBLISH_DURATION.labels(kind=kind, outcome="failure").observe(
                monotonic() - started
            )
            logger.warning(
                "cluster_signals: publish failed; reconciliation will heal",
                extra={"extra_data": {"kind": kind}},
                exc_info=True,
            )
            return False

    async def publish_task_change(self, task_id: str, *, step_run_id: str | None = None) -> None:
        """Resolve a committed task pointer and publish its authoritative watermark."""
        if not self.enabled:
            return
        async with self._session_factory() as session:
            task = await session.get(Task, task_id)
            step = await session.get(StepRun, step_run_id) if step_run_id else None
        if task is None:
            return
        await self.publish(
            ClusterSignalKind.TASK_PROGRESS_CHANGED,
            scope=ClusterSignalScope(
                conversation_id=getattr(step, "conversation_id", None),
                session_id=getattr(step, "session_id", None),
                task_id=task_id,
                step_run_id=step_run_id,
            ),
            revision=step.updated_at if step is not None else task.updated_at,
        )

    async def publish_task_edit(
        self, task_id: str, *, owner_email: str, revision: datetime
    ) -> None:
        """Tell every open window of the task owner that the task's metadata changed."""
        signal = ClusterSignal(
            kind=ClusterSignalKind.TASK_PROGRESS_CHANGED,
            origin_controller_id=self.controller_id,
            scope=ClusterSignalScope(owner_token=self.owner_token(owner_email), task_id=task_id),
            revision=_bounded_revision(revision),
        )
        # The editing controller ignores its transport echo; local windows wake
        # even when cluster transport is disabled.
        await self._emit_local(signal)
        await self.publish(signal.kind, scope=signal.scope, revision=signal.revision)

    async def publish_chat_change(
        self,
        conversation_id: str,
        *,
        session_id: str | None = None,
        revision: str | int | datetime | None = None,
    ) -> None:
        """Publish a committed conversation/session invalidation pointer."""
        if not self.enabled:
            return
        async with self._session_factory() as session:
            conversation = await session.get(Conversation, conversation_id)
        if conversation is None:
            return
        await self.publish(
            ClusterSignalKind.CHAT_SCOPE_CHANGED,
            scope=ClusterSignalScope(
                conversation_id=conversation_id,
                session_id=session_id or conversation.active_session_id,
            ),
            revision=revision or conversation.updated_at,
        )
        await self.publish(
            ClusterSignalKind.SIDEBAR_CHANGED,
            scope=ClusterSignalScope(
                conversation_id=conversation_id,
                session_id=session_id or conversation.active_session_id,
            ),
            revision=revision or conversation.updated_at,
        )

    async def publish_executor_change(self, executor_id: str) -> None:
        """Publish a committed executor state/version invalidation pointer."""
        if not self.enabled:
            return
        async with self._session_factory() as session:
            executor = (
                await session.execute(
                    select(
                        ExecutorRow.owner_email,
                        ExecutorRow.updated_at,
                        ExecutorRow.desired_config_version,
                        ExecutorRow.applied_config_version,
                    ).where(ExecutorRow.executor_id == executor_id)
                )
            ).one_or_none()
        if executor is None:
            return
        await self.publish(
            ClusterSignalKind.EXECUTOR_STATE_CHANGED,
            scope=ClusterSignalScope(
                executor_id=executor_id,
                owner_token=self.owner_token(executor.owner_email),
            ),
            revision=(
                f"{executor.updated_at.isoformat()}:"
                f"{executor.desired_config_version}:{executor.applied_config_version}"
            ),
        )

    async def publish_executor_catalog_change(self, executor_id: str, revision: str) -> bool:
        """Tell other controllers that an owned executor connection's catalog changed.

        The owning controller has already invalidated its own caches.
        """
        return await self.publish(
            ClusterSignalKind.EXECUTOR_STATE_CHANGED,
            scope=ClusterSignalScope(executor_id=executor_id),
            revision=f"catalog:{revision}",
        )

    async def publish_event_store_invalidation(
        self,
        *,
        store_id: ClusterEventStoreId,
        session_token: str,
        revision: str | int | datetime,
    ) -> bool:
        """Publish one identity-free canonical event-cache invalidation."""
        scope = ClusterSignalScope(
            event_store_id=store_id,
            event_session_token=session_token,
        )
        signal = ClusterSignal(
            kind=ClusterSignalKind.EVENT_STORE_SESSION_INVALIDATED,
            origin_controller_id=self.controller_id,
            scope=scope,
            revision=_bounded_revision(revision),
        )
        # The append-producing controller ignores its transport echo. Local
        # readers must wake even when cluster transport is disabled or fails.
        await self._emit_local(signal)
        return await self.publish(
            signal.kind,
            scope=scope,
            revision=signal.revision,
        )

    async def publish_work_invalidation(
        self,
        *,
        scope_key: str,
        user_email: str,
        revision: int,
        materialized: bool = False,
    ) -> bool:
        """Publish a durable Work revision locally and across controllers."""

        signal = ClusterSignal(
            kind=ClusterSignalKind.WORK_INVALIDATED,
            origin_controller_id=self.controller_id,
            scope=ClusterSignalScope(
                owner_token=self.owner_token(user_email),
                work_scope_key=scope_key,
                work_materialized=True if materialized else None,
            ),
            revision=str(revision),
        )
        await self._emit_local(signal)
        if not self.enabled or self._transport is None:
            return True
        try:
            async with asyncio.timeout(2.0):
                await self._transport.publish(CHANNEL, signal.encoded())
            return True
        except Exception:
            logger.warning(
                "cluster_signals: Work invalidation publish failed; reconciliation will heal",
                exc_info=True,
            )
            return False

    def receive_payload(self, payload: str) -> None:
        """Validate and enqueue an untrusted NOTIFY payload without logging it."""
        if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            return
        try:
            signal = ClusterSignal.model_validate_json(payload)
        except (ValidationError, ValueError):
            return
        if signal.origin_controller_id == self.controller_id:
            return
        if signal.kind == ClusterSignalKind.USAGE_CHANGED:
            if self._usage_waker is not None:
                self._usage_waker()
            return
        if signal.kind == ClusterSignalKind.USAGE_PRICING_CHANGED:
            if self._usage_pricing_waker is not None:
                self._usage_pricing_waker()
            return
        key = (signal.kind, signal.scope.model_dump_json(exclude_none=True), signal.revision)
        if key in self._dedup:
            self._dedup.move_to_end(key)
            return
        self._dedup[key] = None
        while len(self._dedup) > MAX_DEDUP_ENTRIES:
            self._dedup.popitem(last=False)
        try:
            self._pending.put_nowait(signal)
            CLUSTER_SIGNAL_QUEUE_DEPTH.set(self._pending.qsize())
        except asyncio.QueueFull:
            CLUSTER_SIGNAL_DROPPED.labels(reason="queue_full").inc()
            self._reconcile_now.set()
            self._request_document_reconcile()

    def _request_document_reconcile(self) -> None:
        self._document_reconcile_requested = True
        if self._listener_task is None:
            return
        if self._document_reconcile_task is None or self._document_reconcile_task.done():
            self._document_reconcile_task = asyncio.create_task(self._reconcile_documents())

    async def _reconcile_documents(self) -> None:
        while self._document_reconcile_requested and not self._stopping.is_set():
            self._document_reconcile_requested = False
            await self._event_bus.publish(Event(type=EventType.DOCUMENT_RECONCILE))

    async def reconcile_once(self) -> None:
        scopes: list[tuple[ClusterSignalScope, str | None]] = []
        work_scopes: list[tuple[ClusterSignalScope, str]] = []
        for raw in self._scope_provider():
            raw_scope = dict(raw)
            owner_email = raw_scope.pop("user_email", None)
            scope = ClusterSignalScope.model_validate(raw_scope)
            if scope.work_scope_key and isinstance(owner_email, str):
                work_scopes.append((scope, owner_email))
            else:
                scopes.append((scope, owner_email if isinstance(owner_email, str) else None))
        all_keys = {
            scope.model_dump_json(exclude_none=True)
            for scope, _owner_email in (*scopes, *work_scopes)
        }
        await self._reconcile_work_scopes(work_scopes)
        if len(scopes) > MAX_RECONCILE_SCOPES:
            start = self._reconcile_offset % len(scopes)
            end = start + MAX_RECONCILE_SCOPES
            selected = (scopes + scopes)[start:end]
            self._reconcile_offset = end % len(scopes)
        else:
            selected = scopes
            self._reconcile_offset = 0
        semaphore = asyncio.Semaphore(MAX_RECONCILE_CONCURRENCY)

        async def _read(
            scope: ClusterSignalScope, owner_email: str | None
        ) -> tuple[ClusterSignalScope, str | None, str | None]:
            async with semaphore:
                try:
                    async with asyncio.timeout(RECONCILE_SCOPE_TIMEOUT_SECONDS):
                        return scope, owner_email, await self._scope_watermark(scope, owner_email)
                except Exception:
                    return scope, owner_email, None

        results = await asyncio.gather(
            *(_read(scope, owner_email) for scope, owner_email in selected)
        )
        failed_reads = sum(watermark is None for _scope, _owner, watermark in results)
        if failed_reads:
            logger.warning(
                "cluster_signals: scope reconciliation reads failed",
                extra={"extra_data": {"failed": failed_reads, "total": len(results)}},
            )
        for scope, _owner_email, watermark in results:
            if watermark is None:
                continue
            key = scope.model_dump_json(exclude_none=True)
            previous = self._watermarks.get(key)
            if previous is None or watermark != previous:
                await self._invalidate_reconciled_event_cache(scope)
                kind = (
                    ClusterSignalKind.WORK_INVALIDATED
                    if scope.work_scope_key
                    else ClusterSignalKind.SIDEBAR_CHANGED
                    if not any(
                        (
                            scope.conversation_id,
                            scope.session_id,
                            scope.task_id,
                            scope.schedule_id,
                            scope.step_run_id,
                            scope.notification_id,
                            scope.executor_id,
                        )
                    )
                    else ClusterSignalKind.CHAT_SCOPE_CHANGED
                )
                await self._emit_local(
                    ClusterSignal(
                        kind=kind,
                        origin_controller_id="reconciliation",
                        scope=scope,
                        revision=_bounded_revision(watermark),
                    ),
                    # This watermark contains only the account's own sidebar
                    # metadata, not membership or permission state.
                    metadata_only=bool(
                        kind == ClusterSignalKind.SIDEBAR_CHANGED
                        and scope.owner_token
                        and not any(
                            (
                                scope.conversation_id,
                                scope.session_id,
                                scope.task_id,
                                scope.step_run_id,
                                scope.schedule_id,
                                scope.notification_id,
                                scope.executor_id,
                            )
                        )
                    ),
                )
            self._watermarks[key] = watermark
        self._watermarks = {
            key: value for key, value in self._watermarks.items() if key in all_keys
        }

    async def _reconcile_work_scopes(
        self, work_scopes: list[tuple[ClusterSignalScope, str]]
    ) -> None:
        """Heal only Work revisions that never reached this controller.

        The durable Work revision is owner-wide, so it advances whenever any of
        the owner's work changes. Comparing it per scope would invalidate every
        open Work view on each tick while an agent runs, although the scoped
        live signals already delivered those changes. Revisions are gap-free
        per owner, so a revision above the contiguously delivered one means a
        signal was lost (or not published), and only then are the owner's
        scopes invalidated. A newly subscribed scope is still invalidated once.
        """
        owners = {owner_email for _scope, owner_email in work_scopes}
        tokens = {owner_email: self.owner_token(owner_email) for owner_email in owners}
        semaphore = asyncio.Semaphore(MAX_RECONCILE_CONCURRENCY)

        async def _read(owner_email: str) -> tuple[str, int | None]:
            async with semaphore:
                try:
                    async with asyncio.timeout(RECONCILE_SCOPE_TIMEOUT_SECONDS):
                        async with self._session_factory() as session:
                            return owner_email, await read_live_work_revision(session, owner_email)
                except Exception:
                    return owner_email, None

        revisions = dict(await asyncio.gather(*(_read(owner) for owner in owners)))
        failed_reads = sum(revision is None for revision in revisions.values())
        if failed_reads:
            logger.warning(
                "cluster_signals: Work revision reconciliation reads failed",
                extra={"extra_data": {"failed": failed_reads, "total": len(revisions)}},
            )
        for scope, owner_email in work_scopes:
            revision = revisions[owner_email]
            if revision is None:
                continue
            key = scope.model_dump_json(exclude_none=True)
            delivered = self._work_delivered.get(tokens[owner_email])
            if key in self._watermarks and delivered is not None and revision <= delivered:
                continue
            self._watermarks[key] = str(revision)
            await self._emit_local(
                ClusterSignal(
                    kind=ClusterSignalKind.WORK_INVALIDATED,
                    origin_controller_id="reconciliation",
                    scope=scope,
                    revision=str(revision),
                )
            )
        for owner_email, revision in revisions.items():
            if revision is not None:
                self._mark_work_delivered(tokens[owner_email], revision)
        current = set(tokens.values())
        for token in set(self._work_delivered) - current:
            del self._work_delivered[token]
        for token in set(self._work_observed) - current:
            del self._work_observed[token]

    def _mark_work_delivered(self, token: str, revision: int) -> None:
        delivered = max(self._work_delivered.get(token, revision), revision)
        observed = {item for item in self._work_observed.pop(token, set()) if item > delivered}
        while delivered + 1 in observed:
            delivered += 1
            observed.remove(delivered)
        self._work_delivered[token] = delivered
        if observed:
            self._work_observed[token] = observed

    def _observe_work_revision(self, signal: ClusterSignal) -> None:
        token = signal.scope.owner_token
        if (
            signal.kind != ClusterSignalKind.WORK_INVALIDATED
            or signal.origin_controller_id == "reconciliation"
            or token is None
            or not signal.revision.isdigit()
        ):
            return
        revision = int(signal.revision)
        # Only owners with subscribed Work scopes are tracked; reconciliation
        # starts and prunes that set.
        delivered = self._work_delivered.get(token)
        if delivered is None or revision <= delivered:
            return
        observed = self._work_observed.setdefault(token, set())
        observed.add(revision)
        if len(observed) > MAX_OBSERVED_WORK_REVISIONS:
            # Unbounded gaps are healed by reconciliation instead.
            observed.clear()
            return
        self._mark_work_delivered(token, delivered)

    async def _listen_loop(self) -> None:
        assert self._transport is not None
        failures = 0
        while not self._stopping.is_set():
            try:
                connection = await self._transport.listen(CHANNEL, self.receive_payload)
                await self._event_bus.publish(Event(type=EventType.DOCUMENT_RECONCILE))
                # Indexed usage catch-up runs only after a real LISTEN connection,
                # not in subscribed-UI-scope periodic reconciliation.
                if self._usage_waker is not None:
                    self._usage_waker()
                if self._usage_pricing_waker is not None:
                    self._usage_pricing_waker()
                failures = 0
                self._reconcile_now.set()
                while not self._stopping.is_set() and not connection.is_closed():
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                failures += 1
                logger.warning(
                    "cluster_signals: listener disconnected",
                    extra={"extra_data": {"attempt": failures}},
                    exc_info=True,
                )
            if not self._stopping.is_set():
                delay = min(30.0, 0.5 * (2 ** min(failures, 6))) + random.random() * 0.25
                await asyncio.sleep(delay)

    async def _dispatch_loop(self) -> None:
        workers = [
            asyncio.create_task(
                self._dispatch_worker(),
                name=f"cluster-signal-worker:{index}",
            )
            for index in range(MAX_DISPATCH_CONCURRENCY)
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _dispatch_worker(self) -> None:
        while not self._stopping.is_set():
            signal = await self._pending.get()
            await self._dispatch_signal(signal)

    async def _dispatch_signal(self, signal: ClusterSignal) -> None:
        lane_key = self._dispatch_lane_key(signal.scope)
        lock = self._dispatch_locks.get(lane_key)
        if lock is None:
            lock = asyncio.Lock()
            self._dispatch_locks[lane_key] = lock
            while len(self._dispatch_locks) > MAX_DISPATCH_LANES:
                evicted = next(
                    (
                        key
                        for key, candidate in self._dispatch_locks.items()
                        if key != lane_key and not candidate.locked()
                    ),
                    None,
                )
                if evicted is None:
                    break
                self._dispatch_locks.pop(evicted)
        else:
            self._dispatch_locks.move_to_end(lane_key)
        started = monotonic()
        try:
            async with lock:
                await self._emit_local(signal)
        finally:
            CLUSTER_SIGNAL_DISPATCH_DURATION.labels(kind=signal.kind).observe(monotonic() - started)
            self._pending.task_done()
            CLUSTER_SIGNAL_QUEUE_DEPTH.set(self._pending.qsize())

    @staticmethod
    def _dispatch_lane_key(scope: ClusterSignalScope) -> str:
        if scope.conversation_id:
            return f"conversation:{scope.conversation_id}"
        if scope.task_id:
            return f"task:{scope.task_id}"
        if scope.notification_id:
            return f"notification:{scope.notification_id}"
        if scope.event_session_token:
            return f"event:{scope.event_session_token}"
        if scope.work_scope_key:
            return f"work:{scope.work_scope_key}"
        return scope.model_dump_json(exclude_none=True)

    async def _reconcile_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(
                    self._reconcile_now.wait(), timeout=self._reconcile_interval_seconds
                )
                self._reconcile_now.clear()
            except TimeoutError:
                pass
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("cluster_signals: reconciliation failed", exc_info=True)

    async def _emit_local(self, signal: ClusterSignal, *, metadata_only: bool = False) -> None:
        self._observe_work_revision(signal)
        await self._event_bus.publish(
            Event(
                type=EventType.CLUSTER_SCOPE_INVALIDATED,
                data={
                    "kind": signal.kind,
                    "scope": signal.scope.model_dump(exclude_none=True),
                    "revision": signal.revision,
                    **({"metadata_only": True} if metadata_only else {}),
                },
            )
        )

    async def _scope_watermark(
        self, scope: ClusterSignalScope, owner_email: str | None = None
    ) -> str:
        values: list[str] = []
        event_store_read: tuple[str, str, str, str] | None = None
        async with self._session_factory() as session:
            if owner_email and not any(
                (
                    scope.conversation_id,
                    scope.session_id,
                    scope.task_id,
                    scope.schedule_id,
                    scope.step_run_id,
                    scope.notification_id,
                    scope.executor_id,
                )
            ):
                sidebar_mark = await session.execute(
                    select(
                        func.max(Conversation.updated_at),
                        func.count(Conversation.conversation_id),
                    ).where(Conversation.user_email == owner_email)
                )
                executor_mark = await session.execute(
                    select(
                        func.max(ExecutorRow.updated_at),
                        func.count(ExecutorRow.executor_id),
                    ).where(ExecutorRow.owner_email == owner_email)
                )
                values.extend(str(value or "") for value in sidebar_mark.one())
                values.extend(str(value or "") for value in executor_mark.one())
            if scope.conversation_id:
                conversation = await session.get(Conversation, scope.conversation_id)
                if conversation is not None:
                    values.extend(
                        [
                            conversation.updated_at.isoformat(),
                            str(conversation.active_executor_generation),
                            str(conversation.active_session_id or ""),
                        ]
                    )
                notification_mark = await session.execute(
                    select(
                        func.max(NotificationRow.created_at),
                        func.max(NotificationRow.resolved_at),
                        func.count(NotificationRow.notification_id),
                    ).where(NotificationRow.conversation_id == scope.conversation_id)
                )
                values.extend(str(value or "") for value in notification_mark.one())
                direct_turn_mark = await session.execute(
                    select(
                        func.max(DirectTurnRequestRow.updated_at),
                        func.count(DirectTurnRequestRow.request_id),
                    ).where(DirectTurnRequestRow.conversation_id == scope.conversation_id)
                )
                values.extend(str(value or "") for value in direct_turn_mark.one())
            if scope.task_id:
                task = await session.get(Task, scope.task_id)
                if task is not None:
                    values.extend(
                        [
                            task.updated_at.isoformat(),
                            task.status,
                            str(task.active_executor_generation),
                        ]
                    )
            if scope.step_run_id:
                step = await session.get(StepRun, scope.step_run_id)
                if step is not None:
                    values.extend([step.updated_at.isoformat(), step.status])
            if scope.session_id and self._event_store is not None:
                session_row = await session.get(Session, scope.session_id)
                event_store_session_id = (
                    session_row.intaris_session_id if session_row is not None else None
                )
                if event_store_session_id:
                    agent = await session.get(Agent, session_row.agent_id)
                    system_agent = SYSTEM_AGENTS.get(session_row.agent_id)
                    agent_owner_email = (
                        agent.owner_email
                        if agent is not None
                        else system_agent.owner_email
                        if system_agent is not None
                        else None
                    )
                    if agent_owner_email is None:
                        raise RuntimeError("Session agent is unavailable for event-store read")
                    event_store_read = (
                        event_store_session_id,
                        session_row.user_email,
                        session_row.agent_id,
                        agent_owner_email,
                    )
        if event_store_read is not None:
            event_store_session_id, user_email, agent_id, agent_owner_email = event_store_read
            with scoped_runtime_context(
                user_email=user_email,
                agent_id=agent_id,
                agent_owner_email=agent_owner_email,
            ):
                event_store = self._event_store
                bind = getattr(event_store, "bind", None)
                if callable(bind):
                    event_store = bind(
                        EventStoreAuthority(
                            user_email=user_email,
                            agent_id=agent_id,
                            agent_owner_email=agent_owner_email,
                        )
                    )
                watermark = await event_store.read_authoritative_session_high_watermark(
                    session_id=event_store_session_id
                )
            values.append(f"event_store:{watermark.last_seq}")
        return json.dumps(values, separators=(",", ":"))

    async def _invalidate_reconciled_event_cache(self, scope: ClusterSignalScope) -> None:
        if scope.session_id is None or self._event_store is None:
            return
        async with self._session_factory() as session:
            session_row = await session.get(Session, scope.session_id)
        if session_row is None or not session_row.intaris_session_id:
            return
        await self._event_store.invalidate_session(
            ClusterEventStoreId.INTARIS,
            session_row.intaris_session_id,
            source="cluster_signal",
        )
