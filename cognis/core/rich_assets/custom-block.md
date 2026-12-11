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
  "links": ["kofio.cz", "youtube.com"],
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
- `links`: up to 16 lowercase host names (`kofio.cz`, not a URL) that
  `cognis.openLink` may open; each covers its subdomains, so `youtube.com` also
  covers `www.youtube.com`.
- `libraries`: `chartjs` (Chart.js 4, global `Chart`) and `d3` (d3 7, global
  `d3`), served by Cognis with integrity checks. Nothing else loads.
- `assets`: images and fonts by reference, `{"logo": "art_…", "brand": "art_…"}`.
  Publish each file with `artifact_publish` and name its exact revision; do
  not inline base64 into the source. PNG, JPEG, GIF, WebP, AVIF, SVG and WOFF2,
  recognized from the bytes; at most 1 MiB each, 4 MiB per block, 32 names
  (identifiers). Like `data_sources`, every read is authorized for the
  authoring agent and conversation, so link readers see the assets whenever
  they see the document; a new revision keeps the references. The view gets
  `cognis.assets.logo` as a `data:` URL (`img.src = cognis.assets.logo`),
  CSS `var(--cognis-asset-logo)` as its `url(…)` (`background-image:
  var(--cognis-asset-logo)`), and each font as `font-family: brand`, loaded
  before the source runs. Exports show the fallback, as for every custom block.
- `fallback` (Markdown) and optional `media` image: what exports, channels and
  any viewer that cannot run the view show.
- At most eight custom blocks per document; prefer one.

## Sandbox

The source runs in an opaque-origin sandbox that blocks `fetch`, XHR,
WebSocket, WebRTC, external scripts, stylesheets, images and fonts, nested
frames, forms, popups, storage, cookies and navigation. Inline images as `data:`
URLs. A navigation attempt closes the view, and `<a href>` or `window.open`
do nothing; open external pages with `cognis.openLink`. The view never sees other data,
credentials, artifact IDs or URLs. You are responsible for the code you write:
declare only the data the view needs.

## `window.cognis`

```js
cognis.data            // the evaluated `data` values; the last ones while reloading
cognis.params          // declared params, current values
cognis.status          // "fresh", "stale", "loading", "failed" …
cognis.canAct          // whether this reader may run the declared actions
cognis.actions         // {name: {label, description, confirm, one_click, inputs}}
cognis.theme           // {mode: "light"|"dark", tokens, series}
cognis.assets          // {name: "data:image/png;base64,…"} for the declared assets
cognis.on('data' | 'params' | 'status' | 'theme' | 'action', listener) // returns unsubscribe
await cognis.setParam('process', 'Washed')   // or setParams({...}); rejects what evaluation would
await cognis.runAction('log_brew', {grams: 18}) // only from a click or key press in the view
cognis.resize(640)     // fixed height; otherwise the frame follows the content
await cognis.openLink('https://www.kofio.cz/kava/etiopie') // new tab; declared host, click/key press only
```

`openLink(url)` opens an `http`/`https` URL whose host is in `links` (or a
subdomain of one) in a new tab, without opener or referrer. Call it directly in
a `click` or `keydown` handler of the view: like `runAction`, one gesture opens
at most one tab. It rejects an undeclared host, credentials in the URL or a call
without a gesture with a readable message. Render a link as a button that calls
it, e.g. `button.onclick = () => cognis.openLink(url).catch(e => show(e.message))`.

`on('data')` and `on('params')` fire immediately with current values and again
on every live update. `runAction` resolves when the run is admitted
(`{status, run_id}`); later `action` events report `completed` or `failed`.
One click or key press handles at most one request. The viewer then asks the
reader to confirm the run in its own dialog, showing the action, every input and
every param as submitted, so design the control as the last step before that
dialog. Give date range inputs as two ISO instants with an offset, not a preset.

One-click: an action with `"confirm_in_view": false` (in the document's
`actions`, `cognis.actions[name].one_click` is then true) runs on the click with
no dialog, for **everyone who may act**, link visitors included. Use it only for
low-risk, easily reversed changes. Admission joins an identical request (same
action, inputs and params by the same person) to a queued or running run or to
one admitted in the last 5 s. A workflow action can also declare `"idempotent":
true` to reuse its latest identical completed run if the workflow definition
still matches and no other document or data source revisions appeared around
or since admission. Do not opt in for a toggle or other repeatable change.
Then `runAction` resolves with `joined` (`in_flight`, `debounced`
or `unchanged`); for an `unchanged` or finished run its `status` is already
`completed` or `failed` and no `action` event follows. Show the view's own
pending state on the click; the run status line below the view stays.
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

Background: the view's `html` and `body` are **transparent by default**, in light
and dark, so the block sits on the document's own surface like a native block and
rounded cards show the document behind their corners, not a square. The frame's
`color-scheme` follows the document theme. To paint an opaque background, set it
yourself, e.g. `html { background: var(--cognis-surface); }`; there is no other
switch. Do not rely on a dark or light default behind transparent areas.

## Checklist

1. Confirm that no block, chart, table, filter or action card covers the need.
2. Declare `data`, `params` and `actions` explicitly; the view gets nothing else.
3. Lay out for 320 px and up without horizontal scrolling; use theme variables.
4. Disable controls while `cognis.canAct` is false; show admission and
   cancellation errors (a rejected `runAction` carries a readable message).
5. Write a `fallback` that says what the view does, and set a height.
6. After publishing, test the view itself: `artifact_read(rendered=true)` shows
   only the fallback. Call `deliverable_custom_preview(deliverable_id, block?,
   params?, theme?)` from work in the document's project (or outside any
   project for a private document), open `artifact_get_url(mode="view")` with
   `&raw=1` appended in the executor browser, screenshot light and dark at
   320 px and desktop widths, and click the controls (they are in a nested
   frame). Read `window.__cognisPreview.errors` and `.requests` on the top page:
   each request shows what the viewer would get (params, action and inputs,
   link) and whether a gesture was active. Nothing runs, data is not
   re-evaluated and input values are not checked in the preview; call the tool
   again with other `params`, use `__cognisPreview.setState({status: 'failed',
   error: '...'})` and `finishRun(run_id, 'failed')` for the other states, and
   test a real run, including its input checks, with `deliverable_action_run`.
