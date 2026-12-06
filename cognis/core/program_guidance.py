"""Canonical controller-side programmatic-tool-calling guidance.

The wording below adapts patterns from Prime Intellect's ``prime-agent`` P1
``core.md``, ``ipython.rs``, and ``usage.md`` (MIT, revision
``8aac8692456c00c01d4e53e60e6d3347a3506559``); ``nano-rlm`` N1–N3
``prompt.py``, ``tools/ipython.py``, and ``compaction.py`` (MIT, revision
``84110bcb73e3c1acaf69047fda50aa4dff15eea1``); and ``smolagents`` S1
``code_agent.yaml`` (Apache-2.0, revision
``12c1bc820eca50ace6f80a21d90426d41d74f845``), plus the OpenAI PTC guide at
``https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling``
(retrieved 2026-10-22). These are adaptations, not quotations. The portable
runtime guide is owned by ``cognis.program_guidance`` in ``cognis-common``.
"""

from __future__ import annotations

from cognis.program_guidance import render_runtime_guide as render_runtime_guide

PYTHON_EXECUTE_TOOL_NAME = "python_execute"

PYTHON_EXECUTE_DESCRIPTION = """\
Execute a Python cell in this conversation's executor kernel, with top-level await.
Provide a required description explaining what you will do and why, as for bash.
Variables and helpers persist while the kernel lives; restart or reclamation loses
them, so read state-loss notices before continuing. Use the generated Cognis API
described in the runtime guide. Every invocation remains subject to normal tool
policy and approval.
Finish emitted results with `await cognis.emit(json_value)`.
Python/IPython is not a sandbox and does not replace dedicated tools."""

PROGRAM_ROUTING_GUIDANCE = """\
## Programmatic tool execution

- Use `python_execute` with nested tool calls for bulk reads: loops over many
  items, joins across tools, and large outputs you only need to filter or
  aggregate. Nested results arrive complete and stay in the kernel, up to
  32 MiB per run; only the emitted value and printed output, at most 1 MiB,
  enter your context. Call tools directly for
  one or two small lookups, adaptive judgment, writes, approval-sensitive actions,
  anything that may need a user answer mid-run, and final citation or artifact
  validation.
- Describe what this execution will do and why. Define eligible tools, required
  result fields/evidence, a stopping condition, and a finite retry allowance.
  Parallelize only independent safe reads. Return a small structured result;
  do not redo completed calls. Missing required data must be explicit, not guessed.
- Probe first: make one nested call and emit its keys or a small excerpt before
  writing the loop; do not guess nested field layouts. A nested call returns a
  `ToolValue` with parsed JSON in `.data` (`None` for non-JSON or truncated
  output; then read `.text`) plus `.is_error` and `.truncated`.
- A failed nested call (tool error, denial, timeout) raises `ToolExecutionError`.
  Catch it per call and emit completed results together with the errors, so one
  failure does not lose finished work. An exception in your own code keeps the
  kernel and its variables.
- After the first call, pass `expected_generation` set to the previous result's
  `kernel_generation` (or the value from `python_kernel_status`). Without a live
  kernel the call runs in a fresh one and `state_lost_reason` says why earlier
  variables are gone: rebuild them. `stale_generation` means a live kernel holds
  other state: check `python_kernel_status` before running against it.
- Do not start nested agents.
- Finish with `await cognis.emit(json_value)`; printing is diagnostic, not completion.
- Keep credentials out of `inputs`; Python code can inspect every value it receives.
- Inspect errors before retrying. An approval request suspends its call; await
  the ordinary resolution rather than replacing it with another call. Respect a
  denial without rerouting to bypass it. Cancellation and uncertain effects are
  not approval waits: report their call references and reconcile uncertainty
  before retrying. Keep normal dedicated inspection, editing, and project-test
  tools for coding work."""

WORKFLOW_PROGRAM_GUIDANCE = """\
## Program workflow steps

- Use a `program` step for a bounded stage with predictable flow; use `run` for
  judgment. Provide its required description of what runs and why. Declare
  canonical tool IDs, typed inputs, a required output schema, a stopping
  condition, and optional downward-only limits. Pass data through
  `program.inputs`; never interpolate data or tool output into source.
- A failed nested call raises `ToolExecutionError`; a caught one lets the
  program continue, so emit which checks failed. Uncaught, it fails the step.
- Allowlisted tools must be read-only unless the step sets
  `allow_side_effects: true`. Set it only when the step is meant to write;
  every nested call is still evaluated on its own.
- Do not include model-invoking memory/knowledge tools or nested agents in a
  workflow program's tool allowlist, or call inference APIs from workflow code.
- Never pass credentials or other secrets as program inputs.
- Chain structured outputs using documented fields. Exactly one validated
  `await cognis.emit(json_value)` becomes `steps.<name>.outputs`; missing
  required data follows the existing `on_error` behavior. A nested approval suspends the same live
  execution and is not success or failure. Each new attempt starts fresh.
- A program runs only in a task or schedule the owner configured or the
  owner's own primary agent created from the owner's chat; delegated children,
  shared agents and managed conversations cannot authorize one. An
  interrupted program is never replayed: reconcile its effects before running
  it again. Do not use self-editing code."""

PROGRAM_COMPACTION_GUIDANCE = """\
For Python execution, record the last observed kernel generation, useful
variable names, completed call/output references, and uncertain operations.
Compaction preserves a live kernel, not its durability. Do not describe lost
variables as present; check recovery notices. Never repeat work solely because
its full transcript was compacted."""


def turn_guidance(visible_tool_names: set[str] | frozenset[str] | None) -> str | None:
    """Return operational PTC routing only when the effective tool is exposed."""

    if visible_tool_names is None or PYTHON_EXECUTE_TOOL_NAME not in visible_tool_names:
        return None
    fragments = [PROGRAM_ROUTING_GUIDANCE]
    compaction = compaction_guidance(visible_tool_names)
    if compaction:
        fragments.append(compaction)
    return "\n\n".join(fragments)


def workflow_skill_guidance(
    visible_tool_names: set[str] | frozenset[str] | None,
) -> str | None:
    """Return program authoring rules only when PTC and workflow tooling coexist."""

    if visible_tool_names is None:
        return None
    if PYTHON_EXECUTE_TOOL_NAME not in visible_tool_names:
        return None
    if not ({"create_workflow", "update_workflow"} & set(visible_tool_names)):
        return None
    return WORKFLOW_PROGRAM_GUIDANCE


def compaction_guidance(
    visible_tool_names: set[str] | frozenset[str] | None,
) -> str | None:
    """Return the PTC continuation note only for a PTC-enabled runtime."""

    if visible_tool_names is None or PYTHON_EXECUTE_TOOL_NAME not in visible_tool_names:
        return None
    return PROGRAM_COMPACTION_GUIDANCE
