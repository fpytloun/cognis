"""Timed transcription segments, capability limits and delivery evidence (S4)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import respx

from cognis.executor.inference import InferenceHandler
from cognis.providers.llm.inference_router import InferenceRouter
from cognis.providers.llm.stt_segments import (
    SpeechCapabilityMissing,
    SpeechNotDelivered,
    stt_capabilities,
    transcription_failure_details,
)

API = "https://stt.example.test"


@pytest.mark.asyncio
@respx.mock
async def test_whisper_segments_are_requested_and_returned_in_milliseconds() -> None:
    route = respx.post(f"{API}/v1/audio/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={
                "text": "Hello there. General Kenobi.",
                "language": "en",
                "duration": 3.2,
                "segments": [
                    {"start": 0.0, "end": 1.25, "text": " Hello there."},
                    {"start": 1.5, "end": 3.2, "text": " General Kenobi."},
                    {"start": 2.0, "end": 1.0, "text": "inverted"},
                ],
            },
        )
    )
    result = await InferenceHandler().transcribe(
        audio_bytes=b"audio",
        mime_type="audio/mpeg",
        filename="chunk.mp3",
        model="openai/whisper-1",
        provider_preset="openai",
        request_kwargs={"api_key": "k", "api_base": API},
        segments=True,
    )
    body = route.calls.last.request.content
    assert b'name="response_format"\r\n\r\nverbose_json' in body
    assert b'name="timestamp_granularities[]"\r\n\r\nsegment' in body
    assert result["segments"] == [
        {"start_ms": 0, "end_ms": 1250, "text": "Hello there.", "speaker": None},
        {"start_ms": 1500, "end_ms": 3200, "text": "General Kenobi.", "speaker": None},
    ]


@pytest.mark.asyncio
@respx.mock
async def test_diarizing_model_returns_speaker_labels() -> None:
    route = respx.post(f"{API}/v1/audio/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={
                "text": "Hi. Hello.",
                "segments": [
                    {"start": 0, "end": 0.8, "text": "Hi.", "speaker": "A"},
                    {"start": 1, "end": 1.9, "text": "Hello.", "speaker": "B"},
                ],
            },
        )
    )
    result = await InferenceHandler().transcribe(
        audio_bytes=b"audio",
        mime_type="audio/mpeg",
        filename="chunk.mp3",
        model="openai/gpt-4o-transcribe-diarize",
        provider_preset="openai",
        request_kwargs={"api_key": "k", "api_base": API},
        segments=True,
    )
    assert b"diarized_json" in route.calls.last.request.content
    assert [s["speaker"] for s in result["segments"]] == ["A", "B"]


@pytest.mark.asyncio
@respx.mock
async def test_plain_transcription_request_is_unchanged_without_segments() -> None:
    route = respx.post(f"{API}/v1/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": "hello"})
    )
    result = await InferenceHandler().transcribe(
        audio_bytes=b"audio",
        mime_type="audio/mpeg",
        filename="chunk.mp3",
        model="openai/gpt-4o-mini-transcribe",
        provider_preset="openai",
        request_kwargs={"api_key": "k", "api_base": API},
    )
    assert b"response_format" not in route.calls.last.request.content
    assert result["segments"] is None


@pytest.mark.asyncio
@respx.mock
async def test_scribe_words_are_grouped_into_speaker_turns() -> None:
    from cognis.providers.llm.elevenlabs import transcribe

    route = respx.post("https://api.elevenlabs.io/v1/speech-to-text").mock(
        return_value=httpx.Response(
            200,
            json={
                "text": "Hi there Hello",
                "language_code": "en",
                "words": [
                    {"text": "Hi", "start": 0.0, "end": 0.3, "type": "word", "speaker_id": "s0"},
                    {"text": " ", "start": 0.3, "end": 0.4, "type": "spacing", "speaker_id": "s0"},
                    {"text": "there", "start": 0.4, "end": 0.8, "type": "word", "speaker_id": "s0"},
                    {"text": " ", "start": 0.8, "end": 1.0, "type": "spacing", "speaker_id": "s1"},
                    {"text": "Hello", "start": 1.0, "end": 1.4, "type": "word", "speaker_id": "s1"},
                    {"text": "(laughs)", "start": 1.4, "end": 1.6, "type": "audio_event"},
                ],
            },
        )
    )
    result = await transcribe(
        audio_bytes=b"audio",
        mime_type="audio/mpeg",
        filename="chunk.mp3",
        model="scribe_v1",
        language=None,
        prompt=None,
        request_kwargs={"api_key": "k"},
        segments=True,
    )
    assert b'name="diarize"\r\n\r\ntrue' in route.calls.last.request.content
    assert [(s.start_ms, s.end_ms, s.text, s.speaker) for s in result.segments or []] == [
        (0, 800, "Hi there", "s0"),
        (1000, 1400, "Hello", "s1"),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_measured_duration_is_reported_on_a_timed_out_attempt() -> None:
    from cognis.models.usage import UsageAttemptFinalized
    from cognis.providers.llm.elevenlabs import transcribe
    from cognis.providers.llm.usage_binding import UsageBinding
    from tests.unit.test_usage_capture_runtime import Sink, request

    respx.post("https://api.elevenlabs.io/v1/speech-to-text").mock(
        side_effect=httpx.ReadTimeout("provider never answered")
    )
    sink = Sink()
    binding = UsageBinding(
        request(sink), "provider", "scribe_v1", media_operation="transcribe", input_audio_ms=4321
    )
    with pytest.raises(httpx.ReadTimeout):
        await transcribe(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            filename="chunk.mp3",
            model="scribe_v1",
            language=None,
            prompt=None,
            request_kwargs={"api_key": "k"},
            usage_binding=binding,
            segments=True,
        )
    final = [o for o in sink.offers if isinstance(o, UsageAttemptFinalized)][-1]
    assert final.outcome != "success"
    assert [(x.name, x.value) for x in final.usage.extras] == [("input_audio_duration_ms", 4321)]


def test_measured_duration_crosses_the_executor_wire() -> None:
    from cognis.executor.usage_observer import executor_observer
    from cognis.providers.llm.usage_binding import UsageBinding
    from cognis.providers.llm.usage_executor import executor_metadata
    from tests.unit.test_usage_capture_runtime import Sink, request

    binding = UsageBinding(
        request(Sink()), "provider", "whisper-1", media_operation="transcribe", input_audio_ms=900
    )
    metadata, _ = executor_metadata(
        binding, None, executor_id="exec", parameters={}, streaming=False
    )
    observer = executor_observer(metadata)
    assert observer is not None and observer.binding.input_audio_ms == 900


def test_capability_limits_follow_the_model() -> None:
    assert stt_capabilities("openai/whisper-1", "openai").segments is True
    assert stt_capabilities("openai/gpt-4o-mini-transcribe", "openai").segments is False
    assert stt_capabilities("scribe_v1", "elevenlabs").diarization is True
    assert stt_capabilities("unknown-model", None).max_bytes == 25 * 1024 * 1024


def test_connection_failure_is_evidence_of_non_delivery() -> None:
    request = httpx.Request("POST", API)
    try:
        raise RuntimeError("wrapped") from httpx.ConnectError("refused", request=request)
    except RuntimeError as exc:
        assert transcription_failure_details(exc) == {"delivery": "not_sent"}
    timeout = httpx.ReadTimeout("slow", request=request)
    assert transcription_failure_details(timeout) == {}
    status = httpx.HTTPStatusError(
        "busy", request=request, response=httpx.Response(429, request=request)
    )
    assert transcription_failure_details(status) == {"status_code": 429}


@pytest.mark.asyncio
async def test_router_refuses_executors_without_the_segments_protocol() -> None:
    router = InferenceRouter.__new__(InferenceRouter)
    legacy = SimpleNamespace(capabilities=SimpleNamespace(stt_segments_v1=False))

    async def find(*_args: object) -> object:
        return legacy

    router._find_executor = find  # type: ignore[method-assign]
    with pytest.raises(SpeechCapabilityMissing):
        await router.route_transcribe(
            audio_bytes=b"a",
            mime_type="audio/mpeg",
            filename="a.mp3",
            model="whisper-1",
            provider_preset="openai",
            supported_audio_mime_types=None,
            executor_id=None,
            executor_labels=None,
            require_segments_protocol=True,
        )

    async def none(*_args: object) -> None:
        return None

    router._find_executor = none  # type: ignore[method-assign]
    with pytest.raises(SpeechNotDelivered):
        await router.route_transcribe(
            audio_bytes=b"a",
            mime_type="audio/mpeg",
            filename="a.mp3",
            model="whisper-1",
            provider_preset="openai",
            supported_audio_mime_types=None,
            executor_id=None,
            executor_labels=None,
        )


@pytest.mark.asyncio
async def test_an_executor_lost_mid_transcription_still_leaves_a_usage_record() -> None:
    from cognis.models.usage import UsageAttemptFinalized
    from cognis.providers.executor.websocket import ExecutorDisconnectedError
    from cognis.providers.llm.usage_binding import USAGE_BINDING_KEY, UsageBinding
    from tests.unit.test_usage_capture_runtime import Sink, request

    sink = Sink()
    binding = UsageBinding(
        request(sink), "provider", "whisper-1", media_operation="transcribe", input_audio_ms=2500
    )

    async def lost(**_kwargs: object) -> object:
        raise ExecutorDisconnectedError("executor went away")

    connection = SimpleNamespace(
        capabilities=SimpleNamespace(stt_segments_v1=True), executor_id="exec", rpc_call=lost
    )

    async def find(*_args: object) -> object:
        return connection

    router = InferenceRouter.__new__(InferenceRouter)
    router._find_executor = find  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="disconnected"):
        await router.route_transcribe(
            audio_bytes=b"a",
            mime_type="audio/mpeg",
            filename="a.mp3",
            model="whisper-1",
            request_kwargs={USAGE_BINDING_KEY: binding},
            segments=True,
            require_segments_protocol=True,
        )
    final = [o for o in sink.offers if isinstance(o, UsageAttemptFinalized)]
    assert len(final) == 1 and final[0].outcome == "error"
    assert final[0].context.executor is not None
    assert [(x.name, x.value) for x in final[0].usage.extras] == [("input_audio_duration_ms", 2500)]
