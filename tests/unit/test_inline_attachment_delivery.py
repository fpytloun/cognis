"""Attachments reach every model provider inline; no request carries a fetchable URL."""

from __future__ import annotations

import base64
import io
import json
import uuid
from collections.abc import AsyncIterator
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from litellm.litellm_core_utils.prompt_templates import factory as litellm_prompt_factory
from litellm.llms.vertex_ai.gemini.transformation import _gemini_convert_messages_with_history
from PIL import Image

from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, SessionLock, StepContext
from cognis.core.context import events_to_messages
from cognis.models.agent import AgentDefinition
from cognis.models.config import ModelInfo
from cognis.models.session import SessionEvent
from cognis.models.tool import ToolCall, ToolResult
from cognis.models.workflow import StepDefinition
from cognis.providers.llm.litellm import LiteLLMProvider
from cognis.store.models import LLMProvider
from cognis.store.queries import create_artifact_record, create_session
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from tests.unit.test_agent_loop import (
    _FakeContextAssembler,
    _NoopEventBus,
    _NoopRememberQueue,
    _NoopSessionCache,
    _NoopSessionManager,
    _RecordingGuardrails,
    _SessionStub,
)

OWNER = "owner@example.com"
PDF_BYTES = b"%PDF-1.4 inline attachment test"
MODELS = {
    "gemini": ModelInfo(
        model_id="gemini-3-pro",
        supports_vision=True,
        supports_pdf_input=True,
        supports_file_input=True,
    ),
    "anthropic": ModelInfo(
        model_id="claude-opus-5",
        supports_vision=True,
        supports_pdf_input=True,
        supports_file_input=True,
    ),
}


def _png() -> bytes:
    content = io.BytesIO()
    Image.new("RGB", (4, 3), (255, 0, 0)).save(content, format="PNG")
    return content.getvalue()


@pytest.fixture
async def runtime(
    task_continuation_db: Any, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[SimpleNamespace]:
    """Return a provider routed to Gemini (LiteLLM) or Anthropic (native) with real artifacts."""

    route: str = request.param
    factory = task_continuation_db
    store = factory.artifact_store
    async with factory() as db:
        session = await create_session(db, "conv-owner", OWNER, "agent-owner")
        refs: dict[str, dict[str, Any]] = {}
        for kind, filename, mime_type, content in (
            ("image", "photo.png", "image/png", _png()),
            ("pdf", "report.pdf", "application/pdf", PDF_BYTES),
        ):
            artifact_id = f"att_{uuid.uuid4().hex}"
            await store.async_save("attachments", artifact_id, filename, content, mime_type)
            await create_artifact_record(
                db,
                artifact_id=artifact_id,
                namespace="attachments",
                object_id=artifact_id,
                filename=filename,
                owner_email=OWNER,
                conversation_id="conv-owner",
                session_id=session.session_id,
                purpose="chat_input",
                kind=kind,
                mime_type=mime_type,
                size_bytes=len(content),
                status="attached",
            )
            refs[kind] = {
                "artifact_id": artifact_id,
                "filename": filename,
                "kind": kind,
                "mime_type": mime_type,
                "size_bytes": len(content),
                "url": await store.async_get_public_url("attachments", artifact_id, filename),
            }
        await db.commit()

    row = LLMProvider(
        provider_id=route,
        display_name=route,
        location="controller",
        backend="litellm",
        config={"preset": route}
        | (
            {"auth_config": {"mode": "secret", "secret_name": "anthropic"}}
            if route == "anthropic"
            else {}
        ),
        status="active",
    )
    model_info = MODELS[route]
    provider = LiteLLMProvider(factory, artifact_store=store)
    monkeypatch.setattr(
        provider, "_resolve_model_target", AsyncMock(return_value=(model_info.model_id, row))
    )
    monkeypatch.setattr(provider, "get_model_info", AsyncMock(return_value=model_info))
    monkeypatch.setattr(provider, "_resolve_provider_kwargs", AsyncMock(return_value={}))
    sent: list[Any] = []
    reply = {"choices": [{"message": {"content": '{"summary_text": "seen"}'}}]}

    async def litellm_completion(**kwargs: Any) -> Any:
        sent.append(deepcopy(kwargs["messages"]))
        if kwargs.get("stream"):
            return _stream_reply()
        return SimpleNamespace(model_dump=lambda: reply)

    class AnthropicClient:
        async def complete(self, context: Any, payload: Any, bundle: Any, **kwargs: Any) -> Any:
            sent.append(deepcopy(payload["messages"]))
            return reply

        async def stream(self, context: Any, payload: Any, bundle: Any, **kwargs: Any) -> Any:
            sent.append(deepcopy(payload["messages"]))
            yield {"choices": [{"index": 0, "delta": {"content": "seen"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider._litellm_transport, "completion", litellm_completion)
    monkeypatch.setattr(
        provider,
        "_native_anthropic_client",
        AsyncMock(return_value=(AnthropicClient(), "$credential:anthropic")),
    )
    try:
        yield SimpleNamespace(
            route=route,
            model_info=model_info,
            provider=provider,
            store=store,
            factory=factory,
            session=session,
            refs=refs,
            sent=sent,
        )
    finally:
        await provider.aclose()


async def _stream_reply() -> AsyncIterator[Any]:
    chunk = {"choices": [{"index": 0, "delta": {"content": "seen"}, "finish_reason": "stop"}]}
    yield SimpleNamespace(model_dump=lambda: chunk)


def _no_url(payload: Any) -> None:
    serialized = json.dumps(payload)
    assert "http://" not in serialized and "https://" not in serialized
    assert "file_url" not in serialized and "cognis_artifact" not in serialized


def _assert_inline(route: str, payload: list[dict[str, Any]], *, image: bool, pdf: bool) -> None:
    """Assert the provider payload holds the attachment bytes inline and no URL."""

    _no_url(payload)
    if route == "anthropic":
        blocks = [block for message in payload for block in message["content"]]
        images = [block for block in blocks if block["type"] == "image"]
        documents = [block for block in blocks if block["type"] == "document"]
        if image:
            assert [block["source"]["type"] for block in images] == ["base64"]
        if pdf:
            assert documents == [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": base64.b64encode(PDF_BYTES).decode(),
                    },
                    "title": "report.pdf",
                }
            ]
        return

    def no_fetch(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("LiteLLM tried to download an attachment URL")

    # Run LiteLLM's own Gemini conversion (the incident's call path) on the exact
    # outgoing messages; any URL would reach its blocking downloader.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(litellm_prompt_factory, "convert_url_to_base64", no_fetch)
        contents = _gemini_convert_messages_with_history(messages=deepcopy(payload))
    inline = [
        part["inline_data"] for item in contents for part in item["parts"] if "inline_data" in part
    ]
    assert not [part for item in contents for part in item["parts"] if "file_data" in part]
    mime_types = sorted(part["mime_type"] for part in inline)
    expected = sorted([*(["image/png"] if image else []), *(["application/pdf"] if pdf else [])])
    assert mime_types == expected
    if pdf:
        pdf_part = next(part for part in inline if part["mime_type"] == "application/pdf")
        assert base64.b64decode(pdf_part["data"]) == PDF_BYTES


@pytest.mark.parametrize("runtime", ["gemini", "anthropic"], indirect=True)
async def test_chat_attachments_reach_provider_inline(runtime: SimpleNamespace) -> None:
    events = [
        {
            "seq": 1,
            "type": "user_message",
            "data": {
                "content": "Compare these.",
                "attachments": [runtime.refs["image"], runtime.refs["pdf"]],
            },
        }
    ]
    messages = events_to_messages(events, model_info=runtime.model_info)
    # Canonical history keeps references, never inlined bytes.
    assert "base64" not in json.dumps(messages)

    await runtime.provider.generate(
        messages,
        model=runtime.model_info.model_id,
        provider_id=runtime.route,
        acting_user_email=OWNER,
        cognis_conversation_id="conv-owner",
        cognis_agent_id="agent-owner",
        cognis_session_id=runtime.session.session_id,
    )

    assert len(runtime.sent) == 1
    _assert_inline(runtime.route, runtime.sent[0], image=True, pdf=True)


@pytest.mark.parametrize("runtime", ["gemini"], indirect=True)
async def test_streamed_chat_delivers_artifact_image_inline(runtime: SimpleNamespace) -> None:
    events = [
        {
            "seq": 1,
            "type": "user_message",
            "data": {"content": "Describe this.", "attachments": [runtime.refs["image"]]},
        }
    ]
    messages = events_to_messages(events, model_info=runtime.model_info)

    async for _chunk in runtime.provider.stream_generate(
        messages,
        model=runtime.model_info.model_id,
        provider_id=runtime.route,
        acting_user_email=OWNER,
        cognis_conversation_id="conv-owner",
        cognis_agent_id="agent-owner",
        cognis_session_id=runtime.session.session_id,
    ):
        pass

    assert len(runtime.sent) == 1
    _assert_inline(runtime.route, runtime.sent[0], image=True, pdf=False)


@pytest.mark.parametrize("runtime", ["anthropic"], indirect=True)
@pytest.mark.parametrize("reported_size", ["accurate", "stale"])
async def test_published_html_is_bounded_live_and_on_cold_replay(
    runtime: SimpleNamespace, reported_size: str
) -> None:
    large = b"<p>large HTML payload</p>" * 100_000
    small = b"<p>Small HTML payload</p>"
    refs = []
    async with runtime.factory() as db:
        for filename, content in (("large.html", large), ("small.html", small)):
            artifact_id = f"art_{uuid.uuid4().hex}"
            size = 1 if filename == "large.html" and reported_size == "stale" else len(content)
            await runtime.store.async_save(
                "attachments", artifact_id, filename, content, "text/html"
            )
            await create_artifact_record(
                db,
                artifact_id=artifact_id,
                namespace="attachments",
                object_id=artifact_id,
                filename=filename,
                owner_email=OWNER,
                conversation_id="conv-owner",
                session_id=runtime.session.session_id,
                purpose="artifact_publish",
                kind="file",
                mime_type="text/html",
                size_bytes=size,
                status="attached",
            )
            refs.append(
                {
                    "artifact_id": artifact_id,
                    "filename": filename,
                    "kind": "file",
                    "mime_type": "text/html",
                    "size_bytes": size,
                    "url": await runtime.store.async_get_public_url(
                        "attachments", artifact_id, filename
                    ),
                }
            )
        await db.commit()
    large_ref = refs[0]
    guardrails = _RecordingGuardrails()
    loop = AgentLoop(
        providers=SimpleNamespace(llm=runtime.provider, guardrails=guardrails),
        session_manager=_NoopSessionManager(),
        session_cache=_NoopSessionCache(),
        context_assembler=_FakeContextAssembler(),
        compaction_strategy=SimpleNamespace(),
        tool_router=SimpleNamespace(),
        remember_queue=_NoopRememberQueue(),
        event_bus=_NoopEventBus(),
        session_lock=SessionLock(),
        pause_waiter=PauseWaiter(),
    )
    ctx = StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=_SessionStub(
            session_id=runtime.session.session_id,
            intaris_session_id=runtime.session.session_id,
            user_email=OWNER,
        ),
        conversation=SimpleNamespace(conversation_id="conv-owner"),
        agent=AgentDefinition(agent_id="agent-owner", owner_email=OWNER, name="Agent"),
        policy=CHAT_POLICY,
    )
    ctx.current_model_info = runtime.model_info
    call_id = "publish-call"
    events = [
        SessionEvent(type="user_message", data={"content": "Publish the reports."}),
        SessionEvent(
            type="tool_call",
            data={"name": "artifact_publish", "call_id": call_id, "arguments": {}},
        ),
    ]
    live = events_to_messages(events, model_info=runtime.model_info)
    await loop._finalize_regular_tool_result(
        ctx,
        tc=ToolCall(call_id=call_id, name="artifact_publish", arguments={}),
        tool_id="builtin:artifact_publish",
        result=ToolResult(
            output=json.dumps({"status": "saved"}),
            attachments=[*refs, runtime.refs["image"]],
        ),
        events_to_record=events,
        messages=live,
        collected_attachments=[],
        pending_assistant_attachments=[],
        promoted_tool_ids=set(),
        activated_tool_ids=set(),
        on_token=None,
        on_tool_result=None,
    )
    cold = events_to_messages(
        [
            dict(event.model_dump(), seq=index)
            for index, event in enumerate([*guardrails.recorded_events, *events], 1)
        ],
        model_info=runtime.model_info,
    )
    for request_number, messages in enumerate((live, cold), 1):
        attachment_messages = [
            message for message in messages if message.get("_tool_attachment_context")
        ]
        assert len(attachment_messages) == 1
        assert (large_ref["url"] in json.dumps(attachment_messages)) == (reported_size == "stale")
        stream = runtime.provider.stream_generate(
            messages,
            model=runtime.model_info.model_id,
            provider_id=runtime.route,
            acting_user_email=OWNER,
            cognis_conversation_id="conv-owner",
            cognis_agent_id="agent-owner",
            cognis_session_id=runtime.session.session_id,
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "artifact_publish",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        )
        chunks = [chunk async for chunk in stream]
        assert all(not chunk.get("error") for chunk in chunks)
        choices = [choice for chunk in chunks for choice in chunk.get("choices", [])]
        assert choices[-1]["finish_reason"] == "stop"
        assert len(runtime.sent) == request_number
        payload = runtime.sent[-1]
        _no_url(payload)
        blocks = [block for message in payload for block in message["content"]]
        assert [block["title"] for block in blocks if block["type"] == "document"] == ["small.html"]
        assert (
            next(block for block in blocks if block["type"] == "document")["source"]["data"]
            == small.decode()
        )
        assert any(block["type"] == "image" for block in blocks)
        assert any(
            all(
                value in block.get("text", "")
                for value in (
                    "artifact_read",
                    large_ref["artifact_id"],
                    "large.html",
                    "text/html",
                    str(len(large)),
                )
            )
            for block in blocks
        )


@pytest.mark.parametrize("runtime", ["gemini", "anthropic"], indirect=True)
@pytest.mark.parametrize("kind", ["image", "pdf"])
async def test_artifact_read_analysis_reaches_provider_inline(
    runtime: SimpleNamespace, kind: str
) -> None:
    result = await handle_artifact_tool(
        "artifact_read",
        {
            "artifact_id": runtime.refs[kind]["artifact_id"],
            "output_schema": {
                "type": "object",
                "properties": {"summary_text": {"type": "string"}},
                "required": ["summary_text"],
            },
        },
        llm=runtime.provider,
        artifact_store=runtime.store,
        session_factory=runtime.factory,
        user_email=OWNER,
        current_model=runtime.model_info.model_id,
        current_provider_id=runtime.route,
        runtime_metadata={
            "conversation_id": "conv-owner",
            "agent_id": "agent-owner",
            "session_id": runtime.session.session_id,
        },
    )

    assert not result.is_error, result.output
    assert len(runtime.sent) == 1
    _assert_inline(runtime.route, runtime.sent[0], image=kind == "image", pdf=kind == "pdf")


@pytest.mark.parametrize("runtime", ["gemini", "anthropic"], indirect=True)
async def test_remote_media_urls_are_withheld_at_the_provider_boundary(
    runtime: SimpleNamespace,
) -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is in these?"},
                {"type": "image_url", "image_url": {"url": "https://images.example/cat.png"}},
                {"type": "image_url", "image_url": "http://10.0.0.5/internal.png"},
                {
                    "type": "file",
                    "file": {"file_url": "https://docs.example/a.pdf", "filename": "a.pdf"},
                },
                {"type": "file", "file": {"file_data": "https://docs.example/b.pdf"}},
                {"type": "image", "source": {"type": "url", "url": "https://images.example/d.png"}},
            ],
        }
    ]

    await runtime.provider.generate(
        messages,
        model=runtime.model_info.model_id,
        provider_id=runtime.route,
        acting_user_email=OWNER,
        cognis_conversation_id="conv-owner",
        cognis_agent_id="agent-owner",
    )

    payload = runtime.sent[0]
    _assert_inline(runtime.route, payload, image=False, pdf=False)
    assert json.dumps(payload).count("was not sent to the model") == 5
