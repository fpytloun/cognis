-- Journal schema v1 -> v2 as one data_sql batch on source alias j.
-- journal_migrate composes the batch from the sections below, in order:
-- stash, [stash_chat], drop, [drop_chat], schema/v2.sql qualified as j.*,
-- fill, [fill_chat], allowed_tools, verify, [verify_chat], cleanup,
-- [cleanup_chat], schema/guard.sql, schema/export.sql. Sections in brackets
-- run only when the journal has the v1 chat tables. The batch commits with
-- expected = the head the migration was planned on, so it applies to exactly
-- that revision or not at all. Checks stay custom rows here; journal_setup
-- turns a check into a recipe row when it is given that recipe for the id.
-- Parameters: $owner_email (the journal owner), $agents (agent IDs: owners with
-- these values become agent:<id>, other non-user owners ext:<name>),
-- $primary_agent (handler of items v1 assigned to 'user', and the collector).
-- Tables are copied aside and rebuilt instead of altered, so v1 primary keys
-- and DEFAULT now() do not survive, and no temp tables are used (DuckLake).

-- @section stash
CREATE TABLE j.v1_items AS SELECT * FROM j.items;
CREATE TABLE j.v1_events AS SELECT * FROM j.events;
CREATE TABLE j.v1_checks AS SELECT * FROM j.checks;
CREATE TABLE j.v1_notify_log AS SELECT * FROM j.notify_log;
CREATE TABLE j.v1_meta AS SELECT * FROM j.meta;

-- @section stash_chat
CREATE TABLE j.v1_chat_rooms AS SELECT * FROM j.chat_rooms;
CREATE TABLE j.v1_chat_cursor AS SELECT * FROM j.chat_cursor;

-- @section drop
DROP TABLE j.items;
DROP TABLE j.events;
DROP TABLE j.checks;
DROP TABLE j.notify_log;
DROP TABLE j.meta;

-- @section drop_chat
DROP TABLE j.chat_rooms;
DROP TABLE j.chat_cursor;

-- @section fill
INSERT INTO j.items
SELECT
  i.id,
  i.kind,
  i.title,
  CASE WHEN i.agent_id = 'user' THEN $primary_agent ELSE i.agent_id END,
  CASE
    WHEN i.owner IS NULL OR i.owner = 'user' THEN 'user:' || $owner_email
    WHEN list_contains($agents, i.owner) THEN 'agent:' || i.owner
    ELSE 'ext:' || i.owner
  END,
  coalesce(i.source, 'unknown'),
  i.source_ref,
  i.fingerprint,
  i.state,
  i.urgency,
  i.due_at,
  i.next_at,
  i.dlv_id,
  i.data,
  i.notes,
  i.created_at,
  CASE coalesce(w.first_actor, i.agent_id)
    WHEN 'user' THEN 'user:' || $owner_email ELSE coalesce(w.first_actor, i.agent_id) END,
  i.updated_at,
  CASE coalesce(w.last_actor, i.agent_id)
    WHEN 'user' THEN 'user:' || $owner_email ELSE coalesce(w.last_actor, i.agent_id) END,
  CASE WHEN i.state IN ('done', 'dropped') THEN coalesce(i.closed_at, i.updated_at) ELSE i.closed_at END
FROM j.v1_items i
LEFT JOIN (
  SELECT item_id, arg_min(agent_id, ts) AS first_actor, arg_max(agent_id, ts) AS last_actor
  FROM j.v1_events WHERE item_id IS NOT NULL AND agent_id <> 'system' GROUP BY item_id
) w ON w.item_id = i.id;

INSERT INTO j.events
SELECT ts, item_id, CASE agent_id WHEN 'user' THEN 'user:' || $owner_email ELSE agent_id END,
       action, detail
FROM j.v1_events;

-- v1 transforms return no owner column; the collector then uses meta owner.
INSERT INTO j.checks
SELECT
  id, description, NULL, NULL, NULL, tool, args,
  'SELECT t.*, NULL::VARCHAR AS owner FROM (' || transform_sql || ') t',
  coalesce(snapshot, false), interval_minutes, enabled, agent_id, item_id,
  coalesce(one_shot, false), expires_at, last_status, last_run_at, 0
FROM j.v1_checks;

INSERT INTO j.notify_log SELECT ts, item_id, channel, urgency, dlv_id FROM j.v1_notify_log;

INSERT INTO j.cursors
SELECT 'todoist', 'activity', value, now() FROM j.v1_meta
WHERE key = 'todoist_cursor' AND value IS NOT NULL;

INSERT INTO j.meta
SELECT key, value FROM j.v1_meta
WHERE key NOT IN ('schema_version', 'todoist_cursor', 'owner', 'collector', 'allowed_tools')
  AND value IS NOT NULL;

INSERT INTO j.meta
SELECT key, value FROM (VALUES
  ('schema_version', '2'),
  ('owner', 'user:' || $owner_email),
  ('collector', $primary_agent)
) v(key, value);

INSERT INTO j.meta
SELECT 'check_failure_limit', '5'
WHERE NOT EXISTS (SELECT 1 FROM j.meta WHERE key = 'check_failure_limit');

INSERT INTO j.events VALUES (now(), NULL, current_actor(), 'migrate', 'schema 1 -> 2');

-- @section fill_chat
INSERT INTO j.cursors
SELECT 'matrix', room_id, strftime(last_time AT TIME ZONE 'UTC', '%Y-%m-%dT%H:%M:%SZ'), now()
FROM j.v1_chat_cursor;

INSERT INTO j.source_rules
SELECT 'matrix', room_id, policy, nullif(concat_ws(' - ', name, note), '')
FROM j.v1_chat_rooms;

-- @section allowed_tools
INSERT INTO j.meta
SELECT 'allowed_tools', coalesce(to_json(list(DISTINCT tool ORDER BY tool))::VARCHAR, '[]')
FROM j.checks WHERE enabled;

-- @section verify
SELECT error('migration changed item counts per kind and state')
WHERE EXISTS (
  (SELECT kind, state, count(*) FROM j.v1_items GROUP BY ALL
   EXCEPT ALL SELECT kind, state, count(*) FROM j.items GROUP BY ALL)
  UNION ALL
  (SELECT kind, state, count(*) FROM j.items GROUP BY ALL
   EXCEPT ALL SELECT kind, state, count(*) FROM j.v1_items GROUP BY ALL)
);

SELECT error('migration lost events, checks or notices')
WHERE (SELECT count(*) FROM j.events) <> (SELECT count(*) FROM j.v1_events) + 1
   OR (SELECT count(*) FROM j.checks) <> (SELECT count(*) FROM j.v1_checks)
   OR (SELECT count(*) FROM j.notify_log) <> (SELECT count(*) FROM j.v1_notify_log);

-- @section verify_chat
SELECT error('migration lost chat cursors or room rules')
WHERE (SELECT count(*) FROM j.cursors WHERE source = 'matrix') <> (SELECT count(*) FROM j.v1_chat_cursor)
   OR (SELECT count(*) FROM j.source_rules) <> (SELECT count(*) FROM j.v1_chat_rooms);

-- @section cleanup
DROP TABLE j.v1_items;
DROP TABLE j.v1_events;
DROP TABLE j.v1_checks;
DROP TABLE j.v1_notify_log;
DROP TABLE j.v1_meta;

-- @section cleanup_chat
DROP TABLE j.v1_chat_rooms;
DROP TABLE j.v1_chat_cursor;
