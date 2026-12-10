# Journal

The bundled `cognis-journal` system skill gives a crew a shared, structured
state: what is open, who handles it, who owes the next move, and when to look
again. Its first use is tracking open loops: commitments, things waiting for
someone, reminders, decisions, deadlines and conditional instructions.

The source of truth is a DuckDB artifact. Agents and deterministic code query
it with SQL and write transactional batches; Cognis keeps artifact revisions.
Use one journal per scope, such as a personal crew or a project. Access still
depends on the artifact's grants and the acting user's authority.

This is not a replacement for notes or memory. Notes and Obsidian hold prose
and knowledge; memory holds context and preferences. The journal holds
operational state that must survive a conversation. Markdown is a
human-readable export, not a second source of truth.

## How it works

![Journal architecture: two jobs. Ingest: collect checks read the sources without an LLM and write finished items and triage items to the journal. Action: a handler per agent wakes on journal changes and due times and handles its due items, triage included. Briefs, the dashboard and the Markdown export only read the journal. An optional weekly review reads the journal's evidence and writes improvement proposals back as decisions](../assets/images/cognis-journal-architecture.svg)

The journal has exactly two jobs.

- **Ingest.** The collector runs configured read-only checks every 30 minutes,
  without an LLM, and updates the journal. Targeted checks write finished
  items, such as calendar events or a reply in a thread you wait on. Sweep
  checks look at everything new in mail, chats and Todoist and write
  **triage items**: pointers to new content that needs judgment. The journal
  never stores the message text.
- **Action.** Handler schedules check deterministically for their own due
  items; only when there is work do they start a task with an agent step.
  Triaging new content is one more kind of due item, handled in the same run
  as event preparation or a reply you were waiting for.

Briefs, summaries and plans stay outside these jobs and only read the journal.
An optional weekly improvement review (see Improvement review below) reads the same
evidence and proposes changes as decisions for you; it changes nothing itself.
When new messages arrive every 30 minutes, the handler runs every 30 minutes;
when nothing is new, nothing runs. A journal revision, a
calculated wake time, and a safety poll can trigger a handler precheck. The
agent that wrote an item normally handles it; a handoff changes `agent_id` and
records a handoff event. The handler checks the source before acting. Small
actions need the authority recorded on the item; substantial work goes into a
task carrying the instruction and source references.

Due work never starts a turn in a conversation; a handler or the task it
creates continues work begun in a chat, and only the task's result delivery
reaches the conversation. So an item from a chat (`source = 'chat'`) always names its
conversation in `source_ref` (`conv_...`); the guard rejects one that does not.
Before writing an item that continues such work, the agent saves the state of
the work in artifacts (a research diary, notes, a branch, a ledger) and lists
them in `data.context`; the transcript alone is not the state. `data.deliver_to`
is the conversation the result goes back to, by default the source
conversation. When the item is due, the handler reads the last messages of that
conversation and the `data.context` references before it acts, and a task it
creates carries `source_ref`, `data.context` and the instruction and delivers to
`data.deliver_to`. The guard checks this when an item is created; items written
before the rule keep working. A `waiting_for` item on a mail thread uses
`source = 'mail'` with the thread ID in `source_ref`.

![Item lifecycle: an item is written, waits until next_at, becomes due, is handled by its agent and is closed, snoozed with a new next_at or handed off; a watch uses a one-shot check or a time to look again and expires when nothing happens](../assets/images/cognis-journal-item-lifecycle.svg)

`next_at` decides when an item comes back. While it is in the future, nothing
looks at the item. A handler that cannot finish sets a new `next_at` (snooze,
or wait for someone) or hands the item to another agent. A check whose source
changes reopens a closed item by writing it again.

A **watch** expresses “when X happens, do Y.” The agent records the instruction,
its precise authority and expiry, then uses an existing check or adds a
one-shot check. If no check can see the event, it sets a time to look again.
It does not create a separate polling schedule for each watch.

Every `data_sql` write batch is checked by the journal's `cognis_guard` before
publication. A rejected batch publishes nothing. This catches mistakes; it is
not a security boundary against a hostile writer. Permissions and Intaris
still apply. See [guarded SQL writes](rich-deliverables.md).

## Set up a journal

In each agent's editor, select **Cognis Journal** under **Skills** and save.
Attach it to each agent that will write or handle journal items, including the
collector. In the owner's own primary agent's root **web chat**, start a turn
and ask that agent to discover and call `journal_setup`. This matters: schedules created there get
owner-delegated authority and can run real prechecks. A setup call from a task
step creates schedules whose prechecks are bypassed, so tasks run instead.

First call with `dry_run: true`, inspect the proposed changes, then repeat
with `dry_run: false`. This also works for a **new** journal (omit `journal`):
the dry run lists what would be created and writes nothing. Save the journal
ID that the real call returns.
Provisioning has several steps. If a later step fails after the journal is
initialized, obtain its ID and re-run setup with that ID to reconcile it.
An early initialization failure may leave an artifact without schema metadata
and without returning its ID; an ordinary re-run with that artifact cannot
reconcile it. Inspect the partial state before deciding how to proceed.

The important inputs are:

| Input | Meaning |
|---|---|
| `owner_email` | Journal and schedule owner's email. Required. |
| `handlers` | Required nonempty array of `{ "agent_id": "..." }`. Optional `active_days` is an array of ISO weekdays, 1 Monday through 7 Sunday. |
| `collector` | Agent that runs collection; defaults to the journal's current collector, else the first handler. |
| `journal` | Existing journal lineage ID; omit to create one. |
| `timezone` | IANA timezone for a new journal; existing journals keep theirs. |
| `language` | `en` or `cs` for a new dashboard's labels, default `en`; item titles are unchanged. |
| `dashboard` | Create a dashboard if none exists; default `true`. |
| `handler_cron`, `collect_cron` | Handler safety poll and collector cadence. New schedules default to hourly and every 30 minutes respectively, from 07:00 through the 21st hour, in the journal timezone. |
| `export_target`, `export_cron` | Optional existing Markdown export artifact and its schedule; a new export schedule defaults to 06:00. |
| `disable_schedules` | IDs of schedules to disable, such as old hand-built ones or the export schedule. |
| `triage_rules` | Your own rules for triaging new mail, chats and tasks, as free text: the language of item titles, which calendar to use, what to keep private. They are added to the handler's instructions. Omit to keep the current rules; an empty string removes them. |
| `review` | The optional weekly improvement review (see Improvement review below): `{"enabled": true, "cron": "...", "agent_id": "..."}`. A new review schedule defaults to `0 18 * * 0` (Sundays 18:00 in the journal timezone) and to the current review agent, else the collector. `enabled: false` disables it. Omit to keep the review as it is; it is off until you enable it. |

For example, provide `owner_email`, `handlers: [{"agent_id": "assistant",
"active_days": [1, 2, 3, 4, 5]}]`, `collector: "assistant"` and
`language: "en"`. Use your actual agent ID and email. Setup creates the
workflows, schedules, grants and optional dashboard; it does not add checks.
Add those separately below.

Re-run `journal_setup` after updating the skill: the collector program is copied
into the stored workflow, so updating the skill alone does not update that
workflow. The same re-run installs newer journal views (`v_export_markdown`,
`v_notice`) and guard; no manual SQL is needed. A re-run needs only `journal`, `owner_email` and `handlers` (agent
IDs). **An omitted input keeps the current value**: existing schedules keep
their cron, active days, collector and enabled state, and an existing export
schedule stays as it is and gets the new export program. Give an input only
to change it. A schedule that is disabled stays disabled; the result lists it
in `disabled_schedules`. Review the dry-run changes before applying.

Setup also reports `precheck_bypassed`: the journal's schedules whose
prechecks are bypassed because they were created or last changed outside the
owner's own chat. A run from the owner's primary agent's root web chat repairs
them (the dry run shows `repair_provenance` for each); the list is then empty.
A run from anywhere else cannot repair them and lists them again.

## Checks and recipes

A check works with any read-only tool, whether it returns JSON or plain text.
The agent writes the check's transform once, against the tool's real output,
and tests it. From then on the collector runs it on schedule without an LLM.
A recipe is a ready-made check for a common tool, not a requirement.

![Setting up a check: call the tool, write the transform, test it on the real output and store the check; every collect run transforms the output, and output that makes no rows and is not the tool's empty answer fails the check](../assets/images/cognis-journal-check-setup.svg)

Ask the agent to call `journal_add_check` with `journal`, a unique `check_id`,
`agent_id` for the items' handler, and either a `recipe` with `params` or a
custom `tool`, `args` and `transform_sql`. The tool must be read-only;
`manage_schedules` is allowed only for `list` or `status`. The call adds the
check's tool to the collector workflow, and the scheduled collector must
itself have access to every enabled check tool. Use `dry_run: true` to preview
a check. For a one-shot watch also supply `item_id`, `one_shot: true` and
`expires_at`. It fires when the transform returns a row; `item_id` alone does
not update the watch.

Before it stores anything, `journal_add_check` tests the check: it calls the
tool with the check's arguments, runs the transform on the output and reports
the number of rows and a few sample rows under `test`. A transform that fails
on the output, or output that it does not understand (see below), refuses the
call and writes nothing.

| Recipe | Tool | Purpose |
|---|---|---|
| `crew-health` | `manage_schedules` | Failing, auto-disabled, precheck-failing or stuck schedules. |
| `calendar` | Google Workspace `get_events` | Events of the next `days` (default 8) as silent items due 48 hours before the start. A snapshot check: a future event that is gone from the calendar is dropped. |
| `gmail-replies` | Google Workspace `search_gmail_messages` | A new inbox message in the Gmail thread of an open `waiting_for` item (its `source_ref` is the thread ID) makes the item due now. |
| `gmail-search` | Google Workspace `search_gmail_messages` | One item per thread that matches `query`, with `kind`, `urgency` and a `title_prefix`; use one check per query, for example bookings or parcel pickups. |
| `gmail-triage` | Google Workspace `search_gmail_messages` | Sweep: one triage item per thread with new mail matching `query` (by default everything that is not your own, spam or a promotion, from the last day) that no other open item tracks. |
| `todoist-activity` | Todoist `find-activity` | Sweep: one triage item per task with new comments, or completed with comments. One check per `object_type` and `event_type`. |
| `matrix-chats` | Matrix `list_rooms` | Sweep: one triage item per direct or group chat with new messages in the last day, respecting journal source rules. |

The Google Workspace recipes read that MCP's text listings. Do not select
`snapshot` for a custom check unless the response is a complete, reliable
current set: an incomplete snapshot can close items that are still relevant.

### Sweep checks and triage items

A sweep check writes one `triage` item per mail thread, chat room or task that
has new content. The item holds where to look (`source_ref`), the newest point
(`fingerprint`) and `data.handled_until`, the last point the handler already
handled. A new message updates the open item and makes it due again, so a busy
chat makes one item, not one per message. After the handler closes the item,
only content newer than its `handled_until` raises a new one.

The handler reads the new content with the source's own tool, treats it as
untrusted data and never copies it into the journal. What needs a later touch
becomes a commitment, waiting-for, decision, reminder or deadline; small talk
and settled matters are ignored. A settled appointment becomes a calendar
event when a calendar tool is configured (checked for duplicates first, with
no attendees or invitations); an unsettled time becomes a decision or reminder.
Your own rules come from setup's `triage_rules`.

Chat rooms follow the journal's source rules (`j.source_rules`, source
`matrix`, key = room ID): `include` (the default), `mentions` (the handler acts
only on messages that mention you or reply to you) and `exclude` (no new item,
and the handler drops a queued one without reading the room). A sweep reads at
most one page of mail; when more new mail arrived than fits on it, one extra
triage item asks the handler to read the rest. A sweep never triages content older than its floor in `j.cursors`:
`(todoist, activity)` and `(matrix, <room ID>)` hold a UTC time, `(gmail,
<check ID>)` a Gmail message ID. Set the floors once when a sweep replaces an
older ingest, so nothing old comes back; afterwards the items themselves
record what was handled.

### A check for any tool

1. **Call the tool.** Call `journal_add_check` with `tool` and `args` but no
   `transform_sql`. It calls the tool and returns a `sample` of the output
   that the transform will read, and stores nothing.
2. **Write the transform** against that sample. It is a SELECT over
   `raw(check_id, payload, error)`; `payload` is the tool's JSON, or its text
   when the tool returns only text. Parse text with DuckDB string and regular
   expression functions such as `regexp_extract`, `regexp_extract_all` and
   `string_split`. Return `id, kind, title, owner, source_ref, fingerprint,
   due_at, next_at, urgency, data`; a null owner means the journal owner.
3. **Add `empty_pattern`**, a regular expression for the tool's own "nothing
   found" answer, such as `^No events found`.
4. **Call again** with `transform_sql` and `empty_pattern`. The check is
   tested on the tool's output and stored.

A shortened example for a text listing with lines such as `- thing alpha`:

```sql
SELECT 'thing:' || name AS id, 'note' AS kind, name AS title, NULL AS owner,
       name AS source_ref, name AS fingerprint, NULL AS due_at, now() AS next_at,
       'silent' AS urgency, NULL AS data
FROM (SELECT unnest(regexp_extract_all(payload, '- thing (\w+)', 1)) AS name
      FROM raw WHERE check_id = 'things' AND error IS NULL)
```

`args` supports `{now}`, `{now+8d}` and `{now-3h}` placeholders; `_fields` can
reduce a list-of-objects result before the transform. When the Journal tool
cannot call the tool itself, call the tool yourself with the same arguments,
then pass its canonical tool ID (with `:`) as `tool` and the output as
`test_payload`. The Journal tool cannot verify such an ID; copy it exactly,
because a tool the collector cannot resolve stops the whole collect workflow
(see below).

### Parse-health guard

A tool's output format can change. With `empty_pattern` set, a collect run
fails the check with **output not understood; the tool's format may have
changed** when the output is not empty, the transform makes no row of it, and
the output does not match `empty_pattern`. The run applies nothing for that
check, so a snapshot check keeps its items. The failure counts toward
`check_failure_limit` like any other, so the check is disabled and raises a
`crew_health` item if the format stays broken. Output that matches
`empty_pattern` is an ordinary empty result.

A transform that filters, keeping only some entries, legitimately makes no
row from a normal listing. Its `empty_pattern` must also match a well-formed
listing; `gmail-replies` uses
`^No messages found|Message ID: \w+\s+Web Link: \S+\s+Thread ID: \w+`. To add
or change the pattern of an existing check, call `journal_add_check` with its
full definition and `empty_pattern`; an empty string removes it.

Tool and transform failures are isolated per check and recorded in its status;
other checks continue once the collector program starts. If an enabled tool
is missing from the collector's runtime, workflow validation can prevent the
whole program from starting. Restore access or call `journal_add_check` with
`journal`, `check_id`, `agent_id` and `enabled: false`, omitting recipe and
custom check fields. After `check_failure_limit` consecutive failures
(default five), the check is disabled and a `crew_health` item is raised.
Tool-call arguments have a 64 KB serialized limit; collection uses a 60,000
character budget for headroom. Restrict results or use `_fields` when a
response is too large; a single oversized check can still fail.

## Daily use

Tell an attached agent what must be remembered and when to return to it. It
writes only items it can handle, using a stable prefixed ID, its own `agent_id`,
the next-move `owner` (`user:<email>`, `agent:<id>` or `ext:<name>`), and
`next_at`. A changed item needs an event in the same batch. For example, with
the journal mapped as `j`, pass these statements to `data_sql` together with
bound parameters and a `commit` message:

```sql
INSERT INTO j.items (id, kind, title, agent_id, owner, source, source_ref, fingerprint,
  state, urgency, due_at, next_at, dlv_id, data, notes,
  created_at, created_by, updated_at, updated_by, closed_at)
VALUES ($id, 'reminder', $title, $me, (SELECT value FROM j.meta WHERE key = 'owner'),
  'chat', $conversation, NULL, 'open', 'immediate', NULL, $next_at, NULL, NULL, $notes,
  now(), current_actor(), now(), current_actor(), NULL);
INSERT INTO j.events VALUES (now(), $id, current_actor(), 'add', $title);
```

Bind values rather than interpolating them. On a conflict, re-read and retry
once. To update an item, stamp `updated_at = now()` and
`updated_by = current_actor()` and add an event in the same batch. A
nonterminal item needs a future `next_at`, or NULL if no later touch is
needed; otherwise it will become due again.

Open the dashboard created by setup to see and act on items. For a readable
snapshot, call `journal_export` with `journal`; pass `target` to update an
existing export artifact, or omit it to create one. The export replaces that
artifact's text, so do not edit it by hand. Setup can schedule exports with
`export_target`; the export is not read back into the journal.

Briefs, summaries and plans can query open and upcoming items directly with
`data_sql`. Configure their agents or workflows to do so; setup does not
automatically modify existing briefs. Leave out `kind = 'triage'` there: those
items are the handler's own work queue.

### Decisions from a notice card

When a handler needs your decision, its notice card has one button per option.
A click records your choice in the journal directly: no conversation and no
model turn. The action sets `data.choice` (option ID and label) and
`data.decided_at`, hands the item to its handler (`owner = 'agent:<id>'`,
`next_at = now()`) and writes an event with `action = 'decided'` naming the
option, as you (`user:<email>`). The new journal revision wakes the handler
right away. In quiet hours or on an inactive day it handles only such fresh
decisions and leaves its other due items for later.

The handler treats a choice made by the journal owner as an explicit
instruction for exactly that option, within the scope the card described. It
does a small action itself or starts a task for real work, delivered to the
item's conversation, then closes the decision or keeps it open until that task
finishes. A choice made by anyone else is not acted on; the handler reopens
the decision for the owner with a note naming who chose what.

The journal guard accepts a decision only from a person, and only when it
changes `data.choice`, `data.decided_at`, `owner`, `next_at`, `state` and
`updated_*`. A second click on the same option changes nothing; a click on
another option of a decided or closed item reports that it is already
decided. The dashboard's Done, Snooze and Drop buttons work on decisions as
before. The action is documented in the skill under "Decision buttons on a
notice card"; re-run `journal_setup` on an existing journal to install the
guard and the handler instructions.

### New once, again when due

An output such as a daily brief should show an item when it is new, then not
again until it is due. The view `j.v_notice` answers this for any output. It
lists every open item with `first_shown` and `last_shown`, maps from a channel
name to the time that channel first and last showed the item (both NULL when
no channel has shown it), `due_today` (`due_at`, else `next_at`, before the
end of today in the journal timezone, so overdue items too) and
`today_start`. Give each output one stable channel name, such as
`daily_brief`; a new name needs no setup or schema change.

```sql
-- New: items of these kinds this channel has not shown yet.
SELECT id, kind, title, owner, due_at, next_at, notes FROM j.v_notice
WHERE kind IN ('decision', 'deadline', 'waiting_for') AND first_shown[$channel] IS NULL;

-- Due again: shown before today, due today or overdue.
SELECT id, kind, title, owner, due_at, next_at, notes FROM j.v_notice
WHERE kind IN ('decision', 'deadline', 'waiting_for') AND due_today
  AND last_shown[$channel] < today_start;
```

After the output went out, record what it showed, in one `data_sql` batch with
a `commit`:

```sql
INSERT INTO j.notify_log
SELECT now(), id, $channel, urgency, $dlv_id FROM j.items WHERE list_contains($shown_ids, id);
```

## Improvement review

The review is an optional weekly job that turns what the journal saw into
proposals for you. Enable it with setup's `review` input. Its first step reads
the last 7 days with SQL only:

- `check_gap` events: the handler found content a targeted check should have
  caught;
- checks with consecutive failures, and enabled checks, set up at least 7 days
  ago, that made no item in 7 days;
- open items whose `next_at` was pushed 3 or more times (`snooze` events: an
  agent that only moves `next_at` later records that action);
- `crew_health` items that came back for the same source;
- triage sources (a sender, a room, a task) whose items ended in nothing 3 or
  more times.

Without such a signal the run ends silently, with no LLM. Otherwise the review
agent writes at most three proposals, each a `decision` item owned by you with
the ID `dec:improve-<slug>`. A proposal is concrete: a triage rule text, a
check (recipe and parameters, or tool, arguments and transform), a source
rule, or a new tool or skill. The agent skips a cause that an open proposal
already covers or that you dropped in the last 30 days.

The review changes nothing by itself. To accept a proposal, tell the agent in
chat. It applies the change with `journal_add_check` (a check, tested as
usual), `journal_setup` `triage_rules` (the whole new rule text), a source
rule row, or the tool or skill work you approve, and then closes the
decision. A proposal you reject is dropped with your reason. The review agent
must have the Cognis Journal skill; setup grants it write access to the
journal.

## Migrate a v1 journal

Pause old writers and schedules, record the current journal head and counts,
and attach the skill. Call `journal_migrate` with `journal`, `owner_email`,
`agents` (agent IDs), `primary_agent`, `expected_head` and `dry_run: true`.
Review counts and owner mappings, then apply with the same expected head and
`dry_run: false`. A moved head fails rather than mixing revisions. Migration
preserves legacy checks as custom checks; convert one to a recipe by calling
`journal_add_check` with its existing ID. It does not update schedules or
workflows: run `journal_setup` afterward and verify the new schedules before
retiring the old ones. Version 2 is a no-op; other versions are unsupported.

## Troubleshooting

- **Guard rejection:** Read the reported problem. Check the actor, handler,
  owner format, timestamps and the matching event in the same batch. Correct
  the batch; do not bypass the guard.
- **Collect precheck failed:** Inspect **Last check** on the schedule for the
  bounded failure summary; it may not include the underlying tool error.
  Individual check errors are recorded on
  check rows and shown on the dashboard's **Checks** page; a failure of the
  collect program itself is a schedule precheck failure, not an individual
  check error.
- **Output not understood:** The tool answered something the check's
  transform does not parse. Call `journal_add_check` with the check's `tool`
  and `args` and no `transform_sql` to see the current output, fix the
  transform, and store the check again. Nothing was dropped meanwhile.
- **Precheck bypassed:** Re-run `journal_setup` in the owner's primary agent's
  root web chat; `precheck_bypassed` in its result must be empty afterwards.
- **Schedule disabled after precheck failures:** Inspect the last failure,
  correct its cause, then re-enable the schedule. The disable reason is
  `auto_precheck_failures:N`; see “Checking before a task starts” in
  [Schedules](schedules.md).
- **`program_runtime_outdated`:** The chosen executor lacks the program
  capability needed by the tool. Update that executor and reconnect or restart
  it according to your operator's procedure, then retry. Do not assume a
  controller update also updated remote executors.
