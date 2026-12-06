# Schedules

Schedules create tasks automatically on a recurring cadence.

## What schedules are for

Use `Schedules` when work should start without waiting for a person to open chat, for example:

- a daily review workflow
- a recurring sync or reporting task
- a periodic maintenance or follow-up routine

Each schedule acts as a task factory: when it fires, Cognis creates a normal task and that task runs through the usual workflow, agent, approval, and delivery paths.

## Where schedules appear

- `Schedules` in the main navigation manages recurring jobs
- `Tasks` shows the tasks created by those schedules
- `Workflows` provides the reusable execution template a schedule runs

The Schedules page shows active and recently completed one-shot schedules by default. One-shot schedules with no future run move to `Expired` after a 24-hour grace period.

On the dashboard, open an upcoming schedule and select **Planned steps** to
understand its workflow before it runs. The preview shows the workflow purpose,
agent instructions, tool actions, approval choices, decision paths, and possible
completion outcomes, including silent versus delivered results. Authored phases
group related steps.

Steps appear in definition order, not a promise that every step will execute.
Conditions and outcome routes choose the next path. Expand **Instructions and
technical details** for full prompts, result messages, and supporting
configuration. Raw tool arguments are intentionally omitted from the preview;
inspect the workflow definition when you need the exact command or payload.
Agent work describes intent, not a prediction of every action the agent will take.

## Creating a schedule

Open `Schedules` and define:

- a name and description
- the target agent
- the workflow to run
- the cadence or cron-style timing
- any delivery or execution settings that should apply to created tasks

Keep the first schedule simple. It is easier to verify one small recurring task before expanding into many automated jobs.

### Schedule variables

A schedule can carry `vars`, a JSON object its workflow reads in templates as
`{{ vars.<name> }}`, for example the artifact ID of the journal it works on.
One stored workflow can then serve several schedules, and with
`{{ task.agent_id }}` several agents. Set them with `vars` in `manage_schedules`
or `task_template.vars` in the schedules API; on update the given object
replaces the stored one, and an empty object removes it. Every task the schedule
creates gets a copy, the precheck included, and retries and reruns keep it.
Vars are visible to anyone who can see the schedule or its tasks, so never put
secrets in them.

## How schedule runs behave

When a schedule fires, Cognis:

1. creates a task tied to that schedule
2. queues the task like any other background work
3. records progress and step activity in the task detail view
4. delivers the result back through the normal conversation or task delivery model

This means scheduled work uses the same safety checks, workflow gates, and audit trail as manually created tasks.

Controllers claim an immutable occurrence and recheck its due time in the
database. A stale timer cannot consume the next occurrence early. Completion of
an older task does not replace the visible status of a newer occurrence; failure
counts and automatic disabling still apply to task outcomes.

## Checking before a task starts (precheck)

For a practical use of prechecks, wake times and schedule variables, see
[Journal](journal.md).

A workflow schedule with **precheck** enabled runs the workflow's leading
deterministic steps (`tool_call`, `program`, `condition`, `complete`) when it
fires, before any task exists. It creates a task only when those steps reach
an agent or gate step, or a `complete` step that would notify. The task starts
at that step with the outputs of the steps already run, so it does not repeat
them. A route back to an earlier step, or the end of the workflow, also hands
the rest to a task. When the steps end in a silent `complete`, the fire is
recorded as an idle check: the schedule shows the time and summary of the last
check and how many idle checks ran since the last task, and no task, step run,
or notification is created.

- A failed precheck step creates no task, whatever its `on_error`. The schedule
  retries with the usual backoff, sends the usual "failed to start" alert, and
  disables itself after the configured number of consecutive check failures
  (`auto_precheck_failures:N`). Task failures are counted separately.
- Every call is still evaluated by Intaris as a declared workflow step. Checks
  of one schedule share one hidden session per day.
- A check that stops before a write can run again after a restart; a check
  interrupted after a write started fails instead of repeating the write.
- Prechecks need a stored workflow and a schedule set up by the owner or the
  owner's own agent. That includes the agent's follow-up turns in the owner's
  own chat when the owner started the chain: the result of a task the owner
  (or the agent for the owner) created, an automatic continuation of such a
  turn, and in the web chat also delegation results, answered questions and
  background jobs. Without that authority the schedule creates its task as
  before and records the check as bypassed.
- A precheck checks the present, so missed occurrences after downtime collapse
  into one check.
- Manual **Run now** always creates a task without a precheck.

Enable it with `precheck: true` in `manage_schedules` or the schedules API.
Fires without a task are deleted after 14 days.

### Triggers and wake times

A precheck schedule fires on its own cadence and on its triggers; the precheck
stays the single condition that decides whether there is work.

- **Document triggers.** `trigger_lineages` lists artifact or deliverable
  lineage IDs. A new revision of any of them runs the precheck. Revisions the
  schedule's own precheck or task wrote do not. Changes coalesce: a schedule
  has at most one pending check, and changes that arrive while a check or task
  runs lead to one check after it ends.
- **Wake time.** A precheck step can return an output named `next_wake_at`
  (an ISO date and time; no time zone means UTC). The next fire is then the
  earlier of the regular occurrence and that time, so a reminder due at 17:10
  is checked at 17:10. Past wake times are ignored. Cron schedules keep their
  clock times; an interval counts from the latest check.
- **Trigger-only schedules.** `schedule_type: trigger` has no cron or
  interval: it fires on its document triggers and wake times only. One-shot
  schedules cannot have document triggers.
- A regular fire that arrives while the schedule's task still runs becomes one
  check after the task ends.

## Tips

- Use workflows for anything more complex than a single direct response.
- Start with low frequency until you trust the result quality.
- Check the resulting task history to validate prompts, step order, and delivery behavior.
