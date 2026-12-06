"""Embedded document chat: the published declaration and the reader-facing contract."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import Field, model_validator

from cognis.models.rich_actions import MAX_DOCUMENT_ACTIONS
from cognis.models.rich_data import NAME_PATTERN, Definition

DOCUMENT_CHAT_DEFAULT_PROFILE = "system:document-chat"
DOCUMENT_CHAT_MESSAGE_MAX_CHARS = 4000
AGENT_REFERENCE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"


class ChatDeclaration(Definition):
    """Who answers a document's readers, with which tools, and how the panel opens.

    ``agent`` is ``producer`` (the document's owning agent) or an agent the
    document owner can use. ``step_profile`` names an existing hard step profile;
    it can only narrow the document-chat tools. ``actions`` lists the declared
    actions the agent may run (omitted: all of them). ``guests`` decides what a
    reader who may read but not chat sees: a read-only notice or no entry.
    """

    agent: str = Field(default="producer", pattern=AGENT_REFERENCE_PATTERN)
    step_profile: str = Field(default=DOCUMENT_CHAT_DEFAULT_PROFILE, min_length=1, max_length=128)
    greeting: str | None = Field(default=None, min_length=1, max_length=500)
    suggestions: list[str] = Field(default_factory=list, max_length=4)
    instructions: str | None = Field(default=None, min_length=1, max_length=4000)
    allow_revisions: bool = False
    actions: list[str] | None = Field(default=None, max_length=MAX_DOCUMENT_ACTIONS)
    guests: Literal["read_only", "hidden"] = "read_only"

    @model_validator(mode="after")
    def check_lists(self) -> ChatDeclaration:
        if any(not 1 <= len(item.strip()) <= 120 for item in self.suggestions):
            raise ValueError("suggestions must be nonempty and at most 120 characters")
        if len(set(self.suggestions)) != len(self.suggestions):
            raise ValueError("suggestions must be unique")
        if self.actions is not None and (
            len(set(self.actions)) != len(self.actions)
            or any(re.fullmatch(NAME_PATTERN, name) is None for name in self.actions)
        ):
            raise ValueError("chat actions must be unique declared action names")
        return self


def validate_chat_contract(payload: dict[str, Any]) -> None:
    """Validate the declaration's structure and action references; owners are checked on write."""
    from cognis.models.deliverable import RichPayloadValidationError

    if "chat" not in payload:
        return
    try:
        declaration = ChatDeclaration.model_validate(payload["chat"])
        declared = payload.get("actions") or {}
        missing = [name for name in declaration.actions or [] if name not in declared]
        if missing:
            raise ValueError(f"chat actions must name declared actions: {', '.join(missing)}")
    except ValueError as exc:
        raise RichPayloadValidationError(
            reason="invalid_rich_chat_definition", path="$.chat", expected=str(exc)
        ) from exc
    payload["chat"] = declaration.model_dump(mode="json", exclude_none=True)


def chat_actions(declaration: ChatDeclaration, payload: dict[str, Any]) -> list[str]:
    """The declared actions the chat agent may run, in payload order."""
    declared = list((payload.get("actions") or {}).keys())
    if declaration.actions is None:
        return declared
    return [name for name in declared if name in declaration.actions]


class DocumentReadArguments(Definition):
    """Read the current document revision in pages."""

    part: Literal["payload", "data", "source"] = Field(
        default="payload",
        description="payload: the Rich document JSON; data: evaluated data for the reader's "
        "params; source: the current head of one declared data source (its text, or the "
        "tables and columns of a binary source).",
    )
    source: str | None = Field(
        default=None,
        pattern=NAME_PATTERN,
        description="Declared data source name, required for part=source.",
    )
    offset: int = Field(default=0, ge=0, description="Character offset into the text.")

    @model_validator(mode="after")
    def source_part(self) -> DocumentReadArguments:
        if (self.part == "source") != (self.source is not None):
            raise ValueError("source is required for part=source and only there")
        return self


class DocumentActionRunArguments(Definition):
    """Run one action the document declares for its chat, as the reader."""

    action: str = Field(pattern=NAME_PATTERN, description="Declared action name.")
    inputs: dict[str, Any] = Field(
        default_factory=dict, max_length=24, description="Action inputs by declared name."
    )
    params: dict[str, Any] | None = Field(
        default=None,
        max_length=24,
        description="Document params for the run; omitted: the reader's current params.",
    )


class LiteralEdit(Definition):
    old_string: str = Field(min_length=1)
    new_string: str
    replace_all: bool = False


class DocumentReviseArguments(Definition):
    """Revise the current document with literal edits or an RFC 6902 JSON Patch."""

    summary: str = Field(
        min_length=1, max_length=200, description="One line shown to the reader in the chat."
    )
    edits: list[LiteralEdit] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Literal replacements inside string values of the document JSON.",
    )
    patch: list[dict[str, Any]] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="RFC 6902 operations on the document JSON; actions, chat and data_sources "
        "cannot change.",
    )

    @model_validator(mode="after")
    def one_form(self) -> DocumentReviseArguments:
        if (self.edits is None) == (self.patch is None):
            raise ValueError("Supply exactly one of edits or patch")
        return self


class DocumentChatMessageRequest(Definition):
    content: str = Field(min_length=1, max_length=DOCUMENT_CHAT_MESSAGE_MAX_CHARS)
    client_message_id: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict, max_length=24)

    @model_validator(mode="after")
    def bounded_params(self) -> DocumentChatMessageRequest:
        if len(json.dumps(self.params, default=str)) > 8_000:
            raise ValueError("params exceed 8000 characters")
        return self


class DocumentChatItem(Definition):
    """One reader-visible transcript item; tool internals are never exposed."""

    id: str
    kind: Literal["message", "event"]
    role: Literal["user", "assistant"] | None = None
    content: str = ""
    # "refused": the turn did not run; label says why (step profile unavailable).
    event: Literal["revised", "action", "source", "refused"] | None = None
    label: str | None = None
    revision: int | None = None
    status: Literal["running", "completed", "failed"] | None = None
    created_at: str | None = None


class DocumentChatState(Definition):
    """The reader's chat panel: availability, why it is read-only, and the transcript."""

    available: bool
    can_chat: bool
    reason: Literal["not_permitted", "join_required", "step_profile_unavailable"] | None = None
    # Readable explanation for ``step_profile_unavailable``.
    message: str | None = None
    agent_name: str | None = None
    agent_avatar_url: str | None = None
    greeting: str | None = None
    suggestions: list[str] = Field(default_factory=list)
    conversation_id: str | None = None
    items: list[DocumentChatItem] = Field(default_factory=list)
    pending: bool = False
