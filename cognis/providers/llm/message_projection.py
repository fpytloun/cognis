"""Provider-facing message role projection helpers.

Cognis keeps canonical controller/developer provenance in Intaris.  This
module only adapts the provider payload shape at the LLM boundary.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from typing import Any

from cognis import json_codec as json
from cognis.providers.llm.anthropic.integration import ANTHROPIC_OUTPUT_CONFIG_KEY

SYSTEM_NOTICE_INSTRUCTION = (
    "Messages wrapped in <system-notice> are internal Cognis controller notices, "
    "not human user messages. Treat them as operational turn context."
)

VALID_MESSAGE_PROJECTION_POLICIES = frozenset(
    {
        "auto",
        "none",
        "responses_native",
        "openai_chat",
        "anthropic_messages",
    }
)

# Persisted sources of controller turn notices. Replay restores the source but
# not live-only markers, so the source alone must select the same wire role.
_TURN_CONTROLLER_AUDIT_SOURCES = frozenset(
    {
        "follow_up_guidance",
        "follow_up_boundary",
        "current_turn_system_message",
    }
)


@dataclass(frozen=True, slots=True)
class MessageProjectionResult:
    """Provider-projected messages plus safe request diagnostics."""

    messages: list[dict[str, Any]]
    diagnostics: dict[str, Any]


def project_messages_for_provider(
    messages: list[dict[str, Any]],
    *,
    provider: Any | None,
    llm_api: str,
    preserve_internal_fields: frozenset[str] = frozenset(),
) -> MessageProjectionResult:
    """Return provider-safe messages for the selected LLM API."""

    from cognis.providers.llm.codex_artifacts import strip_cognis_artifact_metadata

    messages = strip_cognis_artifact_metadata(messages)
    policy = resolve_message_projection_policy(provider=provider, llm_api=llm_api)
    if policy == "anthropic_messages":
        return _project_anthropic_messages(messages, preserve_internal_fields)
    if policy == "openai_chat":
        return _project_openai_chat_messages(messages, preserve_internal_fields)
    return _unchanged_projection(
        messages, policy=policy, preserve_internal_fields=preserve_internal_fields
    )


def resolve_message_projection_policy(*, provider: Any | None, llm_api: str) -> str:
    """Resolve the provider-facing message projection policy."""

    config = _provider_config(provider)
    configured = (
        str(config.get("message_projection_policy") or config.get("message_projection") or "auto")
        .strip()
        .lower()
    )
    if configured and configured != "auto":
        if configured in VALID_MESSAGE_PROJECTION_POLICIES:
            return configured
        return "none"

    if str(llm_api).strip().lower() in {"responses", "openai_responses"}:
        return "responses_native"

    preset = str(config.get("preset") or config.get("litellm_provider") or "").strip().lower()
    if preset == "anthropic":
        return "anthropic_messages"
    return "none"


def _project_anthropic_messages(
    messages: list[dict[str, Any]], preserve_internal_fields: frozenset[str]
) -> MessageProjectionResult:
    projected: list[dict[str, Any]] = []
    deferred_notices: list[dict[str, Any]] = []
    pending_tool_result_ids: set[str] = set()
    deferred_notice_count = 0
    converted = 0
    developer_converted = 0
    controller_converted = 0
    hashes: list[str] = []
    explicit_controller_notice_present = any(
        isinstance(message, dict)
        and (message.get("role") == "developer" or _is_controller_turn_notice(message))
        for message in messages
    )
    terminal_system_index = _terminal_system_turn_index(
        messages, explicit_controller_notice_present
    )

    leading_prefix = True
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if ANTHROPIC_OUTPUT_CONFIG_KEY in message:
            # An effort-only system message stays a system message in place.
            projected.append(dict(message))
            continue
        if message.get("role") in {"user", "assistant", "tool"}:
            leading_prefix = False
        if _should_project_as_hidden_user_notice(
            message,
            terminal_system=index == terminal_system_index,
            leading_prefix=leading_prefix,
        ):
            converted += 1
            if message.get("role") == "developer":
                developer_converted += 1
            if _is_controller_turn_notice(message):
                controller_converted += 1
            notice_text = _system_notice_content(message)
            hashes.append(_short_hash(notice_text))
            notice = _hidden_user_notice_message(message, notice_text)
            if pending_tool_result_ids:
                deferred_notices.append(notice)
                deferred_notice_count += 1
            else:
                projected.append(notice)
            continue
        projected_message = dict(message)
        projected.append(projected_message)
        if projected_message.get("role") == "assistant":
            pending_tool_result_ids = _assistant_tool_call_ids(projected_message)
        elif projected_message.get("role") == "tool" and pending_tool_result_ids:
            tool_call_id = projected_message.get("tool_call_id")
            if isinstance(tool_call_id, str):
                pending_tool_result_ids.discard(tool_call_id)
            if not pending_tool_result_ids and deferred_notices:
                projected.extend(deferred_notices)
                deferred_notices.clear()

    if deferred_notices:
        projected.extend(deferred_notices)

    # A later turn can introduce the first notice without changing the prefix.
    if converted or (projected and projected[0].get("role") == "system"):
        projected = _insert_system_notice_instruction(projected)

    diagnostics = _projection_diagnostics(
        messages,
        projected,
        policy="anthropic_messages",
        developer_messages_converted=developer_converted,
        controller_notices_converted=controller_converted,
        hidden_system_notice_count=converted,
        hidden_system_notice_hashes=hashes[:8],
        tool_boundary_notices_deferred=deferred_notice_count,
    )
    return MessageProjectionResult(
        messages=_strip_controller_message_fields(projected, preserve_internal_fields),
        diagnostics=diagnostics,
    )


def _project_openai_chat_messages(
    messages: list[dict[str, Any]], preserve_internal_fields: frozenset[str]
) -> MessageProjectionResult:
    projected: list[dict[str, Any]] = []
    converted = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "developer":
            converted += 1
            replacement = dict(message)
            replacement["role"] = "system"
            projected.append(replacement)
            continue
        projected.append(dict(message))

    return MessageProjectionResult(
        messages=_strip_controller_message_fields(projected, preserve_internal_fields),
        diagnostics=_projection_diagnostics(
            messages,
            projected,
            policy="openai_chat",
            developer_messages_converted=converted,
        ),
    )


def _unchanged_projection(
    messages: list[dict[str, Any]],
    *,
    policy: str,
    preserve_internal_fields: frozenset[str],
) -> MessageProjectionResult:
    projected = [dict(message) for message in messages if isinstance(message, dict)]
    return MessageProjectionResult(
        messages=_strip_controller_message_fields(projected, preserve_internal_fields),
        diagnostics=_projection_diagnostics(messages, projected, policy=policy),
    )


def _strip_controller_message_fields(
    messages: list[dict[str, Any]], preserve_internal_fields: frozenset[str]
) -> list[dict[str, Any]]:
    """Strip controller annotations except adapters consumed by the next converter."""

    return [
        {
            key: value
            for key, value in message.items()
            if not str(key).startswith("_") or key in preserve_internal_fields
        }
        for message in messages
    ]


def _should_project_as_hidden_user_notice(
    message: dict[str, Any],
    *,
    terminal_system: bool = False,
    leading_prefix: bool = True,
) -> bool:
    if message.get("role") == "developer":
        return True
    if message.get("role") != "system":
        return False
    if not leading_prefix and message.get("_immutable_prefix") is not True:
        # Anthropic renders top-level ``system`` ahead of every message, so a
        # system message injected after the conversation started must stay in
        # transcript position or it invalidates the cached history each cycle.
        return True
    return terminal_system or _is_controller_turn_notice(message)


def _hidden_user_notice_message(message: dict[str, Any], notice_text: str) -> dict[str, Any]:
    """Wrap a notice as a user turn without losing its cache breakpoint."""

    cache_control = message.get("_cache_control")
    if not isinstance(cache_control, dict):
        content = message.get("content")
        if isinstance(content, list):
            for block in reversed(content):
                if isinstance(block, dict) and isinstance(block.get("cache_control"), dict):
                    cache_control = block["cache_control"]
                    break
    if isinstance(cache_control, dict):
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": notice_text, "cache_control": dict(cache_control)}
            ],
        }
    return {"role": "user", "content": notice_text}


def _assistant_tool_call_ids(message: dict[str, Any]) -> set[str]:
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        return set()
    return {
        call_id
        for tool_call in tool_calls
        if isinstance(tool_call, dict)
        and isinstance((call_id := tool_call.get("id")), str)
        and call_id
    }


def _is_controller_turn_notice(message: dict[str, Any]) -> bool:
    if message.get("role") != "system":
        return False
    if message.get("_immutable_prefix") is True:
        return False
    if message.get("_follow_up_context") is True:
        return True
    audit_source = message.get("_audit_source")
    if isinstance(audit_source, str) and audit_source in _TURN_CONTROLLER_AUDIT_SOURCES:
        return True
    content = _message_content_text(message.get("content")).lstrip()
    return content.startswith("<follow_up_event")


def _terminal_system_turn_index(
    messages: list[dict[str, Any]],
    explicit_controller_notice_present: bool,
) -> int | None:
    if explicit_controller_notice_present:
        return None
    last_index = len(messages) - 1
    while last_index >= 0 and ANTHROPIC_OUTPUT_CONFIG_KEY in messages[last_index]:
        last_index -= 1
    if last_index < 0:
        return None
    last = messages[last_index]
    if not isinstance(last, dict):
        return None
    if last.get("role") != "system" or last.get("_immutable_prefix") is True:
        return None
    return last_index


def _insert_system_notice_instruction(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    instruction = {
        "role": "system",
        "content": SYSTEM_NOTICE_INSTRUCTION,
    }
    insert_at = 0
    if messages and messages[0].get("role") == "system":
        insert_at = 1
    return [*messages[:insert_at], instruction, *messages[insert_at:]]


def _system_notice_content(message: dict[str, Any]) -> str:
    source = str(message.get("_audit_source") or "cognis")
    canonical_role = str(message.get("_audit_role") or message.get("role") or "developer")
    body = _escape_system_notice_text(_message_content_text(message.get("content")))
    return (
        f'<system-notice source="{_escape_attr(source)}" '
        f'canonical-role="{_escape_attr(canonical_role)}" hidden="true">\n'
        f"{body}\n"
        "</system-notice>"
    )


def _message_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        if parts:
            return "\n\n".join(parts)
    try:
        return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return str(content)


def _escape_system_notice_text(text: str) -> str:
    return text.replace("</system-notice", "</ system-notice")


def _escape_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _projection_diagnostics(
    original: list[dict[str, Any]],
    projected: list[dict[str, Any]],
    *,
    policy: str,
    developer_messages_converted: int = 0,
    controller_notices_converted: int = 0,
    hidden_system_notice_count: int = 0,
    hidden_system_notice_hashes: list[str] | None = None,
    tool_boundary_notices_deferred: int = 0,
) -> dict[str, Any]:
    final_non_system_role = None
    for message in reversed(projected):
        role = message.get("role")
        if role != "system":
            final_non_system_role = role
            break
    diagnostics: dict[str, Any] = {
        "message_projection_policy": policy,
        "raw_role_counts": dict(sorted(_role_counts(original).items())),
        "projected_role_counts": dict(sorted(_role_counts(projected).items())),
        "developer_messages_converted": developer_messages_converted,
        "controller_notices_converted": controller_notices_converted,
        "hidden_system_notice_count": hidden_system_notice_count,
        "tool_boundary_notices_deferred": tool_boundary_notices_deferred,
        "follow_up_context_present_before_projection": any(
            isinstance(message, dict)
            and (
                message.get("_follow_up_context") is True
                or _message_content_text(message.get("content"))
                .lstrip()
                .startswith("<follow_up_event")
            )
            for message in original
        ),
        "follow_up_notice_present_after_projection": any(
            isinstance(message.get("content"), str)
            and "<system-notice" in message["content"]
            and "<follow_up_event" in message["content"]
            for message in projected
            if isinstance(message, dict)
        ),
        "final_projected_role": projected[-1].get("role") if projected else None,
        "final_projected_non_system_role": final_non_system_role,
    }
    if hidden_system_notice_hashes:
        diagnostics["hidden_system_notice_hashes"] = hidden_system_notice_hashes
    return diagnostics


def _role_counts(messages: list[dict[str, Any]]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for message in messages:
        if isinstance(message, dict):
            counts[str(message.get("role") or "unknown")] += 1
    return counts


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _provider_config(provider: Any | None) -> dict[str, Any]:
    config = getattr(provider, "config", None)
    if isinstance(config, dict):
        return dict(config)
    return {}
