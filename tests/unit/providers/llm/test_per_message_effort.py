"""Reasoning-effort switches at the native Anthropic request boundary.

Each test drives ``LLMService.stream_generate`` against a recording HTTP mock,
so the assertions see the exact JSON body and headers Anthropic would receive.
Expected values follow Anthropic's per-message effort documentation
(build-with-claude/effort-per-message): the top-level ``output_config.effort``
stays fixed, a change is an empty ``system`` message carrying
``output_config.effort``, and the request names the
``mid-conversation-output-config-2026-07-01`` beta.

Setting messages are produced the way the agent loop records them, through
``next_reasoning_effort_settings``.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from cognis.core.context import events_to_messages
from cognis.models.session import SessionEvent
from cognis.providers.llm.litellm import LiteLLMProvider
from cognis.providers.llm.per_message_effort import (
    REASONING_EFFORT_SETTING,
    REASONING_EFFORT_SETTING_EVENT_FIELD,
    REASONING_EFFORT_SETTING_SOURCE,
    next_reasoning_effort_settings,
)
from cognis.providers.llm.prefix_divergence import PromptPrefixTracker
from cognis.providers.llm.service import LLMService
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Base, LLMProvider

BETA = "mid-conversation-output-config-2026-07-01"
OPUS = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"
HISTORY: list[dict[str, Any]] = [
    {"role": "system", "content": "Stable instructions"},
    {"role": "user", "content": "First question"},
    {"role": "assistant", "content": "First answer"},
    {"role": "user", "content": "Second question"},
]


def _marker(effort: str) -> dict[str, Any]:
    return {"role": "system", "content": [], "output_config": {"effort": effort}}


def _streamed_answer(model: str) -> str:
    events = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "model": model,
                "content": [],
                "usage": {"input_tokens": 3, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


Sent = list[tuple[dict[str, Any], str]]


@contextlib.asynccontextmanager
async def _anthropic(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[dict[str, Any]], httpx.Response | None] | None = None,
) -> AsyncIterator[tuple[LLMService, Sent]]:
    """An API-key Anthropic provider whose HTTP calls go to a recording mock."""

    from cognis.providers.llm.anthropic.transport import AnthropicMessagesClient

    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/cognis.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)
    async with session_factory() as session:
        session.add(
            LLMProvider(
                provider_id="anthropic",
                display_name="Anthropic",
                location="controller",
                backend="litellm",
                config={
                    "preset": "anthropic",
                    "default_model": OPUS,
                    "api_base": "https://api.anthropic.com",
                    "auth_config": {"mode": "secret", "secret_name": "anthropic"},
                },
                status="active",
            )
        )
        await session.commit()

    sent: Sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((body, request.headers.get("anthropic-beta", "")))
        if respond is not None:
            response = respond(body)
            if response is not None:
                return response
        return httpx.Response(200, text=_streamed_answer(body["model"]))

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def native_client(*_args: object, **_kwargs: object):
        async def credential(_reference: str) -> str:
            return "secret"

        return AnthropicMessagesClient(credential, http_client=http_client), (
            "$credential:anthropic-api-key"
        )

    monkeypatch.setattr(LiteLLMProvider, "_native_anthropic_client", native_client)
    try:
        yield LLMService(session_factory, usage_capture=None), sent
    finally:
        await http_client.aclose()
        await engine.dispose()


def _record(
    messages: list[dict[str, Any]],
    effort: str | None,
    *,
    model: str = OPUS,
    previous: tuple[str | None] | None = None,
) -> list[dict[str, Any]]:
    """Append what the agent loop records before a request with ``effort``."""

    return [
        *messages,
        *next_reasoning_effort_settings(messages, requested=effort, previous=previous, model=model),
    ]


async def _send(
    service: LLMService,
    messages: list[dict[str, Any]],
    *,
    effort: str | None,
    model: str = OPUS,
) -> None:
    async for _chunk in service.stream_generate(
        list(messages),
        model=model,
        provider_id="anthropic",
        reasoning_effort=effort,
        # The agent loop's rolling breakpoint sits on the newest message.
        cache_breakpoint_index=[{"index": len(messages) - 1, "ttl": "5m"}],
    ):
        pass


def _beta(header: str) -> bool:
    return BETA in {part.strip() for part in header.split(",")}


def _without_cache_markers(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_cache_markers(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_markers(item) for item in value]
    return value


def _head(body: dict[str, Any]) -> dict[str, Any]:
    return {key: body.get(key) for key in ("system", "tools", "thinking", "output_config")}


_INVALID_REQUEST = {
    "type": "error",
    "error": {"type": "invalid_request_error", "message": "messages: Unexpected role 'system'"},
}
# How accounts and gateways that do not know effort-only system messages reject them.
_REJECTIONS: dict[str, Callable[[], httpx.Response]] = {
    "json_400": lambda: httpx.Response(400, json=_INVALID_REQUEST),
    "plain_text_400": lambda: httpx.Response(400, text="Bad Request"),
    "error_event": lambda: httpx.Response(
        200, text=f"event: error\ndata: {json.dumps(_INVALID_REQUEST)}\n\n"
    ),
}


def _rejecting_markers(
    rejection: Callable[[], httpx.Response],
) -> Callable[[dict[str, Any]], httpx.Response | None]:
    def respond(body: dict[str, Any]) -> httpx.Response | None:
        if any("output_config" in message for message in body["messages"]):
            return rejection()
        return None

    return respond


@pytest.mark.asyncio
async def test_effort_switch_keeps_the_cached_head_and_sends_the_change_in_place(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        first = _record(HISTORY, "medium")
        await _send(service, first, effort="medium")
        await _send(service, _record(first, "high"), effort="high")

    (before, before_beta), (after, after_beta) = sent
    assert before["output_config"] == {"effort": "medium"}
    assert before["thinking"]["type"] == "adaptive"
    assert _head(after) == _head(before)
    # Everything the first request cached, breakpoint included, is sent again.
    assert after["messages"][:-1] == before["messages"]
    assert after["messages"][-1] == _marker("high")
    assert not _beta(before_beta)
    assert _beta(after_beta)

    tracker = PromptPrefixTracker()
    for index, body in enumerate((before, after)):
        tracker.observe_anthropic_payload(
            session_id="sess-1",
            provider_id="anthropic",
            model=OPUS,
            llm_request_id=f"llmr_{index}",
            payload=body,
        )
    assert len(set(tracker._last_heads.values())) == 1


def _setting_event(message: dict[str, Any]) -> SessionEvent:
    # The fields the agent loop's audit recorder writes.
    return SessionEvent(
        type="developer_message",
        data={
            "role": "developer",
            "content": message["content"],
            "source": REASONING_EFFORT_SETTING_SOURCE,
            "context_injection": True,
            "replayable": True,
            "replay_scope": "same_session",
            "visibility": "agent_context",
            "model_role": "system",
            "canonical_role": "developer",
            REASONING_EFFORT_SETTING_EVENT_FIELD: message[REASONING_EFFORT_SETTING],
        },
    )


@pytest.mark.asyncio
async def test_replayed_effort_settings_keep_their_position_on_later_requests(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = _record(HISTORY[:2], "medium")[2:]
    change = _record([*HISTORY[:2], *baseline, *HISTORY[2:]], "high")[-1:]
    live = [*HISTORY[:2], *baseline, *HISTORY[2:], *change]
    recorded = events_to_messages(
        [
            SessionEvent(type="user_message", data={"content": "First question"}),
            *(_setting_event(message) for message in baseline),
            SessionEvent(type="assistant_message", data={"content": "First answer"}),
            SessionEvent(type="user_message", data={"content": "Second question"}),
            *(_setting_event(message) for message in change),
            SessionEvent(type="assistant_message", data={"content": "Second answer"}),
            SessionEvent(type="user_message", data={"content": "Third question"}),
        ]
    )
    replayed = [HISTORY[0], *recorded]
    # Nothing new is recorded on the next request at the same effort.
    assert _record(replayed, "high") == replayed

    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        await _send(service, live, effort="high")
        await _send(service, replayed, effort="high")

    (first, _), (later, later_beta) = sent
    assert later["output_config"] == first["output_config"] == {"effort": "medium"}
    assert _without_cache_markers(later["messages"][: len(first["messages"])]) == (
        _without_cache_markers(first["messages"])
    )
    assert later["messages"][len(first["messages"]) - 1] == _marker("high")
    assert sum("output_config" in message for message in later["messages"]) == 1
    assert _beta(later_beta)


@pytest.mark.asyncio
async def test_lost_change_is_recorded_again_against_the_recorded_baseline(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A switch to high was interrupted after the runtime metadata said "high"
    # but before its change event was committed.
    history = _record(HISTORY, "medium")
    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        await _send(service, history, effort="medium")
        await _send(service, _record(history, "high", previous=("high",)), effort="high")

    (before, _), (after, _) = sent
    assert _head(after) == _head(before)
    assert after["messages"][-1] == _marker("high")


@pytest.mark.asyncio
async def test_a_non_adaptive_effort_does_not_disable_later_adaptive_switches(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _record(HISTORY, "medium", model=HAIKU)
    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        await _send(service, history, effort="medium", model=HAIKU)
        for effort in ("none", "high", "low"):
            history = _record(history, effort, model=HAIKU)
            await _send(service, history, effort=effort, model=HAIKU)

    warm, without_thinking, high, low = (body for body, _beta_header in sent)
    # "none" turns thinking off, which per-message effort cannot express.
    assert (without_thinking.get("thinking") or {}).get("type") != "adaptive"
    assert _head(high) == _head(low) == _head(warm)
    assert [m for m in low["messages"] if "output_config" in m] == [
        _marker("high"),
        _marker("low"),
    ]
    assert _without_cache_markers(low["messages"][: len(high["messages"])]) == (
        _without_cache_markers(high["messages"])
    )


@pytest.mark.asyncio
async def test_haiku_starting_without_thinking_keeps_the_head_between_adaptive_switches(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _record(HISTORY, "none", model=HAIKU)
    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        await _send(service, history, effort="none", model=HAIKU)
        for effort in ("medium", "high", "low"):
            history = _record(history, effort, model=HAIKU)
            await _send(service, history, effort=effort, model=HAIKU)

    _without_thinking, medium, high, low = (body for body, _beta_header in sent)
    assert medium["output_config"] == {"effort": "medium"}
    assert _head(high) == _head(low) == _head(medium)
    assert _without_cache_markers(high["messages"][: len(medium["messages"])]) == (
        _without_cache_markers(medium["messages"])
    )
    assert [m for m in low["messages"] if "output_config" in m] == [
        _marker("high"),
        _marker("low"),
    ]


@pytest.mark.asyncio
async def test_change_kept_without_its_baseline_after_rotation_becomes_the_base(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Compaction kept the change to medium but not the older baseline.
    change_to_medium = _record(_record(HISTORY[:2], "low"), "medium")[-1]
    rotated = [*HISTORY[:2], change_to_medium, *HISTORY[2:]]
    assert _record(rotated, "medium") == rotated
    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        await _send(service, rotated, effort="medium")
        await _send(service, _record(rotated, "high"), effort="high")

    (before, _), (after, _) = sent
    assert before["output_config"] == {"effort": "medium"}
    assert _head(after) == _head(before)
    assert after["messages"][:-1] == before["messages"]
    assert after["messages"][-1] == _marker("high")


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["claude-opus-5", "claude-sonnet-4-6"])
async def test_models_without_per_message_effort_change_the_top_level_effort(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    # Settings a supported model recorded earlier in the session.
    opus_settings = _record(_record(HISTORY, "medium"), "high")
    assert _record(HISTORY, "medium", model=model) == HISTORY
    async with _anthropic(tmp_path, monkeypatch) as (service, sent):
        await _send(service, opus_settings, effort="high", model=model)
        await _send(service, HISTORY, effort="high", model=model)

    (with_settings, beta), (without_settings, _) = sent
    assert with_settings == without_settings
    assert all(message["role"] != "system" for message in with_settings["messages"])
    assert not _beta(beta)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effort", "expected_output_config"),
    [("high", {"effort": "high"}), (None, None)],
)
@pytest.mark.parametrize("rejection", sorted(_REJECTIONS))
async def test_rejected_effort_marker_falls_back_to_the_requested_top_level_effort(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
    effort: str | None,
    expected_output_config: dict[str, Any] | None,
    rejection: str,
) -> None:
    history = _record(HISTORY, "low")
    switched = _record(history, effort)
    respond = _rejecting_markers(_REJECTIONS[rejection])
    async with _anthropic(tmp_path, monkeypatch, respond) as (service, sent):
        await _send(service, history, effort="low")
        await _send(service, switched, effort=effort)
        await _send(service, switched, effort=effort)

    _warm, rejected, fallback, gated = (body for body, _beta_header in sent)
    assert rejected["output_config"] == {"effort": "low"}
    assert "output_config" in rejected["messages"][-1]
    # The retry and later requests are what the request would be without
    # per-message effort: the requested effort at the top level.
    assert fallback == gated
    assert fallback.get("output_config") == expected_output_config
    assert fallback["messages"] == rejected["messages"][:-1]
