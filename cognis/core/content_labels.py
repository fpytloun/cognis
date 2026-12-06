"""Labels of whole documents, set by people and agents with write access.

A label set belongs to a document lineage (every revision). Keys are lowercase
identifiers, values short strings. A replacement names the version it was based
on; the version is a digest of the label set, so a concurrent change of the
labels is detected without a separate counter.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.store.content_liveness import deliverable_row_is_readable
from cognis.store.document_locks import lock_document_lineages
from cognis.store.models import ArtifactRecordRow, ContentAccessRow, ContentLabelRow, DeliverableRow

LabelKind = Literal["artifact", "deliverable"]

MAX_LABELS = 32
MAX_VALUE_LENGTH = 256
LABEL_KEY_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
_KEY = re.compile(LABEL_KEY_PATTERN)

# One JSON schema for the API model and the agent tools.
LABELS_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "maxProperties": MAX_LABELS,
    "additionalProperties": {"type": "string", "maxLength": MAX_VALUE_LENGTH},
}


class LabelError(Exception):
    """A label request that the caller can correct or that conflicts with a newer set."""

    def __init__(self, status: int, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True, slots=True)
class LabelSet:
    """The labels of one document and the version a replacement must name."""

    labels: dict[str, str]
    version: str

    def as_dict(self) -> dict[str, Any]:
        """Return the stable JSON shape returned to agents and the API."""
        return {"labels": self.labels, "labels_version": self.version}


def labels_version(labels: Mapping[str, str]) -> str:
    """Digest of a label set; equal sets have equal versions."""
    canonical = json.dumps(dict(sorted(labels.items())), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


EMPTY_LABELS_VERSION = labels_version({})


def validate_labels(value: Any) -> dict[str, str]:
    """Return a valid label map or raise ``invalid_labels`` naming the first problem."""
    if not isinstance(value, Mapping):
        raise LabelError(400, "invalid_labels", "labels must be an object of key to text value.")
    if len(value) > MAX_LABELS:
        raise LabelError(400, "invalid_labels", f"A document has at most {MAX_LABELS} labels.")
    labels: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise LabelError(
                400,
                "invalid_labels",
                "Label keys start with a lowercase letter and use only a-z, 0-9, '_', '.' "
                "and '-', at most 64 characters.",
                path=f"$.labels.{key}",
            )
        if not isinstance(item, str) or len(item) > MAX_VALUE_LENGTH:
            raise LabelError(
                400,
                "invalid_labels",
                f"Label values are text of at most {MAX_VALUE_LENGTH} characters.",
                path=f"$.labels.{key}",
            )
        labels[key] = item
    return labels


def label_kind(content_ref: str) -> LabelKind:
    """Deliverable IDs (and their mirror artifacts) label the deliverable document."""
    return "deliverable" if content_ref.startswith("dlv_") else "artifact"


async def document_labels(
    session: AsyncSession, kind: LabelKind, lineage_ids: Iterable[str]
) -> dict[str, dict[str, str]]:
    """Labels per lineage; lineages without labels are absent."""
    wanted = sorted(set(lineage_ids))
    found: dict[str, dict[str, str]] = {}
    if not wanted:
        return found
    result = await session.execute(
        sa.select(ContentLabelRow.lineage_id, ContentLabelRow.key, ContentLabelRow.value).where(
            ContentLabelRow.kind == kind, ContentLabelRow.lineage_id.in_(wanted)
        )
    )
    for lineage_id, key, value in result.tuples():
        found.setdefault(lineage_id, {})[key] = value
    return {lineage: dict(sorted(labels.items())) for lineage, labels in found.items()}


async def last_accessed(
    session: AsyncSession, kind: LabelKind, lineage_ids: Iterable[str]
) -> dict[str, datetime]:
    """Recorded last access per lineage; never-opened lineages are absent."""
    wanted = sorted(set(lineage_ids))
    if not wanted:
        return {}
    result = await session.execute(
        sa.select(ContentAccessRow.lineage_id, ContentAccessRow.last_accessed_at).where(
            ContentAccessRow.kind == kind, ContentAccessRow.lineage_id.in_(wanted)
        )
    )
    return {
        lineage: value.replace(tzinfo=UTC) if value.tzinfo is None else value
        for lineage, value in result.tuples()
    }


def _lineage_of(row: ArtifactRecordRow | DeliverableRow) -> str:
    if isinstance(row, DeliverableRow):
        return row.lineage_id or row.deliverable_id
    return row.lineage_id or row.artifact_id


async def agent_label_target(
    session: AsyncSession,
    content_ref: str,
    *,
    user_email: str,
    agent_id: str,
    conversation_id: str | None,
    session_id: str | None,
) -> tuple[LabelKind, str]:
    """Return the document an agent may label: the same write rule as a new revision."""
    from cognis.core.artifact_access import (
        artifact_row_unavailable,
        content_access_denial,
        content_read_predicate,
    )

    kind = label_kind(content_ref)
    model: Any = DeliverableRow if kind == "deliverable" else ArtifactRecordRow
    key = model.deliverable_id if kind == "deliverable" else model.artifact_id
    row = await session.get(model, content_ref)
    not_found = LabelError(
        404, "labels_not_found", "The document was not found or is not accessible."
    )
    if row is None:
        raise not_found
    # Lock before checking, like revision writes, so a concurrent revocation or
    # expiry either commits first and is seen, or waits for this write.
    await _lock(session, kind, _lineage_of(row))
    row = await session.get(model, content_ref, populate_existing=True)
    if (
        row is None
        or (kind == "artifact" and artifact_row_unavailable(row))
        or (kind == "deliverable" and not deliverable_row_is_readable(row))
    ):
        raise not_found
    predicate = await content_read_predicate(
        session,
        owner_email=user_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
        model=model,
        access="write",
    )
    if not await session.scalar(sa.select(sa.literal(True)).where(key == content_ref, predicate)):
        denial = await content_access_denial(
            session,
            content_ref,
            user_email=user_email,
            agent_id=agent_id,
            conversation_id=conversation_id,
            session_id=session_id,
            access="write",
        )
        if denial is not None:
            raise LabelError(403, "labels_access_denied", denial)
        raise not_found
    return kind, _lineage_of(row)


async def person_label_target(
    session: AsyncSession, email: str, kind: LabelKind, ref: str
) -> tuple[str, bool]:
    """Return the lineage and whether the person may change its labels.

    Raises ``not_found`` when the person cannot read the document. Changing labels
    needs the same write access as revising it: the owner, with write access to
    the document's project.
    """
    from cognis.core.artifact_access import artifact_row_unavailable
    from cognis.core.content_projects import human_may_access_project_content
    from cognis.store.document_people import person_may_read_document

    model: Any = DeliverableRow if kind == "deliverable" else ArtifactRecordRow
    row = await session.get(model, ref)
    if row is None:
        raise LabelError(404, "not_found", "Document not found")
    await _lock(session, kind, _lineage_of(row))
    row = await session.get(model, ref, populate_existing=True)
    if (
        row is None
        or (kind == "artifact" and artifact_row_unavailable(row))
        or (kind == "deliverable" and not deliverable_row_is_readable(row))
        or not await person_may_read_document(session, row, email)
    ):
        raise LabelError(404, "not_found", "Document not found")
    writable = row.owner_email == email and (
        not row.project_id
        or await human_may_access_project_content(
            session, project_id=row.project_id, user_email=email, access="write"
        )
    )
    return _lineage_of(row), writable


async def _lock(session: AsyncSession, kind: LabelKind, lineage_id: str) -> None:
    await lock_document_lineages(
        session, DeliverableRow if kind == "deliverable" else ArtifactRecordRow, [lineage_id]
    )


async def _write(
    session: AsyncSession,
    kind: LabelKind,
    lineage_id: str,
    labels: Mapping[str, str],
    *,
    email: str | None,
    agent_id: str | None,
    replace: bool,
) -> LabelSet:
    current = (await document_labels(session, kind, [lineage_id])).get(lineage_id, {})
    target = dict(labels) if replace else {**current, **labels}
    if len(target) > MAX_LABELS:
        raise LabelError(
            400, "invalid_labels", f"A document has at most {MAX_LABELS} labels.", path="$.labels"
        )
    now = datetime.now(UTC)
    removed = [key for key in current if key not in target]
    changed = {key: value for key, value in target.items() if current.get(key) != value}
    if removed or changed:
        await session.execute(
            sa.delete(ContentLabelRow).where(
                ContentLabelRow.kind == kind,
                ContentLabelRow.lineage_id == lineage_id,
                ContentLabelRow.key.in_([*removed, *changed]),
            )
        )
    if changed:
        await session.execute(
            sa.insert(ContentLabelRow),
            [
                {
                    "kind": kind,
                    "lineage_id": lineage_id,
                    "key": key,
                    "value": value,
                    "set_by_email": email,
                    "set_by_agent_id": agent_id,
                    "set_at": now,
                }
                for key, value in sorted(changed.items())
            ],
        )
    result = dict(sorted(target.items()))
    return LabelSet(result, labels_version(result))


async def replace_labels(
    session: AsyncSession,
    kind: LabelKind,
    lineage_id: str,
    labels: Mapping[str, str],
    *,
    expected_version: str,
    email: str | None,
    agent_id: str | None,
) -> LabelSet:
    """Replace the whole label set if it is still at ``expected_version``; caller commits.

    The caller has locked the lineage and authorized the write under that lock
    (``agent_label_target``/``person_label_target``); locking again is a no-op, so
    two replacements cannot both pass the check.
    """
    await _lock(session, kind, lineage_id)
    current = (await document_labels(session, kind, [lineage_id])).get(lineage_id, {})
    version = labels_version(current)
    if version != expected_version:
        raise LabelError(
            409,
            "labels_version_conflict",
            "The labels changed since they were read; read them again and reapply the change.",
            labels=current,
            labels_version=version,
        )
    return await _write(
        session, kind, lineage_id, labels, email=email, agent_id=agent_id, replace=True
    )


async def merge_labels(
    session: AsyncSession,
    kind: LabelKind,
    lineage_id: str,
    labels: Mapping[str, str],
    *,
    email: str | None,
    agent_id: str | None,
) -> LabelSet:
    """Set the given keys, keeping the other labels; used inside a document write."""
    await _lock(session, kind, lineage_id)
    return await _write(
        session, kind, lineage_id, labels, email=email, agent_id=agent_id, replace=False
    )
