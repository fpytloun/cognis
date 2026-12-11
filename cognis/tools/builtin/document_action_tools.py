"""Agent tools that run a Rich deliverable's declared actions as the acting person."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cognis import json_codec as json
from cognis.core.feedback.primitives import Actor, FeedbackError, digest, encode
from cognis.models.deliverable import DeliverableRevisionError
from cognis.models.rich_actions import (
    ACTION_ADAPTER,
    ActionRunRequest,
    ActionRunResponse,
    FileInput,
)
from cognis.models.tool import NativeToolDefinition as ToolDefinition
from cognis.models.tool import ToolResult, ToolSource
from cognis.store.deliverable_storage import hydrate_deliverable_payload
from cognis.store.models import DeliverableActionRun, DeliverableRow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from cognis.core.rich_actions import RichActions

_SOURCE = ToolSource(type="builtin")

DELIVERABLE_ACTION_RUN_TOOL = ToolDefinition(
    name="deliverable_action_run",
    description=(
        "Run a declared action of a published Rich deliverable (dlv_) exactly as its "
        "Run button does: same input validation, owner workflow and run audit. The latest "
        "revision of the document runs. Needs write access to the document. Returns the "
        "run_id and status; follow it with deliverable_action_get. A repeated call with "
        "the same idempotency_key returns the same run instead of starting another."
    ),
    parameters={
        "type": "object",
        "properties": {
            "deliverable_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "dlv_ ID of any revision of the document.",
            },
            "action": {"type": "string", "minLength": 1, "maxLength": 64},
            "inputs": {
                "type": "object",
                "description": "Values for the action's declared inputs (file inputs are "
                "not supported).",
            },
            "params": {
                "type": "object",
                "description": "Document params the action's bindings evaluate with, as "
                "a reader's current view would set them. Omitted params use their defaults.",
            },
            "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "required": ["deliverable_id", "action"],
        "additionalProperties": False,
    },
    source=_SOURCE,
    category="artifact",
    read_only=False,
    non_bypassable=True,
    mutation_kind="execute",
    side_effects=[
        "Starts the action's workflow under the document owner's agent, with every effect "
        "that workflow has, and records the run in the document's action history."
    ],
    timeout_seconds=60,
    max_result_size=20_000,
)

DELIVERABLE_ACTION_GET_TOOL = ToolDefinition(
    name="deliverable_action_get",
    description=(
        "Read the current status, steps and outcome summary of a run started with "
        "deliverable_action_run (or by the same person in the document)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "deliverable_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "run_id": {"type": "string", "minLength": 1, "maxLength": 64},
        },
        "required": ["deliverable_id", "run_id"],
        "additionalProperties": False,
    },
    source=_SOURCE,
    category="artifact",
    read_only=True,
    timeout_seconds=30,
    max_result_size=20_000,
)

DOCUMENT_ACTION_TOOLS = (DELIVERABLE_ACTION_RUN_TOOL, DELIVERABLE_ACTION_GET_TOOL)


class _RunArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deliverable_id: str
    action: str = Field(min_length=1, max_length=64)
    inputs: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class _GetArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deliverable_id: str
    run_id: str = Field(min_length=1, max_length=64)


def _without_file_inputs(action: str, inputs: dict[str, Any]) -> Callable[[DeliverableRow], bool]:
    """Refuse values for file inputs: an agent has no upload of its own to give."""

    def admits(head: DeliverableRow) -> bool:
        definitions = ACTION_ADAPTER.validate_python((head.rich_payload or {}).get("actions", {}))
        definition = definitions.get(action)
        if definition is not None and any(
            isinstance(field, FileInput) and name in inputs
            for name, field in definition.inputs.items()
        ):
            raise FeedbackError(
                422, "file_inputs_unsupported", "File inputs cannot be given through this tool"
            )
        return True

    return admits


async def authorize_document_head(
    db: AsyncSession, head_id: str, *, user_email: str, runtime_metadata: dict[str, Any]
) -> None:
    """Require the agent's revision access and the person's read access to a lineage head.

    The agent needs the write access a revision needs; the person must be able to read
    the head from the calling conversation (a managed output stays fenced to its own
    conversation for the person's read).
    """
    from cognis.core.content_refs import authorize_supersedes_target
    from cognis.core.deliverable_reads import readable_deliverables

    conversation_id = runtime_metadata.get("conversation_id")
    try:
        await authorize_supersedes_target(
            db,
            head_id,
            user_email=user_email,
            accessor_conversation_id=conversation_id,
            accessor_agent_id=runtime_metadata.get("agent_id"),
            accessor_session_id=runtime_metadata.get("session_id"),
        )
    except DeliverableRevisionError as exc:
        if exc.code == "supersedes_access_denied":
            raise FeedbackError(403, "access_denied", str(exc)) from exc
        raise FeedbackError(404, "not_found", "Deliverable not found") from exc
    readable = await readable_deliverables(
        db, [head_id], user_email, accessor_conversation_id=conversation_id
    )
    if head_id not in readable:
        raise FeedbackError(404, "not_found", "Deliverable not found")


async def authorized_head(
    db: AsyncSession, deliverable_id: str, *, user_email: str, runtime_metadata: dict[str, Any]
) -> DeliverableRow:
    """Resolve any revision ID to its lineage head and authorize it."""
    from cognis.store.queries import get_deliverable, get_deliverable_lineage_head

    start = await get_deliverable(db, deliverable_id)
    head = (
        await get_deliverable_lineage_head(db, start.lineage_id or start.deliverable_id)
        if start is not None
        else None
    )
    if head is None:
        raise FeedbackError(404, "not_found", "Deliverable not found")
    await authorize_document_head(
        db, head.deliverable_id, user_email=user_email, runtime_metadata=runtime_metadata
    )
    return head


def _error(code: str, message: str, **details: Any) -> ToolResult:
    payload = {"error": code, "message": message, **details}
    return ToolResult(output=json.dumps(payload), is_error=True, metadata=payload)


def _run_result(run: ActionRunResponse) -> ToolResult:
    payload = run.model_dump(
        mode="json",
        include={
            "run_id",
            "deliverable_id",
            "action",
            "status",
            "outcome_summary",
            "error",
            "error_source",
            "owner_attention",
            "steps",
            "inputs",
            "params",
            "created_at",
            "completed_at",
            "conversation_id",
        },
    )
    return ToolResult(output=json.dumps(payload, ensure_ascii=False), metadata=payload)


async def handle_document_action_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    actions: RichActions | None,
    session_factory: Any | None,
    user_email: str | None,
    runtime_metadata: dict[str, Any],
    source_tool_call_id: str | None,
) -> ToolResult:
    """Authorize the agent on the lineage head, then act through RichActions as the person.

    `authorize_document_head` holds again inside the run's admission transaction. The
    person's act permission and the action's admission stay with RichActions.
    """
    if actions is None or session_factory is None or not user_email:
        return _error("unavailable", "Document actions are not available here.")
    if tool_name == DELIVERABLE_ACTION_RUN_TOOL.name and not runtime_metadata.get(
        "intaris_decided"
    ):
        # A run starts the owner's workflow; an agent without guardrails has no
        # Intaris decision behind the call, so it may not start one.
        return _error(
            "guardrails_required", "Running document actions requires Intaris guardrails."
        )
    conversation_id = runtime_metadata.get("conversation_id")
    try:
        parsed: _RunArguments | _GetArguments = (
            _RunArguments.model_validate(arguments)
            if tool_name == DELIVERABLE_ACTION_RUN_TOOL.name
            else _GetArguments.model_validate(arguments)
        )
        request = (
            ActionRunRequest(
                inputs=parsed.inputs,
                params=parsed.params,
                idempotency_key=parsed.idempotency_key
                or digest(
                    encode([conversation_id, runtime_metadata.get("turn_id"), source_tool_call_id])
                )[:64],
            )
            if isinstance(parsed, _RunArguments)
            else None
        )
    except ValidationError as exc:
        return _error("invalid_arguments", str(exc.errors(include_url=False)[0]["msg"]))
    email = user_email

    async def authorize(db: AsyncSession, head_id: str) -> None:
        await authorize_document_head(
            db, head_id, user_email=email, runtime_metadata=runtime_metadata
        )

    try:
        async with session_factory() as db:
            head = await authorized_head(
                db, parsed.deliverable_id, user_email=email, runtime_metadata=runtime_metadata
            )
            if isinstance(parsed, _GetArguments):
                # Only a run of this document is followed; resolving the document's
                # feedback subject for anything else would write one.
                existing = await db.get(DeliverableActionRun, parsed.run_id)
                if existing is None or existing.lineage_id != (
                    head.lineage_id or head.deliverable_id
                ):
                    raise FeedbackError(404, "not_found", "Action run not found")
        if isinstance(parsed, _RunArguments):
            # Refuse before the document's feedback subject is resolved (and written).
            await hydrate_deliverable_payload(head, actions.store)
            _without_file_inputs(parsed.action, parsed.inputs)(head)
        actor = Actor.user(user_email)
        subject_id = await actions.subject(actor, head.deliverable_id)
        if request is None:
            assert isinstance(parsed, _GetArguments)
            return _run_result(await actions.get(actor, subject_id, parsed.run_id))
        assert isinstance(parsed, _RunArguments)
        run = await actions.run(
            actor,
            subject_id,
            head.deliverable_id,
            parsed.action,
            request,
            admits=_without_file_inputs(parsed.action, request.inputs),
            authorize=authorize,
        )
    except FeedbackError as exc:
        return _error(exc.code, str(exc), **exc.details)
    return _run_result(run)
