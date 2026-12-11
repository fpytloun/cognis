# Cognis: Deterministic Workflow Steps

## Purpose

Deterministic workflow steps let the workflow engine perform mechanical work
without calling an LLM provider. They run inside the same task, session,
executor, tool, audit, and delivery envelope as normal workflow steps, but the
controller computes their result directly.

The goal is to make common workflow shapes cheaper, faster, and more reliable:

```text
fetch data deterministically
  → branch/skip deterministically
  → call an agent only when judgment is needed
  → complete silently or notify deterministically
```

This spec extends [`14-workflow-engine.md`](14-workflow-engine.md) and
[`27-workflow-composer.md`](27-workflow-composer.md). The Task Cockpit,
workflow phases, effective-definition snapshots, and UI cutover are specified in
[`37-workflow-task-cockpit.md`](37-workflow-task-cockpit.md).

## Non-Goals

- No general-purpose script fields, shell snippets, or unbounded workflow
  expression language. The bounded `program` type below is the sole explicit
  Python exception.
- No direct channel posting from deterministic notification or completion steps.
  Delivery still goes through task/conversation delivery.
- No secret material rendered into templates. Credentials remain tool/runtime
  concerns and are never exposed in workflow rendering context.
- No semantic judgment in deterministic steps. Ambiguous triage, synthesis,
  writing, and decision-making remain `run` steps.
- No compatibility break for existing `run` and `gate` workflows.

## Core Invariants

1. **Controller-owned advancement.** Deterministic steps are completed by the
   `WorkflowEngine`, not by an agent. They do not call `step_complete`, but the
   controller translates their deterministic result into the same `StepRun`,
   `StepOutput`, and `WorkflowState.step_outputs` contracts before advancing.

2. **Same execution envelope, no model turn.** Deterministic steps reuse task,
   workflow, agent, executor, tool registry, tool policy, guardrails/audit, and
   delivery context. They skip model routing, projection, memory prompt
   injection, and semantic step evaluation unless explicitly introduced later.

3. **Durable observability.** Every deterministic step creates or updates a
   `StepRun`. The runtime info records the rendered expression/arguments
   summary, selected branch, skip reason, output references, and errors with
   size limits and redaction.

4. **Step output compatibility.** Every deterministic step emits a
   `StepOutput`-like record into `WorkflowState.step_outputs` unless explicitly
   marked internal-only. The minimum output is:

   ```json
   {
     "summary": "...",
     "content": "",
     "outputs": {},
     "metadata": {
       "deterministic_step": true,
       "step_type": "tool_call|program|condition|complete"
     },
     "claims": []
   }
   ```

5. **Existing `run` and `gate` semantics remain unchanged.** Existing workflow
   definitions serialize and execute unchanged. Existing gate conditions keep
   their current evaluator initially; Jinja-based deterministic expressions are
   introduced for new fields.

6. **No silent re-execution of side effects.** Restart recovery must detect
   partially executed deterministic steps and must not silently re-run
   side-effecting tool calls after the controller restarts.

## Step Types

### Existing types

- `run` — full agent step with `step_complete` and optional semantic
  evaluation.
- `gate` — human/caller pause step.

### New deterministic v1 types

- `tool_call` — render arguments and execute exactly one Cognis tool through the
  existing `execute_controller_tool` path.
- `program` — execute literal Python, configured by the owner or the owner's
  own primary agent, through the PTC runtime, with separately rendered JSON
  inputs, typed output, and an explicit tool-ID allowlist that is read-only
  unless the step opts into side effects.
- `condition` — evaluate a deterministic expression and route to a named step or
  continue.
- `complete` — finish the workflow/task without an LLM, including silent no-op
  completion.

### Deferred types

- `notify` — deterministic task/conversation notification through existing
  delivery machinery. Deferred until `complete` is proven.
- `transform` — compute structured outputs from expressions. Deferred until
  real workflows need it.

Deferring `notify` and `transform` is an intentional v1 boundary. A v1 workflow
that needs user-facing interpretation, synthesis, or notification should route
to a `run` step. A workflow that has no useful user-facing result should end via
`complete`, usually with `delivery_mode_override="silent"`.

## Common Step Fields

All step types may eventually support these controller-owned fields:

```python
class StepDefinition:
    name: str
    type: Literal["run", "gate", "tool_call", "program", "condition", "complete"]

    # Optional deterministic precondition.
    when: str | None = None

    # Output recorded when `when` evaluates false.
    on_skip: DeterministicOutputConfig | None = None

    # Deterministic error behavior. Default is fail.
    on_error: Literal["fail", "continue", "skip", "gate"] | None = None

    # Optional explicit next step for deterministic jumps.
    next: str | None = None
```

`when` is evaluated by the workflow rendering engine before the step executes.
If it returns false:

1. create/update the `StepRun`;
2. record status `skipped`;
3. persist `on_skip` output if supplied, otherwise a default skipped output;
4. advance to the next step.

`on_error="continue"` still records a failed deterministic `StepRun` and a
`StepOutput` with `error` populated before advancing. It must never erase or
hide the failed execution.

## Deterministic Output Config

```python
class DeterministicOutputConfig:
    summary: str
    content: str | None = None
    outputs: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
```

All fields are rendered through the workflow rendering engine. `summary` and
`content` use text rendering; `outputs` and `metadata` use native typed
rendering.

## `tool_call` Step

```python
class ToolCallStepConfig:
    tool: str
    args: dict[str, Any] = {}
    summary: str | None = None
    outputs: dict[str, Any] = {}
    fail_on_error: bool = True
    timeout_seconds: int | None = None
    allow_side_effects: bool = False
    redact_args: list[str] = []
```

Semantics:

1. Build the same runtime/executor context used by `run` steps.
2. Render `args` using native typed rendering.
3. Validate the rendered arguments are JSON-serializable and satisfy the target
   tool schema before dispatch.
4. Execute exactly one tool through the existing `execute_controller_tool`
   path.
5. Convert `ToolResult` into a `StepOutput`.
6. Persist output references rather than copying huge raw outputs into future
   prompts.

`timeout_seconds` bounds how long the step's own dispatch waits for the live
result. In a task, when it expires after the transport confirmed it wrote the
call to the executor, the step does not fail: the task waits, and task recovery
settles the step from that executor's receipt, so the call's actual result, even
a late one, is the step's outcome. A call still running keeps the task waiting
within the step's infrastructure window. A call whose write was not confirmed
fails as timed out, as do calls outside a task (schedule prechecks). A replay that task
recovery dispatches itself (every replay except the first re-dispatch of a call
proven unsent, which goes through the step's own dispatch) is not bounded by
`timeout_seconds`.

`tool_call` and `program` must not fake an agent turn. They use the normal
controller-tool entry point so deterministic steps preserve:

- `target_executor` stripping and validation;
- executor-pool lookup and active-executor refresh;
- runtime metadata;
- tool registry and tool policy;
- guardrails/audit integration;
- metrics and structured logs;
- output chunk/artifact persistence where applicable.

### Side-effect policy

Autonomous and scheduled workflows must default to safe behavior:

- tools with `read_only=true` may run without extra approval;
- tools with `read_only=false`, missing metadata, or ambiguous metadata are
  blocked unless `allow_side_effects=true`;
- `allow_side_effects=true` must be explicit in the workflow definition and
  should be rejected by validation unless the workflow author, schedule, or
  previous gate makes the risk intentional;
- destructive tools should require a gate or a future stronger approval model.

The first implementation should prefer default-deny over best-effort warnings.

## `program` Step

```python
class ProgramStepConfig:
    language: Literal["python"] = "python"
    description: str  # required: what runs and why
    code: str         # literal source; never template-rendered
    inputs: dict[str, Any] = {}
    input_schema: dict[str, Any]  # JSON Schema object
    output_schema: dict[str, Any] # JSON Schema object
    tools: list[str]              # canonical stable tool IDs; [] is valid
    limits: ProgramLimits | None = None
    allow_side_effects: bool = False  # omitted from stored JSON when false


class ProgramLimits:
    wall_seconds: int | None = None
    max_calls: int | None = None
    concurrency: int | None = None
    output_bytes: int | None = None
```

`input_schema` and `output_schema` must be valid JSON Schema (2020-12) with
top-level `type: object`. `limits` only tightens runtime-configured ceilings;
omitted values do not create a new quota or expand the runtime policy. The
`tools` list is explicit, canonical, unique, and checked against the active
registry, using the same Cognis tool classification the runtime plan applies
(an MCP `readOnlyHint` alone never makes a tool read-only). By default only
read-only tools are accepted. `allow_side_effects: true` accepts write-capable
tools from the allowlist too, mirroring `tool_call.allow_side_effects`; the
flag is omitted from stored JSON when false, so existing workflow and step
digests keep their bytes. Model-backed `memory` and `knowledgebase` categories,
model-invoking tools, recursive kernels and turn-control tools are rejected
either way, so the program path does not recursively invoke model inference.
When the plan contains a write-capable tool, nested calls run one at a time.

Program source is versioned workflow configuration. It is not Jinja-rendered
and must not contain interpolated workflow values, tool output, or secrets.
Workflow data is rendered into `inputs` and validated before dispatch. Do not
pass credentials or other secrets in `inputs`; Python can inspect every value
it receives. The runtime reads `program.tools` from the pinned `StepContext`;
it does not accept a broader tool catalog from program source. The single
emitted object is at `python_execute` result JSON's `result` field. Cognis validates that
object against `output_schema` and maps it directly to
`steps.<name>.outputs`; call references, generation, metrics, and diagnostics
remain metadata.

Execution uses the normal `execute_controller_tool` path and a new
`execution_scope_id` equal to the fresh `StepRun` ID. Nested calls retain
ordinary authorization, approval suspension, and continuation behavior.
Approval waits do not consume the program's execution-time limit. A pending
approval is not a successful result. Program execution is not retried after an
ambiguous interruption or restart; recovery must reconcile evidence first.
Existing `on_error` policy applies to execution, input/output validation, and
runtime failures.

A program runs only from a pinned workflow whose task (and, for a scheduled
task, schedule) carries a granting origin: `owner_configured` (the owner in the
UI or API) or `owner_delegated` (the owner's own primary agent, in a turn the
owner's authenticated input started in the owner's root chat, through
`create_task`, `manage_schedules`, `compose_and_run_workflow`, `update_task`
or `update_workflow`). `agent_creation_origin` in
`cognis/core/workflow_step_scope.py` owns that decision; shared agents used by
another user, other users' agents, unverified senders on an open channel,
system-initiated turns, delegated children, task steps, task-control chats and
managed agent or channel conversations produce `agent_composed`, and the
workflow engine rejects their program steps before dispatch. Replacing a
task's workflow or editing a referenced workflow re-derives the origin of the
affected tasks and schedules from the editing agent the same way. Both granting
origins declare `authorized_by: owner_configured` to Intaris (the frozen v1
wire contract); the step run's `runtime_info` records `scope_authority` and
`scope_authorizing_agent_id` (`configured_by_agent_id` of the schedule or task,
else `tasks.created_by_agent_id`) as local audit. `refresh_scope_origin` still
rechecks the persisted task and schedule rows and the schedule's current
workflow digest after pinning. Configured authority does not bypass normal
evaluation and approval of nested tool calls: only the program's own
`python_execute` call is declared to Intaris as the step, and every nested
call is evaluated on its own in the step session.

A schedule's `retry_failed_tasks` does not schedule an early retry of a failed
attempt in which a write-capable deterministic step (`tool_call` or `program`
with `allow_side_effects`) may have dispatched and did not complete
(`approved` without `tool_error`): an error, a timeout, an ambiguous or crashed
dispatch, or a program that stopped part way, whatever `on_error` or
`fail_on_error` did, may have applied effects that must be reconciled first. The schedule still fires at its next
regular time. Completed writes have a known outcome; a retry reruns the whole
task as it does for `run` steps. The authorizing agent lives only in
`configured_by_agent_id`, set by the agent's own `create_task`,
`compose_and_run_workflow`, `manage_schedules`, `update_task` or
`update_workflow` call; an owner edit of a referenced workflow clears it on
dependent tasks and schedules, and a rerun keeps the cleared value. `update_task` writes a workflow change only while the task still
runs the workflow its authority decision read.

This is arbitrary Python in the executor, not a sandbox. The tool allowlist
does not prevent code from using Python's ordinary filesystem, network, or
process capabilities available in that executor, including direct network
calls outside the Cognis tool API. PTC is intended for bounded, predictable
work; use `run` steps for adaptive decisions.

The runtime tool description, runtime-guide renderer, workflow guidance, and
upstream-source attribution have one owner in
`cognis/core/program_guidance.py`. Operational guidance is inserted only when
the effective runtime exposes `python_execute`; workflow authoring guidance
also requires workflow-management tools. Composer calls default to rejecting
program steps unless the caller explicitly confirms that capability.

## `condition` Step

```python
class ConditionStepConfig:
    if_: str
    then: str | None = None
    else_: str | None = None
    output: DeterministicOutputConfig | None = None
    revision_source: str | None = None
    max_loop_iterations: int | None = None
    on_exhausted: Literal["continue", "fail", "gate"] = "gate"
```

Semantics:

1. Evaluate `if_` in expression mode.
2. If true, jump to `then` when supplied; otherwise advance to the next step.
3. If false, jump to `else_` when supplied; otherwise advance to the next step.
4. Record the expression result and selected branch in `StepRun.runtime_info` and
   `StepOutput.metadata`.

Workflow validation must reject unknown step names. A condition can set a
per-route loop budget for backward branches. The engine gates, fails, or
continues according to `on_exhausted`. The global deterministic jump cap remains
the final safety boundary. If `revision_source` is set, the engine preserves that
step output as routed revision context before it clears the backward range.

A forward branch records each bypassed step in
`WorkflowState.routing_skips` with a bounded branch reason. This is separate
from the existing exhausted-step `skipped_steps` field, which retains its
failure semantics. Routing-skipped steps are normal control flow and project as
skipped in the Task Cockpit. Backward routing must clear or supersede a routing
skip if that step becomes reachable later in the same task attempt.

## `complete` Step

```python
class CompleteStepConfig:
    status: Literal["completed", "failed"] = "completed"
    summary: str
    content: str | None = None
    outputs: dict[str, Any] = {}
    notification: StepCompletionNotification | None = None
    delivery_mode_override: Literal[
        "same_conversation",
        "preferred_channel",
        "latest_active_for_agent",
        "specific_conversation",
        "silent",
    ] | None = None
```

`complete` ends the workflow without an LLM step.

Important status rule:

- `status="completed"` is the normal success/no-op path.
- `status="failed"` marks a deterministic business failure with a rendered
  summary and result data.
- `cancelled` is intentionally not part of v1. User/system cancellation remains
  an operational action, not a workflow-authored deterministic outcome.

`delivery_mode_override="silent"` enables workflows such as alert polling to
finish without injecting a conversation event when no actionable work exists.
All non-silent delivery still uses the existing task delivery path.

Until deterministic `notify` exists, v1 workflows should not attempt rich
deterministic user-facing messages. They should either:

- route to a `run` step for judgment, synthesis, and response composition; or
- terminate with `complete`, often silently, when no user-facing response is
  needed.

## Workflow Rendering

Deterministic workflow fields use Jinja2 as a constrained workflow rendering
DSL. Cognis should not invent a custom language, but the Jinja surface must be
small and controller-owned.

### Environment

The renderer should live in `cognis/core/workflow_rendering.py`.

Required constraints:

- `StrictUndefined`;
- sandboxed environment;
- native typed rendering for values where feasible;
- no filesystem loaders;
- no imports;
- no raw Python objects in context;
- no macros, includes, call blocks, custom unreviewed filters, or environment
  mutation in v1;
- explicit maximum input, rendered output, metadata, and audit-record sizes.

If Jinja's sandbox and native rendering cannot be combined directly, Cognis
should wrap expression compilation and post-conversion in its own safe adapter
rather than relaxing the sandbox.

### Render modes

1. **Expression mode** — for `when` and `condition.if`. The result must be a
   boolean, or a documented strict boolean coercion must be applied. Invalid
   types fail closed.
2. **Native mode** — for `tool_call.args`, deterministic `outputs`, and
   `metadata`. Dicts/lists are rendered recursively. A string that consists of a
   single expression preserves the native evaluated type.
3. **Text mode** — for summaries, content, and messages.

### Context

Only JSON-like data and vetted helper functions are exposed:

```text
task.*
workflow.*
vars.*
thresholds.*
steps.<name>.summary
steps.<name>.content
steps.<name>.outputs.*
steps.<name>.metadata.*
steps.<name>.status
steps.<name>.error
steps.<name>.deliverable_id
steps.<name>.attachments
result.*        # current tool result, only while rendering tool summaries/outputs
```

`task.*` holds `id`, `agent_id`, `title`, `description`, `expected_output`,
`source_type` and `source_ref`; `task.agent_id` is the agent running the task,
so one stored workflow can serve several agents. `vars.*` are the `vars` of the
task's schedule (`manage_schedules` `vars`, or `task_template.vars` in the API),
a JSON object copied into each task the schedule creates, its precheck included.
Retries and reruns keep them. Tasks without a schedule have no vars.

The context must not expose:

- credentials or secret payloads;
- raw Intaris sessions;
- executor connection objects;
- database sessions;
- tool router or registry objects;
- Python objects with methods/properties outside the safe wrapper.

### Date helpers

Reuse the existing datetime tool logic for:

- `now(timezone="UTC")`;
- `date_add(datetime, ...)`;
- `date_sub(datetime, ...)`;
- `convert_timezone(datetime, from_timezone, to_timezone)`;
- `format_datetime(datetime, format="iso", timezone=None)`.

Use UTC by default, validate IANA timezone names, and keep calendar-aware month
and year arithmetic via `dateutil.relativedelta`.

### Failure behavior

Template/rendering errors fail closed by default. `on_error="gate"` may pause
the task with a bounded diagnostic, but the diagnostic must not contain secrets
or full unredacted template context.

## Restart and Idempotency

Deterministic step execution must be restart-safe.

State machine:

```text
pending
  → rendering
  → executing
  → persisted
  → completed | skipped | failed
```

Persistence order:

1. Create `StepRun` before rendering.
2. Persist redacted render inputs and rendered argument summary before tool
   execution.
3. For `tool_call`, persist a stable controller call identity derived from
   `task_id`, `step_name`, `attempt_number`, and `step_run_id`. This identity is
   for recovery and audit. It must not be injected into arbitrary tool arguments
   unless the target tool declares and validates a compatible idempotency field.
4. Execute the tool.
5. Persist raw output references and normalized `StepOutput`.
6. Mark the `StepRun` terminal only after output persistence succeeds.
7. Advance workflow state only after the terminal `StepRun` and
   `WorkflowState.step_outputs` are durable.

On resume:

- a terminal deterministic `StepRun` is never re-executed;
- a `rendering` step can be retried because no side effect happened;
- an `executing` read-only `tool_call` may retry if the tool is marked
  read-only;
- an `executing` side-effecting `tool_call` must pause/fail for operator review
  unless the tool exposes a verified idempotency contract and the same
  idempotency key can be safely reused;
- an `executing` program is never replayed; it fails as ambiguous and records
  `ambiguous_side_effect`.

The deterministic substate (`rendering`, `executing`, `persisted`) is stored in
the existing `StepRun.runtime_info` envelope. It does not expand the global
`StepRun.status` vocabulary merely to represent internal dispatch checkpoints.
The controller crash classifier must explicitly understand deterministic steps;
the absence of an Intaris session is not evidence that a deterministic tool was
never dispatched.

Runtime execution and restart recovery use the pinned effective workflow
definition from Spec 37 when present. This prevents a workflow edit from changing
the deterministic template or branch graph of an in-flight task.

## Schedule Precheck

A schedule with `precheck` enabled runs its workflow's leading deterministic
steps when it fires, before any task exists
(`WorkflowEngine.run_schedule_precheck`, contract in
`cognis/core/schedule_precheck.py`). The steps run through the same
`_execute_deterministic_step` path, rendering, Intaris workflow declaration,
side-effect policy and program authority as in a task, with these differences:

- no step runs, task events or receipts are written; outputs carry
  `metadata.precheck_fire_id`;
- the declaration uses the fire's reserved task ID; the per-step identity is
  derived from the fire, the precheck attempt and the step name;
- calls use one hidden task-type conversation per schedule (context ref = the
  schedule ID) with one root session per UTC day, agent and profile;
- every call is unattended: an Intaris escalation is a denial.

The precheck stops at the first step a task has to run: a `run` or `gate`
step, a `complete` step that is not a silent completed finish, a backward
route, or the end of the workflow. The scheduler then creates the task with
the seeded, pinned `WorkflowState` (the state the task's own run of the same
steps would have reached), so the task continues at that step. A silent,
completed `complete` step settles the fire as `idle` without a task. Any step
failure, whatever its `on_error`, is a precheck failure: no task, backoff,
`consecutive_check_errors`, and auto-disable after the configured limit.
Workflows whose steps continue a deterministic step's session are rejected.

Recovery is owned by the scheduler's fire row (`schedule_fires.precheck`). The
precheck calls `before_write` before it dispatches a call that may write (a
non-read-only tool, a `data_sql` call with `commit`, `save_as`, `session`,
`open` or `close`, or a program with `allow_side_effects`). A precheck
interrupted before that point runs again as a new attempt; one interrupted
after it fails with `interrupted` and is never replayed. A finished work
outcome is stored on the fire before the task is created, so a reclaim creates
the task from it without running the precheck again.

The scheduler checks the schedule's persisted `creation_origin` on every fire
after the fire's own precheck record, and resolves the workflow through the
project-aware registry. A schedule outside `GRANTING_ORIGINS`, or without an
available stored workflow, creates its task as before and records the check as
`bypassed`. Before each call, `refresh_scope_origin(..., schedule_precheck=True)`
rechecks the schedule row and the digest of its current workflow against the
pinned definition (there is no task row yet), so a concurrent edit demotes the
running precheck like a task.

The hidden session is continued or rotated by `_continue_shared_session`, the
same helper deliverable action keys use; each caller keeps how it finds the
session and when it rotates.

### Triggers, coalescing and wake times

A precheck schedule has one condition (its precheck) and several triggers: its
cron or interval occurrence (none for `schedule_type: trigger`), document
triggers and the precheck's wake time.

- `schedules.trigger_lineages` lists artifact or deliverable lineages (not on
  one-shot schedules). The scheduler subscribes to the existing
  `lineage_changed` cluster signal. Only the controller that committed a head
  acts on it (`committed_here`, set by `LineageEvents.publish` and never by
  PostgreSQL notify; the subscription is resilient, so a database outage does
  not remove it), so one revision requests one check however many
  controllers hear it; lineage events stay best effort, and a controller
  stopping between the commit and that delivery loses the request (a cron or
  interval schedule's cadence covers it; a trigger-only schedule waits for the
  next revision or its saved wake time). A new head (not `deleted`) sets
  `schedules.recheck_requested_at` on each listening schedule
  (`ScheduleFireStore.request_recheck_for_lineage`) unless the schedule wrote
  it: an agent-authored revision whose conversation is the schedule's hidden
  precheck conversation (context ref = schedule ID), a step conversation of
  one of its tasks, or, for a step deliverable, whose step run belongs to one
  of its tasks. A person's edit is never the schedule's own. Lineages are
  validated as readable by the schedule's agent for its owner when they are
  set, and a revision ID is stored as the lineage it belongs to.
- `recheck_requested_at` is the one pending check per schedule. A request
  never moves `next_fire_at` (the claimed occurrence stays the settlement CAS
  key). Starting a new precheck attempt (`begin_precheck`) clears it, so
  changes committed before the check reads are covered and later ones request
  exactly one more; a reclaim that reuses a saved outcome keeps newer
  requests. Due schedules include pending requests that may run
  (`schedule_recheck_ready`: not a one-shot, not in a failed-check backoff;
  those requests wait for the scheduled fire, which clears them);
  `begin_recheck` moves `next_fire_at` to now under the schedule's fire lease
  only when that holds and no task of the schedule is active, and a terminal
  event of the schedule's task wakes the scheduler. Every settlement that
  advances the schedule wakes the timer, so a near wake time is not delayed by
  its bounded sleep. A regular fire skipped because the schedule's task still runs
  also sets the request. Two schedules that write each other's watched
  lineage trigger each other; avoid no-op revisions in such loops.
- A precheck step output named `next_wake_at` (ISO date and time; naive means
  UTC; empty means none; anything else fails the check with
  `invalid_wake_time`) is returned in UTC on `PrecheckIdle`/`PrecheckWork`;
  the latest one wins. After the fire, `next_fire_at` is the earlier of the
  next occurrence after now and a wake time in the future. Cron schedules keep
  their wall-clock occurrences; an interval schedule counts its interval from
  its latest check, so extra checks never lengthen the time between checks. A
  work outcome stores the wake time on the fire with its seeded state, and
  every settlement of the fire (also a reclaim) uses it. Only an edit that
  changes the value of `schedule_type`, `cron_expr`, `interval_seconds`,
  `one_shot_at`, `timezone` or `enabled` recomputes `next_fire_at`
  (`timing_changed`; the edit form resends unchanged timing), in the same
  transaction as the edit (`next_fire_for_update`, for the API and the tool), so
  no fire is claimed against the previous time once the new timing is visible;
  other edits keep the pending fire, so a wake time and the occurrence a
  running fire settles against survive them.
- The 204 downgrade drops triggers and pending requests and keeps trigger-only
  schedules disabled as daily intervals; a cron or interval schedule may keep
  one already computed wake time.

## Authoring Guidance

Agents and workflow composers should prefer this pattern:

```yaml
- name: fetch_recent_messages
  type: tool_call
  tool_call:
    tool: mcp:slack-example:conversations_history
    args:
      channel: "{{ vars.alerts_channel_id }}"
      limit: 30
      oldest: "{{ date_sub(now('UTC'), minutes=30) }}"
    summary: "Fetched recent Slack messages."

- name: has_actionable_messages
  type: condition
  condition:
    if: "{{ steps.fetch_recent_messages.outputs.messages | length > 0 }}"
    then: respond
    else: complete_silent

- name: respond
  type: run
  prompt: |
    Inspect the fetched messages and respond only to explicit unresolved
    allowlisted requests.

- name: complete_silent
  type: complete
  complete:
    status: completed
    summary: "No actionable Slack request found."
    delivery_mode_override: silent
```

Use deterministic steps for mechanical fetch/check/branch/no-op logic. Use
`run` for judgment, synthesis, natural-language response writing, and ambiguous
intent interpretation. Use `gate` for human approval, not mechanical branching.

## API, Tool, UI, and Skill Updates

Implementation must update:

- workflow Pydantic models and server-side validation;
- workflow CRUD/import/export schemas;
- `create_workflow`, `update_workflow`, and `compose_and_run_workflow` tool
  descriptions/examples so LLM agents can construct valid deterministic steps;
- the Cognis Workflow Manager skill guidance with the authoring rules above;
- task/step-run UI rendering for deterministic statuses, branches, skip reasons,
  rendered-argument summaries, and output references.

## Testing Requirements

Minimum test coverage:

- rendering: strict undefined handling, native type preservation, date helpers,
  unsafe construct rejection, size limits, truncation, redaction;
- model validation: valid/invalid deterministic configs, unknown branch targets,
  loop caps, backward-compatible existing workflows;
- workflow engine: `when` skip, true/false condition branches, deterministic
  output persistence, routing-skip persistence/reactivation, template error
  behavior, `on_error` handling;
- tool calls: read-only builtin tool, executor-routed fake tool,
  `target_executor` validation, missing/write-capable metadata rejection,
  explicit `allow_side_effects=true`, tool error behavior, large output refs;
- complete: silent completion does not inject a conversation event; non-silent
  completion uses existing delivery path;
- security: template context cannot access credentials, raw sessions, executor
  objects, DB sessions, or raw tool router state.
- recovery: crash classification distinguishes pre-dispatch, ambiguous
  dispatch, persisted output, and terminal deterministic steps; write-capable or
  unknown tool dispatch is never inferred safe from a missing Intaris session.

## Acceptance Criteria

- Existing workflows run unchanged.
- Deterministic steps never invoke the LLM provider or prompt projection.
- `tool_call` steps use the existing tool routing and executor envelope.
- Every transition is persisted, inspectable, and restart-safe.
- Side-effecting deterministic tool calls are not silently re-executed after
  restart.
- Unknown or write-capable tools are blocked in autonomous/scheduled workflows
  unless explicitly allowed.
- LLM workflow composers can create valid deterministic workflows from schema
  examples and skill guidance.
- Silent no-op workflow completion is possible without an LLM step after data
  fetch.
