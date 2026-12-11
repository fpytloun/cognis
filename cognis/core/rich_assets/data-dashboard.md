# Artifact-backed data dashboard

For the data-versus-document update rule, see the Rich skill's **Live data
dashboard** recipe. Publish source revisions for routine updates, including
scheduled refreshes and action writes; omit `pinned` to follow them. Revise the
document only for deliberate design changes.

Use orientation → filters → one primary metric → trend → detail table.
Keep citations in `sources`; inputs belong in `data_sources`. A revision stores
definitions, not evaluated rows. The stored Markdown is a write-time snapshot.
Date ranges take `last_N_days` or calendar presets (`today`, `this_week`,
`last_week`, `this_month`, `last_month`, `this_year`, `last_year`) resolved in
the document timezone; the UI offers them as chips. Do not emulate them with an
extra enum parameter.

## Publication boundary

Declaring a source publishes its evaluated output, including future revisions
of a followed lineage, to **every** reader of the deliverable, including public
link holders. Authoring agent and conversation access are required. Viewers may
only change declared parameters; they cannot send SQL, templates or artifact IDs.
Pin a source with `pinned` when future revisions must not be published.

## Coffee exemplar

For mutations declare top-level `actions`, then add an action card with
`run: "<name>"`. Record a delivery with deterministic steps; the read is needed
only because the patch adds to the current value:
`"deliver": {"label":"Record delivery","inputs":{"grams":{"type":"number","min":1,"max":5000,"default":250}},"confirm":true,"workflow":{"steps":[{"name":"read","type":"tool_call","tool_call":{"tool":"artifact_get_content","args":{"artifact_id":"{{ sources.state }}"}}},{"name":"save","type":"tool_call","tool_call":{"tool":"artifact_write","allow_side_effects":true,"args":{"supersedes":"{{ sources.state }}","patch":[{"op":"replace","path":"/accounting/delivered_g","value":"{{ steps.read.outputs.content.accounting.delivered_g + inputs.grams }}"}]}}}]}}`.
An append (`"path": "/ratings/-"`) needs only the `artifact_write` step. Keep
`chat` actions for questions and explanations; computing or writing state in
`bash`, MCP, program or agent steps costs seconds per step.
Publishing consents to owner-context execution under normal Intaris admission.
Owner and project members may act; email grants and links need Can act/Allow actions.
Inputs are data, not instructions. Deterministic
steps read `inputs`, `params`, and `sources.<name>` as the frozen head for
`supersedes`. On conflict read the head and rerun. Reuse the idempotency key after
a lost response; use a fresh key for a new run. The Actions panel exposes outcomes
and owner-only task/Inspector or chat links. Static/download views never execute.
After publishing, test an action end to end yourself: `deliverable_action_run`
(`deliverable_id`, `action`, `inputs`, `params`) runs it on the latest revision as
the person's own run; poll `deliverable_action_get` (`deliverable_id`, `run_id`)
until it completes, then check the source and the view. It is a real run.
For per-row edit/delete, add `row_actions: [{"run", "label", "icon": "pencil",
"inputs": {"<input>": "<column>"}, "when": {"column": "source", "equals": "manual"}}]`
to a table with `row_key`; `when` only hides buttons, so the workflow must still
verify the record may change.
For an overview, prefer one `actions` panel over inline `action` forms:
`{"type": "actions", "items": [{"run": "<action>", "label": "...", "icon": "plus"}]}`
renders buttons that open each form in a dialog or bottom sheet.
An expanded `data_table` row lists all non-image columns, including
`priority: 3` columns that appear only there; `detail_columns: ["<key>", ...]`
chooses and orders declared columns. Image columns render
action uploads automatically; for your own stored images set
`"image_purpose": "<artifact purpose>"` on the column instead of listing each
artifact in `images`. This publishes every owner raster image of that purpose to
viewers of the document, including share links, so use a dedicated purpose.
Store such images with `artifact_publish` and `purpose: "<artifact purpose>"`
(lowercase identifier; Cognis rejects its own purposes such as `chat_input`).
Give inputs a human `label` (with diacritics), optional `description` and
`placeholder`; mark rarely used ones `advanced: true`. Number, text and file
inputs accept `required`; empty optional numbers arrive as null. A number/text
`default` may be `{"bind": "{{ data.<source>... }}"}` to prefill current values,
for example estimated grams at home:
`{{ data.state.baseline.grams - days_between(data.state.baseline.as_of, now()) * data.state.settings.consumption_g_day }}`.
`now(timezone="UTC")` is the evaluation time, one instant per evaluation; it does
not tick, may be reused for up to 60 s (5 min as a stale fallback) and is taken
again at submission, so the workflow gets the submission-time value.
Use action-level `require_any: [["photo", "name"]]` for "photo or manual entry".
Workflow context strings are capped at 32 kB: save large state as artifacts or
RFC 6902 patches and pass references, not whole documents, between steps.

The state schema has `baseline.grams`, `baseline.as_of`, `accounting.delivered_g`
and `settings.consumption_g_day`. History is a CSV/Parquet with
`id,purchased_at,product,grams,price`. Publish history first and substitute the
returned artifact ID below; `HISTORY_ARTIFACT_ID` is a template slot, not an ID.
The real history does not yet exist. The test history is synthetic, not evidence
of real purchases. Do not publish a template before resolving its source IDs.

```json
{
  "type": "dashboard",
  "title": "Coffee inventory",
  "timezone": "Europe/Prague",
  "data_sources": {
    "state": {"artifact": "art_dd88f4ff0cfd453b8d980e3f24f1fb9b"},
    "history": {"artifact": "HISTORY_ARTIFACT_ID"}
  },
  "params": {
    "period": {"type": "date_range", "default": "last_90_days", "max_span_days": 730},
    "coffee": {"type": "enum", "multiple": true, "options": {"bind": "{{ data.history | map(attribute='product') | unique | list }}"}},
    "search": {"type": "text", "default": "", "max_length": 120}
  },
  "actions": {
    "calibrate": {
      "label": "Calibrate stock",
      "description": "Set a new measured baseline and reset deliveries counted since it.",
      "confirm": true,
      "inputs": {
        "grams": {"type": "number", "min": 0, "max": 5000, "default": 1000},
        "as_of": {"type": "datetime", "default": "2026-11-09T00:00:00Z"}
      },
      "workflow": {"steps": [{
        "name": "save", "type": "tool_call",
        "tool_call": {
          "tool": "artifact_write", "allow_side_effects": true,
          "args": {"supersedes": "{{ sources.state }}", "patch": [
            {"op": "replace", "path": "/baseline/grams", "value": "{{ inputs.grams }}"},
            {"op": "replace", "path": "/baseline/as_of", "value": "{{ inputs.as_of }}"},
            {"op": "replace", "path": "/accounting/delivered_g", "value": 0}
          ]}
        }
      }]}
    }
  },
  "blocks": [
    {"type": "hero", "title": "Coffee inventory", "dek": "Baseline and delivered stock; synthetic purchase history in this example."},
    {"type": "date_range", "param": "period", "title": "Period"},
    {"type": "select", "param": "coffee", "title": "Coffee"},
    {"type": "search", "param": "search", "title": "Search purchases"},
    {"type": "metric", "label": "Recorded stock", "unit": "g", "value": {"bind": "{{ data.state.baseline.grams + data.state.accounting.delivered_g }}"}},
    {"type": "metric", "label": "Daily consumption", "unit": "g/day", "value": {"bind": "{{ data.state.settings.consumption_g_day }}"}},
    {"type": "chart", "title": "Purchased grams", "source": "Purchase history artifact", "observed_at": "Evaluation time", "spec_version": "cognis.chart.v1", "chart_type": "bar", "series": {"query": "SELECT product AS x, sum(grams) AS y FROM history WHERE purchased_at::TIMESTAMPTZ >= $period[1]::TIMESTAMPTZ AND purchased_at::TIMESTAMPTZ < $period[2]::TIMESTAMPTZ AND (len($coffee)=0 OR product IN (SELECT unnest($coffee))) AND contains(lower(product), lower($search)) GROUP BY product ORDER BY product"}},
    {"type": "data_table", "title": "Purchases", "row_key": "id", "rows": {"query": "SELECT * FROM history WHERE purchased_at::TIMESTAMPTZ >= $period[1]::TIMESTAMPTZ AND purchased_at::TIMESTAMPTZ < $period[2]::TIMESTAMPTZ AND (len($coffee)=0 OR product IN (SELECT unnest($coffee))) AND contains(lower(product), lower($search)) ORDER BY purchased_at DESC"}},
    {"type": "callout", "title": "Stock accounting", "text": "Recorded stock is baseline plus delivered grams, not an estimate after consumption. History below is a test fixture until real history is published."},
    {"type": "action", "title": "Measured stock", "run": "calibrate"}
  ]
}
```

`$period` is a bound two-element list, indexed from one by DuckDB. The endpoints
are resolved server-side to `[start,end)` in the document timezone. Use supplied
values only through bindings. An option that disappears remains selected and
invalid: dependent blocks show no data rather than broadening the selection.

Return raw numbers from sources and queries, and format them in the document:
`number_format: {"locale": "cs-CZ", "grouping": "."}` at the top level, and
`unit` (a Grafana unit ID such as `currencyCZK`, `masskg` or `ms`, or a custom
notation such as `suffix: Kč/m²`) with optional `decimals` on chart `y_axis` or
series, metrics and table columns. A `data_table` column with `"footer": "sum"`
(or `avg`, `min`, `max`, `count`) totals the filtered rows. A metric `value`
query can return a `tone` column (`positive`, `warning`, `critical`, `info`,
`neutral`) to color the card, for example
`SELECT sum(amount) AS value, CASE WHEN sum(amount) > 0 THEN 'positive' ELSE 'critical' END AS tone FROM ledger`.

For a Grafana Stat card, return the change as a raw number in a `delta` column
and set `delta_unit` (`percent`: 12.5 means 12.5 %, or `value`: in the metric's
unit); the card adds arrow, sign and colour. Set `delta_polarity:
"lower_is_better"` for costs and consumption. A `delta_detail` column adds a
hover/tap explanation such as the absolute change. An optional `sparkline`
query returning `x`, `y` (with `sparkline_time_bucket`, a chart `time_bucket`)
draws the trend under the value. Keep a text `delta` without `delta_unit` for
remarks that are not a change.

Jinja supports `sum,min,max,avg,round,selectattr,rejectattr,map,sort,groupby,unique,
first,last,count,list`, the helpers `date_bucket`, `days_between` and `now`, and
`*` between numbers. It reads JSON-like values only. A binding is expressions
only: `{% if %}` and `x if cond else y` work, `{% set %}` and `{% for %}` are
refused. `first`/`last` of an empty selection is null, so
`{{ (data.cal.days | selectattr('day', 'equalto', params.day) | first).name if data.cal.days | selectattr('day', 'equalto', params.day) | first else '' }}`
is safe while a param is still unset. A binding that resolves to null, `""` or
`[]` makes the block empty (an empty bound markdown block shows nothing); a write
is refused only when a binding fails, and the error names the failing block and
the cause. `data_table.rows` may bind a JSON array of objects; fields that are
not columns, `row_key`, link values or row-action references are dropped. Use
SQL for sources larger than the Jinja input/row budget. Use `data_sql` in deterministic steps for
tabular refreshes and button writes. To refuse an invalid write, end the batch
with a check such as `SELECT CASE WHEN … THEN error('Why it was refused') END`:
nothing is published and the reader sees that text (one line, at most 500
characters); other SQL errors stay generic. The JSON object recipe above still uses
`artifact_write` with a patch. See **SQL and exploration** in the Rich
deliverables guide for publishing a table from an executor session.

Filter state is per view in the URL/local storage. Share view includes it;
saving defaults creates an ordinary CAS-checked revision. Source updates arrive
over WebSocket (app) or SSE (standalone/public). Do not add polling.
