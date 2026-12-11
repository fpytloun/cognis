"""References that exist only inside stored deliverable payloads.

Rich media, the document icon, custom HTML sources, data sources, purpose
declarations, artifact and document URLs in markdown, file IDs used as markdown
image destinations, and literal IDs in inline action definitions are resolved
from a revision's stored payload at view time.
They are extracted into ``content_references`` in the transaction that writes the
revision (:func:`record_deliverable_references`) and, for revisions written
earlier or by an older extractor, by :func:`index_pending_references`.
``deliverables.references_version`` records which extractor indexed a revision;
the in-use check runs only when every referrer revision is indexed with the
current extractor (:func:`references_ready`), so a revision written by an older
replica during a rolling upgrade is indexed before anything it uses can go.

References that already have a relational column (knowledgebases, step runs,
schedules, jobs, chat attachments, feedback subjects, action inputs, workflow
definitions) are not copied here; ``cognis.core.content_dependencies`` queries
them where they live. Chat attachments made before ``chat_attachments`` existed
(migration 209) are only in the chat history; files wait for the chat
attachments backfill (:func:`chat_attachments_recorded`).
"""

from __future__ import annotations

import base64
import re
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession

from cognis import json_codec as json
from cognis.core.markdown_attachments import markdown_image_artifact_refs
from cognis.logging import get_logger
from cognis.models.deliverable import RichPayloadValidationError
from cognis.store.content_trash_schema import CHAT_ATTACHMENTS_BACKFILLED_KEY
from cognis.store.document_locks import hold_content
from cognis.store.models import (
    CONTENT_TRASHED_STATUS,
    DELIVERABLE_LIVE_STATUSES,
    SUPERSEDED_DRAFT_STATUS,
    ArtifactRecordRow,
    ContentReferenceRow,
    DeliverableRow,
    Setting,
    VideoJobRow,
)

logger = get_logger(__name__)

# Bump when extraction changes; every referrer revision is then indexed again
# before any delete or purge runs. 2: document API URLs inside markdown and HTML.
# 3: markdown images whose destination is a bare file ID (``![alt](art_...)``).
EXTRACTOR_VERSION = 3

# Revisions whose references protect their targets: every live revision, rejected
# step outputs and replaced drafts (readable history; a replaced draft keeps its
# payload until the Trash sweep releases it) and trashed revisions until purged.
REFERRER_STATUSES = (
    *DELIVERABLE_LIVE_STATUSES,
    "rejected",
    SUPERSEDED_DRAFT_STATUS,
    CONTENT_TRASHED_STATUS,
)

MEDIA = "media"
ICON = "icon"
CUSTOM_SOURCE = "custom_source"
CUSTOM_ASSET = "custom_asset"
DATA_PINNED = "data_pinned"
DATA_FOLLOW = "data_follow"
DATA_BASE = "data_base"
PURPOSE = "purpose"
URL_EMBED = "url_embed"
URL_LINK = "url_link"
WORKFLOW_ARG = "workflow_arg"

# Plain links are reported as links that will break, never block (decision Q15).
WARNING_KINDS = frozenset({URL_LINK})
# Data sources read their lineage through the declared ID: a declared lineage root
# may go once its lineage has another revision, a declared later revision may not.
ROOT_OPTIONAL_KINDS = frozenset({DATA_FOLLOW, DATA_BASE})

# Every field of the Rich payload contract (the write_deliverable schema, with the
# media, custom block, data source and icon models inlined) whose name suggests a
# reference, and how the extractor reads it. tests/unit/test_content_references.py
# fails for such a field that is in neither map, so a new reference field cannot
# ship unindexed. Independently, every string anywhere in a payload is scanned for
# content URLs, and every string under ``actions`` for literal content IDs.
REFERENCE_FIELDS: dict[str, str] = {
    "media": "authorized into media_manifest; indexed from the manifest (media, icon)",
    "ref": "media declaration alias; indexed from media_manifest",
    "artifact_id": "media declaration alias; indexed from media_manifest",
    "content_ref": "media declaration alias; indexed from media_manifest",
    "icon": "viewer identity icon image; indexed from media_manifest (icon)",
    "source_artifact": "custom block HTML source (custom_source)",
    "data_sources": "data source declarations (data_follow, data_pinned, data_base)",
    "artifact": "data source lineage declaration (data_follow, data_base)",
    "pinned": "data source pinned revision (data_pinned)",
    "image_purpose": "owner artifacts of that purpose (purpose)",
    "document_purpose": "owner artifacts of that purpose (purpose)",
    "actions": "inline action definitions: literal IDs (workflow_arg) and URLs",
    "workflow": "inline action workflow: literal IDs (workflow_arg)",
    "tool_call": "inline action workflow step: literal IDs (workflow_arg)",
    "args": "inline action tool arguments: literal IDs and $artifact refs (workflow_arg)",
    "href": "URL: artifact and document links (url_link)",
    "link": "URL: artifact and document links (url_link)",
    "source_url": "URL: provenance link (url_link)",
    "assets": (
        "asset records: their content URLs (url_embed for url/src, else url_link); "
        "custom block assets: name to exact revision (custom_asset)"
    ),
}
NON_REFERENCE_FIELDS: dict[str, str] = {
    "sources": "citation records: text and external URLs (URLs are scanned anyway)",
    "source_ids": "IDs of document-level citation records",
    "source": "Mermaid diagram source text",
    "revision_source": "name of a workflow step, not content",
    "photos": "row column holding photo IDs granted through image_purpose",
    "documents": "row column holding document IDs granted through document_purpose",
    "max_files": "action file input limit",
    "redact_args": "inline action option, not content",
    "require_deliverable": "inline action step option, not content",
    "links": "custom block option: bare hosts cognis.openLink may open, not content",
}

# Content IDs: a prefix and 32 hex digits, or 24 for generated chat message files.
_ID = r"[a-z]{2,12}(?:_[a-z]{2,12})?_[0-9a-f]{24,32}"
_ID_RE = re.compile(rf"(?<![A-Za-z0-9_]){_ID}(?![0-9a-f])")
_SEGMENT = r"[A-Za-z0-9_.~%-]+"
# (pattern, target shape) for every route that serves stored content by reference.
_API_URLS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"/api/v1/artifacts/latest/(?P<id>{_ID})/"), "latest"),
    (
        re.compile(rf"/api/v1/artifacts/(?:content|view)/(?P<ns>{_SEGMENT})/(?P<obj>{_SEGMENT})/"),
        "object",
    ),
    (
        re.compile(r"/api/v1/artifacts/virtual/deliverables/(?:view/)?(?P<id>dlv_[0-9a-f]{32})/"),
        "exact",
    ),
    (re.compile(rf"/api/v1/artifacts/(?P<id>{_ID})/(?:bytes|signed-url|text-preview)"), "exact"),
    (re.compile(r"/api/v1/deliverables/(?P<id>dlv_[0-9a-f]{32})(?![0-9A-Za-z_])"), "exact"),
    (re.compile(r"/api/v1/library/deliverables/(?P<id>dlv_[0-9a-f]{32})/"), "exact"),
    (re.compile(rf"/library/(?:deliverable|artifact)/(?P<id>{_ID})"), "exact"),
    # A private document link opens the newest revision.
    (re.compile(rf"/d/(?P<id>{_ID})(?![0-9a-f])"), "latest"),
)
# Public /s/ links: a signed token encodes its document (artifact links follow the head,
# deliverable links name one revision); short comment-link tokens name no document.
_PUBLIC_LINK = re.compile(r"/s/(?P<token>[A-Za-z0-9_-]{24,})")
_SIGNED_TOKEN_ID = re.compile(r"(art_[0-9a-f]{32}|dlv_[0-9a-f]{32})\.")
_MD_IMAGE = re.compile(r"!\[[^\]\n]*\]\(\s*<?([^)\s>]+)")
_MD_IMAGE_REF = re.compile(r"!\[([^\]\n]*)\](?:\[([^\]\n]*)\])?(?!\()")
_MD_REF_DEF = re.compile(r"^[ \t]{0,3}\[([^\]\n]+)\]:[ \t]*<?(\S+?)>?(?=\s|$)", re.MULTILINE)
_HTML_EMBED = re.compile(
    r"<(?:img|iframe|video|audio|source|embed|object|track|image)\b[^>]*?"
    r"\b(?:src|data|poster|srcset|href)\s*=\s*[\"']([^\"']+)",
    re.IGNORECASE,
)
# Payload keys whose URL values are rendered as embedded content or as links.
_EMBED_KEYS = frozenset({"url", "src", "image_url", "poster", "thumbnail"})
_LINK_KEYS = frozenset({"href", "source_url", "link"})
# Controller-owned or separately indexed payload members.
_SKIPPED_KEYS = frozenset({"media_manifest", "data_sources"})

CONTENT_REFERENCES_INDEXED = Counter(
    "cognis_content_references_backfill_rows",
    "Deliverable revisions processed by the payload reference indexer, by outcome",
    labelnames=("outcome",),
)


@dataclass(frozen=True, slots=True)
class PayloadReference:
    """One reference found in a payload, before its target is resolved."""

    ref_kind: str
    # Exact revision ID; a dlv_ ID names a deliverable, anything else an artifact.
    target_id: str | None = None
    # (namespace, object_id) of an object URL; resolved to its rows.
    object_key: tuple[str, str] | None = None
    # The reference reads its document's head (unpinned source, /latest URL).
    follows_head: bool = False
    target_purpose: str | None = None


def _icon_key(payload: dict[str, Any]) -> str | None:
    metadata = payload.get("metadata")
    identity = metadata.get("viewer_identity") if isinstance(metadata, dict) else None
    icon = identity.get("icon") if isinstance(identity, dict) else None
    key = icon.get("key") if isinstance(icon, dict) else None
    return key if isinstance(key, str) else None


def _strings(value: Any, key: str | None = None) -> Iterator[tuple[str | None, str]]:
    """Every string in a JSON value with the key it is stored under."""
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for child_key, child in value.items():
            if child_key not in _SKIPPED_KEYS:
                yield from _strings(child, str(child_key))
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child, key)


def _markdown_block_texts(value: Any) -> Iterator[str]:
    """The text of every Rich ``markdown`` block, the only Rich text that shows images."""
    if isinstance(value, dict):
        if value.get("type") == "markdown" and isinstance(value.get("content"), str):
            yield value["content"]
        for child_key, child in value.items():
            if child_key not in _SKIPPED_KEYS:
                yield from _markdown_block_texts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _markdown_block_texts(child)


def literal_content_ids(value: Any) -> set[str]:
    """Content-shaped literal IDs anywhere in a JSON value, such as a workflow definition.

    The one rule for literal IDs: saving a workflow holds what it finds, and the
    in-use check counts the same.
    """
    return set(_ID_RE.findall(json.dumps(value))) if value else set()


def _api_targets(text: str) -> Iterator[tuple[int, PayloadReference]]:
    """Content routes named in ``text``, with their offsets; ``ref_kind`` is unset."""
    if not any(marker in text for marker in ("/api/v1/", "/library/", "/d/", "/s/")):
        return
    for match in _PUBLIC_LINK.finditer(text):
        token = match["token"]
        try:
            decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except ValueError:
            continue
        found = _SIGNED_TOKEN_ID.match(decoded.decode("ascii", errors="replace"))
        if found is not None:
            target = found[1]
            yield (
                match.start(),
                PayloadReference("", target_id=target, follows_head=target.startswith("art_")),
            )
    for pattern, shape in _API_URLS:
        for match in pattern.finditer(text):
            if shape == "object":
                reference = PayloadReference("", object_key=(match["ns"], match["obj"]))
            else:
                reference = PayloadReference(
                    "", target_id=match["id"], follows_head=shape == "latest"
                )
            yield match.start(), reference


def _embed_spans(text: str) -> list[tuple[int, int]]:
    """Character ranges of URLs that markdown or HTML renders as embedded content."""
    spans = [match.span(1) for match in _MD_IMAGE.finditer(text)]
    spans += [match.span(1) for match in _HTML_EMBED.finditer(text)]
    labels = {
        (match[2] or match[1]).strip().lower()
        for match in _MD_IMAGE_REF.finditer(text)
        if (match[2] or match[1]).strip()
    }
    spans += [
        match.span(2) for match in _MD_REF_DEF.finditer(text) if match[1].strip().lower() in labels
    ]
    return spans


def _image_id_references(text: str) -> Iterator[PayloadReference]:
    """Markdown images whose destination is a bare file ID, as the reader renders them."""
    for ref in markdown_image_artifact_refs(text, limit=None):
        yield PayloadReference(URL_EMBED, target_id=ref)


def _url_references(text: str, key: str | None) -> Iterator[PayloadReference]:
    targets = list(_api_targets(text))
    if not targets:
        return
    if key in _EMBED_KEYS:
        spans = [(0, len(text))]
    elif key in _LINK_KEYS:
        spans = []
    else:
        spans = _embed_spans(text)
    for start, reference in targets:
        embedded = any(low <= start < high for low, high in spans)
        yield PayloadReference(
            URL_EMBED if embedded else URL_LINK,
            target_id=reference.target_id,
            object_key=reference.object_key,
            follows_head=reference.follows_head,
        )


def extract_references(
    payload: dict[str, Any] | None, content: str | None, *, markdown: bool = False
) -> list[PayloadReference]:
    """All references of one revision's stored payload and content.

    ``markdown`` marks content the reader renders as Markdown (a Markdown
    deliverable), the only content whose images it shows.
    """
    from cognis.core.deliverable_media import document_purposes, image_purposes
    from cognis.core.rich_custom import custom_asset_artifacts, custom_source_artifacts

    found: list[PayloadReference] = []
    if isinstance(payload, dict):
        manifest = payload.get("media_manifest")
        icon_key = _icon_key(payload)
        if isinstance(manifest, dict):
            for key, entry in manifest.items():
                ref = entry.get("artifact_ref") if isinstance(entry, dict) else None
                if isinstance(ref, str) and ref:
                    found.append(PayloadReference(ICON if key == icon_key else MEDIA, ref))
        found += [
            PayloadReference(CUSTOM_SOURCE, artifact_id)
            for artifact_id, _path in custom_source_artifacts(payload)
        ]
        found += [
            PayloadReference(CUSTOM_ASSET, artifact_id)
            for artifact_id, _path in custom_asset_artifacts(payload)
        ]
        sources = payload.get("data_sources")
        for declaration in (sources or {}).values() if isinstance(sources, dict) else ():
            if not isinstance(declaration, dict):
                continue
            artifact, pinned = declaration.get("artifact"), declaration.get("pinned")
            if isinstance(pinned, str) and pinned:
                found.append(PayloadReference(DATA_PINNED, pinned))
                if isinstance(artifact, str) and artifact and artifact != pinned:
                    found.append(PayloadReference(DATA_BASE, artifact))
            elif isinstance(artifact, str) and artifact:
                found.append(PayloadReference(DATA_FOLLOW, artifact, follows_head=True))
        found += [
            PayloadReference(PURPOSE, target_purpose=purpose)
            for purpose in sorted(image_purposes(payload) | document_purposes(payload))
        ]
        actions = payload.get("actions")
        for _key, text in _strings(actions):
            found += [PayloadReference(WORKFLOW_ARG, ref) for ref in _ID_RE.findall(text)]
        for key, text in _strings(payload):
            found += list(_url_references(text, key))
        for text in _markdown_block_texts(payload):
            found += list(_image_id_references(text))
    if content:
        found += list(_url_references(content, None))
        if markdown:
            found += list(_image_id_references(content))
    return list(dict.fromkeys(found))


@dataclass(slots=True)
class ResolvedReference:
    """Column values of one ``content_references`` row."""

    ref_kind: str
    target_kind: str
    target_id: str | None = None
    target_lineage_id: str | None = None
    target_owner: str | None = None
    target_purpose: str | None = None
    # The target's lineage, also for exact references (not stored).
    lineage: str | None = None


async def resolve_references(
    session: AsyncSession, references: list[PayloadReference], *, owner_email: str | None
) -> list[ResolvedReference]:
    """Resolve targets to rows; references to content that does not exist are dropped.

    A data source keeps its declared ID even when that row is gone: its lineage
    may still be read through it.
    """
    ids = {ref.target_id for ref in references if ref.target_id}
    artifact_lineages = dict(
        (
            await session.execute(
                sa.select(
                    ArtifactRecordRow.artifact_id,
                    sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id),
                ).where(ArtifactRecordRow.artifact_id.in_(ids))
            )
        )
        .tuples()
        .all()
    )
    deliverable_lineages = dict(
        (
            await session.execute(
                sa.select(
                    DeliverableRow.deliverable_id,
                    sa.func.coalesce(DeliverableRow.lineage_id, DeliverableRow.deliverable_id),
                ).where(
                    DeliverableRow.deliverable_id.in_(
                        {ref for ref in ids if ref.startswith("dlv_")}
                        | {
                            ref.object_key[1]
                            for ref in references
                            if ref.object_key and ref.object_key[0] == "deliverables"
                        }
                    )
                )
            )
        )
        .tuples()
        .all()
    )
    objects = {ref.object_key for ref in references if ref.object_key}
    object_rows: dict[tuple[str, str], list[str]] = {}
    if objects:
        rows = await session.execute(
            sa.select(
                ArtifactRecordRow.namespace,
                ArtifactRecordRow.object_id,
                ArtifactRecordRow.artifact_id,
                sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id),
            ).where(
                sa.or_(
                    *(
                        sa.and_(
                            ArtifactRecordRow.namespace == namespace,
                            ArtifactRecordRow.object_id == object_id,
                        )
                        for namespace, object_id in objects
                        if namespace != "deliverables"
                    ),
                    sa.false(),
                )
            )
        )
        for namespace, object_id, artifact_id, lineage_id in rows.tuples():
            object_rows.setdefault((namespace, object_id), []).append(artifact_id)
            artifact_lineages[artifact_id] = lineage_id

    resolved: list[ResolvedReference] = []

    def add(ref: PayloadReference, target_id: str) -> None:
        if target_id.startswith("dlv_"):
            kind, lineage = "deliverable", deliverable_lineages.get(target_id)
        else:
            kind, lineage = "artifact", artifact_lineages.get(target_id)
        if lineage is None and ref.ref_kind not in ROOT_OPTIONAL_KINDS:
            return
        resolved.append(
            ResolvedReference(
                ref.ref_kind,
                kind,
                target_id=target_id,
                target_lineage_id=(lineage or target_id)
                if ref.follows_head or ref.ref_kind in ROOT_OPTIONAL_KINDS
                else None,
                lineage=lineage or target_id,
            )
        )

    for ref in references:
        if ref.target_purpose is not None:
            if owner_email:
                resolved.append(
                    ResolvedReference(
                        PURPOSE,
                        "purpose",
                        target_owner=owner_email,
                        target_purpose=ref.target_purpose,
                    )
                )
        elif ref.object_key is not None:
            namespace, object_id = ref.object_key
            if namespace == "deliverables":
                add(ref, object_id)
            for artifact_id in object_rows.get(ref.object_key, []):
                add(ref, artifact_id)
        elif ref.target_id is not None:
            add(ref, ref.target_id)
    unique = {
        (
            item.ref_kind,
            item.target_kind,
            item.target_id,
            item.target_lineage_id,
            item.target_owner,
            item.target_purpose,
        ): item
        for item in resolved
    }
    return list(unique.values())


async def _replace_references(
    session: AsyncSession, row: DeliverableRow, references: list[ResolvedReference]
) -> None:
    await session.execute(
        sa.delete(ContentReferenceRow).where(ContentReferenceRow.source_id == row.deliverable_id)
    )
    lineage_id = row.lineage_id or row.deliverable_id
    for item in references:
        session.add(
            ContentReferenceRow(
                reference_id=f"cref_{uuid.uuid4().hex}",
                source_kind="deliverable",
                source_id=row.deliverable_id,
                source_lineage_id=lineage_id,
                ref_kind=item.ref_kind,
                target_kind=item.target_kind,
                target_id=item.target_id,
                target_lineage_id=item.target_lineage_id,
                target_owner=item.target_owner,
                target_purpose=item.target_purpose,
                extractor_version=EXTRACTOR_VERSION,
            )
        )


async def record_deliverable_references(
    session: AsyncSession, row: DeliverableRow, *, required: Iterable[str] = ()
) -> None:
    """Index a revision being written, in its writing transaction.

    Its targets are held with :func:`hold_content`: a Trash that committed
    meanwhile makes the write fail instead of leaving a reference to trashed
    content, a Trash that starts meanwhile waits and then sees this reference,
    and temporary uploads it names, linked ones too, no longer expire. Callers
    update referenced rows (media retention) only after this.
    """
    references = await resolve_references(
        session,
        extract_references(row.rich_payload, row.content, markdown=row.format == "markdown"),
        owner_email=row.owner_email,
    )
    # What the caller authorized for this write must still exist; a reference to
    # content that is long gone (an old URL, media reused from the base revision)
    # stays in a document as it always could.
    required = set(required)
    vanished = required - {ref.target_id for ref in references}
    # Plain links never block, so they are held but not required to exist.
    blocking = [
        ref
        for ref in references
        if ref.ref_kind not in WARNING_KINDS and ref.target_kind in ("artifact", "deliverable")
    ]
    missing = sorted(
        set(
            await hold_content(
                session,
                # Exact revisions; a data source's declared base may be gone, so
                # it and every head-following reference name their lineage.
                exact=[
                    ref.target_id
                    for ref in blocking
                    if ref.target_id and ref.target_lineage_id is None
                ],
                lineages=[ref.target_lineage_id for ref in blocking if ref.target_lineage_id],
                links=[
                    ref.target_id
                    for ref in references
                    if ref.ref_kind in WARNING_KINDS and ref.target_id
                ],
                # The caller attaches (and re-homes) the media it authorized.
                retained=required,
            )
        )
        | vanished
    )
    if missing:
        raise RichPayloadValidationError(
            reason="referenced_content_unavailable",
            path="$",
            expected=f"available content; {missing[0]} was deleted or moved to Trash",
        )
    await _replace_references(session, row, references)
    row.references_version = EXTRACTOR_VERSION


def _pending_video_inputs() -> Any:
    from cognis.models.video import TERMINAL_VIDEO_STATES

    return sa.and_(
        VideoJobRow.status.not_in(TERMINAL_VIDEO_STATES),
        VideoJobRow.input_artifact_ids.is_(None),
    )


async def references_ready(session: AsyncSession) -> bool:
    """Whether every referrer revision is indexed by the current extractor.

    Running video jobs from before the index must have their inputs recorded too.
    """
    pending = await session.scalar(
        sa.select(DeliverableRow.deliverable_id)
        .where(
            DeliverableRow.status.in_(REFERRER_STATUSES),
            sa.or_(
                DeliverableRow.references_version.is_(None),
                DeliverableRow.references_version < EXTRACTOR_VERSION,
            ),
        )
        .limit(1)
    )
    if pending is not None:
        return False
    video = await session.scalar(
        sa.select(VideoJobRow.job_id).where(_pending_video_inputs()).limit(1)
    )
    return video is None


async def chat_attachments_recorded(session: AsyncSession) -> bool:
    """Whether ``chat_attachments`` names every chat each file is attached to.

    Attachments since migration 209 are recorded as they happen; earlier ones once
    the chat attachments backfill has completed (or bootstrap found no chats). Until
    then no file can be shown unused by chats.
    """
    marker = await session.scalar(
        sa.select(Setting.key).where(Setting.key == CHAT_ATTACHMENTS_BACKFILLED_KEY)
    )
    return marker is not None


async def index_video_inputs(session_factory: Any, artifact_store: Any) -> IndexReport:
    """Record the inputs of running video jobs created before the index.

    The request is read from storage outside any transaction. A request that
    cannot be read cannot run either, so its job is recorded without inputs.
    """
    from cognis.core.video import video_input_ids
    from cognis.models.video import VideoRequest

    report = IndexReport()
    async with session_factory() as session:
        jobs = list(
            (
                await session.execute(
                    sa.select(VideoJobRow.job_id, VideoJobRow.request_artifact_id).where(
                        _pending_video_inputs()
                    )
                )
            ).tuples()
        )
    for job_id, request_id in jobs:
        report.scanned += 1
        try:
            data, _mime = await artifact_store.async_load(
                "video_requests", request_id, "request.json"
            )
            inputs = video_input_ids(VideoRequest.model_validate_json(data))
        except (FileNotFoundError, ValueError):
            inputs = []
            report.unreadable.append(job_id)
        except Exception:
            logger.warning(
                "video input indexing could not read a request",
                extra={"extra_data": {"job_id": job_id}},
                exc_info=True,
            )
            report.failed.append(job_id)
            continue
        async with session_factory() as session:
            await session.execute(
                sa.update(VideoJobRow)
                .where(VideoJobRow.job_id == job_id, VideoJobRow.input_artifact_ids.is_(None))
                .values(input_artifact_ids=inputs)
            )
            await session.commit()
        report.indexed += 1
        report.references += len(inputs)
    return report


@dataclass(slots=True)
class IndexReport:
    """Outcome counts of one indexing pass."""

    scanned: int = 0
    indexed: int = 0
    references: int = 0
    unreadable: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


async def stored_payload(
    row: DeliverableRow, artifact_store: Any
) -> tuple[dict[str, Any] | None, str]:
    """The revision's stored Rich payload and content exactly as written."""
    namespace = row.storage_namespace or "deliverables"
    object_id = row.storage_object_id or row.deliverable_id
    content_bytes, _mime = await artifact_store.async_load(
        namespace, object_id, row.content_key or "content.md"
    )
    payload: dict[str, Any] | None = None
    if row.rich_key:
        rich_bytes, _mime = await artifact_store.async_load(namespace, object_id, row.rich_key)
        loaded = json.loads(rich_bytes.decode("utf-8"))
        payload = loaded if isinstance(loaded, dict) else None
    return payload, content_bytes.decode("utf-8")


async def index_pending_references(
    session_factory: Any, artifact_store: Any, *, batch_size: int = 100
) -> IndexReport:
    """Index every referrer revision not yet indexed by the current extractor.

    Payloads are read outside database transactions. A revision whose payload is
    missing or not decodable cannot render anything, so it is stamped with no
    references and reported; a storage error leaves it for the next pass.
    """
    report = IndexReport()
    cursor = ""
    pending = sa.and_(
        DeliverableRow.status.in_(REFERRER_STATUSES),
        sa.or_(
            DeliverableRow.references_version.is_(None),
            DeliverableRow.references_version < EXTRACTOR_VERSION,
        ),
    )
    while True:
        async with session_factory() as session:
            rows = list(
                await session.scalars(
                    sa.select(DeliverableRow)
                    .where(pending, DeliverableRow.deliverable_id > cursor)
                    .order_by(DeliverableRow.deliverable_id)
                    .limit(batch_size)
                )
            )
        if not rows:
            break
        for row in rows:
            cursor = row.deliverable_id
            report.scanned += 1
            try:
                payload, content = await stored_payload(row, artifact_store)
            except (FileNotFoundError, UnicodeDecodeError, ValueError):
                payload, content = None, ""
                report.unreadable.append(row.deliverable_id)
                outcome = "unreadable"
            except Exception:
                logger.warning(
                    "content reference indexing could not read a payload",
                    extra={"extra_data": {"deliverable_id": row.deliverable_id}},
                    exc_info=True,
                )
                report.failed.append(row.deliverable_id)
                CONTENT_REFERENCES_INDEXED.labels(outcome="failed").inc()
                continue
            else:
                outcome = "indexed"
            references = extract_references(payload, content, markdown=row.format == "markdown")
            async with session_factory() as session:
                current = await session.scalar(
                    sa.select(DeliverableRow)
                    .where(DeliverableRow.deliverable_id == row.deliverable_id, pending)
                    .with_for_update()
                )
                if current is None:
                    continue
                resolved = await resolve_references(
                    session, references, owner_email=current.owner_email
                )
                await _replace_references(session, current, resolved)
                # A measurement, not a modification: updated_at keeps its meaning.
                await session.execute(
                    sa.update(DeliverableRow)
                    .where(DeliverableRow.deliverable_id == current.deliverable_id)
                    .values(
                        references_version=EXTRACTOR_VERSION,
                        updated_at=DeliverableRow.updated_at,
                    )
                )
                await session.commit()
            report.indexed += 1
            report.references += len(resolved)
            CONTENT_REFERENCES_INDEXED.labels(outcome=outcome).inc()
    if report.scanned:
        logger.info(
            "content reference indexing completed",
            extra={
                "extra_data": {
                    "scanned": report.scanned,
                    "indexed": report.indexed,
                    "references": report.references,
                    "unreadable": len(report.unreadable),
                    "failed": len(report.failed),
                }
            },
        )
    return report
