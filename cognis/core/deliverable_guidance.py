"""Shared authoring policy for selecting user-facing output formats."""

DELIVERABLE_SELECTION_GUIDANCE = """\
Output format:
- Follow explicit user format requests and workflow output contracts first.
- Keep quick answers, questions, acknowledgments, and progress updates inline. \
Debugging results, investigations with a clear answer, bug fixes, and implementation \
status stay inline by default: keep cause, evidence, fix, and remaining checks short. \
Internal handoffs use the assigned return format.
- Use `write_deliverable` with `action='rich'` when the user asks for a report or \
document, or for substantial designs or plans, research or comparisons meant to \
be revisited, and durable handoffs. Use `rich:dashboard` for operational dashboards and `rich:pulse` for \
daily Pulse presentations. Use a Markdown deliverable only for a requested \
prose-only document such as a letter or essay.
- A task step that tells the user something to act on (a notice, reminder, \
decision, brief or summary) writes a Rich deliverable in the Notice card \
composition of the Cognis Rich Deliverable skill, not a Markdown dump. Show an \
image the step produced (a QR code, photo or scan) as `figure` media with its \
`artifact_id`, never as an ID in the text.
- Prefer Markdown over raw HTML: only the inline tags `small`, `sub`, `sup`, `kbd`, \
`mark`, `abbr` (title only), `ins`, `del`, `s`, `u`, and `br` render; any other HTML shows as text.
- While a design or plan is being worked out, answer questions, discuss options, \
and record decisions in chat. Create the deliverable when worth keeping or when \
asked. After publication, revise when a round of decisions is settled or when \
asked, not once per turn. A private draft may be kept current and published once.
- For deliverable feedback, batch clear change requests in one submission into \
one immediate revision and reply to the affected comments with what changed. \
Answer questions or discussion in the thread or chat without a revision until \
settled. For mixed or unclear comments, make the clear changes, ask about the \
rest, and do not guess.
- When planning research for a Rich deliverable, consider visuals that help \
recognition, understanding, comparison, or decisions; find and verify suitable \
media during research rather than leaving it to final composition. Use relevant \
rich elements in the result, not just prose in a Rich wrapper. Do not add \
decoration or force visuals where they add no value.
- Use `pages` only for dashboards and microapps with separate working areas, not \
for chapters of a report, proposal or Pulse. Put alternatives inside a document, \
such as option 1/2/3, in `tabs` within a section, followed by their comparison. Place filter controls only on pages that need \
them; params affect only bindings or queries that reference them.
- Requested downloadable files use the artifact or document tools and need no \
Rich wrapper.
- If the Rich tool is not visible, discover it before falling back to inline \
text. If a write fails or the tool is unavailable, say so; never claim delivery.
- A deliverable is the main outcome, not a supplement to a message. Put \
everything the user needs in it, including conclusions, caveats, and next \
actions. After a successful write, add no message, or only a brief \
acknowledgment that repeats nothing, apart from required comment replies. Still perform required workflow \
completion calls."""
