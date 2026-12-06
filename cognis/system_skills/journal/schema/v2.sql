-- Journal schema v2. Types and NOT NULL only: identity, enums, ownership and
-- dedup live in the cognis_guard view (schema/guard.sql), so the same schema
-- runs on DuckDB now and DuckLake later. Writers set every value explicitly.
-- Table names are unqualified: journal_setup creates a new journal with
-- data_sql save_as, journal_migrate qualifies them with the source alias.
CREATE TABLE items (
  id VARCHAR NOT NULL,            -- stable, prefixed: cal:, wait:, rem:, watch:, health:, ...
  kind VARCHAR NOT NULL,          -- see guard.sql for the allowed kinds
  title VARCHAR NOT NULL,
  agent_id VARCHAR NOT NULL,      -- handler agent: the only agent that acts on the item
  owner VARCHAR NOT NULL,         -- next move: user:<email> | agent:<id> | ext:<name>
  source VARCHAR NOT NULL,        -- chat | task | mail | check:<id> | ...
  source_ref VARCHAR,             -- event, thread, room, task or conversation ID
  fingerprint VARCHAR,            -- hash of material fields; a change is a material update
  state VARCHAR NOT NULL,         -- open | prepared | delivered | snoozed | done | dropped
  urgency VARCHAR NOT NULL,       -- immediate | digest | silent
  due_at TIMESTAMPTZ,             -- deadline or event start
  next_at TIMESTAMPTZ,            -- next moment the handler must look at the item
  dlv_id VARCHAR,                 -- living deliverable of the item
  data JSON,
  notes VARCHAR,
  created_at TIMESTAMPTZ NOT NULL,
  created_by VARCHAR NOT NULL,    -- actor: agent ID or user:<email>
  updated_at TIMESTAMPTZ NOT NULL,
  updated_by VARCHAR NOT NULL,
  closed_at TIMESTAMPTZ
);

CREATE TABLE events (
  ts TIMESTAMPTZ NOT NULL,
  item_id VARCHAR,
  actor VARCHAR NOT NULL,         -- agent ID or user:<email>
  action VARCHAR NOT NULL,        -- add | update | close | drop | snooze | handoff | notify | check | check_error | ...
  detail VARCHAR
);

CREATE TABLE checks (
  id VARCHAR NOT NULL,
  description VARCHAR,
  recipe_id VARCHAR,              -- NULL for a custom check
  recipe_version INTEGER,
  params JSON,                    -- recipe parameters
  tool VARCHAR NOT NULL,          -- callable tool name; must be listed in meta allowed_tools
  args JSON NOT NULL,             -- {now}, {now+8d}, {now-3h} placeholders; optional _fields
  transform_sql VARCHAR NOT NULL, -- SELECT over raw(check_id, payload, error)
  snapshot BOOLEAN NOT NULL,      -- the tool returns the full current set
  interval_minutes INTEGER NOT NULL,
  enabled BOOLEAN NOT NULL,
  agent_id VARCHAR NOT NULL,      -- handler of the items this check produces
  item_id VARCHAR,                -- watch item of a one-shot check
  one_shot BOOLEAN NOT NULL,
  expires_at TIMESTAMPTZ,
  last_status VARCHAR,
  last_run_at TIMESTAMPTZ,        -- time of the last status change
  consecutive_failures INTEGER NOT NULL
);

CREATE TABLE cursors (
  source VARCHAR NOT NULL,        -- matrix | todoist | ...
  key VARCHAR NOT NULL,           -- room ID, stream name
  value VARCHAR NOT NULL,         -- last processed position (UTC ISO time or opaque cursor)
  updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE source_rules (
  source VARCHAR NOT NULL,
  key VARCHAR NOT NULL,
  policy VARCHAR NOT NULL,        -- exclude | mentions | include
  note VARCHAR
);

CREATE TABLE notify_log (
  ts TIMESTAMPTZ NOT NULL,
  item_id VARCHAR,
  channel VARCHAR NOT NULL,       -- preferred_channel | daily_brief | evening_summary | ...
  urgency VARCHAR NOT NULL,
  dlv_id VARCHAR
);

CREATE TABLE meta (
  key VARCHAR NOT NULL,           -- schema_version, timezone, quiet_hours, owner, collector,
  value VARCHAR NOT NULL          -- allowed_tools (JSON array), caps, check_failure_limit
);
