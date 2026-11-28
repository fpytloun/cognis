"""Failure classification shared by background media jobs (narration, recordings)."""

from __future__ import annotations

from cognis.core.speech import AudioNarrativeError, SpeechUnavailable
from cognis.providers.llm.errors import classify_llm_exception


def provider_status(exc: BaseException) -> int | None:
    """HTTP status of a provider failure, following the exception cause chain."""
    cause: BaseException | None = exc
    for _ in range(8):
        if cause is None:
            return None
        status = getattr(cause, "status_code", None)
        if status is None:
            status = getattr(getattr(cause, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
        cause = cause.__cause__
    return None


def media_failure_code(exc: Exception) -> str:
    """Persist actionable categories, never provider text or submitted content."""
    if isinstance(exc, AudioNarrativeError):
        return exc.code
    if isinstance(exc, SpeechUnavailable):
        return "speech_unavailable"
    payload = classify_llm_exception(exc)
    code = payload.get("code")
    code = code if isinstance(code, str) else None
    if code in {"TypeError", "AttributeError", "NameError"}:
        return "generation_internal_error"
    if code in {"invalid_api_key", "missing_permissions", "unauthorized"}:
        return "provider_access_denied"
    if provider_status(exc) in {401, 403}:
        return "provider_access_denied"
    return {
        "quota_exhausted": "provider_quota_exhausted",
        "rate_limit": "provider_rate_limited",
        "invalid_request": "provider_request_rejected",
        "content_policy": "provider_request_rejected",
        "connection": "provider_unavailable",
        "provider_5xx": "provider_unavailable",
        "idle_timeout_raw": "provider_unavailable",
        "idle_timeout_activity": "provider_unavailable",
        "idle_timeout_reasoning": "provider_unavailable",
        "protocol": "speech_stream_incomplete",
    }.get(str(payload.get("category")), "generation_failed")
