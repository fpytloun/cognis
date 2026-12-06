# Interactive calendar

Use `calendar` for dated events in any live Rich document: birthdays and other
anniversaries, trips, deadlines, or bookings. It shows a month view and an
agenda of upcoming events. Supply an `events` query or binding from a declared
data source. This block does not impose a storage model.

```json
{
  "type": "calendar",
  "title": "Výročí",
  "events": {"query": "SELECT id, date, title, category, detail, person_id FROM ledger.anniversaries"},
  "repeat": "yearly",
  "categories": {
    "birth": {"label": "Narozeniny", "color": "teal", "anniversary": "{n}. narozeniny"},
    "marriage": {"label": "Sňatky", "color": "amber", "anniversary": "{n}. výročí svatby"},
    "death": {"label": "Úmrtí", "color": "violet", "anniversary": "{n}. výročí úmrtí"}
  },
  "link": {"param": "person", "value": "person_id", "label": "Otevřít kartu"},
  "add_action": {"run": "add_event", "label": "Přidat událost", "icon": "plus", "inputs": {"date": "date"}},
  "event_actions": [
    {"run": "edit_event", "icon": "pencil", "inputs": {"id": "id", "title": "title"}},
    {"run": "delete_event", "icon": "trash", "inputs": {"id": "id"}}
  ],
  "fallback": "Open the live document to browse the calendar."
}
```

Declare `person` as a text param and declare each named action in the document.

| Field | Meaning |
|---|---|
| `events` | Required binding or query returning at most 10,000 rows. |
| `title`, `fallback`, `span`, `surface` | Title, export Markdown, grid span and surface. |
| `view` | Initial view, `month` (default) or `agenda`; readers can switch. |
| `repeat` | `yearly` repeats every row without its own `repeat` value each year. |
| `categories` | Up to 24 category values, each with a required `label`, optional chart-hue `color`, and optional `anniversary` label containing `{n}`. |
| `link` | Declared text `param`, row column `value`, optional `label`. |
| `add_action` | Action mapping only `date` to one or more text inputs with `max_length` of at least 10; they receive the clicked day as `YYYY-MM-DD`. |
| `event_actions` | One to eight row actions, optionally conditional with `when`. |
| `agenda_days` | Agenda horizon from today, 1–1830 days; default 365. |
| `week_start` | `monday` (default) or `sunday`. |

A row has a unique string or JavaScript-safe integer `id` (absolute value at
most 2^53-1; ids are unique also as text), a `date` and a non-empty `title`.
`date` and the optional inclusive `end` (quote it in SQL: `AS "end"`) are `YYYY-MM-DD` strings: a DuckDB
`DATE` column works as is; cast timestamps with `CAST(x AS DATE)`. An event spans
at most 366 days. Optional `category` and `detail` are strings or null;
`repeat` is `yearly`, `none` or null (null uses the block's `repeat`). Other
columns pass through, for example for `link` and row actions. Filter out
partial dates (only a year or month known) in SQL: they cannot be placed on a
day.

A yearly row appears on the same day every year from its original date on. Its
number is the year difference: an event of 1950-03-14 shows **75. narozeniny**
on 2025-03-14 with an `anniversary` label, otherwise a generic "75th
anniversary". The original year shows the event itself. February 29 falls on
February 28 in other years. Rows of the original year and later are shown; a
yearly row never appears before its date.

Readers move between months, jump to today, filter categories and search
titles. On phones the month shows coloured dots and a tapped day lists its
events below. Clicking an event shows its detail, the link and its actions.
**Přidat událost** enters add mode: clicking a day opens the prefilled form.
Mapped action values are untrusted: validate all inputs and permissions in the
workflow before writing. Exports never include event rows: they show `fallback`
or a static note.

For example, declare these actions alongside the block (the workflow steps are
agent steps that read the current DuckDB ledger, make a parameterized mutation
with `data_sql` and publish the successor; handle conflicting revisions rather
than overwriting another reader's change):

```json
{
  "add_event": {
    "label": "Add event",
    "inputs": {"date": {"type": "text", "max_length": 10}, "title": {"type": "text", "max_length": 200, "required": true}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate the YYYY-MM-DD date and title, append the event to the DuckDB ledger, then publish the successor."}]}
  },
  "edit_event": {
    "label": "Edit event",
    "inputs": {"id": {"type": "text", "max_length": 256}, "title": {"type": "text", "max_length": 200}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate inputs and update the event title in the DuckDB ledger, then publish the successor."}]}
  },
  "delete_event": {
    "label": "Delete event",
    "confirm": true,
    "inputs": {"id": {"type": "text", "max_length": 256}},
    "workflow": {"steps": [{"name": "save", "type": "run", "prompt": "Validate inputs and delete the event from the DuckDB ledger, then publish the successor."}]}
  }
}
```

Family anniversaries from a genealogy ledger with full dates:

```sql
SELECT 'birth:' || p.id AS id, p.birth AS date, p.name AS title,
       'birth' AS category, p.id AS person_id
FROM ledger.person p WHERE length(p.birth) = 10
UNION ALL
SELECT 'marriage:' || m.id, m.date, a.name || ' & ' || b.name,
       'marriage', m.person_a
FROM ledger.marriage m
JOIN ledger.person a ON a.id = m.person_a
JOIN ledger.person b ON b.id = m.person_b
WHERE length(m.date) = 10
UNION ALL
SELECT 'death:' || p.id, p.death, p.name, 'death', p.id
FROM ledger.person p WHERE length(p.death) = 10
```

For trips: `SELECT id, CAST(start_at AS DATE) AS date, CAST(end_at AS DATE) AS "end", name AS title, 'trip' AS category, notes AS detail, 'none' AS repeat FROM ledger.trips`.
