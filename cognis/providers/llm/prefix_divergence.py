"""Content-free detection of provider prompt-prefix rewrites.

Provider prompt caches only reuse an unchanged request prefix. In an agent
loop every request should extend the previous request of the same session.
This module remembers per-item fingerprints of the last provider-facing
payload per session and reports the first item that was rewritten, so cache
misses caused by Cognis can be attributed without logging prompt content.

Every request ends in exactly one ``cognis_llm_prompt_prefix_checks_total``
outcome. Only ``extended`` is silent; ``diverged``, ``head_changed`` (tool
schemas or instructions differ from the previous request of the same session
and model) and ``no_baseline`` (this replica has not seen the session since it
started, so a rebuild cannot be attributed) are logged, so a cache rebuild
without one of these logs is a provider-side miss.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from prometheus_client import Counter

from cognis import json_codec as json

logger = logging.getLogger(__name__)

PROMPT_PREFIX_DIVERGENCE_TOTAL = Counter(
    "cognis_llm_prompt_prefix_divergence_total",
    "Provider requests whose payload rewrote the previous request prefix of the same session.",
    ["provider_id", "channel", "item_kind"],
)
PROMPT_PREFIX_CHECKS_TOTAL = Counter(
    "cognis_llm_prompt_prefix_checks_total",
    "Provider requests compared against the previous request of the same session.",
    ["provider_id", "channel", "outcome"],
)

# Each snapshot keeps references to the last payload items of one session, so
# keep the bound small: only recently active sessions are useful to compare.
_MAX_TRACKED = 128
_MAX_PATH_DEPTH = 8


@dataclass(frozen=True, slots=True)
class _Snapshot:
    hashes: tuple[str, ...]
    items: tuple[Any, ...]
    sizes: tuple[int, ...]


_NOTICE_SOURCE = re.compile(r'<system-notice source="([a-z0-9_.:-]{1,64})"')
# Notice sources the controller renders. Any text can start with a notice-shaped
# string, so a value outside this set is logged as ``other``, never verbatim.
_KNOWN_NOTICE_SOURCES = frozenset(
    {
        "agent_hook",
        "agent_runtime_profile",
        "agent_work_context",
        "attachment_notice",
        "background_shell_reminder",
        "channel_context",
        "chat_mode",
        "cognis",
        "compaction_summary",
        "current_turn_system_message",
        "delegation_result",
        "edit_tool_guidance",
        "environment_info",
        "executor_pool_reminder",
        "follow_up_boundary",
        "follow_up_guidance",
        "loaded_skill",
        "managed_context_update",
        "memory_search",
        "non_primary_executor_reminder",
        "orchestration_capability_guidance",
        "project_context_exposure",
        "protected_tool_context",
        "routing_reminder",
        "shell_file_inspection_hint",
        "skill_activation",
        "todo_freshness_reminder",
        "todos_reminder",
        "tool_reminder",
        "web_main_chat_context",
        "web_topic_context",
        "workflow_prompt_contract",
        "workflow_step_context",
    }
)


def _block_without_cache_marker(block: Any) -> Any:
    if not isinstance(block, dict) or "cache_control" not in block:
        return block
    return {key: value for key, value in block.items() if key != "cache_control"}


def _without_cache_markers(item: Any) -> Any:
    """Drop moving cache breakpoints; they are not part of the cached content.

    Breakpoints move every cycle. They sit only on a message, its content
    blocks and a tool result's content blocks; the same key anywhere else (for
    example inside tool input) is content. A marker on string content turns it
    into a single text block, so both shapes compare equal once it is removed.
    """

    if not isinstance(item, dict):
        return item
    cleaned = {
        key: value for key, value in item.items() if key not in {"cache_control", "_cache_control"}
    }
    content = cleaned.get("content")
    if not isinstance(content, list):
        return cleaned
    blocks = []
    for block in content:
        block = _block_without_cache_marker(block)
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_result"
            and isinstance(block.get("content"), list)
        ):
            block = {
                **block,
                "content": [_block_without_cache_marker(child) for child in block["content"]],
            }
        blocks.append(block)
    if (
        len(blocks) == 1
        and isinstance(blocks[0], dict)
        and set(blocks[0]) == {"type", "text"}
        and blocks[0]["type"] == "text"
        and isinstance(blocks[0]["text"], str)
    ):
        cleaned["content"] = blocks[0]["text"]
    else:
        cleaned["content"] = blocks
    return cleaned


_MEDIA_SAMPLE_CHARS = 256


def _bounded_media(block: Any) -> Any:
    """Replace inline base64 media with its size and a bounded sample."""

    if not isinstance(block, dict):
        return block
    if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
        return {**block, "content": [_bounded_media(child) for child in block["content"]]}
    source = block.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("data"), str):
        return block
    data = source["data"]
    if len(data) <= 2 * _MEDIA_SAMPLE_CHARS:
        return block
    sample = data[:_MEDIA_SAMPLE_CHARS] + data[-_MEDIA_SAMPLE_CHARS:]
    return {**block, "source": {**source, "data": f"<{len(data)} chars:{sample}>"}}


def notice_source(item: Any) -> str | None:
    """Return the source label of a projected system notice, if any.

    Only known controller sources are returned; any other notice-shaped text
    yields ``other``.
    """

    if not isinstance(item, dict):
        return None
    content = item.get("content")
    if isinstance(content, list):
        content = next(
            (
                block.get("text")
                for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ),
            None,
        )
    if not isinstance(content, str):
        return None
    match = _NOTICE_SOURCE.match(content)
    if match is None:
        return None
    return match.group(1) if match.group(1) in _KNOWN_NOTICE_SOURCES else "other"


def _stable_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8", errors="replace")


def _digest(value: Any) -> tuple[str, int]:
    try:
        payload = _stable_bytes(value)
    except Exception:
        payload = repr(value).encode("utf-8", errors="replace")
    return hashlib.sha1(payload, usedforsecurity=False).hexdigest()[:16], len(payload)


# Field names that are protocol structure, not content. Any other dictionary key
# (for example tool-call argument names inside native envelopes) can carry user
# content and is reported only as ``<key>``.
_STRUCTURAL_KEYS = frozenset(
    {
        "role",
        "type",
        "content",
        "text",
        "name",
        "id",
        "call_id",
        "tool_call_id",
        "tool_calls",
        "function",
        "arguments",
        "output",
        "summary",
        "encrypted_content",
        "reasoning_content",
        "thinking",
        "signature",
        "cache_control",
        "ttl",
        "image_url",
        "url",
        "detail",
        "source",
        "media_type",
        "data",
        "file_id",
        "filename",
        "file_data",
        "status",
        "input",
        "annotations",
        "phase",
    }
)
_ROLES = frozenset({"system", "developer", "user", "assistant", "tool", "function"})
_ITEM_TYPES = frozenset(
    {
        "message",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "apply_patch_call",
        "apply_patch_call_output",
        "local_shell_call",
        "local_shell_call_output",
        "reasoning",
        "web_search_call",
        "compaction",
        "input_text",
        "output_text",
        "input_image",
        "input_file",
        "text",
        "image",
        "image_url",
        "document",
        "tool_use",
        "tool_result",
        "thinking",
        "redacted_thinking",
    }
)
_CONTROLLER_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _safe_key(key: Any, depth: int) -> str:
    if isinstance(key, str) and key in _STRUCTURAL_KEYS:
        return key
    # Only top-level message fields are controller-defined markers; nested
    # underscore keys can be arbitrary tool-input keys inside native envelopes.
    if (
        depth == 0
        and isinstance(key, str)
        and key.startswith("_")
        and len(key) <= 48
        and set(key) <= _CONTROLLER_KEY_CHARS
    ):
        return key
    return "<key>"


def item_kind(item: Any) -> str:
    """Return a bounded, content-free label for a provider input item."""

    if not isinstance(item, dict):
        return type(item).__name__
    raw_role = item.get("role")
    role = raw_role if isinstance(raw_role, str) and raw_role in _ROLES else None
    raw_type = item.get("type")
    item_type = raw_type if raw_type in _ITEM_TYPES else ("other" if raw_type is not None else None)
    if role and item_type and item_type != "message":
        return f"{item_type}:{role}"
    if role:
        return role
    if item_type:
        return item_type
    return "dict"


def first_difference_path(before: Any, after: Any, *, _depth: int = 0) -> str:
    """Return a content-free path to the first structural or value difference."""

    if _depth >= _MAX_PATH_DEPTH:
        return "<depth>"
    if isinstance(before, dict) and isinstance(after, dict):
        keys = sorted(set(before) | set(after), key=str)
        for key in keys:
            label = _safe_key(key, _depth)
            if key not in before:
                return f".{label}<added>"
            if key not in after:
                return f".{label}<removed>"
            if before[key] != after[key]:
                return f".{label}" + first_difference_path(
                    before[key], after[key], _depth=_depth + 1
                )
        return "<equal>"
    if isinstance(before, list) and isinstance(after, list):
        for index, (left, right) in enumerate(zip(before, after, strict=False)):
            if left != right:
                return f"[{index}]" + first_difference_path(left, right, _depth=_depth + 1)
        if len(before) != len(after):
            return f"<len {len(before)}->{len(after)}>"
        return "<equal>"
    if isinstance(before, str) and isinstance(after, str):
        offset = next(
            (i for i, (a, b) in enumerate(zip(before, after, strict=False)) if a != b),
            min(len(before), len(after)),
        )
        return f"<str@{offset} len {len(before)}->{len(after)}>"
    if type(before) is not type(after):
        return f"<type {type(before).__name__}->{type(after).__name__}>"
    return "<value>"


class PromptPrefixTracker:
    """Remember the last provider payload per (session, channel) and report rewrites."""

    def __init__(self, max_tracked: int = _MAX_TRACKED) -> None:
        self._max_tracked = max_tracked
        self._snapshots: OrderedDict[tuple[str, str, str, str, str | None], _Snapshot] = (
            OrderedDict()
        )
        # Head of the latest request per (session, channel, provider, model).
        self._last_heads: OrderedDict[tuple[str, str, str, str], str | None] = OrderedDict()
        self._lock = threading.Lock()

    def observe(
        self,
        *,
        session_id: str | None,
        channel: str,
        provider_id: str,
        model: str,
        llm_request_id: str | None,
        head: Any,
        items: list[Any],
    ) -> dict[str, Any] | None:
        """Record ``items`` and return divergence diagnostics when the prefix was rewritten.

        ``head`` covers request parts that precede the item list (instructions,
        tools). It is part of the comparison key together with the model, so
        auxiliary requests that share a session but use another model or tool
        set never become the baseline of the main loop, and head changes (which
        rewrite the whole prefix by construction) are measured elsewhere.
        """

        if not session_id:
            return None
        try:
            return self._observe(
                session_id=session_id,
                channel=channel,
                provider_id=provider_id,
                model=model,
                llm_request_id=llm_request_id,
                head=head,
                items=items,
            )
        except Exception:
            # Diagnostics must never affect generation.
            logger.debug("prompt prefix divergence check failed", exc_info=True)
            return None

    def observe_anthropic_payload(
        self,
        *,
        session_id: str | None,
        provider_id: str,
        model: str,
        llm_request_id: str | None,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Observe the final Anthropic Messages request body as it is sent.

        Anthropic caches the block sequence, and a tool result followed by user
        text is one message, so each content block is compared as one item.
        Inline media is compared by size and a bounded sample, so the check
        stays cheap on the request path.
        """

        if not session_id:
            return None
        try:
            system = payload.get("system")
            head = {
                "system": [_block_without_cache_marker(block) for block in system]
                if isinstance(system, list)
                else system,
                "tools": [_block_without_cache_marker(tool) for tool in payload.get("tools") or []],
                # Changing thinking mode or top-level effort rewrites the cached
                # prefix; a per-message effort change is an item instead.
                "thinking": payload.get("thinking"),
                "effort": (payload.get("output_config") or {}).get("effort"),
            }
            items = [
                item
                for message in payload.get("messages") or []
                for item in (
                    [{"role": message.get("role"), "output_config": message["output_config"]}]
                    if "output_config" in message
                    else []
                )
                + [
                    {"role": message.get("role"), "content": [_bounded_media(block)]}
                    for block in (
                        [{"type": "text", "text": message["content"]}]
                        if isinstance(message.get("content"), str)
                        else message.get("content") or []
                    )
                ]
            ]
        except Exception:
            logger.debug("prompt prefix divergence check failed", exc_info=True)
            return None
        return self.observe(
            session_id=session_id,
            channel="anthropic_messages",
            provider_id=provider_id,
            model=model,
            llm_request_id=llm_request_id,
            head=head,
            items=items,
        )

    def _observe(
        self,
        *,
        session_id: str,
        channel: str,
        provider_id: str,
        model: str,
        llm_request_id: str | None,
        head: Any,
        items: list[Any],
    ) -> dict[str, Any] | None:
        head_hash = _digest(head)[0] if head is not None else None
        items = [_without_cache_markers(item) for item in items]
        digests = [_digest(item) for item in items]
        snapshot = _Snapshot(
            hashes=tuple(d[0] for d in digests),
            items=tuple(items),
            sizes=tuple(d[1] for d in digests),
        )
        key = (session_id, channel, provider_id, model, head_hash)
        route_key = (session_id, channel, provider_id, model)
        with self._lock:
            previous = self._snapshots.pop(key, None)
            self._snapshots[key] = snapshot
            while len(self._snapshots) > self._max_tracked:
                self._snapshots.popitem(last=False)
            seen_route = route_key in self._last_heads
            previous_head = self._last_heads.pop(route_key, None)
            self._last_heads[route_key] = head_hash
            while len(self._last_heads) > self._max_tracked:
                self._last_heads.popitem(last=False)
        if previous is None and seen_route and previous_head != head_hash:
            # A new head rewrites the whole cached prefix. Returning to a head
            # seen before (after an auxiliary request) compares its items.
            PROMPT_PREFIX_CHECKS_TOTAL.labels(provider_id, channel, "head_changed").inc()
            logger.info(
                "LLM prompt prefix head changed",
                extra={
                    "extra_data": {
                        "session_id": session_id,
                        "channel": channel,
                        "provider_id": provider_id,
                        "model": model,
                        "llm_request_id": llm_request_id,
                        "previous_head_hash": previous_head,
                        "head_hash": head_hash,
                        "item_count": len(snapshot.hashes),
                    }
                },
            )
            return None
        if previous is None:
            PROMPT_PREFIX_CHECKS_TOTAL.labels(provider_id, channel, "no_baseline").inc()
            logger.info(
                "LLM prompt prefix unverified",
                extra={
                    "extra_data": {
                        "session_id": session_id,
                        "channel": channel,
                        "provider_id": provider_id,
                        "model": model,
                        "llm_request_id": llm_request_id,
                        "reason": "no_baseline",
                        "item_count": len(snapshot.hashes),
                    }
                },
            )
            return None
        divergence = next(
            (
                index
                for index, (left, right) in enumerate(
                    zip(previous.hashes, snapshot.hashes, strict=False)
                )
                if left != right
            ),
            None,
        )
        if divergence is None:
            if len(snapshot.hashes) >= len(previous.hashes):
                PROMPT_PREFIX_CHECKS_TOTAL.labels(provider_id, channel, "extended").inc()
                return None
            divergence = len(snapshot.hashes)
        PROMPT_PREFIX_CHECKS_TOTAL.labels(provider_id, channel, "diverged").inc()
        before = previous.items[divergence] if divergence < len(previous.items) else None
        after = snapshot.items[divergence] if divergence < len(snapshot.items) else None
        kind = item_kind(before if before is not None else after)
        PROMPT_PREFIX_DIVERGENCE_TOTAL.labels(provider_id, channel, kind).inc()
        diagnostics: dict[str, Any] = {
            "session_id": session_id,
            "channel": channel,
            "provider_id": provider_id,
            "model": model,
            "llm_request_id": llm_request_id,
            "divergence_index": divergence,
            "previous_item_count": len(previous.hashes),
            "item_count": len(snapshot.hashes),
            "stable_prefix_bytes": sum(snapshot.sizes[:divergence]),
            "previous_total_bytes": sum(previous.sizes),
            "previous_item_kind": item_kind(before) if before is not None else None,
            "item_kind": item_kind(after) if after is not None else None,
            "previous_notice_source": notice_source(before),
            "notice_source": notice_source(after),
            "difference_path": (
                first_difference_path(before, after)
                if before is not None and after is not None
                else None
            ),
            "previous_neighbors": [
                item_kind(previous.items[i])
                for i in range(max(0, divergence - 2), min(len(previous.items), divergence + 3))
            ],
            "neighbors": [
                item_kind(snapshot.items[i])
                for i in range(max(0, divergence - 2), min(len(snapshot.items), divergence + 3))
            ],
        }
        if after is not None and before is not None:
            matches = [
                index
                for index, digest in enumerate(previous.hashes)
                if digest == snapshot.hashes[divergence]
            ]
            diagnostics["item_found_in_previous_at"] = matches[:3]
        logger.info("LLM prompt prefix diverged", extra={"extra_data": diagnostics})
        return diagnostics


PROMPT_PREFIX_TRACKER = PromptPrefixTracker()
