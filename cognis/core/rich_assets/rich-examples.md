# Why these compositions work

All values and schedules are illustrative. Replace them with verified evidence;
do not reuse the dates, numbers or decisions as current facts.

- **Report:** one opening, three decision-relevant figures, prose for the
  causal argument, a multi-point comparison chart, a small decision table,
  an executable sequence and one closing decision. The prose is not a card grid.
- **Dashboard:** one orientation, three signals, a trend, a small diagnostic
  table and one action. Its missing storage evidence is explicit; the dashboard
  does not infer a cause from a correlated signal.
- **Pulse:** one opening and signal strip, bounded agenda, editorial focus,
  browsable reference stories, a meaningful monitoring series, one closing
  decision and sources. The chart illustrates a series, not source counts.

None needs decorative imagery. Real subject-specific media should be added only
when it improves recognition or understanding, with verified provenance.

For each report, dashboard or pulse, adapt the local JSON and start with
`artifact_publish(path=..., mime_type="application/vnd.cognis.rich+json", draft=true)`.
Edit the returned `drf_` ID with `artifact_write(supersedes=drf_id, patch=[...])`
using RFC 6902, with `edits=[{old_string,new_string,replace_all?}]` to match
parsed string values across all leaves (never keys), or save/edit/replace that
same draft. Read the errors and composition hints,
then inspect `artifact_read(artifact_id=drf_id, rendered=true)`. Fix and repeat.
Publish once with `artifact_write(supersedes=drf_id, publish=true)` and present
the returned real document with `attach_artifact`. Never publish for a preview.
A one-line final fix may instead use a direct patch against the current head.

## Actions

The examples connect their next step to the producing chat. Replace these
illustrative requests with a real bounded action; publishing authorizes execution
in the owner's context under normal Intaris admission. Declare top-level `actions`
and set `run` on the action card. Use an owner-accessible workflow ID or inline
steps for repeatable work; use a `chat` message template for a follow-up. A
document declares at most 128 actions with at most 24 inputs each; an `actions`
panel shows at most 12 buttons, so split larger sets into several panels.

Owner and project members may act. Email grants need **Can act** and share links
need **Allow actions**. Signed-in link users retain their identity, not broader
rights. Inputs are untrusted data. Deterministic steps get `inputs`, `params`, and
`sources.<name>` as the frozen base for `supersedes`; read the head and rerun on a
conflict. Buttons are inert in static/download views.
