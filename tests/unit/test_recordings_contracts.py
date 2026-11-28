"""Wire contracts shared by the recording API, the PWA and the macOS uploader."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cognis.models.recordings import (
    RecordingCreate,
    RecordingTranscript,
    RecordingTranscriptionCreate,
    RecordingUploadView,
)

_CREATE = {
    "schema": "cognis.recording/v1",
    "client_recording_id": "3f1c2a90-1111-4c1e-9d55-aaaaaaaaaaaa",
    "source_client": "macos",
    "started_at": "2026-11-25T10:00:00Z",
    "duration_ms": 61_000,
    "tracks": [
        {"track_id": "mic", "kind": "microphone", "channel_index": 0},
        {"track_id": "system", "kind": "system", "channel_index": 1},
    ],
    "calendar_event": {"title": "Weekly", "attendees": [{"name": "Ada", "email": None}]},
}


def test_create_accepts_the_documented_payload_and_round_trips_schema_alias() -> None:
    model = RecordingCreate.model_validate(_CREATE)
    wire = model.model_dump(mode="json", by_alias=True)
    assert wire["schema"] == "cognis.recording/v1"
    assert [track["track_id"] for track in wire["tracks"]] == ["mic", "system"]


@pytest.mark.parametrize(
    "patch",
    [
        {"unexpected": 1},
        {"tracks": []},
        {"schema": "cognis.recording/v2"},
        {"calendar_event": {"attendees": [{"name": "x"}] * 101}},
        {"location": {"latitude": 91}},
    ],
)
def test_create_rejects_unbounded_or_unknown_context(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RecordingCreate.model_validate({**_CREATE, **patch})


def test_transcript_v1_parses_the_documented_shape() -> None:
    transcript = RecordingTranscript.model_validate(
        {
            "schema": "cognis.recording.transcript/v1",
            "language": "cs",
            "provenance": {"producer": "client", "created_at": "2026-11-25T10:00:00Z"},
            "speakers": [
                {"speaker_id": "S1", "label": "Speaker 1", "track_id": "mic", "is_local_user": True}
            ],
            "segments": [
                {
                    "segment_id": "seg_000001",
                    "start_ms": 0,
                    "end_ms": 4200,
                    "speaker_id": "S1",
                    "text": "Dobrý den",
                }
            ],
        }
    )
    assert transcript.segments[0].end_ms == 4200


def test_uploader_view_carries_no_content_fields() -> None:
    assert set(RecordingUploadView.model_fields) == {
        "recording_id",
        "client_recording_id",
        "status",
        "uploads",
    }


def test_transcription_request_requires_explicit_confirmation_flag_default_off() -> None:
    request = RecordingTranscriptionCreate(idempotency_key="retry-0001")
    assert request.resend_uncertain is False
    with pytest.raises(ValidationError):
        RecordingTranscriptionCreate(idempotency_key="retry-0001", route_role="chat")
