"""Lifecycle rules of the Library: a person's rules and, for admins, the instance rules.

Thin adapter over :class:`ContentLifecycleRuleService`, which owns access, the
monitor gates, compare-and-set and previews.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from cognis.api.common import api_exception, forbid_mutation_for_viewer, require_current_user
from cognis.core.content_lifecycle_rule_service import (
    ContentLifecycleRuleService,
    LifecyclePreviewRequest,
    LifecycleRuleError,
    LifecycleRulePreview,
    LifecycleRuleView,
    LifecycleRunItemPage,
    LifecycleRunPage,
    ListLevel,
    RuleViewer,
)
from cognis.core.content_lifecycle_rules import LifecycleRuleInput, RuleLevel

router = APIRouter(prefix="/api/v1/content-lifecycle", tags=["content-lifecycle"])


class LifecycleRuleUpdateRequest(BaseModel):
    """A changed rule and the revision it was read at."""

    rule: LifecycleRuleInput
    expected_revision: int = Field(ge=1)


class LifecycleRuleOrderRequest(BaseModel):
    """The new evaluation order of every rule of one scope."""

    level: RuleLevel
    rule_ids: list[str] = Field(max_length=100)


def _service(request: Request) -> tuple[ContentLifecycleRuleService, RuleViewer]:
    user = require_current_user(request)
    viewer = RuleViewer(email=user.email, is_admin=user.role == "admin")
    return request.app.state.content_lifecycle_rules, viewer


def _error(exc: LifecycleRuleError) -> HTTPException:
    return api_exception(exc.status, exc.code, exc.message, details=exc.details or None)


@router.get("/rules", response_model=list[LifecycleRuleView])
async def list_rules(request: Request, level: ListLevel = "user") -> list[LifecycleRuleView]:
    """``user``: the caller's rules; ``applicable``: instance rules that can match the
    caller's content, read-only; ``instance``: every instance rule (admins)."""
    service, viewer = _service(request)
    try:
        return await service.list_rules(viewer, level)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc


@router.post(
    "/rules",
    response_model=LifecycleRuleView,
    status_code=201,
    dependencies=[Depends(forbid_mutation_for_viewer)],
)
async def create_rule(request: Request, body: LifecycleRuleInput) -> LifecycleRuleView:
    """Add a rule at the end of its scope; instance rules need an admin."""
    service, viewer = _service(request)
    try:
        return await service.create_rule(viewer, body)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc


@router.put(
    "/rules/order",
    response_model=list[LifecycleRuleView],
    dependencies=[Depends(forbid_mutation_for_viewer)],
)
async def reorder_rules(
    request: Request, body: LifecycleRuleOrderRequest
) -> list[LifecycleRuleView]:
    """Set the evaluation order; ``rule_ids`` names every rule of the scope once."""
    service, viewer = _service(request)
    try:
        return await service.reorder(viewer, body.level, body.rule_ids)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc


@router.post("/rules/preview", response_model=LifecycleRulePreview)
async def preview_rule(request: Request, body: LifecyclePreviewRequest) -> LifecycleRulePreview:
    """What a draft or saved rule would do now if it were active; writes nothing."""
    service, viewer = _service(request)
    try:
        return await service.preview(viewer, body)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc


@router.get("/rules/{rule_id}", response_model=LifecycleRuleView)
async def get_rule(request: Request, rule_id: str) -> LifecycleRuleView:
    """One rule the caller may see."""
    service, viewer = _service(request)
    try:
        return await service.get_rule(viewer, rule_id)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc


@router.put(
    "/rules/{rule_id}",
    response_model=LifecycleRuleView,
    dependencies=[Depends(forbid_mutation_for_viewer)],
)
async def update_rule(
    request: Request, rule_id: str, body: LifecycleRuleUpdateRequest
) -> LifecycleRuleView:
    """Replace a rule (compare-and-set on ``expected_revision``)."""
    service, viewer = _service(request)
    try:
        return await service.update_rule(
            viewer, rule_id, body.rule, expected_revision=body.expected_revision
        )
    except LifecycleRuleError as exc:
        raise _error(exc) from exc


@router.delete(
    "/rules/{rule_id}", status_code=204, dependencies=[Depends(forbid_mutation_for_viewer)]
)
async def delete_rule(
    request: Request, rule_id: str, expected_revision: int = Query(ge=1)
) -> Response:
    """Delete a rule and its run history (compare-and-set)."""
    service, viewer = _service(request)
    try:
        await service.delete_rule(viewer, rule_id, expected_revision=expected_revision)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc
    return Response(status_code=204)


@router.get("/rules/{rule_id}/runs", response_model=LifecycleRunPage)
async def list_runs(
    request: Request,
    rule_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=200),
) -> LifecycleRunPage:
    """Runs of a rule, newest first: its owner, or an admin for instance rules."""
    service, viewer = _service(request)
    try:
        return await service.list_runs(viewer, rule_id, limit=limit, cursor=cursor)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc
    except ValueError as exc:
        raise api_exception(400, "invalid_cursor", "Invalid cursor") from exc


@router.get("/runs/{run_id}/items", response_model=LifecycleRunItemPage)
async def list_run_items(
    request: Request,
    run_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, max_length=200),
) -> LifecycleRunItemPage:
    """What one run did with each planned removal, for the readers of its runs."""
    service, viewer = _service(request)
    try:
        return await service.run_items(viewer, run_id, limit=limit, cursor=cursor)
    except LifecycleRuleError as exc:
        raise _error(exc) from exc
