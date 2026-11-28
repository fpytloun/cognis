"""Recording transcription pipeline: real ffmpeg, fake STT provider, dispatch ledger."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from cognis.core.recordings.transcription import RecordingTranscriptionService, dispatch_id_for
from cognis.models.config import SpeechSegment, SpeechToTextResult
from cognis.providers.llm.recovery_policy import RouteTarget
from cognis.providers.llm.stt_segments import SpeechNotDelivered
from cognis.providers.llm.usage_binding import UsageBinding
from cognis.providers.llm.usage_capture import UsageCapture
from cognis.providers.llm.usage_http import observed_http
from cognis.store.models import (
    RecordingRow,
    RecordingTranscriptionChunkRow,
    RecordingTranscriptionRow,
)
from cognis.store.usage.models import UsageAttemptRow
from tests.unit.recording_fixtures import (
    OWNER,
    create_payload,
    headers,
    make_client,
    seed_users,
    upload_segment,
)
from tests.unit.test_usage_capture_runtime import Sink

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

REAL_TICK = RecordingTranscriptionService.tick


def _tones() -> bytes:
    """1 s tone, 2 s silence, 1.5 s tone: 4.5 s of audio with 2.5 s of 'speech'."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "tones.wav"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=2",
                "-f", "lavfi", "-i", "sine=frequency=660:duration=1.5",
                "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1,aresample=44100",
                "-ac", "1", "-y", str(out),
            ],
            check=True,
        )  # fmt: skip
        return out.read_bytes()


def _decoded_ms(body: bytes) -> int:
    """Duration of received bytes, decoded independently of the pipeline."""
    with tempfile.NamedTemporaryFile(suffix=".mp3") as handle:
        handle.write(body)
        handle.flush()
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                handle.name,
            ],
            check=True,
            capture_output=True,
        )
    return int(float(json.loads(result.stdout)["format"]["duration"]) * 1000)


class FakeSpeech:
    """A provider that transcribes each chunk as one timed segment.

    Each call is observed by the production usage path (binding + observed_http),
    so with the app's capture the usage records are really persisted.
    """

    def __init__(
        self, targets: list[RouteTarget] | None = None, usage_capture: UsageCapture | None = None
    ) -> None:
        self.usage_capture = usage_capture or UsageCapture(
            sink=Sink(), controller_owner_id="recordings", coverage_epoch_id="recordings"
        )
        self.targets = targets or [RouteTarget(provider_id="p1", model="whisper-1")]
        self.timestamps = True
        self.calls: list[dict[str, Any]] = []
        self.behaviour: list[Any] = []
        self.title_prompts: list[Any] = []
        self.during_title: Any = None

    async def generate(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        self.title_prompts.append((messages, kwargs))
        if self.during_title is not None:
            await self.during_title()
        return {"choices": [{"message": {"content": ' "Weekly sync" '}}]}

    async def inference_plan(self, **_: Any) -> Any:
        return SimpleNamespace(candidates=[SimpleNamespace(target=t) for t in self.targets])

    async def transcribe(self, body: bytes, **kwargs: Any) -> SpeechToTextResult:
        self.calls.append({"body": body, **kwargs})
        action = self.behaviour.pop(0) if self.behaviour else None
        binding = UsageBinding(
            kwargs["_cognis_usage_request"],
            kwargs["provider_id"],
            kwargs["model"],
            media_operation="transcribe",
            input_audio_ms=kwargs["input_audio_ms"],
        )
        request = httpx.Request("POST", "https://stt.test/v1/audio/transcriptions")

        async def dispatch() -> httpx.Response:
            if action == "hang":
                await asyncio.Event().wait()
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, int):
                return httpx.Response(action, request=request)
            return httpx.Response(200, json={"text": "hello"}, request=request)

        response = await observed_http(dispatch, binding=binding, parameters={})
        response.raise_for_status()
        ms = _decoded_ms(body)
        n = len(self.calls)
        if not self.timestamps:
            return SpeechToTextResult(text=f"part {n}", model=kwargs["model"])
        return SpeechToTextResult(
            text="hello",
            model=kwargs["model"],
            segments=[SpeechSegment(start_ms=0, end_ms=ms, text=f"part {n}")],
        )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    async def idle(self: RecordingTranscriptionService) -> None:
        return None

    # The test drives the worker itself.
    monkeypatch.setattr(RecordingTranscriptionService, "tick", idle)
    with make_client(monkeypatch, tmp_path) as client:
        seed_users(client, OWNER)
        service: RecordingTranscriptionService = client.app.state.recording_transcriptions  # type: ignore[attr-defined]
        speech = FakeSpeech(usage_capture=client.app.state.usage_capture)  # type: ignore[attr-defined]
        service.llm = speech
        service.on_transcribed.__self__.llm = speech  # type: ignore[union-attr]
        yield client, service, speech


def _upload(
    client, data: bytes, mime: str = "audio/wav", duration_ms: int = 4500, **create: Any
) -> str:
    created = client.post(
        "/api/v1/recordings",
        json=create_payload(duration_ms=duration_ms, **create),
        headers=headers(client),
    )
    recording_id = created.json()["recording_id"]
    upload_segment(client, recording_id, data, mime_type=mime)
    done = client.post(
        f"/api/v1/recordings/{recording_id}/finalize", json={}, headers=headers(client)
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "queued"
    return str(recording_id)


def _tick(client, service, *, due: bool = False) -> None:
    async def expire_backoff() -> None:
        async with client.app.state.session_factory() as db:
            await db.execute(
                sa.update(RecordingTranscriptionRow).values(
                    next_attempt_at=datetime.now(UTC) - timedelta(hours=1)
                )
            )
            await db.commit()

    if due:
        client.portal.call(expire_backoff)
    client.portal.call(REAL_TICK, service)


def _rows(client, recording_id: str) -> tuple[Any, list[Any], list[Any]]:
    async def load() -> Any:
        async with client.app.state.session_factory() as db:
            recording = await db.get(RecordingRow, recording_id)
            attempts = (
                await db.scalars(
                    sa.select(RecordingTranscriptionRow)
                    .where(RecordingTranscriptionRow.recording_id == recording_id)
                    .order_by(RecordingTranscriptionRow.created_at)
                )
            ).all()
            chunks = (
                await db.scalars(
                    sa.select(RecordingTranscriptionChunkRow).where(
                        RecordingTranscriptionChunkRow.recording_id == recording_id
                    )
                )
            ).all()
            return recording, list(attempts), list(chunks)

    return client.portal.call(load)


def _persisted_usage(client, recording_id: str) -> list[UsageAttemptRow]:
    """Usage attempts the controller persisted for one recording (G)."""

    async def load() -> list[UsageAttemptRow]:
        await client.app.state.usage_runtime.service.drain()
        async with client.app.state.session_factory() as db:
            return list(
                (
                    await db.scalars(
                        sa.select(UsageAttemptRow).where(
                            UsageAttemptRow.parent_operation_id == recording_id
                        )
                    )
                ).all()
            )

    return client.portal.call(load)


def _assert_cost_bound(client, speech: FakeSpeech, recording_id: str, duration_ms: int) -> None:
    """Persisted usage alone proves what was sent, within duration plus overlaps."""
    usage = _persisted_usage(client, recording_id)
    calls = {c["_cognis_usage_request"].request_id: c for c in speech.calls}
    assert usage and {u.request_id for u in usage} == set(calls)
    for row in usage:
        media = row.context_payload["input_media"]
        call = calls[row.request_id]
        # The record names the exact bytes and the pinned target of its dispatch.
        assert media["sha256"] == hashlib.sha256(call["body"]).hexdigest()
        assert (row.provider_id, row.effective_model) == (call["provider_id"], call["model"])
    billed = sum(u.context_payload["input_media"]["duration_ms"] for u in usage)
    received = sum(_decoded_ms(c["body"]) for c in speech.calls)
    assert abs(billed - received) <= 50 * len(usage)
    # No split happens at these lengths, so the only overlap is codec padding.
    assert billed <= duration_ms + 200 * len(usage)


def _two_tracks() -> bytes:
    """Stereo 4.5 s: the microphone speaks at 0-1 s, the system track at 2-3.5 s."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "two.wav"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=3.5",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=2",
                "-f", "lavfi", "-i", "sine=frequency=660:duration=1.5",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=1",
                "-filter_complex",
                "[0][1]concat=n=2:v=0:a=1[l];[2][3][4]concat=n=3:v=0:a=1[r];"
                "[l][r]join=inputs=2:channel_layout=stereo",
                "-y", str(out),
            ],
            check=True,
        )  # fmt: skip
        return out.read_bytes()


TWO_TRACKS = [
    {"track_id": "me", "kind": "microphone", "channel_index": 0},
    {"track_id": "them", "kind": "system", "channel_index": 1},
]


def test_persisted_usage_bounds_the_billed_audio_of_a_two_track_recording(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _two_tracks(), tracks=TWO_TRACKS)
    _tick(client, service)
    recording, _, chunks = _rows(client, recording_id)
    assert recording.status == "transcribed", recording.error_code
    assert {c.track_id for c in chunks} == {"me", "them"}
    _assert_cost_bound(client, speech, recording_id, 4500)


@pytest.mark.parametrize("failure", ["timeout", "server_error", "worker_loss"])
def test_persisted_usage_records_a_dispatch_that_may_have_been_billed(env, failure) -> None:
    client, service, speech = env
    recording_id = _upload(client, _two_tracks(), tracks=TWO_TRACKS)
    if failure == "worker_loss":
        speech.behaviour = ["hang"]

        async def lose_the_worker() -> None:
            task = asyncio.create_task(REAL_TICK(service))
            while not speech.calls:
                await asyncio.sleep(0.05)
            await client.app.state.usage_runtime.service.drain()
            async with client.app.state.session_factory() as db:
                started = (await db.scalars(sa.select(UsageAttemptRow))).all()
            # Before any outcome exists, the start record already names what was sent:
            # a process that dies here leaves this as its only trace.
            assert [r.context_payload["input_media"]["duration_ms"] for r in started] == [
                speech.calls[0]["input_audio_ms"]
            ]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        client.portal.call(lose_the_worker)
    else:
        speech.behaviour = [
            httpx.ReadTimeout("provider never answered") if failure == "timeout" else 500
        ]
        _tick(client, service)
    recording, _, chunks = _rows(client, recording_id)
    assert recording.status in {"failed", "interrupted"}
    assert [c.state for c in chunks if c.dispatch_id] == ["uncertain"]
    _assert_cost_bound(client, speech, recording_id, 4500)


def _two_utterances_minutes_apart() -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "far.wav"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=180",
                "-f", "lavfi", "-i", "sine=frequency=660:duration=1",
                "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1,aresample=16000",
                "-ac", "1", "-y", str(out),
            ],
            check=True,
        )  # fmt: skip
        return out.read_bytes()


def test_an_untimed_fallback_keeps_distant_utterances_in_separate_chunks(env) -> None:
    client, service, speech = env
    # The fallback returns no timestamps, so one chunk may span at most 60 s (D8).
    speech.targets = [
        RouteTarget(provider_id="p1", model="whisper-1"),
        RouteTarget(provider_id="p2", model="gpt-4o-mini-transcribe", priority=1),
    ]
    recording_id = _upload(client, _two_utterances_minutes_apart(), duration_ms=182_000)
    _tick(client, service)
    recording, _, chunks = _rows(client, recording_id)
    assert recording.status == "transcribed", recording.error_code
    assert len(chunks) == 2
    # Only the speech is sent; the minutes of silence between are not billed.
    assert sum(_decoded_ms(c["body"]) for c in speech.calls) < 4000
    body = client.get(
        f"/api/v1/recordings/{recording_id}/transcript", headers=headers(client)
    ).json()
    starts = [s["start_ms"] for s in body["segments"]]
    assert starts[0] < 1000 and 175_000 < starts[-1] < 182_000


def test_a_live_webm_without_a_container_duration_is_transcribed(env, tmp_path: Path) -> None:
    from cognis.core.recordings import media

    client, service, speech = env
    # A browser's MediaRecorder writes WebM as a stream: no duration in the header.
    live = subprocess.run(
        [
            "ffmpeg", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=2",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=1.5",
            "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1,aresample=48000",
            "-ac", "1", "-c:a", "libopus", "-f", "webm", "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout  # fmt: skip
    source = tmp_path / "live.webm"
    source.write_bytes(live)
    info = asyncio.run(media.probe(source, max_duration_ms=60_000, declared_duration_ms=None))
    assert abs(info.duration_ms - 4500) <= 50

    recording_id = _upload(client, live, mime="audio/webm", source_client="pwa")
    _tick(client, service)
    recording, _, _ = _rows(client, recording_id)
    assert recording.status == "transcribed", recording.error_code
    assert speech.calls


def test_speech_only_is_sent_and_the_cost_bound_holds(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())
    _tick(client, service)

    recording, attempts, chunks = _rows(client, recording_id)
    assert recording.status == "transcribed", recording.error_code
    assert attempts[-1].provider_id == "p1" and attempts[-1].model == "whisper-1"
    received = [_decoded_ms(call["body"]) for call in speech.calls]
    ledger = sum(chunk.sent_audio_ms for chunk in chunks)
    # Ledger, measured usage duration and independently decoded bytes agree.
    assert [c["input_audio_ms"] for c in speech.calls] == [c.sent_audio_ms for c in chunks]
    assert abs(ledger - sum(received)) <= 50 * len(chunks)
    # Hard cost bound: probed duration + 200 ms codec padding per chunk; silence is not sent.
    assert ledger <= 4500 + 200 * len(chunks)
    assert sum(received) < 4000
    assert all(call["max_retries"] == 0 and call["segments"] is True for call in speech.calls)
    # Each call's usage logical request is its ledger dispatch (B2).
    assert [c["_cognis_usage_request"].request_id for c in speech.calls] == [
        c.dispatch_id for c in chunks
    ]

    transcript = client.get(
        f"/api/v1/recordings/{recording_id}/transcript", headers=headers(client)
    )
    assert transcript.status_code == 200
    body = transcript.json()
    assert body["speakers"][0]["is_local_user"] is True
    starts = [segment["start_ms"] for segment in body["segments"]]
    assert starts == sorted(starts) and starts[0] < 1000
    assert body["segments"][-1]["end_ms"] <= 4700


def test_a_provider_that_never_answers_leaves_an_uncertain_chunk_that_needs_confirmation(
    env,
) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())
    speech.behaviour = ["hang"]

    async def run_and_interrupt() -> None:
        task = asyncio.create_task(REAL_TICK(service))
        while not speech.calls:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    client.portal.call(run_and_interrupt)
    recording, _, chunks = _rows(client, recording_id)
    assert recording.status == "interrupted"
    assert [c.state for c in chunks if c.dispatch_id] == ["uncertain"]
    assert chunks[0].sent_audio_ms and chunks[0].dispatch_id

    retry = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "retry-0001"},
        headers=headers(client),
    )
    assert retry.status_code == 409
    assert retry.json()["error"]["code"] == "uncertain_dispatch_requires_confirmation"

    # A confirmed retry cancelled before it sent anything leaves the audio unconfirmed.
    abandoned = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "retry-0003", "resend_uncertain": True},
        headers=headers(client),
    )
    assert abandoned.status_code == 202, abandoned.text
    cancel = client.post(f"/api/v1/recordings/{recording_id}/cancel", headers=headers(client))
    assert cancel.status_code in {200, 202, 204}, cancel.text
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    assert view["transcription"]["uncertain_chunks"] == 1
    again = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "retry-0004"},
        headers=headers(client),
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "uncertain_dispatch_requires_confirmation"

    calls_before = len(speech.calls)
    confirmed = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "retry-0002", "resend_uncertain": True},
        headers=headers(client),
    )
    assert confirmed.status_code == 202, confirmed.text
    _tick(client, service)
    recording, attempts, chunks = _rows(client, recording_id)
    assert recording.status == "transcribed"
    # The resend is its own dispatch, visible in the ledger next to the uncertain one.
    assert len(speech.calls) > calls_before
    first = {c.chunk_key: c for c in chunks if c.transcription_id == attempts[0].transcription_id}
    second = {c.chunk_key: c for c in chunks if c.transcription_id == attempts[-1].transcription_id}
    uncertain = [key for key, c in first.items() if c.state == "uncertain"]
    assert len(uncertain) == 1
    assert second[uncertain[0]].state == "succeeded"
    assert second[uncertain[0]].dispatch_id != first[uncertain[0]].dispatch_id


def test_a_chunk_key_names_the_audio_it_sends() -> None:
    from cognis.core.recordings.transcription import plan_chunks

    regions = {"me": [(0, 90_000), (100_000, 130_000)]}
    levels = {"me": [0.5] * 1400}

    def keys(max_speech_ms: int) -> dict[str, list[tuple[int, int]]]:
        plan = plan_chunks("seg", 0, 0, regions, levels, {"me": None}, max_speech_ms=max_speech_ms)
        return {c.key: [(p.start_ms, p.end_ms) for p in c.pieces] for c in plan}

    wide, narrow = keys(200_000), keys(60_000)
    assert keys(200_000) == wide
    # Another limit sends other audio, so no chunk key of one plan matches the other.
    assert list(wide.values()) == [[(0, 90_000), (100_000, 130_000)]]
    assert not set(wide) & set(narrow)


def test_not_delivered_falls_back_and_5xx_is_never_resent(env) -> None:
    client, service, speech = env
    speech.targets = [
        RouteTarget(provider_id="p1", model="whisper-1"),
        RouteTarget(provider_id="p2", model="whisper-1", priority=1),
    ]
    speech.behaviour = [SpeechNotDelivered("no executor")]
    recording_id = _upload(client, _tones())
    _tick(client, service)
    recording, attempts, chunks = _rows(client, recording_id)
    assert recording.status == "transcribed"
    assert [c["provider_id"] for c in speech.calls][:2] == ["p1", "p2"]
    # A retry reuses what the fallback produced; that audio is not paid for again.
    calls = len(speech.calls)
    again = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0001"},
        headers=headers(client),
    )
    assert again.status_code == 202, again.text
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "transcribed"
    assert len(speech.calls) == calls

    request = httpx.Request("POST", "https://stt.test")
    speech.behaviour = [
        httpx.HTTPStatusError(
            "busy", request=request, response=httpx.Response(503, request=request)
        )
    ]
    second = _upload(client, _tones())
    calls = len(speech.calls)
    _tick(client, service)
    recording, attempts, chunks = _rows(client, second)
    assert (recording.status, recording.error_code) == ("failed", "dispatch_outcome_unknown")
    assert attempts[-1].auto_retries == 0
    assert len(speech.calls) == calls + 1
    assert [c.state for c in chunks if c.dispatch_id] == ["uncertain"]


def test_an_explicit_retry_under_a_new_plan_keeps_finished_chunks(env, monkeypatch) -> None:
    client, service, speech = env
    # The microphone chunk succeeds, the provider rejects the system chunk.
    speech.behaviour = [None, 400]
    recording_id = _upload(client, _two_tracks(), tracks=TWO_TRACKS)
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "failed"
    sent = [hashlib.sha256(c["body"]).hexdigest() for c in speech.calls]
    # The route changed meanwhile, so the retry makes a new plan.
    from cognis.core.recordings import transcription

    monkeypatch.setattr(transcription, "PLAN_VERSION", transcription.PLAN_VERSION + 1)
    again = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0001"},
        headers=headers(client),
    )
    assert again.status_code == 202, again.text
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "transcribed"
    # Only the rejected audio is sent again; the finished chunk is not paid twice.
    resent = [hashlib.sha256(c["body"]).hexdigest() for c in speech.calls[len(sent) :]]
    assert resent == [sent[1]]


def test_untimed_chunks_of_a_long_utterance_span_at_most_a_minute(env) -> None:
    client, service, speech = env
    speech.timestamps = False
    speech.targets = [RouteTarget(provider_id="p2", model="gpt-4o-mini-transcribe")]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "long.wav"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                # Enough silence around it for the noise floor to be silence.
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=6",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=70:sample_rate=16000",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=6",
                "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1",
                "-ac", "1", "-y", str(out),
            ],
            check=True,
        )  # fmt: skip
        recording_id = _upload(client, out.read_bytes(), duration_ms=82_000)
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "transcribed"
    assert len(speech.calls) >= 2
    # Codec frame padding (as in the cost bound) is the only allowance.
    assert max(_decoded_ms(c["body"]) for c in speech.calls) <= 60_000 + 200


def test_a_retry_that_would_resend_transcribed_audio_needs_confirmation(env, monkeypatch) -> None:
    client, service, speech = env
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "long.wav"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                # Microphone: 80 s of speech; system: 1.5 s after it.
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=6",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=80:sample_rate=16000",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=6",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=88",
                "-f", "lavfi", "-i", "sine=frequency=660:duration=1.5:sample_rate=16000",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=2.5",
                "-filter_complex",
                "[0][1][2]concat=n=3:v=0:a=1[l];[3][4][5]concat=n=3:v=0:a=1[r];"
                "[l][r]join=inputs=2:channel_layout=stereo",
                "-y", str(out),
            ],
            check=True,
        )  # fmt: skip
        recording_id = _upload(client, out.read_bytes(), duration_ms=92_000, tracks=TWO_TRACKS)
    # A timed route sends the microphone speech as one chunk and rejects the system one.
    speech.behaviour = [None, 400]
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "failed"
    assert len(speech.calls) == 2
    finished_ms = _decoded_ms(speech.calls[0]["body"])
    assert finished_ms >= 80_000
    rejected = hashlib.sha256(speech.calls[1]["body"]).hexdigest()

    # The route becomes untimed: 60 s chunks cannot reuse the 80 s result.
    speech.timestamps = False
    speech.targets = [RouteTarget(provider_id="p2", model="gpt-4o-mini-transcribe")]
    retry = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0001"},
        headers=headers(client),
    )
    # The API cannot know the new split without decoding, so this first unconfirmed
    # retry is accepted; the job stops at planning, before anything is reserved or sent.
    assert retry.status_code == 202, retry.text
    usage_before = len(_persisted_usage(client, recording_id))
    _tick(client, service)
    recording, attempts, chunks = _rows(client, recording_id)
    assert (recording.status, recording.error_code) == (
        "failed",
        "uncertain_dispatch_requires_confirmation",
    )
    assert len(speech.calls) == 2
    planned = [c for c in chunks if c.transcription_id == attempts[-1].transcription_id]
    assert planned and all(c.dispatch_id is None and c.sent_audio_ms is None for c in planned)
    assert len(_persisted_usage(client, recording_id)) == usage_before
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    # All the transcribed microphone speech, overlaps of the new split included.
    at_risk = view["transcription"]["uncertain_audio_ms"]
    assert at_risk >= 80_000
    refused = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0002"},
        headers=headers(client),
    )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "uncertain_dispatch_requires_confirmation"
    assert len(speech.calls) == 2

    # A confirmation covers what was shown: if the limits shrink again before the job
    # runs, the new split puts more audio at risk, so it asks again and sends nothing.
    from cognis.core.recordings import transcription

    shown = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0005", "resend_uncertain": True},
        headers=headers(client),
    )
    assert shown.status_code == 202, shown.text
    monkeypatch.setattr(transcription, "UNTIMED_CHUNK_SPAN_MS", 20_000)
    _tick(client, service)
    monkeypatch.undo()
    recording, _, _ = _rows(client, recording_id)
    assert recording.error_code == "uncertain_dispatch_requires_confirmation"
    assert len(speech.calls) == 2
    grown = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    assert grown["transcription"]["uncertain_audio_ms"] > at_risk
    # A dialog still showing the smaller amount does not cover the larger one.
    stale = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={
            "idempotency_key": "again-0006",
            "resend_uncertain": True,
            "confirmed_audio_ms": at_risk,
        },
        headers=headers(client),
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "uncertain_dispatch_requires_confirmation"

    # Confirmed: the microphone goes out again; the system chunk is rejected once more.
    microphone_chunks = view["transcription"]["total_chunks"] - 1
    assert microphone_chunks >= 2
    speech.behaviour = [None] * microphone_chunks + [400]
    confirmed = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={
            "idempotency_key": "again-0003",
            "resend_uncertain": True,
            "confirmed_audio_ms": grown["transcription"]["uncertain_audio_ms"],
        },
        headers=headers(client),
    )
    assert confirmed.status_code == 202, confirmed.text
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "failed"
    resent = speech.calls[2:]
    # Exactly the confirmed audio goes out again, as new dispatches.
    microphone = [c for c in resent if hashlib.sha256(c["body"]).hexdigest() != rejected]
    assert len(microphone) == microphone_chunks
    assert abs(sum(_decoded_ms(c["body"]) for c in microphone) - at_risk) <= 200 * len(microphone)

    # Nothing transcribed would be sent again now, so a plain retry needs no consent
    # and sends only the rejected audio.
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    assert view["transcription"]["uncertain_chunks"] == 0
    before = len(speech.calls)
    plain = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0004"},
        headers=headers(client),
    )
    assert plain.status_code == 202, plain.text
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "transcribed"
    assert [hashlib.sha256(c["body"]).hexdigest() for c in speech.calls[before:]] == [rejected]
    usage = [u.request_id for u in _persisted_usage(client, recording_id)]
    assert len(usage) == len(set(usage)) == len(speech.calls)


def test_an_automatic_retry_never_sends_a_changed_plan(env, monkeypatch) -> None:
    client, service, speech = env
    request = httpx.Request("POST", "https://stt.test")
    speech.behaviour = [
        httpx.HTTPStatusError(
            "slow", request=request, response=httpx.Response(429, request=request)
        )
    ]
    recording_id = _upload(client, _tones())
    _tick(client, service)
    assert _rows(client, recording_id)[0].status == "queued"
    calls = len(speech.calls)
    # During the backoff the plan changes (here: its version; in production the route
    # or its limits), so the retry would plan audio other than what was dispatched.
    from cognis.core.recordings import transcription

    monkeypatch.setattr(transcription, "PLAN_VERSION", transcription.PLAN_VERSION + 1)
    _tick(client, service, due=True)
    recording, _, _ = _rows(client, recording_id)
    assert (recording.status, recording.error_code) == ("failed", "route_changed")
    assert len(speech.calls) == calls


def test_rate_limit_backs_off_on_the_same_target(env) -> None:
    client, service, speech = env
    request = httpx.Request("POST", "https://stt.test")
    speech.behaviour = [
        httpx.HTTPStatusError(
            "slow", request=request, response=httpx.Response(429, request=request)
        )
    ]
    recording_id = _upload(client, _tones())
    _tick(client, service)
    recording, attempts, chunks = _rows(client, recording_id)
    assert recording.status == "queued"
    assert attempts[-1].auto_retries == 1
    assert [c.state for c in chunks if c.dispatch_id] == ["refused"]
    refused = next(c for c in chunks if c.dispatch_id)

    _tick(client, service, due=True)
    recording, _, chunks = _rows(client, recording_id)
    assert recording.status == "transcribed"
    retried = next(c for c in chunks if c.chunk_key == refused.chunk_key)
    # The ledger row keeps the latest attempt; the refused one stays joinable to usage.
    assert retried.dispatch_attempt == 2 and retried.state == "succeeded"
    assert dispatch_id_for(refused.transcription_id, refused.chunk_key, 1) == refused.dispatch_id
    first_call = speech.calls[0]["_cognis_usage_request"].request_id
    assert first_call == refused.dispatch_id != retried.dispatch_id


def test_retranscription_reuses_stored_chunk_results(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())
    _tick(client, service)
    calls = len(speech.calls)
    again = client.post(
        f"/api/v1/recordings/{recording_id}/transcriptions",
        json={"idempotency_key": "again-0001"},
        headers=headers(client),
    )
    assert again.status_code == 202
    _tick(client, service)
    recording, _, _ = _rows(client, recording_id)
    assert recording.status == "transcribed"
    assert len(speech.calls) == calls


@pytest.mark.parametrize(
    ("data", "mime", "code"),
    [
        (
            b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:9/a.ts\n#EXT-X-ENDLIST\n",
            "audio/mpeg",
            "media_unsupported_container",
        ),
        (
            b"ffconcat version 1.0\nfile '/etc/passwd'\n",
            "audio/mpeg",
            "media_unsupported_container",
        ),
    ],
)
def test_crafted_inputs_never_reach_the_provider(env, data: bytes, mime: str, code: str) -> None:
    client, service, speech = env
    recording_id = _upload(client, data, mime)
    _tick(client, service)
    recording, _, _ = _rows(client, recording_id)
    assert (recording.status, recording.error_code) == ("failed", code)
    assert speech.calls == []


def test_segments_together_longer_than_the_recording_budget_are_never_sent(env) -> None:
    client, service, speech = env
    tones = _tones()
    created = client.post("/api/v1/recordings", json=create_payload(), headers=headers(client))
    recording_id = created.json()["recording_id"]
    upload_segment(client, recording_id, tones, sequence=0)
    upload_segment(client, recording_id, tones, sequence=1)
    done = client.post(
        f"/api/v1/recordings/{recording_id}/finalize", json={}, headers=headers(client)
    )
    assert done.status_code == 200, done.text
    # Each segment fits on its own (4.5 s); together they exceed the 6 s budget.
    service.max_total_duration_ms = 6_000
    _tick(client, service)
    recording, _, chunks = _rows(client, recording_id)
    assert (recording.status, recording.error_code) == ("failed", "media_too_long")
    assert speech.calls == [] and chunks == []


def test_video_streams_are_rejected(env) -> None:
    client, service, speech = env
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "v.mp4"
        subprocess.run(
            [
                "ffmpeg", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=5",
                "-f", "lavfi", "-i", "sine=duration=1",
                "-c:v", "mpeg4", "-c:a", "aac", "-shortest", "-y", str(out),
            ],
            check=True,
        )  # fmt: skip
        data = out.read_bytes()
    recording_id = _upload(client, data, "audio/mp4")
    _tick(client, service)
    recording, _, _ = _rows(client, recording_id)
    assert (recording.status, recording.error_code) == ("failed", "media_unsupported_streams")
    assert speech.calls == []


def test_cancel_stops_a_queued_transcription(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())
    cancelled = client.post(f"/api/v1/recordings/{recording_id}/cancel", headers=headers(client))
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    _tick(client, service)
    assert speech.calls == []


def test_delete_during_a_dispatch_fences_the_worker(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())
    release = asyncio.Event()

    async def blocked(body: bytes, **kwargs: Any) -> SpeechToTextResult:
        speech.calls.append({"body": body, **kwargs})
        await release.wait()
        return SpeechToTextResult(text="late", model=kwargs["model"], segments=[])

    speech.transcribe = blocked  # type: ignore[method-assign]

    async def run() -> None:
        task = asyncio.create_task(REAL_TICK(service))
        while not speech.calls:
            await asyncio.sleep(0.05)
        principal = client.app.state.recordings  # type: ignore[attr-defined]
        from cognis.core.recordings.service import RecordingPrincipal

        await principal.delete(RecordingPrincipal(email=OWNER), recording_id)
        release.set()
        await task

    client.portal.call(run)
    recording, attempts, chunks = _rows(client, recording_id)
    assert recording is None and attempts == [] and chunks == []

    async def live() -> list[Any]:
        from cognis.store.models import ArtifactRecordRow

        async with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
            return list(
                (
                    await db.scalars(
                        sa.select(ArtifactRecordRow.artifact_id).where(
                            ArtifactRecordRow.source_anchor == recording_id,
                            ArtifactRecordRow.status != "deleted",
                        )
                    )
                ).all()
            )

    assert client.portal.call(live) == []


def test_a_title_is_generated_after_transcription(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())
    _tick(client, service)
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    assert (view["title"], view["title_source"]) == ("Weekly sync", "cognis")
    messages, kwargs = speech.title_prompts[0]
    assert kwargs["task_type"] == "auxiliary_generation"
    assert "part 1" in messages[-1]["content"]


def test_a_user_title_set_during_generation_wins(env) -> None:
    client, service, speech = env
    recording_id = _upload(client, _tones())

    async def rename() -> None:
        from cognis.core.recordings.service import RecordingPrincipal
        from cognis.models.recordings import RecordingPatch

        await client.app.state.recordings.patch(  # type: ignore[attr-defined]
            RecordingPrincipal(email=OWNER), recording_id, RecordingPatch(title="Mine")
        )

    speech.during_title = rename
    _tick(client, service)
    view = client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).json()
    assert (view["title"], view["title_source"]) == ("Mine", "user")


def test_a_playback_copy_cut_at_its_byte_limit_is_rejected(tmp_path: Path) -> None:
    from cognis.core.recordings import media

    source = tmp_path / "tones.wav"
    source.write_bytes(_tones())
    output = tmp_path / "play.m4a"

    async def copy() -> None:
        info = await media.probe(source, max_duration_ms=60_000, declared_duration_ms=4500)
        # ffmpeg stops at the limit without an error; a cut copy must not be served.
        await media.playback_copy(source, info, output=output, max_bytes=2048)

    with pytest.raises(media.MediaProcessError, match="media_scratch_exceeded"):
        asyncio.run(copy())
    assert not output.exists()
