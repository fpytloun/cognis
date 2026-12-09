# Context management

This page is the single description of how Cognis keeps model prompts inside
their budget. If code and this page disagree, one of them has a bug.

In short: the durable transcript in Intaris is always complete. Before a model
request, Cognis applies **one rule**. When the prompt reaches 85% of the prompt
budget, the oldest tool evidence is replaced by recoverable placeholders until
the prompt is back at a target; at the first request of a turn the reasoning
(thinking) of earlier turns can be left out first. If the projection cannot get
the prompt at least a
quarter of the way from the trigger down to that target, the session is
**compacted** (summarized and rotated) instead. Nothing else shrinks context.

## The prompt budget

Every number on this page is a share of the **prompt budget** `B` of the model
that serves the request (`cognis/core/context_budget.py`,
`resolve_context_budget`):

1. Take the catalog context window of the model. If the agent or its runtime
   profile sets a **context window limit**, use the lower of the two
   (resolution order: runtime profile, agent, model maximum; a limit above the
   catalog window has no effect; minimum 32,768).
2. Cap the catalog input limit by that window.
3. Reserve output tokens: the agent `max_tokens`, otherwise the model's output
   ceiling, clamped to `window / 8` within 2,048–32,768.
4. `window − reserve`, capped by the input limit, minus a serialization safety
   margin for the difference between local and provider token counts (4%, 8%
   for OpenAI Responses models; 1,024–32,768 tokens).

The result is `B` ("Prompt budget" in chat). A request is never sent above
`B`: the projection rule and compaction keep it below, and a turn that still cannot
get there stops.

Tool schemas count toward the prompt. Local estimates are calibrated from
provider-reported usage when session, provider, model and estimator match.
Every number on this page is compared with the calibrated prompt.

The calibration matters: Claude prompts are counted locally with the
`cl100k_base` tokenizer (LiteLLM has no offline Claude tokenizer), and Opus
reports about 1.4 to 1.7 times more tokens for the same prompt, the same factor
for every kind of content. After each model response Cognis keeps the ratio of
reported to estimated tokens in the session's runtime metadata and records it,
as numbers only (provider, model, estimator, both token counts, request ID),
on the response's canonical Intaris event: the assistant message, or the first
tool call of a response without text. When failover serves the request from
another model or account, the ratio uses the local estimate of exactly that
candidate's request and is stored under its provider and model. The ratio on
the newest response event applies when it matches the request's provider,
model and estimator, so every replica uses the same one, also after a restart
or when the Redis runtime metadata expired; otherwise a matching ratio from the
runtime metadata applies, if there is one. A compacted session starts with its source's
recent history and therefore with its last ratio. Requests run uncalibrated
until the session has a matching observation: the first request in a new
session, the first after a switch of provider, model or estimator, and sessions
recorded before this rule until their next response.

The recorded ratio is optional and never costs a response. It is left out when
the event would no longer fit Intaris's limit of 1 MiB of event data (counted
as compact JSON with non-ASCII characters escaped, so `é` counts six), also
when a copied event gains compaction or fork metadata. It is not recorded when
no estimate matches the request that answered: a fallback model without a local
tokenizer, or text-only finalization of a delegated session on a native
Anthropic chain, where the transport decides whether the frozen tool bundle is
sent.

### Context window limit

The limit lowers every derived number with the window. It exists to reduce cost
per request (cache reads and full-prefix cache rewrites grow with the prompt)
and long-context quality loss. Worked numbers (tokens; the ingestion cap is in
characters). Rows two to five are Claude Opus 5.5 (1M window, 872k input, 128k
output, no agent `max_tokens`) with the given limit:

| Window | Prompt budget `B` | Projection trigger (85%) | Turn-start target (25%) / exhausted above | Within-turn target (35%) / exhausted above | Protected recent results (18%) | Ingestion cap per result |
|---|---:|---:|---:|---:|---:|---:|
| Local model, 64k window, 8k output | 53,760 | 45,696 | 13,440 / 37,632 | 18,816 / 38,976 | 9,676 | 10,752 chars |
| 200k | 168,000 | 142,800 | 42,000 / 117,600 | 58,799 / 121,799 | 30,240 | 33,600 chars |
| 272k | 229,663 | 195,213 | 57,415 / 160,763 | 80,382 / 166,505 | 41,339 | 45,932 chars |
| 400k | 352,543 | 299,661 | 88,135 / 246,779 | 123,390 / 255,593 | 63,457 | 50,000 chars |
| Model max (1M) | 839,232 | 713,347 | 209,808 / 587,462 | 293,731 / 608,443 | 151,061 | 50,000 chars |

A Codex model (400k window, 272k input, 8% margin) has `B` = 250,240, a
212,704 trigger, targets of 62,560 and 87,584 and exhaustion points of 175,168
and 181,424.

The agent and runtime-profile editors use a logarithmic slider from 64k to the
model maximum in 8k steps, with ticks at 128k, 200k, 300k, 400k, 500k, 600k,
800k and 1M (below the model window only) that the thumb snaps to. A field next
to it takes an exact value in thousands. The editor shows the prompt budget,
the trigger and both targets. Where the catalog input limit already caps the
budget, higher limits change nothing and the track is hatched. `manage_agents`
sets it with `settings_update` (`context_window_limit`) and
`runtime_profiles_create`/`runtime_profiles_update`.

## The projection rule

The policy constants live in one place, `cognis/core/context_projection.py`:

| Constant | Value | Meaning |
|---|---:|---|
| `PROJECTION_TRIGGER_FRACTION` | 0.85 | A prompt at or above `0.85 × B` is projected. |
| `CROSS_TURN_TARGET_FRACTION` | 0.25 | Target of turn-start and cold turn-start projections. |
| `WITHIN_TURN_TARGET_FRACTION` | 0.35 | Target of projections between model requests of one turn. |
| `PROJECTION_EXHAUSTION_WEIGHT` | 0.75 | A triggered projection that leaves the prompt above `target + 0.75 × (trigger − target)` is exhausted: 70% of `B` at turn start, 72.5% within a turn. |
| `PROTECTED_RECENT_TOOL_RESULTS_MIN` | 3 | The newest results that are always kept verbatim. |
| `PROTECTED_RECENT_TOKENS_FRACTION` | 0.18 | Further newest results stay verbatim while they fit in 18% of `B`… |
| `PROTECTED_RECENT_TOOL_RESULTS` | 10 | …up to 10 results in total. |
| `TOOL_RESULT_INGESTION_FRACTION` | 0.05 | A new tool result above 5% of `B` (4 characters per token, 8,000–50,000 characters) is truncated when it enters the transcript. |
| `_ARG_CLEAR_THRESHOLD` | 6,000 chars | Larger tool-call arguments of a projected call are cleared too. |

They are code constants, not settings; the context window limit is the only
per-agent knob and scales all of them. There is no separate compaction
threshold setting; an upgrade deletes the stored value.

The within-turn target is higher on purpose: mid-turn evidence may still be
needed for the task in progress, and a placeholder only helps if the agent
notices it needs the evidence back. It will be lowered to 0.25 if the measured
recovery rate (below) stays low.

### What a projection clears

`project_tool_history` walks candidates oldest first and stops as soon as the
required savings are reached:

- **Candidates** are complete tool-call groups (an assistant message with its
  calls and all their results) with at least one recoverable result,
  delegation result replays and superseded notices (below). A result is
  recoverable when it has a saved output or when its canonical Intaris event
  holds it (results without a saved copy, such as `agent_conversation_get`,
  `get_subsession` or `delegate`). Synthetic interruption markers and results
  not yet recorded as events are never replaced.
- Once a projection changes anything, every superseded notice after its first
  change is omitted too: that part of the prompt is rewritten anyway, so this
  costs no extra cache write.
- In a cleared group, every result becomes a placeholder, call arguments over
  6,000 characters become a bounded preview, and attachment context (images)
  becomes a reference — unless the image has not been seen by a model response
  yet.
- **Never projected:** groups containing a protected recent result (newest first:
  always 3, then more while they fit in 18% of `B`, at most 10; on 400k and 1M
  windows this is normally all 10), explicitly protected outputs (including results the agent recovered twice in
  the turn), incomplete groups (a call without its result), user and assistant
  text, instructions and notices.
- A textual result is replaced only when the placeholder is at most half its
  size; short results stay verbatim.

A placeholder names the recovery path, for example
`read_tool_output(call_id='call_…')`, plus anchors and lazy artifact
references where they exist. Ordinary delegation replays point to `read_tool_output` or
`get_subsession`. A partial result reconstructed from child tool evidence includes
recent previews and a capped index of older saved child outputs. The individual links
work until the saved outputs expire. This also applies when the child exhausts
its automatic continuations. Truncated or compacted partial replays do not
promise a link to the full report: neither the parent tool call nor the original child
session ID is proof that the report was saved there. A follow-up delegation returns
its own output; inherited verdicts remain in its history, not in the returned report.

Native text attachments (`text/*`) above 50,000 raw bytes stay references
instead of being sent inline, both in the current turn and on replay. The
reference names the file, MIME type and size; `artifact_read` reads it in
pages. If a long line continues, pass the returned `offset` and zero-based
`column` to read the rest of that line. Image and PDF limits are unchanged.

### Earlier turns' thinking

Claude models with preserved thinking (Opus 5.5, Sonnet 5.5, Haiku 5.5, Fable
and Mythos 5.1/5.2) keep all thinking of earlier turns in context and bill it
as input. Each block is bound to everything before it, so a block after a
changed point no longer passes Anthropic's prefix check (see
[Configuring providers](configuring-providers.md#preserved-thinking)).

When a turn-start projection (warm or cold) runs for the **first request of a
turn**, it therefore first leaves out the thinking and redacted-thinking blocks
of every message recorded before the new user message, then clears tool
evidence for whatever savings are still missing. The rewrite is paid for
anyway, the dropped blocks are the oldest run (Anthropic allows leaving out the
oldest blocks, never one in the middle), and it matches Anthropic's
recommendation for clients that trim older turns. The decision
(`omit_prior_thinking`) is anchored to the new user message's Intaris event and
covers everything recorded before it; a later anchor covers an earlier one, so
once dropped, thinking stays dropped. Visible text, tool calls and results are
unchanged.

The current turn is never touched: its tool loop, whether replayed from events
after the anchor or produced live, keeps its thinking. Retries, compaction or
overflow replays and profile-switch reentry reassemble a turn whose thinking is
already sealed against the earlier blocks, so they never write the decision,
even when a tighter context limit puts the reassembly above the trigger. Below
the trigger (and with a warm cache) nothing is dropped, so earlier turns'
thinking keeps extending the cached prefix until the next turn-start
projection.

The local estimate does not count native thinking: the tokenizer sees only
visible content. Calibration covers it, because the ratio is the
provider-reported prompt divided by the local estimate, and the report includes
the thinking that was sent. After a drop the ratio overstates the prompt for one
response, which is the safe direction, and the next response corrects it.

Within a turn, a projection that clears an earlier result invalidates the
thinking produced after it; that loss is accepted (the provider transport
leaves those blocks out) and logged as `invalidated_thinking_blocks`.

#### Rollout and rollback

Writing the decision is controlled by the application setting
`session.prior_thinking_projection_enabled`, on by default. Replay, rotation
rebase and the `v5` cache key (see "Shared cache across replicas" below)
ship in the same version, but an older replica cannot handle the decision: it
renders the dropped thinking again, and when it rotates the session it does not
copy the decision, so the destination session loses it for good.

When upgrading from a version without these settings, no older and newer
controller may process turns at the same time. This does not depend on the
replica count or on whether the settings are already stored: a rolling update
overlaps old and new pods even at one replica (the shipped Helm chart uses
`maxSurge: 1`), and an older controller ignores a stored `true` that a newer one
acts on. Either stop all controllers before starting the new version (scale to
zero first, or use a `Recreate` strategy), or turn both settings off for the
rollout:

1. Note their current values. For each key the running version knows, set it
   to `false` with `PUT /api/v1/settings/<key>`. For a key it rejects as
   unknown, write the row directly; startup seeding never overwrites a stored
   value, and the statement is safe to rerun:

   ```sql
   INSERT INTO settings (key, value, category, updated_at)
   VALUES ('session.prior_thinking_projection_enabled', 'false', 'session', CURRENT_TIMESTAMP)
   ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
   ```

   Use the same statement for `session.follow_up_context_replay_enabled`.
2. Before starting the rollout, confirm both read `false` against the running
   version. A key the running API rejects as unknown can only be checked in
   the database:

   ```sql
   SELECT key, value FROM settings
   WHERE key IN ('session.prior_thinking_projection_enabled',
                 'session.follow_up_context_replay_enabled');
   ```
3. After every replica runs the new version, restore the values you intend to
   run with (`true` is the default) in **Settings** or through the API.

Once the setting has been enabled, the supported rollback is to **disable the
setting only** and keep running a version that replays and rebases the decision.
Disabling stops new decisions; sessions that already carry one keep rendering
it unchanged, so no prompt cache is rewritten.

Downgrading below that support is not supported after any decision has been
written. The older version sends the dropped thinking again, which changes the
prefix that the session's newer thinking was sealed against, so that newer
thinking no longer passes the prefix check and is lost. An older replica that
rotates such a session also leaves the decision out of the destination session
permanently. While the setting has never been on, no decision exists and a
downgrade has no such effect.

#### Follow-up notices

A follow-up turn (a task result, a background tool result, a delegation result)
adds its guidance, history boundary and event block after the history. Every
later request of that turn carries them. With
`session.follow_up_context_replay_enabled` they are recorded as replayable
context of their turn, so later turns render them in the same place and the
provider prompt cache stays valid. Without it, the next turn leaves them out
and the cache is rewritten from where they stood. Turn-local caller context,
such as the task-control snapshot and interruption recovery instructions, is
never replayed.

The setting is on by default. A replica that supports it skips a recorded copy
when the same turn is assembled again (retry, resume, or a session rotation
that kept only part of the notices); an older replica replays the record and
adds the notice again. A multi-replica upgrade from a version without the
setting therefore follows the same procedure as in
"Rollout and rollback" above. Once used, roll back by
disabling it only: recorded notices stay in their sessions, and a downgraded
replica would send them twice when it retries such a turn.

### Results without a saved copy

Some tools deliberately save no copy because their current state matters more
than an old snapshot. Their placeholder (`compact_result` rendering version 3)
names the original output and, by tool category, how to get the current
state. The category is stored with the decision (`recovery_kind`), so a later
change to the tool table never changes accepted bytes:

| Kind | Tools | Placeholder |
|---|---|---|
| Re-query | `agent_conversation_get`/`_list`, `get_subsession`, `list_subsessions`, `describe_tool`, `search_tools`, skill, project, credential, todo and video reads, `artifact_get_metadata`, `get_current_datetime` and similar status reads | `[Tool output omitted from prompt. Current state: call <tool> again with the same arguments. Original output: read_tool_output(call_id='…').]` |
| Child session | `delegate`, `follow_up_subsession`, `fork_subsession`, `retry_subsession` | `… Original output: read_tool_output(call_id='…'); the child's current state: get_subsession with its session_id.]` |
| Managed conversation | `agent_conversation_send`, `_create`, `_retry` | `… Original output: read_tool_output(call_id='…'); current state: agent_conversation_get or read_conversation_messages for that conversation.]` |
| Default | every other tool | `[Tool output omitted from prompt. Original output: read_tool_output(call_id='…').]` |

`read_tool_output(call_id)` reads such a result from the current session's
Intaris `tool_result` event when no saved copy exists, with the same ownership
check and sanitization as a saved output, including legacy events that stored
the text under `output`. Each page of a recorded event stays within 7,600
characters and 12,000 UTF-8 bytes including the largest untrusted framing the
router can add (the ID-bound wrapper plus an injection alert), below the smallest ingestion cap of 8,000 characters and the
router's token cap, so no page is clipped on the way to the model. A line
longer than a page is split at a character boundary and the page ends with
`[Line N continues; read with offset=N, column=C.]`; `column` resumes inside
that line. Every continuation hint names a `column`, and a call with `column`
always reads the recorded event, so a later page served by a replica that has
a saved copy continues the same text. Every recorded text can therefore be read back in full, up to line
endings: the text is split on any line boundary (`\n`, `\r\n`, `\r` and other
Unicode separators) and shown as numbered lines, so the original separators and
a trailing newline are not reproduced. Paging arguments (`offset`, `limit`,
`column` and the other integer parameters of the four recovery tools) are
validated against the tool schema; a negative, fractional, boolean or string
value (and `offset=0`) is rejected so the model can correct the call. Valid
values are still capped (at most 2,000 lines per recorded-event read).
`part='arguments'` returns the call arguments from, in this order, the native
provider envelope, the exact provider JSON, delegation recovery arguments, and
finally the bounded recorded arguments (marked as truncated). With
`original_arguments_exact=true` the guarantee is exact values: the JSON is
parsed and shown indented, so key order and values match the original but
whitespace and escaping need not match the provider's bytes.

### Superseded notices

Transient notices only matter in their latest form. A notice recorded before
the current turn is omitted (existing `omit_event` decision) when a later one
supersedes it:

- latest per source: background work and shell reminders, todos and todo
  freshness, edit-tool guidance, executor pool and non-primary executor
  reminders, orchestration capability guidance, routing reminders, current
  policy updates;
- byte-identical repeats of any other notice source (for example follow-up
  boundaries and memory recall: each recall answers its own request, so a
  different later recall never replaces it);
- project instructions: the latest exposure per repository (below).

User and assistant text, tool results, delegation, workflow, hook and
compaction notices, loaded-skill instructions and the session preamble are
never superseded. The newest notice of each kind stays wherever it is, and
notices in the current turn are never removed. The omitted events stay in
Intaris; memory aliases resolve from event metadata, not notice text.

### Project instructions across worktrees

Every git worktree has its own `AGENTS.md`, so each worktree is a separate
project root. Within one Intaris session:

- The first copy is exposed in full (`exposure_kind=full`).
- A later root of the same repository (same git common directory, reported by
  the executor as `repo_identity`) whose instruction text is identical to a
  visible full copy gets a short reference: "These instructions are identical
  to those loaded for <root> (same repository)."
- Any other text, including a changed file of the same repository, is exposed
  in full.
- Executors without `repo_identity` reference identical text of any root.

The exposure records `repo_identity`, `instructions_hash`, `exposure_kind` and
`base_root`. Projection keeps the latest exposure per repository and supersedes
the older ones, except that it never omits the full copy a surviving reference
points to, whether the reference is a notice or a preamble block. Preamble
revisions record that dependency as content-free `project_references`
(reference content hash to instruction hash), so frozen blocks and updates
carry it after a cold reload too.

Whether a root still needs exposure is decided from what the model can see,
not from discovery state: a root counts as exposed while its notice is in the
current Intaris session and not omitted by a projection decision (or it was
loaded in the current turn), and, for a reference, while the full copy it
points to is visible too. Returning to a worktree whose exposure was
projected away, or to any worktree after a compaction rotation, exposes it
again against the currently visible copies.

Preamble assembly at turn start and tool admission share this definition
(`project_exposure_view`): a worktree discovered again in the current turn
whose earlier exposure was projected away is delivered in the turn's first
model request, and admission counts it as exposed only on that basis. The view
is memoized per session against the event head and projection revision (about
14 µs per project-touching tool call on a 5,600-event session, against 750 µs
rebuilt).

`repo_identity` is read from the filesystem without starting git, off the
executor's event loop. A symlinked `.git`, oversized or non-UTF-8 pointer files,
a `gitdir` target outside `<common>/worktrees/` (checked before anything is read
from it), or metadata whose `gitdir` does not point back at the worktree yield
no identity; such roots deduplicate identical text only.

An instruction file is shown up to 64,000 bytes (about 13k tokens; this
repository's `AGENTS.md` is about 7.7k). A larger file is cut at the last line
break within that bound (or, for an over-long first line, at a character
boundary) and ends with a marker naming the file, its on-disk size, the bytes
shown and the `read` call (with line offset) that returns the rest. `read`
shows at most 2,000 characters of one line, so for an over-long first line the
marker says its remainder is not shown and points to the following lines.

### Shared cache across replicas

Replicas share derived session state in Redis under a versioned key. The key
version is raised with every new decision kind (`v4` for rendering version 3,
`v5` for `omit_prior_thinking`): a replica that does not know a decision would
drop it while advancing its event watermark, so newer replicas never read an
older key and rebuild from Intaris instead. After the
key change, the first access to each session on a new replica is a cold load: a
full paginated Intaris event read of the current session (one request per page
of events, proportional to session length), as after a Redis flush. Later
accesses use the new key. Expect a burst of Intaris reads and slower first
turns right after deploy, falling off as active sessions are touched once.
The `v5` key is the second full reload of this kind on 2026-11-19, after the
`v4` change earlier that day, so a deploy that includes both pays it twice.

### When it applies

| Phase | When | Projected to |
|---|---|---|
| Within a turn (`within_turn`) | Before each model request, prompt ≥ trigger | 35% |
| Turn start, warm cache (`cross_turn`) | First request of a turn, prompt ≥ trigger | 25% |
| Turn start, cold cache (`cold_turn_start`) | First request of a turn, cache cold, prompt > 25% | 25% |

Below the trigger nothing changes, so each request extends the previous one
byte for byte and the provider cache keeps hitting. One projection rewrites the
cached prefix once and buys a long stretch of cache hits: after a projection to 35%
the prompt has to grow by half the budget before the next one.

### Exhausted projections

A projection from the trigger is **exhausted** when it leaves the prompt above the
point three quarters of the way from its target to the trigger (70% of `B` at
turn start, 72.5% within a turn). That happens when what a projection may not touch
(tool schemas and instructions, user and assistant text, the protected recent
results, the latest notices, results too small to halve) already fills most of
the budget.
Projecting again would only buy a few requests before the next rewrite, so Cognis
compacts instead. A projection that gets below the point is kept even when it leaves
the prompt well above its target: a projection is cheaper than a compaction and keeps
every result recoverable, so the rule prefers projection.
The point is derived from the trigger and the targets; it is not a separate
threshold. A cold-cache projection below the trigger is never exhausted: it
projects as far as it can and the request is sent, even when the prompt stays
above the exhaustion point. Compaction is reserved for prompts at the trigger.

A projection is a pure function of the transcript. Its call-scoped results are stored
as small `context_projection` lifecycle events in Intaris (identifiers,
operation, rendering-policy version; never content) before the request is sent,
and written back into the live transcript, so later requests and later turns
replay exactly the same bytes, also after a restart, on another replica or
after Redis loss.

### Cold turn start

A cold provider cache makes any prefix change free: the whole prompt is written
again anyway. So at a cold turn start Cognis projects to 25% even below the trigger.

After each model response Cognis records the requested cache TTL, the cache
tokens the response reported and its completion time, in the replica's session
cache and in the shared Redis runtime metadata. At the next turn start the cache
counts as cold when the idle time exceeds that TTL plus 60 seconds (clock skew
between replicas). A response that reported no cache activity never counts as
cold; a keepalive refresh (below) counts as activity.

The Redis runtime metadata expires one hour after its last write, before a 1h
cache could be called cold, and a restarted or different replica has no local
copy. Cognis then falls back to the Intaris timestamp of the newest assistant
message or tool call in the session history. Without a current observation the
TTL is unknown, so only idle time beyond the longest TTL (1 hour) plus the
margin counts. An observation older than that newest response (another replica
answered since) yields to it. Models without explicit cache TTLs never count as
cold, and a session with neither an observation nor a timestamped response
stays possibly warm: projecting a warm prefix would pay the rewrite this avoids.

### Ingestion cap

A single new tool result larger than 5% of `B` (converted at 4 characters per
token, at least 8,000 and at most 50,000 characters) is middle-truncated when it
enters the transcript. The full output is stored and the truncated result names
`read_tool_output` with an offset to read the rest. On 400k and 1M windows the
cap stays at the 50,000 characters it always had; on small windows it keeps one
result from filling the prompt. Assembly never drops whole messages: when the
projection is not enough, compaction takes over.

## Emergency compaction

Compaction is the emergency brake, not part of normal operation. It runs when:

- **turn start**: the turn-start projection is exhausted (`recommend_compaction`;
  the turn compacts before its first request);
- **within a turn**: the projection before a request is exhausted
  (`pre_model_pressure`, or `tool_loop_pressure` when the request follows tool
  results);
- the provider reports a context overflow (one replay);
- you run `/compact`, or idle checkpoint compaction fires (a lifecycle policy
  with its own interval and minimum event count).

Pressure left at the end of a turn is not compacted then: the next turn's first
request meets the same check.

Typically tool schemas, protected results and non-tool text alone fill about
70% of the budget or more; on small windows that happens often (see the
simulation below). Compaction summarizes older history and rotates to a new
Intaris session in the same conversation.

The summary is written by the conversation itself, as in Claude Code and Codex:
the request the turn was about to send, with one compaction instruction appended
as the last user message. Model, provider, tools, request options and cache
markers stay the same, so the provider reads the conversation's cached prefix
and the model summarizes exactly what it sees. When the transcript as last
delivered still fits the model window, that rendering is used, because it
extends the previous request byte for byte; otherwise the projected request is
used. When that does not fit either, and after a provider context overflow, the
transcript is projected again against 75% of the window. The request is then
sent; a provider rejection fails the summary like any other error. The summary
always uses the selected model's request, also when a fallback model served the
turn: that is where the conversation's cache is warm. `/compact` and the idle
checkpoint run between turns, so they prepare the conversation's request the way
its next turn would and append the instruction to it (the same preparation as a
handoff). The request is prepared inside the compaction attempt, so a failed
preparation is handled like a failed summary; automatic compaction also bounds
it by its time limit, while `/compact` runs until it finishes or you cancel. Tool
calls in the answer are never executed; without visible text the summary fails,
and the mechanical fallback applies when it is enabled. The
`summarize_conversation` tool, which reads a conversation from outside it, still
renders the events as text on the compaction route.

When the current turn alone is larger
than the recent-history allowance (about 30% of `B`), it summarizes the older
part of the turn: the turn's instruction stays word for word, followed by the
most recent complete tool steps ("Earlier work in the current turn summarized").

Consecutive compaction rotations without a completed model cycle are limited
to two; then the turn stops with `compaction_recursion_exhausted`. With
automatic compaction disabled, a prompt that is still above `B` stops the turn.

In chat, a compaction appears as one card: **Compacting**, then **Compacted**,
**Failed** or **Skipped**, at the boundary where it happened. Its reason states
the prompt size, the exhaustion point and the trigger.

## Prompt-cache keepalive

A long tool call (a test run, a build, a delegated child) can outlast the cache
TTL, especially the 5-minute TTL that tasks and workflows use. While a turn waits
for tools after a cached model response, Cognis re-sends that exact request with
`max_tokens: 0` shortly before the cache expires: 1 minute before a 5-minute
expiry, 5 minutes before a 1-hour expiry. The prefix bills as a cache read and
its lifetime restarts.

Refreshes stop when the turn makes its next model call or ends (including
cancellation and timeout); when one more refresh would cost more than the cache
write it avoids (a refresh costs the prefix as a read plus the uncached tail; at
Opus 5.5 prices a 5-minute cache without tail gets 24 refreshes, a 1-hour cache
39); when the wait reaches 2 hours; or when a refresh could not run before the
entry expired.

Stopping cancels an in-flight refresh. Before the next model call, and before
releasing the session, the turn waits up to 5 seconds for it; a slower refresh is
taken over by a controller-wide reaper that cancels it with backoff and logs
takeover and end. At shutdown the reaper cancels what it still owns and waits up
to 5 seconds.

Each refresh is recorded as the session's latest cache observation in Redis
before it is sent, so a refresh is either recorded or never sent. If the record
cannot be written, keepalive stops for that response. Recording plus refreshing
must finish within 30 seconds or the refresh is cancelled and counts as failed.
A failed refresh stops keepalive for the rest of the turn and never affects
inference recovery or failover.

There is no keepalive while waiting for a user answer, or for requests that
cannot be re-sent with `max_tokens: 0` (manual extended thinking, structured
output, forced tool choice). Refreshes go only to the account that served the
request, only for native Anthropic providers on the controller, and appear in
usage with purpose `cache_keepalive`.

## Prefix stability

Every avoidable prefix change costs a full cache write. Besides the projection rule,
these rules keep the rendered history byte-identical across requests, turns,
replicas and cache reloads:

- History is rendered from canonical per-message Intaris events plus persisted
  metadata only. User messages render their stored timestamp envelope; the
  Intaris event time is never used (locally appended events do not have it).
  Existing histories whose user messages have no stored timestamp lose the
  event-time envelope once after this rule was rolled out, so expect one prefix
  divergence and cache rebuild per such session after the upgrade.
- Persisted projection decisions are authoritative: a decision with an older
  rendering-policy version keeps its exact rendering.
- Controller notices (executor assignment, routing, project exposure, skill
  instructions) append when their content changes and keep their position.
- Tool schemas stay stable: the `switch_executor` and per-call
  `target_executor` schemas depend on assignment, not transient availability;
  skill-capable sessions use the discovery kernel from the first request.
- Calls of one native provider response replay as one assistant message, as
  they were sent live.
- Rotation rebases event-scoped decisions to the copied events.

New notices and projection decisions are durable before the request that uses
them is sent. A failed write stops delivery instead of sending a prompt that
cannot be reconstructed.

### Compatibility: persisted decisions

Decisions are stored as operations, not as policy state: `compact_result`,
`clear_arguments`, `compact_attachment`, `compact_delegation_result`,
`omit_event` for superseded notices and `omit_prior_thinking` (anchored to the
user event of a turn's first request, written only while
`session.prior_thinking_projection_enabled` is on; sessions without it keep
their thinking unchanged) (written by projections) and
`omit_tool_group`/`omit_event` (written when the hard-safety pass drops whole old
messages). `compact_result` version 3 (results without a saved copy, with its
`recovery_kind` parameter) is new; a replica that does not know it renders the
unprojected text, which costs one cache rebuild during a rolling deploy. Sessions recorded under the previous policy
(pressure modes, steady/burst targets) used the same operations, so
`apply_projection_decisions` replays them unchanged and those sessions keep
their cached prefixes; no policy-specific replay code was kept. Older
rendering-policy versions of these operations (for example
`compact_attachment` version 1) stay supported until no session containing
them can still be continued, that is, every such session has rotated through
compaction or been closed.

## In the chat

The **Prompt usage** bar (Session tab) and the **Context window** bar (Overview
tab) draw the policy on the bar itself, positioned against the model's context
window:

| Marker | Meaning |
|---|---|
| **S** | Turn-start projection target (25% of `B`) |
| **W** | Within-turn projection target (35% of `B`) |
| **C** | Compaction point, a short range from the turn-start to the within-turn exhaustion point (70–72.5% of `B`) |
| **P** | Projection trigger (85% of `B`) |
| **B** | Prompt budget |

Tap or hover a marker for its name and exact token count. On narrow screens a
letter that would overlap its neighbour is hidden; the marker stays tappable.
Before the first measurement of a session after an upgrade, the bars say
"Projection thresholds not yet known" instead of showing an incomplete scale.
Each measurement carries a revision; the page keeps the highest one. The
revision counter lives in Redis and expires with the runtime metadata after an
idle hour; it then restarts at the Redis server clock in milliseconds, so new
measurements still win on every replica. This is not guaranteed after Redis
loses its data: if the Redis clock runs back (for example after a failover to
a host whose clock lags), or earlier revisions were issued faster than one per
millisecond, the page keeps showing the older usage until the clock passes it
or the page reloads.

**Session → Show context & runtime details** keeps every diagnostic value
(prompt budget, projection trigger meter, model, profile, raw estimate,
calibration, estimator) and adds:

- **Projection thresholds**: each marker in tokens and as a share of `B`.
- **Last projection**: phase, time, prompt before → after, tokens removed and
  how many tool calls recovered cleared evidence since.
- **Prompt cache**: the TTL in use (5 min or 1 h), when a response last
  confirmed the cache, a ring that drains until the cache is certainly cold
  (TTL plus 60 s), the state (warm, expiring soon in the last fifth of the TTL,
  cold), whether keepalive refreshes it in the running turn, and what a cold
  start means for the next turn ("Next turn starts with projection to 25%" when
  the prompt is above the turn-start target, otherwise "No projection
  needed"). The state comes from the controller, using the same rule that
  decides a cold turn start, including the fallback to the last model
  response. Providers that cache implicitly (for example OpenAI) show
  "Provider-managed cache".

## Observability

All logs are content-free JSON in Loki (`{service_name="cognis"}`); fields are
in `extra_data`.

| Log message | Key fields |
|---|---|
| `context projection applied` | `projection_id`, `projection_phase`, `trigger_tokens`, `target_tokens`, `available_prompt_tokens`, `before_prompt_tokens`, `after_prompt_tokens`, `cleared_tokens`, `cleared_results`, `cleared_calls`, `omitted_notices`, `omitted_notice_tokens`, `dropped_thinking_blocks` (earlier turns' thinking left out at turn start), `invalidated_thinking_blocks` (thinking after the first change, which no longer passes the prefix check), `oldest_cleared_turns_ago`, `newest_cleared_turns_ago`, `current_turn_cleared_share`, `emergency_compaction_required`, `cold_reason` |
| `context projection evidence reused` | `projection_id`, `projection_phase`, `evidence_kind` (`recovered` = recovery tool on a cleared call, `re_read` = same tool and arguments as a cleared call), `requests_since_projection` (≤ 20), `recoveries_of_source` |
| `context: provider prompt cache estimated cold` | `reason` (`ttl_expired`, `idle_since_last_response`), `idle_seconds` |
| `agent: prompt token calibration refreshed` | `raw_prompt_tokens`, `actual_prompt_tokens`, `ratio`, `estimator_identity` |
| `LLM prompt prefix diverged` | `divergence_index`, `item_kind`, `difference_path`, `llm_request_id` |
| `LLM prompt prefix head changed` | `previous_head_hash`, `head_hash` (tool schemas or instructions changed) |
| `LLM prompt prefix unverified` | `reason=no_baseline` (first request of a session on this replica) |
| `agent: cycle prepared` | per-request token sizes and cache breakpoint |

Metrics: `cognis_context_projection_evidence_total{phase,kind}` and
`cognis_llm_prompt_prefix_checks_total{outcome}` (`extended`, `diverged`,
`head_changed`, `no_baseline`).

**Every request** ends in one prefix-check outcome, and only `extended` is
silent. A cache rebuild (cache read lower than the previous request's cached
prefix within the TTL) without a `diverged`, `head_changed` or `no_baseline` log
around it is a provider-side miss.

### Example queries

Projections per phase and their average size:

```logql
sum by (projection_phase) (count_over_time({service_name="cognis"} |= "context projection applied" | json [7d]))
```

Recovery rate after projections (the number that decides the within-turn target):

```logql
sum by (projection_phase) (count_over_time({service_name="cognis"} |= "context projection evidence reused" | json [7d]))
/ on (projection_phase)
sum by (projection_phase) (count_over_time({service_name="cognis"} |= "context projection applied" | json [7d]))
```

Emergency compactions that a projection could not avoid:

```logql
{service_name="cognis"} |= "context projection applied" | json | extra_data_emergency_compaction_required = "true"
```

Prefix divergences by cause:

```logql
sum by (item_kind) (count_over_time({service_name="cognis"} |= "LLM prompt prefix diverged" | json [7d]))
```

Cost and cache rebuilds from the usage store (PostgreSQL):

```sql
-- Cache writes vs reads per agent and day
SELECT agent_id, date_trunc('day', started_at) AS day,
       sum(cache_write_tokens) AS written, sum(cache_read_tokens) AS read,
       sum(input_tokens) AS uncached, count(*) AS requests
FROM usage_attempts
WHERE purpose = 'default' AND outcome = 'success' AND started_at > now() - interval '7 days'
GROUP BY 1, 2 ORDER BY 2, 1;

-- Rebuilds: a request that read less cache than its predecessor in the same session had cached
SELECT session_id, request_id, started_at, cache_read_tokens, prev_cached
FROM (
  SELECT session_id, request_id, started_at, cache_read_tokens,
         lag(coalesce(cache_read_tokens, 0) + coalesce(cache_write_tokens, 0))
           OVER (PARTITION BY session_id ORDER BY started_at) AS prev_cached
  FROM usage_attempts WHERE purpose = 'default' AND outcome = 'success'
) r
WHERE cache_read_tokens < 0.9 * prev_cached;
```

Join `request_id` against `llm_request_id` in the prefix logs to attribute a
rebuild. Costs per request are in `usage_valuations` (`source_kind='attempt'`,
`source_id` = attempt ID, `historical_cost`).

## Why this policy

The rule replaced a stack of mechanisms (a 75% cross-turn trigger with a 35%
target, steady/burst/hard targets, pressure and critical modes with demotion and
hysteresis, reprojection on mode change, steady-target reuse and a
prefix-rewrite cost gate). They projected shallowly and often, so each projection paid a
cache rewrite for little room, and nobody could predict what a turn would do.

The decision is based on a replay simulator over 14.26 days of real traffic
(Claude Opus 5.5, three agents, 23,676 requests, 258 session chains,
2026-11-03 → 2026-11-17). The simulator is not part of this repository; its
model is calibrated against observed cache behavior. Main results, total cost
relative to the policy then in production:

| Policy | Cost change |
|---|---:|
| Cold turn-start projection only | −17.6% |
| Trigger 85%, target 25%, cold projection, keep 10 | −17.9% |
| Trigger 85%, target 35%, cold projection, keep 10 | −13.6% |
| Compaction only at 85% | −18.5% to −21.3% |

The final rule, with exhausted projections, protection by tokens and the ingestion
cap, replayed per window size by the same simulator. "Long turns" have at least 20 model requests; the 64k
row replays the same tool traffic with a 12k static prefix, as for a local
model with a small tool set:

| Window | Cost vs. old policy on that window | Compactions per week | Per 100 long-turn requests | Long turns per compaction | Projections per session chain |
|---|---:|---:|---:|---:|---:|
| 1M | −17.0% | 0.0 | 0.00 | — | 0.84 |
| 400k | −25.6% | 16.2 | 0.09 | 21.4 | 1.90 |
| 272k | −36.7% | 71.2 | 0.30 | 6.2 | 3.05 |
| 64k (synthetic) | — | 400 | 2.3 | 0.8 | 9.7 |

Costs use Opus pricing; the 272k profiles run on Codex models, so their cost
delta is indicative. On 272k the floor a projection may not touch is high: the static
prefix (tool schemas and instructions, about 28% of `B`) plus user and
assistant text (about 24%) plus the protected results (about 17%). With the
exhaustion point at the midpoint (weight 0.5, 55% at turn start) compaction ran
once every 3.8 long turns (−41.2% cost, 101.6 compactions a week); 0.75 trades
some cost for fewer compactions, in line with preferring projections over compaction.
Lowering protection to 10% or raising the turn-start target to 35% changes
little.

Compaction alone prices similarly but loses verbatim evidence on every
rotation and costs summarization calls (~35 per chain per two weeks); projections keep
everything recoverable. Recovery after the old within-turn projections was low
(laforge 40 recovery calls after 340 projections, lumi 29 after 144), which
supports deep projections; the within-turn target stays at 35% until the
`context projection evidence reused` rate confirms it.

The same analysis found two cache-miss bugs, fixed alongside: cold turn starts
were not detected after restarts or replica switches (only 1 of 13 eligible
cold turn starts after the deploy projected history), and user messages without a
stored timestamp rendered differently on another replica, which rebuilt the
cache at about 280 turn starts in the window.
