-- v_notice: every open item with when each output channel first and last showed
-- it, from notify_log. Any output (a brief, a summary, a channel) asks with its
-- own channel name as $channel; a new channel needs no schema change:
--   new:       first_shown[$channel] IS NULL
--   due again: due_today AND last_shown[$channel] < today_start
-- first_shown and last_shown are NULL for an item no channel has shown yet.
-- due_today: due_at, else next_at, before the end of today in the journal's
-- timezone (so overdue items too). today_start is the start of that day.
CREATE OR REPLACE VIEW j.v_notice AS
WITH
zone AS (SELECT coalesce(max(value) FILTER (WHERE key = 'timezone'), 'UTC') AS tz FROM meta),
day AS (
  SELECT
    timezone(tz, date_trunc('day', timezone(tz, now()))) AS today_start,
    timezone(tz, date_trunc('day', timezone(tz, now())) + INTERVAL 1 DAY) AS tomorrow_start
  FROM zone
),
shown AS (
  SELECT item_id, channel, min(ts) AS first_at, max(ts) AS last_at
  FROM notify_log
  WHERE item_id IS NOT NULL
  GROUP BY item_id, channel
),
per_item AS (
  SELECT
    item_id,
    map_from_entries(list({k: channel, v: first_at})) AS first_shown,
    map_from_entries(list({k: channel, v: last_at})) AS last_shown
  FROM shown
  GROUP BY item_id
)
SELECT
  i.*,
  p.first_shown,
  p.last_shown,
  coalesce(i.due_at, i.next_at) < d.tomorrow_start AS due_today,
  d.today_start
FROM items i
CROSS JOIN day d
LEFT JOIN per_item p ON p.item_id = i.id
WHERE i.state NOT IN ('done', 'dropped');
