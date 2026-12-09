# Cognis: Step Profiles and Tool Classification

## Purpose

Step profiles give workflow authors a simple way to restrict the tool surface a step sees, so specialized workflows can stay focused without the author having to enumerate individual tools. This spec defines:

- seeded step-profile presets plus inline step-level profile matrices
- the `step_profile_id`, `step_profile_mode`, and inline `step_profile` fields on workflow steps
- the tool classification taxonomy (category + capabilities)
- the classification pipeline for builtins, skills, MCP tools, and Intaris MCP tools
- per-step explicit include/exclude overrides
- the exposure resolution order and its relationship to deferred loading / tool search

Related specs: [`06-tool-system.md`](06-tool-system.md), [`14-workflow-engine.md`](14-workflow-engine.md), [`21-workflow-deliverables.md`](21-workflow-deliverables.md), [`27-workflow-composer.md`](27-workflow-composer.md).

## Motivation

Profiles are **a focus hint, not a security boundary**. Cognis already has security primitives: non-bypassable guardrails, user-scoped executors, and the Intaris evaluate path. Profiles address a different problem — reducing cognitive load on the model for specialized workflows where a tighter surface measurably improves behavior.

Coding workflows made this concrete: a research-only explanation step had
`edit`, `multiedit`, and `apply_patch` available, so the model spent tokens exploring
write paths it never needed. Narrowing the surface is the structural fix.

Two constraints shape the design:

- **User tools must "just work" by default.** Installing a new MCP server should surface its tools everywhere (direct chat, `generic-task`, user workflows) without any admin review step. Every restriction must be explicit, opt-in, and per-step.
- **Specialized system workflows need tight surfaces.** `system:research` and `system:software-development` benefit from filtering. The user did not ask for those restrictions; the system workflow author did.

## Design Principles

### 1. Permissive by default

The default profile is `system:default`. It selects every authorized tool (`all_tools`), exposes built-in and executor tools directly, and keeps MCP integrations and low-frequency tools search-only through its `deferred` list. It applies to every step that names no profile: user-authored workflow steps without a profile and ad-hoc delegations. Interactive chats use `system:direct-default`.

### 2. Restrictions are expressed as a matrix over classification

Profiles are defined as a matrix over `(category, capability)`, not as hardcoded tool-name lists. This keeps profiles stable across MCP inventory changes: adding a new MCP tool automatically falls into the right profile bucket if its classification is present.

### 3. Classification is shared across all tool sources

Builtins and executor-native tools declare classification in code. Skills can declare it in their manifests. MCP tools and Intaris MCP tools are classified from metadata, narrow heuristics, and an LLM classifier fallback. Read-only tools are classified too.

### 4. Soft and hard modes are separate

`soft` mode narrows the default-visible tool surface to the profile matrix plus explicit includes/excludes, while keeping the searchable inventory broad for that step. `hard` mode narrows the visible surface, the searchable inventory and what the step may call to the hard-approved subset: a call outside it is rejected at dispatch (see Enforcement).

### 5. Per-step overrides, exclude wins

Each step can add explicit include and exclude lists. Exclude always wins. Overrides apply only when the profile is restrictive.

### 6. Profiles are stored data with seeded defaults

Profiles live in the `step_profiles` table. The `system:*` profiles are seeded by bootstrap from code; a system profile edited by an admin is marked `customized` and is never re-synced, a pristine one follows the seed of the running release, and a reset restores the seed. Admins can create custom profiles. The deferral lists and the direct default's agent-group rule, which used to be code constants, are fields of the stored profiles.

## Profile Semantics

### Presets and inline matrices

Shipped presets are seeded in code and can be referenced by `step_profile_id`. A step can also provide an inline `step_profile` object with a matrix plus include/exclude overrides. When both are present, the inline matrix augments or replaces rows from the preset.

### Capability columns

The capability columns are:

- `read`
- `write`
- `privileged`
- `destructive`

### Seeded presets

- `system:default`
- `system:direct-default`
- `system:general-task`
- `system:research`
- `system:coding`
- `system:review`

These presets are intentionally agent-oriented rather than classical automation-oriented. They describe the default tool surface for an agent working inside a workflow step.

Typical tools hidden by current presets:

- tools outside the profile matrix for the current preset
- tools explicitly excluded by `tool_overrides.exclude` such as `get_status` and `list_agents`
- tools filtered out by `hard` mode or not re-admitted by `tool_overrides.include`

### `system:direct-default`

The shipped direct-chat preset is intentionally soft. It exposes by default:

- the tools that match the preset matrix, including read-only `filesystem`, `web`, `datetime`, `system`, and `development` groups plus read/write `memory`
- explicit includes for `delegate` and `create_task`
- explicit excludes for noisy meta-tools such as `get_status` and `list_agents`

Because the preset runs in `soft` mode, tools outside that visible subset can still be discovered later when the model needs them.

### `system:research`

Research presets focus on read-heavy categories with memory writes still available.

### `system:coding`

Coding presets extend research-style access with `filesystem`, `shell`, `lsp`, and other implementation-oriented categories.

### `system:review`

Review presets are read-heavy like research, but include code-inspection categories such as `filesystem` and `lsp` without default write-heavy implementation access.

## Skill Activation

`skill_load` is a first-class tool-surface mutation point.

1. The model loads a skill with `skill_load`.
2. Cognis injects the skill instructions into protected context for the current turn.
3. Cognis resolves tool exposure for the skill using one of two paths:
   - declared path: if the skill manifest or version declares tool summaries that resolve to tool ids, those ids are activated directly
   - classified path: if the skill has no declared tool ids, Cognis asks the configured `classifier` model to conservatively choose zero or more tool ids from the current hidden searchable inventory
4. The resolved tool ids are activated for the session and become part of subsequent model-facing visibility.

Classification is cached per session by `(skill_id, content_hash)`.

- Empty classifier results are cached and treated as a valid no-match outcome.
- The cache is intentionally session-local only. It is not persisted to Redis because tool inventories can change across runtime contexts.
- Out-of-profile tools are never activated even if the classifier tries to select them, because candidate generation only uses the current eligible inventory.

## Per-Turn Relevant Retrieval

Before the first model call of a turn, Cognis can run a classifier over the runtime skill summaries and inject a `<relevant_skills>` system block. This is a suggestion mechanism, not an automatic skill load.

Current behavior:

- the classifier evaluates the current task against the available runtime skill summaries
- empty results are allowed and preferred over low-confidence noise
- `search_tools` remains available for hidden-tool discovery when the model needs capabilities beyond the default-visible subset

## Tool Classification Taxonomy

### Category (primary axis)

Existing `ToolDefinition.category` (string) is retained. Standard values:

`knowledge`, `web`, `memory`, `time`, `context`, `filesystem`, `shell`, `lsp`, `code`, `browser`, `image`, `schedule`, `skill`, `mcp`, `workflow`, `orchestration`, `system`, `deliverable`, `general`.

New categories added by this spec:

- `deliverable` — the `write_deliverable` controller tool.

No backward-incompatible changes to the category set.

### Capabilities (new axis)

```python
class ToolDefinition(BaseModel):
    # existing fields
    capabilities: list[Literal["read", "write", "privileged", "destructive"]] = []
```

Meaning:

- `read` — pure read or observation.
- `write` — mutates owned or local state.
- `privileged` — broad system, browser, shell, or sensitive capability.
- `destructive` — irreversible or broadly damaging action.

When `capabilities` is empty, Cognis derives a default from `read_only` and narrow heuristics. Dynamic tools can be refined further by the classifier pipeline.

### Classification for MCP tools

MCP tool metadata may include annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`). The classification pipeline maps them into capabilities and can refine category from the tool metadata, name, description, and an LLM classifier fallback.

- `readOnlyHint=true` → `capabilities=["read"]`
- `destructiveHint=true` → include `"destructive"`
- `readOnlyHint=false` and no destructive hint → include `"write"`
- no annotations → fall through to heuristic

### Name/description heuristic (narrow)

Applied only when annotations are absent and no admin override exists. Deliberately narrow to avoid false positives:

- name starts with `get_`, `list_`, `search_`, `fetch_`, `read_`, `find_`, `view_`, `describe_` → `readonly`
- name starts with `send_`, `post_`, `publish_`, `create_`, `update_`, `modify_`, `set_`, `add_`, `grant_`, `revoke_`, `assign_`, `upload_` → `write`
- name starts with `delete_`, `remove_`, `drop_`, `purge_`, `destroy_`, `cancel_all_`, `reset_`, `wipe_` → `destructive`

If none match, the tool remains unclassified.

### Admin overrides

Optional per-tool overrides live in a new table `mcp_tool_classifications(server_id, tool_name) PK, category, side_effect, tags JSONB`. Overrides win over annotations and heuristics. Overrides are **optional**; the UI surfaces them but nothing requires them.

## Per-Step `tool_overrides`

```python
class StepToolOverrides(BaseModel):
    include: list[ToolSelector] = []   # re-admit hidden tools under restrictive profile
    exclude: list[ToolSelector] = []   # remove specific tools from the step

class ToolSelector(BaseModel):
    tool_name: str | None = None       # exact tool name (match by display or stable id)
    server_id: str | None = None       # match all tools from an MCP server
```

Semantics:

- Only consulted when `step_profile != "unrestricted"`.
- `exclude` always wins over `include`.
- `include` can re-admit tools that the profile would have hidden. It cannot re-admit anything below the controller's non-bypassable category set (none currently; reserved for future).
- Unclassified tools hidden by a restrictive profile are the most common use of `include`; the editor surfaces them with a one-click affordance.

## Precedence

One profile is resolved per turn from these levels, most specific first:

1. **step**: the workflow step's `step_profile_id` and inline `step_profile` (inline rules merge over the referenced profile). An unset or `soft` `step_profile_mode` keeps the referenced profile's mode; `hard` makes it hard. A step cannot soften a hard stored profile.
2. **conversation**: `conversations.step_profile_id` (set with `PATCH /api/v1/conversations/{id}`; applies from the next turn).
3. **task**: `tasks.step_profile_id` (set through the task API; schedules carry `schedules.step_profile_id` and copy it to every task they create).
4. **agent**: `agent.tools.step_profile_id` (agent editor, Tools tab).
5. **default**: `system:default`.

**Interactive chats** (direct and task-control chats) run a contract step that only names `system:direct-default`, so there the contract is the least specific level: conversation > agent > `system:direct-default`. A chat forked from a task step that ran under a stored profile keeps that profile as its step level; a step without a recorded profile is treated like any other chat, so its chat or agent profile applies. A chat with neither a conversation nor an agent profile resolves exactly as before.

**Managed channel conversations** add their immutable creation snapshot as a hard boundary of every turn: only snapshot IDs that are also in the explicit allowlist pass (the two child control tools are always in it), and a snapshot without IDs admits nothing. The channel's own conversation profile can shape exposure inside that boundary but never widen it. `external_managed_policy` still applies the memory floor and controller-schema filtering. Every allowlisted tool is exposed directly (the snapshot is explicit and channels have no discovery tools). `agent_conversation_create_channel` accepts `step_profile_id`: the profile's tool rules select from the tools the creating turn may grant, and the selection is materialized into the immutable allowlist at creation (union with `allowed_tools`). The profile itself is never re-resolved for the channel, so later edits or deletion do not affect it; a missing profile fails creation with `step_profile_unavailable`. See `explicit-channel-recipients.md` for the grantable set.

The most specific level that names a profile shapes exposure. Every hard profile at a less specific level is a boundary: the step sees only tools all of them select, so an agent- or task-level hard profile holds inside every step. Soft profiles never limit other levels.

### Unavailable profiles

A step profile reference that can no longer be used fails clearly; nothing falls back to the default profile or to "no tools". This covers every level: a workflow step's `step_profile_id`, a conversation, task or agent profile, the profile a task-step chat keeps, and a document chat's declared profile (which must also still be hard). The single owner is `StepProfileRegistry.require_definition`, which raises `StepProfileUnavailableError(profile_id, referenced_by)` with code `step_profile_unavailable` and the message "Step profile '‹id›' is no longer available (selected by the ‹referrer›)." System profiles are code-defined, cannot be deleted and resolve from their seed.

| Where | What the user sees |
|---|---|
| Workflow or task step | The step fails with the message. An interactive task opens a needs-attention gate; an unattended task (a schedule's) fails with the message as its summary. The step is not retried, since a retry cannot bring the profile back. |
| Deterministic `tool_call` step | The step fails before its call counts as dispatched, so a retry after the reference is fixed runs it. Its `on_error` cannot continue or skip past it: like a model step, an interactive task asks for attention and an unattended one fails with the message. |
| Interrupted call awaiting recovery | Settling or recovering a call needs its profile, so the task pauses with the message and keeps the pending call and its step run, for model and deterministic steps alike; resuming after the fix settles the original call without sending it again. |
| Interactive, managed or channel chat | The turn is refused with the message before the model is asked or any tool runs. The turn error has code `step_profile_unavailable`, and durable history keeps the message. |
| Document chat | The panel shows the message (`reason: step_profile_unavailable`) when the declared, agent or conversation profile is unavailable; sending returns 409 `step_profile_unavailable` with the message. A message admitted before the profile became unavailable shows a `refused` transcript event with the message; no other system notice reaches readers. |
| Task rerun | 409 `step_profile_unavailable`. |
| API writes (task, schedule, agent, conversation) | 400 `step_profile_unavailable` with `details.profile_id` and `details.referenced_by`. |

Deletion protection prevents most of these: see `find_step_profile_references`. The runtime error remains the backstop for races and direct data changes.

## Enforcement

Hard mode is enforced, not only hidden. The resolved profile becomes a turn-owned `ToolScope` (`cognis.core.tool_router.tool_scope_for`) that:

- filters the searchable inventory, deferred task tools and capability controller tools (orchestration, credential tools, managed-channel child controls) from exposure, so `search_tools`, `describe_tool` and `validate_tool_call` never show an out-of-scope tool;
- makes `call_tool` answer `{"status": "rejected", "reason": "tool_not_in_profile"}` for a target that exists outside the profile;
- rejects a direct call by name in the tool loop, in orchestration dispatch (including parallel precompute and Python program children) and in `ToolRouter.execute`, before evidence collection, Intaris evaluation or any route;
- limits a Python program's plan to in-scope tools.

Execution-contract tools (`step_complete`, `write_deliverable`, `attach_artifact`, questions, todo, the discovery kernel, `switch_agent_profile`, `switch_executor`) belong to the step contract and are never profile-limited. The scope only removes authority: every admitted call is still evaluated by Intaris. Soft mode adds no dispatch limit. A hard profile that includes `delegate` (as `system:general-task` does) lets the step start a delegate, which runs with its own agent's tools.

## Exposure Resolution

Order of operations in `cognis.core.tool_exposure.prepare_tool_exposure`:

1. Start with the agent's effective tool inventory (builtins + executor-provided + skill + MCP).
2. Attach classification to every tool (declared, annotation, heuristic, override).
3. If `step_profile == "unrestricted"` → skip filtering; proceed to step 6.
4. Apply profile rule set:
   - `soft`: keep the searchable inventory broad, but make only tools that match the allowed `(category, side_effect)` cells default-visible
   - `hard`: drop tools outside the allowed cells so they are neither visible nor searchable
   - in both modes, unclassified-under-restrictive remains hidden unless re-admitted explicitly
5. Apply `tool_overrides.include` (re-admit) then `tool_overrides.exclude` (remove). Exclude wins.
6. Feed the resulting set to existing deferred-loading / tool-search logic (Anthropic `cache_control`, OpenAI `tool_search`, generic fallback). This spec does not change that layer.

Profiles are orthogonal to tool exposure strategy (deferred loading, tool search). They simply narrow the inventory input.

## Deliverable Category Exemption

The `deliverable` category (containing only `write_deliverable`) is always included in every restrictive profile's allowed set. Authors never need to override it. This guarantees deliverables work under `research` and `coding` as uniformly as under `unrestricted`.

Composed workflows use the same profile contract. The workflow composer should
reuse profile choices from referenced templates and step fragments instead of
defaulting every composed step to `unrestricted`.

## System Workflow Mapping

Shipped mapping for v1 (see [`21-workflow-deliverables.md`](21-workflow-deliverables.md) for `require_deliverable` column):

| Workflow | Step | step_profile |
|---|---|---|
| `system:direct` | `execute` | `system:direct-default` |
| `system:general-task` | `execute` | `system:general-task` |
| `system:research` | all three | `research` |
| `system:software-development` | `plan` | `research` |
| `system:software-development` | `architect_review`, `code_review` | `review` |
| `system:software-development` | `implement`, `update_docs`, `commit` | `coding` |
| `system:software-development` | `remember` | `system:direct-default` |
| `system:software-development` | `final_summary` | `research` |
| `system:bug-fix` | all four | `coding` |
| `system:code-research` | both steps | `coding` |
| `system:creative` | `generate` | `system:general-task` |

Rationale: direct and general-purpose system workflows now use named soft presets instead of `unrestricted`. This still keeps the default experience broad, but lets the controller hide noisy meta-tools and keep workflow behavior consistent across direct chat, general tasks, creative work, and memory-heavy follow-up steps.

## Storage

### `step_profiles`

```
step_profiles (
  profile_id   VARCHAR PRIMARY KEY,       -- system:* reserved for seeds
  name         VARCHAR NOT NULL,
  description  TEXT NOT NULL,
  mode         VARCHAR NOT NULL,          -- soft | hard
  config       JSON NOT NULL,             -- StepProfileConfig
  is_system    BOOLEAN NOT NULL,
  customized   BOOLEAN NOT NULL,          -- system row edited away from its seed
  revision     INTEGER NOT NULL,
  updated_by   VARCHAR NULL,
  created_at, updated_at TIMESTAMP NOT NULL
)
```

`StepProfileConfig` holds `matrix`, `tool_overrides.include/exclude`, `allow_tool_search`, and the optional `all_tools`, `deferred` (selectors kept search-only; unset inherits `system:default`) and `agent_group_exposure` (profile groups exposed directly when the agent's `tools.tool_groups` lists them; soft mode only). Selectors are a tool name, a stable tool ID, or `source:<type>`. Unset optional fields are omitted when serialized, so inline profiles in stored workflow definitions keep their bytes, and the three fields are left out of the JSON schemas that model-facing workflow tools embed.

Migration 198 creates the table; `seed_step_profiles` (runtime bootstrap) seeds system rows, re-syncs pristine ones, and imports the pre-table settings documents `workflow.step_profile_overrides` and `workflow.step_profiles_custom` once, deleting them in the same transaction under the guard that pre-table writers hold (`lock_local_model_dispatch_guard`). Bootstrap re-sync and the legacy import update a system row only by compare-and-set on its revision, so a concurrent admin edit is never overwritten. Every mutation writes a fresh token to `internal.step_profile_store_revision` (pre-table controllers keep incrementing their own integer key during a rolling upgrade); each controller replica compares it at the start of a turn and reloads its profile snapshot when it differs. A turn resolves its profile once and every consumer (exposure, discovery, skill activation) reads that result.

Rolling upgrade limit: an admin edit made through a pre-table controller while both versions run is written to the legacy settings documents. New replicas see it only after the next controller start imports it; it is never lost. When the stored profile was also edited through a new controller, the stored version stays authoritative and the differing legacy edit is imported as a separate custom profile `legacy-<profile>-<digest>` named "<name> (pre-upgrade edit)" for the admin to merge. Downgrade merges table rows into the legacy documents and keeps entries a controller never imported.

### `mcp_tool_classifications`

```
mcp_tool_classifications (
  server_id   TEXT NOT NULL,
  tool_name   TEXT NOT NULL,
  category    TEXT NULL,
  side_effect TEXT NULL,    -- one of: readonly, write, destructive
  tags        JSON NULL,
  updated_at  TIMESTAMP NOT NULL,
  PRIMARY KEY (server_id, tool_name)
)
```

Zero rows is the expected state; the table only fills when admins override classifications.

### `step_runs`

Snapshot columns added for audit (see [`21-workflow-deliverables.md`](21-workflow-deliverables.md)):

- `profile_applied` — the profile that actually ran this step.
- The snapshot is helpful when debugging "why didn't this tool show up" after the fact.

## Telemetry

Prometheus counters:

- `cognis_step_profile_total{profile}` — step executions by profile.
- `cognis_step_profile_filter_hides_total{profile, category}` — tools hidden by profile filter, labelled by category (for spotting over- or under-filtering). Does not label by tool name.
- `cognis_step_profile_unclassified_hidden_total{profile}` — unclassified tools hidden under restrictive profile.

Telemetry never logs tool arguments, contents, or server credentials — only counts, categories, and ids.

Runtime logs should also record:

- skill suggestion classifier outcomes, including accepted skill ids
- hidden-tool discovery outcomes for `search_tools`
- skill activation resolution path (`declared` vs `classified`) and the activated tool ids
- skill-tool classifier cache hits, misses, and empty-result decisions
- per-turn tool exposure summaries, including visible, deferred, discovered, and activated counts

These logs must continue to avoid raw user message content, skill instructions, tool arguments, tool results, and secrets.

## Known Limitations

- Current `search_tools` BM25 tokenization is ASCII-oriented, so multilingual hidden-tool discovery remains weaker than English discovery.
- Skill suggestion and skill-tool classification deliberately prefer empty results over weak matches. This keeps false positives down, but some low-signal skills may require explicit `skill_load`.

## UI Surface

- **Settings → Tools → Step profiles** (`ui/src/lib/components/settings/StepProfilesSettings.svelte`, admin only) lists every profile with its mode and usage counts and offers create, edit, duplicate, reset (built-in) and delete (custom). The editor covers name, description, mode, the capability matrix and include/exclude lists filled from `GET /api/v1/tools/catalog` (builtin, executor-native, observed local MCP and visible skill tools, unique by stable tool ID) or a typed selector.
- **Settings API**: `GET/POST /api/v1/settings/step-profiles`, `PUT/DELETE /api/v1/settings/step-profiles/{id}` (`DELETE` accepts `replacement_profile_id`), `POST .../{id}/duplicate`, `GET .../{id}/references`. `manage_settings` offers the same operations (`step_profiles_duplicate`, `step_profiles_reset` with `replacement_profile_id`).
- **Deletion protection** (`find_step_profile_references`): workflows, system workflow overrides, runnable tasks (draft, queued, ready, running, paused, failed) for their own profile (`tasks`) and for the workflow definition they pinned (`task_workflows`), schedules, agents, per-user system agent overrides (`system_agent_overrides`), conversations with a profile that are not deleted, archived ones included because they can be restored (`conversations`), chats continued from a task step (`task_step_chats`, which keep the step's profile in their fork metadata), documents whose live head (the highest live revision, which the chat reads) declares the profile (`deliverables`, recorded by the deliverable write as `render_metadata.chat_step_profile`) and document chats bound to it (`document_chats`) count as uses. Deleting a custom profile in use needs a replacement, which moves task, schedule, agent, system agent override and conversation references in the same transaction; each move re-checks that the row still names the profile (and that a task is still runnable), and agent and override rows are locked first. Workflow, pinned task workflow, task-step chat, document and document chat uses always block: their owners revise the workflow or document, or finish the task or chat. Every admin sees the counts; resource IDs are listed only for the caller's own resources. Finished tasks keep their historical reference, and a rerun of a task whose profile no longer exists fails with a clear error. No backfill is needed: before custom profiles existed, documents could declare only system profiles, which cannot be deleted, so every document that can name a deletable profile was written by code that records it.
- **Accepted limit**: a task, schedule, agent or conversation write validates its profile outside the profile store's lock, so a write racing a deletion can still commit a reference to the deleted profile; that reference then fails the next turn visibly (unknown profile) instead of running without the limit. Continuing a task step in a chat validates the step's profile when the chat is opened, and every turn of such a chat refuses to run if that profile no longer exists, like every other reference (see Unavailable profiles).

- **Workflow step editor** exposes `step_profile` as a dropdown (three options). A help panel lists the allowed categories for the selected profile and shows the agent's visible tool set under those rules.
- When the profile is restrictive, a `tool_overrides` panel appears with two lists (include, exclude) and a "Include all unclassified" shortcut.
- **MCP server detail page** lists the server's tools with columns: tool name, inferred category, inferred side_effect, source (annotation | heuristic | override), and an "Override" action. No review gate, no trust flag.
- **Step-run view** shows the `profile_applied` snapshot in step metadata.

## Failure Modes

| Failure | Behavior |
|---|---|
| Admin overrides an MCP tool classification to something nonsense | The exposure filter still runs; worst case the tool is hidden or included contrary to intent. Overrides are admin-scoped; no runtime safety risk. |
| MCP server returns tool annotations with unexpected shapes | Classification falls through to heuristic, then to unclassified. Tool remains available under `unrestricted`. |
| A tool's category is a new string not in the profile rule set | Treated as unclassified for the profile — hidden under restrictive, visible under `unrestricted`. Adding a new category requires a code change to profile rules. |
| A user picks a restrictive profile on a workflow that depends on an unclassified tool | Step editor warns and offers "Include" for the specific tool. No silent drops. |
| Step runs with both `tool_overrides.include` and `tool_overrides.exclude` listing the same tool | `exclude` wins; the tool is hidden. |

## Security

Soft profiles do not enforce security; they reduce surface. Hard profiles are an authorization boundary at dispatch (see Enforcement), in addition to, never instead of, the authoritative gates:

- Intaris evaluate on every non-bypassable call.
- User-scoped executor membership (a user's MCPs never leak to other users, regardless of profile).
- Existing circuit breaker and retry/backoff per provider.

Do not rely on a restrictive profile to stop a malicious tool from running. A classification override is not a security boundary.

## Migration and Backward Compatibility

- `side_effect` is additive on `ToolDefinition`; `None` is a valid state and maps to "unclassified" behavior.
- Existing builtins are classified at code-time in the same commit that introduces `side_effect`. No data migration required.
- Existing user-authored workflows deserialize with `step_profile="unrestricted"` and `tool_overrides=None`; behavior is unchanged.
- MCP tools get classification at next discovery; existing cached inventories update on reconnect.

## Non-Goals

- `reporting` and `communication` profiles. Not used by any shipped system workflow. Easy to add later as additive code changes.
- A trust flag on MCP servers. Not needed for profiles; may reappear in a future security spec.
- DB-editable profile rule sets. Profiles are code, not data.
- Heuristic extension via user-configurable regex lists. Out of scope; admin overrides cover the long tail.

## Open Questions (for follow-up specs)

- Whether to expose `side_effect` in the settings UI as a per-builtin read-only indicator. Likely yes, but out of scope for this PR.
- Whether federation/A2A surfaces preserve classification across hops. Tracked in [`08-federation.md`](08-federation.md) for a future revision.
