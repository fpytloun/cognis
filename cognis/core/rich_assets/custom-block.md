# Custom block

Use `custom` only for a visualization or interaction that no Rich block
provides: a brew-ratio or loan calculator, a simulator with sliders, a bespoke
chart such as a sankey or a radial calendar, a small game or a guided picker.
Do not use it for anything an existing block does. Built-in blocks follow the
reader's theme, search, translation, accessibility, PDF, HTML and Markdown
exports; a custom block shows only its fallback there.

## Contract

```json
{
  "type": "custom",
  "title": "Brew-ratio planner",
  "source": "<style>…</style><div id=app></div><script>…</script>",
  "height": 520,
  "libraries": ["chartjs"],
  "data": {
    "stock": {"bind": "{{ data.state.grams }}"},
    "days": {"query": "SELECT day, sum(grams) AS grams FROM brews GROUP BY day ORDER BY day DESC LIMIT 14"}
  },
  "params": ["process"],
  "actions": ["log_brew"],
  "fallback": "**Brew-ratio planner.** Open the live document to plan and log a brew."
}
```

- `source` is an HTML fragment or document with inline CSS and JS, up to 64 KiB.
  For larger code publish one `text/html` artifact (up to 1 MiB) with
  `artifact_publish` and set `source_artifact` to its exact `art_` ID instead.
- Size: `height` (80–2000 CSS px, the frame then follows its content),
  `aspect_ratio` such as `"16:9"`, or `fill: true` when the block is the only
  block of a `pages` page and should use the viewport. Use one of them.
- `data`: named `bind`/`query` definitions over the document's `data_sources`,
  the same evaluator as other blocks. Results are capped at 1 MiB per block.
- `params`: declared document params the view may read and set. Custom `data`
  and `params` need declared `data_sources`.
- `actions`: declared document actions the view may run. File inputs are not
  available to custom views; use an action card for uploads.
- `libraries`: `chartjs` (Chart.js 4, global `Chart`) and `d3` (d3 7, global
  `d3`), served by Cognis with integrity checks. Nothing else loads.
- `fallback` (Markdown) and optional `media` image: what exports, channels and
  any viewer that cannot run the view show.
- At most eight custom blocks per document; prefer one.

## Sandbox

The source runs in an opaque-origin sandbox that blocks `fetch`, XHR,
WebSocket, WebRTC, external scripts, stylesheets, images and fonts, nested
frames, forms, popups, storage, cookies and navigation. Inline images as `data:`
URLs. A navigation attempt closes the view. The view never sees other data,
credentials, artifact IDs or URLs. You are responsible for the code you write:
declare only the data the view needs.

## `window.cognis`

```js
cognis.data            // the evaluated `data` values; the last ones while reloading
cognis.params          // declared params, current values
cognis.status          // "fresh", "stale", "loading", "failed" …
cognis.canAct          // whether this reader may run the declared actions
cognis.actions         // {name: {label, description, confirm, inputs}}
cognis.theme           // {mode: "light"|"dark", tokens, series}
cognis.on('data' | 'params' | 'status' | 'theme' | 'action', listener) // returns unsubscribe
await cognis.setParam('process', 'Washed')   // or setParams({...}); rejects what evaluation would
await cognis.runAction('log_brew', {grams: 18}) // only from a click or key press in the view
cognis.resize(640)     // fixed height; otherwise the frame follows the content
```

`on('data')` and `on('params')` fire immediately with current values and again
on every live update. `runAction` resolves when the run is admitted
(`{status, run_id}`); later `action` events report `completed` or `failed`.
One click or key press handles at most one request. The viewer then asks the
reader to confirm the run in its own dialog, showing the action, every input and
every param as submitted, so design the control as the last step before that
dialog. Give date range inputs as two ISO instants with an offset, not a preset.
A run is refused while data is unavailable. The normal admission still applies:
permissions, **Allow actions** on links, idempotency, rate limits and the run
audit. Date range params are a preset within the declared span or two ISO
instants with an offset.

Theme variables on `:root`: `--cognis-surface`, `--cognis-surface-raised`,
`--cognis-text`, `--cognis-text-secondary`, `--cognis-muted`, `--cognis-line`,
`--cognis-accent`, `--cognis-positive`, `--cognis-warning`, `--cognis-critical`,
`--cognis-info`, `--cognis-font-sans`, `--cognis-font-mono`, `--cognis-radius`
and `--cognis-series-1` … `--cognis-series-8`. `html[data-theme]` is `light` or
`dark`. Use them instead of fixed colours so the view matches the document.

## Checklist

1. Confirm that no block, chart, table, filter or action card covers the need.
2. Declare `data`, `params` and `actions` explicitly; the view gets nothing else.
3. Lay out for 320 px and up without horizontal scrolling; use theme variables.
4. Disable controls while `cognis.canAct` is false; show admission and
   cancellation errors (a rejected `runAction` carries a readable message).
5. Write a `fallback` that says what the view does, and set a height.
6. Inspect `artifact_read(rendered=true)` in a draft before publishing.
