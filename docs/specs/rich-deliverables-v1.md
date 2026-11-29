# Rich Deliverables v2

`write_deliverable` uses `action: "rich"` for generic Rich authoring,
`action: "rich:dashboard"` for the native dashboard presentation, and
`action: "rich:pulse"` for Pulse. Each action accepts exactly one canonical
source: inline `payload` or immutable `payload_artifact`. The controller
normalizes the payload and derives canonical Markdown for model-visible
summaries, channels, compaction, notifications, accessibility, and exports.
For the authoring rule for data-backed dashboards and routine source updates,
see [Live artifact data](../guide/rich-deliverables.md#live-artifact-data).

Rich payloads use a renderer-neutral, block-composed shape:

```json
{
  "title": "Summary",
  "blocks": [{ "type": "section", "title": "Summary", "blocks": [] }],
  "assets": [],
  "sources": [],
  "datasets": [],
  "exports": [],
  "metadata": {}
}
```

The top-level `title` is optional for persisted compatibility. New authoring
schemas require it. Metadata can include the portable `canvas` (`standard` or
`wide`) and `density` (`compact` or `comfortable`) hints. It can also include
an optional `viewer_identity` for the opening header only:

```json
{
  "viewer_identity": {
    "label": "Prepared for Engineering",
    "icon": {"name": "info", "alt": "Information"}
  }
}
```

`label` is plain trimmed text (1..64 characters). `icon` declares exactly one
source: `name`, a registered semantic icon name, or `ref`, an image artifact
the authoring agent may read (`{"ref": "art_…", "alt": "Coffee cup"}`, or a
generated `img_…`). An image
icon and an icon-only identity must provide `alt`. Image icons go through the
media manifest like figure media: PNG, JPEG or WebP up to 2 MiB, or SVG up to
64 KiB. The write replaces `ref` with a manifest `key`; a revision may reuse
that key. SVG is stored as written but every read (viewer, share links,
exports) returns an allowlist-sanitized copy without scripts, event handlers,
styles, links, external references or foreign content, served as
`image/svg+xml` with `nosniff` and a sandboxing CSP, and rendered only as
`<img>`, never inlined. Identity is never inferred and a missing or null value
renders no placeholder. It cannot contain URLs, placement, title, HTML, CSS or
colors.

The resolved icon is part of deliverable metadata, Library and search rows and
revision summaries as `icon: {kind: "name" | "image", name?, url?, alt?}`; image
URLs point at the revision's authorized media route. The icon marks the
document in the Library, chat cards, the viewer header, the revision menu,
search, and as the favicon and `og:image` of standalone and shared pages. A
revision that omits `metadata.viewer_identity` inherits its predecessor's; an
explicit `null` clears it.

There is no primary `kind` or `template_hint`. Canonical writes reject unsupported block
types and invalid child containers before persistence. The persisted `content`
field remains the compatibility surface for clients that cannot interpret a
valid rich payload. Authors do not supply it for Rich.

Supported v2 block types:

- layout: `section`, `stack`, `columns`, `grid`, `tabs`, `accordion`, `modal`
- content: `markdown`, `callout`, `card`, `card_grid`
- headings: `hero`, `section_header`
- media: `figure`, `gallery`
- data: `table`, `comparison_matrix`, `chart`, `day_agenda`
- diagrams/web: `mermaid`, `link`, `link_preview`, `source_list`

Hero `badges`/`tags` preserve legacy plain-text strings and also accept
`{"label": "Verified", "tone": "success"}`. A hero has at most eight badges;
the label is plain text (1..80 characters) and tone is one of `neutral`,
`info`, `success`, `warning`, or `danger`. Renderers always retain label text
alongside tone semantics.

`kv` and `key_value` remain aliases. Their optional `variant: "summary"` is a
renderer-owned summary strip that preserves ordered key/value items and optional
item semantic tone. Authors cannot set columns or widths.

Charts use the canonical `cognis.chart.v1` block contract described below. Raw
chart-library configurations, callbacks, agent-supplied JavaScript, and executable
markup are not part of the payload. Mermaid source remains controlled source/fallback
so malformed diagrams never break the deliverable.

Persistence supports exactly one owner scope per deliverable:

- workflow/task step scope via `step_run_id`
- direct-chat scope via `conversation_id`, `session_id`, and `turn_id`

## v2 renderer boundaries

Svelte is the only interactive web renderer. The in-app deliverable tree and the
standalone view both mount the same Svelte rich-deliverable renderer; Chart.js is loaded
by that renderer only when a canonical chart can render to a canvas. Python does not
render an interactive web view. It renders sanitized static HTML and deterministic SVG
for PDF generation and the no-JavaScript fallback.

The standalone view is a client-side mount, not SSR and not hydration. The controller
emits an empty `#cognis-deliverable-root`, an escaped inert JSON
`<template id="cognis-deliverable-payload">`, and a controller-served external
same-origin module script from the hashed standalone asset manifest. The template is
data, not executable source; its JSON is HTML-escaped before insertion. The module
parses that template and calls Svelte `mount`.

Controller-built, same-origin renderer JavaScript is permitted for that shell. Payloads
may never supply JavaScript, HTML event handlers, inline CSS, raw Chart.js
configuration/callbacks, or a renderer asset URL. The shell has no inline script, and
the controller does not add `'unsafe-inline'` to `script-src`.

When JavaScript is unavailable, the standalone document exposes a Python-rendered,
semantic `<noscript>` fallback. The same Python path supplies PDF input and static SVG
charts. The shell also contains controller-derived title, description, and Open Graph
`article`, title, description, and URL metadata, so previews do not require JavaScript.
If the UI is disabled, the standalone manifest is unavailable, rendering is not `rich`,
or shell construction fails, the route falls back to the static Python HTML renderer.

### Standalone security and cache contract

Token-backed Svelte-shell HTML uses `Cache-Control: no-store`,
`Referrer-Policy: no-referrer`, and `X-Content-Type-Options: nosniff`. Its exact CSP is:

```text
sandbox allow-scripts allow-same-origin allow-downloads; default-src 'none';
script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self';
img-src 'self' data:; font-src 'self' data:; media-src 'self' data:
```

`'unsafe-inline'` is limited to styles for the Svelte/runtime styling contract; it is
not a script permission. Hashed standalone assets are controller-served before
authentication, confined to the standalone asset manifest, same-origin, `nosniff`, and
cacheable as `public, max-age=31536000, immutable`. They are not agent-provided assets.

The static Python fallback is a distinct response with `STATIC_CSP`, including
`script-src 'unsafe-inline'` and `style-src 'unsafe-inline'`; that renderer currently
uses controller-generated inline theme/interaction scripts. It is therefore not covered
by the shell's no-inline-script guarantee.

## Canonical charts: `cognis.chart.v1`

A submitted chart block is canonical only when it contains `type: "chart"`,
`spec_version: "cognis.chart.v1"`, a supported `chart_type`, and at least one series
with points. Submission validation rejects unknown or legacy chart fields and invalid
recognized values. Renderer normalization additionally discards unusable series or
points. Static/PDF rendering then emits unavailable-chart fallback text; the Svelte
renderer retains its empty interactive chart container and omits its data table when no
usable series remains.

```ts
type ChartType =
  | 'line' | 'area' | 'bar' | 'grouped_bar' | 'stacked_bar'
  | 'sparkline' | 'progress' | 'range' | 'donut';
type AxisType = 'time' | 'category' | 'linear';
type LegendPosition = 'top' | 'right' | 'bottom' | 'none';
type PaletteToken = 'default' | 'cool' | 'warm' | 'categorical';

interface ChartAxis {
  type?: AxisType;       // default: linear for y; for x see "Time series" below
  label?: string | null;
  unit?: string | null;
  min?: number | null;
  max?: number | null;
}

interface ChartPoint {
  x: string | number;
  y: number | [number, number]; // exactly two finite bounds only for chart_type: 'range'
  label?: string | null;
}

interface ChartSeries {
  id?: string | null;   // defaults to series-N during normalization
  label?: string | null; // defaults to id during normalization
  points: ChartPoint[];
  stack?: string | null; // named stack group; separate from block-level stack
  aggregate?: BucketAggregate; // this series' time_bucket aggregate
}

type BucketAggregate = 'last' | 'first' | 'sum' | 'avg' | 'min' | 'max' | 'count';

interface TimeBucket {
  interval?: string;          // 'auto' (default), '15m', '1d', '3M', '1y' or '>1h'
  aggregate?: BucketAggregate; // default avg
  fill?: 'connect' | 'null' | 'zero'; // empty buckets; default connect
}

interface CanonicalChart {
  type: 'chart';
  spec_version: 'cognis.chart.v1';
  chart_type: ChartType;
  series: ChartSeries[];
  title?: string;
  x_axis?: ChartAxis | null;
  y_axis?: ChartAxis | null;
  time_bucket?: TimeBucket; // line, area, sparkline, bar, grouped_bar, stacked_bar
  stack?: boolean;      // default false
  legend_position?: LegendPosition; // default bottom
  palette_token?: PaletteToken;     // default default
  series_colors?: Record<string, ChartColor>; // overrides document chart_colors
  source_ids?: string[]; // each value is a non-empty string
  source?: string | null;
  source_url?: string | null;
  observed_at?: string | null;
  description?: string | null; // defaults to "Chart"
}
```

For a `range` chart, `y` is exactly `[low, high]`; normalizers order reversed
bounds as `[low, high]`. Other chart types use one finite numeric `y`. Linear x-values
are finite numbers; category x-values are non-empty labels or finite numbers; and time
x-values must parse as dates/timestamps. `source_ids`, `source`, `source_url`, and
`observed_at` carry
the chart's provenance/freshness metadata; they are data, not a request to fetch or
execute anything.

### Time series

Time series follow Grafana. `cognis.rendering.chart_time` and
`ui/src/lib/rich-chart-time.ts` own the rules and mirror each other.

- **Time axis.** When `x_axis.type` is omitted, a line, area or sparkline chart whose
  x values are all ISO 8601 dates or datetimes gets a time axis; any other chart
  gets a category axis. A `time_bucket` also makes the x-axis a time axis. On a line,
  area or sparkline chart a time axis places points proportionally to time, and each
  series connects its own points. Tick steps come from 1 ms to 100 years, at least
  90 px apart, aligned to the document `timezone` and labelled with Grafana's
  levels from the step and the visible range: time (`HH:mm:ss`, `HH:mm`), day and
  month with time, day and month, month and year, quarter (`Q1 2026`, for 3-month
  steps) or year. Dates and months use the numeric formats of the
  `number_format.locale` (`30. 11.` and `11/2026` in cs-CZ). When the range crosses
  a year, the first date tick and every date tick in a new year add the year. A
  3-month bucket is labelled as its quarter.
  Bar charts keep one category slot per x value; an explicit `category` axis keeps
  even spacing. Datetimes without an offset are UTC.
- **Buckets.** `time_bucket` groups points like Grafana's `$__interval`. `interval` is
  `auto`, a positive integer and a unit (`ms`, `s`, `m`, `h`, `d`, `w`, `M`, `y`), or
  `>` and an interval for auto with that minimum. Auto divides the visible range by
  the chart width in pixels (600 in static exports) and rounds the result with
  Grafana's `roundInterval` table (10 ms to 1 y). An exact interval that would draw
  more than 5,000 buckets is widened to the smallest multiple that fits. As in
  Grafana, fixed intervals (`ms` to `h`) align to multiples of their length from the
  Unix epoch in absolute time, and calendar intervals align on the document
  timezone's calendar: days from 1970-01-01, ISO weeks on Monday, months and years
  on the calendar, years 1 to 9999. A bucket's x is its start, labelled by its unit
  in the document timezone (`2026`, `2026-03`, `2026-03-14`, `2026-03-14 10:15`); a
  fixed bucket in the second pass of a repeated DST hour adds its offset
  (`01:10 -05:00`). Both renderers accept the same ISO 8601 grammar: a date, or a
  date and an extended or basic time with an optional fraction and offset. `aggregate` reduces a bucket's points (`last` for cumulative
  readings such as an odometer, `sum` for amounts); a series' own `aggregate`
  overrides it. `fill` decides empty buckets: `connect` skips them, `null` draws a
  gap and a `–` table cell, `zero` draws 0. Range filters apply before bucketing.
  The viewer re-buckets an auto interval when the chart width changes, so its buckets
  can differ from a static export's.

Series colours are document-wide. `ChartColor` is a hue token (`red`, `orange`,
`amber`, `yellow`, `lime`, `green`, `teal`, `cyan`, `sky`, `blue`, `indigo`, `violet`,
`purple`, `pink`, `rose`, `slate`, `black`, `gray`, `white`) or `#rrggbb`; the
document-level `chart_colors` and a chart's `series_colors` map series or donut
category names to one. `cognis.rendering.chart_colors` owns the assignment: names
are keyed case-, space- and diacritic-insensitively, pins come first, literal series
of every page take palette slots (FNV-1a hash of the key modulo 36, probing by 13)
in hash order, and each series that only live evaluation produced is assigned on its
own around them, so its slot does not depend on the evaluated page or params. A
chart that shows two series with one slot moves the later one for that chart only.
The evaluation response returns the map as `series_colors` (`{key: slot | pin}`);
the viewer maps slots and hue tokens to the active theme (`--chart-hue-*` in
`rich-chart-hues.css`) and derives the same map from a payload it does not
evaluate. Static exports use the same map with a fixed print palette.

Point ordering is deterministic. Duplicate x-values within one series retain the last
point. Category points retain author order; linear points sort numerically; time points
sort chronologically. Labels are derived from the ordered union of series points, not
authored as a parallel labels array. The persisted canonical chart schema does not
include `range_selector` or `ranges`; range controls seen by the Svelte renderer are not
an authoring extension to this persisted contract.

One canonical chart is the source for every surface:

| Surface | Renderer/output | Chart behavior |
| --- | --- | --- |
| In-app web | Svelte + lazily loaded Chart.js | interactive canvas, default range controls, series visibility, and an accessible table when normalized data exists |
| Standalone web | same Svelte client mount + Chart.js | same canonical payload and behavior; Python `<noscript>` fallback remains available |
| Static HTML / PDF | Python | deterministic SVG plus accessible data table; no browser chart runtime |
| External channel | channel projector | concise deterministic trend text from the same normalized series |

No surface accepts a separate Chart.js configuration, chart callback, or independently
authored trend summary as the chart definition.

## Media URL resolution

Artifact-backed rich media keep media as manifest keys, not URLs. A renderer receives
`mediaUrlFor(mediaKey) -> string`, supplied by the controller for the authorized
deliverable/share scope. It may resolve only a `media_<24 lowercase hex>` key that is
present in `media_manifest`; an empty result leaves the media unresolved. The in-app
private/share resolver and standalone resolver construct controller routes from that
key, URL-encoding the key path segment. Signed artifact URLs and artifact IDs as browser
URLs are never persisted for artifact-backed media. Ordinary figure `src`/`url` fields
remain separately URL-sanitized renderer inputs and are not resolved through
`mediaUrlFor`.

## Object-backed payloads and chart backfill

Deliverable content, rich payload, and optional outputs are object-backed under the
deliverable namespace/object ID. Database rows retain object keys, MIME metadata, sizes,
and SHA-256 hashes; hydration loads those objects into transient fields. Once content has
been saved, a later payload-write failure triggers best-effort deletion of that
deliverable object. A successfully loaded legacy rich payload with a noncanonical chart
is withheld from rich rendering, leaving the required `content` fallback. Object-store
load, UTF-8 decode, and JSON parse failures are retrieval errors; this storage layer does
not convert them to fallback content.

The chart-v1 backfill is a one-shot, failure-isolated background pass over eligible
rich-deliverable database rows in bounded, stable keyset batches; it does not scan object
storage. It verifies the current object byte length and SHA-256 before parsing, rejects
oversized/corrupt/unsupported payloads, writes a chart-v1-keyed JSON object, rereads and
hash-verifies that staged object, then atomically promotes it with a compare-and-swap on
deliverable ID, prior rich key, prior rich hash, and non-superseded status. A CAS miss
does not overwrite a concurrent change. The old object is deleted only after promotion;
cleanup failure is recorded without invalidating the promoted payload. Failed,
unmigratable, missing, or integrity-mismatched rows are skipped. Migration uses the same
normalizer as rendering: a payload with a usable canonical chart can be promoted even
when some series/points are later discarded by a renderer. Legacy object keys containing
a noncanonical chart are not hydrated as rich data before migration.

### Generic visual fields and artifact-backed media

Every supported block, including `card`, `metric`, `status`, and `action`, may use
renderer-neutral `variant`, `dek`, `summary`, `href`, `source_ids`/`citations`,
scalar `icon`, and `tone` fields. Unknown icon names are data, not executable
markup; renderers must fall back to text or omit them. Arbitrary block HTML, SVG,
CSS, and inline style are rejected.

Every block can include `surface` (`plain`, `subtle`, `outlined`, `raised`, or
`accent`) and an integer `span` from 1 through 4. A `grid` can include `layout`
as `auto`, `equal`, `split-2-1`, or `split-1-2`. Renderers keep source order
when they cannot preserve the requested layout.

`section_header` contains non-empty `eyebrow`, `title`, and `subtitle` fields.
It can also include scalar `status` and semantic `tone` fields.

A metric can include `progress` with numeric `value`, positive numeric `max`,
and an optional `label`. The value must be between zero and the maximum.

A metric can also behave like a Grafana Stat panel. All of these fields are
optional; without them a metric renders as before.

- `delta_unit` (`percent` or `value`) makes a numeric `delta` a typed change:
  an arrow (▲, ▼, or ● for zero), a sign and a direction colour. `percent`
  reads `12.5` as 12.5 %; `value` formats the delta in the metric's `unit` (a
  free-text unit follows the number). `delta_decimals` sets its decimals;
  without it a `value` delta uses the metric's `decimals` and a `percent` delta
  the automatic precision of other Rich percentages. A text delta, or a
  numeric delta without `delta_unit`, stays plain text.
- `delta_polarity` (`higher_is_better` default, `lower_is_better`, `neutral`)
  decides whether up is green and down red, the reverse, or both neutral. It
  and `delta_decimals` require `delta_unit`.
- `delta_detail` is a short secondary text. The viewer shows it on hover,
  keyboard focus or tap; static HTML, PDF and Markdown print it after the delta.
  It can be literal, bound, or a `delta_detail` column of the value query row
  (like `delta` and `tone`).
- `sparkline` draws a mini chart under the value (Grafana graph mode), off by
  default. It takes `[{x, y}]` points, or a bind or query whose rows have `x`
  and `y` columns. It reuses the chart time axis: ISO date x values are spaced
  by time, other x values evenly. `sparkline_time_bucket` is a chart
  `time_bucket` for it and requires ISO date x values. The y range is the
  data's own minimum to maximum; only empty buckets of `fill: null` break the
  line. The line takes the metric's tone colour.

Table cells can remain scalars. A typed cell contains `type` (`text`, `number`,
`code`, `badge`, or `progress`) and a canonical scalar `value`. It can also
contain `label`, semantic `tone`, `emphasis` (`normal`, `strong`, or `muted`),
and `align` (`start`, `center`, or `end`). A progress cell also requires a
positive numeric `max`. All projections preserve the canonical value.

Authored block media uses a saved Cognis artifact-compatible image ref:

```json
{
  "media": {
    "ref": "att_...",
    "alt": "Accessible description",
    "credit": "Source",
    "source_url": "https://example.test/source",
    "role": "hero",
    "aspect_ratio": "16:9",
    "focal_point": { "x": 0.5, "y": 0.4 }
  }
}
```

Before artifact bytes are loaded, write normalization checks owner and conversation
access, including managed-descendant ancestry while denying sibling branches. It then
checks active lifecycle state, raster MIME (`PNG`, `JPEG`, `GIF`, or `WebP`), stored
size/hash, decoder validity, dimensions, and pixel limits. SVG and HTML are not accepted
as inline artifact-backed media.

Persistence does not copy media bytes and never stores a signed URL. The block ref
becomes `{ "key": "media_<digest>", ...presentation fields }`; a controller-owned
top-level `media_manifest` maps that local key to immutable artifact provenance,
MIME, filename, dimensions, size, and SHA-256 metadata. The source artifact uses the
existing `attached` lifecycle (`expires_at = null`) as the retention hook. It remains
owned by its original conversation and may be reused by multiple deliverables; therefore
superseding a deliverable does not delete it. Explicit artifact deletion remains
authoritative and media access then degrades to `404` without invalidating the
deliverable fallback.

Authenticated clients resolve
`/api/v1/deliverables/{deliverable_id}/media/{media_key}`. Public clients use
`/api/v1/deliverables/share/{same_token}/media/{media_key}`; the proxy accepts only a
manifest member of the token's deliverable and never accepts a raw artifact ID. Internal
and PDF integrations can call `resolve_deliverable_media` directly after deliverable
authorization. Embedded and standalone Svelte renderers receive scoped `mediaUrlFor`
resolvers that convert only manifest-listed media keys to controller-owned routes;
arbitrary external URLs and raw artifact IDs are never synthesized.

Completed task retrieval includes fallback `content`, `rich_payload`, validation warnings,
render metadata, and export metadata. Direct-chat rich deliverables are returned inline via
the `write_deliverable` tool result and replay through existing tool-call timeline events.
Lightweight projections may omit oversized rich block payloads and return projection
metadata indicating that full payload retrieval is required; full task/deliverable retrieval
surfaces keep the complete payload when it is within the storage guard.

## Progressive publication semantics

The same v2 payload can opt into publication behavior without introducing a parallel
document schema:

```json
{
  "metadata": {
    "toc": { "enabled": true, "depth": 3 },
    "publication": {
      "number_figures": true,
      "number_tables": true
    }
  }
}
```

- TOCs appear automatically only when a document has at least four titled H2-level
  blocks. `metadata.toc` may be a boolean or `{ "enabled": boolean, "depth": 2|3|4 }`.
  A depth-only object does not override `metadata.show_toc`; `show_toc` remains the
  compatibility boolean. Depth is `4` by default so nested headings remain visible;
  an explicit depth of `2` or `3` limits navigation to that level. Markdown blocks use their first
  level-1–4 Markdown heading when they do not have an explicit block title.
- Heading anchors are stable ASCII slugs with deterministic `-2`, `-3` suffixes.
  Explicit block `id` or `anchor` values seed the slug. Ordinary Markdown fragment
  links such as `[see evaluation](#evaluation)` are the conservative cross-reference
  syntax; no renderer-specific expression language is added. Browser rendering keeps
  the former top-level `rich-section-{index}` fragments as zero-height aliases. Only
  the currently visible embedded or full-view tree is mounted, so canonical anchors,
  legacy aliases, citation dialogs, and ARIA relationships remain unique.
- All destinations share one document-wide allocator. User-derived IDs that occupy
  generated namespaces (`rich-section-*`, `cite-*`, `citation-*`,
  `rich-citation-*`, `reference-*`, `references-heading`, `toc*`, `figure-*`,
  or `table-*`) receive a deterministic `section-` prefix; subsequent collisions
  receive numeric suffixes. TOC, bibliography, citation, and backreference links
  always use the allocated result rather than the untrusted requested ID.
- Browser output adds a per-mounted-deliverable namespace to every canonical anchor,
  legacy alias, citation dialog/control relationship, and Mermaid render ID. Durable
  deliverable IDs seed the namespace; repeated mounts receive deterministic numeric
  instance suffixes, while anonymous fixtures receive process-local monotonic
  namespaces. This keeps multiple reports collision-free in one conversation. Raw
  internal fragment links are rewritten to the current report's allocated target.
  Unscoped legacy fragments are retained only in standalone/PDF output, where a
  single deliverable owns the document and doing so cannot create duplicates.
- A Markdown block with an explicit title renders that title as its anchored H2/H3
  publication heading. Its Markdown H1–H3 content is normalized to subordinate H3
  headings and joins the TOC only at depth 3. Without an explicit title, the first
  Markdown heading owns the block anchor. Untitled Markdown siblings share an
  outline: their shallowest source heading maps to the structural block level,
  same-level headings remain peers, and deeper headings nest (up to H4).
  Splitting Markdown prose across blocks does not flatten that hierarchy. This
  avoids attaching a title-derived target to unrelated content or duplicating titles.
- Navigation indexes top-level blocks and explicit canonical `blocks`/`children`
  descendants. Item-backed `tabs`, `accordion`, and `gallery` entries remain
  component-local presentation and are deliberately excluded from the TOC on both
  browser and PDF surfaces; this prevents links to synthetic or collapsed content
  without stable cross-renderer targets. The titled container itself remains a valid
  navigable section.
- Figure/table numbering is off by default. Enable it with `publication: true`,
  the granular publication keys above, or `metadata.number_figures` /
  `metadata.number_tables`. Granular booleans override the `publication: true`
  default independently in both renderers.
- Research/evidence blocks continue to cite sources by `id`, `key`, `citation_id`,
  title, or URL. Standalone/PDF rendering deduplicates sources by explicit identity,
  DOI, URL, then bibliographic metadata; numbers them in first-use order; and emits
  a compact IEEE-style bibliography. Source metadata may include `authors`/`author`,
  `title`, `publication`/`publisher`, `year`/`date`, `accessed`, `doi`, and `url`.
  Chat keeps source previews and expandable snippets. Citation numbers are
  document-wide across research and evidence blocks, and each citation group removes
  repeated references before rendering. Scalar, array, and inline source-object
  reference forms have the same meaning in browser and PDF output. DOI prefixes
  (`doi:` and `https://doi.org/`) are normalized case-insensitively.
- PDF citations remain inline at the end of the sentence or claim. Bibliography
  return links render as a compact inline `↩ 1, 2` suffix. Short bibliographies flow
  with the preceding content; `metadata.references.dedicated_page` can force or
  suppress a dedicated page, while long bibliographies select one automatically.
- Figure sources accept normal HTTP(S) images, inert URI-encoded SVG, and base64
  PNG/JPEG/GIF/WebP data images. Inline SVG containing scripts, event handlers,
  external references, embedded images, or CSS URLs is rejected.

PDF and no-JavaScript standalone fallback use the Python sanitized static renderer.
The JavaScript-enabled standalone view instead client-mounts the Svelte renderer as
specified above. WeasyPrint provides internal links, target page counters in the TOC,
repeated table headers, and semantic heading bookmarks/outlines. External resource
loading remains disabled.

PDF cache misses use an in-process, content-scoped single-flight key covering the
deliverable identity, storage object, and render cache version. PDF output is invariant
across already-authorized user/share callers, so concurrent requests within one
controller process safely share one render and receive the same result. Failed flights
are removed so later requests can retry. This does not coordinate across multiple
controller processes. Multi-process deployments still use the versioned artifact cache,
but the first cache miss may render once per process.

Deliberate non-goals: agent-supplied executable code; SSR or hydration of standalone
deliverables; inline scripts or `'unsafe-inline'` script CSP in the Svelte shell;
arbitrary HTML, SVG, CSS, or Chart.js configuration; remote resource fetching by
static/PDF rendering; artifact-backed payload signed URLs; and a TeX/MathJax dependency.
Equations should currently use accessible Unicode or escaped preformatted text. Mermaid
remains an interactive-browser diagram with a readable source fallback in PDF.

## Pulse/newsroom presentation

News briefs and personal intelligence updates opt into the reusable mobile-first
newsroom presentation with `metadata.presentation: "pulse"`. Pulse is a presentation
preset over the v2 schema. This revision also adds the backward-compatible canonical
`day_agenda` block. Older schema-driven clients that do not recognize it must render
the required top-level fallback `content` (or their existing unknown-block fallback)
rather than partially interpreting agenda fields.

Pulse guarantees:

- no TOC, even when `metadata.toc` is truthy or the brief crosses the automatic
  substance threshold;
- no publication-style figure or table numbering, while captions, source labels,
  timestamps, alt text, and source links remain;
- one document H1, owned by the first `hero` block when present;
- compact editorial typography and spacing in chat, full view, standalone HTML,
  and PDF;
- responsive single-column composition on narrow screens and restrained newsroom
  columns on desktop/PDF.

The following daily-brief payload uses fictional museum data:

```json
{
  "metadata": {
    "presentation": "pulse",
    "eyebrow": "Ukázka · Městské muzeum",
    "subtitle": "Fiktivní data · 09:00 UTC"
  },
  "blocks": [
    {
      "type": "hero",
      "eyebrow": "Ilustrační přehled",
      "title": "Denní přehled muzea",
      "subtitle": "Fiktivní program a provozní údaje"
    },
    {
      "type": "grid",
      "blocks": [
        { "type": "metric", "label": "Program", "value": "4", "delta": "Další prohlídka 10:00" },
        { "type": "metric", "label": "Návštěvníci", "value": "120", "delta": "Ilustrační denní odhad" },
        { "type": "metric", "label": "Expozice", "value": "5", "delta": "Jedna nová expozice" },
        { "type": "metric", "label": "Prohlídky", "value": "10–14", "delta": "Fiktivní časové rozmezí" }
      ]
    },
    {
      "type": "columns",
      "blocks": [
        {
          "type": "section",
          "eyebrow": "Hlavní zpráva",
          "title": "Silný konkrétní titulek",
          "content": "Dvě až tři věty o fiktivním programu.\\n\\n**Pro návštěvníky:** praktické informace.",
          "blocks": [{
            "type": "figure",
            "src": "https://verified.example/news-image.jpg",
            "alt": "Věcný popis významu obrázku",
            "caption": "Co obrázek dokládá.",
            "source": "Vydavatel",
            "source_url": "https://verified.example/article",
            "timestamp": "07:02 CEST"
          }]
        },
        {
          "type": "stack",
          "title": "Dnes udělat",
          "blocks": [{ "type": "card", "eyebrow": "1 · Priorita", "title": "Akce", "content": "Důvod." }]
        }
      ]
    },
    {
      "type": "day_agenda",
      "title": "Neděle 12. července",
      "now": "2026-07-12T07:10:00+02:00",
      "timezone": "Europe/Prague",
      "freshness": "07:08 CEST",
      "items": [
        { "all_day": true, "title": "Celodenní položka ze zdroje" },
        { "start": "2026-07-12T07:10:00+02:00", "end": "2026-07-12T09:15:00+02:00", "title": "Volné okno", "kind": "free" },
        { "start": "2026-07-12T09:30:00+02:00", "end": "2026-07-12T10:00:00+02:00", "title": "Další schůzka", "next": true }
      ],
      "tasks": [{ "title": "Existující úkol z Todoist" }]
    },
    {
      "type": "section",
      "title": "Vědět",
      "blocks": [{
        "type": "card_grid",
        "blocks": [{ "type": "card", "eyebrow": "Česko · 06:55", "title": "Titulek", "content": "**Dopad:** jedna věta. [Zdroj](https://verified.example/article)." }]
      }]
    },
    {
      "type": "section",
      "title": "Sledovat",
      "blocks": [{
        "type": "chart",
        "title": "Tržní směr · 5 dní",
        "description": "Hodnoty a časový horizont.",
        "spec_version": "cognis.chart.v1",
        "chart_type": "line",
        "x_axis": { "type": "category", "label": "Den" },
        "y_axis": { "type": "linear", "unit": "CZK" },
        "series": [{
          "id": "usd-czk",
          "label": "USD/CZK",
          "points": [{ "x": "Po", "y": 100.0 }]
        }],
        "source": "Poskytovatel dat",
        "source_url": "https://verified.example/data",
        "observed_at": "2026-07-10T22:00:00+02:00"
      }]
    },
    { "type": "callout", "title": "Dnešní kurz", "content": "Jeden rozhodovací odstavec." },
    { "type": "source_list", "title": "Zdroje a časy dat" }
  ],
  "assets": [],
  "sources": [],
  "datasets": [],
  "exports": []
}
```

Authoring rules:

- Use verified, story-relevant HTTP(S) images only. Browser loading continues through
  the existing URL sanitizer; standalone/PDF external resource loading remains
  disabled and the figure is omitted gracefully. Never substitute generic stock art.
- Every chart uses the canonical series/points model, provides a description plus
  provenance/freshness metadata when known, and leaves the renderer to derive the
  accessible table fallback. Static/PDF rendering emits unavailable-chart text for
  invalid data; the Svelte surface retains an empty chart container without a data table.
- `day_agenda` canonical fields are `title`, optional local calendar `date`
  (`YYYY-MM-DD`), IANA `timezone`, ISO-8601 `now`, `items`, `tasks`, and `source`.
  `source` is `{id?, label?, url?, refreshed_at?}`. `items` contain `{title,
  all_day?, start?, end?, location?, description?, kind?: "event"|"free",
  source_id?}`. `now`, timed `start`/`end`, task `due`, and source `refreshed_at`
  accept only full ISO datetimes with `T`, a valid clock time, and an explicit `Z` or
  numeric offset (for example `2026-07-12T07:10Z` or
  `2026-07-12T07:10:00+02:00`). Date-only, space-separated, and naive datetimes are
  rejected. All-day entries belong to `date` and do not require times. `tasks` contain
  `{title, due?, priority?, source_id?}` and remain a sourced task summary, never
  inferred calendar events.
- Compatibility aliases accepted during normalization are `events` for `items`,
  `now_iso` for `now`,
  `label` for event title, `content` for task title, `allDay`, `start_iso` /
  `start_time`, `end_iso` / `end_time`, `due_at`, `refreshed_at_iso`, and scalar source
  identifiers. Canonical values win when both forms are present, even when the
  canonical value is invalid. Persisted normalized payloads contain only canonical
  names.
- Validation drops null/scalar array entries, untitled entries, invalid timestamps,
  and timed events without a valid start. Invalid end-before-start is omitted.
  Unknown timezone names are discarded and renderers deterministically use UTC.
  Renderers convert all instants to the valid agenda IANA timezone, compare absolute
  instants, sort timed entries by start, end, then title, keep all-day entries
  separate, and derive past/current/future plus the next event from `now`;
  author-supplied `next` flags are not authoritative. An event without `end` is a
  zero-duration event: it is future only while `start > now`, past when
  `start <= now`, and never current.
- Missing or malformed arrays normalize to empty arrays. Invalid `now` is omitted,
  so no entry is labelled past/current/next and no current-time marker is rendered.
  An agenda without timed
  events renders a quiet empty state while retaining all-day items, tasks, freshness,
  and the required deliverable fallback. Unknown clients safely downgrade to the
  top-level `content`.
- Keep secondary stories to a headline plus one impact sentence and relevant source.
  Do not repeat them as citations and full source cards in the same local section.
- The canonical order is executive grid, lead story, `Dnes udělat`, `Vědět`,
  `Sledovat`, `Dnešní kurz`, then a compact source list.

The full static Czech fixture, including local SVG and chart datasets, lives in
`ui/src/lib/rich-scenarios/scenarios/daily-pulse-v2.json`. Its values are test-only and
must never be copied into production briefs as current claims.
