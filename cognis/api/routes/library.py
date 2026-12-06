"""Authenticated Library metadata browsing; existing routes serve content."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from cognis.api.common import (
    api_exception,
    forbid_mutation_for_viewer,
    require_current_user,
    unavailable_content_exception,
)
from cognis.api.models import DeliverableResponse
from cognis.api.serializers import deliverable_to_response
from cognis.core import library
from cognis.core.content_access import note_content_access
from cognis.core.content_labels import (
    LabelError,
    person_label_target,
    replace_labels,
    validate_labels,
)
from cognis.core.content_lifecycle import (
    ContentLifecycleError,
    ContentLifecycleService,
    DeletionImpact,
    LifecycleActor,
    RestoreResult,
    TrashEntry,
    TrashPage,
    TrashResult,
    TrashScope,
)
from cognis.core.storage_stats import (
    StorageBreakdown,
    StorageDimension,
    StorageGrowth,
    StorageLineageOrder,
    StorageLineages,
    StorageScopeError,
    StorageStatsService,
    StorageSummary,
    StorageViewer,
)
from cognis.store.content_liveness import deliverable_row_is_readable
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.document_favorites import set_favorite
from cognis.store.queries import get_deliverable, get_deliverable_lineage_summary

router = APIRouter(prefix="/api/v1/library", tags=["library"])


class FavoriteRequest(BaseModel):
    """Desired personal bookmark state."""

    favorite: bool


class LabelsRequest(BaseModel):
    """The whole new label set and the version it was based on."""

    labels: dict[str, str]
    expected_version: str = Field(min_length=1, max_length=64)


class TrashRequest(BaseModel):
    """Move a previewed document or revision to Trash."""

    scope: TrashScope = "document"
    include_exclusive_dependencies: bool = False
    # The digest of the deletion impact the person confirmed.
    impact_digest: str = Field(min_length=1, max_length=128)


class CommentCountsRequest(BaseModel):
    """Exact document references visible in a human-facing listing."""

    refs: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(max_length=100)


class CommentCountsResponse(BaseModel):
    """Open, non-hidden comments across revisions, disclosed only to the owner."""

    counts: dict[str, int]


@router.post("/comment-counts", response_model=CommentCountsResponse)
async def library_comment_counts(
    request: Request, body: CommentCountsRequest
) -> CommentCountsResponse:
    """Read counts without loading document payloads or creating feedback subjects."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        counts = await library.document_comment_counts(session, user.email, body.refs)
    return CommentCountsResponse(counts=counts)


@router.put("/items/{kind}/{ref}/favorite", response_model=library.LibraryItem)
async def library_favorite(
    request: Request, kind: Literal["deliverable", "artifact"], ref: str, body: FavoriteRequest
) -> library.LibraryItem:
    """Bookmark readable content without changing its grants or revision metadata."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        item = await library.item(session, user.email, kind, ref)
        if item is None:
            raise api_exception(404, "not_found", "Item unavailable or no longer accessible")
        await set_favorite(session, user.email, kind, item.lineage_id or item.id, body.favorite)
        await session.commit()
        return item.model_copy(update={"is_favorite": body.favorite})


@router.put("/items/{kind}/{ref}/labels", response_model=library.LibraryItem)
async def library_labels(
    request: Request, kind: Literal["deliverable", "artifact"], ref: str, body: LabelsRequest
) -> library.LibraryItem:
    """Replace the labels of a whole document; the owner with write access only."""
    forbid_mutation_for_viewer(request)
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        if await library.item(session, user.email, kind, ref) is None:
            raise api_exception(404, "not_found", "Item unavailable or no longer accessible")
        try:
            labels = validate_labels(body.labels)
            lineage_id, writable = await person_label_target(session, user.email, kind, ref)
            if not writable:
                raise LabelError(
                    403, "labels_forbidden", "Only people who can edit the document change labels"
                )
            await replace_labels(
                session,
                kind,
                lineage_id,
                labels,
                expected_version=body.expected_version,
                email=user.email,
                agent_id=None,
            )
        except LabelError as exc:
            raise api_exception(
                exc.status, exc.code, exc.message, details=exc.details or None
            ) from exc
        await session.commit()
        item = await library.item(session, user.email, kind, ref)
    if item is None:
        raise api_exception(404, "not_found", "Item unavailable or no longer accessible")
    return item


@router.get("/items", response_model=library.LibraryPage)
async def library_browse(
    request: Request,
    filters: Annotated[library.LibraryFilters, Depends()],
    cursor: str | None = Query(default=None, max_length=4096),
    limit: int = Query(default=40, ge=1, le=100),
) -> library.LibraryPage:
    """Browse current deliverable or file revisions across accessible work."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        try:
            return await library.browse(session, user.email, filters, cursor=cursor, limit=limit)
        except ValueError as exc:
            raise api_exception(400, "invalid_cursor", str(exc)) from exc


@router.get("/groups", response_model=library.LibraryGroupsPage)
async def library_groups(
    request: Request,
    filters: Annotated[library.LibraryFilters, Depends()],
    group_by: Literal["project", "conversation", "run", "agent", "format"] = "project",
    cursor: str | None = Query(default=None, max_length=4096),
    limit: int = Query(default=40, ge=1, le=100),
) -> library.LibraryGroupsPage:
    """Lazy project/conversation folders with authorized matching-item counts."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        try:
            return await library.groups(
                session, user.email, filters, group_by=group_by, cursor=cursor, limit=limit
            )
        except ValueError as exc:
            raise api_exception(400, "invalid_cursor", str(exc)) from exc


@router.get("/items/{kind}/{ref}", response_model=library.LibraryItem)
async def library_item(
    request: Request, kind: Literal["deliverable", "artifact"], ref: str
) -> library.LibraryItem:
    """Resolve metadata by exact ID without depending on a recent list."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        item = await library.item(session, user.email, kind, ref)
    if item is None:
        raise await unavailable_content_exception(
            request.app.state.session_factory,
            ref,
            user.email,
            message="Item unavailable or no longer accessible",
        )
    return item


_SCOPE = Query(default="mine", max_length=160, description="mine, project:<id> or instance")


def _storage(request: Request) -> tuple[StorageStatsService, StorageViewer]:
    user = require_current_user(request)
    return request.app.state.storage_stats, StorageViewer(
        email=user.email, is_admin=user.role == "admin"
    )


@router.get("/storage/summary", response_model=StorageSummary)
async def storage_summary(request: Request, scope: str = _SCOPE) -> StorageSummary:
    """Original bytes per category: head revisions, older revisions, temporary uploads."""
    service, viewer = _storage(request)
    try:
        return await service.summary(viewer, scope)
    except StorageScopeError as exc:
        raise api_exception(exc.status, exc.code, str(exc)) from exc


@router.get("/storage/breakdown", response_model=StorageBreakdown)
async def storage_breakdown(
    request: Request, dimension: StorageDimension, scope: str = _SCOPE
) -> StorageBreakdown:
    """The largest values of one dimension; owners only for the instance scope."""
    service, viewer = _storage(request)
    try:
        return await service.breakdown(viewer, scope, dimension)
    except StorageScopeError as exc:
        raise api_exception(exc.status, exc.code, str(exc)) from exc


@router.get("/storage/lineages", response_model=StorageLineages)
async def storage_lineages(
    request: Request,
    scope: str = _SCOPE,
    order: StorageLineageOrder = "total_bytes",
    limit: int = Query(default=20, ge=1, le=50),
) -> StorageLineages:
    """Biggest or most-revised documents the viewer may see listed."""
    service, viewer = _storage(request)
    try:
        return await service.lineages(viewer, scope, order, limit)
    except StorageScopeError as exc:
        raise api_exception(exc.status, exc.code, str(exc)) from exc


@router.get("/storage/growth", response_model=StorageGrowth)
async def storage_growth(
    request: Request, scope: str = _SCOPE, days: int = Query(default=30, ge=1, le=365)
) -> StorageGrowth:
    """Original bytes added per UTC day by content that is still stored."""
    service, viewer = _storage(request)
    try:
        return await service.growth(viewer, scope, days)
    except StorageScopeError as exc:
        raise api_exception(exc.status, exc.code, str(exc)) from exc


@router.get("/deliverables/{ref}/content", response_model=DeliverableResponse)
async def library_deliverable_content(request: Request, ref: str) -> DeliverableResponse:
    """Read an exact deliverable as a person, including task and detached outputs."""
    user = require_current_user(request)
    async with request.app.state.session_factory() as session:
        metadata = await library.item(session, user.email, "deliverable", ref)
        row = await get_deliverable(session, ref) if metadata else None
        # Check the row actually loaded: its status may change after the item check.
        lineage = (
            await get_deliverable_lineage_summary(session, row)
            if row is not None and metadata is not None and deliverable_row_is_readable(row)
            else None
        )
    if row is None or metadata is None or lineage is None:
        raise await unavailable_content_exception(
            request.app.state.session_factory, ref, user.email, message="Deliverable not found"
        )
    try:
        await hydrate_deliverable_payload(row, request.app.state.artifact_store)
    except FileNotFoundError as exc:
        raise api_exception(
            409, "deliverable_payload_unavailable", "Deliverable payload is unavailable"
        ) from exc
    note_content_access("deliverable", row.deliverable_id, "person")
    response = deliverable_to_response(row, lineage=lineage)
    if metadata.is_readonly:
        response.conversation_id = metadata.conversation_id
        response.session_id = None
        response.turn_id = None
        if metadata.task_id is None:
            response.step_run_id = None
    return response


# ------------------------------------------------------------------------- Trash


def _lifecycle(request: Request) -> tuple[ContentLifecycleService, LifecycleActor]:
    user = require_current_user(request)
    return request.app.state.content_lifecycle, LifecycleActor(kind="person", email=user.email)


def _lifecycle_exception(exc: ContentLifecycleError) -> HTTPException:
    return api_exception(exc.status, exc.code, exc.message, details=exc.details or None)


@router.get("/items/{kind}/{ref}/deletion-impact", response_model=DeletionImpact)
async def deletion_impact(
    request: Request,
    kind: Literal["deliverable", "artifact"],
    ref: str,
    scope: TrashScope = "document",
) -> DeletionImpact:
    """What a delete would move to Trash, what blocks it and which links would break."""
    service, actor = _lifecycle(request)
    try:
        return await service.deletion_impact(actor, kind, ref, scope=scope)
    except ContentLifecycleError as exc:
        raise _lifecycle_exception(exc) from exc


@router.post(
    "/items/{kind}/{ref}/trash",
    response_model=TrashResult,
    status_code=201,
    dependencies=[Depends(forbid_mutation_for_viewer)],
)
async def trash_item(
    request: Request, kind: Literal["deliverable", "artifact"], ref: str, body: TrashRequest
) -> TrashResult:
    """Move a document, or one older revision, to Trash; refused while anything uses it."""
    service, actor = _lifecycle(request)
    try:
        return await service.trash(
            actor,
            kind,
            ref,
            scope=body.scope,
            include_exclusive_dependencies=body.include_exclusive_dependencies,
            impact_digest=body.impact_digest,
        )
    except ContentLifecycleError as exc:
        raise _lifecycle_exception(exc) from exc


@router.get("/trash", response_model=TrashPage)
async def trash_list(
    request: Request,
    kind: Literal["deliverable", "artifact"] | None = None,
    project_id: str | None = Query(default=None, max_length=160),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=200),
) -> TrashPage:
    """Restorable entries of the person and of projects they own or manage."""
    service, actor = _lifecycle(request)
    try:
        return await service.list_trash(
            actor, kind=kind, project_id=project_id, limit=limit, cursor=cursor
        )
    except ValueError as exc:
        raise api_exception(400, "invalid_cursor", "Invalid cursor") from exc


@router.post(
    "/trash/{trash_id}/restore",
    response_model=RestoreResult,
    dependencies=[Depends(forbid_mutation_for_viewer)],
)
async def restore_trash_entry(request: Request, trash_id: str) -> RestoreResult:
    """Bring an entry back as it was before it was deleted."""
    service, actor = _lifecycle(request)
    try:
        return await service.restore(actor, trash_id)
    except ContentLifecycleError as exc:
        raise _lifecycle_exception(exc) from exc


@router.delete(
    "/trash/{trash_id}",
    response_model=TrashEntry,
    status_code=202,
    dependencies=[Depends(forbid_mutation_for_viewer)],
)
async def purge_trash_entry(request: Request, trash_id: str) -> TrashEntry:
    """Delete now: the owner ends the restore period; storage is freed shortly after."""
    service, actor = _lifecycle(request)
    try:
        return await service.purge_now(actor, trash_id)
    except ContentLifecycleError as exc:
        raise _lifecycle_exception(exc) from exc
