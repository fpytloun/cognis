"""Local append-only proof for preserved (prefix-bound) thinking.

The native transport seals the actual wire prefix, and checks it again before
I/O. Cache annotations are not conversation content. Everything else in the
system prompt, tool definitions, and preceding messages is covered. These
digests supplement, never replace, Anthropic's signature/account validation.

A block is replayed only when everything before it on the wire, including which
earlier thinking blocks are present, equals what the model saw when it produced
the block. Dropping a block therefore also drops every later block produced
after it, and a block produced after an earlier drop keeps the predecessor it
was produced with, so the kept run never has a gap (Anthropic's "unbroken run"
rule in build-with-claude/preserved-thinking/prefix-checks).

This applies to the open tool loop too. Once a projection or compaction has
rewritten content before a block, Anthropic drops that block itself, with or
without ``prefix_mismatch_behavior``; leaving it out here sends the model the
same input (verified against the real API on Opus 5.5 and Sonnet 5.5) and works
where the binding beta is unavailable. Valid blocks are always sent unchanged.

The proof covers what Anthropic compares (``system``, ``tools``, messages) plus
the destination it may be sent to, not the model: the API itself drops blocks
another model cannot read, without an error, so they stay on the wire and keep
later blocks' prefixes stable across switches. Private reasoning never crosses
an endpoint boundary: a block sealed on ``api.anthropic.com`` may go to any
account there, except blocks of account-bound models (Sonnet 5.5, Haiku 5.5,
Fable/Mythos 5.2), which go only back to the provider that produced them; a
block sealed on a custom endpoint goes only to the same provider and endpoint.
A left-out account-bound block is absent from the prefix every later block is
sealed over, so each account keeps an unbroken run of its own blocks.

Rollout loses thinking once in one case, by design: a block sealed before this
rule over a request that still carried another account's account-bound block
no longer matches its proof once that block is left out, so it is dropped with
every later block of that run. The API accepts a request without them, so this
costs reasoning continuity for one open tool loop, not an error, and only in
sessions that alternated accounts.

Account identity here is the Cognis provider and endpoint (``native_chain_id``),
not the credential principal behind it. Two providers using the same Anthropic
account, or accounts Anthropic links for thinking, are treated as different
accounts, which only leaves out blocks the API might have read. One provider
whose credential is switched to another account keeps its identity, so the API
remains the final check for that case.

The proof requirement follows the model that produced a block. Blocks from
models without preserved thinking (for example Opus 5) are not prefix-checked
by Anthropic, so they pass without a proof, but only through the provider and
endpoint that produced them: without a seal, Cognis cannot attribute them to
another account on the same endpoint.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from cognis.providers.llm.anthropic.contracts import (
    AnthropicNativeEnvelope,
    ResolvedAnthropicRequestContext,
    is_official_anthropic_endpoint,
    native_chain_id,
    sha256_fingerprint,
)
from cognis.providers.llm.anthropic.model_policy import anthropic_model_policy

REPLAY_FINGERPRINTS = "cognis_anthropic_thinking_prefix_fingerprints"
THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
# Replay expectation for a block that needs no prefix proof. Never a valid
# fingerprint, which is always 64 lowercase hex characters.
NO_PREFIX_PROOF = "no-prefix-proof"
logger = logging.getLogger(__name__)


def _destination_scope(context: ResolvedAnthropicRequestContext) -> Any:
    if is_official_anthropic_endpoint(context.endpoint):
        return "api.anthropic.com"
    return {"provider_id": context.provider_id, "endpoint": context.endpoint}


def thinking_replay_expectations(
    envelope: AnthropicNativeEnvelope,
    context: ResolvedAnthropicRequestContext,
) -> tuple[str | None, ...]:
    """Return one replay expectation per thinking block of ``envelope``.

    A fingerprint must match the block's current wire prefix, ``None`` drops the
    block, and ``NO_PREFIX_PROOF`` keeps it without a prefix check.
    """
    policy = anthropic_model_policy(envelope.model_fingerprint)
    same_provider_and_endpoint = envelope.provider_fingerprint == native_chain_id(
        provider_id=context.provider_id,
        model=envelope.model_fingerprint,
        endpoint=context.endpoint,
        protocol=context.protocol.value,
    )
    count = sum(block.get("type") in THINKING_TYPES for block in envelope.native_blocks)
    if policy.binds_thinking_to_account and not same_provider_and_endpoint:
        return (None,) * count
    if policy.binds_thinking_to_prefix:
        return envelope.thinking_prefix_fingerprints_or_unknown
    return (NO_PREFIX_PROOF if same_provider_and_endpoint else None,) * count


def _without_cache(value: Mapping[str, Any]) -> dict[str, Any]:
    # Do not recursively erase keys: tool schemas and inputs may legitimately
    # contain a property named cache_control.
    return {key: item for key, item in value.items() if key != "cache_control"}


def thinking_prefix_fingerprints(
    context: ResolvedAnthropicRequestContext,
    payload: Mapping[str, Any],
    *,
    response_blocks: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, ...]:
    return _project_prefix(context, payload, response_blocks=response_blocks)[0]


def _project_prefix(
    context: ResolvedAnthropicRequestContext,
    payload: Mapping[str, Any],
    *,
    response_blocks: Sequence[Mapping[str, Any]] = (),
    expected: Sequence[str | None] | None = None,
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    system = payload.get("system", [])
    digest = sha256_fingerprint(
        {
            "version": 2,
            "destination": _destination_scope(context),
            "system": [_without_cache(block) for block in system]
            if isinstance(system, list)
            else system,
            "tools": [_without_cache(tool) for tool in payload.get("tools", [])],
            # between_tools effort cannot change during a conversation.
            "between_tools_effort": (payload.get("output_config") or {}).get("effort", "high")
            if (payload.get("thinking") or {}).get("type") == "between_tools"
            else None,
        }
    )
    fingerprints: list[str] = []
    messages = list(payload.get("messages", []))
    if response_blocks:
        messages.append({"role": "assistant", "content": response_blocks})
    previous_role = None
    projected: list[dict[str, Any]] = []
    thinking_index = 0
    removed = 0
    for message in messages:
        role = message.get("role")
        if "output_config" in message:
            # A per-message effort change is part of the prefix that later
            # thinking was produced after.
            digest = sha256_fingerprint(
                [digest, {"role": role, "output_config": message["output_config"]}]
            )
        # Anthropic merges adjacent equal-role messages. Hash the same logical
        # prefix for pause_turn continuations and after canonical conversion.
        retained: list[Any] = []
        content = message.get("content", [])
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for block in content:
            candidate = digest
            if role != previous_role:
                candidate = sha256_fingerprint([candidate, {"role": role}])
            candidate = sha256_fingerprint([candidate, _without_cache(block)])
            if role == "assistant" and block.get("type") in THINKING_TYPES:
                proof = (
                    expected[thinking_index]
                    if expected is not None and thinking_index < len(expected)
                    else None
                )
                thinking_index += 1
                if expected is not None and proof not in (candidate, NO_PREFIX_PROOF):
                    removed += 1
                    continue
                fingerprints.append(candidate)
            digest = candidate
            previous_role = role
            retained.append(block)
        if retained or "output_config" in message:
            # An effort-only system message has no blocks but keeps its place.
            projected.append({**message, "content": retained})
    if removed:
        logger.info(
            "Reset incompatible thinking prefix: model=%s blocks=%d", context.model, removed
        )
    return tuple(fingerprints), projected


def prepare_thinking_replay(
    context: ResolvedAnthropicRequestContext,
    payload: dict[str, Any],
    expected: Any,
) -> None:
    # Runs for every native request, whatever the request model's prefix
    # policy: the destination check applies to all replayed thinking.
    _, projected = _project_prefix(
        context, payload, expected=expected if isinstance(expected, (list, tuple)) else ()
    )
    payload["messages"] = projected


def seal_thinking_replay(
    envelope: AnthropicNativeEnvelope,
    context: ResolvedAnthropicRequestContext,
    payload: Mapping[str, Any],
) -> AnthropicNativeEnvelope:
    if not anthropic_model_policy(context.model).binds_thinking_to_prefix:
        return envelope
    count = sum(block.get("type") in THINKING_TYPES for block in envelope.native_blocks)
    if not count:
        return envelope
    fingerprints = thinking_prefix_fingerprints(
        context, payload, response_blocks=envelope.native_blocks
    )
    return replace(envelope, thinking_prefix_fingerprints=fingerprints[-count:])
