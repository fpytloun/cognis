# Interactive map

Use `map` for places in any live Rich document: family events, trips,
properties, or outings. Supply a `points` query or binding from a declared
data source. This block does not impose a storage model.

```json
{
  "type": "map",
  "title": "Places",
  "points": {"query": "SELECT id, lat, lon, label, kind, detail, photo, person_id FROM ledger.places"},
  "kinds": {"birth": {"label": "Narození", "color": "teal", "icon": "baby"}},
  "link": {"param": "person", "value": "person_id", "label": "Otevřít kartu"},
  "image_purpose": "family_photo",
  "add_action": {"run": "add_place", "label": "Přidat místo", "icon": "plus", "inputs": {"lat": "lat", "lon": "lon"}},
  "move_action": {"run": "move_place", "inputs": {"id": "id", "lat": "lat", "lon": "lon"}},
  "point_actions": [
    {"run": "edit_place", "icon": "pencil", "inputs": {"id": "id", "label": "label"}},
    {"run": "delete_place", "icon": "trash", "inputs": {"id": "id"}}
  ],
  "cluster": true,
  "height": 480,
  "fallback": "Open the live document to browse the places."
}
```

Declare `person` as a text param and declare each named action in the document.

| Field | Meaning |
|---|---|
| `points` | Required binding or query returning at most 10,000 rows. |
| `title`, `fallback`, `span`, `surface` | Title, export Markdown, grid span and surface. |
| `kinds` | Up to 24 kind values, each with a required `label` and optional chart-hue `color` and icon. |
| `link` | Declared text `param`, row column `value`, optional `label`. |
| `image_purpose` | Grants the owner's matching raster photos to all readers. |
| `add_action` | Action mapping only `lat` and `lon`, each to at least one decimal number input with bounds covering the full coordinate range. |
| `move_action` | Row action mapping `id` to a text input and each of `lat` and `lon` to at least one decimal number input with bounds covering the full coordinate range. |
| `point_actions` | One to eight row actions, optionally conditional with `when`. |
| `cluster` | Cluster nearby points; default true. |
| `height`, `fill` | Height 240–2000 pixels or `fill: true`, not both. |

Kind icons are `map-pin`, `house`, `baby`, `heart`, `cross`, `church`, `star`,
`flag`, `camera`, `building`, `tent`, `plane`, `car`, `briefcase`, and
`graduation-cap`. A row has a unique string or JavaScript-safe integer `id`
(absolute value at most 2^53-1); cast larger integers to text, e.g.
`CAST(id AS VARCHAR)`. Ids are unique also as text (`1` and `"1"` collide). It has finite `lat` and
`lon` in geographic range, or both null for an unlocated place. Optional
`label`, `kind`, and `detail` are strings or null; `photo` is an artifact ID
or null. Other columns pass through. Unlocated points remain searchable.

The initial map fits the data. Readers can cluster, search and filter categories;
point popups show detail, photo, link and actions. On phones the popup is a
bottom panel. **Přidat bod** enters add mode: clicking opens the prefilled form.
**Přesunout** enters move mode: drag a marker and confirm its prefilled form;
cancel restores the marker. Mapped action values are untrusted: validate all
inputs and permissions in the workflow before writing.

For a DuckDB ledger, the add/move/edit/delete workflows should validate input,
read the current source, make the corresponding parameterized SQL mutation with
`data_sql`, and publish the resulting ledger as the source's successor. Handle
conflicting revisions rather than overwriting another reader's change.

For example, declare these actions alongside the block (the workflow steps
are agent steps that must implement the ledger procedure above):

```json
{
  "add_place": {
    "label": "Add place",
    "inputs": {"lat": {"type": "number", "min": -90, "max": 90}, "lon": {"type": "number", "min": -180, "max": 180}, "label": {"type": "text", "max_length": 120}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate inputs and append the place to the DuckDB ledger, then publish the successor."}]}
  },
  "move_place": {
    "label": "Move place",
    "inputs": {"id": {"type": "text", "max_length": 256}, "lat": {"type": "number", "min": -90, "max": 90}, "lon": {"type": "number", "min": -180, "max": 180}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate inputs and update the place coordinates in the DuckDB ledger, then publish the successor."}]}
  },
  "edit_place": {
    "label": "Edit place",
    "inputs": {"id": {"type": "text", "max_length": 256}, "label": {"type": "text", "max_length": 120}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate inputs and update the place label in the DuckDB ledger, then publish the successor."}]}
  },
  "delete_place": {
    "label": "Delete place",
    "confirm": true,
    "inputs": {"id": {"type": "text", "max_length": 256}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate inputs and delete the place from the DuckDB ledger, then publish the successor."}]}
  }
}
```

```sql
SELECT 'birth:' || p.id AS id, place.lat, place.lon, place.name AS label,
       'birth' AS kind, p.id AS person_id
FROM ledger.person p JOIN ledger.place place ON place.id = p.birth_place
UNION ALL
SELECT 'marriage:' || m.id, place.lat, place.lon, place.name,
       'marriage', m.person_id
FROM ledger.marriage m JOIN ledger.place place ON place.id = m.place_id
UNION ALL
SELECT 'residence:' || r.id, place.lat, place.lon, place.name,
       'residence', r.person_id
FROM ledger.residence r JOIN ledger.place place ON place.id = r.place_id
```

For trips: `SELECT id, lat, lon, name AS label, 'trip' AS kind, notes AS detail FROM ledger.trips`.

Base tiles come only through Cognis, which fetches OpenStreetMap tiles
server-side with caching. Readers' browsers never contact third parties, and
attribution is shown. Operators may change the source with
`COGNIS_MAP_TILE_URL` or disable tiles by setting it to an empty value. Exports
never include map rows or map-only photos: they show `fallback` or a static note,
not a static map image.
