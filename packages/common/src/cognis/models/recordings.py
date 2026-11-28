"""Recording contracts shared by the controller API, the PWA and the macOS uploader.

Times are integer milliseconds from the start of the audio. Capture context is
sensitive: every field is bounded here and must never be logged.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RECORDING_MIME_TYPE = "application/vnd.cognis.recording+json"
TRANSCRIPT_SCHEMA = "cognis.recording.transcript/v1"

RecordingStatus = Literal[
    "awaiting_audio",
    "queued",
    "transcribing",
    "transcribed",
    "failed",
    "interrupted",
    "cancelled",
]
TitleSource = Literal["unset", "client", "cognis", "user"]
SourceClient = Literal["macos", "pwa", "upload"]
TrackKind = Literal["microphone", "system", "mixed", "file"]
SegmentUploadState = Literal["initiating", "uploading", "completing", "completed", "failed"]
TranscriptionStatus = Literal[
    "queued", "transcribing", "transcribed", "failed", "interrupted", "cancelled"
]

_Short = Field(min_length=1, max_length=200)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordingTrack(_Strict):
    """One audio channel role inside the recording's segments."""

    track_id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    kind: TrackKind
    channel_index: int = Field(default=0, ge=0, le=7)
    device_name: str | None = Field(default=None, max_length=200)


class RecordingGap(_Strict):
    """A period where capture stopped between segments."""

    at_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    reason: Literal["interrupted", "sleep", "paused"]


class RecordingAppActivity(_Strict):
    """Best-effort foreground application timeline entry."""

    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    bundle_id: str | None = Field(default=None, max_length=200)
    app_name: str | None = Field(default=None, max_length=200)


class RecordingAttendee(_Strict):
    """A calendar attendee offered as a speaker-name suggestion."""

    name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=320)


class RecordingCalendarEvent(_Strict):
    """Opt-in calendar context captured with the recording."""

    title: str | None = Field(default=None, max_length=300)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    organizer: str | None = Field(default=None, max_length=320)
    attendees: list[RecordingAttendee] = Field(default_factory=list, max_length=100)
    meeting_url: str | None = Field(default=None, max_length=2048)


class RecordingLocation(_Strict):
    """Opt-in coarse location captured with the recording."""

    name: str | None = Field(default=None, max_length=300)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0)


class RecordingCreate(_Strict):
    """Idempotent on (owner, client_recording_id)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["cognis.recording/v1"] = Field(default="cognis.recording/v1", alias="schema")
    client_recording_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    title: str | None = Field(default=None, max_length=300)
    source_client: SourceClient
    client_version: str | None = Field(default=None, max_length=64)
    started_at: datetime
    ended_at: datetime | None = None
    duration_ms: int = Field(default=0, ge=0)
    timezone: str | None = Field(default=None, max_length=64)
    language_hint: str | None = Field(default=None, max_length=16)
    tracks: list[RecordingTrack] = Field(min_length=1, max_length=8)
    gaps: list[RecordingGap] = Field(default_factory=list, max_length=500)
    app_activity: list[RecordingAppActivity] = Field(default_factory=list, max_length=2000)
    calendar_event: RecordingCalendarEvent | None = None
    location: RecordingLocation | None = None
    project_id: str | None = Field(default=None, max_length=64)


class RecordingSegmentCreate(_Strict):
    """Declare one immutable, independently playable segment before its bytes."""

    sequence: int = Field(ge=0, le=10_000)
    offset_ms: int = Field(ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    mime_type: str = Field(min_length=1, max_length=100)
    size_bytes: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecordingUploadSession(BaseModel):
    """Resumable upload state; received_parts lets a client skip stored parts."""

    segment_id: str
    sequence: int
    state: SegmentUploadState
    part_size: int
    part_count: int
    received_parts: list[int]
    error_code: str | None = None


class TranscriptSpeaker(_Strict):
    """A diarization label; display_name is user-provided."""

    speaker_id: str = Field(min_length=1, max_length=32)
    label: str = Field(min_length=1, max_length=100)
    display_name: str | None = Field(default=None, max_length=200)
    track_id: str | None = Field(default=None, max_length=32)
    is_local_user: bool = False


class TranscriptSegment(_Strict):
    """One timed utterance in absolute recording time."""

    segment_id: str = Field(min_length=1, max_length=32)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    speaker_id: str | None = Field(default=None, max_length=32)
    track_id: str | None = Field(default=None, max_length=32)
    source_app: str | None = Field(default=None, max_length=200)
    text: str = Field(max_length=20_000)
    confidence: float | None = Field(default=None, ge=0, le=1)


class TranscriptProvenance(_Strict):
    """Who produced the transcript; content-free."""

    producer: Literal["client", "cognis"]
    provider_id: str | None = Field(default=None, max_length=128)
    model: str | None = Field(default=None, max_length=255)
    route_role: str | None = Field(default=None, max_length=64)
    executor_id: str | None = Field(default=None, max_length=128)
    client_engine: str | None = Field(default=None, max_length=128)
    created_at: datetime


class RecordingTranscript(_Strict):
    """Immutable transcript artifact body; speaker renames create a new revision."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["cognis.recording.transcript/v1"] = Field(
        default="cognis.recording.transcript/v1", alias="schema"
    )
    language: str | None = Field(default=None, max_length=16)
    provenance: TranscriptProvenance
    speakers: list[TranscriptSpeaker] = Field(default_factory=list, max_length=500)
    segments: list[TranscriptSegment] = Field(default_factory=list, max_length=100_000)


class RecordingFinalize(_Strict):
    """Close the segment list; a client transcript skips server transcription."""

    transcript: RecordingTranscript | None = None


class RecordingSegmentView(BaseModel):
    """SpeechPart shape plus playlist position."""

    artifact_id: str
    audio_url: str | None
    content_type: str
    duration_seconds: float | None = None
    sequence: int
    offset_ms: int
    url_expires_at: datetime | None = None


class RecordingTranscriptionView(BaseModel):
    """One transcription attempt, content-free."""

    transcription_id: str
    status: TranscriptionStatus
    error_code: str | None = None
    route_role: str | None = None
    provider_id: str | None = None
    model: str | None = None
    total_chunks: int = 0
    completed_chunks: int = 0
    # Parts, and their audio, that a retry may bill twice; sent only with
    # ``resend_uncertain`` (Q5).
    uncertain_chunks: int = 0
    uncertain_audio_ms: int = 0
    created_at: datetime


class RecordingView(BaseModel):
    """Full owner/reader view; never returned to an uploader key."""

    recording_id: str
    client_recording_id: str
    status: RecordingStatus
    title: str | None
    title_source: TitleSource
    source_client: SourceClient
    started_at: datetime
    ended_at: datetime | None
    duration_ms: int
    timezone: str | None
    language_hint: str | None
    tracks: list[RecordingTrack]
    gaps: list[RecordingGap]
    app_activity: list[RecordingAppActivity]
    calendar_event: RecordingCalendarEvent | None
    location: RecordingLocation | None
    segments: list[RecordingSegmentView]
    uploads: list[RecordingUploadSession]
    transcript_artifact_id: str | None
    transcription: RecordingTranscriptionView | None
    error_code: str | None
    can_delete: bool
    created_at: datetime
    updated_at: datetime


class RecordingUploadView(BaseModel):
    """Upload-only view for a recordings_upload key (D13a)."""

    recording_id: str
    client_recording_id: str
    status: RecordingStatus
    uploads: list[RecordingUploadSession]


class RecordingUploaderCredentialCreate(_Strict):
    """Exchange a live native session for a device-bound uploader key (D13)."""

    refresh_token: str = Field(min_length=16, max_length=512)
    device_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    device_name: str = _Short


class RecordingUploaderCredential(BaseModel):
    """The new key; the secret is returned exactly once."""

    key_id: str
    name: str
    api_key: str


class RecordingSpeakerName(_Strict):
    """Rename one speaker; null clears the display name."""

    speaker_id: str = Field(min_length=1, max_length=32)
    display_name: str | None = Field(default=None, max_length=200)


class RecordingPatch(_Strict):
    """A user title always wins; speaker names create a new transcript revision."""

    title: str | None = Field(default=None, min_length=1, max_length=300)
    speakers: list[RecordingSpeakerName] | None = Field(default=None, max_length=500)


class RecordingTranscriptionCreate(_Strict):
    """Explicit (re-)transcription; uncertain chunks are resent only on confirmation."""

    idempotency_key: str = Field(min_length=8, max_length=128)
    route_role: Literal["recording_transcription", "speech_to_text"] | None = None
    resend_uncertain: bool = False
    # The audio at risk the caller showed when confirming (``uncertain_audio_ms``).
    # A confirmation covers at most this much; omitted, it covers the current amount.
    confirmed_audio_ms: int | None = Field(default=None, ge=0)


class RecordingSummary(BaseModel):
    """Library projection of a recording."""

    status: RecordingStatus
    duration_ms: int
    started_at: datetime
    source_client: SourceClient
    title_source: TitleSource


class RecordingUpdatedEvent(BaseModel):
    """Content-free owner-scoped WebSocket notification."""

    recording_id: str
    status: RecordingStatus | None
    title: str | None
    updated_at: datetime
    deleted: bool = False
