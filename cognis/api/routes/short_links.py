"""Public links under /s/ and their resolution for signed-in readers.

Every public link starts with ``/s/<token>``. Comment links carry a short token and open
the public reader in the web app; signed deliverable and artifact links are resolved
here. A signed-in reader who may already read the document gets its own view instead
(``/api/v1/links/{token}``).
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from cognis.api.common import api_exception, require_current_user
from cognis.core import library
from cognis.core.deliverable_links import (
    DeliverableShareUnavailable,
    verify_deliverable_share_token,
)

router = APIRouter(tags=["links"])


def _signed_target(request: Request, token: str) -> tuple[str, str] | None:
    """The document ID and public route of a valid signed link."""
    store = request.app.state.artifact_store
    artifact: tuple[str, str] | None = store.verified_document_link(token)
    if artifact is not None:
        return artifact
    try:
        deliverable_id, _expires_at = verify_deliverable_share_token(store, token)
    except DeliverableShareUnavailable:
        return None
    return deliverable_id, f"/api/v1/deliverables/share/{quote(token, safe='')}/view"


def _redirect(target: str) -> RedirectResponse:
    return RedirectResponse(
        target,
        status_code=307,
        headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
    )


@router.api_route("/s/{token}", methods=["GET", "HEAD"])
async def open_public_link(request: Request, token: str) -> RedirectResponse:
    """Open a signed public document link; deliverable views verify their own token."""
    artifact = request.app.state.artifact_store.verified_document_link(token)
    if artifact is not None:
        return _redirect(artifact[1])
    # The view also handles expired links, offering a signed-in reader their own view.
    return _redirect(f"/api/v1/deliverables/share/{quote(token, safe='')}/view")


@router.api_route("/s/{token}/download", methods=["GET", "HEAD"])
async def download_public_link(token: str) -> RedirectResponse:
    """Download the document behind a signed deliverable link; the target verifies it."""
    return _redirect(f"/api/v1/deliverables/share/{quote(token, safe='')}/download")


class LinkResolution(BaseModel):
    """Where a signed-in reader should open a public link."""

    # The document's own view, for a reader who may already read it.
    ref: str | None = None
    # The public target of a signed link; null for comment links, which the app opens.
    public_url: str | None = None


@router.get("/api/v1/links/{token}", response_model=LinkResolution)
async def resolve_link(request: Request, token: str) -> LinkResolution:
    """Resolve a public link for the signed-in reader without widening their access."""
    user = require_current_user(request)
    target = _signed_target(request, token)
    if target is not None:
        ref, public_url = target
    else:
        shared = await request.app.state.feedback.public.shared_content_ref(token)
        if shared is None:
            raise api_exception(404, "not_found", "Link is unavailable")
        ref, public_url = shared, None
    kind = "deliverable" if ref.startswith("dlv_") else "artifact"
    async with request.app.state.session_factory() as session:
        readable = await library.item(session, user.email, kind, ref) is not None
    return LinkResolution(ref=ref if readable else None, public_url=public_url)
