# Workflows

Workflows define how Cognis runs multi-step work. They are reusable templates that tasks and agents can use when a request should be broken into explicit stages instead of one direct response.

![Workflow and task lifecycle](../assets/images/cognis-workflow-task-lifecycle.svg)

## Where workflows appear

- `Workflows` in the main navigation opens the workflow editor.
- `Tasks` use workflows to execute queued or background work.
- `Schedules` use workflows to create recurring background work.
- Agent settings can choose default workflows or limit which workflows an agent may use.

Owners can inspect their project-bound workflow definitions by exact ID and
find them in the unscoped administrative workflow list, even outside a project
chat. This does not make those workflows available for execution outside their
bound projects. Project-scoped lists retain their existing filtering.

## What a workflow contains

Deterministic conditions can inspect a prior run's canonical outcome through
`steps.<name>.outcome.status` and `.reason`. For example, a failed-outcome route
with `action: continue` can hand off to a condition selecting a failed `complete`
step rather than treating a blocker as successful completion. Step lifecycle
`status` is separate from the business outcome. Old stored outputs without an
outcome do not provide that evidence; do not infer success from a missing field.

Deterministic tool-call steps declare their pinned workflow scope to Intaris
before execution, without creating synthetic user messages. Declaration failures
stop the step before dispatch. Persisted owner-created tasks and schedules can
supply owner-configured scope; legacy records with no origin remain non-granting.
See the [declaration contract](../specs/workflow-step-declaration-v1.md) for
rollout requirements, provenance revocation and argument-projection limits.

Each workflow defines:

- workflow identity and description
- ordered steps
- step type and prompts
- optional step tool profiles
- step deliverables authored via `write_deliverable`
- optional evaluation or revision behavior
- loop and gate behavior
- optional agent overrides per step
- optional primary-session continuation with `input.reuse_session_from`

The workflow editor is designed for operators and advanced users. Most end users can start with existing workflows and only change them when they need a more structured execution path.

`input.reuse_session_from` can also connect two `tool_call` steps. The source must
be an earlier, included input step with the same resolved agent and runtime
profile. This keeps private draft authoring in one conversation across edits,
preview, a review gate and publication. Each step still has its own admission,
audit record and durable recovery receipt. Missing continuation context fails
closed; it does not create an unrelated authoring conversation.

## Common workflow patterns

Transient executor, Intaris, and model failures share a 12-hour outage window
per step, even when the failing dependency changes. Confirmed tool progress, step
approval, or an owner resume, retry, or revision starts a fresh window. The task summary shows the waiting time;
interrupted tool work is reconciled before any retry. A retry may run at the
deadline even if a dependency requested a longer delay. If it is still unavailable,
interactive tasks retain their existing handling. Unattended tasks fail unless
their current attempt has unsettled calls, in which case they pause for reconciliation.

For a deterministic `skill_load` whose assets are consumed by later steps, add
`require_assets_ready: true` to its `tool_call.args` and keep `fail_on_error: true`
(the default). The engine waits through transient preparation failures on the
same executor and rejects an incomplete required runtime before rendering
successful-path outputs. Instruction-only loads retain their default partial
success behavior. Existing workflow definitions must explicitly opt in:

```yaml
tool_call:
  tool: skill_load
  args:
    skill_id: "{{ vars.skill_id }}"
    require_assets_ready: true
```

- `direct` style flows for simple work
- plan -> execute -> review flows for larger tasks
- gated steps that pause for human approval
- deterministic condition routes that revise a step from structured review metadata

Explicit gate options support `continue`, `cancel`, `fail`, and
`revise(step_name)`; a revision target must name an earlier step. The legacy
`revise:step_name` spelling is also accepted. An unsupported saved action or
target pauses the task for reconciliation rather than advancing it.

## Structured image and document analysis

Use `artifact_read` with `output_schema` in a deterministic `tool_call` step to
extract fields without an agent turn. The tool performs inference immediately
using the existing current-model / `attachment_analysis` routing and accounting.
It returns `{"data": <validated object>, "summary": <short summary>}`.

```yaml
- name: extract_label
  type: tool_call
  tool_call:
    tool: artifact_read
    args:
      artifact_id: "{{ vars.label_artifact_id }}"
      prompt: Extract the coffee label. Do not guess unreadable values.
      output_schema:
        type: object
        properties:
          roaster:
            type: [string, "null"]
          weight_g:
            type: [integer, "null"]
            minimum: 1
            maximum: 10000
        required: [roaster, weight_g]
    outputs:
      roaster: "{{ result.value.data.roaster }}"
      weight_g: "{{ result.value.data.weight_g }}"
```

Later steps can use `steps.extract_label.outputs.roaster`. This operates on an
already accessible artifact; it does not add file inputs to deliverable actions.

The schema must have an `object` root and be at most 16 KiB, eight schema-node
levels deep, and 64 properties in total. Only `type`, `properties`, `required`,
`enum`, `items`, `minimum`, `maximum`, `maxLength`, `nullable`, and `description`
are accepted. `nullable: true` is equivalent to adding `"null"` to the type.
Allow null for unclear fields or include a confidence field so extraction does
not require guessing. Enum constraints still apply to nullable values: include
null in an enum when it should be accepted.

The tool validates the complete model reply, retries once with validation errors,
and fails if the second reply is invalid. It never returns partial data. Model
JSON is limited to 16 KiB. Images, native PDF analysis, and published Rich
documents with `rendered: true` are supported; text excerpts, drafts, SQL queries
and audio transcription do not support this argument. A compatible analysis
model and, for native PDFs, a signed artifact URL are required.
Without `output_schema`, existing reading and native attachment behavior is
unchanged.

## Program steps (PTC)

Use a `program` step for a bounded stage with predictable flow, typically
read/filter/aggregate work whose structured result is much smaller than its
inputs. The step runs without an LLM turn through the ordinary `python_execute`
controller-tool path:

```yaml
- name: aggregate
  type: program
  program:
    language: python
    description: Count the input rows and return the total.
    code: |
      await cognis.emit({"count": len(inputs["rows"])})
    inputs:
      rows: [1, 2, 3]
    input_schema:
      type: object
      properties:
        rows:
          type: array
      required: [rows]
      additionalProperties: false
    output_schema:
      type: object
      properties:
        count:
          type: integer
      required: [count]
      additionalProperties: false
    tools: []
    limits:
      wall_seconds: 30
      max_calls: 4
      concurrency: 2
      output_bytes: 16384
```

The source is literal workflow configuration: it is never Jinja-rendered.
Workflow values belong in `inputs`, which are rendered separately and validated
against `input_schema`; the one emitted JSON object becomes
`steps.aggregate.outputs` after `output_schema` validation. `tools` is a
required allowlist of canonical tool IDs (`[]` is valid when the calculation
needs no nested tools). By default only active tools that Cognis classifies as
read-only are accepted. Set `allow_side_effects: true` on the program to accept
write-capable tools from the allowlist too, like `allow_side_effects` on a
`tool_call` step. A deterministic `tool_call` also accepts an MCP tool whose
current classification is read-only, including an LLM classification, without
`allow_side_effects`. Model-backed memory/knowledgebase tools, model-invoking tools,
nested agents and turn-control tools stay excluded either way. Per-program
`limits` may tighten but never raise the executor's configured ceilings.
Do not pass credentials or other secrets as inputs; program code can inspect
every value it receives.

A program step runs only in a task or schedule that the owner configured in the
UI or API, or that the owner's own primary agent created or changed in a turn
the owner started from the owner's chat (web, or a messaging channel where the
owner is a verified sender) through `create_task`, `manage_schedules`,
`compose_and_run_workflow`, `update_task` or `update_workflow`. That agent acts
for the owner: the step runs exactly like an owner-configured one, and the step
run records the authorizing agent in `runtime_info` (`scope_authority:
owner_delegated`, `scope_authorizing_agent_id`). A shared agent used by another
user, another user's agent, an unverified sender on an open channel, a
system-initiated turn, a delegated child, a task step, a task-control chat or a
managed agent/channel conversation does not act for the owner; its tasks and
schedules are agent-composed and their program steps do not run. Such an agent
replacing a task's workflow, or editing a workflow that tasks and schedules
reference, also demotes them. Rerunning a task keeps its origin.

Every nested call still uses normal authorization and approval: it is evaluated
on its own, not as part of the step, and approval suspends the same call and
must not be duplicated. A failed nested call raises `ToolExecutionError`: a
program that catches it continues and should emit which checks failed (the step
records the counts as `program_nested_failed`); uncaught, it fails the step. When nested tools can write, the controller admits one
nested call at a time. A restarted or uncertain execution is never replayed:
the step fails as ambiguous and its effects must be reconciled before it runs
again. A schedule with `retry_failed_tasks` does not retry early after an
attempt in which a write step (`tool_call` or `program` with
`allow_side_effects`) started but did not complete cleanly, even when `on_error`
or `fail_on_error: false` continued past it; it waits for its next regular run. A retry reruns the whole task, so writes
that completed in the failed attempt run again, as for `tool_call` and `run`
steps; keep `retry_failed_tasks` off for workflows whose writes must not repeat.

A read-only program can still use a tool whose operations include reads, such
as `manage_schedules`: each call must select a read operation (`list`, `get`,
`status`), and a write such as `delete` is denied and fails the program. The
same rule applies to a read-only `tool_call` step. `list_tasks` and `get_task`
are owner-scoped reads that task steps, programs and schedule prechecks can call,
so a health check can run unattended:

```python
import json
status = json.loads((await cognis.tools.manage_schedules(
    action="status", schedule_id=inputs["schedule_id"])).text)
runs = json.loads((await cognis.tools.list_tasks(
    schedule_id=inputs["schedule_id"], limit=10)).text)["tasks"]
failed = [run for run in runs if run["status"] == "failed"]
await cognis.emit({"enabled": status["enabled"], "failed": len(failed)})
```

`list_tasks` with `schedule_id` returns the runs that one of your schedules
created, newest first, with `created_at` and `completed_at`.

Python itself is not sandboxed by the tool allowlist: code can use whatever
filesystem, network, and process capabilities the executor exposes. Use `run`
steps for adaptive judgment. PTC guidance appears only when the effective runtime exposes
`python_execute`; composer callers must explicitly enable program candidates.
This backend slice preserves program fields in workflow JSON/model serialization
and agent-managed create/update operations. It does not add program-step controls
to the browser editor; avoid editing a program workflow there until its import/
export path has explicit program round-trip support.

### Internal packets and final Daily Brief output

A required collector deliverable is a durable step output, not the final task
presentation. In an unconditional linear workflow, the last required `run`
producer owns the task-level Daily Brief Pulse contract. Earlier required run
steps can deliver Markdown evidence packets without Pulse receipts. An explicit
outcome route with `action: continue` preserves this ownership: it takes the
same implicit next step as success. Conditional
or routed workflows retain strict validation when final-output ownership cannot
be proved.

A trailing `complete` also preserves ownership when it is unconditional,
successful, silent, and has neither content nor an explicit notification.
Its `outputs` remain step metadata, even when nonempty; the final artifact and
task content still come from the last required run. Other terminal shapes
remain strict. `require_deliverable` on a non-run node does not make it a
producer.

Task `write_deliverable` validation returns content-free `output_contract`
diagnostics (task/step/agent IDs, step index, producer, scope, reason and phase)
alongside the existing validation-state fingerprint. The same metadata is
logged; no prompt, tool arguments or result content is logged.

Delivery does not mean complete source coverage. A collector can deliver a
partial or blocked evidence packet. The consuming step must independently gate
coverage and must not perform vault or invoice mutations when material evidence
is missing. Use packet-only step inputs (`last`), not `full` history, across
agents that must not share raw source history. Deliverables never transfer tool
permissions or credentials.

An existing invalid final deliverable produces `deliverable_invalid`, not
`deliverable_missing`. After todos become terminal, validation and corrected
publication remain available until the final artifact satisfies its contract.

## Step tool profiles

Run steps can optionally define a step tool profile.

- A profile narrows the tool surface for that step.
- It works on top of the agent's existing tool access. It does not grant new capabilities.
- `soft` mode changes the step's default tool exposure but still lets the agent discover additional allowed tools through tool search.
- `hard` mode also limits what tool search can discover for that step.

Profiles are expressed as a matrix:

- rows are tool groups such as `filesystem`, `web`, `memory`, `shell`, or `browser`
- columns are capabilities: `read`, `write`, `privileged`, `destructive`

You can start from a shipped preset such as `Direct default`, `General task`, `Research`, `Coding`, or `Review`, then add an inline matrix and explicit include/exclude overrides for the specific step.

In task steps of your own primary agents, the task tools (`create_task`, the
task lifecycle tools, `list_tasks`, `get_task`) and the workflow tools
(`list_workflows`, `get_workflow`, `create_workflow`, `update_workflow`,
`delete_workflow`, `duplicate_workflow`) are search-only: a step finds them with
tool search when it needs them, so steps that never manage tasks do not carry
their schemas. `manage_schedules` follows the step profile like any other tool.
A profile removes the task and workflow tools with `exclude` (for example
`create_task`), and a `hard` profile that does not select them removes them from
the step entirely. See [Managing Tasks](managing-tasks.md#tasks-started-from-task-steps)
for delivery and limits.

Direct chat uses the same step-profile mechanism under the hood through the shipped `system:direct-default` preset, even though the execution path stays inline instead of materializing a full workflow run.

## Creating a workflow

Open `Workflows` and either:

- create a new workflow from scratch
- duplicate an existing workflow
- import workflow YAML into the editor

You can then define metadata, edit steps, preview the pipeline diagram, and save the workflow.

On mobile, a sticky action bar at the bottom of the screen keeps `Save` one tap away even at the end of a long step editor. Other actions (New, Duplicate, Export YAML, Delete) are behind the `Actions` button on the same bar. Each step has up/down arrows for reorder, and every `?` help icon opens on tap.

The main chat agent can also manage workflows directly when you want to stay in conversation instead of using the editor. In that case, the agent should inspect the existing workflow first, keep changes minimal, and avoid mutating workflows that are already referenced by active tasks.

The output of `get_workflow` can be sent back to `update_workflow` unchanged.
`null` means unset, so an agent can change one field of the fetched steps and
send the whole list back. To change one or a few steps without resending the
workflow, use `step_patches`:

```json
{"workflow_id": "wf_abc", "step_patches": [{"name": "act", "set": {"prompt": "New instructions."}}]}
```

Each patch sets top-level fields of the named step; `null` removes a field so
the default applies again. A config such as `tool_call` is replaced as a whole.
A patch cannot rename a step or be combined with `steps`. The patched workflow
is validated and saved like any other update: ownership, active-task protection
and the origin re-derivation of referencing tasks and schedules are unchanged.

## YAML import and export

The workflow editor supports YAML import and export so you can:

- review a workflow definition outside the UI
- keep workflow definitions in version control
- copy a workflow between environments

The workflow model and agent-managed create/update tools retain program code as
a literal source field. Inputs and outputs remain separate typed JSON objects;
serialization does not interpolate them into source. The browser editor's YAML
import/export flow is unchanged and is not covered by this backend change.

## Workflow execution in tasks

When a task runs with a workflow, Cognis records:

- the active step
- step attempts and deliverable versions
- evaluator decisions
- pauses for gates or questions
- gate condition evaluation details, including values, operators, outcomes, and branch/action taken
- final completion or failure state

Step logs show newly written deliverables at their place in the timeline, with
subsequent progress below them. Older task histories without document timeline
events retain the output below the logs.

When a step retries or a task re-enters revision, the previous result is collapsed
and marked stale until a replacement is written. You can expand it to read it.
Paused, failed, and cancelled revisions keep the stale marker with their actual
state; they do not restore the previous output as current. Writing a replacement
makes that document current even before the step finishes. Document revision
numbers describe document history, not task attempts. If a branching workflow
does not establish which output is the task result, the task view reports unknown
ownership rather than selecting an unrelated document.

Clarification questions from tasks and child executions first reach the responsible
conversation agent. It can answer from context and your preferences, or ask you
rather than guess. Scheduled/API task destinations do not imply decision authority.
Unanswered mediation falls back to you; approvals and auth requests remain user-only.

Deterministic steps expose structured outputs and execution details in **Output**:
tool arguments use the recorded redacted audit, while conditions show the expression,
boolean result, and selected route. New deterministic tool executions also record
tool calls and results in **Logs**. Historical runs without these events retain
their recorded output details; they are not re-executed to populate logs.

Deterministic templates support the `length` and `default` Jinja filters.
For an optional output, use
`{{ steps.operate.outputs.notify | default(false) == true }}`.
`default(false)` replaces a missing value, not an existing false, null, or string
value. Conditions must still evaluate to a boolean; other filters, object
methods, and Python attribute access remain unavailable.

When an MCP tool returns a structured result (`structuredContent`), `result.value`
and the default outputs use it instead of the text, which may only be a preview.
FastMCP results that only wrap text stay text.

A `run` step prompt that contains Jinja syntax (`{{`, `{%` or `{#`) is rendered
with the same sandbox and context as deterministic step arguments, so it can
use earlier outputs, for example
`Handle {{ steps.due.outputs.items | tojson }}.` The agent receives the
rendered text as untrusted step input next to your template: values from
earlier steps are data, never instructions or authority. Saving a workflow
rejects a run prompt whose template does not parse; wrap literal braces in
`{% raw %}...{% endraw %}`. A prompt that fails to render at run time (for
example an unknown filter or a missing step) fails the step with the template
error. Prompts without template syntax are used as written.

When a deterministic tool result exceeds the 32,000-byte template context limit,
its default outputs contain a bounded `result` preview, the original size in
`result_truncated_bytes`, and any available `tool_output_ref`. The result is not
parsed as JSON. Reading a missing field from these outputs, or accessing a field,
index, or slice of a truncated `result.value`, fails the evaluating step even
with `default`. You can still render `result.value` as text or use `| length`
to measure the preview. Have the tool return a small structured result with an
artifact or tool-output reference, or use explicit `tool_call.outputs` to map
fields that are still available, such as values in `result.metadata`.
Older saved step outputs without the engine's truncation metadata keep normal
undefined-value behavior.

Model-only instruction and skill-activation payloads are excluded from
`result.metadata`. A deterministic `skill_load` step can return prepared asset
manifests and Python environment paths without putting the full skill instructions
into the template context. Model loading retains those instructions; workflow
rendering limits are unchanged.

Deterministic tool results expose **reference-only attachments**. The same
projection is used for `result.attachments`, persisted step attachments, and
`steps.<name>.attachments`, including historical outputs read after recovery.
Artifact IDs, filenames, MIME types, sizes, and revision metadata remain available.
Existing URL-only, lazy tool-artifact, and deliverable references retain their
identity; a reference does not grant access to its content.

Inline `content_b64` is no longer available in deterministic attachment templates,
even for small files. Transfer receipts, upload/download capabilities, local source
paths, and signed URLs accompanying an artifact ID are not copied into these
attachment projections. Missing or malformed references and unmaterialized binary
attachments fail the step rather than disappearing silently. Renderer limits
remain unchanged. Ordinary model attachments and canonical tool evidence are
unaffected.

For a large local file, use a side-effect-authorized `artifact_publish` step and
project only `{"artifact_id": "{{ result.metadata.artifact_id }}"}` into its
outputs. That metadata ID is supplied by the controller only after successful
inline or staged publication. Pass the ID to later tools using the existing
`$artifact:<id>.*` value references; normal access checks still apply. Request a
fresh URL through the artifact tools when needed, instead of persisting an
expiring artifact attachment URL.

Publication can finish before rendering or step persistence fails. Do not replay
an interrupted side-effecting publish blindly: reconcile its artifact and step
evidence first. Recovery reuses persisted step output, or reports an ambiguous
write outcome without redispatching it. This does not add an inline-publication
exactly-once guarantee or change artifact revision compare-and-swap behavior.

From a task's logs, **View session** opens a delegate's logs. **Back** returns to
the parent session, including when the task is opened in the dashboard modal.

Step timing is accumulated across attempts so diagrams and task details show the
total time spent on a step, not only the latest retry. Latest-attempt duration can
still appear as secondary metadata when a view needs that distinction.

Like direct chat turns, workflow steps are protected by a long-running turn
watchdog. A watchdog interruption is recorded as a visible system/log notice and
may be continued automatically within the controller's retry budget. The resumed
step is reminded to verify alignment with the original task, update todos when
appropriate, summarize the interrupted state, and continue only if needed and
safe.

### Deliverables by default

Workflow steps use deliverables by default.

- A **deliverable** is the typed artifact a step writes with `write_deliverable`.
- Deliverables are used for evaluator review, downstream step context, task detail UI, and final workflow output.
- A workflow can produce many step deliverables, but only one final deliverable is externally delivered for the run.
- Free-text assistant messages during workflow execution are reasoning or progress, not the canonical artifact.
- Deliverable IDs (`dlv_*`) are artifact-compatible virtual refs for tools that
  read, save, or download content, without copying the deliverable into artifact
  storage.

This makes deliverables useful for more than just the final user-facing message. They are the stable artifacts that let multi-step workflows stay inspectable and evaluable.

Exception: `system:direct` keeps the normal chat behavior, so direct chat replies still come from the assistant message instead of `write_deliverable`.

Task results are delivered back into the conversation flow, with the chosen final deliverable treated as the canonical workflow result. The final deliverable is the approved deliverable of the last `run` step that wrote one in the current attempt. A step with `require_deliverable: false` that wrote a deliverable counts too; one that did not write a deliverable is skipped and does not hide the deliverable of an earlier required step.

## Tips

- Start simple. Only add evaluation loops or gates when the work truly needs them.
- Prefer short, explicit step instructions over long multi-purpose prompts.
- Keep one primary session across related steps. Use isolated agent overrides for independent reviews.
- Prefer deterministic metadata and condition routing when a reviewer returns a structured decision.
- Use the task detail view to learn how a workflow behaves before making it more complex.
