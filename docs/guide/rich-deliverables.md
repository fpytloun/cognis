# Rich Deliverables

Rich deliverables are durable, structured Cognis outputs. They let an agent
author a deliberate presentation instead of flattening everything into a
Markdown response, while retaining an accessible Markdown fallback.

Use them for decision briefs, dashboards, research reports, comparisons,
incident summaries, timelines, and other outputs where hierarchy, evidence, or
visual structure improves understanding.

![A rich launch plan with metrics and a figure](../assets/screenshots/rich-overview.png)

![A chart in the same launch plan](../assets/screenshots/rich-chart-overview.png)

![A separate sandboxed HTML preview with an interactive audience control](../assets/screenshots/interactive-html.png)

The figures are fictional planning assumptions, not observed performance.

## Interactive maps

The `map` block shows places from a data source: family events, trips,
properties, or outings. Its required `points` binding or query returns rows
with a unique `id`, `lat`, and `lon`; both coordinates may be null for an
unlocated place. Optional `label`, `kind`, `detail`, and photo artifact ID
columns enrich the popup. At most 10,000 rows are accepted. `kinds` supplies
category labels, chart-hue colours and icons; `link` opens a declared text
parameter from a row column. An `image_purpose` grants the owner's matching
photos to every document reader.

Optional `add_action`, `move_action`, and `point_actions` use ordinary document
actions. Add and move must map both `lat` and `lon` to number inputs; every
input mapped to either coordinate must accept decimals and cover its full
geographic range. Add maps only these two
columns; move must also map the point's `id` to a text input and can map other row columns. The reader explicitly enters add
or move mode and confirms a form;
mapped values are untrusted and workflows must validate them. The viewer fits
the initial view to data and offers clustering, category filters and search.
Maps use Cognis-proxied, cached OpenStreetMap tiles, never direct third-party
browser requests; attribution is shown. Operators can set `COGNIS_MAP_TILE_URL`
or disable tiles with an empty value. Exports contain the authored Markdown
`fallback` or a static note, not map rows or a map image.

## Videos

The `video` block embeds a YouTube or Vimeo player. YouTube plays through the
privacy-enhanced `youtube-nocookie.com` player and Vimeo with `dnt=1`; the
viewer frames no other origin.

```json
{
  "type": "video",
  "title": "Video of the day",
  "video": {"bind": "{{ (data.cal.days | selectattr('day', 'equalto', params.day) | map(attribute='video_id') | list + [none]) | first }}"},
  "caption": "Brewed with a V60, 15 g to 250 g.",
  "start": 30,
  "aspect_ratio": "16:9"
}
```

`video` is a YouTube video ID or a YouTube or Vimeo URL (`watch?v=`,
`youtu.be`, `shorts`, `live`, `embed`, `vimeo.com/<id>` with an optional
unlisted hash, `player.vimeo.com/video/<id>`); a `t=` or `start=` in the URL
becomes the start. `video` and `caption` (Markdown) accept `{"bind": ...}` so the
video can follow a document param; an empty or null value shows a quiet
"No video." note, not an error. Optional `start` (seconds, overrides the URL),
`aspect_ratio` (`16:9` default, `4:3`, `1:1`, `9:16`, `21:9`) and a `media`
thumbnail image complete the block.

PDF, HTML, Markdown, channel and single-file exports never embed a player: they
show the title, the `media` thumbnail when given, a "Watch on YouTube" link and
the caption.

## Interactive calendars

The `calendar` block shows dated events from a data source in a month view and
an agenda of upcoming events: anniversaries, trips, deadlines or bookings. Its
required `events` binding or query returns at most 10,000 rows with a unique
`id`, a `YYYY-MM-DD` `date` and a `title`; optional columns are an inclusive
`end` (at most 366 days after `date`), `category`, `detail` and `repeat`.
`categories` supplies labels and chart-hue colours; `link` opens a declared
text parameter from a row column.

A row whose `repeat` is `yearly` (or that inherits the block's `repeat:
"yearly"`) appears every year on its day from the original date on, with its
number: the category's `anniversary` label such as `{n}. narozeniny`, or a
generic anniversary label. February 29 falls on February 28 in other years.

Optional `add_action` and `event_actions` use ordinary document actions.
`add_action` maps only `date` to text inputs with `max_length` of at least 10;
the reader enters add mode and clicks a day, and the form receives that day as
`YYYY-MM-DD`. Mapped values are untrusted and workflows must validate them.
Readers switch months, jump to today, filter categories and search titles; on
phones the month shows dots and a tapped day lists its events. Exports contain
the authored Markdown `fallback` or a static note, never event rows.

## Pages and tabs

Use `pages` for dashboards and microapps with separate working areas, such as
Overview, Studio and Insights. Do not use them for chapters of a report, a
proposal or a Pulse: put alternatives inside a document, such as options 1, 2
and 3, in `tabs` within a section and follow them with the comparison. A
non-dashboard document with `pages` still validates, and composition feedback
suggests tabs. A `dashboard` normally needs two metric/status blocks and a
table, data_table or chart; a micro app whose working area is a `custom` block
needs neither. A document has either `blocks` or `pages`,
never both. Supply 2–8 pages with unique identifiers (the same identifier style
as params/actions), a short title, optional viewer icon, and ordinary `blocks`:

```json
{
  "type": "dashboard",
  "title": "Studio",
  "pages": [
    {"id": "overview", "title": "Overview", "icon": "activity",
     "blocks": [{"type": "markdown", "content": "## Welcome\nStudio notes."}]},
    {"id": "data", "title": "Data",
     "blocks": [{"type": "markdown", "content": "## Ledger\nPurchase history."}]}
  ]
}
```

The document header (the first block of the first page when it is a hero,
dashboard section header or leading `# Title`, otherwise the title, lede and
badges) appears once above the page bar and does not change between pages. The
sticky page bar follows it and uses the surrounding surface. It supports arrow keys, Home and End. The current page is
in the URL fragment (`#data`), including shared view links and browser history.
Contents lists only that page's sections. `tabs` shows one panel at a time with
the same keyboard controls; its choice is retained in viewer memory. Accordion
behaviour is unchanged. Markdown, static HTML, PDF and text reads include all
pages and all tab panels, in authored order, with page titles as top-level
headings.

**Page-local filters.** Put controls only on the data page and reference their
params only from that page's queries/bindings. Other pages show neither filter
controls nor counts, and their unfiltered content does not change. Params remain
in one document-level namespace; they are not implicit global predicates:

```json
{
  "params": {"rated": {"type": "boolean", "default": false}},
  "pages": [
    {"id": "notes", "title": "Notes", "blocks": [
      {"type": "markdown", "content": "A stable introduction."}
    ]},
    {"id": "data", "title": "Data", "blocks": [
      {"type": "toggle", "title": "Rated only", "param": "rated"},
      {"type": "markdown", "content": {"bind": "Rated only: {{ params.rated }}"}}
    ]}
  ]
}
```

**Shared filters.** Repeat controls for the same param on the pages that need
them; their values stay synced. Only blocks referencing that param are affected.
On phones, **Filters**, its active count and **Save filters as defaults** cover
only controls authored on the current page. Saving leaves other defaults intact:

```json
{
  "params": {"rated": {"type": "boolean", "default": false}},
  "pages": [
    {"id": "purchases", "title": "Purchases", "blocks": [
      {"type": "toggle", "title": "Rated only", "param": "rated"}
    ]},
    {"id": "tastings", "title": "Tastings", "blocks": [
      {"type": "toggle", "title": "Rated only", "param": "rated"}
    ]}
  ]
}
```

Data sources, params and actions stay document-wide. The viewer evaluates and
renders only the shown page: opening a document loads that page's data, and
switching to another page loads its data then. A page that was already loaded
for the current filters opens again without evaluating anything. Changing a
filter reloads the shown page and every other page when it is shown next; a
source change revalidates every loaded page before it is reused. A later page's
response also carries the document header block. Static HTML, PDF, previews and
document chat evaluate the whole document. Block evaluation addresses include
page indices, for example `$.pages[1].blocks[0]`.

### Size limits

| Limit | Value |
|---|---|
| Blocks per page, nested blocks included (a document without `pages` is one page) | 80 |
| Blocks per document | 512 |
| SQL `query` definitions per page | 80 |
| SQL `query` definitions per document | 512 |
| Block nesting depth | 64 |
| Pages | 2–8 |
| Payload size | 1,000,000 bytes |
| Data sources / params | 16 / 24 |
| Actions / inputs per action | 128 / 24 |
| Buttons per `actions` panel | 12 |

The payload size counts compact UTF-8 JSON of an inline payload, and the file as
given for `payload_artifact` and drafts, so write large payloads as compact JSON.
One tool call carries at most 256,000 characters of arguments, so agents publish
larger payloads as a JSON file for `payload_artifact` or build them in a draft.
JSON nested deeper than 256 levels is rejected before validation.
Composition hints flag a page with more than 64 blocks and a dashboard with
more than 40 blocks and no pages.

A viewer page evaluates within the 5-second worker deadline and returns at most
2 MB of evaluated data, including the enum choices and bound defaults of every
declared action. Each distinct choice list counts once, however many actions
bind it; a run evaluates only its own action. Whole-document evaluation for exports, previews,
document chat, saved defaults and authoring checks gets 20 seconds and 2 MB per
page of the document. PDF rendering runs in a separate process with a 1.5 GiB
address-space ceiling, at most two at a time per controller and a 90-second
deadline that covers diagram rendering and waiting for a slot. No diagram starts
after the deadline, but a diagram already being drawn finishes first (each is
stopped after 15 seconds), so a timed-out export can answer up to 15 seconds
late. Preview rasterization runs in its own process, one at a time, with a
15-second deadline. A process that misses its deadline is killed and frees its
slot.

## Live artifact data

For dashboards, trackers, ledgers and KPI or report pages driven by bound data,
the deliverable is the frontend. Routine updates, including scheduled refreshes
and actions, supersede the current head of the backing data artifact in the same
lineage; do not
regenerate or supersede the deliverable. Omit `pinned` so it follows the latest
revision. Generators produce data, not the whole document on every refresh.
Revise the deliverable for deliberate design changes, such as layout, pages,
charts, queries, `chart_colors`, icon or accent. One-off reports, research,
narrative documents and snapshots intended to freeze a moment remain ordinary
whole deliverables. To freeze a snapshot with bindings, pin its sources or
materialize their values; pinning only the document does not freeze its data.
See the Rich skill's **Live data dashboard** recipe.

Open **Details** in the reader's More menu for **Data**, **Actions**, and **Live
status**. Data lists declared sources and linked images. Artifact readers can
open the files and see their revision and change time; everyone else sees only
names and formats. Live status shows evaluation time and failing block addresses,
and **Refresh now** reevaluates without changing the document. Signed-in readers
with access to every data source also see the underlying binding error.

Document owners and project members with write access can use **Source → View
source** to inspect and copy read-only Rich JSON. References to unreadable
artifacts are redacted. Share-link guests never receive source JSON or artifact
links. The Rich payload byte size is separate from the Markdown fallback size.

Rich payloads can declare `data_sources`, typed bounded `params`, and an IANA
`timezone`. `sources` remains the citation list. Source declarations follow an
artifact lineage unless `pinned` names an exact revision in that lineage.

Declaring a source publishes its evaluated output, including future followed
revisions, to **every reader of the deliverable**, including public-link holders.
The authoring agent and conversation must have source access. A viewer cannot
submit a new source, template or query: only stored definitions and declared
parameter values are accepted.

```json
{
  "data_sources": {
    "state": {"artifact": "art_dd88f4ff0cfd453b8d980e3f24f1fb9b"}
  },
  "params": {
    "period": {"type": "date_range", "default": "last_90_days", "max_span_days": 730}
  },
  "timezone": "Europe/Prague",
  "blocks": [
    {"type": "metric", "label": "Baseline grams",
     "value": {"bind": "{{ data.state.baseline.grams }}"}}
  ]
}
```

Bindable fields are metric `value`/`delta`/`tone`, chart `series`, table/data_table
`rows`, key_value `items`, status_grid `items`, and markdown `content`. Each takes
one literal, `{"bind":"…"}`, or `{"query":"…"}`; status_grid and markdown allow
bindings but not SQL. Chart axes, type and labels remain literal. A metric
`value` query that returns one row may also return `delta` and `tone` columns.
`tone` is `neutral`, `positive`, `warning`, `critical` or `info`, and colors the
value and the card accent. A NULL tone means neutral. A literal `delta` or `tone`
wins over a column. Number formatting (`number_format`, `unit`, `decimals`) and
column footers are described in [Rich Deliverable Data Blocks](rich-deliverable-blocks-data.md).

A binding is a Jinja expression: `{% if %}` and `x if cond else y` work,
`{% set %}`, `{% for %}` and `~` are refused. `first` and `last` of an empty
selection return null, so a lookup by a param that is still empty stays safe:

```text
{{ (data.cal.days | selectattr('day', 'equalto', params.day) | first).name if data.cal.days | selectattr('day', 'equalto', params.day) | first else '' }}
```

A binding that resolves to null, `""` or `[]` leaves its block empty (an empty
markdown block shows nothing). Writing a document is refused only when a binding
fails; the error lists each failing block with the cause, such as a forbidden
construct or an undefined value. `data_table.rows` may bind a JSON array of
objects as well as a query.

Bindings can call `date_bucket(value, unit, timezone)`,
`days_between(start, end)` and `now(timezone="UTC")`, and multiply numbers,
for example remaining stock since a measured baseline:

```text
{{ data.state.baseline.grams - days_between(data.state.baseline.as_of, now()) * data.state.settings.consumption_g_day }}
```

`now()` returns the evaluation time as an ISO 8601 string. The server takes it
once per evaluation, so every binding and date range preset of one evaluation
sees the same instant. A value that uses it does not tick: it changes only when
the document is evaluated again, for example on opening, a filter change, a new
source revision or a refresh. An evaluation with the same sources and filters can
be reused for up to 60 seconds, and when a later evaluation fails the last good
values, up to 5 minutes old, can be shown marked stale; `evaluated_at` gives the
time they were computed. Action submission evaluates again with its own time: a
bound default fills an omitted input from the submission time, and a selection
from bound options that are no longer offered is rejected. Multiplication accepts
only numbers (integers up to 2^53), never text or lists.

`select`, `segmented`, `date_range`, `toggle`, and `search` each name a declared
parameter with `param`. Supported parameter types are enum (single/multiple,
literal or bound options), date_range, bounded number, boolean, and bounded text.
Date ranges resolve on the server to `[start,end)` in the document timezone.
A date range value is an explicit `[start, end]` pair or a preset:
`last_N_days`, `today`, `this_week`, `last_week`, `this_month`, `last_month`,
`this_year` or `last_year`. Weeks start on Monday. `this_*` periods and
`last_N_days` end at the start of tomorrow; `last_*` periods cover the whole
previous calendar period. A preset is rejected when its longest possible span
(7 days for weeks, 31 for months, 366 for years) exceeds `max_span_days`. The
control is the shared Cognis time-range picker: a compact button with the
current range ("Last 365 days", "Tento měsíc"), previous/next arrows that shift
an explicit range by its length (whole months for month ranges), and a popover
(bottom sheet on phones) with a searchable list of quick ranges and an absolute
From/To range with a calendar. Quick ranges are the declared
`"presets": ["this_week", "this_month", "last_30_days"]`, or by default the
default preset followed by every calendar preset that fits `max_span_days`.
Labels follow the browser language (Czech or English). A selected quick range
stays relative, so the range moves with the calendar; applying dates or shifting
switches to an explicit range of document-timezone dates. The picker shows the
range inclusively (To is the last included day). Action inputs of type
`date_range` use the same picker.
Filters that sit together form one compact bar that wraps only when it does not
fit. A multiple enum is a dropdown with checkboxes (searchable above seven
options) whose button reads the selection, such as "Původ: Etiopie +2", with a
clear button. A single enum shows segmented buttons only for at most three short
options (either block type); otherwise it is the same dropdown. Multiple enum
action inputs use the dropdown too.
Disappearing options remain selected and invalid; dependent blocks show no data.
Filtering writes no revision. Owners can save current values as a new revision's
defaults. Share view includes current parameters.

On phones, open **Filters** to change a selection. Date endpoints share one row,
chips scroll within their control, and changed values have one **Save filters as
defaults** action. Revision history is inside the reader's **More** menu.
Bound content reserves loading space until evaluation completes; source bindings
and queries are not displayed as document content.

The app watches through its existing WebSocket. Standalone/public pages use SSE.
Source and definition changes refresh watching views without polling. A pinned
document revision still follows any unpinned sources it declares. Metrics tween,
charts update in place, and keyed table rows/cells animate; reduced motion is
respected. `data_table` adds sticky headers, sorting, formats and paging. Declare
a unique string/integer `row_key`.

For a wide `data_table`, set column-level `priority`: **1** appears on phone
and desktop, **2** on desktop only, and **3** in row detail only. Once any
priority is declared, omitted priorities mean **3**; declare at least one
priority **1** column. Phone layout applies below 640px of table width.
Column order is unchanged. Without priorities, existing tables retain all columns.
Use the **Details** chevron in the first cell to expand the row as a
label/value list: every declared column except images, the same on every
viewport. Set `"detail_columns": ["coffee", "stars", "bought"]` to choose and
order declared columns; to show a field only in the expanded row, declare it as
a column with `priority: 3`. Row fields that are not columns, `row_key`, link
values or row-action references are dropped before the table reaches a viewer,
so bound JSON records may carry more fields than the table uses. The chevron appears when columns are hidden, a cell is clipped, or
`detail_columns` is declared.

Columns of `table` and `data_table` size to their content. Short values
(names, licence plates, dates, numbers, codes) and every header stay on one
line at full width and are never truncated; a table wider than its space
scrolls sideways instead. Only free-text columns (a value of 40 or more
characters with spaces) may narrow: `data_table` clips those long values with
the full value on hover and in detail, `table` wraps them; shorter values in
the same column keep one line. Column hints override the content check:
`"wrap": true` wraps every value of the column over lines up to `max_width`
(default 40 characters), `"wrap": false` keeps it on one line at full width
and wins over `max_width`, and `"max_width": 8-120` caps the column width in
characters (longer text values clip or wrap; numbers keep their full width). When `detail_columns` leaves out a
clippable column, its full value is only available on hover.

While a table scrolls sideways, its first column stays frozen at the left edge
so the row label and the Details chevron remain visible; set
`"freeze_first_column": false` to scroll it away. The column does not freeze
when it is wider than half the width that the pinned row actions leave, for
example a long first column on a phone. `data_table` keeps its header row sticky in its scroll area
(`"sticky_header": false` disables it). A `table` grows with the document by
default; `"sticky_header": true` gives it its own scroll area with a sticky
header. Row actions stay pinned at the right edge, so they are reachable
without scrolling. Pinned row actions use an accessible compact icon
(a star for rating) rather than reserving space for a text link. An edge shadow indicates
additional horizontal scrolling, including on tables without priorities.

```json
{
  "type": "data_table",
  "row_key": "id",
  "columns": [
    {"key": "coffee", "label": "Coffee", "priority": 1},
    {"key": "label", "label": "Label", "format": "image", "priority": 1},
    {"key": "bought", "label": "Bought", "priority": 2},
    {"key": "stars", "label": "Rating", "priority": 2},
    {"key": "needs_review", "label": "Needs review", "format": "flag", "priority": 3}
  ],
  "rows": [{"id": "bag-1", "coffee": "Alpha", "label": null, "bought": "2026-11-16", "stars": 4, "needs_review": true}]
}
```

Boolean values display a check or dash with an accessible yes/no label.
`"format": "flag"` displays true as a **Review** pill and false as a dash.
Image thumbnails use the text-row height, including when other rows have no image.

`GET /api/v1/deliverables/{id}/data` authorizes before cache/ETag handling and
evaluates one immutable source vector. `page=<id>` limits a `pages` document to
that page and its header block, with its own ETag; an unknown page returns 422
`invalid_page`. Without `page` the whole document is evaluated. Share links
accept the same parameter. Empty results are valid. Failed blocks
may display last-good data for at most five minutes, labelled stale with source
time; source deletion/access loss clears it. Failed/stale responses never return
304. Definitions are the only persisted Rich payload. Markdown is a write-time
snapshot; HTML/PDF exports evaluate current data and bypass shared export caches.

To refresh an uploaded source through the HTTP API, send the file to
`POST /api/v1/library/artifacts/upload` with `supersedes` set to its exact current
artifact ID. This accepts binary sources too, preserves the MIME type and document
lineage, and rejects stale or foreign targets. Existing readers then receive the
same live revision event as for a tool-authored update.

### SQL and exploration

Use `data_sql` to explore tabular artifacts and update live dashboard sources.
Use `$name` parameters, never SQL interpolation. `artifact_read` with `query`
is the same SELECT path with the artifact named `data`. For DuckDB and SQLite,
address each table as `alias.table`. Reads return bounded rows and `truncated`.

For a refresh or tabular button action, run `data_sql` in a deterministic
`tool_call` step. Map each alias to any source revision or lineage ID; SQL starts
at the current head. Supply `commit` to publish and `expected` to guard a
read-modify-write. A batch publishes one new revision per changed
source or none on conflict. `rebase=true` retries against current heads once.
A batch may write to one DuckDB or SQLite file plus flat-file sources. CSV loads
as text and quoting/dialect may normalize. JSON must be an array of objects and
formatting and key order may normalize. Use `artifact_write` with a patch for a
JSON object. Prefer DuckDB or Parquet for frequently written data.

A statement can refuse a change with DuckDB's `error()`, for example
`SELECT CASE WHEN … THEN error('Osoba už má vlastního otce.') END`. The batch
then publishes nothing and returns code `sql_user_error` with that text as
`message`, reduced to one line without control or format characters and to at
most 500 characters. A failed action run shows the text as written to everyone
who can see the run, including link visitors, so include only what they may
read. Only a call to `error` by its plain name counts, also inside stored views
and macros.

`current_actor()` returns who runs the batch: the agent ID for an agent's call,
or `user:<email>` for a document action and for an edit a reader asks for in
document chat. Cognis sets
it for every batch; neither call arguments nor a macro of the same name in a
source can change it, and a batch cannot create or replace macros. Store it in
an `updated_by` column, or compare against it in checks.

A DuckDB source can enforce its own rules with a view named `cognis_guard` that
returns a `problem` column. After the batch's statements run and before anything
is published, Cognis reads the guard of every DuckDB source the batch wrote. When
the view returns a row, the batch publishes nothing and returns
`sql_user_error` with that row's `problem` as `message`, bounded like `error()`.
Without the view nothing changes. For example:

```sql
CREATE VIEW cognis_guard AS
SELECT 'Item ' || id || ' can only be closed by its owner.' AS problem
FROM items
WHERE state = 'done' AND updated_by = current_actor() AND owner <> current_actor();
```

Create the guard with a `data_sql` batch that writes the source, for example
`CREATE OR REPLACE VIEW j.cognis_guard AS …`, or ship it in the file you
publish (a file built outside Cognis needs a placeholder
`CREATE TEMP MACRO current_actor() AS ''` before the view, because DuckDB binds
a view's functions when the view is created). Cognis reads the guard as it
stands after the batch, so a batch that creates, replaces or drops
`cognis_guard` is checked against its new definition, and anyone who can write
the source can change its guard. A guard that cannot be read, for example
without a `problem` column or after a batch renamed a column it uses, fails the
batch with `sql_invalid_guard`; replace the guard in the same batch as such a
migration.

A batch that writes an attached DuckDB or SQLite source can also change its
schema, naming every object through the source alias: `CREATE [OR REPLACE]
TABLE|VIEW j.name` (also `CREATE TABLE … AS SELECT` and `IF NOT EXISTS`),
`DROP TABLE|VIEW [IF EXISTS] j.name`, and `ALTER TABLE j.name ADD|DROP|RENAME
COLUMN` or `RENAME TO`. Each such statement publishes a new revision with
`commit`, together with the batch's other changes, so a migration that creates a
table, copies the rows, drops the old one and renames a column is one revision.
Inside a view name tables without the alias (`FROM items`, not `FROM j.items`),
because the next call can attach the source under another alias. Read-only
sources, objects outside the written source, names starting with `__cognis_`,
macros and `CASCADE` stay refused with `sql_disallowed_statement` or
`sql_read_only_source`.

Every other DuckDB failure returns `sql_invalid_statement` with the DuckDB
`error_class` and the zero-based `statement_index` of the failing statement in
the batch. A batch that does not parse also returns DuckDB's parser message,
which quotes only the submitted SQL. The common binding mistakes (an unknown
column, table, function or type, a column missing from `GROUP BY`, a wrong
number of inserted values) return DuckDB's summary line when every name in it
appears in the failing statement. All other errors withhold DuckDB's text,
because it can contain source values, file paths, parameter values or names
that DuckDB took from rows, such as the first line of a CSV without a header.
Messages are at most 1000 characters. Invalid arguments return
`sql_invalid_arguments` with the `argument` and the reason in `message`.

To create a new DuckDB artifact, send `CREATE TABLE` and `INSERT` statements with
`save_as: {"format": "duckdb"}`, with or without sources. When `sql` is not a
single `SELECT`, `save_as` publishes every table the call created, with its
constraints; temporary tables and sources are not included. In an executor
session, run the statements first; `save_as` without `sql` then publishes every
table the session created. `save_as.table` saves one session table and a single
`SELECT` saves its result, as a table named `data`.

Artifact-only calls run in the controller pool without external access, on one
thread with a 512 MB DuckDB buffer budget and 64 MB of spill space; dashboard
queries get the same budget. A statement over it fails with
`evaluation_memory_limit`. The budget follows the query plan as well as the
data. In plans measured with DuckDB 1.4.3, each hash-join build input kept up to
about 8 MiB until the statement ended, even for a few rows, and each `UNION ALL`
branch inside an `IN` or `NOT IN` subquery was one such input, so a view of
about 50 of these checks over a 4 MB file reserved roughly 400 MB. For
large, local, or external datasets, open an executor session, then use `save_as`
to publish a Parquet or DuckDB dataset for a dashboard to bind. Sessions support
signed extensions through the executor, expire after 30 minutes idle, and do
not survive executor restart. Local source files are never publication targets.

The controller image bundles the signed SQLite extension for the pinned engine.
For local development, install that extension before starting the controller.
`COGNIS_DUCKDB_EXTENSION_DIRECTORY` can select a prepared extension directory;
controller jobs never install or download extensions.

See the Rich skill's `data-dashboard.md` for the coffee dashboard recipe and its
explicit synthetic history requirement.

For reproducible browser acceptance, run
`uv run python tests/e2e/rich_coffee_server.py` in an isolated checkout. It binds
only localhost:8274, creates disposable metadata/storage/signing keys, and serves
the real data, export, WebSocket and SSE routes. Its purchase history and default
state are explicit fixtures in `tests/e2e/golden/coffee-*`.
`COGNIS_RICH_COFFEE_STATE_PATH` may point to a locally saved real state revision.
Then run:

```bash
make validate COMMAND='bash -c "cd ui && COGNIS_E2E_URL=http://127.0.0.1:8274 COGNIS_RICH_LIVE_FIXTURE_URL=http://127.0.0.1:8274/fixture npx playwright test e2e/rich-live-data.spec.ts --project=chromium --workers=1 --retries=0"'
```

Stop the fixture process afterward. Never point its mutation fixture or this
test at production.

## Actions

Declare an `actions` map and reference an action with `run` on an action card.
Each definition has exactly one target: a workflow ID, inline workflow steps, or
a `chat` message. A chat action runs in its own conversation for each person,
document and action; use it for questions and explanations. For changes, use a
workflow. For example, this action records a measured stock level in one step:

```json
{
  "data_sources": {"state": {"artifact": "art_dd88f4ff0cfd453b8d980e3f24f1fb9b"}},
  "actions": {
    "calibrate": {
      "label": "Calibrate stock",
      "inputs": {
        "grams": {"type": "number", "min": 0, "max": 5000, "default": 0}
      },
      "confirm": true,
      "workflow": {"steps": [{
        "name": "save", "type": "tool_call",
        "tool_call": {
          "tool": "artifact_write", "allow_side_effects": true,
          "args": {"supersedes": "{{ sources.state }}", "patch": [
            {"op": "replace", "path": "/baseline/grams", "value": "{{ inputs.grams }}"}
          ]}
        }
      }]}
    }
  },
  "blocks": [{"type": "action", "title": "Stock", "run": "calibrate"}]
}
```

Publishing grants consent to execute the stored action in the owner's context,
including their agent, executor and artifact access. Inputs are untrusted data,
not authority to choose tools or credentials. Deterministic workflow steps can
use `inputs`, current `params`, and `sources.<name>` as the frozen revision base
for `supersedes`. A stale write fails; read the current head and rerun explicitly.

Each step adds latency. A deterministic `artifact_write` with a JSON Patch, and
arithmetic in its Jinja arguments, takes about 1.5-2 seconds. A `bash`, MCP,
skill or `program` step takes several seconds, and an agent or chat step longer.
Add an `artifact_get_content` step only when the patch needs current values; an
append to `/-` does not. Repeated runs by the same person on the same document
usually reuse one step session and wait briefly for an earlier run, but a run can
still overlap another, so keep writes CAS-checked with `supersedes`.

An `action` block shows its form inline. To keep an overview compact, use an
`actions` panel instead: one button per action that opens the form in a dialog
(bottom sheet on phones). The status badge stays next to the button and opens
the run. PDF and static exports list the actions without controls.

```json
{"type": "actions", "title": "Akce", "items": [
  {"run": "add_coffee", "label": "Koupil jsem kávu", "icon": "plus"},
  {"run": "calibrate"}
]}
```

`items` holds 1–12 declared actions; `label` (default: the action's label) and
`icon` (`pencil`, `trash`, `play`, `check`, `plus`, `copy`, `archive`) are optional.

Owners can act; project members can comment and act by default. Email recipients
need **Can act**. Link visitors need **Allow actions**, even when signed in or
when they own the document. A link grants no access to backing artifacts.
Downloaded offline HTML does not run actions.

Open **⋯ → Actions** to run an action or inspect live run status and history in chat, Library, fullscreen
or shared viewers. Owners see every run and links
to its task, Inspector or chat; other callers see only their runs. Workflow runs
use the separate `actions` lane and do not appear in ordinary task lists or the
board. Retrying the same submission returns the original run. Rate-limited
submissions report when to try again.

### One-click actions in custom views

By default the viewer asks the reader to confirm every run a custom view
requests. `"confirm_in_view": false` on an action removes that dialog: a click
or key press inside the view runs the action at once. This applies to **every
person who may act on the document**, including link visitors with **Allow
actions**, so use it only for low-risk, easily reversed changes such as marking
a day or toggling a flag. Permissions, Intaris, rate limits and the run audit
still apply, and a request without a gesture inside the view is still refused.
Action cards and panels keep their own `confirm` setting.

Admission protects one-click actions from repeated runs. A request is identical
to an earlier run of the same person when the action, inputs and evaluated
params are equal. An identical request then:

- joins a queued or running identical run instead of starting another;
- joins an identical run admitted in the last 5 seconds, whatever its outcome.

Outside those cases, a click starts a new run by default. Set `"idempotent":
true` on a one-click workflow action to let it reuse its latest completed run.
Use this only when repeating the same request should have no further effect,
such as setting a flag to a specific value. Do not use it to toggle a flag,
append a row, or increment a count. Chat actions never reuse a completed run.

Reuse requires matching inputs, evaluated params, and the same workflow
definition that the completed task ran. A revision of the document or its
data sources created since 5 seconds before that task was admitted also
prevents reuse, except for the document revision it ran on and revisions its
own steps wrote.

The run response then carries `joined`: `in_flight`, `debounced` or `unchanged`
with the earlier run's ID and status, and no new run, task or revision exists.
This applies to every request for a one-click action, from the view, an action
card or `deliverable_action_run`. A joined answer is not recorded under the
request's idempotency key: a retry of the same key is decided again, like another
click.
Any other target state the workflow can check (a row that already has the
value, for example) is the workflow's own job; let it finish without writing.
An input with `"default": "now"` changes on every request, so such an action is
never skipped. Requests of different people are not joined; concurrent writes
stay CAS-checked with `supersedes`.

Agents run actions with `deliverable_action_run` (`deliverable_id`, `action`,
optional `inputs`, `params` and `idempotency_key`) and follow a run with
`deliverable_action_get` (`deliverable_id`, `run_id`). The agent needs write
access to the document, the run uses the latest revision and is recorded as the
person's own run, like a click on its button, and Intaris evaluates every run
before it starts. Use it to test an action end to end after publishing, or to
operate a micro app on the person's request. File inputs are not supported.

### Action input presentation

Action cards, the Actions panel and row forms share the same controls. Without
a `label`, input names become human-readable labels, such as `stars` →
**Stars**. Every input accepts optional presentation fields:

- `label` (up to 120 characters) replaces the derived label, for example
  `"label": "Cena (Kč)"` for an input named `cena_kc`.
- `description` (up to 500 characters) adds help text below the control.
- `placeholder` (number and text inputs) shows an example value.
- `advanced: true` moves the input into a collapsed **More options** section.
  It opens automatically when one of its fields needs attention. Advanced
  inputs must be optional or have a default.

Number inputs are required unless they declare `"required": false`. An empty
optional number reaches the workflow as `null`, never as `0`. Text inputs may be
empty unless they declare `"required": true`.

Use `"integer": true` on a number input to require whole bounds, default and
submitted values. Whole floats reach the workflow as integers. Stars imply it.

Number and text defaults can be bound to the document's data sources, using the
same context as bound enum options:

```json
"grams": {"type": "number", "min": 0, "max": 5000,
          "default": {"bind": "{{ data.stock.grams_at_home }}"}}
```

The form prefills the evaluated value when the data loads and keeps a value the
person already edited. When the binding fails, returns the wrong type or falls
outside the input's bounds, the field opens empty instead of guessing. A
submission that omits the input uses the binding evaluated at admission. Star
ratings require a literal default.

To require at least one of several inputs, declare groups on the action:

```json
"require_any": [["label_photo", "name"]]
```

Each group lists 2 to 8 number, text or file inputs. The server rejects a run
where every input of a group is empty (blank text, no files or no number) with
"Provide at least one of: …", using the input labels. The form shows the same
message before uploading anything. Combined with optional inputs and the
advanced section, one action can offer "upload a label photo or fill in the
details manually".

Small integer
ranges with integer defaults and at most ten choices use segments (up to five
choices) or a select. Single-value enums use segments for up to five options
and a select for larger sets; multiple-value enums use a multiple select.

Datetime inputs accept a fixed ISO datetime with an explicit timezone, or
`"as_of": {"type": "datetime", "default": "now"}`. The browser resolves `now`
when the form opens and displays the user's current local time. It submits
an ISO datetime with a timezone; the server still rejects timezone-free values
and the literal `now`. Input names use sentence case: `as_of` becomes **As of**.

For a clickable star rating, declare the presentation on the number input:

```json
"stars": {"type": "number", "min": 1, "max": 5, "default": 3, "display": "stars"}
```

Stars require `min: 1`, an integer `max` from 1 to 10, and an integer default
within those bounds. They support pointer preview, arrow-key navigation and
screen-reader labels. Row forms prefill the current rating from the matching
row column. The server requires a whole rating.
Submitting disables the controls until admission finishes. The submitted values
show at once as pending: a row action puts them on its row (inputs map to row
columns with the same key) with a **Saving…** marker, and a form or card action
shows **Saving…** or **Running…**. **Saved** or **Done** appears only after the
run is `completed` and a data load that started afterwards has arrived. A failed
run reverts the row and shows its error with a refresh hint. Pending state is
not persisted, so a reload shows server state. Chat actions show
**Question sent · Running…**.

### Table row actions

On a `table` or `data_table`, declare a `row_key` column and
`"row_action": {"run": "rate", "input": "purchase"}`. Each row shows the
compact action trigger in a right-pinned Actions column, with that row's key
supplied to `purchase`. Other inputs open in a desktop popover or phone bottom
sheet and prefill from row columns with matching input keys, falling back to
declared defaults. Actions without other inputs run directly. The target input must
be declared as text, number or a single-value enum. Prefer an enum bound to
your source IDs when membership matters.

For edit or delete buttons, declare `row_actions` (up to 8) on the same block.
Each one renders an icon button per row that opens the action's normal form,
with inputs prefilled from row columns:

```json
"row_actions": [{
  "run": "edit_purchase", "label": "Upravit", "icon": "pencil",
  "inputs": {"kava": "bag", "nazev": "coffee", "gramy": "grams", "cena_kc": "price"},
  "when": {"column": "source", "equals": "manual"}
}]
```

`inputs` maps declared number, text, boolean, enum or `image_crop` action
inputs to row columns; file, date range and datetime inputs cannot be prefilled
from a row.
The person can edit every prefilled value; labels, help, advanced sections,
`required` and `require_any` work as in any action form. A cell that does not
fit the input (text in a number input, a value that is not one of the enum
options) or is empty leaves the input at its declared default. `icon` is one of `pencil`, `trash`, `play`, `check`, `plus`,
`copy` or `archive`; `label` names the button (the form keeps the action's
label). `when` shows the button only on rows where `column` equals a string,
number or boolean, or matches one value of `"in": [...]`, compared exactly.
`when` only controls visibility. The submitted values are ordinary untrusted
inputs, so the workflow must check that the record may change (for example
that it is still a manual entry) and keep its write targets fixed. `row_action`
and `row_actions` can be combined. PDF exports and static previews omit both.

Row keys are untrusted values, not document references or JSON Patch paths.
The server validates them through normal action admission, including bounds
and enum options. Workflows must keep write targets and patch paths fixed and
put caller values in data fields. Permissions, confirmations, idempotency,
audit and live run updates are identical to action cards.

### File inputs

Use `"photo": {"type": "file", "accept": ["image/*"], "max_bytes": 10485760,
"max_files": 1}` in an action's `inputs`. `accept` contains MIME types or
`type/*` patterns (empty means any type); limits are enforced by the server.
File inputs are required unless they declare `"required": false`; an optional
file input without files reaches the workflow as an empty list.
Each file is capped at 20 MiB, or 5 MiB through a public share link. `max_files`
defaults to one and cannot exceed ten. Image bytes must match their declared
type; unsupported image formats report an error. Photos from iPhones are
accepted as they come: a JPEG with an HDR gain map (MPF) counts as JPEG, and a
HEIC/HEIF photo is converted to JPEG on upload (rotation applied, EXIF and
location dropped, colour profile kept) whenever the input accepts `image/jpeg`,
explicitly or through `image/*`. The workflow then receives a `.jpg` file with
`mime_type` `image/jpeg`. Image and document inputs that do not accept JPEG
reject HEIC; an input that accepts `application/octet-stream` stores it as an
opaque file, unchanged, like any other bytes.

The form supports selection, drop, camera capture, image previews and upload
progress. Uploads use the same temporary attachment storage as chat. The server
binds them to the caller, action, input, revision and submission key. Admission
atomically adopts them into the document owner's context and records the file
references beside the caller identity in the run audit. No separate file-sharing
permission is added: public callers still require **Allow actions**. File-action
controls are hidden from public readers when actions are not allowed.

Workflow inputs contain a list of `{artifact_id, filename, mime_type, size_bytes}`
references, even for a single file. For example, use
`{{ inputs.photo[0].artifact_id }}` with `artifact_read`. Content and metadata
remain untrusted caller input. Workflow steps running as another agent receive
the normal input grant for files admitted to that run, not for unrelated IDs in
caller text. The run panel shows image thumbnails or file links.
Uploads and submissions share the action's rate bucket; retrying a completed
upload or admitted submission with the same key reuses its artifact/run.

### Image crop inputs

An `image_crop` input lets the reader choose a square part of a row's photo,
for example the avatar crop of a profile photo:

```json
"inputs": {
  "media": {"type": "text", "max_length": 64, "required": true},
  "crop": {"type": "image_crop", "label": "Výřez"}
}
```

A row action maps it to the row's photo column (an `art_…` artifact ID), for
example `"inputs": {"media": "id", "crop": "photo"}`. The form shows that
photo in a square frame; the reader drags it, zooms with the wheel, a pinch,
the slider or `+`/`-`, and moves it with the arrow keys. The frame starts from
the row's `<column>_crop` (here `photo_crop`), else the largest square a
little above the centre. The photo must be one the reader may load (the
block's `image_purpose` grant). The workflow receives `[x1, y1, x2, y2]`:
the top left and bottom right corners in percent of the photo's width and
height (0-100, hundredths), the same shape Gramps stores in a media
reference's region. An `image_crop` input is required unless it declares
`"required": false` (then it is null without a photo). The server accepts
only four numbers from 0 to 100 with `x1 < x2` and `y1 < y2`; it does not
check that the crop is square or which photo it belongs to, so the workflow
keeps the photo from its own mapped input.

## Custom blocks

A `custom` block holds HTML, CSS and JavaScript that the agent writes for a
visualization or interaction no other block provides: a calculator, a
simulator, a bespoke chart or a guided picker. It is not a way to restyle
content an existing block already shows; built-in blocks follow the reader's
theme and appear in every export, while a custom block shows only its fallback
outside the live viewer.

```json
{
  "type": "custom",
  "title": "Brew-ratio planner",
  "source": "<div id=app></div><script>cognis.on('data', d => …)</script>",
  "height": 520,
  "libraries": ["chartjs"],
  "data": {"stock": {"bind": "{{ data.state.grams }}"},
           "days": {"query": "SELECT day, sum(grams) AS grams FROM brews GROUP BY day"}},
  "params": ["process"],
  "actions": ["log_brew"],
  "links": ["kofio.cz", "youtube.com"],
  "fallback": "Brew-ratio planner. Open the live document to use it."
}
```

`source` is inline (64 KiB at most); `source_artifact` instead names the exact
revision of a published `text/html` artifact (1 MiB at most) that the authoring
agent and conversation can access. Set `height` (the frame then follows its
content), `aspect_ratio` such as `16:9`, or `fill` for the single block of a
`pages` page that should use the viewport below the page bar. A document holds
at most eight custom blocks; composition hints flag a missing fallback or size
and more than two custom blocks.

**Assets.** Images and fonts are referenced, not inlined: `"assets": {"logo":
"art_…", "brand": "art_…"}` names exact revisions of published PNG, JPEG, GIF,
WebP, AVIF or SVG images and WOFF2 fonts (recognized from their bytes), at most
1 MiB each, 4 MiB per block and 32 names. They are authorized like
`data_sources`: for the authoring agent and conversation on every read, so
anyone who may read the document, link readers included, gets them, and a new
revision keeps the references. The viewer fetches each one as JSON
(`/custom-assets/{artifact_id}` next to `/custom-sources/`) and hands it to the
view before its source runs: `cognis.assets.<name>` is a `data:` URL, the CSS
custom property `--cognis-asset-<name>` holds its `url(…)`, and every font is
available as `font-family: <name>`. Exports show the fallback, so they need no
assets.

**What the view can use.** The script gets `window.cognis`:

| Member | Purpose |
|---|---|
| `data`, `on('data', fn)` | The evaluated `data` definitions, with live updates |
| `params`, `on('params', fn)`, `setParam(name, value)`, `setParams({...})` | Declared params; setting one filters every block that uses it |
| `actions`, `canAct`, `runAction(name, inputs)`, `on('action', fn)` | Declared actions and their run status |
| `theme`, `on('theme', fn)` | Light/dark mode and `--cognis-*` CSS variables |
| `status`, `on('status', fn)` | Evaluation status and error of the block's data |
| `resize(height)` | A fixed height instead of following the content |
| `openLink(url)` | Open an http(s) URL on a host declared in `links` in a new tab |

`data` uses the same evaluator, sources, params and stale/last-good rules as
other bound blocks, capped at 1 MiB per block; while a reload is pending or has
failed, the view keeps its last data and `status` says why. A param value is
checked as evaluation checks it (type, options, bounds; a date range is a preset
that fits the declared span or two ISO instants with an offset, counted in
calendar days of the document's time zone) before the live controller
re-evaluates the document.

`runAction` needs a click or key press inside the view and handles at most one
request per gesture. It rejects undeclared actions and inputs outside their
declared types; a date range input from a view must be two absolute instants.
Because the view draws its own buttons, the viewer then asks the reader to
confirm every run in its own dialog. The dialog names the action and shows every
input and every param exactly as they will be submitted, with date presets
resolved to the interval the server evaluated. A run needs a successful
evaluation of the document's params, so it is refused while the data is
unavailable, and it is refused if the params or the action change while the
dialog is open. A confirmed run goes through the same admission as an action
card: permissions, **Allow actions** on public links, idempotency, rate limits
and the run audit. The view then gets the run's outcome and the text of a
document `error()` check that refused it, but no server diagnostics; those stay
in the status line below the view. File inputs are not
available to custom views.

`openLink(url)` opens a link in a new browser tab, without opener or referrer.
The block declares the hosts in `links` (at most 16 lowercase host names such as
`kofio.cz`; each also covers its subdomains, so `youtube.com` covers
`www.youtube.com`). The URL must be `http` or `https` without credentials, and
like `runAction` it needs a click or key press inside the view, opening at most
one tab per gesture. An undeclared host or a call without a gesture is refused
with an error the view can show. The view's own links and `window.open` stay
blocked.

`libraries` loads Chart.js 4 (`chartjs`) or d3 7 (`d3`) from the Cognis origin
with a pinned integrity hash. Chart.js already draws the built-in charts; d3
covers scales, shapes and layouts for bespoke SVG. Nothing else loads, but
agents can inline their own code.

**Sandbox.** The viewer loads a static Cognis page,
`/api/v1/deliverables/custom-frame`, in an iframe with `sandbox="allow-scripts"`
and no `allow-same-origin`, so it has an opaque origin. Its CSP has
`connect-src 'none'`, `default-src 'none'`, only inline scripts and styles,
`data:`/`blob:` images and fonts, and no forms, frames, workers or plugins.
The block itself runs in a nested `srcdoc` frame of that page, which inherits
the policy; the outer page refuses any navigation the block attempts, and the
viewer then closes the view. The view cannot read the viewer's DOM, cookies,
storage or session, and it never receives tokens, artifact IDs, URLs,
workflow definitions or the data of other blocks. The viewer severs its own
`opener`, so the view has no window outside Cognis to post to, and it accepts
only messages from its own frame with exact fields, plain JSON under 64 KiB and
at most 60 messages per second. A revision that changes a view's code or grants
gets a new frame, and so does every followed revision of the document. Content
Security Policy does not stop WebRTC connection setup in Chromium or WebKit, so
the view starts without the WebRTC interfaces, and the frames that could restore
them are refused. The author of a custom block is still responsible for its
code: declare only the data the view needs. A view that loops can
slow the page that shows it.

**Background.** The view's `html` and `body` are transparent by default in light
and dark, so a block blends with the document and rounded cards show the
document behind their corners. A view that needs an opaque background sets it
itself, for example `html { background: var(--cognis-surface) }`. The nested
frame's `color-scheme` follows the document theme, because a browser paints an
opaque backdrop behind an iframe whose scheme differs from its document's.

**Testing a view.** `artifact_read(rendered=true)` shows only the fallback. An
agent with write access to a published document calls `deliverable_custom_preview`
(`deliverable_id`, optional `block` index in document order, `params` and `theme`
`light` or `dark`). It writes a self-contained `text/html` artifact in the
document's project (a private document's preview stays private; from work shared
with another project the call is refused with `project_mismatch`). A preview is a
snapshot of the data: it does not follow the chat or the document when either
later moves to another project, so delete it with `artifact_delete` when you are
done. The page runs
the block in a nested sandboxed frame, as the viewer does, with the same
`window.cognis` runtime, the block's data and action choices evaluated for the
person with those params, its libraries and its source. Open
`artifact_get_url(mode="view")` with `&raw=1` appended in the executor browser,
so the preview is the top page, and screenshot it or click through it. The page
itself stands in for the viewer: `setParams`, `runAction` and `openLink` get the
viewer's answers for declared names, a gesture and `canAct`, but nothing runs,
data is not re-evaluated and no tab opens. Input and param values are not
checked there; the viewer and `deliverable_action_run` check them.
`window.__cognisPreview` exposes `requests` (each with `activated`, whether a
gesture was active), `errors`, `height` and `state`, and `finishRun(run_id,
status)` and `setState({...})` to try the run outcome, loading and error states.
Theme colours approximate the viewer's defaults, and the page's CSP has no
`unsafe-eval`. Run real actions with `deliverable_action_run`.

**Exports.** PDF, HTML, Markdown, channel fallbacks and the single-file HTML
export never run custom code: they show the block's title, its `media` image and
its `fallback` Markdown, or "Interactive view. Open the live document to use
it." The single-file export has no data endpoint and no Cognis origin to frame,
so a frozen copy would show stale data and could not run actions.

## Family tree

`family_tree`, `person_profile`, `person_grid` and `photo_grid` turn a live
document into a family-tree app: a pan-and-zoom tree of photo cards around one
person, a person card with photo, life events, family, photos, notes and sources
that opens on click (side panel on wide screens, sheet on phones), searchable
people and a photo wall with a lightbox. Rows come from ordinary bind/query
definitions over the document's data sources; photos are artifact IDs granted to
readers by the blocks' `image_purpose`, like image columns. A person card can
also list documents (PDFs and scans with a first-page preview, open and
download), granted by the profile's own `document_purpose`. The tree's `home`
query opens each reader on their own person: in that query only, `$viewer_email`
is the signed-in reader's email (empty for link readers), so the family keeps the
account-to-person mapping in its own data and readers receive only their own
row. The tree draws partners as couples with the children under their own
couple, siblings apart under their parents, and half siblings under their own
couple. A `parents` row can carry `relation` (`birth`, `adopted`, `step`,
`foster`, `unknown`; missing means birth): the birth parents continue the line of
ancestors, other parents stand beside them with a dashed, labelled line.
Any row with a `photo` can carry `photo_crop` (`[x1, y1, x2, y2]` in percent
of the photo): avatars in the tree, the person grid, the profile header and the
relatives list then show only that part. An `image_crop` action input lets a
reader choose such a crop (see Image crop inputs).
Exports never contain the family rows or photos these blocks show. `transient` params (the focused and the opened
person) stay in the URL but not in remembered filters. A `data_table` column
with `link: {param, value}` opens a person from any table. `language` (`cs` or
`en`) sets the labels these blocks write. The full contract, row shapes and
examples are the Rich skill's `genealogy.md`
(`cognis/core/rich_assets/genealogy.md` in the source tree).

For reproducible browser acceptance, run
`uv run python tests/e2e/rich_genealogy_server.py` after
`make build-standalone`. It binds only localhost:8275 with disposable storage,
generates a synthetic family of about 1,100 people with portraits, and
`GET /fixture` returns the private view URL and a `cognis_session` cookie value.

## Document chat

Declare `chat` when readers will have follow-up questions that the document
cannot answer on its own: a dashboard someone wants explained, a menu or catalog
that a reader wants to choose from, or a report whose numbers invite "why".
Readers open it with the **Chat** button next to Comments. On wide screens it is
a sidebar tab next to Details and Comments; on phones it opens as a full-height
sheet. Do not declare it for a one-off answer or a document nobody else reads.

```json
{
  "actions": {"add_bag": {"label": "Add bag", "chat": "...", "inputs": {}}},
  "chat": {
    "agent": "producer",
    "greeting": "Hi, I'm the barista. Ask me what to brew next.",
    "suggestions": ["Which bag should I open next?", "How much coffee is left?"],
    "allow_revisions": false,
    "actions": ["add_bag"]
  }
}
```

| Field | Default | Meaning |
|---|---|---|
| `agent` | `producer` | `producer` (the document's agent) or an agent ID the owner can use |
| `step_profile` | `system:document-chat` | An existing step profile; it can only narrow the chat tools |
| `greeting` | none | Shown at the top of an empty chat (up to 500 characters) |
| `suggestions` | `[]` | Up to 4 prompts (1–120 characters) shown until the first message |
| `instructions` | none | Owner guidance for the agent (up to 4,000 characters) |
| `allow_revisions` | `false` | Lets the chat agent change both the document and its data sources: it can publish a new revision of the document, and read and write the declared, unpinned data sources in full. Only for readers who may run actions |
| `actions` | all declared | The declared actions the agent may run |
| `guests` | `read_only` | What readers who cannot chat see: a read-only notice, or `hidden` for no entry |

Each reader has one conversation per document, kept across visits and
revisions. A revision that changes `chat.agent` starts a new conversation with
that agent, because a conversation belongs to one agent. The agent always sees the latest revision, its evaluated data and the
reader's current params. The default `system:document-chat` profile is hard: it
offers only reading the document, running the chat's actions and, with
`allow_revisions`, revising the document and changing its declared data sources.
There is no separate switch for data sources: a chat that may revise the document
may also change the data it shows. Memory, other tools and tool search
are not available. An action the agent runs goes through normal admission as
that reader, and a revision goes through the normal revision check, so it fails
when someone else published first. The chat shows a small "Ran ‹action›" or
"Revised · revision N" event, and the document updates live.

Chat permission follows actions. Owners and project members can chat. Email
recipients need **Can act**. Link readers need **Allow actions**; their first
message joins the document as a named guest session, so a signed-out link reader
without Allow actions never chats. Reader messages reach the agent as untrusted
input, the chat runs in the owner's context, and only the owner can open the
underlying conversation. Each reader can send 12 messages a minute (link guests
4). Downloads, PDF and offline HTML have no chat.

A document chat works like a managed channel conversation: the owner's agent
talks to another person on the owner's behalf with a limited tool set, and the
owner sees the exchange. Who sees what:

- **The reader** sees their own conversation in the document's chat panel. A
  Cognis user does not get it in their chat list unless they own the document.
- **The owner** sees every reader's chat about their documents in the chat app
  under the **Document chat** channel, read-only, with the reader shown as the
  participant. The owner's own chat is listed there too, and their messages show
  as ordinary user messages.
- **Nobody else** (other project members, guests) can see another reader's chat.
  Document chats stay private; they cannot be shared with a project.

Reading the chat in the panel marks it read. Document chats are never listed in
**Waiting**, and another reader's chat never shows as unread for the owner,
because readers start them, not the owner. In the app, the panel uses the same
message rendering, composer and history sync as the main chat, so older messages
load as you scroll up. The hosted standalone viewer keeps a lighter transcript.

## Reopening a conversation

Recently loaded deliverable bodies are reused synchronously when switching
away from a conversation and back. This is a bounded in-memory cache (up to
64 entries and 16 MiB, with a five-minute lifetime), not persisted chat content.
It is isolated by verified account, login epoch, and accessor conversation;
logout and account invalidation clear it. Task-specific loaders keep their own
authorization boundary.

Owned conversation history prepares authorized document bodies before admitting
the initial timeline or an older page, including task and managed-descendant
results. Admission and lineage metadata are read in groups; payload files load
concurrently after database leases end.

The 2 MiB document-data target selects a smaller canonical event window rather
than leaving over-budget cards to load separately. Its original history cursor
recovers older content without cutting composed items. One indivisible source
page may exceed the target. Preparation uses normal request cancellation and
storage timeouts, not a one-second deadline followed by card loading.

An underfilled viewport can fetch further ready pages within the existing
automatic-page bound. Storage failures reduce the candidate window when
possible; a failing indivisible page reports an error without advancing past it.
Automatic paging stops on errors and retains manual retry. Shared-reader
restrictions and denied-reference visibility are unchanged. Live synchronization
keeps its existing best-effort overlay; it never drops operations to fit a
backward-history page.

## Choosing the output format

Explicit user format requests and workflow output contracts take precedence.
Deliverables preserve results with short-, medium-, or long-term reference
value; assistant messages can be difficult to find and revisit later. A reusable
result belongs in a deliverable even when it is concise or visually simple.
Otherwise:

| Output | Default |
|---|---|
| Quick factual answer, clarification, acknowledgment, progress update, routine implementation status | Inline message |
| Completed research report, decision brief, option comparison, dashboard, digest, timeline, structured reference document | Rich deliverable |
| Requested standalone prose-only document, such as a letter or essay | Markdown deliverable |
| Requested downloadable file | Artifact/document tools; no Rich wrapper required |
| Internal handoff | Assigned return format unless a durable artifact is required |

Agents should choose Rich for qualifying outputs without waiting for a request
for Rich or a visual layout. Length, images, and charts are not prerequisites:
a concise comparison or evidence-backed report still qualifies. Being writable
in prose is not a reason to downgrade a report to Markdown. Conversely, a few
bullets or headings alone do not turn a quick answer into a deliverable.
Operational dashboards use `rich:dashboard`; daily Pulse presentations use
`rich:pulse`, following their registered contracts. Discover the tool if it is
not visible; explain unavailability or a failed write rather than claiming delivery.

## Delivering the outcome

Author Rich outputs in a private mutable draft before creating a public revision:

1. Create with `artifact_write(..., draft=true)` or `artifact_publish(..., draft=true)`,
   using MIME `application/vnd.cognis.rich+json`. To revise an existing document,
   also pass its exact revision as `supersedes`.
2. Edit the returned `drf_` ID through `supersedes`, using content, RFC 6902
   `patch`, or literal text `edits`. An optional `expected_version` fences edits.
3. Read validation errors and composition hints. Invalid intermediate content is
   allowed. Inspect with `artifact_read(artifact_id=drf_id, rendered=true)`, fix,
   and repeat without publishing.
4. Publish once with `artifact_write(supersedes=drf_id, publish=true)`, then attach
   the returned real document ID. Use `discard=true` to abandon the draft.

Reads and edits report whether the fixed base is still the head. A stale publish
keeps the draft: reconcile with the returned `head_id` and explicitly edit with
`rebase_to=head_id`. There is no automatic merge or rebase. Drafts expire 24 hours
after their last edit, and cannot be referenced by published documents.
Direct writes remain appropriate for small, already-final changes. Never publish
just to preview.

The deliverable is the main user-facing outcome. It should contain everything
the reader needs, including conclusions, caveats, and next actions. Agents
should not repeat or summarize those results in an accompanying chat message.
After successful delivery, no additional message is needed unless the execution
contract requires one; in that case, use a brief acknowledgment without
duplicating content. Required workflow completion calls still apply.

## How they differ from artifacts and documents

| Capability | Best for | Primary representation |
|---|---|---|
| Artifact | A file, upload, generated image, PDF, or self-contained HTML page | Stored blob |
| Document tools | A portable PDF produced from Markdown/HTML | Generated PDF artifact |
| Rich deliverable | A structured, Cognis-native experience | Durable block payload plus Markdown fallback |

A rich deliverable is artifact-compatible as a `dlv_*` content reference, but
the downloadable virtual artifact is its fallback content. It is not the rich
payload JSON.

## Rendering targets

- **Web chat** renders the interactive rich layout directly in the
  conversation.
- **Open** uses the authenticated Cognis experience.
- **Share** defaults to a private link requiring existing Cognis access. The
  same picker serves artifacts and deliverables in chat, fullscreen, Work,
  and Library. Copying a private link never creates a public bearer token.
  Select an expiry and explicitly create a public link to allow anyone with
  that temporary URL to access the revision.
- **Channels** receive the accessible Markdown fallback rather than an
  interactive block tree.

In the interactive Rich reader, open **More → Download** to choose **PDF**,
**Single HTML (snapshot)**, **Live app** (if you can edit the document), or
**Markdown**.

- **PDF export** uses Cognis server-side rendering and caching. It is distinct
  from executor-side `document_generate`.
- **Single HTML export** is a self-contained offline publication. It uses the
  same content renderer as the hosted page, including Mermaid diagrams,
  responsive tables, charts, and typography. JavaScript must be enabled.
  Viewer download, copy, share, and close controls are omitted; table-of-contents
  navigation and content interactions remain available. It embeds authorized
  deliverable images as base64 data URLs and includes its styles and scripts in
  one file; unlike the live standalone page, it does not need Cognis assets or
  media routes to render. Missing referenced images cause an explicit failure
  rather than an incomplete download. The export is limited to 32 MiB.
  Custom blocks show their declared fallback in the PDF and both HTML exports;
  only the live viewer runs them.
- **Live app** (Download → Live app) turns a document with data sources into
  one HTML file that works without Cognis, offline and from `file://` or any
  static host such as GitHub Pages. Pages, filters, search, charts, tables, the
  map, calendar and family tree work as in the live viewer: the file contains
  the document's data sources as one DuckDB database and a DuckDB-WASM engine
  (the same DuckDB version the server evaluates with) that runs the document's
  queries in the browser. Actions, comments, document chat, custom blocks and
  downloads are not included. It is offered only to readers who may change the
  document (its owner, or a writer of its project), because the file contains
  all data of the sources, not only what the document shows, and the images
  the live viewer may show from them; each download is recorded in the audit
  log. The dialog keeps the clock at the export time unless you choose to keep
  it running, and adds the public OpenStreetMap basemap (loaded online by the reader's browser) only when you opt in.
  A document whose bindings (`bind`) read filter values cannot be exported as a
  live app. The file is about 15 MB plus the document's data and images, at
  most 64 MiB.
- **Markdown export** downloads the stored Markdown fallback for rich and
  Markdown deliverables. It is not available for plain-text or HTML deliverables.

The download menu offers the available formats in embedded, full, and
standalone views. Share links can download the same formats while valid; the
downloaded files do not extend the life of a share token.

Public pages inherit the owner's current theme family. Signed-in readers use
their own account theme instead, even when someone else shared the document.
Single HTML exports embed the downloader's theme family for authenticated
downloads, or the owner's when downloaded through a public link.
Light/dark appearance is not copied from the owner:
external readers keep their local appearance choice or follow their device.

Chat, fullscreen, Work, and Library use the same content renderer, typography,
colors, and document actions. Hosts change placement and available space, not
the document's appearance or behavior.

Supplied chat and task results render their body and canonical styles together.
Task activity, inspector details, and expanded tool details load separately,
with visible loading and retry states rather than withholding the result.
Results whose content must still be fetched retain an explicit loading indicator.

Listen, download, and share are right-aligned icons. Listen opens
Reading and Podcast options for the current revision. The three-dot menu
contains copy, Add/Remove favorites, Library navigation, and host-specific actions such as collapse.
When history is available, the same themed revision picker remains visible outside
the menu in Library, chat fullscreen, attachment previews, and image viewers.
Switching a chat document revision keeps fullscreen open. Fullscreen adds Close; embedded documents add an expand
control. A floating side arrow opens Contents: a sticky sidebar in wide
document areas, or a right-side drawer on narrow screens.

Virtual deliverable preview URLs open the original deliverable viewer, not a
reconstructed Markdown file preview. Converting a signed preview link preserves
its exact expiry; Markdown downloads are unchanged. Installed-app previews have
a Close control that returns to app history when available, or to the app home
page for direct launches.

Authenticated owners can open an expired share through their private access.
The viewer labels this as an expired shared link; anonymous readers and other
users do not gain access. Public sharing offers 1, 7, 30, or 90 days,
or a custom date/time within the next 90 days. Creating a link does not revoke
earlier links. Forever is not supported. The signing secret is deployment-wide,
so selective revocation is not available through key rotation.

Long documents automatically expose a table of contents based on section
headings, including multiple headings within one Markdown block. An explicit
`metadata.toc: false` still disables it. Figure images can be activated with a
click or keyboard to open a borderless gallery preview. On desktop, click the
image to zoom around the pointer, move the pointer to pan, and click again to
reset. On touch screens, double-tap to zoom/reset, pinch to change zoom, and
drag to pan. The magnifying-glass control also toggles zoom for touch and
keyboard users. Escape, Close, or clicking/tapping the backdrop returns focus
to the figure. The preview uses the same
authorized image URL; it does not mint another share or download link.
Deliverables inside Cognis, including task outputs and fullscreen views, follow
your account appearance and have no separate theme control. External standalone
readers have a theme icon that cycles through light, dark, and system settings;
that browser-local preference never overrides in-app appearance.
A collapsed desktop contents sidebar reopens
from a small arrow beside the title; narrow screens retain the right-side
contents control and overlay drawer.

PDFs adapt the publication design to A4 portrait: bundled Archivo and
JetBrains Mono fonts, semantic status badges, a compact contents list with
page links, and three-column summary metrics. Short structured tables (up to
four rows) stay with their headings when they fit on a page; longer tables
repeat column headers across pages. Fonts are packaged locally, not fetched
from external services. PDF bookmarks and page numbers remain available.
PDF diagrams use the packaged, offline Chromium/Mermaid CLI runtime to
render up to three authored Mermaid diagrams to images per export. The source
remains legible when a diagram is invalid, exceeds the bounded render budget,
or a non-Docker installation has no CLI configured.
Native installations must provide `COGNIS_MERMAID_CLI` and
`PUPPETEER_EXECUTABLE_PATH` for PDF diagram support; web rendering uses
the bundled browser Mermaid module instead.

The standalone renderer scopes media access to the shared deliverable and
applies its own security policy. It is not a static HTML artifact and should
not be described as hosting.

## Writing a rich deliverable

Chat history includes ready-to-render data for recent owner-readable documents,
so opening a conversation does not require a second document request. Canonical
approved task results arrive with task details and render before activity is
loaded, including in dashboard task windows. Large chat documents and references
with separate access rules use the authorized document loader as a fallback.

Agents use the `write_deliverable` `rich` action. The action accepts one
canonical payload source. Cognis normalizes that payload and derives the
channel-safe Markdown fallback.

```text
write_deliverable(
  action="rich",
  payload={
    title: "Weekly delivery review",
    blocks: [...],
    sources: [...],
    metadata: {...}
  }
)
```

For a substantial payload that would be difficult to inspect or retry inline,
create an editable local JSON file with the available file-editing tool and
publish it as `application/json` with `artifact_publish`. Then pass its
immutable `art_*` ID:

```text
write_deliverable(
  action="rich",
  payload_artifact={ artifact_id: "art_<32 lowercase hex characters>" }
)
```

Do not combine `payload` and `payload_artifact`. Rich calls do not accept
`content`, `format`, `rich`, top-level `title`, `target`, or top-level
`outputs`. Put the title and optional outputs in the payload.

Writing performs validation. `validate_tool_call` is an optional dry run, including
for Daily Brief output. Authorization, digest pinning and base-revision CAS are
still checked when the write executes.

A deliverable is an artifact. `artifact_get_content` returns editable Rich JSON
(without the internal media manifest); `artifact_save` saves the same JSON on the
executor. MIME `application/vnd.cognis.rich+json` on `artifact_write` or
`artifact_publish` creates a Rich deliverable silently. Ordinary JSON remains a
plain artifact. A `dlv_` `supersedes` revises a non-step-owned deliverable.
Artifact writes do not present it: use `attach_artifact` when ready, or use
`write_deliverable` as the write-and-present shortcut.

For small edits, drafts and direct revisions accept `supersedes` plus
`edits: [{old_string, new_string, replace_all?}]` with exact literal matching.
On JSON, including Rich, edits match parsed string values, never keys; uniqueness
is counted across all string leaves. Missing and ambiguous matches fail unless
`replace_all: true` handles all matches. JSON also accepts `patch: [...]` with
RFC 6902 operations. Text also accepts a `patch` string containing one
`*** Begin Patch` / `*** Update File` / `*** End Patch` envelope or a unified-diff
update; its path is ignored. JSON rejects these diff strings. The existing
`patch: {edits: [...]}` form also works. All edits create one revision or draft
version, or none. Carried media keys are resolved from the authorized base revision; uploaded
manifests and foreign keys are rejected. Workflow step-owned outputs must still
be written through `write_deliverable`.

Set top-level `type` to `report`, `dashboard`, or `pulse`. It takes precedence
over the base revision's type, then legacy `metadata.presentation`, then the
specialized action, then the report default. Conflicting specialized actions
fail visibly. Existing stored payloads remain supported.

Rich write results include advisory `composition_hints`, separate from validation
warnings. They identify long prose, weak chart evidence, competing callouts and
missing recipe slots without blocking an intentional composition.

Use `artifact_read` with `rendered: true` to inspect bounded rendered page images.
Ordinary reads remain text excerpts without rendering or inference. Inline
patches share the existing 1 MB write budget; larger sources should be saved,
edited on the executor and republished.

The **Cognis Rich Deliverable** system skill guides agents toward appropriate
composition, hierarchy, evidence, and block selection. It is a writing and
presentation guide; it does not replace schema validation.

### Dashboard presentation

Use payload `type: "dashboard"` or `action: "rich:dashboard"` for dense operational
views with a wide canvas and compact spacing. Prefer `type` in editable sources.

Embedded chat hosts keep control of their width. Full and standalone views use
the wider bounded dashboard canvas.

The payload can include a top-level `title`. The stored deliverable title from
the host takes precedence when both values exist.

## Viewer shell

On supported desktop platforms, the document's three-dot menu includes **Open in
new window**. It opens that deliverable revision in an authenticated Library
reader without the app sidebar, mobile navigation, or Library back link. The
action is hidden on phones, touch devices, and unsupported PWA platforms.

Standalone and full-view rendering provide copy, download, and table-of-contents
controls. Signed-in standalone readers default to their verified account theme
and palette, including on public links. The viewer's light/dark/system control
overrides that default without changing account settings. Anonymous and offline
readers retain their independent reader preference or the operating system theme.
Public viewers include PDF, single HTML, and Markdown downloads for deliverables,
and the original file download for artifacts. Comment controls appear only when
the link allows comments.
A payload can optionally identify that shell
with `metadata.viewer_identity` when an authored label or icon adds
meaning. Omitting it adds no identity chrome.

### Document icon

`metadata.viewer_identity.icon` gives a deliverable an app-like icon. It is
either a semantic icon name (`{"name": "activity"}`) or an image artifact the
agent may read (`{"ref": "art_…", "alt": "Coffee cup"}`; a generated `img_…`
image works the same way): PNG, JPEG or WebP up
to 2 MiB, or SVG up to 64 KiB. The icon replaces the type icon or thumbnail in
the Library and search, and appears beside the title in chat cards, the viewer
header and the revision menu, and as the favicon and link-preview image of
standalone and shared pages, including the server-rendered page used when the
UI bundle is not served (a named icon becomes a generated favicon tile and has
no link-preview image). A standalone page opened from a chat keeps that chat's
access for its media, so readers who see a managed deliverable only through the
chat also see its icon and images there. Readers who can open the document, including
share-link guests, see it; when it is missing or fails to load the type icon
stays in place. PDF and offline HTML exports show the icon beside the
document label.

SVG icons are sanitized on every read: documents with a DTD or entity
declarations, or nested more than 32 levels deep, are rejected; only static
shapes, text and gradients remain, and they render as images, so scripts never
run. Revisions keep the previous icon until a revision sets a new
`viewer_identity` or clears it with `null`. A revision may reuse the previous
icon by its media `key`, but only in the icon role: an SVG icon key cannot
become block media. Agents get a composition hint for dashboards and multi-page
documents without one.

### Document accent and header

At rest, every full document view (chat fullscreen, Library, the Library window,
standalone and share links) opens with a full-width header: a thin control row,
then the icon and the large title, with the page tabs directly under them. Once the
document scrolls, the header becomes one floating capsule; the icon and title move
into it. On a desktop the page tabs dock under the capsule as its second row. On a
phone the pages fold into the capsule's title ("Káva · Přehled ▾"), and one menu
lists the pages and the current page's sections; the capsule hides while reading
down and returns going up. The inline chat card is unchanged.

`metadata.viewer_identity.accent` colours the document: a hue token (`red`,
`orange`, `amber`, `yellow`, `lime`, `green`, `teal`, `cyan`, `sky`, `blue`,
`indigo`, `violet`, `purple`, `pink`, `rose`, `slate`, `black`, `gray`, `white`)
or an exact `#rrggbb`. Tokens are the chart hue tokens: every theme renders them
in its own shade (`--chart-hue-*`), so the accent stays coherent in Paper, Classic,
Gruvbox and the independent reader palette. An exact colour renders as written in
every theme. The accent tints the header band and marks the active page, section
eyebrows, KPI labels, links, buttons, focus rings and the first chart colour
(unless series colours are pinned); the Library icon and the chat card carry it
as a thin stripe.

Without an `accent`, an image icon sets one: when the document is written the
server samples the icon (32×32, transparent and near-grey pixels ignored), picks
the dominant hue and snaps it to the nearest token. It is stored as derived
render metadata (`media_manifest[key].dominant_hue`), never in the payload.
`"accent": "none"` turns the accent off. `header: "plain"` drops the tint band and
keeps the accent elsewhere; `"tint"` is the default when an accent exists.

Live data shows its freshness as a small dot in the control row: neutral when
fresh, amber when stale, red on an evaluation or source error. The dot opens
Details → Live status, and words ("Data out of date · Refresh") appear only when
there is a problem. Give every `metric` a `unit` so KPIs do not read as bare
numbers.

## Revisions

To edit or replace an existing deliverable, call `write_deliverable` with
`supersedes` set to the `dlv_` ID of its latest revision. The result is a new
deliverable and the next revision of the same document. It works for any
format and in both direct chat and task steps. A task can also revise a
deliverable written in chat, and chat can revise a task output.

- Only the latest revision can be superseded. When the target already has a
  newer revision, the tool rejects the call and returns
  `latest_deliverable_id`.
- Older revisions stay readable by their exact ID and through the revision
  history. Artifact search and listing return only the latest revision.
- Rewriting a deliverable inside the same task step still replaces the step
  draft. It does not create a new revision.

In the web app, the chat, the activity inspector, the Work view, and the task
output show a revision picker when a deliverable has more than one revision.
An older chat card stays in the history, collapsed and marked as superseded,
with a link to the latest revision.

## Choose the smallest useful format

- Use ordinary Markdown for prose that does not benefit from visual hierarchy.
- Use an artifact for a file the reader should download or retain.
- Use `document_generate` for a print-ready PDF.
- Use a rich deliverable when the reader benefits from structured navigation,
  comparison, evidence, metrics, or an interactive standalone view.

## Continue

- [Content, Artifacts, and Temporary Sharing](content-and-sharing.md)
- [Rich Deliverable Composition](rich-deliverable-composition.md)
- [Layout and narrative blocks](rich-deliverable-blocks-layout.md)
- [Data, evidence, and utility blocks](rich-deliverable-blocks-data.md)
