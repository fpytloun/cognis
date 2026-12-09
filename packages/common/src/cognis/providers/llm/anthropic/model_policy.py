"""Per-model Anthropic Messages API contract.

Every value follows Anthropic's published per-model tables
(https://platform.claude.com/docs/en/...):

- ``build-with-claude/thinking#configuring-thinking`` and ``#turning-thinking-off``:
  which ``thinking`` values a model accepts, and at which effort.
- ``build-with-claude/thinking#response-prefill-and-forced-tool-use``: forced
  tool choice is rejected with manual thinking on every model, and on every
  request to the models marked below.
- ``build-with-claude/preserved-thinking/prefix-checks#outcomes``: models with
  preserved thinking, whose signatures bind ``system``, ``tools`` and every
  earlier message. Only the native Messages transport replays their signed
  blocks, so Cognis requires it for them.
- ``build-with-claude/effort-per-message#feature-availability``: models that
  accept an effort change as a ``system`` message, and ``build-with-claude/effort``
  for each model's default effort.

Which model can read a block is left to the API: it drops unreadable blocks
without an error or a charge (``preserved-thinking#switching-models``). Blocks
from the models marked account-bound work only in the account that produced
them (``#account-bound-thinking``); Cognis leaves those out locally for any
other provider instead of sending bytes the API is known to drop.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class AnthropicModelPolicy:
    """What one model accepts on the Messages API."""

    supports_disabled_thinking: bool = True
    supports_between_tools: bool = False
    # Thinking off ("disabled" or "between_tools") is rejected above this effort.
    thinking_off_max_effort: str | None = None
    # Manual extended thinking: ``{"type": "enabled", "budget_tokens": N}``.
    supports_manual_thinking: bool = True
    supports_forced_tools: bool = True
    binds_thinking_to_prefix: bool = False
    # Its thinking blocks are readable only by the account that produced them.
    binds_thinking_to_account: bool = False
    # Accepts ``output_config.effort`` on a ``system`` message with adaptive
    # thinking, behind the ``mid-conversation-output-config-2026-07-01`` beta.
    supports_per_message_effort: bool = False
    # The effort the API applies when the request names none.
    default_effort: str = "high"


_DEFAULT = AnthropicModelPolicy()
_ADAPTIVE_ONLY = AnthropicModelPolicy(supports_manual_thinking=False)
_ALWAYS_THINKING = AnthropicModelPolicy(
    supports_disabled_thinking=False, supports_manual_thinking=False
)
_PRESERVED = AnthropicModelPolicy(
    supports_disabled_thinking=False,
    supports_manual_thinking=False,
    supports_forced_tools=False,
    binds_thinking_to_prefix=True,
    supports_per_message_effort=True,
)
_PRESERVED_ACCOUNT_BOUND = AnthropicModelPolicy(
    supports_disabled_thinking=False,
    supports_manual_thinking=False,
    supports_forced_tools=False,
    binds_thinking_to_prefix=True,
    binds_thinking_to_account=True,
    supports_per_message_effort=True,
)
_POLICIES: tuple[tuple[str, AnthropicModelPolicy], ...] = (
    (
        "opus-5-5",
        AnthropicModelPolicy(
            supports_disabled_thinking=False,
            supports_manual_thinking=False,
            supports_forced_tools=False,
            binds_thinking_to_prefix=True,
            supports_per_message_effort=True,
            default_effort="medium",
        ),
    ),
    (
        "sonnet-5-5",
        AnthropicModelPolicy(
            supports_disabled_thinking=False,
            supports_between_tools=True,
            thinking_off_max_effort="high",
            supports_manual_thinking=False,
            supports_forced_tools=False,
            binds_thinking_to_prefix=True,
            binds_thinking_to_account=True,
            supports_per_message_effort=True,
        ),
    ),
    (
        "haiku-5-5",
        AnthropicModelPolicy(
            thinking_off_max_effort="high",
            supports_manual_thinking=False,
            binds_thinking_to_prefix=True,
            binds_thinking_to_account=True,
            supports_per_message_effort=True,
            default_effort="medium",
        ),
    ),
    ("fable-5-2", _PRESERVED_ACCOUNT_BOUND),
    ("mythos-5-2", _PRESERVED_ACCOUNT_BOUND),
    ("fable-5-1", _PRESERVED),
    ("mythos-5-1", _PRESERVED),
    ("fable-5", _ALWAYS_THINKING),
    ("mythos-5", _ALWAYS_THINKING),
    # Mythos Preview still accepts manual budgets.
    ("mythos-preview", AnthropicModelPolicy(supports_disabled_thinking=False)),
    (
        "opus-5",
        AnthropicModelPolicy(thinking_off_max_effort="high", supports_manual_thinking=False),
    ),
    ("sonnet-5", _ADAPTIVE_ONLY),
    ("opus-4-8", _ADAPTIVE_ONLY),
    ("opus-4-7", _ADAPTIVE_ONLY),
)
_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_THINKING_TYPES = {"thinking", "redacted_thinking"}
logger = logging.getLogger(__name__)


def matches_anthropic_model_key(candidate: str, key: str) -> bool:
    """Match the same documented ID/alias forms for reasoning and wire policy."""
    normalized = re.sub(r"[\s._/]+", "-", candidate.strip().lower())
    for prefix in (f"claude-{key}", key):
        start = 0
        while True:
            index = normalized.find(prefix, start)
            if index < 0:
                break
            before = normalized[index - 1] if index > 0 else ""
            if before and before.isalnum():
                start = index + 1
                continue
            suffix = normalized[index + len(prefix) :]
            if (
                not suffix
                or suffix == "-alias"
                or re.fullmatch(r"-\d{8}(?:-[a-z0-9:-]+)?", suffix)
                or re.fullmatch(r"-v\d+(?::\d+)?", suffix)
            ):
                return True
            start = index + 1
    return False


def anthropic_model_policy(model: str) -> AnthropicModelPolicy:
    """Return the documented contract of ``model``; unknown models are unrestricted."""
    for key, policy in _POLICIES:
        if matches_anthropic_model_key(model, key):
            return policy
    return _DEFAULT


def validate_model_request(model: str, request: Mapping[str, Any]) -> None:
    """Reject unsupported semantics, never replace them with weaker settings."""
    policy = anthropic_model_policy(model)
    if (
        str(request.get("reasoning_effort") or "").strip().lower() == "none"
        and not policy.supports_disabled_thinking
    ):
        raise ValueError(f"Reasoning effort 'none' is not supported by {model}")
    thinking = request.get("thinking")
    if thinking is not None and not isinstance(thinking, Mapping) and policy is not _DEFAULT:
        raise ValueError(f"{model} requires a thinking configuration object")
    thinking_type = thinking.get("type") if isinstance(thinking, Mapping) else None
    if isinstance(thinking, Mapping):
        if "block_binding" in thinking and thinking_type in {"disabled", "between_tools"}:
            raise ValueError("thinking.block_binding is rejected while thinking is off")
        if thinking_type == "disabled" and not policy.supports_disabled_thinking:
            raise ValueError(f"{model} does not support disabled thinking")
        if thinking_type == "between_tools" and (
            not policy.supports_between_tools or set(thinking) != {"type"}
        ):
            raise ValueError(f"{model} does not support between_tools thinking with these fields")
        if "budget_tokens" in thinking and thinking_type != "enabled":
            raise ValueError(f"{model} accepts budget_tokens only with manual thinking")
        if thinking_type == "enabled" and not policy.supports_manual_thinking:
            raise ValueError(
                f"{model} does not support manual thinking budgets; use adaptive thinking"
            )
        output = request.get("output_config")
        effort = output.get("effort", "high") if isinstance(output, Mapping) else "high"
        limit = policy.thinking_off_max_effort
        if (
            thinking_type in {"disabled", "between_tools"}
            and limit is not None
            and (
                effort not in _EFFORT_ORDER
                or _EFFORT_ORDER.index(effort) > _EFFORT_ORDER.index(limit)
            )
        ):
            raise ValueError(
                f"{model} accepts {thinking_type} thinking only at {limit} effort or below"
            )
    choice = request.get("tool_choice")
    choice_type = choice.get("type") if isinstance(choice, Mapping) else choice
    forced = (
        choice_type in {"required", "any", "tool", "function"}
        or (isinstance(choice, Mapping) and choice.get("mode") == "required")
        or (isinstance(choice, Mapping) and ("name" in choice or "function" in choice))
    )
    if forced and not policy.supports_forced_tools:
        raise ValueError(
            f"{model} does not support forced tool choice; use a compatible model "
            "when a tool call is required"
        )
    if forced and thinking_type == "enabled":
        raise ValueError("Manual extended thinking only supports automatic or disabled tool choice")


def prepare_model_history(model: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project signed thinking for the request model; durable history never changes.

    A model with preserved thinking gets every native-envelope block, as
    Anthropic requires ("keep sending the whole conversation",
    preserved-thinking#switching-models): the API drops blocks that model
    cannot read, without an error or a charge, and reads them again after
    switching back. Account-bound blocks are left out per destination by the
    transport's replay proof. Keeping them also keeps every later block's recorded
    prefix stable. Earlier models read no preserved-thinking blocks
    (preserved-thinking#earlier-models), so those are left out for them.
    Legacy thinking without an envelope has no recorded producer, prefix or
    endpoint, so it is left out for every model.
    """
    target_binds = anthropic_model_policy(model).binds_thinking_to_prefix

    def produced_with_preserved_thinking(envelope: Mapping[str, Any]) -> bool:
        source = str(envelope.get("model_fingerprint") or "")
        return anthropic_model_policy(source).binds_thinking_to_prefix

    def has_thinking(blocks: Any) -> bool:
        return isinstance(blocks, list) and any(
            isinstance(block, Mapping) and block.get("type") in _THINKING_TYPES for block in blocks
        )

    def needs_projection(message: Mapping[str, Any]) -> bool:
        envelope = message.get("_anthropic_native_envelope")
        if isinstance(envelope, Mapping):
            return (
                not target_binds
                and produced_with_preserved_thinking(envelope)
                and has_thinking(envelope.get("native_blocks"))
            )
        return any(
            has_thinking(message.get(field))
            for field in ("content", "_anthropic_thinking_blocks", "_anthropic_native_blocks")
        )

    if not any(needs_projection(message) for message in messages):
        return messages
    projected = deepcopy(messages)
    removed = 0
    for message in projected:
        envelope = message.get("_anthropic_native_envelope")
        if isinstance(envelope, dict):
            blocks = envelope.get("native_blocks")
            if (
                not target_binds
                and produced_with_preserved_thinking(envelope)
                and isinstance(blocks, list)
            ):
                retained = [block for block in blocks if block.get("type") not in _THINKING_TYPES]
                removed += len(blocks) - len(retained)
                envelope["native_blocks"] = retained
                envelope.pop("thinking_prefix_fingerprints", None)
        else:
            for field in ("content", "_anthropic_thinking_blocks", "_anthropic_native_blocks"):
                blocks = message.get(field)
                if isinstance(blocks, list):
                    retained = [
                        block
                        for block in blocks
                        if not isinstance(block, Mapping)
                        or block.get("type") not in _THINKING_TYPES
                    ]
                    removed += len(blocks) - len(retained)
                    message[field] = retained
    if removed:
        logger.info("Removed thinking without provenance: model=%s blocks=%d", model, removed)
    return projected
