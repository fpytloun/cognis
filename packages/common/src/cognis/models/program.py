"""Versioned contracts for executor-supervised Python program execution."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from cognis import json_codec

PROGRAM_PROTOCOL_VERSION: Literal["cognis.program.v1"] = "cognis.program.v1"
PROGRAM_APPROVAL_RESULT_GRACE_SECONDS = 5
PROGRAM_TOOL_SEARCH_MAX_RESULTS = 50
# Advertised in ``executor.ready`` by executors whose program runtime has the
# nested-result input budget below. Older executors keep receiving the
# model-facing previews of nested results.
PROGRAM_FULL_RESULTS_PROTOCOL = "program-full-results-v1"
# Advertised by executors that run a program in a PEP 723 dependency environment,
# serve helper modules from memory and inject per-call secret environment
# variables (skill program tools).
PROGRAM_ENVIRONMENTS_PROTOCOL = "program-environments-v1"
# Preparing a dependency environment has its own deadline, outside the
# program's wall time.
PROGRAM_ENVIRONMENT_PREPARE_SECONDS = 300
# Nested tool results one program run may take in, counted with
# ``encode_program_value``. They stay in the kernel and never reach the model.
PROGRAM_INPUT_BUDGET_BYTES = 32 * 1024 * 1024


def encode_program_value(value: dict[str, Any]) -> bytes:
    """Encode a dumped ``ProgramToolValue`` as the kernel receives it.

    Its length is the one measure of the input budget on every path.
    """
    return json_codec.encode(value)


class ProgramModel(BaseModel):
    """Base class for strict, forward-compatible program protocol payloads."""

    model_config = ConfigDict(extra="forbid")


class ProgramLimits(ProgramModel):
    """Caller-adjustable limits; the controller clamps each value downward."""

    wall_seconds: StrictInt | None = Field(default=None, ge=1)
    max_calls: StrictInt | None = Field(default=None, ge=1)
    concurrency: StrictInt | None = Field(default=None, ge=1)
    output_bytes: StrictInt | None = Field(default=None, ge=1)


class ProgramToolDescriptor(ProgramModel):
    """An effective-plan descriptor available to a single program invocation."""

    tool_id: StrictStr = Field(min_length=1, max_length=256)
    name: StrictStr = Field(min_length=1, max_length=256)
    alias: StrictStr = Field(min_length=1, max_length=128)
    schema_hash: StrictStr = Field(min_length=1, max_length=256)
    description: StrictStr = Field(max_length=8192)
    input_schema: dict[str, Any]
    read_only: bool = True
    output_schema: dict[str, Any] | None = None


class ProgramToolEntry(ProgramModel):
    """Compact allowlist entry of an effective program plan.

    Full descriptors (description and schemas) are resolved on demand from the
    current registry, so a plan stays small for inventories of any size.
    """

    tool_id: StrictStr = Field(min_length=1, max_length=256)
    name: StrictStr = Field(min_length=1, max_length=256)
    alias: StrictStr = Field(min_length=1, max_length=128)
    schema_hash: StrictStr = Field(min_length=1, max_length=256)
    read_only: bool = True


class ProgramToolPlan(ProgramModel):
    """Controller-side frozen allowlist for one program invocation.

    The plan never leaves the controller; the executor receives only its hash
    and resolves descriptors through governed lookups.
    """

    plan_hash: StrictStr = Field(min_length=1, max_length=256)
    tools: list[ProgramToolEntry] = Field(default_factory=list)
    read_only_required: bool = True
    exclude_model_invoking: bool = False
    allowed_tool_ids: list[StrictStr] | None = None


class ProgramRuntimeBinding(ProgramModel):
    """Controller-owned identity, generation, digest, and effective plan."""

    protocol_version: Literal["cognis.program.v1"] = PROGRAM_PROTOCOL_VERSION
    program_id: StrictStr = Field(min_length=1, max_length=256)
    execution_id: StrictStr = Field(min_length=1, max_length=256)
    scope_id: StrictStr = Field(min_length=1, max_length=1024)
    expected_generation: StrictInt | None = Field(default=None, ge=1)
    description: StrictStr = Field(max_length=8192)
    mode: Literal["interactive", "workflow"] = "interactive"
    executor_policy: dict[str, Any] = Field(default_factory=dict)
    program_digest: StrictStr | None = Field(default=None, max_length=256)
    code_digest: StrictStr | None = Field(default=None, max_length=256)
    tool_manifest_digest: StrictStr = Field(min_length=1, max_length=256)
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    executor_id: StrictStr = Field(min_length=1, max_length=256)
    executor_instance_id: StrictStr = Field(min_length=1, max_length=256)


class ProgramCaller(ProgramModel):
    """Controller-assigned caller linkage; never supplied in Python arguments."""

    type: Literal["program"] = "program"
    program_id: StrictStr = Field(min_length=1, max_length=256)
    parent_call_id: StrictStr = Field(min_length=1, max_length=256)


class ProgramEventMetadata(ProgramModel):
    """Top-level runtime-event linkage for a governed child tool call/result."""

    parent_call_id: StrictStr = Field(min_length=1, max_length=256)
    program_id: StrictStr = Field(min_length=1, max_length=256)
    kernel_generation: StrictInt = Field(ge=1)


class ProgramEnvironment(ProgramModel):
    """A dependency environment a program runs in, keyed by its requirements."""

    key: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    requirements: list[StrictStr] = Field(min_length=1, max_length=256)
    requires_python: StrictStr | None = Field(default=None, max_length=256)


class ProgramModule(ProgramModel):
    """A helper module served to the kernel's importer from memory."""

    name: StrictStr = Field(min_length=1, max_length=256)
    filename: StrictStr = Field(min_length=1, max_length=1024)
    source: StrictStr


class ProgramExecutionRequest(ProgramModel):
    """Outer request sent by the controller to an executor."""

    protocol_version: Literal["cognis.program.v1"] = PROGRAM_PROTOCOL_VERSION
    program_id: StrictStr = Field(min_length=1, max_length=256)
    execution_id: StrictStr = Field(min_length=1, max_length=256)
    scope_id: StrictStr = Field(min_length=1, max_length=1024)
    expected_generation: StrictInt | None = Field(default=None, ge=1)
    description: StrictStr = Field(min_length=1, max_length=8192)
    code: StrictStr
    inputs: dict[str, Any] = Field(default_factory=dict)
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    executor_policy: dict[str, Any] = Field(default_factory=dict)
    program_digest: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    code_digest: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    tool_manifest_digest: StrictStr | None = Field(default=None, min_length=1, max_length=256)
    limits: ProgramLimits = Field(default_factory=ProgramLimits)
    mode: Literal["interactive", "workflow"] = "interactive"
    # Skill program tools only (``PROGRAM_ENVIRONMENTS_PROTOCOL``).
    environment: ProgramEnvironment | None = None
    requires_python: StrictStr | None = Field(default=None, max_length=256)
    modules: list[ProgramModule] = Field(default_factory=list, max_length=256)
    # Set only in the fresh kernel's process environment; never serialized.
    secret_env: dict[StrictStr, StrictStr] = Field(default_factory=dict, exclude=True, repr=False)

    @field_validator("description")
    @classmethod
    def _non_empty_description(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("description must not be empty")
        return value.strip()


class ProgramToolCall(ProgramModel):
    """Reverse RPC request from an active executor kernel."""

    protocol_version: Literal["cognis.program.v1"] = PROGRAM_PROTOCOL_VERSION
    program_id: StrictStr = Field(min_length=1, max_length=256)
    execution_id: StrictStr = Field(min_length=1, max_length=256)
    kernel_generation: StrictInt = Field(ge=1)
    sequence: StrictInt = Field(ge=1)
    tool_id: StrictStr = Field(min_length=1, max_length=256)
    schema_hash: StrictStr = Field(min_length=1, max_length=256)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ProgramToolLookup(ProgramModel):
    """Reverse RPC request resolving plan descriptors for an active kernel."""

    protocol_version: Literal["cognis.program.v1"] = PROGRAM_PROTOCOL_VERSION
    program_id: StrictStr = Field(min_length=1, max_length=256)
    execution_id: StrictStr = Field(min_length=1, max_length=256)
    kernel_generation: StrictInt = Field(ge=1)
    sequence: StrictInt = Field(ge=1)
    operation: Literal["search", "describe"]
    query: StrictStr = Field(max_length=1024)
    limit: StrictInt = Field(default=10, ge=1, le=PROGRAM_TOOL_SEARCH_MAX_RESULTS)


class ProgramToolValue(ProgramModel):
    """Bounded ordinary tool result returned to an awaited Python call."""

    data: Any = None
    text: StrictStr = ""
    format: Literal["structured", "text"] = "text"
    call_id: StrictStr | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    truncated: bool = False
    recovery_reference: StrictStr | None = None
    is_error: bool = False
    outcome_certainty: Literal["known", "unknown"] = "known"
    # Provenance of ``data``/``text``; sent only to executors that request it
    # with ``value_trust`` because older executors reject unknown fields.
    trust: Literal["trusted", "untrusted"] | None = None


class ProgramError(ProgramModel):
    """Sanitized execution failure metadata."""

    code: StrictStr = Field(min_length=1, max_length=128)
    bounded_message: StrictStr = Field(max_length=1024)
    retryable: bool = False
    outcome_certainty: Literal["known", "unknown"] = "known"


class ProgramResult(ProgramModel):
    """Outer program status/result returned to normal tool result handling."""

    protocol_version: Literal["cognis.program.v1"] = PROGRAM_PROTOCOL_VERSION
    program_id: StrictStr = Field(min_length=1, max_length=256)
    program_digest: StrictStr | None = Field(default=None, max_length=256)
    code_digest: StrictStr | None = Field(default=None, max_length=256)
    tool_manifest_digest: StrictStr | None = Field(default=None, max_length=256)
    kernel_generation: StrictInt = Field(ge=1)
    kernel_reused: bool = False
    state_lost_reason: StrictStr | None = Field(default=None, max_length=256)
    status: Literal[
        "running",
        "awaiting_approval",
        "completed",
        "failed",
        "denied",
        "cancelled",
        "timed_out",
        "budget_exceeded",
        "interrupted",
        "uncertain",
    ]
    result: Any = None
    error: ProgramError | None = None
    stdout_preview: StrictStr = Field(default="", max_length=32768)
    output_recovery_reference: StrictStr | None = None
    nested_admitted: StrictInt = Field(default=0, ge=0)
    nested_completed: StrictInt = Field(default=0, ge=0)
    nested_failed: StrictInt = Field(default=0, ge=0)
    wall_ms: StrictInt = Field(default=0, ge=0)
    output_bytes: StrictInt = Field(default=0, ge=0)
    cost_complete: bool = False
    child_call_references: list[StrictStr] = Field(default_factory=list, max_length=128)
    child_call_overflow: bool = False
