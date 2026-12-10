-- cognis_guard: data_sql evaluates this view after every batch that writes the
-- journal and before it publishes; each row aborts the batch with its problem.
-- now() is the batch's transaction time, so rows stamped with it are the rows
-- this batch wrote (every writer sets updated_at = now() and adds an events row
-- with ts = now()). Rows written earlier are never re-judged, so one bad
-- legacy row cannot block unrelated writes. Without a row-level change set
-- (DuckLake) the guard cannot tell which columns changed; it catches
-- mistakes, not a hostile writer.
CREATE OR REPLACE VIEW j.cognis_guard AS
WITH
actor AS (SELECT current_actor() AS id),
setting AS (
  SELECT
    max(value) FILTER (WHERE key = 'collector') AS collector,
    coalesce(max(value) FILTER (WHERE key = 'allowed_tools'), '[]') AS allowed_tools
  FROM meta
),
touched AS (SELECT * FROM items WHERE updated_at = now()),
batch_events AS (SELECT * FROM events WHERE ts = now()),
-- A person's choice on a decision (the journal decision action of a notice
-- card). The action's UPDATE stores data.decided_digest, the digest of every
-- column a decision must not change, computed from the row before the update
-- (SET expressions read the old row); here it is recomputed from the new row.
decided AS (
  SELECT t.*, e.detail,
         md5(CAST(row(t.id, t.kind, t.title, t.agent_id, t.source, t.source_ref, t.fingerprint,
                       t.urgency, t.due_at, t.dlv_id, t.notes, t.created_at, t.created_by,
                       t.closed_at,
                       json_merge_patch(coalesce(t.data, '{}'),
                                        '{"choice": null, "decided_at": null, "decided_digest": null}'))
                  AS VARCHAR)) AS digest
  FROM touched t JOIN batch_events e ON e.item_id = t.id AND e.action = 'decided'
)
SELECT 'item ' || id || ': unknown kind ' || kind AS problem FROM touched
WHERE kind NOT IN ('event', 'prep', 'mail', 'commitment', 'waiting_for', 'reminder', 'decision',
                   'watch', 'watch_hit', 'deadline', 'crew_health', 'handoff', 'work', 'note', 'triage')
UNION ALL
SELECT 'item ' || id || ': unknown state ' || state FROM touched
WHERE state NOT IN ('open', 'prepared', 'delivered', 'snoozed', 'done', 'dropped')
UNION ALL
SELECT 'item ' || id || ': unknown urgency ' || urgency FROM touched
WHERE urgency NOT IN ('immediate', 'digest', 'silent')
UNION ALL
SELECT 'item ' || id || ': id needs a prefix such as wait: or rem:' FROM touched
WHERE NOT regexp_full_match(id, '[a-z][a-z0-9_-]*:\S.*')
UNION ALL
SELECT 'item ' || id || ': owner must be user:<email>, agent:<id> or ext:<name>, not ' || owner
FROM touched
WHERE NOT regexp_full_match(owner, 'user:[^@\s]+@[^@\s]+|agent:[a-z0-9_-]+|ext:\S.*')
UNION ALL
SELECT 'item ' || id || ': handler agent_id must be an agent ID, not ' || agent_id FROM touched
WHERE NOT regexp_full_match(agent_id, '[a-z0-9_-]+')
UNION ALL
-- A handler task reads the source conversation of a chat item and delivers
-- back to it, so a new item must name it. Checked only when the item is
-- created: checks and handlers keep updating older items without one.
SELECT 'item ' || id || ': source chat needs source_ref = the conversation ID (conv_...), not '
       || coalesce('''' || source_ref || '''', 'NULL')
FROM touched
WHERE created_at = now() AND source = 'chat'
  AND NOT coalesce(regexp_full_match(source_ref, 'conv_[0-9a-f]{32}'), false)
UNION ALL
SELECT 'item ' || id || ': closed items need closed_at' FROM touched
WHERE state IN ('done', 'dropped') AND closed_at IS NULL
UNION ALL
SELECT 'item ' || t.id || ': updated_by must be ' || a.id || ', not ' || t.updated_by
FROM touched t, actor a WHERE t.updated_by <> a.id
UNION ALL
SELECT 'item ' || t.id || ': created_by must be ' || a.id
FROM touched t, actor a WHERE t.created_at = now() AND t.created_by <> a.id
UNION ALL
SELECT 'item ' || id || ': duplicate id' FROM items
WHERE id IN (SELECT id FROM touched) GROUP BY id HAVING count(*) > 1
UNION ALL
SELECT 'item ' || t.id || ': ' || o.id || ' already tracks ' || t.source || ' ' || t.source_ref
FROM touched t JOIN items o
  ON o.kind = t.kind AND o.source = t.source AND o.source_ref = t.source_ref AND o.id <> t.id
WHERE t.source LIKE 'check:%' AND t.state NOT IN ('done', 'dropped')
  AND o.state NOT IN ('done', 'dropped')
UNION ALL
-- An agent writes only items it handles. People (user: actors, e.g. dashboard
-- actions) may change any item. A hand-over to another agent carries a
-- handoff events row; the collector writes other agents' items only on behalf
-- of a check (events action 'check').
SELECT 'item ' || t.id || ': handled by ' || t.agent_id || ', not ' || a.id
FROM touched t, actor a, setting s
WHERE a.id NOT LIKE 'user:%' AND t.agent_id <> a.id
  AND NOT EXISTS (SELECT 1 FROM batch_events e
                  WHERE e.item_id = t.id AND e.action = 'handoff')
  AND NOT (a.id = s.collector AND EXISTS (SELECT 1 FROM batch_events e
                                          WHERE e.item_id = t.id AND e.action = 'check'))
UNION ALL
-- Only a person decides, and a decision changes only data.choice,
-- data.decided_at, owner (to the handler), next_at, state and updated_*.
SELECT 'events: only a person records a decision, not ' || a.id
FROM batch_events e, actor a WHERE e.action = 'decided' AND a.id NOT LIKE 'user:%'
UNION ALL
SELECT 'item ' || coalesce(e.item_id, 'NULL')
       || ': a decided events row needs its decision item, changed in the same batch'
FROM batch_events e
WHERE e.action = 'decided'
  AND NOT EXISTS (SELECT 1 FROM touched t WHERE t.id = e.item_id AND t.kind = 'decision')
UNION ALL
SELECT 'item ' || t.id || ': a decision recorded now needs an events row with action decided'
FROM touched t
WHERE t.kind = 'decision'
  AND TRY_CAST(json_extract_string(t.data, '$.decided_at') AS TIMESTAMPTZ) = now()
  AND NOT EXISTS (SELECT 1 FROM batch_events e WHERE e.item_id = t.id AND e.action = 'decided')
UNION ALL
-- A person's write that leaves a choice on a decision needs the decided events
-- row of exactly that choice: its option, written at data.decided_at.
SELECT 'item ' || t.id || ': data.choice ' || json_extract_string(t.data, '$.choice.id')
       || ' has no events row with action decided naming it at data.decided_at'
FROM touched t, actor a
WHERE a.id LIKE 'user:%' AND t.kind = 'decision'
  AND json_extract_string(t.data, '$.choice.id') IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM events e
                  WHERE e.item_id = t.id AND e.action = 'decided'
                    AND e.detail = json_extract_string(t.data, '$.choice.id')
                    AND e.ts = TRY_CAST(json_extract_string(t.data, '$.decided_at') AS TIMESTAMPTZ))
UNION ALL
SELECT 'item ' || id || ': ' || CASE
    WHEN coalesce(json_extract_string(data, '$.choice.id'), '') = ''
         OR detail IS DISTINCT FROM json_extract_string(data, '$.choice.id')
      THEN 'a decision sets data.choice.id, and its decided events row names that option in detail'
    WHEN TRY_CAST(json_extract_string(data, '$.decided_at') AS TIMESTAMPTZ) IS DISTINCT FROM now()
      THEN 'a decision sets data.decided_at to now()'
    WHEN owner <> 'agent:' || agent_id
      THEN 'a decision hands the item to its handler: owner must be agent:' || agent_id
    WHEN next_at IS NULL OR next_at > now()
      THEN 'a decision makes the item due for its handler: next_at must be now()'
    ELSE 'a decision may change only data.choice, data.decided_at, owner, next_at, state and updated_*'
  END
FROM decided
WHERE coalesce(json_extract_string(data, '$.choice.id'), '') = ''
   OR detail IS DISTINCT FROM json_extract_string(data, '$.choice.id')
   OR TRY_CAST(json_extract_string(data, '$.decided_at') AS TIMESTAMPTZ) IS DISTINCT FROM now()
   OR owner <> 'agent:' || agent_id
   OR next_at IS NULL OR next_at > now()
   OR json_extract_string(data, '$.decided_digest') IS DISTINCT FROM digest
UNION ALL
SELECT 'item ' || t.id || ': every changed item needs an events row in the same batch'
FROM touched t
WHERE NOT EXISTS (SELECT 1 FROM batch_events e WHERE e.item_id = t.id)
UNION ALL
SELECT 'events: actor must be ' || a.id || ', not ' || e.actor
FROM batch_events e, actor a WHERE e.actor <> a.id
UNION ALL
SELECT 'check ' || c.id || ': tool ' || c.tool || ' is not in meta allowed_tools'
FROM checks c, setting s
WHERE c.enabled AND NOT list_contains(from_json(s.allowed_tools, '["VARCHAR"]'), c.tool)
UNION ALL
SELECT 'check ' || id || ': a one-shot check needs expires_at' FROM checks
WHERE enabled AND one_shot AND expires_at IS NULL
UNION ALL
SELECT 'check ' || id || ': duplicate id' FROM checks GROUP BY id HAVING count(*) > 1
UNION ALL
SELECT 'cursor ' || source || ' ' || key || ': duplicate' FROM cursors
GROUP BY source, key HAVING count(*) > 1
UNION ALL
SELECT 'source rule ' || source || ' ' || key || ': unknown policy ' || policy FROM source_rules
WHERE policy NOT IN ('exclude', 'mentions', 'include')
UNION ALL
SELECT 'meta ' || key || ': duplicate key' FROM meta GROUP BY key HAVING count(*) > 1;
