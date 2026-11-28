"""Recording ingest, viewer and lifecycle routes."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, Header, Path, Request, Response

from cognis.api.common import api_exception, forbid_mutation_for_viewer, require_current_user
from cognis.core.recordings.service import (
    RecordingError,
    RecordingPrincipal,
    RecordingService,
)
from cognis.core.recordings.transcription import RecordingTranscriptionService
from cognis.core.recordings.uploader import issue_uploader_key
from cognis.models.recordings import (
    RecordingCreate,
    RecordingFinalize,
    RecordingPatch,
    RecordingSegmentCreate,
    RecordingTranscript,
    RecordingTranscriptionCreate,
    RecordingUploaderCredential,
    RecordingUploaderCredentialCreate,
    RecordingUploadSession,
    RecordingUploadView,
    RecordingView,
)

router = APIRouter(prefix="/api/v1/recordings", tags=["recordings"])

_RECORDING_ID = Path(pattern=r"^art_[0-9a-f]{32}$")
_SEGMENT_ID = Path(pattern=r"^art_[0-9a-f]{32}$")


def _service(request: Request) -> RecordingService:
    return cast(RecordingService, request.app.state.recordings)


def _principal(request: Request) -> RecordingPrincipal:
    user = require_current_user(request)
    return RecordingPrincipal(
        email=user.email,
        uploader_key_id=getattr(request.state, "recording_uploader_key_id", None),
    )


def _mutating_principal(request: Request) -> RecordingPrincipal:
    forbid_mutation_for_viewer(request)
    return _principal(request)


def _human_principal(request: Request) -> RecordingPrincipal:
    principal = _mutating_principal(request)
    if principal.uploader_key_id is not None:
        raise api_exception(403, "forbidden", "Not allowed for uploader keys")
    return principal


def _transcriptions(request: Request) -> RecordingTranscriptionService:
    return cast(RecordingTranscriptionService, request.app.state.recording_transcriptions)


def _error(exc: RecordingError) -> Exception:
    return api_exception(exc.status, exc.code, exc.message)


async def _created_view(
    request: Request, principal: RecordingPrincipal, recording_id: str
) -> RecordingView | RecordingUploadView:
    service = _service(request)
    if principal.uploader_key_id is not None:
        return await service.upload_view(principal, recording_id)
    return await service.view(principal, recording_id)


@router.post("", response_model=RecordingView | RecordingUploadView, status_code=201)
async def create_recording(
    request: Request, payload: RecordingCreate
) -> RecordingView | RecordingUploadView:
    """Create, or return the recording already created for this client id."""
    principal = _mutating_principal(request)
    try:
        row = await _service(request).create(principal, payload)
        return await _created_view(request, principal, row.recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.post("/uploader-credentials", response_model=RecordingUploaderCredential, status_code=201)
async def create_uploader_credential(
    request: Request, response: Response, payload: RecordingUploaderCredentialCreate
) -> RecordingUploaderCredential:
    """Spend a native session for this device's upload-only key (D13)."""
    forbid_mutation_for_viewer(request)
    user = require_current_user(request)
    # Only a native access token proves the native login whose refresh token is spent.
    if user.auth_type != "jwt":
        raise api_exception(403, "forbidden", "Requires a native access token")
    issued = await issue_uploader_key(
        request.app.state.session_factory,
        hasher=request.app.state.password_hasher,
        user_email=user.email,
        refresh_token=payload.refresh_token,
        device_id=payload.device_id,
        device_name=payload.device_name,
    )
    if issued is None:
        raise api_exception(401, "invalid_refresh_token", "Invalid refresh token")
    response.headers["Cache-Control"] = "no-store"
    return RecordingUploaderCredential(
        key_id=issued.key_id, name=issued.name, api_key=issued.api_key
    )


@router.get("/{recording_id}", response_model=RecordingView | RecordingUploadView)
async def get_recording(
    request: Request, response: Response, recording_id: str = _RECORDING_ID
) -> RecordingView | RecordingUploadView:
    """Viewer state; playback URLs are minted only after a current read check."""
    response.headers["Cache-Control"] = "private, no-store"
    principal = _principal(request)
    try:
        return await _created_view(request, principal, recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.post("/{recording_id}/segments", response_model=RecordingUploadSession, status_code=201)
async def add_segment(
    request: Request, payload: RecordingSegmentCreate, recording_id: str = _RECORDING_ID
) -> RecordingUploadSession:
    """Declare a segment and open its resumable upload."""
    try:
        return await _service(request).add_segment(
            _mutating_principal(request), recording_id, payload
        )
    except RecordingError as exc:
        raise _error(exc) from exc


@router.get("/{recording_id}/segments/{segment_id}", response_model=RecordingUploadSession)
async def get_segment_upload(
    request: Request, recording_id: str = _RECORDING_ID, segment_id: str = _SEGMENT_ID
) -> RecordingUploadSession:
    """Upload state, including the parts already stored."""
    try:
        return await _service(request).upload_session(_principal(request), recording_id, segment_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.put(
    "/{recording_id}/segments/{segment_id}/parts/{part_number}",
    response_model=RecordingUploadSession,
)
async def put_segment_part(
    request: Request,
    recording_id: str = _RECORDING_ID,
    segment_id: str = _SEGMENT_ID,
    part_number: int = Path(ge=1, le=10_000),
    part_sha256: str = Header(alias="X-Cognis-Part-SHA256", pattern=r"^[0-9a-f]{64}$"),
    content_length: int | None = Header(default=None, alias="Content-Length"),
) -> RecordingUploadSession:
    """Store one part; the same part with another hash conflicts."""
    try:
        return await _service(request).put_part(
            _mutating_principal(request),
            recording_id,
            segment_id,
            part_number,
            sha256=part_sha256,
            content_length=content_length,
            body=request.stream(),
        )
    except RecordingError as exc:
        raise _error(exc) from exc


@router.post(
    "/{recording_id}/segments/{segment_id}/complete", response_model=RecordingUploadSession
)
async def complete_segment(
    request: Request, recording_id: str = _RECORDING_ID, segment_id: str = _SEGMENT_ID
) -> RecordingUploadSession:
    """Publish the stored parts and verify the whole segment."""
    try:
        return await _service(request).complete_segment(
            _mutating_principal(request), recording_id, segment_id
        )
    except RecordingError as exc:
        raise _error(exc) from exc


@router.post("/{recording_id}/finalize", response_model=RecordingView | RecordingUploadView)
async def finalize_recording(
    request: Request, payload: RecordingFinalize, recording_id: str = _RECORDING_ID
) -> RecordingView | RecordingUploadView:
    """Close the segment list; queue transcription unless a transcript was supplied."""
    principal = _mutating_principal(request)
    try:
        await _service(request).finalize(principal, recording_id, payload)
        return await _created_view(request, principal, recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.get("/{recording_id}/transcript", response_model=RecordingTranscript)
async def get_transcript(
    request: Request, response: Response, recording_id: str = _RECORDING_ID
) -> RecordingTranscript:
    """The current transcript revision."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await _service(request).transcript(_principal(request), recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.post("/{recording_id}/transcriptions", response_model=RecordingView, status_code=202)
async def request_transcription(
    request: Request, payload: RecordingTranscriptionCreate, recording_id: str = _RECORDING_ID
) -> RecordingView:
    """Explicit (re-)transcription; uncertain chunks are resent only when confirmed."""
    principal = _human_principal(request)
    try:
        await _transcriptions(request).request(principal, recording_id, payload)
        return await _service(request).view(principal, recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.post("/{recording_id}/cancel", response_model=RecordingView)
async def cancel_transcription(
    request: Request, recording_id: str = _RECORDING_ID
) -> RecordingView:
    """Cancel queued or running transcription."""
    principal = _human_principal(request)
    try:
        await _transcriptions(request).cancel(principal, recording_id)
        return await _service(request).view(principal, recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc


@router.delete("/{recording_id}", status_code=204)
async def delete_recording(request: Request, recording_id: str = _RECORDING_ID) -> Response:
    """Delete the recording with its audio, transcripts and processing state."""
    try:
        await _service(request).delete(_human_principal(request), recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc
    return Response(status_code=204)


@router.patch("/{recording_id}", response_model=RecordingView)
async def patch_recording(
    request: Request, payload: RecordingPatch, recording_id: str = _RECORDING_ID
) -> RecordingView:
    """Rename the recording or its speakers."""
    principal = _human_principal(request)
    try:
        await _service(request).patch(principal, recording_id, payload)
        return await _service(request).view(principal, recording_id)
    except RecordingError as exc:
        raise _error(exc) from exc
