# Rich Deliverable Layout Blocks

These examples are generated from the browser fixture used by visual QA. The
image for each entry is intentionally an isolated rendered block, not a mocked
design illustration.

## Structure and navigation

### Hero
Purpose: establish the document's focal message. Use once, when the reader
needs a clear title and orientation.

Hero `badges`/`tags` can be plain text or `{label, tone?}`. Use at most eight.
Tone is semantic (`neutral`, `info`, `success`, `warning`, or `danger`); text
must remain meaningful without color.

![Hero block](../assets/screenshots/rich-deliverables/hero.png)

### Section
Purpose: introduce a meaningful narrative group. It can contain child blocks.

![Section block](../assets/screenshots/rich-deliverables/section.png)

### Section header

Purpose: divide a dashboard or report with an eyebrow, title, subtitle, and
optional semantic status. Use it for hierarchy, not as a content card.

![Section header block](../assets/screenshots/rich-deliverables/section_header.png)

### Stack, columns, and grid
Purpose: arrange related blocks vertically, side by side, or in a responsive
grid. Use layout blocks to establish hierarchy, not to add decoration.

New `grid` payloads can set `layout` to `"auto"`, `"equal"`,
`"split-2-1"`, or `"split-1-2"`. Narrow component containers stack every
layout in source order. Child blocks can set `span` from 1 through 4 and
`surface` to `"plain"`, `"subtle"`, `"outlined"`, `"raised"`, or `"accent"`.

![Stack block](../assets/screenshots/rich-deliverables/stack.png)
![Columns block](../assets/screenshots/rich-deliverables/columns.png)
![Grid block](../assets/screenshots/rich-deliverables/grid.png)

Grid layouts support `auto`, `equal`, `split-2-1`, and `split-1-2`. Columns
remain limited to one through four. Narrow renderers stack blocks in source
order. Blocks can span one through four grid tracks.

### Metric progress
Metrics can include `progress: { value, max, label? }`. The renderer exposes
the value through an accessible progress bar. Keep `value` and `max` numeric.

### Tabs, accordion, and modal
Purpose: disclose secondary information without making the primary reading path
longer. Keep tab labels and disclosures understandable without their hidden
content.

![Tabs block](../assets/screenshots/rich-deliverables/tabs.png)
![Accordion block](../assets/screenshots/rich-deliverables/accordion.png)
![Modal block](../assets/screenshots/rich-deliverables/modal.png)

## Narrative and editorial blocks

### Markdown
Purpose: ordinary prose, headings, lists, and lightweight technical writing.
Prefer it when a specialized visual block would not improve comprehension.

![Markdown block](../assets/screenshots/rich-deliverables/markdown.png)
![Markdown list markers](../assets/screenshots/rich-deliverables/markdown-list-markers.png)

### Callout, quote, and divider
Purpose: emphasize one important caveat, preserve a direct quotation, or
separate major reading sections. Use sparingly.

![Callout block](../assets/screenshots/rich-deliverables/callout.png)
![Quote block](../assets/screenshots/rich-deliverables/quote.png)
![Divider block](../assets/screenshots/rich-deliverables/divider.png)

### Timeline, steps, and day agenda
Purpose: show chronology, an ordered procedure, or a date-scoped plan.

![Timeline block](../assets/screenshots/rich-deliverables/timeline.png)
![Steps block](../assets/screenshots/rich-deliverables/steps.png)
![Day agenda block](../assets/screenshots/rich-deliverables/day_agenda.png)

### Incident timeline
Purpose: communicate an incident's factual sequence. Pair it with evidence and
actions rather than using it as a narrative substitute.

![Incident timeline block](../assets/screenshots/rich-deliverables/incident_timeline.png)

## Status and action blocks

### Card and card grid
Purpose: compactly group a small set of related items. Do not nest cards
without a clear hierarchy.

![Card block](../assets/screenshots/rich-deliverables/card.png)
![Visual editorial card](../assets/screenshots/rich-deliverables/card-visual.png)
![Card grid block](../assets/screenshots/rich-deliverables/card_grid.png)

#### Visual editorial card

Use `card` with `variant: "visual"` for one image-led editorial story where
the image carries genuine context: a place, event, product, person, or
decision. The card shows the media behind a contrast overlay, eyebrow, title,
and short summary. The current rendering may letterbox the image rather than
filling the card. Supply specific media alt text and
provenance. If an appropriate image is unavailable, use `feature` or
`editorial` rather than inventing decorative media.

### Dashboard, status, status grid, and metric
Purpose: provide an at-a-glance operational or decision summary. Metrics should
be meaningful values, not decorative labels.

![Dashboard block](../assets/screenshots/rich-deliverables/dashboard.png)
![Status block](../assets/screenshots/rich-deliverables/status.png)
![Status grid block](../assets/screenshots/rich-deliverables/status_grid.png)
![Metric block](../assets/screenshots/rich-deliverables/metric.png)

Use `action: "rich:dashboard"` for a strict dashboard composition. It requires
a title, at least two metric or status blocks, and a table or chart. The action
owns presentation metadata and normalizes the canvas to `wide` and density to
`compact`.
Use metric progress for bounded values. The text label and numeric ratio remain
visible on non-visual surfaces.

A metric can show a change like a Grafana Stat panel. Give a numeric `delta`
with `delta_unit` (`percent` or `value`) to get an arrow, a sign and a colour;
`delta_polarity: "lower_is_better"` turns the colours around for costs or
consumption. `delta_detail` adds a hover or tap explanation, which exports print
after the delta. `sparkline` adds a small trend line under the value:

```json
{
  "type": "metric",
  "label": "Nájezd za posledních 12 měsíců",
  "value": {"query": "SELECT km AS value, change_pct AS delta, detail AS delta_detail FROM last_12_months"},
  "unit": "km",
  "delta_unit": "percent",
  "delta_decimals": 1,
  "sparkline": {"query": "SELECT day AS x, odometer AS y FROM readings ORDER BY day"},
  "sparkline_time_bucket": {"interval": "1y", "aggregate": "last"}
}
```

| Field | Default | Meaning |
|---|---|---|
| `delta_unit` | none: plain text delta | `percent` reads 12.5 as 12.5 %; `value` formats the delta in the metric's unit. |
| `delta_polarity` | `higher_is_better` | `lower_is_better` makes down green; `neutral` keeps both directions grey. |
| `delta_decimals` | `value`: the metric's `decimals`; `percent`: automatic precision | Decimals of the typed delta. |
| `delta_detail` | none | Secondary text on hover or tap, printed after the delta in exports. |
| `sparkline` | none: off | `[{x, y}]` points or a query/bind with `x`, `y` columns. |
| `sparkline_time_bucket` | none | A chart `time_bucket` for the sparkline; x must be ISO dates. |

### Action, checklist, and incident checklist
Purpose: turn a finding into a concrete next step or track completion. An
incident checklist is intended for operational response.

![Action block](../assets/screenshots/rich-deliverables/action.png)
![Checklist block](../assets/screenshots/rich-deliverables/checklist.png)
![Incident checklist block](../assets/screenshots/rich-deliverables/incident_checklist.png)

### Key-value blocks
Purpose: list compact facts. `kv` and `key_value` are supported aliases; use
`key_value` in new payloads.

Use `variant: "summary"` for an ordered summary strip. The renderer controls
responsive and print layout. Optional item `tone` communicates semantic state;
do not provide columns or widths.

![KV block](../assets/screenshots/rich-deliverables/kv.png)
![Key-value block](../assets/screenshots/rich-deliverables/key_value.png)

Continue with [data, evidence, media, and utility blocks](rich-deliverable-blocks-data.md).
