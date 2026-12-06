-- v_export_markdown: the open journal as one Markdown document (one row, column
-- markdown). Deterministic: it reads only journal data, never the clock, so the
-- same head always renders the same bytes. Nothing parses it back.
CREATE OR REPLACE VIEW j.v_export_markdown AS
WITH
zone AS (SELECT coalesce(max(value) FILTER (WHERE key = 'timezone'), 'UTC') AS tz FROM meta),
open_items AS (
  SELECT
    i.agent_id,
    i.id,
    coalesce(i.next_at, i.due_at) AS sort_at,
    '- **' || regexp_replace(i.title, '\s+', ' ', 'g') || '** `' || i.id || '`'
      || ' · ' || i.kind || ' · ' || i.state || ' · ' || i.urgency
      || ' · ' || i.owner
      || CASE WHEN i.due_at IS NULL THEN ''
              ELSE ' · due ' || strftime(timezone(z.tz, i.due_at), '%Y-%m-%d %H:%M') END
      || CASE WHEN i.next_at IS NULL THEN ''
              ELSE ' · next ' || strftime(timezone(z.tz, i.next_at), '%Y-%m-%d %H:%M') END
      || CASE WHEN i.notes IS NULL OR i.notes = '' THEN ''
              ELSE chr(10) || '  ' || regexp_replace(i.notes, '\s+', ' ', 'g') END AS line
  FROM items i, zone z
  WHERE i.state NOT IN ('done', 'dropped')
),
sections AS (
  SELECT
    agent_id,
    '## ' || agent_id || chr(10) || chr(10)
      || string_agg(line, chr(10) ORDER BY sort_at NULLS LAST, id) AS body
  FROM open_items
  GROUP BY agent_id
)
SELECT
  '# Journal' || chr(10) || chr(10)
  || coalesce(
       (SELECT string_agg(body, chr(10) || chr(10) ORDER BY agent_id) FROM sections),
       'Nothing open.'
     )
  || chr(10) AS markdown;
