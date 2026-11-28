"""Ollama inference through LiteLLM's native ``ollama_chat`` route.

Requests are asserted at the HTTP boundary (respx) so the real LiteLLM
transformation and stream parser run, not mocked SDK arguments.
"""

from __future__ import annotations

import json
from typing import Any

import litellm
import pytest
import respx

from cognis.providers.llm.litellm import LiteLLMProvider
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Base, LLMProvider

OLLAMA = "http://ollama.test:11434"
WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


@pytest.fixture(autouse=True)
def use_httpx_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    # respx intercepts HTTPX, not LiteLLM's optional aiohttp transport.
    monkeypatch.setattr(litellm, "disable_aiohttp_transport", True)


async def _provider_with(tmp_path: Any, **row: Any) -> tuple[Any, LiteLLMProvider]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/cognis.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)
    router = row.pop("inference_router", None)
    async with session_factory() as session:
        session.add(
            LLMProvider(
                provider_id="ollama",
                display_name="Ollama",
                backend="litellm",
                is_default=True,
                status="active",
                **row,
            )
        )
        await session.commit()
    return engine, LiteLLMProvider(session_factory, inference_router=router)


def _ndjson(*lines: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def _show(capabilities: list[str], context_length: int = 65536) -> dict[str, Any]:
    return {
        "capabilities": capabilities,
        "details": {"family": "qwen35", "parameter_size": "9B"},
        "model_info": {"qwen35.context_length": context_length},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keep_alive", "context_window_limit", "expected_keep_alive", "expected_num_ctx"),
    [
        (None, None, None, 65536),
        ("30m", 8192, "30m", 8192),
        ("-1", 32768, -1, 32768),
    ],
)
async def test_stream_uses_api_chat_with_tools_num_ctx_and_keep_alive(
    tmp_path: Any,
    keep_alive: str | None,
    context_window_limit: int | None,
    expected_keep_alive: str | int | None,
    expected_num_ctx: int,
) -> None:
    config: dict[str, Any] = {
        "preset": "ollama",
        "base_url": OLLAMA,
        "default_model": "ollama/small:9b",
        "models": [{"model_id": "ollama/small:9b"}],
    }
    if keep_alive is not None:
        config["keep_alive"] = keep_alive
    engine, provider = await _provider_with(tmp_path, location="controller", config=config)

    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{OLLAMA}/api/show").respond(200, json=_show(["completion", "tools"]))
        # Ollama emits each tool call complete; parallel calls may arrive in
        # separate chunks and must not collapse into one call downstream.
        chat = mock.post(f"{OLLAMA}/api/chat").respond(
            200,
            content=_ndjson(
                {
                    "model": "small:9b",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"function": {"name": "get_weather", "arguments": {"city": "Prague"}}}
                        ],
                    },
                    "done": False,
                },
                {
                    "model": "small:9b",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"function": {"name": "get_weather", "arguments": {"city": "Brno"}}}
                        ],
                    },
                    "done": False,
                },
                {
                    "model": "small:9b",
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 120,
                    "eval_count": 30,
                },
            ),
            headers={"content-type": "application/x-ndjson"},
        )
        chunks = [
            chunk
            async for chunk in provider.stream_generate(
                messages=[{"role": "user", "content": "Weather in Prague and Brno?"}],
                tools=[WEATHER_TOOL],
                _cognis_context_window_limit=context_window_limit,
            )
        ]

    payload = json.loads(chat.calls.last.request.content)
    assert payload["model"] == "small:9b"
    assert payload["stream"] is True
    assert payload["tools"][0]["function"]["name"] == "get_weather"
    # Only Ollama runtime options: nothing from LiteLLM or Cognis config classes.
    assert set(payload["options"]) == {"num_ctx", "num_predict"}
    assert payload["options"]["num_ctx"] == expected_num_ctx
    assert payload.get("keep_alive") == expected_keep_alive

    calls: dict[int, dict[str, Any]] = {}
    for chunk in chunks:
        for choice in chunk.get("choices") or []:
            for call in (choice.get("delta") or {}).get("tool_calls") or []:
                calls[call["index"]] = call
    assert sorted(calls) == [0, 1]
    assert calls[0]["id"] != calls[1]["id"]
    assert [json.loads(calls[i]["function"]["arguments"]) for i in (0, 1)] == [
        {"city": "Prague"},
        {"city": "Brno"},
    ]
    usage = next(chunk["usage"] for chunk in reversed(chunks) if chunk.get("usage"))
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (120, 30)
    await engine.dispose()


@pytest.mark.asyncio
async def test_generate_returns_tool_call_and_usage_from_api_chat(tmp_path: Any) -> None:
    engine, provider = await _provider_with(
        tmp_path,
        location="controller",
        config={
            "preset": "ollama",
            "base_url": OLLAMA,
            "default_model": "ollama/small:9b",
            "models": [{"model_id": "ollama/small:9b"}],
        },
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{OLLAMA}/api/show").respond(200, json=_show(["completion", "tools"]))
        chat = mock.post(f"{OLLAMA}/api/chat").respond(
            200,
            json={
                "model": "small:9b",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "get_weather", "arguments": {"city": "Prague"}}}
                    ],
                },
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 120,
                "eval_count": 30,
            },
        )
        result = await provider.generate(
            messages=[{"role": "user", "content": "Weather in Prague?"}],
            tools=[WEATHER_TOOL],
        )

    assert json.loads(chat.calls.last.request.content)["stream"] is False
    tool_call = result["choices"][0]["message"]["tool_calls"][0]
    assert tool_call["function"]["name"] == "get_weather"
    assert json.loads(tool_call["function"]["arguments"]) == {"city": "Prague"}
    assert (result["usage"]["prompt_tokens"], result["usage"]["completion_tokens"]) == (120, 30)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "reasoning_effort", "expected_think"),
    [
        # Boolean-thinking models can switch thinking off.
        ("thinker:9b", "none", False),
        ("thinker:9b", "high", True),
        # GPT-OSS takes only levels and cannot disable thinking (Ollama docs).
        ("gpt-oss:20b", "none", "low"),
        ("gpt-oss:20b", "high", "high"),
    ],
)
async def test_reasoning_effort_maps_to_valid_think_value(
    tmp_path: Any, model_name: str, reasoning_effort: str, expected_think: bool | str
) -> None:
    engine, provider = await _provider_with(
        tmp_path,
        location="controller",
        config={
            "preset": "ollama",
            "base_url": OLLAMA,
            "default_model": f"ollama/{model_name}",
            "models": [{"model_id": f"ollama/{model_name}"}],
        },
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{OLLAMA}/api/show").respond(
            200, json=_show(["completion", "tools", "thinking"])
        )
        chat = mock.post(f"{OLLAMA}/api/chat").respond(
            200,
            json={
                "model": model_name,
                "message": {"role": "assistant", "content": "Hi."},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 5,
                "eval_count": 2,
            },
        )
        await provider.generate(
            messages=[{"role": "user", "content": "Hi"}], reasoning_effort=reasoning_effort
        )

    assert json.loads(chat.calls.last.request.content)["think"] == expected_think
    await engine.dispose()


@pytest.mark.asyncio
async def test_follow_up_request_carries_parallel_tool_calls_and_results(
    tmp_path: Any,
) -> None:
    engine, provider = await _provider_with(
        tmp_path,
        location="controller",
        config={
            "preset": "ollama",
            "base_url": OLLAMA,
            "default_model": "ollama/small:9b",
            "models": [{"model_id": "ollama/small:9b"}],
        },
    )
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "Weather in Prague and Brno?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_prg",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Prague"}'},
                },
                {
                    "id": "call_brn",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Brno"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_prg", "content": '{"temp": 3}'},
        {"role": "tool", "tool_call_id": "call_brn", "content": '{"temp": 5}'},
    ]
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{OLLAMA}/api/show").respond(200, json=_show(["completion", "tools"]))
        chat = mock.post(f"{OLLAMA}/api/chat").respond(
            200,
            json={
                "model": "small:9b",
                "message": {"role": "assistant", "content": "Prague 3, Brno 5."},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 50,
                "eval_count": 8,
            },
        )
        await provider.generate(messages=history, tools=[WEATHER_TOOL])

    messages = json.loads(chat.calls.last.request.content)["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "tool", "tool"]
    assert messages[1]["tool_calls"] == [
        {
            "id": "call_prg",
            "function": {"index": 0, "name": "get_weather", "arguments": {"city": "Prague"}},
        },
        {
            "id": "call_brn",
            "function": {"index": 1, "name": "get_weather", "arguments": {"city": "Brno"}},
        },
    ]
    assert [(m["tool_call_id"], m["tool_name"], m["content"]) for m in messages[2:]] == [
        ("call_prg", "get_weather", '{"temp": 3}'),
        ("call_brn", "get_weather", '{"temp": 5}'),
    ]
    await engine.dispose()


@pytest.mark.asyncio
async def test_thinking_model_streams_reasoning_on_api_chat(tmp_path: Any) -> None:
    engine, provider = await _provider_with(
        tmp_path,
        location="controller",
        config={
            "preset": "ollama",
            "base_url": OLLAMA,
            "default_model": "ollama/thinker:9b",
            "models": [{"model_id": "ollama/thinker:9b"}],
        },
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{OLLAMA}/api/show").respond(
            200, json=_show(["completion", "tools", "thinking"])
        )
        chat = mock.post(f"{OLLAMA}/api/chat").respond(
            200,
            content=_ndjson(
                {
                    "model": "thinker:9b",
                    "message": {"role": "assistant", "content": "", "thinking": "Check."},
                    "done": False,
                },
                {
                    "model": "thinker:9b",
                    "message": {"role": "assistant", "content": "Done."},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 10,
                    "eval_count": 4,
                },
            ),
            headers={"content-type": "application/x-ndjson"},
        )
        chunks = [
            chunk
            async for chunk in provider.stream_generate(
                messages=[{"role": "user", "content": "Hi"}],
                reasoning_effort="low",
            )
        ]

    payload = json.loads(chat.calls.last.request.content)
    assert payload["think"]
    deltas = [
        choice.get("delta") or {} for chunk in chunks for choice in chunk.get("choices") or []
    ]
    assert "".join(delta.get("reasoning_content") or "" for delta in deltas) == "Check."
    assert "".join(delta.get("content") or "" for delta in deltas) == "Done."
    await engine.dispose()


@pytest.mark.asyncio
async def test_executor_stream_reports_ollama_chat_performance() -> None:
    from cognis.executor.backends.litellm import LiteLLMExecutorBackend
    from cognis.executor.inference_types import CognisInferenceRequest

    with respx.mock() as mock:
        mock.post(f"{OLLAMA}/api/chat").respond(
            200,
            content=_ndjson(
                {"model": "m", "message": {"role": "assistant", "content": "hi"}, "done": False},
                {
                    "model": "m",
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 100,
                    "prompt_eval_duration": 2_000_000_000,
                    "eval_count": 20,
                    "eval_duration": 1_000_000_000,
                    "load_duration": 500_000_000,
                    "total_duration": 4_000_000_000,
                },
            ),
            headers={"content-type": "application/x-ndjson"},
        )
        chunks = [
            chunk
            async for chunk in LiteLLMExecutorBackend().stream_complete(
                CognisInferenceRequest(
                    model="ollama_chat/m",
                    messages=[{"role": "user", "content": "hi"}],
                    request_kwargs={
                        "api_base": OLLAMA,
                        "num_ctx": 4096,
                        "stream_options": {"include_usage": True},
                    },
                )
            )
        ]

    performance = chunks[-1]["backend_metadata"]["performance"]
    assert performance["runtime"] == "Ollama"
    assert performance["prompt_tokens_per_second"] == 50.0
    assert performance["generation_tokens_per_second"] == 20.0
    assert performance["load_duration_seconds"] == 0.5
    assert performance["total_duration_seconds"] == 4.0


@pytest.fixture
def original_ollama_chat_config(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Undo the adapter so a test can install it over changed LiteLLM internals."""
    from litellm.llms.ollama.chat import transformation

    from cognis.providers.llm import ollama

    monkeypatch.setattr(litellm, "OllamaChatConfig", transformation.OllamaChatConfig)
    monkeypatch.setattr(ollama, "_installed_adapter", None)
    return transformation.OllamaChatConfig


def test_adapter_rejects_changed_litellm_signature(
    original_ollama_chat_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cognis.providers.llm.ollama import (
        OllamaAdapterMismatch,
        install_ollama_chat_tool_history,
    )

    def transform_request(self: Any, model: str, messages: list[Any], **kwargs: Any) -> Any:
        raise AssertionError("not called")

    monkeypatch.setattr(original_ollama_chat_config, "transform_request", transform_request)
    with pytest.raises(OllamaAdapterMismatch) as raised:
        install_ollama_chat_tool_history()

    message = str(raised.value)
    assert "Cognis Ollama tool-history adapter" in message
    assert "OllamaChatConfig.transform_request" in message
    assert "1.82.x" in message
    assert "remove the adapter once" in message
    assert litellm.OllamaChatConfig is original_ollama_chat_config


def test_adapter_rejects_changed_litellm_message_count(
    original_ollama_chat_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cognis.providers.llm.ollama import (
        OllamaAdapterMismatch,
        install_ollama_chat_tool_history,
    )

    install_ollama_chat_tool_history()

    def transform_request(
        self: Any,
        model: str,
        messages: list[Any],
        optional_params: dict[str, Any],
        litellm_params: dict[str, Any],
        headers: dict[str, Any],
    ) -> dict[str, Any]:
        # A LiteLLM that merges or drops messages breaks positional matching.
        return {"model": model, "messages": [{"role": "user", "content": "merged"}]}

    monkeypatch.setattr(original_ollama_chat_config, "transform_request", transform_request)
    with pytest.raises(OllamaAdapterMismatch, match="returned 1 messages for 2 input messages"):
        litellm.OllamaChatConfig().transform_request(
            "small:9b",
            [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}],
            {},
            {},
            {},
        )


class _ExecutorDiscovery:
    """Executor discovery RPC returning what an older executor reports."""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.calls = 0

    async def discover_models(self, **_kwargs: Any) -> list[dict[str, Any]]:
        self.calls += 1
        return self.entries


def _executor_entry(name: str, capabilities: list[str], context_length: int) -> dict[str, Any]:
    return {
        "model_id": f"ollama/{name}",
        "name": name,
        "provider_metadata": {
            "provider": "ollama",
            "name": name,
            **_show(capabilities, context_length),
        },
    }


@pytest.mark.asyncio
async def test_executor_catalog_reflects_installed_model_and_gates_capabilities(
    tmp_path: Any,
) -> None:
    installed = "hf.co/acme/Ornith-9B-GGUF:Q4_K_M"
    discovery = _ExecutorDiscovery(
        [
            _executor_entry(installed, ["completion", "tools", "thinking"], 262144),
            _executor_entry("plain:3b", ["completion"], 32768),
        ]
    )
    engine, provider = await _provider_with(
        tmp_path,
        location="executor",
        inference_router=discovery,
        config={
            "preset": "ollama",
            "base_url": "http://localhost:11434",
            "executor_id": "mac",
            "default_model": "ollama/plain:3b",
            "models": [
                # Managed deployments register the bare installed name.
                {"model_id": installed, "cognis_manual_reference": True},
                # Stale snapshot: claims tools and an old, smaller maximum.
                {
                    "model_id": "ollama/plain:3b",
                    "supports_tools": True,
                    "context_window": 131072,
                    "max_context_window": 131072,
                },
            ],
        },
    )

    discovered = await provider.discover_models("ollama")
    assert sorted(entry["model_id"] for entry in discovered) == sorted(
        [installed, "ollama/plain:3b"]
    )

    info = await provider.get_model_info(installed, provider_id="ollama")
    assert info.max_context_window == 262144
    assert info.context_window == 262144
    assert info.supports_tools and info.supports_parallel_tools
    assert info.supports_reasoning

    plain = await provider.get_model_info("ollama/plain:3b", provider_id="ollama")
    assert plain.supports_tools is False
    assert plain.supports_reasoning is False
    assert plain.max_context_window == 32768
    assert plain.context_window == 32768
    await engine.dispose()
