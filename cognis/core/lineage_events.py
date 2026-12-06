"""Commit-owned content pointers. No payloads and no polling."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import InstanceState, Session, SessionTransaction

from cognis.core.cluster_signals import (
    CHANNEL,
    LINEAGE_ID_PATTERN,
    ClusterSignal,
    ClusterSignalKind,
    ClusterSignalScope,
)
from cognis.core.events import Event, EventBus, EventType
from cognis.store.content_liveness import artifact_row_is_live
from cognis.store.models import DELIVERABLE_LIVE_STATUSES, ArtifactRecordRow, DeliverableRow

logger = logging.getLogger(__name__)

_DOCUMENT_LINEAGE = re.compile(LINEAGE_ID_PATTERN)


class LineageEvents:
    """Local after-commit delivery, with PostgreSQL notify in the same transaction."""

    def __init__(self, bus: EventBus, controller_id: str) -> None:
        self.bus = bus
        self.controller_id = controller_id
        self._tasks: set[asyncio.Task[None]] = set()

    async def publish(self, pointers: dict[str, str]) -> None:
        """Deliver committed pointers to this controller's local subscribers.

        ``committed_here`` marks the one delivery of a commit on the controller
        that committed it; other controllers receive the same pointer without
        it, through PostgreSQL notify.
        """
        for lineage, head in pointers.items():
            await self.bus.publish(
                Event(
                    type=EventType.CLUSTER_SCOPE_INVALIDATED,
                    data={
                        "kind": ClusterSignalKind.LINEAGE_CHANGED,
                        "scope": {"lineage_id": lineage},
                        "revision": head,
                        "committed_here": True,
                    },
                )
            )

    def committed(self, pointers: dict[str, str]) -> None:
        """Schedule local delivery only after the owning write transaction commits."""
        task = asyncio.create_task(self.publish(pointers), name="lineage-after-commit")
        self._tasks.add(task)
        task.add_done_callback(self._settled)

    def _settled(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("Lineage event delivery failed", exc_info=task.exception())

    async def close(self) -> None:
        """Drain deliveries started by completed transactions."""
        await asyncio.gather(*self._tasks)


@event.listens_for(Session, "before_flush")
def _capture(session: Session, _context: Any, _instances: Any) -> None:
    if "lineage_events" not in session.info:
        return
    pointers = session.info.setdefault("lineage_pointers", {})
    for row in (*session.new, *session.dirty, *session.deleted):
        if not isinstance(row, (ArtifactRecordRow, DeliverableRow)):
            continue
        state = inspect(row)
        assert isinstance(state, InstanceState)
        if (
            row not in session.new
            and row not in session.deleted
            and not any(
                state.attrs[name].history.has_changes()
                for name in ("status", "lineage_id")
                if name in state.attrs
            )
        ):
            continue
        identifier = row.artifact_id if isinstance(row, ArtifactRecordRow) else row.deliverable_id
        lineage = row.lineage_id or identifier
        # Tool outputs, uploads, images and other non-document records share the
        # artifact table but have no revision lineage that views can watch.
        if not _DOCUMENT_LINEAGE.fullmatch(lineage):
            continue
        if isinstance(row, ArtifactRecordRow):
            # A new row without an explicit status gets the live column default at insert.
            live = (
                row.deleted_at is None
                if row.status is None and row in session.new
                else artifact_row_is_live(row)
            )
        else:
            live = (
                row.status is None and row in session.new
            ) or row.status in DELIVERABLE_LIVE_STATUSES
        pointers[lineage] = identifier if live and row not in session.deleted else "deleted"


@event.listens_for(Session, "after_transaction_create")
def _savepoint_started(session: Session, transaction: SessionTransaction) -> None:
    if transaction.nested and "lineage_events" in session.info:
        # Inner rollback must preserve pointers already pending in the outer transaction.
        session.info.setdefault("lineage_savepoints", {})[transaction] = dict(
            session.info.get("lineage_pointers", {})
        )


@event.listens_for(Session, "before_commit")
def _notify(session: Session) -> None:
    service = session.info.get("lineage_events")
    if service is None or session.in_nested_transaction():
        return
    session.flush()
    if session.bind is None or session.bind.dialect.name != "postgresql":
        return
    for lineage, head in session.info.get("lineage_pointers", {}).items():
        signal = ClusterSignal(
            kind=ClusterSignalKind.LINEAGE_CHANGED,
            origin_controller_id=service.controller_id,
            scope=ClusterSignalScope(lineage_id=lineage),
            revision=head,
        )
        session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {
                "channel": CHANNEL,
                "payload": signal.encoded(),
            },
        )


@event.listens_for(Session, "after_commit")
def _committed(session: Session) -> None:
    if session.in_nested_transaction():
        session.info.get("lineage_savepoints", {}).pop(session.get_nested_transaction(), None)
        return
    session.info.pop("lineage_savepoints", None)
    pointers = session.info.pop("lineage_pointers", {})
    service = session.info.get("lineage_events")
    if service and pointers:
        service.committed(pointers)


@event.listens_for(Session, "after_rollback")
def _rolled_back(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop("lineage_savepoints", None)
    session.info.pop("lineage_pointers", None)


@event.listens_for(Session, "after_soft_rollback")
def _savepoint_rolled_back(session: Session, transaction: SessionTransaction) -> None:
    if transaction.nested and "lineage_events" in session.info:
        session.info["lineage_pointers"] = session.info.get("lineage_savepoints", {}).pop(
            transaction, {}
        )
