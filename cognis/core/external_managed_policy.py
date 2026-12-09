"""Fail-closed capability policy for managed external conversations."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from cognis.models.tool import ToolDefinition, stable_tool_id
from cognis.providers.memory.policy import MemoryRuntimePolicy

MEMORY_SEARCH_TOOLS = frozenset({"memory_search", "memory_find", "memory_ask"})
MEMORY_MUTATION_TOOLS = frozenset(
    {
        "memory_add",
        "memory_add_batch",
        "memory_update",
        "memory_delete",
        "memory_save_artifact",
        "memory_delete_artifact",
    }
)


MANAGED_CHANNEL_CONTROL_TOOL_IDS = (
    "builtin:agent_conversation_send_controller",
    "builtin:agent_conversation_complete",
)
# Execution-contract controller tools a channel child may be granted. Each one is
# also offered on the child's direct-chat surface, so a grant always exposes it.
MANAGED_CHANNEL_GRANTABLE_CONTROLLER_TOOLS = frozenset({"write_deliverable", "attach_artifact"})


class ChannelToolGrantError(ValueError):
    """A requested channel tool cannot be granted."""


def is_external_memory_floor_excluded(tool_name: str) -> bool:
    """Return whether the external floor removes a memory tool in every channel."""

    return tool_name in MEMORY_MUTATION_TOOLS or (
        tool_name.startswith("memory_") and tool_name not in MEMORY_SEARCH_TOOLS
    )


def resolve_channel_tool_grant(
    candidates: list[ToolDefinition],
    *,
    allowed_tools: list[str],
    profile_selects: Any = None,
) -> list[str]:
    """Resolve a channel's immutable tool allowlist to stable tool IDs.

    ``candidates`` are the tools the controller may hand to the target agent.
    Explicit ``allowed_tools`` entries (names or stable IDs) must each name a
    candidate the external floor would keep. ``profile_selects`` (a predicate
    over candidates, from a step profile's rules) adds every candidate it
    selects, minus floor-excluded memory tools. The result never contains a
    tool outside ``candidates``; the fixed child controls are added by the caller.
    """

    by_reference: dict[str, ToolDefinition] = {}
    for tool in candidates:
        by_reference.setdefault(stable_tool_id(tool), tool)
        by_reference.setdefault(tool.name, tool)
    granted: list[str] = []
    for raw in allowed_tools:
        value = str(raw).strip()
        if value in MANAGED_CHANNEL_CONTROL_TOOL_IDS or value in {
            tool_id.rsplit(":", 1)[-1] for tool_id in MANAGED_CHANNEL_CONTROL_TOOL_IDS
        }:
            continue
        named = by_reference.get(value)
        if not value or named is None:
            raise ChannelToolGrantError(f"Tool is not currently available: {value}")
        if is_external_memory_floor_excluded(named.name):
            raise ChannelToolGrantError(
                f"Tool cannot be granted to a managed channel: {value}. "
                "Channels may only search memory."
            )
        granted.append(stable_tool_id(named))
    if profile_selects is not None:
        granted.extend(
            stable_tool_id(tool)
            for tool in candidates
            if profile_selects(tool) and not is_external_memory_floor_excluded(tool.name)
        )
    return list(dict.fromkeys(granted))


def external_managed_policy(context: Any) -> dict[str, Any] | None:
    """Return the immutable external policy snapshot from conversation context."""

    platform_data = getattr(context, "platform_data", None)
    if not isinstance(platform_data, dict):
        return None
    if platform_data.get("managed_conversation_kind") != "channel":
        return None
    policy = platform_data.get("managed_creation_policy_snapshot")
    return policy if isinstance(policy, dict) else {}


def restrict_external_memory_policy(
    policy: MemoryRuntimePolicy,
    context: Any,
) -> MemoryRuntimePolicy:
    """Keep configured bootstrap memory but disable ambient recall and writes."""

    from cognis.core.document_chat_policy import document_chat_binding

    if document_chat_binding(context) is not None:
        # Untrusted document readers must not reach the owner's memories in any form.
        return replace(
            policy,
            enabled=False,
            bootstrap_instructions=False,
            bootstrap_core=False,
            auto_recall=False,
            auto_remember=False,
            tools_enabled=False,
        )
    if external_managed_policy(context) is None:
        return policy
    return replace(policy, auto_recall=False, auto_remember=False)


def external_tool_allowed(
    *,
    tool_name: str,
    tool_id: str,
    context: Any,
    memory_backend_configured: bool,
) -> bool:
    """Apply the creation snapshot, allowlist, and non-bypassable external floor."""

    policy = external_managed_policy(context)
    if policy is None:
        return True
    snapshot = {str(value) for value in policy.get("tool_ids", []) if value}
    allowlist = {str(value) for value in policy.get("explicit_tool_allowlist", []) if value}
    if tool_id not in snapshot and tool_name not in snapshot:
        return False
    if tool_id not in allowlist and tool_name not in allowlist:
        return False
    if is_external_memory_floor_excluded(tool_name):
        return False
    if tool_name in MEMORY_SEARCH_TOOLS:
        return bool(
            memory_backend_configured and policy.get("memory_search_safety_permitted") is True
        )
    return True


def filter_external_tool_definitions(
    tools: list[ToolDefinition],
    *,
    context: Any,
    memory_backend_configured: bool,
) -> list[ToolDefinition]:
    """Filter runtime definitions without ever adding a tool."""

    return [
        tool
        for tool in tools
        if external_tool_allowed(
            tool_name=tool.name,
            tool_id=stable_tool_id(tool),
            context=context,
            memory_backend_configured=memory_backend_configured,
        )
    ]


def filter_external_controller_schemas(
    schemas: list[dict[str, Any]],
    *,
    context: Any,
    memory_backend_configured: bool,
) -> list[dict[str, Any]]:
    """Filter controller schemas by their stable builtin names."""

    filtered: list[dict[str, Any]] = []
    for schema in schemas:
        function = schema.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str):
            continue
        if external_tool_allowed(
            tool_name=name,
            tool_id=f"builtin:{name}",
            context=context,
            memory_backend_configured=memory_backend_configured,
        ):
            filtered.append(schema)
    return filtered
