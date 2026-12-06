"""Effective, bounded ordinary-tool plans for controller-governed programs."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from cognis.core.chat_modes import has_read_operation
from cognis.models.program import (
    PROGRAM_TOOL_SEARCH_MAX_RESULTS,
    ProgramToolDescriptor,
    ProgramToolEntry,
    ProgramToolPlan,
)
from cognis.models.tool import ToolDefinition, stable_tool_id, tool_input_schema
from cognis.tools.registry import ToolRegistry

# Programs may call every tool of the agent's current inventory; each nested
# call still passes ToolRouter, the agent's permissions and Intaris. Only tools
# that cannot work from inside a kernel cell are excluded:
# - the program runtime itself (no recursive kernels);
# - turn-control tools (category "workflow": step completion, interactive
#   questions, credential prompts, executor/profile switches), which the agent
#   loop handles between model cycles, not as ordinary calls, and managed-
#   channel tools that end the current turn;
# - tool-discovery meta tools; programs use cognis.tools.search/describe, which
#   resolve against this plan.
#
# A plan is a compact allowlist (ID, alias, schema hash). Descriptions and
# schemas are resolved on demand from the current registry, so neither the plan
# nor the per-cell executor request grows with descriptor size.
_NEVER_NESTED_CATEGORIES = frozenset({"program", "workflow"})
_NEVER_NESTED_NAMES = frozenset(
    {
        "python_execute",
        "python_kernel_status",
        "python_kernel_reset",
        "call_tool",
        "search_tools",
        "describe_tool",
        "validate_tool_call",
        "agent_conversation_send_controller",
        "agent_conversation_complete",
    }
)
_MODEL_INVOKING_NAMES = frozenset(
    {
        "web_research",
        "image_generate",
        "video_generate",
        "speech_synthesize",
        "speech_transcribe",
    }
)
_NESTED_SOURCE_TYPES = frozenset({"builtin", "executor", "local_mcp", "intaris_mcp"})


def _canonical_digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _tool_schema_hash(definition: ToolDefinition) -> str:
    descriptor = getattr(definition, "descriptor", None)
    schema_hash = getattr(descriptor, "schema_hash", None)
    if isinstance(schema_hash, str) and schema_hash:
        return schema_hash
    return _canonical_digest(
        {
            "tool_id": stable_tool_id(definition),
            "input_schema": tool_input_schema(definition),
            "output_schema": (
                definition.descriptor.output_schema
                if definition.descriptor is not None
                else definition.output_schema
            ),
        }
    )


def _tool_alias(definition: ToolDefinition, *, collision: bool) -> str:
    base = re.sub(r"\W+", "_", definition.name).strip("_")
    if not base or base[0].isdigit():
        base = f"cognis_tool_{_canonical_digest(stable_tool_id(definition))[:8]}"
    if collision:
        base = f"{base}_{_canonical_digest(stable_tool_id(definition))[:8]}"
    return base


def program_tool_exclusion_reason(
    definition: ToolDefinition,
    *,
    read_only_required: bool = False,
    exclude_model_invoking: bool = False,
    workflow: bool = False,
) -> str | None:
    """Return why a tool is unavailable to a program in the given policy."""
    if definition.name in _NEVER_NESTED_NAMES:
        return "tool cannot run inside a program"
    if definition.category in _NEVER_NESTED_CATEGORIES:
        return "turn-control tools are unavailable inside a program"
    if definition.source.type not in _NESTED_SOURCE_TYPES:
        return "tool source is not controller-governable"
    if workflow and definition.category in {"memory", "knowledgebase"}:
        return "model-backed tools are not available to workflow programs"
    # A read-only plan admits a tool with a read operation; each call is then
    # held to a read operation when it is dispatched.
    if read_only_required and not has_read_operation(definition):
        return "tool is not marked read-only"
    if exclude_model_invoking and (
        definition.name in _MODEL_INVOKING_NAMES
        or definition.category in {"image", "video", "speech", "inference"}
    ):
        return "model-invoking tools are unavailable"
    return None


def _plan_admits(
    definition: ToolDefinition,
    *,
    read_only_required: bool,
    exclude_model_invoking: bool,
    allowed: set[str] | None,
) -> bool:
    if allowed is not None and (
        definition.name not in allowed and stable_tool_id(definition) not in allowed
    ):
        return False
    return (
        program_tool_exclusion_reason(
            definition,
            read_only_required=read_only_required,
            exclude_model_invoking=exclude_model_invoking,
        )
        is None
    )


def build_effective_program_plan(
    registry: ToolRegistry,
    *,
    read_only_required: bool = False,
    exclude_model_invoking: bool = False,
    allowed_tool_ids: list[str] | tuple[str, ...] | set[str] | None = None,
) -> ProgramToolPlan:
    """Freeze the current assignable plan without granting new authority.

    The source registry already reflects the agent's tool assignment and current
    runtime inventory. The program-specific exclusions only remove tools that
    cannot run inside a kernel cell; every call still passes through ToolRouter
    and fresh policy evaluation.
    """
    allowed = set(allowed_tool_ids) if allowed_tool_ids is not None else None
    candidates = [
        registered.definition
        for registered in registry.items()
        if _plan_admits(
            registered.definition,
            read_only_required=read_only_required,
            exclude_model_invoking=exclude_model_invoking,
            allowed=allowed,
        )
    ]
    candidates.sort(key=lambda item: stable_tool_id(item))
    name_counts: dict[str, int] = {}
    for definition in candidates:
        name_counts[definition.name] = name_counts.get(definition.name, 0) + 1
    tools = [
        ProgramToolEntry(
            tool_id=stable_tool_id(definition),
            name=definition.name,
            alias=_tool_alias(definition, collision=name_counts[definition.name] > 1),
            schema_hash=_tool_schema_hash(definition),
            read_only=definition.read_only,
        )
        for definition in candidates
    ]
    return ProgramToolPlan(
        plan_hash=_canonical_digest([item.model_dump(mode="json") for item in tools]),
        tools=tools,
        read_only_required=read_only_required,
        exclude_model_invoking=exclude_model_invoking,
        allowed_tool_ids=sorted(allowed) if allowed is not None else None,
    )


def _current_descriptor(
    registry: ToolRegistry, plan: ProgramToolPlan, entry: ProgramToolEntry
) -> ProgramToolDescriptor | None:
    """Resolve a frozen entry against the current registry and plan policy."""
    registered = registry.get(entry.name)
    if registered is None:
        return None
    definition = registered.definition
    if (
        stable_tool_id(definition) != entry.tool_id
        or _tool_schema_hash(definition) != entry.schema_hash
        or not _plan_admits(
            definition,
            read_only_required=plan.read_only_required,
            exclude_model_invoking=plan.exclude_model_invoking,
            allowed=set(plan.allowed_tool_ids) if plan.allowed_tool_ids is not None else None,
        )
    ):
        return None
    return ProgramToolDescriptor(
        tool_id=entry.tool_id,
        name=entry.name,
        alias=entry.alias,
        schema_hash=entry.schema_hash,
        description=definition.description[:8192],
        input_schema=tool_input_schema(definition),
        read_only=definition.read_only,
        output_schema=(
            definition.descriptor.output_schema
            if definition.descriptor is not None
            else definition.output_schema
        ),
    )


def resolve_program_tool(
    registry: ToolRegistry,
    plan: ProgramToolPlan,
    *,
    tool_id: str,
    schema_hash: str,
) -> ProgramToolDescriptor | None:
    """Return the current descriptor of one exact tool in a frozen plan.

    The tool must be in the frozen plan with the same schema hash and still be
    admitted by the current registry under the plan's policy.
    """
    entry = next(
        (
            item
            for item in plan.tools
            if item.tool_id == tool_id and item.schema_hash == schema_hash
        ),
        None,
    )
    return _current_descriptor(registry, plan, entry) if entry is not None else None


def describe_program_tool(
    registry: ToolRegistry, plan: ProgramToolPlan, key: str
) -> ProgramToolDescriptor | None:
    """Resolve a tool ID, alias, or name in a frozen plan to its descriptor."""
    for field in ("tool_id", "alias", "name"):
        entry = next((item for item in plan.tools if getattr(item, field) == key), None)
        if entry is not None:
            return _current_descriptor(registry, plan, entry)
    return None


def search_program_tools(
    registry: ToolRegistry, plan: ProgramToolPlan, query: str, limit: int
) -> list[ProgramToolDescriptor]:
    """Search a frozen plan, ranking exact identifiers before partial matches."""
    text = query.casefold()
    ranked: list[tuple[int, int, ProgramToolEntry]] = []
    for index, entry in enumerate(plan.tools):
        identifiers = (entry.tool_id.casefold(), entry.name.casefold(), entry.alias.casefold())
        if text in identifiers:
            rank = 0
        elif text in identifiers[1] or text in identifiers[2]:
            rank = 1
        elif text in identifiers[0]:
            rank = 2
        else:
            registered = registry.get(entry.name)
            if registered is None or text not in registered.definition.description.casefold():
                continue
            rank = 2
        ranked.append((rank, index, entry))
    ranked.sort(key=lambda item: (item[0], item[1]))
    bounded = max(1, min(limit, PROGRAM_TOOL_SEARCH_MAX_RESULTS))
    results: list[ProgramToolDescriptor] = []
    for _rank, _index, entry in ranked:
        descriptor = _current_descriptor(registry, plan, entry)
        if descriptor is not None:
            results.append(descriptor)
            if len(results) >= bounded:
                break
    return results


__all__ = [
    "build_effective_program_plan",
    "describe_program_tool",
    "program_tool_exclusion_reason",
    "resolve_program_tool",
    "search_program_tools",
]
