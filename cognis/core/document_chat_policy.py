"""Tool and memory boundary for embedded document chat conversations.

A document chat conversation runs in the document owner's context but answers
untrusted readers. Its conversation context carries a binding
(``platform_data["kind"] == "document_chat"``) naming the hard step profile that
limits it. The step-profile resolver owns that reference: the turn resolves the
binding's profile as its step level and refuses to run with
``StepProfileUnavailableError`` when the profile is gone or no longer hard.
This module only adds the floor below on top of the resolved profile.
"""

from __future__ import annotations

from typing import Any, Protocol

from cognis.core.step_profiles import ResolvedStepProfile, step_profile_allows_tool
from cognis.models.tool import ToolCall, ToolDefinition, ToolResult, tool_matches_identifier
from cognis.models.workflow import StepProfileMode

DOCUMENT_CHAT_KIND = "document_chat"
# Deliverable render metadata naming the chat's declared profile (deletion protection).
CHAT_STEP_PROFILE_KEY = "chat_step_profile"
DOCUMENT_READ = "document_read"
DOCUMENT_ACTION_RUN = "document_action_run"
DOCUMENT_REVISE = "document_revise"
DOCUMENT_CHAT_TOOL_NAMES = frozenset({DOCUMENT_READ, DOCUMENT_ACTION_RUN, DOCUMENT_REVISE})
DOCUMENT_SOURCE_TOOLS = frozenset({"data_sql", "artifact_write"})
# Revising a document covers its payload and its declared data sources.
DOCUMENT_REVISION_TOOLS = frozenset({DOCUMENT_REVISE, *DOCUMENT_SOURCE_TOOLS})
# Inventory tools a document chat may ever see; its step profile chooses among them.
DOCUMENT_CHAT_FLOOR_TOOLS = frozenset({"get_current_datetime"})


class DocumentChatTools(Protocol):
    """The controller-side handler of the document chat tools."""

    async def handle(
        self, tc: ToolCall, conversation_id: str, turn_id: str | None
    ) -> ToolResult: ...


def is_document_chat(conversation: Any) -> bool:
    """Whether a conversation row is a document chat.

    Like a managed conversation's target, it is read-only from the chat app: it
    takes messages only through the document chat route, which checks the reader.
    """
    context_data = getattr(conversation, "context_data", None)
    return isinstance(context_data, dict) and context_data.get("kind") == DOCUMENT_CHAT_KIND


DOCUMENT_CHAT_READ_ONLY = "Document chats take messages only in the document's chat panel."


def document_chat_binding(context: Any) -> dict[str, Any] | None:
    """Return the document chat binding of a conversation context, or None."""
    platform_data = getattr(context, "platform_data", None)
    if not isinstance(platform_data, dict) or platform_data.get("kind") != DOCUMENT_CHAT_KIND:
        return None
    binding = platform_data.get(DOCUMENT_CHAT_KIND)
    # A marked conversation without a binding fails closed: no tools at all.
    return binding if isinstance(binding, dict) else {}


def document_chat_step_profile_id(platform_data: dict[str, Any]) -> str | None:
    """The hard profile bound to a document chat conversation."""
    if platform_data.get("kind") != DOCUMENT_CHAT_KIND:
        return None
    binding = platform_data.get(DOCUMENT_CHAT_KIND)
    profile_id = binding.get("step_profile") if isinstance(binding, dict) else None
    return profile_id if isinstance(profile_id, str) and profile_id else "system:document-chat"


def document_chat_tool_allowed(
    *,
    tool_name: str,
    tool: ToolDefinition | None,
    context: Any,
    profile: ResolvedStepProfile | None,
) -> bool:
    """Allow a tool in a document chat only when its hard profile and declaration do.

    ``tool`` is the classified inventory definition; controller tools have none and
    are denied except the document chat tools the profile includes by name.
    Memory tools are denied regardless of the profile.
    """
    binding = document_chat_binding(context)
    if binding is None:
        return True
    if profile is None or profile.mode != StepProfileMode.HARD or profile.config is None:
        return False
    # A missing or deleted profile resolves to the default's rules; the chat then gets nothing.
    platform_data = getattr(context, "platform_data", None)
    if not isinstance(platform_data, dict) or (
        profile.profile_id != document_chat_step_profile_id(platform_data)
    ):
        return False
    overrides = profile.config.tool_overrides
    if tool_name in DOCUMENT_CHAT_TOOL_NAMES or tool_name in DOCUMENT_SOURCE_TOOLS:
        if tool_name in DOCUMENT_REVISION_TOOLS and binding.get("allow_revisions") is not True:
            return False
        if tool_name == DOCUMENT_ACTION_RUN and not binding.get("actions"):
            return False
        names = {tool_name, f"builtin:{tool_name}"}
        if any(identifier in names for identifier in overrides.exclude):
            return False
        return any(identifier in names for identifier in overrides.include)
    # A declared profile can only narrow the chat: nothing outside this floor runs.
    if tool is None or tool.name not in DOCUMENT_CHAT_FLOOR_TOOLS:
        return False
    if any(tool_matches_identifier(tool, identifier) for identifier in overrides.exclude):
        return False
    return step_profile_allows_tool(tool, profile)


def filter_document_chat_controller_schemas(
    schemas: list[dict[str, Any]], *, context: Any, profile: ResolvedStepProfile | None
) -> list[dict[str, Any]]:
    """Keep only the document chat controller schemas the boundary allows."""
    if document_chat_binding(context) is None:
        return schemas
    result = []
    for schema in schemas:
        function = schema.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and document_chat_tool_allowed(
            tool_name=name, tool=None, context=context, profile=profile
        ):
            result.append(schema)
    return result
