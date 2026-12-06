"""Controller-owned deterministic step declarations; never user-message evidence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from cognis.core.program_guidance import PYTHON_EXECUTE_TOOL_NAME
from cognis.models.session import ConversationContext
from cognis.models.task import TaskModel
from cognis.models.tool import ToolCall
from cognis.models.workflow import StepDefinition, Workflow, WorkflowState
from cognis.runtime_context import RuntimeAccessContext

Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

# Persisted task/schedule provenance. ``owner_configured`` comes from the owner
# through the UI or API; ``owner_delegated`` from the owner's own primary agent
# acting in the owner's root chat. Both authorize the stored workflow like the
# owner did. ``agent_composed`` (and a historical NULL) never does.
OWNER_CONFIGURED: Final = "owner_configured"
OWNER_DELEGATED: Final = "owner_delegated"
AGENT_COMPOSED: Final = "agent_composed"
GRANTING_ORIGINS = frozenset({OWNER_CONFIGURED, OWNER_DELEGATED})


def agent_creation_origin(
    access: RuntimeAccessContext | None,
    conversation_context: ConversationContext | None,
    *,
    owner_admitted: bool,
) -> Literal["owner_delegated", "agent_composed"]:
    """Return the provenance of a task or schedule an agent configures.

    The owner's own primary agent acts for the owner in the owner's root chat,
    the surface that already manages agents, MCP servers and settings, in a
    turn the owner started (``owner_admitted``): the owner's authenticated
    input (web/API chat, or a verified owner on a messaging channel), or a
    follow-up continuing a chain the owner started (``continues_owner_chain``).
    Shared agents used by another user, other users' agents, unverified
    channel senders, follow-ups of anyone else's input, delegated children,
    hooks, managed agent or channel conversations, task steps and task-control
    chats do not.
    """
    from cognis.core.orchestration_policy import (
        OrchestrationSurface,
        classify_orchestration_surface,
    )

    if (
        owner_admitted
        and access is not None
        and access.is_root_owner_primary_chat
        and access.task_id is None
        and access.control_surface is None
        and conversation_context is not None
        and (conversation_context.platform_data or {}).get("kind") != "task_control"
        and classify_orchestration_surface(conversation_context)
        not in {OrchestrationSurface.MANAGED_AGENT_CONVERSATION, OrchestrationSurface.TASK}
    ):
        return OWNER_DELEGATED
    return AGENT_COMPOSED


# The longest chain of automatic continuations followed back to its start,
# and the admissions read per page while looking for one predecessor.
_CONTINUATION_DEPTH = 20
_PREDECESSOR_PAGE = 100


async def continues_owner_chain(
    session_factory: Any,
    *,
    owner_email: str,
    conversation_id: str,
    conversation_type: str,
    turn_id: str,
    follow_up: Any,
) -> bool:
    """Whether a follow-up turn continues a chain the conversation's owner started.

    A follow-up has no human sender; it inherits from what caused it:

    - a task's result or gate: the task's durable origin, whichever chat the
      result is delivered to;
    - an automatic continuation: the turn it continues (the durable handoff);
    - any other follow-up (a delegation or managed-conversation result, an
      answered question, a background tool, a loop fire) returns to the
      conversation whose turn started its work. Only a web chat guarantees
      that turn was the owner's own (every human turn there is the owner's
      authenticated input); in a messaging-channel chat an unverified sender
      may have started it, so those stay outside the owner's authority.

    Hooks and other project members' task results never qualify; a missing
    link fails closed.
    """
    from cognis.core.followups import (
        ContinuationFollowUp,
        GateFollowUp,
        TaskResultFollowUp,
        is_hook_follow_up,
    )
    from cognis.store.models import Task

    for _ in range(_CONTINUATION_DEPTH):
        if is_hook_follow_up(follow_up) or (
            isinstance(follow_up, TaskResultFollowUp) and follow_up.project_result
        ):
            return False
        if isinstance(follow_up, TaskResultFollowUp | GateFollowUp):
            async with session_factory() as db:
                task = await db.get(Task, follow_up.task_id)
            return (
                task is not None
                and task.created_by == owner_email
                and task.creation_origin in GRANTING_ORIGINS
            )
        if not isinstance(follow_up, ContinuationFollowUp):
            return conversation_type == "web"
        predecessor = await _continued_turn(session_factory, conversation_id, turn_id)
        if predecessor is None:
            return False
        turn_id, follow_up, origin = predecessor
        if follow_up is None:
            # The chain started with a person's message.
            return bool(origin and origin.authenticated and not origin.system_initiated)
    return False


async def _continued_turn(
    session_factory: Any, conversation_id: str, turn_id: str
) -> tuple[str, Any, Any] | None:
    """The turn an automatic continuation continues: (turn ID, its follow-up, its origin).

    The handoff records the successor on the predecessor's outcome. Columns are
    decoded in Python: PostgreSQL cannot extract JSON paths from payloads
    that contain a NUL escape.
    """
    from sqlalchemy import select

    from cognis.core.followups import parse_follow_up_metadata
    from cognis.core.trusted_evidence import deserialize_evidence_origin
    from cognis.store.models import DirectTurnRequestRow

    async with session_factory() as db:
        before = await db.scalar(
            select(DirectTurnRequestRow.admission_order).where(
                DirectTurnRequestRow.conversation_id == conversation_id,
                DirectTurnRequestRow.turn_id == turn_id,
            )
        )
        request_id = None
        while before is not None and request_id is None:
            candidates = (
                await db.execute(
                    select(
                        DirectTurnRequestRow.admission_order,
                        DirectTurnRequestRow.request_id,
                        DirectTurnRequestRow.outcome,
                    )
                    .where(
                        DirectTurnRequestRow.conversation_id == conversation_id,
                        DirectTurnRequestRow.admission_order < before,
                        DirectTurnRequestRow.outcome.is_not(None),
                    )
                    .order_by(DirectTurnRequestRow.admission_order.desc())
                    .limit(_PREDECESSOR_PAGE)
                )
            ).all()
            request_id = next(
                (
                    candidate_id
                    for _, candidate_id, outcome in candidates
                    if isinstance(outcome, dict)
                    and outcome.get("phase") == "automatic_continuation_handoff"
                    and outcome.get("successor_turn_id") == turn_id
                ),
                None,
            )
            before = candidates[-1][0] if len(candidates) == _PREDECESSOR_PAGE else None
        if request_id is None:
            return None
        row = await db.scalar(
            select(DirectTurnRequestRow).where(DirectTurnRequestRow.request_id == request_id)
        )
    metadata = (row.payload or {}).get("metadata") if row is not None else None
    if row is None or not isinstance(metadata, dict):
        return None
    raw_follow_up = metadata.get("follow_up")
    try:
        follow_up = (
            parse_follow_up_metadata(raw_follow_up) if isinstance(raw_follow_up, dict) else None
        )
    except ValueError:
        # A follow-up this release cannot read is no link.
        return None
    return row.turn_id, follow_up, deserialize_evidence_origin(metadata.get("evidence_origin"))


def canonical_digest(value: Any) -> str:
    """Hash canonical JSON, shared byte-for-byte with the Intaris contract."""
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def admission_call_id(logical_call_id: str, attempt: int) -> str:
    """Name one Intaris admission of a canonical controller call.

    Intaris admits each logical call at most once. A replay that reconciliation
    proved safe is a new dispatch and needs its own admission; the canonical call
    ID, events and executor receipts stay unchanged. Attempt 0 is the call itself.
    """
    if type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid admission attempt")
    return logical_call_id if attempt == 0 else f"{logical_call_id}.a{attempt}"


class WorkflowStepDeclaration(BaseModel):
    """Frozen v1 wire contract. No raw argument contents or human claims."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: Literal[1] = 1
    origin: Literal["controller_workflow_step"] = "controller_workflow_step"
    session_id: Identifier
    task_id: Identifier
    workflow_id: Identifier
    step_name: Identifier
    step_run_id: Identifier
    logical_call_id: Identifier
    workflow_definition_digest: Digest
    step_definition_digest: Digest
    rendered_args_digest: Digest
    tool: Identifier
    evaluated_args_digest: Digest
    executor_id: Identifier
    # Frozen v1 wire value: owner-delegated scopes declare ``owner_configured``.
    authorized_by: Literal["owner_configured", "agent_composed"]
    projection: Literal["exact", "unsupported"]

    @property
    def declaration_digest(self) -> str:
        return canonical_digest(self.model_dump(mode="json"))


class WorkflowStepReceipt(BaseModel):
    """Validated declaration acknowledgement; not an execution approval."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    ok: Literal[True]
    declaration_digest: Digest
    admission_revision: int = Field(ge=0)


class WorkflowEvaluationBinding(BaseModel):
    """Controller-only identity and declaration retained across admission retries."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    declaration: WorkflowStepDeclaration
    user_email: Identifier
    agent_id: Identifier

    @property
    def controller_context(self) -> dict[str, str]:
        return {
            "governing_execution_id": self.declaration.step_run_id,
            "governing_snapshot_id": self.declaration.workflow_definition_digest,
            "executor_id": self.declaration.executor_id,
        }


class DeclaredWorkflowCall(ToolCall):
    """Prepared controller call; the binding is never serialized as tool data."""

    workflow_binding: WorkflowEvaluationBinding = Field(exclude=True, frozen=True)


def evaluation_binding(tool_call: ToolCall) -> WorkflowEvaluationBinding | None:
    return tool_call.workflow_binding if isinstance(tool_call, DeclaredWorkflowCall) else None


class WorkflowStepDeclarationError(RuntimeError):
    """Safe, content-free failure that must stop dispatch."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"Tool not dispatched: {code}")


@dataclass(frozen=True)
class ScopeOrigin:
    """Current authority of a pinned task, rechecked against persisted rows."""

    task: TaskModel
    reason: str | None
    authorizing_agent_id: str | None = None


async def refresh_scope_origin(
    task: TaskModel, session_factory: Any, *, schedule_precheck: bool = False
) -> ScopeOrigin:
    """Recheck revocation after pinning, including a scheduler's detached row.

    The returned task carries the effective origin: ``agent_composed`` once
    any persisted source no longer grants, ``owner_delegated`` when an agent
    acting for the owner configured the task or its schedule. The authorizing
    agent is local audit evidence, never part of the Intaris declaration.
    A schedule precheck's task has no row yet, so its schedule and the
    schedule's current workflow are the only persisted sources.
    """
    if task.creation_origin not in GRANTING_ORIGINS:
        return ScopeOrigin(task, None)
    from cognis.store.queries import get_schedule, get_task, get_workflow

    reason = None
    origins: set[str | None] = set()
    authorizing_agent_id = None
    async with session_factory() as db:
        if not schedule_precheck:
            row = await get_task(db, task.task_id)
            origins.add(row.creation_origin if row is not None else None)
            if row is not None and row.creation_origin == OWNER_DELEGATED:
                authorizing_agent_id = row.configured_by_agent_id
        if task.source_type == "scheduler":
            schedule = await get_schedule(db, task.source_ref) if task.source_ref else None
            if schedule is None:
                reason = "schedule_missing"
            else:
                origins.add(schedule.creation_origin)
                if schedule.creation_origin == OWNER_DELEGATED:
                    authorizing_agent_id = schedule.configured_by_agent_id
                current = (
                    await get_workflow(db, schedule.workflow_id) if schedule.workflow_id else None
                )
                pinned = (
                    task.workflow_state.effective_workflow_definition
                    if task.workflow_state
                    else None
                )
                if (
                    schedule.creation_origin not in GRANTING_ORIGINS
                    or schedule.workflow_id != task.workflow_id
                    or current is None
                    or pinned is None
                    or canonical_digest(
                        Workflow.model_validate(current.definition).model_dump(
                            mode="json", exclude_none=True
                        )
                    )
                    != canonical_digest(pinned)
                ):
                    reason = "schedule_digest_mismatch"
    if reason is not None or not origins <= GRANTING_ORIGINS:
        origin = AGENT_COMPOSED
        authorizing_agent_id = None
    else:
        origin = OWNER_DELEGATED if OWNER_DELEGATED in origins else OWNER_CONFIGURED
    return ScopeOrigin(
        task.model_copy(update={"creation_origin": origin}), reason, authorizing_agent_id
    )


@dataclass(frozen=True)
class WorkflowStepScope:
    """Per-dispatch immutable binding, passed explicitly through the controller."""

    session_id: str
    task_id: str
    workflow_id: str
    step_name: str
    step_run_id: str
    logical_call_id: str
    workflow_definition_digest: str
    step_definition_digest: str
    rendered_args_digest: str
    routed_args_digest: str
    tool: str
    authorized_by: Literal["owner_configured", "agent_composed"]
    # The person (``user:<email>``) or guest a document action runs for; data_sql
    # reports it as current_actor() for the action's own steps.
    initiated_by: str | None = None

    @classmethod
    def build(
        cls,
        *,
        task: TaskModel,
        workflow: Workflow,
        state: WorkflowState,
        step: StepDefinition,
        session_id: str,
        step_run_id: str,
        logical_call_id: str,
        rendered_args: dict[str, Any],
    ) -> WorkflowStepScope:
        """Bind only a stored, pinned step, not task prose or remote outputs."""
        definition = state.effective_workflow_definition
        if definition is None:
            raise WorkflowStepDeclarationError("workflow_step.definition_unverified")
        if step.type == "tool_call" and step.tool_call is not None:
            tool = step.tool_call.tool
            step_contract = {"tool": step.tool_call.tool, "args": step.tool_call.args}
        elif step.type == "program" and step.program is not None:
            tool = PYTHON_EXECUTE_TOOL_NAME
            step_contract = {
                "type": "program",
                "program": step.program.model_dump(mode="json", exclude_none=True),
            }
        else:
            raise WorkflowStepDeclarationError("workflow_step.definition_unverified")
        pinned = Workflow.model_validate(definition)
        candidates = [item for item in pinned.steps if item.name == step.name]
        if (
            pinned.workflow_id != workflow.workflow_id
            or len(candidates) != 1
            or candidates[0].type != step.type
            or (
                candidates[0].tool_call != step.tool_call
                if step.type == "tool_call"
                else candidates[0].program != step.program
            )
        ):
            raise WorkflowStepDeclarationError("workflow_step.definition_unverified")
        return cls(
            session_id=session_id,
            task_id=task.task_id,
            workflow_id=pinned.workflow_id,
            step_name=step.name,
            step_run_id=step_run_id,
            logical_call_id=logical_call_id,
            workflow_definition_digest=canonical_digest(definition),
            step_definition_digest=canonical_digest(step_contract),
            rendered_args_digest=canonical_digest(rendered_args),
            routed_args_digest=canonical_digest(
                {key: value for key, value in rendered_args.items() if key != "target_executor"}
            ),
            tool=tool,
            authorized_by=(
                "owner_configured"
                if task.creation_origin == OWNER_DELEGATED
                or (task.creation_origin == OWNER_CONFIGURED and not task.created_by_agent_id)
                else "agent_composed"
            ),
            initiated_by=(
                state.action_context.triggered_by
                if state.action_context is not None and task.source_type == "deliverable_action"
                else None
            ),
        )

    def declaration(
        self,
        *,
        session_id: str,
        call_id: str,
        tool: str,
        args: dict[str, Any],
        executor_id: str,
        admission_attempt: int = 0,
    ) -> WorkflowStepDeclaration:
        """Capture the exact evaluation object after routing transformations."""
        if (session_id, call_id, tool) != (self.session_id, self.logical_call_id, self.tool):
            raise WorkflowStepDeclarationError("workflow_step.declaration_mismatch")
        evaluated_digest = canonical_digest(args)
        return WorkflowStepDeclaration(
            session_id=self.session_id,
            task_id=self.task_id,
            workflow_id=self.workflow_id,
            step_name=self.step_name,
            step_run_id=self.step_run_id,
            logical_call_id=admission_call_id(self.logical_call_id, admission_attempt),
            workflow_definition_digest=self.workflow_definition_digest,
            step_definition_digest=self.step_definition_digest,
            rendered_args_digest=self.rendered_args_digest,
            tool=tool,
            evaluated_args_digest=evaluated_digest,
            executor_id=executor_id,
            authorized_by=self.authorized_by,
            projection="exact" if evaluated_digest == self.routed_args_digest else "unsupported",
        )
