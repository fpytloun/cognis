# Family tree (genealogy blocks)

Four blocks turn a live Rich document into a family-tree app: `family_tree`
(pan-and-zoom pedigree with photo cards), `person_profile` (the person card that
opens when someone is clicked), `person_grid` (searchable people with photos) and
`photo_grid` (photo wall with a lightbox). They work in any Rich document with
`data_sources`; nothing is genealogy-specific in storage. You map your own data
(Gramps ledger, spreadsheet, JSON) to the row shapes below with ordinary
`{"query": "…"}` or `{"bind": "…"}` definitions, exactly like a `data_table`.

Use them for a family tree people browse and edit. Do not use them for org
charts or other hierarchies without photos and life dates.

## Document shape

```json
{
  "type": "report",
  "title": "Rodokmen",
  "language": "cs",
  "metadata": {"canvas": "wide", "viewer_identity": {"accent": "teal"}},
  "data_sources": {"ledger": {"artifact": "art_…"}},
  "params": {
    "focus": {"type": "text", "max_length": 32, "default": "", "transient": true},
    "person": {"type": "text", "max_length": 32, "transient": true}
  },
  "actions": {"edit_person": {"…": "…"}},
  "pages": [
    {"id": "strom", "title": "Strom", "icon": "tree", "blocks": [
      {"type": "family_tree", "fill": true, "image_purpose": "family_photo",
       "people": {"query": "…"}, "parents": {"query": "…"}, "partners": {"query": "…"},
       "home": {"query": "SELECT coalesce((SELECT person FROM ledger.reader WHERE email = $viewer_email), 'I0001') AS id"},
       "focus_param": "focus", "open_param": "person"},
      {"type": "person_profile", "param": "person", "focus_param": "focus", "tree_page": "strom",
       "image_purpose": "family_photo", "person": {"query": "…"}, "…": "…"}
    ]},
    {"id": "lide", "title": "Lidé", "icon": "people", "blocks": [
      {"type": "person_grid", "image_purpose": "family_photo", "people": {"query": "…"},
       "open_param": "person"},
      {"type": "person_profile", "…": "same definition as above"}
    ]}
  ]
}
```

- Use `type: "report"` with `metadata.canvas: "wide"`. The `dashboard` type
  requires metrics and tables, which a family tree does not need.
- `language` (`cs` or `en`) sets the labels the blocks write themselves
  (search, sections, "Zobrazit ve stromu", counts). Omitted, the reader's
  browser language decides.
- Page `icon` names that fit: `tree`, `people`, `image`, `place`, `calendar`.
- Two text params carry the navigation: `focus` (who the tree centres on) and
  `person` (whose card is open; empty means closed). Mark both
  `"transient": true`: a chosen value lives in the URL and in shared view links,
  but not among a reader's remembered filters, and changing it keeps the current
  page on screen while the new data loads.
- Put the same `person_profile` on every page that sets `person` (tree, people,
  photos, any table with a person link). It renders nothing on the page itself:
  it is a side panel on wide screens and a bottom sheet on phones.

## Opening on the reader's own person

Keep the mapping from Cognis accounts to people in your own data, for example a
`reader(email, person)` table in the ledger (emails lower case), and give the
`family_tree` a `home` query. In that query, and only there, `$viewer_email` is
the signed-in reader's Cognis email in lower case; it is an empty string for
share-link readers. The query returns at most one row with an `id`:

```sql
SELECT coalesce(
  (SELECT person FROM ledger.reader WHERE email = $viewer_email),
  'I500999'                -- everyone else: the family's chosen starting person
) AS id
```

While `focus` is empty the tree centres on that person, and the house button
returns to it. Keep the `focus` param's `default` empty: a non-empty default
would win over `home`. The mapping never leaves the server: readers receive only
their own row, a share link opens on the fallback, and documents that use `home`
are evaluated and cached per reader. Using `$viewer_email` in any other query
fails that block (and publication).

## Photos and who may load them

A photo is an artifact ID (`art_…`) in a `photo` column. Declare the photos'
artifact purpose on each block as `image_purpose`, for example
`"image_purpose": "family_photo"`. That declaration is the grant, the same as an
image column of a `data_table`: every reader of the document (including link
readers) may load the document owner's raster images of that purpose (PNG,
JPEG, GIF, WebP, up to 10 MiB). Images of other purposes or other owners never
load; their cards show the neutral silhouette. Upload photos with that purpose
(for example through an action with a file input that saves them with
`purpose: "family_photo"`; an input accepting `image/jpeg` also takes iPhone
photos, HEIC arrives as JPEG). The viewer requests downsized copies (160–320 px for
cards, the original in the lightbox), so large scans are fine.

Documents of a `person_profile` (register entries, marriage certificates,
letters) use their own grant: `"document_purpose": "family_document"` on the
profile lets every reader load the owner's PDFs and raster images (PNG, JPEG,
GIF, WebP) of that purpose, up to 20 MiB, the size of an action file upload.
The photo purpose never grants documents and the document purpose never grants
photos, so keep them separate purposes.

## Profile photo and avatar crop

Every row with a `photo` column (`people` of `family_tree` and `person_grid`,
`person` and `relatives` of `person_profile`, also `photos` rows) may carry
`photo_crop`: `[x1, y1, x2, y2]`, the top left and bottom right corners in
percent of the photo's width and height (0-100, `x1 < x2`, `y1 < y2`). That is
the shape of a Gramps media reference region (`corner1_x, corner1_y,
corner2_x, corner2_y`). Avatars (tree cards, grid cards, the profile header,
relatives, search results) show only that part, scaled to cover the square and
centred on it; a crop that is not square shows its centre. Without
`photo_crop` (or with null) an avatar shows the photo's upper middle as
before. Anything else (three numbers, text, values outside 0-100, reversed
corners) fails the block, so emit null for media without a region. The photo
wall and the profile's photo thumbnails keep showing whole photos.

The person's main photo is the `photo` of the `person` (and `people`) row, so
the data decides it (in Gramps the first media reference). To let readers pick
and crop it, declare an action with an `image_crop` input and offer it as row
actions of the `photos` section:

```json
"actions": {
  "set_profile_photo": {"label": "Nastavit jako profilovou", "workflow": "…",
    "inputs": {"person": {"type": "text", "max_length": 64, "required": true},
               "media": {"type": "text", "max_length": 64, "required": true},
               "crop": {"type": "image_crop", "label": "Výřez"}}},
  "edit_profile_crop": {"label": "Upravit výřez", "workflow": "…", "inputs": {…same…}}
},
"row_actions": {"photos": [
  {"run": "set_profile_photo", "label": "Nastavit jako profilovou", "icon": "check",
   "inputs": {"person": "person", "media": "id", "crop": "photo"},
   "when": {"column": "primary", "equals": false}},
  {"run": "edit_profile_crop", "label": "Upravit výřez", "icon": "pencil",
   "inputs": {"person": "person", "media": "id", "crop": "photo"},
   "when": {"column": "primary", "equals": true}}
]}
```

Here the `photos` rows carry `person`, `id` (the media handle), `photo`,
`primary` (boolean) and the person's current `photo_crop` for that photo. The
crop input mapped to `photo` shows that photo in a square frame (drag, wheel,
pinch, slider, arrow keys) starting from the row's `photo_crop`, and the
workflow receives `crop` as four numbers in percent, rounded to hundredths.
The workflow must check that the media belongs to the person, then store the
reference first with that region. The full input contract is in the guide
("Image crop inputs").

## family_tree

| Field | Required | Meaning |
|---|---|---|
| `people` | yes | Rows: `id` (text or integer, unique), `name`, optional `birth`, `death` (display text such as `1890` or `asi 1890`; the first 3–4 digit number orders siblings), `gender` (`M`, `F`, anything else is unknown), `photo` (`art_…` or null), `photo_crop` (see above), `living` (boolean). |
| `parents` | yes | Rows `child`, `parent` (person ids) and optional `relation`: `birth`, `adopted`, `step`, `foster` or `unknown`. A missing or null `relation` is `birth`, so rows without the column keep working. Any other value fails the block. Order of rows does not matter; fathers draw left of mothers. The same child and parent in several rows (one per Gramps family) keep the strongest relation, in the order birth, unknown, adopted, step, foster. |
| `partners` | no | Rows `a`, `b` (person ids). Parents of a child in the same relation (both birth, both adoptive, ...) are partners even without a row. |
| `home` | no | `{"query": …}` returning at most one row `id`: whom the tree centres on while `focus` is empty; `$viewer_email` is bound here only (see above). |
| `focus_param` | yes | Declared text param with the focused person id (default `""`). |
| `open_param` | no | Declared text param a click on a card sets (opens the profile). Without it a click refocuses. |
| `ancestors` | no | Generations above the focus, 1–8, default 3. |
| `descendants` | no | Generations below the focus, 0–6, default 2. |
| `fill` / `height` | no | `fill: true` uses the viewport below the page bar; or a `height` of 240–2000 px (default 560). |
| `image_purpose`, `title`, `fallback` | no | Photo grant; accessible title; Markdown for PDF/HTML/Markdown exports. |

### How the tree draws a family

- **Couples.** Partners stand next to each other, joined by a coloured couple line
  with a ring mark. The focus and its partners form one unit: the first partner
  on the spouse side (right of a man, left of a woman), further partners on the
  other side. Every child hangs from the couple it belongs to; a child with one
  known parent hangs from that parent alone.
- **Siblings.** Full siblings stand apart from the focus's couple unit, on the
  side away from its first partner, ordered by birth, and hang from the parents'
  couple. A half sibling (another pair of parents) hangs from its own couple:
  its other parent stands beside the shared parent in the parents' row, and the
  half sibling stands on that side.
- **Parent relations.** A child's own line of ancestors continues through its
  birth parents (when it has none, through its strongest other group). Other
  parent groups (adoptive, step, foster) stand in the same row beside the parent
  they partner, without their own ancestors, and their line to the child is
  dashed and labelled in the document `language` (cs: adoptivní, nevlastní,
  pěstoun, neurčeno; en: adopted, step, foster, unspecified); the label sits
  right under that group's cards. Focus such a parent to see their own
  ancestors. A dashed line inside a couple's family (a step child of one
  partner) is labelled on the child's line.
- **Several partners.** Every couple is joined, also a third partner standing
  beyond another one (an arc above the row). A person shown twice (two brothers
  who both married the same person) is joined only within the family where
  each card stands.
- **Phones.** On narrow screens the tree shows up to two generations of
  ancestors, and only the parents when the grandparents would push them off
  the screen (the chevrons on the parents continue upwards). The search and
  buttons sit in a bar above the tree, the tree is at least 440 px tall, and it
  opens with the focus and its parents in view at a readable size.

Cards show the photo (or silhouette), name and life span. Readers drag or use the arrow keys to pan, pinch, Ctrl/⌘ +
wheel or the buttons to zoom, and find anyone by name (accent-insensitive). The
crosshair on a card, "Zobrazit ve stromu" in a profile and the chevrons on
cards with more ancestors or descendants refocus with an animated transition;
the house button returns to the reader's own person. Load all people once (the
query should not reference `$focus`); refocusing then needs no new rows. Each
row costs about 100 bytes: 1,000 people are about 100 KB.

## person_profile

| Field | Required | Rows (evaluate for the selected person, e.g. `WHERE id = $person`) |
|---|---|---|
| `param` | yes | Declared text param with the shown person id. |
| `person` | yes | At most one row: `id`, `name`, optional `birth`, `death`, `gender`, `photo`, `photo_crop`, `birth_text`, `birth_place`, `death_text`, `death_place`, `subtitle`. No row while `param` is empty is normal. |
| `facts` | no | `label`, `value` (also `id` for row actions). |
| `events` | no | `label`, optional `date`, `place`, `description`, `id`. Order them yourself (by a sortable date). |
| `relatives` | no | `relation` (`parent`, `partner`, `sibling`, `child`), `id`, `name`, optional `birth`, `death`, `gender`, `photo`, `photo_crop`, `note` (e.g. "adopted"). Clicking one opens their card. |
| `photos` | no | `photo` (`art_…`), optional `caption`, `id`, `photo_crop` and any columns row actions map (e.g. `primary`). Opens the shared lightbox. |
| `documents` | no | `id` (string or integer), `artifact` (`art_…`), `title`, optional `date`, `kind` (e.g. "matrika", "oddací list", "dopis"), `mime_type`. Needs `document_purpose`. |
| `document_purpose` | with `documents` | Artifact purpose of the documents (not `action_input`); the grant described above. |
| `notes` | no | `text`, optional `title`, `id`. Line breaks are kept. |
| `sources` | no | `title`, optional `detail`, `date`, `confidence`, `id`. |
| `focus_param` | no | The tree's focus param: adds "Zobrazit ve stromu". |
| `tree_page` | no | Page id of the tree; "Zobrazit ve stromu" switches to it. |
| `actions` | no | Up to 8 header buttons. Each `{run, label?, icon?, inputs?, when?}`; `inputs` maps action inputs to columns of the `person` row (as `row_actions` of a table). |
| `section_actions` | no | Per section (`facts`, `events`, `relatives`, `photos`, `documents`, `notes`, `sources`): buttons in the section header ("Přidat"), inputs mapped from the `person` row. |
| `row_actions` | no | Per section: icon buttons on each row, inputs mapped from that row's columns ("Upravit", "Smazat"). |

Sections with no rows and no section actions are hidden. Buttons open the
normal action form (dialog on desktop, sheet on phones) with the mapped values
prefilled, including file inputs for photo uploads. The workflow must still
check every submitted value: mapped values are untrusted inputs.

### Documents

Each document row shows a preview, the title, `kind` and `date`, and buttons to
open the file in a new tab and to download it. The preview of a PDF is its first
page, rendered on the server; an image shows a downsized copy. A PDF whose first
page cannot be rendered shows a file icon and still opens. The server sets each
row's `mime_type` from the stored file (a row's own value is replaced), and a
row whose file the grant does not cover reaches the reader without `artifact`:
it shows the title and "Soubor není k dispozici", with no preview or link.
Rows keep their order; sort them in the query (for example by date).

```sql
-- person_profile.documents
SELECT id, artifact, title, date, kind FROM ledger.document
WHERE person = $person ORDER BY date_sort, title
```

Upload documents like photos: an action with a file input whose workflow saves
the file with `purpose: "family_document"` and adds the row. Put "Přidat
dokument" in `section_actions.documents` and "Upravit"/"Smazat" in
`row_actions.documents`, mapping the row's `id`.

Keep each profile query keyed on `$person`, so opening a card evaluates only that
person's rows. The card shows the name and photo the tree already loaded at once,
then fills in when the data arrives.

## person_grid

`people` rows: `id`, `name`, optional `birth`, `death`, `gender`, `photo`,
`photo_crop`, `place`, `surname` (sorting by surname uses it; otherwise the last word of
`name`). `open_param` makes the cards open the profile. Readers search
(accent-insensitive, also matching place and years), sort by surname, name or
birth year, and filter to people with photos. It shows 120 cards at a time with
a "show all" button, so a thousand people stay fast.

## photo_grid

`photos` rows: `photo` (required), optional `caption`, `date`, `person`,
`person_name`. Repeat a photo once per pictured person: the grid shows it once
and lists every person as a link that opens their profile (with `open_param`).
Search covers captions, dates and names.

## Person links in tables

Any `data_table` column can open a person: `"link": {"param": "person",
"value": "id"}` makes the cell a link that sets `person` to the row's `id`
column (any column name). Use it for families, places and data-quality lists:

```json
{"type": "data_table", "row_key": "k", "columns": [
  {"key": "husband", "label": "Manžel", "link": {"param": "person", "value": "husband_id"}},
  {"key": "wife", "label": "Manželka", "link": {"param": "person", "value": "wife_id"}},
  {"key": "married", "label": "Sňatek"}],
 "rows": {"query": "SELECT …"}}
```

## Validation and exports

Rows are checked when the document is published and on every evaluation:
`people` ids must be unique, required columns present, `photo` must be an
artifact ID or null, `photo_crop` four numbers in percent or null, `relation` one of the four values, `person` at most one row,
and every `documents` row needs an `id`, an `artifact` ID and a non-empty `title`.
A violation fails only that block (and publication, where every block is
evaluated). PDF, HTML and Markdown exports show each block's `fallback` (or a
short note) and never contain family rows or photos that only these blocks
show; a `person_profile` never appears in exports. Action uploads are not shown
by these blocks unless they carry the declared `image_purpose` (photos) or
`document_purpose` (documents): give uploads that purpose in the action's
workflow.

## Example queries

Over a DuckDB source `ledger` with flat tables `person(id, given, surname,
gender, birth, death, birth_date, birth_place, death_date, death_place)`,
`parent(child, parent)`, `partner(a, b)`, `event(id, person, label, date, sort,
place, description)` and `photo(id, person, ord, artifact, caption)`:

```sql
-- family_tree.people and person_grid.people
SELECT id, concat_ws(' ', given, surname) AS name, birth, death, gender, surname,
       birth_place AS place,
       (SELECT artifact FROM ledger.photo ph WHERE ph.person = p.id ORDER BY ord LIMIT 1) AS photo
FROM ledger.person p ORDER BY id
-- family_tree.parents / partners (relation optional, see below)
SELECT child, parent FROM ledger.parent
SELECT a, b FROM ledger.partner
-- person_profile.person
SELECT id, concat_ws(' ', given, surname) AS name, birth, death, gender,
       birth_date AS birth_text, birth_place, death_date AS death_text, death_place,
       (SELECT artifact FROM ledger.photo ph WHERE ph.person = p.id ORDER BY ord LIMIT 1) AS photo
FROM ledger.person p WHERE id = $person
-- person_profile.relatives
WITH r AS (
  SELECT 'parent' AS relation, parent AS id, 1 AS o FROM ledger.parent WHERE child = $person
  UNION SELECT 'partner', CASE WHEN a = $person THEN b ELSE a END, 2 FROM ledger.partner WHERE $person IN (a, b)
  UNION SELECT 'sibling', s.child, 3 FROM ledger.parent me JOIN ledger.parent s ON s.parent = me.parent
        WHERE me.child = $person AND s.child <> $person
  UNION SELECT 'child', child, 4 FROM ledger.parent WHERE parent = $person)
SELECT DISTINCT r.relation, p.id, concat_ws(' ', p.given, p.surname) AS name, p.birth, p.death,
       p.gender, r.o,
       (SELECT artifact FROM ledger.photo ph WHERE ph.person = p.id ORDER BY ord LIMIT 1) AS photo
FROM r JOIN ledger.person p ON p.id = r.id ORDER BY r.o, p.birth
-- person_profile.events / photos
SELECT id, label, date, place, description FROM ledger.event WHERE person = $person ORDER BY sort
SELECT id, artifact AS photo, caption FROM ledger.photo WHERE person = $person ORDER BY ord
```

### Parents with relations from Gramps-like families

Gramps keeps each pair of parents as a family and each child in it as a child
reference with `frel` (to the father) and `mrel` (to the mother): `Birth`,
`Adopted`, `Stepchild`, `Foster`, `Sponsored` or `Unknown`. A child adopted by a
mother's later husband is a child reference in two families: the birth family
(`Birth`/`Birth`) and the second one (`frel = Adopted`, `mrel = Birth`). Over
tables `family(id, father, mother)` and `child_ref(family, child, frel, mrel)`
(map Gramps handles to your person ids):

```sql
-- family_tree.parents: one row per child and parent, with the relation
SELECT c.child, f.father AS parent,
  CASE c.frel WHEN 'Birth' THEN 'birth' WHEN 'Adopted' THEN 'adopted'
    WHEN 'Stepchild' THEN 'step' WHEN 'Foster' THEN 'foster' ELSE 'unknown' END AS relation
FROM ledger.child_ref c JOIN ledger.family f ON f.id = c.family
WHERE f.father IS NOT NULL
UNION ALL
SELECT c.child, f.mother,
  CASE c.mrel WHEN 'Birth' THEN 'birth' WHEN 'Adopted' THEN 'adopted'
    WHEN 'Stepchild' THEN 'step' WHEN 'Foster' THEN 'foster' ELSE 'unknown' END
FROM ledger.child_ref c JOIN ledger.family f ON f.id = c.family
WHERE f.mother IS NOT NULL
-- family_tree.partners: the couples of all families
SELECT father AS a, mother AS b FROM ledger.family WHERE father IS NOT NULL AND mother IS NOT NULL
```

`Sponsored` (godparents) maps to `unknown` here; leave such rows out if they
should not appear in the tree. The mother's row of the adoptive family repeats
her birth relation; the tree merges both rows into one birth parent. In a
profile, put the relation into the relatives' `note` so the card says
"adoptivní" next to the parent, for example
`CASE relation WHEN 'adopted' THEN 'adoptivní' WHEN 'step' THEN 'nevlastní'
WHEN 'foster' THEN 'pěstoun' END AS note`, and count only birth rows as full
siblings.
