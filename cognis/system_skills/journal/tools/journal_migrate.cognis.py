# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

# /// cognis-tool
# description = """Bring one journal to the cognis-journal schema in a single data_sql commit. \
# Plans on the current head and commits with expected = that head, so a concurrent write \
# makes it fail instead of mixing revisions. The batch ends with error() when item counts \
# per kind and state, events, checks or chat state differ. Workflows and schedules are \
# not touched; run journal_setup afterwards. dry_run runs the whole batch without \
# publishing and reports the counts."""
# side_effects = true
# tools = ["builtin:data_sql"]
# assets = [
#   "schema/v2.sql",
#   "schema/guard.sql",
#   "schema/export.sql",
#   "schema/notice.sql",
#   "schema/migrations/1_to_2.sql",
# ]
# limits = { wall_seconds = 120, max_calls = 10 }
#
# [parameters]
# type = "object"
# required = ["journal", "owner_email", "agents", "primary_agent"]
# additionalProperties = false
# properties.journal = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Journal lineage ID." }
# properties.owner_email = { type = "string", minLength = 3, description = "Email of the person who owns the journal; v1 owner 'user' becomes user:<email>." }
# properties.agents = { type = "array", items = { type = "string" }, description = "Agent IDs; v1 owners with these values become agent:<id>, other names ext:<name>." }
# properties.primary_agent = { type = "string", description = "Collector, and handler of v1 items assigned to 'user'." }
# properties.expected_head = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Fail unless the journal head is this revision." }
# properties.dry_run = { type = "boolean", default = false }
#
# [output_schema]
# type = "object"
# required = ["from_version", "to_version", "applied"]
# ///
"""Migrate a journal to schema v2. The header is the contract."""

import re

journal = inputs["journal"]
assets = inputs["_assets"]
sources = {"j": journal}
dry_run = bool(inputs.get("dry_run", False))
TARGET = "2"


def sections(text):
    """Split a migration file into its named sections."""
    parts = re.split(r"(?m)^-- @section (\w+)\s*$", text)
    return {name: body for name, body in zip(parts[1::2], parts[2::2], strict=True)}


async def read(sql):
    result = await cognis.tools.data_sql(sources=sources, sql=sql)
    return result.data


state = await read(
    "SELECT (SELECT list(table_name ORDER BY table_name) FROM information_schema.tables "
    "WHERE table_catalog = 'j') AS tables, "
    "(SELECT list(column_name) FROM information_schema.columns "
    "WHERE table_catalog = 'j' AND table_name = 'checks') AS check_columns"
)
head = state["source_vector"]["j"]["artifact_id"]
tables = set(state["rows"][0]["tables"] or [])
check_columns = set(state["rows"][0]["check_columns"] or [])
if inputs.get("expected_head") and inputs["expected_head"] != head:
    raise RuntimeError(f"journal head is {head}, not the expected {inputs['expected_head']}")
if not {"items", "events", "checks", "notify_log", "meta"} <= tables:
    raise RuntimeError("not a journal: items, events, checks, notify_log and meta are required")

version = (await read("SELECT max(value) AS v FROM j.meta WHERE key = 'schema_version'"))["rows"][
    0
]["v"]
if version == TARGET:
    await cognis.emit(
        {"from_version": version, "to_version": TARGET, "applied": False, "head": head}
    )
elif version != "1":
    raise RuntimeError(f"no migration from schema version {version!r}")
else:
    chat = {"chat_rooms", "chat_cursor"} <= tables
    part = sections(assets["schema/migrations/1_to_2.sql"])
    order = ["stash", "stash_chat", "drop", "drop_chat"]
    batch = []
    if "snapshot" not in check_columns:
        batch.append("ALTER TABLE j.checks ADD COLUMN snapshot BOOLEAN")
    batch += [part[name] for name in order if chat or not name.endswith("_chat")]
    batch.append(re.sub(r"(?m)^CREATE TABLE (\w+)", r"CREATE TABLE j.\1", assets["schema/v2.sql"]))
    for name in [
        "fill",
        "fill_chat",
        "allowed_tools",
        "verify",
        "verify_chat",
        "cleanup",
        "cleanup_chat",
    ]:
        if chat or not name.endswith("_chat"):
            batch.append(part[name])
    batch += [assets["schema/guard.sql"], assets["schema/export.sql"], assets["schema/notice.sql"]]
    report = (
        "SELECT (SELECT to_json(list({kind: kind, state: state, items: n} ORDER BY kind, state)) "
        "FROM (SELECT kind, state, count(*) AS n FROM j.items GROUP BY ALL)) AS items, "
        "(SELECT count(*) FROM j.events) AS events, (SELECT count(*) FROM j.checks) AS checks, "
        "(SELECT count(*) FROM j.cursors) AS cursors, "
        "(SELECT count(*) FROM j.source_rules) AS source_rules, "
        "(SELECT to_json(list(DISTINCT owner ORDER BY owner)) FROM j.items) AS owners"
    )
    params = {
        "owner_email": inputs["owner_email"],
        "agents": list(inputs["agents"]),
        "primary_agent": inputs["primary_agent"],
    }
    call = {"sources": sources, "sql": [*batch, report], "params": params}
    if not dry_run:
        call.update(commit="journal schema 1 -> 2", expected={"j": head})
    result = (await cognis.tools.data_sql(**call)).data
    await cognis.emit(
        {
            "from_version": "1",
            "to_version": TARGET,
            "applied": not dry_run,
            "head": head,
            "revision": (result.get("revisions") or {}).get("j"),
            "report": result["rows"][0],
        }
    )
