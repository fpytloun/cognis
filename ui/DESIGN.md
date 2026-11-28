# Cognis UI vocabulary

Read this before changing a screen. Compose from `src/lib/components/ui`;
fix inconsistency in touched code without restyling unrelated screens.

## Components

- `Button`: actions, with existing variants and sizes. `variant="link"` with
  `size="inline"` opens detail from a row, legend or list item. `Input`: labelled input.
- `AccessibleTabs`: page views, keyboard navigation and sticky navigation.
  `SegmentedControl`: related choices within one view.
- `Card`: grouped surface. `Panel`: titled data section built on Card, with
  accessible region name and an optional actions snippet.
- `Stat`: headline value, one baseline, optional click target and semantic tone.
- `Badge` / `StatusBadge`: compact state, not decoration.
- `DataTable`: lookup, numeric comparison, sorting and row actions.
- `ConfirmDialog`, `BlockingDialog`, `Sheet`, `Popover`, `Tooltip`:
  confirmation, blocking decisions, detail and contextual help.

Keep Usage's Forecast, Work ranking, grouped limits, request log, client
grouping and service drill-down. Extend their current owners, not older local
screen variants. Select, textarea and reusable loading/empty primitives are not
currently in this vocabulary. If a primitive is missing, add it here once,
with keyboard, focus, disabled, light/dark and narrow-screen states.

## Scales and tokens

`src/lib/theme/tokens.css`, `src/app.css` and `tailwind.config.ts` own the
scales. Use semantic aliases, not raw colours or arbitrary pixel font sizes.

- Type: `text-xs` (0.75rem), `text-sm` (0.875rem), `text-base` (1rem),
  `text-lg` (1.125rem), `text-xl` (1.25rem), `text-2xl` (1.5rem).
  Use tabular figures for quantities; monospace for identifiers.
- Spacing: quarter-rem steps; prefer 1, 2, 3, 4, 5, 6 and 8 (0.25–2rem).
  Reflow rather than reducing type on narrow screens.
- Radius: keep the primitive's radius. Card, Panel and Stat share the Card
  surface; controls use their shared control radius; Badge is full.
  Do not add a local border, radius, shadow or card/pill recipe.
- Colour: `foreground`, `secondary`, `muted`, `canvas`, `surface`, `raised`,
  `inset`, `separator`, `control-border`, `accent` and semantic `success`,
  `warning`, `danger`, `info` and their subtle/border pairs.
  Use chart-series tokens for categories, not status colours.
- Rich charts: series colours come from `rich-chart-colors.ts`, derived from the
  active theme and skin (accent, danger, warning, surface), never fixed hex. A
  series name hashes to one palette slot, so it keeps its colour in every chart
  of a document, whatever the other series, order or isolation. The legend
  isolates on click (Cmd/Ctrl-click or long-press adds), becomes a sortable
  table for many series and collapses on narrow charts; the tooltip uses the
  popover surface.

Document TOCs share `src/lib/theme/document-toc.css`: indentation belongs to
the label, while hover, current-location and focus span the full row. Keep
coarse-pointer rows at least 44px tall. Paper uses quieter neutral row fills;
Classic retains compact app controls. Rich readers map their own palette into
the shared row tokens.

Exception: a document in a dashboard workspace window has no capsule of its own. The same controls
(`components/document/DocumentControls.svelte`) render in the window's title bar between the window
title and its panel toggle, which also shows and hides the document's sidebar; the window supplies the
one close button. Documents opt in with `hostable` on `DocumentToolbar`.

Every full document view (Rich in chat fullscreen, Library, windows, standalone and
shared pages; Markdown, text, image, PDF and other files) uses
`components/document/DocumentToolbar.svelte`: one floating capsule, never a full-width
bar. The contents toggle is on the left and opens its panel from the left; comments
(with the open count), listen, ⋯ and close are on the right, all in the shared
`document-icon-action` size. The capsule is translucent and blurred, like a browser
toolbar, with no backing band; the sticky page bar uses the same surface. The title
stays out until the document's own title has scrolled away (files with no title show
their name from the start); it opens the contents as a dropdown (a "Top" entry, then
the sections), and scrolls to the top when the document has no contents. At every
width the capsule hides while reading down and returns on scrolling up, at the top and
end, on focus and while a menu or the contents list is open. It publishes
`--doc-toolbar-offset` and `--doc-toolbar-clearance` on its scope for anchors and
sticky page bars. A capsule has one contents toggle: none while the contents are open
as a side column (which has its own), and no capsule at all when it would hold nothing
(a static export). The inline chat card keeps its own compact header and does not use it.

The Rich viewer's variant (`flat`): at rest the toolbar is a full-width control row, with the document's
icon as a rounded tile left of its title (one title line tall, centred on the first line, a long title wraps
beside it) and the page tabs below; scrolling turns it into the capsule above, which takes over the icon and
title. At every width the tabs scroll away with the header and the pages move into the title menu (each with
its tab icon; "Top" ends with an arrow); there is no docked second row. On a phone Chat moves into ⋯ and the
Contents toggle gives way to the title. Switching a page (tabs, menu, link, Back) scrolls the reader's own
scroller to the top, instantly with reduced motion, and focuses the new page's heading. A document's `viewer_identity.accent` drives
only the header wash (full-bleed, from the very top edge, fading into the page), the active tab, eyebrows,
links, buttons and focus rings, never the page or card surfaces.

The Details toggle (`DocumentDetailsToggle`, exported from `components/document`) is an info icon immediately
left of close. It is always visible on a desktop (the sidebar has no collapse button of its own then); on a phone it is in the resting header and in the capsule
only while the data is stale (amber badge) or failed (red badge), where a press opens Live status; otherwise
Details is one plain ⋯ entry. Freshness has no dot or text of its own: it lives in Details → Live status.
A host that draws the toolbar's actions itself (a window title bar) renders this one control (`open`,
`onToggle`, `badge`) and sets `detailsInHost` on the document so it does not draw a second.

Contents and Details open collapsed at every width; only a deliberate toggle is remembered
(`components/document/panel-preferences.ts`, never the default). On a phone the Details sidebar is a full-screen sheet above the toolbar and capsule (own header and close,
focus moves in and returns, nothing scrolls behind it). A full-screen reader owns its colours under the system
bars: the status bar takes the header wash's colour, the area under the browser toolbar its surface, both
released on close, and its content is padded by the safe-area insets.

Presentation follows the content kind and is decided once, by `readerPresentation` in `$lib/library`: Rich
deliverables (dashboards, reports, pulses, apps) open edge to edge at every width (no inset, frame or backdrop;
the content column keeps its readable width), prose (Markdown, plain, HTML) opens in a modal of reading width,
and images, JSON, code, audio, video, PDF and other files in a large modal. Dashboard workspace windows and the
inline chat card are unchanged.

## One status vocabulary

`src/lib/status.ts` owns presentation; `StatusBadge` composes Badge.
Failed/error is red; degraded/partial/at-risk is amber; verified ready/completed
is green; running is blue. Unknown, stale, disabled and cancelled are neutral.
Observed start means **Outcome unknown**, not verified running or success.
Pair colour with text/icon. Keep data quality separate from freshness:
partial data remains visible even when stale. Missing evidence is an em dash
or Unknown, never zero or healthy. Numerical thresholds belong to the metric
owner; do not create another local status-to-colour dictionary.

## Copy and errors

State facts and offer actions. Say one fact once. Mark money with one short
Estimated label; show in-progress work separately from closed totals.
Keep useful forecasts and scope controls. Remove paragraphs that explain the
capture pipeline, defend the system, give negative guarantees, or repeat labels.
Put definitions in tooltips or documentation, not explanatory paragraphs.

Errors name the failed operation and safe reason, show a correlation/reference
ID when available, and offer a recovery action. Never display or log arbitrary
upstream bodies, SQL parameters, prompts, message/tool content or secrets.
Log bounded protocol metadata and normalized reasons under AGENTS.md rules.

`npm run lint:design` checks added production lines against the merge base
with `origin/main`; existing debt stays out. `DESIGN_LINT_BASE` selects an
explicit comparison base. Tests and synthetic fixtures are excluded.
The guard is deliberately a small heuristic, not a UI parser.
