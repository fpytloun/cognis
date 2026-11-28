"""Shared Ollama model discovery and request-mapping helpers.

Discovery is intentionally limited to read-only Ollama endpoints:
``GET /api/tags`` and ``POST /api/show``.  The helpers are used from both the
controller-side provider and executor-side discovery RPC so Cognis derives the
same model metadata regardless of where Ollama is reachable.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import httpx

from cognis import json_codec as json


def is_ollama_remote(preset: str, base_url: str) -> bool:
    return preset.strip().lower() == "ollama" or "ollama" in base_url.lower()


def ollama_base_url(base_url: str) -> str:
    return base_url.rstrip("/") or "http://localhost:11434"


_OLLAMA_ROUTE_PREFIXES = ("ollama_chat/", "ollama/")


def ollama_model_name(model_id: str) -> str:
    """Return the Ollama runtime name for a catalog ID or LiteLLM wire model."""
    for prefix in _OLLAMA_ROUTE_PREFIXES:
        if model_id.startswith(prefix):
            return model_id[len(prefix) :]
    return model_id


def ollama_model_id(model_name: str) -> str:
    return model_name if model_name.startswith("ollama/") else f"ollama/{model_name}"


def ollama_chat_wire_model(model_id: str) -> str:
    """Map any Ollama catalog ID to LiteLLM's native ``/api/chat`` route."""
    return f"ollama_chat/{ollama_model_name(model_id)}"


def ollama_embedding_wire_model(model_id: str) -> str:
    """Map any Ollama catalog ID to LiteLLM's ``/api/embed`` route."""
    return f"ollama/{ollama_model_name(model_id)}"


def ollama_requires_think_level(model_id: str) -> bool:
    """Whether the model accepts only named ``think`` levels, never booleans.

    Ollama documents GPT-OSS as taking ``low``/``medium``/``high`` with no way
    to disable thinking.  LiteLLM forwards the reasoning effort verbatim for
    the same name rule, so a disabled effort must become the lowest level.
    """
    return ollama_model_name(model_id).startswith("gpt-oss")


def ollama_tool_history_fields(messages: list[Any]) -> list[dict[str, Any]]:
    """Return the Ollama tool fields for each OpenAI-format chat message.

    Assistant messages carry ``tool_calls`` with parsed arguments; tool results
    carry ``tool_call_id`` and the ``tool_name`` of the call they answer.
    """
    names_by_id: dict[str, str] = {}
    fields: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            dump = getattr(message, "model_dump", None)
            message = dump(exclude_none=True) if callable(dump) else {}
        extra: dict[str, Any] = {}
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            converted = []
            for index, call in enumerate(tool_calls):
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    arguments = json.loads(arguments) if arguments.strip() else {}
                name = str(function.get("name") or "")
                ollama_call: dict[str, Any] = {
                    "function": {"index": index, "name": name, "arguments": arguments or {}}
                }
                if call.get("id"):
                    ollama_call["id"] = call["id"]
                    names_by_id[call["id"]] = name
                converted.append(ollama_call)
            extra["tool_calls"] = converted
        tool_call_id = message.get("tool_call_id")
        if message.get("role") == "tool" and isinstance(tool_call_id, str):
            extra["tool_call_id"] = tool_call_id
            tool_name = message.get("name") or names_by_id.get(tool_call_id)
            if tool_name:
                extra["tool_name"] = tool_name
        fields.append(extra)
    return fields


_OLLAMA_TIMING_FIELDS = (
    "total_duration",
    "load_duration",
    "prompt_eval_count",
    "prompt_eval_duration",
    "eval_count",
    "eval_duration",
)


_ADAPTER_SUPPORTED_LITELLM = "1.82.x (verified with 1.82.6)"
_ADAPTER_REMOVAL = (
    "remove the adapter once the locked LiteLLM ollama_chat provider emits assistant "
    "tool_calls, tool_call_id/tool_name and done-chunk timing itself "
    "(tool calls are fixed upstream after 1.82.6)"
)
_EXPECTED_PARAMETERS = {
    "OllamaChatConfig.transform_request": (
        "self",
        "model",
        "messages",
        "optional_params",
        "litellm_params",
        "headers",
    ),
    "OllamaChatConfig.get_model_response_iterator": (
        "self",
        "streaming_response",
        "sync_stream",
        "json_mode",
    ),
    "OllamaChatCompletionResponseIterator.chunk_parser": ("self", "chunk"),
}
# The installed adapter class.  Not a class attribute: LiteLLM's get_config()
# serializes plain class attributes into Ollama's request ``options``.
_installed_adapter: type | None = None


class OllamaAdapterMismatch(RuntimeError):
    """LiteLLM internals differ from what the Ollama tool-history adapter wraps."""


def _adapter_mismatch(detail: str) -> OllamaAdapterMismatch:
    try:
        from importlib.metadata import version

        installed = version("litellm")
    except Exception:
        installed = "unknown"
    return OllamaAdapterMismatch(
        f"Cognis Ollama tool-history adapter is incompatible with LiteLLM {installed}: "
        f"{detail}. It supports LiteLLM {_ADAPTER_SUPPORTED_LITELLM}; re-check "
        f"cognis/providers/llm/ollama.py against the new LiteLLM or {_ADAPTER_REMOVAL}."
    )


def install_ollama_chat_tool_history() -> None:
    """Adapt LiteLLM's ``ollama_chat`` provider to what Cognis needs.

    LiteLLM 1.82.6 ``OllamaChatConfig.transform_request`` converts assistant
    ``tool_calls`` but drops them, and tool-result identity, from the outgoing
    messages, so the request after tool execution loses which call each result
    answers.  Its stream parser also drops Ollama's timing fields.  The
    subclasses restore both on LiteLLM's own output; remove them once the
    locked LiteLLM emits these fields (tool calls are fixed upstream after
    1.82.6).  Idempotent; affects only the ``ollama_chat`` provider.  Raises
    ``OllamaAdapterMismatch`` when the wrapped LiteLLM internals change.
    """
    global _installed_adapter
    import inspect

    import litellm

    if _installed_adapter is not None and litellm.OllamaChatConfig is _installed_adapter:
        return
    try:
        from litellm.llms.ollama.chat.transformation import (
            OllamaChatCompletionResponseIterator,
            OllamaChatConfig,
        )
    except ImportError as exc:
        raise _adapter_mismatch(f"cannot import the ollama_chat transformation ({exc})") from exc
    owners = {
        "OllamaChatConfig": OllamaChatConfig,
        "OllamaChatCompletionResponseIterator": OllamaChatCompletionResponseIterator,
    }
    for qualified, expected in _EXPECTED_PARAMETERS.items():
        owner, method = qualified.split(".")
        function = getattr(owners[owner], method, None)
        actual = tuple(inspect.signature(function).parameters) if callable(function) else None
        if actual != expected:
            raise _adapter_mismatch(f"{qualified} parameters are {actual}, expected {expected}")

    class CognisOllamaChatResponseIterator(OllamaChatCompletionResponseIterator):
        def chunk_parser(self, chunk: dict[str, Any]) -> Any:
            parsed = super().chunk_parser(chunk)
            if chunk.get("done"):
                # LiteLLM drops Ollama's done-chunk timing; the generation
                # performance observer finds these keys anywhere in the chunk.
                parsed.provider_specific_fields = {
                    "ollama": {key: chunk[key] for key in _OLLAMA_TIMING_FIELDS if key in chunk}
                }
            return parsed

    class CognisOllamaChatConfig(OllamaChatConfig):
        def get_model_response_iterator(
            self,
            streaming_response: Any,
            sync_stream: bool,
            json_mode: bool | None = False,
        ) -> Any:
            return CognisOllamaChatResponseIterator(
                streaming_response=streaming_response,
                sync_stream=sync_stream,
                json_mode=json_mode,
            )

        def transform_request(
            self,
            model: str,
            messages: list[Any],
            optional_params: dict[str, Any],
            litellm_params: dict[str, Any],
            headers: dict[str, Any],
        ) -> dict[str, Any]:
            # Read before LiteLLM rewrites assistant tool_calls in place.
            fields = ollama_tool_history_fields(messages)
            data = super().transform_request(
                model, messages, optional_params, litellm_params, headers
            )
            ollama_messages = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(ollama_messages, list) or len(ollama_messages) != len(fields):
                count = len(ollama_messages) if isinstance(ollama_messages, list) else None
                raise _adapter_mismatch(
                    f"transform_request returned {count} messages for {len(fields)} "
                    "input messages, so tool fields cannot be matched"
                )
            for ollama_message, extra in zip(ollama_messages, fields, strict=True):
                ollama_message.update(extra)
            return data

    litellm.OllamaChatConfig = CognisOllamaChatConfig  # type: ignore[misc]
    _installed_adapter = CognisOllamaChatConfig


def _json_safe_model_value(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe_model_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe_model_value(item) for item in value]
    try:
        dumped = json.dumps(value, default=str)
        return json.loads(dumped)
    except Exception:
        return str(value)


def _coerce_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _ollama_max_context_window(show: dict[str, Any]) -> tuple[int | None, str | None]:
    model_info = show.get("model_info")
    if not isinstance(model_info, dict):
        return None, None
    preferred_suffixes = (".context_length", ".max_context_length")
    for suffix in preferred_suffixes:
        for key, value in model_info.items():
            if str(key).endswith(suffix):
                parsed = _coerce_positive_int(value)
                if parsed is not None:
                    return parsed, f"model_info.{key}"
    for key in ("context_length", "max_context_length", "num_ctx"):
        parsed = _coerce_positive_int(model_info.get(key))
        if parsed is not None:
            return parsed, f"model_info.{key}"
    return None, None


def _ollama_parameters(show: dict[str, Any]) -> dict[str, str]:
    parameters = show.get("parameters")
    if isinstance(parameters, dict):
        return {str(key): str(value) for key, value in parameters.items()}
    if not isinstance(parameters, str):
        return {}

    parsed: dict[str, str] = {}
    for raw_line in parameters.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition(" ")
        if key and value:
            parsed[key] = value.strip()
    return parsed


def _ollama_runtime_context_window(
    show: dict[str, Any], max_context_window: int | None
) -> tuple[int | None, str | None]:
    num_ctx = _coerce_positive_int(_ollama_parameters(show).get("num_ctx"))
    if num_ctx is not None:
        return num_ctx, "parameters.num_ctx"
    # Cognis sends num_ctx with every request, so Ollama's server default does
    # not bound the window; without a Modelfile value the model maximum applies.
    if max_context_window is not None:
        return max_context_window, "model_info.max_context_window"
    return None, None


def normalize_ollama_model_info(
    model_id: str,
    *,
    tag: dict[str, Any] | None = None,
    show: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tag = tag or {}
    show = show or {}
    model_name = ollama_model_name(model_id)
    normalized: dict[str, Any] = {
        "model_id": model_id,
        "name": model_name,
        "display_name": model_name,
        "source": "ollama",
        "confidence": "live" if show else "discovered",
    }
    max_context_window, max_context_source = _ollama_max_context_window(show)
    context_window: int | None = None
    context_source: str | None = None
    if show:
        context_window, context_source = _ollama_runtime_context_window(show, max_context_window)
    if max_context_window is not None:
        normalized["max_context_window"] = max_context_window
        if context_window is not None:
            context_window = min(context_window, max_context_window)
    if context_window is not None:
        normalized["context_window"] = context_window
        normalized["max_input_tokens"] = context_window
        normalized["runtime_metadata"] = {
            "provider": "ollama",
            "model_name": model_name,
            "num_ctx": context_window,
            "context_source": context_source,
        }
    capabilities = show.get("capabilities")
    if isinstance(capabilities, list):
        capability_values = {str(item).lower() for item in capabilities}
        normalized["supports_tools"] = "tools" in capability_values
        normalized["supports_parallel_tools"] = "tools" in capability_values
        normalized["supports_reasoning"] = "thinking" in capability_values
        normalized["supports_vision"] = "vision" in capability_values
        normalized["supports_embedding"] = "embedding" in capability_values
        normalized["supports_streaming"] = (
            "completion" in capability_values or "chat" in capability_values
        )
    elif "embed" in model_name.lower():
        normalized["supports_embedding"] = True
    details = show.get("details") if isinstance(show.get("details"), dict) else tag.get("details")
    provider_metadata: dict[str, Any] = {
        "provider": "ollama",
        "source": "ollama:/api/tags+show" if show else "ollama:/api/tags",
        "name": model_name,
    }
    for key in ("digest", "size", "modified_at"):
        if tag.get(key) is not None:
            provider_metadata[key] = tag[key]
    if isinstance(details, dict):
        provider_metadata["details"] = details
    if isinstance(show.get("parameters"), (str, dict)):
        provider_metadata["parameters"] = show["parameters"]
    if isinstance(capabilities, list):
        provider_metadata["capabilities"] = [str(item) for item in capabilities]
    model_info = show.get("model_info")
    if isinstance(model_info, dict):
        provider_metadata["model_info"] = model_info
    if max_context_source is not None:
        provider_metadata["max_context_source"] = max_context_source
    normalized["provider_metadata"] = _json_safe_model_value(provider_metadata)
    return normalized


def ollama_keep_alive(value: Any) -> str | int | None:
    """Normalize the provider ``keep_alive`` setting for Ollama requests.

    Ollama accepts a duration string (``"30m"``) or a number of seconds, where
    a negative number keeps the model loaded indefinitely.  Integer strings
    from free-form settings are sent as numbers because Ollama rejects
    unit-less duration strings.  ``None`` means "use the server default".
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


OLLAMA_RUNTIME_CAPABILITIES = (
    "supports_tools",
    "supports_parallel_tools",
    "supports_reasoning",
    "supports_vision",
)
_SHOW_FIELDS = ("parameters", "capabilities", "model_info", "details")


def ollama_model_info_from_discovery(
    model_id: str, entries: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Normalize ``model_id`` from discovery entries matched by runtime name.

    Catalog entries may name the same installed model with or without the
    ``ollama/`` prefix.  The raw ``/api/show`` fields kept in
    ``provider_metadata`` are normalized again here, so the controller applies
    current policy even to entries reported by an older executor.
    """
    runtime_name = ollama_model_name(model_id)
    for entry in entries:
        entry_id = entry.get("model_id")
        if not isinstance(entry_id, str) or ollama_model_name(entry_id) != runtime_name:
            continue
        metadata = entry.get("provider_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        show = {key: metadata[key] for key in _SHOW_FIELDS if key in metadata}
        tag = {key: metadata[key] for key in ("digest", "size", "modified_at") if key in metadata}
        return normalize_ollama_model_info(model_id, tag=tag, show=show)
    return None


class OllamaToolCallSequencer:
    """Give each streamed Ollama tool call its own index and ID.

    Ollama emits every tool call complete in one chunk, and LiteLLM indexes
    calls by their position within that chunk.  Calls split across chunks
    would otherwise share index 0 and merge into one call downstream.
    """

    def __init__(self) -> None:
        self._next_index = 0

    def apply(self, chunk: dict[str, Any]) -> dict[str, Any]:
        """Re-index tool-call deltas of one normalized chat chunk in place."""
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            tool_calls = delta.get("tool_calls") if isinstance(delta, dict) else None
            if not isinstance(tool_calls, list):
                continue
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                tool_call["index"] = self._next_index
                if not tool_call.get("id"):
                    tool_call["id"] = f"call_{uuid.uuid4().hex}"
                self._next_index += 1
        return chunk


async def fetch_ollama_show(
    client: httpx.AsyncClient,
    *,
    ollama_url: str,
    model_name: str,
    headers: dict[str, str],
) -> dict[str, Any]:
    response = await client.post(
        f"{ollama_url}/api/show",
        headers=headers,
        json={"model": model_name},
    )
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, dict) else {}


async def discover_ollama_models(
    *,
    base_url: str,
    api_key: str = "",
    timeout: float = 15.0,
    logger: Any | None = None,
) -> list[dict[str, Any]]:
    """Discover installed Ollama models through read-only metadata endpoints."""

    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    ollama_url = ollama_base_url(base_url)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(f"{ollama_url}/api/tags", headers=headers)
        response.raise_for_status()
        data = response.json()
        discovered: list[dict[str, Any]] = []
        raw_models = data.get("models", []) if isinstance(data, dict) else []
        for raw_model in raw_models:
            if not isinstance(raw_model, dict):
                continue
            raw_name = raw_model.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            model_name = raw_name.strip()
            model_id = ollama_model_id(model_name)
            show: dict[str, Any] = {}
            try:
                show = await fetch_ollama_show(
                    client,
                    ollama_url=ollama_url,
                    model_name=model_name,
                    headers=headers,
                )
            except Exception:
                if logger is not None:
                    logger.debug(
                        "Ollama /api/show failed during model discovery",
                        extra={"extra_data": {"model": model_name, "base_url": ollama_url}},
                        exc_info=True,
                    )
            discovered.append(normalize_ollama_model_info(model_id, tag=raw_model, show=show))
        return discovered
