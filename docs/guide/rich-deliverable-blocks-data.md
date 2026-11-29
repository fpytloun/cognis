# Rich Deliverable Data Blocks

These screenshots are generated from the deterministic rich-deliverable visual
fixture. They are also a coverage contract: adding a supported block requires
an isolated fixture and a regenerated image.

## Analysis and evidence

### Native dashboard metrics

Use a dashboard when one status surface owns several related metrics.

![Native dashboard metrics](../assets/screenshots/rich-deliverables/dashboard-native-metrics.png)

### Table
Purpose: present structured rows and columns where exact lookup matters.

Table cells can be scalars or typed objects:

```text
{ type: "text" | "number" | "code" | "badge" | "progress",
  value,
  label?,
  tone?,
  emphasis?: "normal" | "strong" | "muted",
  align?: "start" | "center" | "end",
  max? }
```

Use `progress` with numeric `value` and `max`. Sorting uses `value`, not the
optional display `label`. Use semantic tones with text because color is not
sufficient.

![Table block](../assets/screenshots/rich-deliverables/table.png)

### Column footers

`table` and `data_table` columns accept `footer: "sum" | "avg" | "min" | "max" |
"count"`. The footer row aggregates the numeric cells of every row that the
current filter and search keep, across all pages. Text cells such as
`"470.000 Kč"` are skipped, so publish raw numbers with a `unit` instead of
pre-formatted strings. Sums use compensated addition, so large and small
values do not cancel out. `sum`, `avg`, `min` and `max` are formatted like the
column. `count` is the number of numeric cells: it uses locale grouping but no
column unit or decimals. Static HTML, PDF and Markdown exports render the
same footer row over all rows.

## Number and unit formatting

Charts, metrics and table columns format raw numbers through one shared
formatter. The browser renderer and the static HTML, PDF, SVG and Markdown
exports produce the same text.

| Field | Where | Meaning |
| --- | --- | --- |
| `number_format: {locale, grouping?}` | document, and per block on `chart`, `metric`, `table`, `data_table` | `locale` is a BCP 47 tag. Grouping and decimal separators come from that locale's `Intl.NumberFormat` rules. `grouping` (up to 3 non-digit characters, `""` for none) overrides only the thousands separator. A block value replaces the document value field by field. Without `locale`, the viewer's locale is used. |
| `unit` | `chart.y_axis`, chart `series[]`, `metric`, table and `data_table` `columns[]` | Unit ID or custom notation (below). A series unit wins over the y-axis unit. |
| `decimals` | same places as `unit` | Fixed fraction digits, 0–10. When omitted, precision is automatic. |

Where values appear:

- Chart axis ticks use the compact form, for example `9,3 mil. Kč`.
- Chart tooltips, the chart data table and the donut legend use full values.
  Donut tooltips also show the slice share: `Stavba: 9.349.277 Kč (93 %)`.
- Metric values and `data_table` numeric cells and footers use full values.

For example, `{"number_format": {"locale": "cs-CZ", "grouping": "."}}` with
`unit: "currencyCZK"` renders `9349277` as `9.349.277 Kč` and the compact tick
as `9,3 mil. Kč`.

Unknown unit IDs fail validation. Two older fields are exceptions:

- A free-text `y_axis.unit` that is not a unit ID becomes a plain suffix.
  `"req/s"` renders `10 req/s`.
- A free-text `metric.unit` stays a separate label next to the value.

The legacy `data_table.formats` field is Intl `NumberFormatOptions` per column
key. It now follows the document locale, but it cannot change grouping. A
column `unit` or `decimals` takes precedence over it.

Custom notations follow Grafana's custom units:

| Notation | Result |
| --- | --- |
| `prefix:<text>` | Text before the number, for example `prefix:≈` |
| `suffix:<text>` | Text after the number, for example `suffix: Kč/m²` |
| `si:<prefix><unit>` | SI scaling from a base prefix, for example `si:kW` (`f p n µ m k M G T P E Z Y`) |
| `count:<unit>` | Compact count with a unit, for example `count:items` |
| `currency:<symbol or ISO code>` | Compact currency. `currency:financial:<symbol>[:suffix]` keeps full values. |
| `time:<format>` | Date and time with a Moment-style format, for example `time:YYYY-MM-DD` |
| `bool:<true>[/<false>]` | Text for true and false values |

Any ISO 4217 code also works as `currency<CODE>`, for example `currencyHUF`.
The catalog keeps Grafana's IDs and categories:

| Category | Unit IDs |
| --- | --- |
| Misc | `none`, `string`, `short`, `sishort`, `percent`, `percentunit`, `humidity`, `dB`, `candela`, `hex0x`, `hex`, `sci`, `locale`, `ordinal`, `pixel` |
| Acceleration | `accMS2`, `accFS2`, `accG` |
| Angle | `degree`, `radian`, `grad`, `arcmin`, `arcsec` |
| Area | `areaM2`, `areaF2`, `areaMI2`, `acres`, `hectares` |
| Computation | `flops`, `mflops`, `gflops`, `tflops`, `pflops`, `eflops`, `zflops`, `yflops` |
| Concentration | `ppm`, `conppb`, `conngm3`, `conngNm3`, `conμgm3`, `conμgNm3`, `conmgm3`, `conmgNm3`, `congm3`, `congNm3`, `conmgdL`, `conmmolL` |
| Currency | `currencyUSD`, `currencyGBP`, `currencyEUR`, `currencyJPY`, `currencyRUB`, `currencyUAH`, `currencyBRL`, `currencyDKK`, `currencyISK`, `currencyNOK`, `currencySEK`, `currencyCZK`, `currencyCHF`, `currencyPLN`, `currencyBTC`, `currencymBTC`, `currencyμBTC`, `currencyZAR`, `currencyINR`, `currencyKRW`, `currencyIDR`, `currencyPHP`, `currencyVND`, `currencyTRY`, `currencyMYR`, `currencyXPF`, `currencyBGN`, `currencyPYG`, `currencyUYU`, `currencyILS` |
| Data | `bytes`, `decbytes`, `bits`, `decbits`, `kbytes`, `deckbytes`, `mbytes`, `decmbytes`, `gbytes`, `decgbytes`, `tbytes`, `dectbytes`, `pbytes`, `decpbytes` |
| Data rate | `pps`, `binBps`, `Bps`, `binbps`, `bps`, `KiBs`, `Kibits`, `KBs`, `Kbits`, `MiBs`, `Mibits`, `MBs`, `Mbits`, `GiBs`, `Gibits`, `GBs`, `Gbits`, `TiBs`, `Tibits`, `TBs`, `Tbits`, `PiBs`, `Pibits`, `PBs`, `Pbits` |
| Date & time | `dateTimeAsIso`, `dateTimeAsIsoNoDateIfToday`, `dateTimeAsUS`, `dateTimeAsUSNoDateIfToday`, `dateTimeAsLocal`, `dateTimeAsLocalNoDateIfToday`, `dateTimeAsSystem`, `dateTimeFromNow` |
| Energy | `watt`, `kwatt`, `megwatt`, `gwatt`, `mwatt`, `Wm2`, `voltamp`, `kvoltamp`, `voltampreact`, `kvoltampreact`, `watth`, `watthperkg`, `kwatth`, `kwattm`, `mwatth`, `amph`, `kamph`, `mamph`, `joule`, `ev`, `amp`, `kamp`, `mamp`, `volt`, `kvolt`, `mvolt`, `dBm`, `mohm`, `ohm`, `kohm`, `Mohm`, `farad`, `µfarad`, `nfarad`, `pfarad`, `ffarad`, `henry`, `mhenry`, `µhenry`, `lumens` |
| Flow | `flowgpm`, `flowcms`, `flowcfs`, `flowcfm`, `litreh`, `flowlpm`, `flowmlpm`, `lux` |
| Force | `forceNm`, `forcekNm`, `forceN`, `forcekN` |
| Hash rate | `Hs`, `KHs`, `MHs`, `GHs`, `THs`, `PHs`, `EHs` |
| Mass | `massmg`, `massg`, `masslb`, `masskg`, `masst` |
| Length | `lengthmm`, `lengthcm`, `lengthin`, `lengthft`, `lengthm`, `lengthkm`, `lengthmi` |
| Pressure | `pressurembar`, `pressurebar`, `pressurekbar`, `pressurepa`, `pressurehpa`, `pressurekpa`, `pressurehg`, `pressurepsi` |
| Radiation | `radbq`, `radci`, `radgy`, `radrad`, `radsv`, `radmsv`, `radusv`, `radrem`, `radexpckg`, `radr`, `radsvh`, `radmsvh`, `radusvh` |
| Rotational Speed | `rotrpm`, `rothz`, `rotkhz`, `rotmhz`, `rotghz`, `rotrads`, `rotdegs` |
| Temperature | `celsius`, `fahrenheit`, `kelvin` |
| Time | `hertz`, `ns`, `µs`, `ms`, `s`, `m`, `h`, `d`, `dtdurationms`, `dtdurations`, `dthms`, `dtdhms`, `timeticks` |
| Throughput | `cps`, `ops`, `reqps`, `rps`, `wps`, `iops`, `eps`, `mps`, `recps`, `rowsps`, `cpm`, `opm`, `reqpm`, `rpm`, `wpm`, `epm`, `mpm`, `recpm`, `rowspm` |
| Velocity | `velocityms`, `velocitykmh`, `velocitymph`, `velocityknot` |
| Volume | `mlitre`, `litre`, `m3`, `Nm3`, `dm3`, `gallons` |
| Boolean | `bool`, `bool_yes_no`, `bool_on_off` |

### Interactive data table images

Declare image columns on `data_table` with `format: "image"`. Optionally list
published images in an `images` allowlist using the same declarations as figures:

```json
{
  "type": "data_table",
  "row_key": "name",
  "columns": [
    {"key": "name", "label": "Coffee"},
    {
      "key": "photo_artifact",
      "label": "Label photo",
      "format": "image",
      "images": [{"ref": "art_<authorized-image-id>", "alt": "Coffee label"}]
    }
  ],
  "rows": [{"name": "House blend", "photo_artifact": "art_<authorized-image-id>"}]
}
```

`rows` can also be a live query. Image declarations are authorized and retained
at publication through the normal figure/gallery media manifest. Row values render
when they match that allowlist **or** an image adopted as a file input of an action
run in this same document lineage. Action uploads appear on the existing live
refresh as soon as the action writes the row, without publishing a new revision.

To show images that a workflow stores for you, set `"image_purpose": "coffee_image"`
on the image column instead of listing each one. A row value then also renders when
it names a raster image owned by the document owner with exactly that artifact
purpose. The declaration is the grant, and it covers the whole purpose: anyone who
can view this revision, including through a share link, can load any of your raster
images of that purpose by its artifact ID, not only the ones a row currently names.
Rows only decide which images a table shows. Use a purpose that only holds images you
are willing to publish; removing the declaration in a later revision ends the grant
for that revision. Images of other purposes,
other users' artifacts, and action uploads (`action_input`, which already render) are
unaffected.

An agent stores an image with a purpose by publishing it with
`artifact_publish(path=..., purpose="coffee_image")`. A purpose is a lowercase
identifier (`[a-z][a-z0-9_]{0,63}`). Purposes that Cognis assigns itself, such as
`chat_input`, `action_input`, `tool_output` or `conversation_deliverable`, are rejected.
Without a purpose the image is stored as `artifact_publish`.

Other owner artifacts, uploads from other documents, non-image files, and null
values produce empty cells. Media uses the normal document media URL and access
check. Thumbnails open the shared image viewer. URLs are not accepted as table
image values.

### Comparison matrix and decision matrix
Purpose: compare alternatives or make trade-offs explicit. Include criteria and
avoid presenting an unweighted list as an objective decision.

![Comparison matrix block](../assets/screenshots/rich-deliverables/comparison_matrix.png)
![Decision matrix block](../assets/screenshots/rich-deliverables/decision_matrix.png)

Use `product_comparison`, not a matrix, when the alternatives are products to
buy.

### Product comparison
Purpose: a product search result. Declare each product once; the renderer
shows image-first product cards and then a comparison table built from the same
values, so a product never splits across a matrix, a card grid, and prose.

```json
{"type": "product_comparison", "title": "Five beds", "locale": "cs-CZ", "cta_label": "Do obchodu",
 "criteria": [{"key": "parent", "label": "Bedtime with a parent", "kind": "rating"},
              {"key": "price", "label": "Price", "kind": "price"},
              {"key": "risk", "label": "Watch out", "kind": "text"}],
 "products": [{"id": "lucky", "title": "Benlemi LUCKY 120×200", "brand": "Benlemi",
               "media": [{"ref": "att_…", "alt": "Wooden house bed", "credit": "Benlemi"}],
               "price": {"from": 8491, "to": 11090, "currency": "CZK", "note": "−10 % now"},
               "href": "https://www.benlemi.cz/…", "shop": "benlemi.cz",
               "recommended": true, "badge": "Pick", "summary": "One or two sentences.",
               "values": {"parent": {"score": 5, "label": "Excellent", "note": "a parent lies next to the child"},
                          "risk": "Needs ~2.1 m of free floor"},
               "pros": ["…"], "cons": ["…"]}]}
```

- `media` uses the normal authorized media references; the first image is the
  card image, further images form a swipeable strip, and every image opens the
  shared viewer.
- `price` is numeric with an ISO 4217 `currency`; `locale` controls the number
  and currency format. `href` must be an http(s) URL.
- `rating` criteria take `{score, label?, note?}` with `score` from 0 to `max`
  (default 5) and render as dots; `text` criteria take a short label; a `price`
  criterion shows the product price. Notes appear as tooltips on cards and as a
  detail line in the table.
- The recommended product is outlined in the cards and its table column is
  highlighted. Phones get one card per row and a horizontally scrolling table
  with a pinned criterion column.
- Composition hints flag products without an image or a price.

### Research answer, evidence report, and claim cards
Purpose: state evidence-backed conclusions. Connect claims to sources rather
than treating citations as decoration.

![Research answer block](../assets/screenshots/rich-deliverables/research_answer.png)
![Evidence report block](../assets/screenshots/rich-deliverables/evidence_report.png)
![Claim cards block](../assets/screenshots/rich-deliverables/claim_cards.png)

### Chart
Purpose: show a real multi-point quantitative series. Do not use a chart for
one or two categorical facts; use metrics or a table instead.

Hovering shows the chart tooltip only. Below the chart, the collapsible
"Chart data table" lists every value. It ends with the provenance line: `source`
(linked to `source_url` when present) and `observed_at`. When a series is
bound or queried from a `data_sources` artifact the reader may open, the line
also links that artifact in the Library. Share-link guests do not get that
link. Static exports print the expanded table with the same line after it.

![Line chart block](../assets/screenshots/rich-deliverables/chart-line.png)

#### Time series

Time series charts work like Grafana time series panels.

- When every `x` of a line, area or sparkline chart is an ISO date or datetime,
  the x-axis is a time axis and you do not have to set `x_axis.type: "time"`.
  Points are placed by time: two readings nine days apart sit closer than two
  readings two years apart. Tick labels follow the visible range (`10:15`,
  `03/14`, `2026-03`, `2026`) in the document `timezone`. Bar charts and an
  explicit `x_axis.type: "category"` keep one evenly spaced slot per value.
- `time_bucket` groups points into fixed intervals, like Grafana's
  `$__interval`:

  | Field | Values | Default |
  |---|---|---|
  | `interval` | `auto`; a positive integer and `ms`, `s`, `m`, `h`, `d`, `w`, `M` or `y` (`30s`, `15m`, `6h`, `1w`, `3M`, `1y`); `>` and an interval for auto with that minimum (`>1d`) | `auto` |
  | `aggregate` | `last`, `first`, `sum`, `avg`, `min`, `max`, `count` | `avg` |
  | `fill` | `connect` joins the buckets around an empty one, `null` leaves a gap, `zero` draws 0 | `connect` |

  `auto` picks the interval from the visible range and the chart width, so a
  wider chart shows finer buckets. Days, weeks (from Monday), months and years
  start on calendar boundaries in the document timezone. A series can set its own
  `aggregate`. Use `last` for cumulative readings such as an odometer and `sum`
  for amounts such as costs. `time_bucket` works on line, area, sparkline and bar
  charts, and the x values must be ISO dates or datetimes.

```json
{
  "type": "chart", "spec_version": "cognis.chart.v1", "chart_type": "line",
  "title": "Odometer",
  "time_bucket": {"interval": "1M", "aggregate": "last"},
  "series": {"query": "SELECT strftime(d, '%Y-%m-%d') AS x, km AS y FROM readings ORDER BY d"}
}
```

#### Series colours

A series or donut category keeps one colour across every chart of a document,
on every page, whichever other series a chart shows and when a reader isolates
or hides series. The key is the name, ignoring case, spacing and diacritics, so
"Jídlo a potraviny" and "jidlo a potraviny" match. Each key gets one slot of the
active theme's chart palette, so light, dark and every theme family still apply.
Static HTML and PDF exports use the same assignment.

Pin a colour with `chart_colors` on the document, or `series_colors` on one
chart, which wins over the document. Both map a series or category name to a
colour:

```json
{"chart_colors": {"Jídlo a potraviny": "teal", "Hypotéka": "#b91c1c"}}
```

- A hue token is `red`, `orange`, `amber`, `yellow`, `lime`, `green`, `teal`,
  `cyan`, `sky`, `blue`, `indigo`, `violet`, `purple`, `pink`, `rose`, `slate`,
  or the neutrals `black`, `gray`, `white`. Each theme renders it in its own
  character: Paper as muted inks with a warm carbon for `black`, Gruvbox from
  its own colours, dark themes as luminous tones. Prefer hue tokens.
- An exact `#rrggbb` renders as written in every theme. Use it only for brand
  or semantic colours. A colour that is hard to see on the light or dark reader
  background gets a composition hint.

Series written in the document take slots around each other without
collisions, in the stable hash order of their names, so the same names give the
same colours after a reload or in a new revision. Names that live evaluation
produces (bound or queried series) each take a slot around those, on their
own, so a name keeps its colour whichever page is open and whatever the params.

Limits:

- Two evaluated names can land on the same slot. A chart that shows both
  gives the later one another colour, which other charts do not repeat.
- A new written series can take a slot another written series had to give way
  to, so editing the document can move that one. Pinned names never move.
- The palette has 36 slots; beyond 36 names colours repeat.
- A chart with its own `palette_token` shows each slot in that palette, so its
  series differ from the same series in other charts. Pin a colour when it
  must match.
- A trailing catch-all donut slice (`Other`, `Ostatní`, …) stays neutral
  unless pinned.

### Bar chart

Use bars to compare a small number of categories.

![Bar chart block](../assets/screenshots/rich-deliverables/chart-bar.png)

### Donut chart

Use a donut (the supported pie-style chart) for a small, meaningful
composition. Avoid it when exact comparison matters more than share.

![Donut chart block](../assets/screenshots/rich-deliverables/chart-donut.png)

### Stacked bar chart

Use stacked bars to show a total and its components across categories.

![Stacked bar chart block](../assets/screenshots/rich-deliverables/chart-stacked_bar.png)

### Source list
Purpose: provide document-level references and provenance.

![Source list block](../assets/screenshots/rich-deliverables/source_list.png)

## Media and technical content

### Figure and gallery
Purpose: show one annotated visual or a related collection of visuals. Provide
useful alternative text and only reference authorized media.

Inline figures and card images retain their natural proportions and never
enlarge beyond their intrinsic CSS size. Large images shrink to the available
width without cropping. Card media `width` and `height` constrain the image
rather than enlarging it. A `card` with `variant: "visual"` shows its image
above the text, never behind it, with the same sizing rules.

A gallery is a thumbnail grid on wide screens and a horizontal swipe strip on
phones. Figures, galleries, card images, product images, and table image cells
all open the same image viewer, which pages through the images of the same
block with arrows, keys, or a swipe, supports pinch zoom, and shows the caption
and credit with the source link.

![Figure block](../assets/screenshots/rich-deliverables/figure.png)
![Gallery block](../assets/screenshots/rich-deliverables/gallery.png)

### Code and Mermaid
Purpose: show a literal snippet or a renderer-generated diagram. Keep a
textual explanation in surrounding content for non-visual targets. A Mermaid
diagram scales down to the content width at its own aspect ratio; selecting it
opens it in the image viewer, which zooms and pans.

![Code block](../assets/screenshots/rich-deliverables/code.png)
![Mermaid block](../assets/screenshots/rich-deliverables/mermaid.png)

### Link and link preview
Purpose: point readers to an action or external context. Use a preview only
when its metadata helps the reader decide whether to open it.

![Link block](../assets/screenshots/rich-deliverables/link.png)
![Link preview block](../assets/screenshots/rich-deliverables/link_preview.png)

### Custom
Purpose: a visualization or interaction no other block provides, written by the
agent as HTML, CSS and JavaScript and run in a network-free sandbox. It reads
only its declared data and params and runs only its declared actions; exports
show its fallback. See [Custom blocks](rich-deliverables.md#custom-blocks).

## Regeneration

Run the focused browser suite to verify coverage:

```bash
cd ui
npx playwright test e2e/rich-deliverable-doc-assets.spec.ts --project=chromium
```

To intentionally update the committed images:

```bash
UPDATE_RICH_DOC_ASSETS=1 npx playwright test e2e/rich-deliverable-doc-assets.spec.ts --project=chromium --update-snapshots
```

Review the PNG diff together with the renderer change. The asset update is
evidence of an intentional visual change, not a replacement for visual review.
