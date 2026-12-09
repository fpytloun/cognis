# Journal collector: the program step of the journal-collect workflow.
#
# Checks are data (tool + args + transform SQL over the tool's output: JSON or
# text). This code
# only calls each due check's tool and commits that check's statements on their
# own (a failing tool, transform or guard row becomes that check's error and
# leaves the others untouched), then commits the status and the fixed
# housekeeping statements. One batch per check keeps every call's arguments
# below the guardrail limit whatever the checks return together. Statements are
# keyed by item id, guarded by state and write only on real change, so an
# unchanged check or tick publishes no revision (last_run_at marks the last
# status change, not every run) and a rebase replays correctly. No temp tables
# and no ON CONFLICT: the same batch runs on DuckDB and DuckLake.
#
# A check runs with the collector's authority, but anyone who can write the
# journal can write a check, so a check tool call must be a read: a tool marked
# read-only, or a read operation of READ_OPERATIONS. Each check's statements
# apply only while the check is still enabled with the definition this tick
# called, so a check changed or disabled meanwhile writes nothing.
#
# Parse health: a check with "_empty_pattern" in its args (a regex for the
# tool's own "nothing found" answer) fails when the tool answered something,
# the transform made no row of it and the answer is not the empty answer. The
# tool's format then probably changed; the check fails before anything is
# applied, so it counts toward disabling and drops no snapshot item.
#
# Inputs: journal (lineage ID, from vars.journal).
import json
import re
from datetime import UTC, datetime, timedelta

now = datetime.now(UTC)
journal = inputs["journal"]
sources = {"j": journal}

_PLACEHOLDER = re.compile(r"\{now(?:([+-])(\d+)([hd]))?\}")
_CHECK_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# Tools that are not read-only as a whole: the argument and values that select a read.
READ_OPERATIONS = {"manage_schedules": ("action", {"list", "status"})}


def definition_hash(alias):
    """Hash of everything that decides what a check run writes (NULL-safe)."""
    fields = ", ".join(
        f"coalesce(CAST({alias}.{column} AS VARCHAR), '\u2205')"
        for column in (
            "tool",
            "args",
            "transform_sql",
            "snapshot",
            "interval_minutes",
            "agent_id",
            "item_id",
            "one_shot",
            "expires_at",
        )
    )
    return f"md5(concat_ws('|', {fields}))"


RAW = (
    "raw AS (SELECT * FROM (SELECT unnest(from_json($raw_json, "
    '\'[{"check_id":"VARCHAR","payload":"VARCHAR","error":"VARCHAR"}]\'), '
    "recursive := true)))"
)
# Status of this tick's checks; a row counts only while its check still has the
# definition this tick ran, so an old run never touches a replaced check.
STATUS = (
    "(SELECT s.* FROM (SELECT unnest(from_json($status_json, "
    '\'[{"check_id":"VARCHAR","def_hash":"VARCHAR","error":"VARCHAR"}]\'), '
    "recursive := true)) s JOIN j.checks current ON current.id = s.check_id "
    f"AND {definition_hash('current')} = s.def_hash)"
)
LIMIT = "(SELECT CAST(coalesce(max(value), '5') AS INTEGER) FROM j.meta WHERE key = 'check_failure_limit')"
COLLECTOR = "(SELECT max(value) FROM j.meta WHERE key = 'collector')"
ITEM_COLUMNS = (
    "id, kind, title, agent_id, owner, source, source_ref, fingerprint, state, urgency, "
    "due_at, next_at, dlv_id, data, notes, created_at, created_by, updated_at, updated_by, closed_at"
)


def expand(value):
    """Replace {now}, {now+8d}, {now-3h} in string arguments with UTC RFC 3339 times."""
    if isinstance(value, str):

        def repl(m):
            t = now
            if m.group(1):
                n = int(m.group(2))
                delta = timedelta(hours=n) if m.group(3) == "h" else timedelta(days=n)
                t = t + delta if m.group(1) == "+" else t - delta
            return t.strftime("%Y-%m-%dT%H:%M:%SZ")

        return _PLACEHOLDER.sub(repl, value)
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    return value


def rows(check):
    """The typed item rows of one check, as a subquery that defines raw itself.

    Empty unless the check is still enabled with the definition this tick called.
    """
    current = (
        f"EXISTS (SELECT 1 FROM j.checks c WHERE c.id = '{check['id']}' AND c.enabled "
        f"AND {definition_hash('c')} = '{check['def_hash']}')"
    )
    return (
        f"(WITH {RAW} SELECT CAST(id AS VARCHAR) AS id, CAST(kind AS VARCHAR) AS kind, "
        "CAST(title AS VARCHAR) AS title, CAST(owner AS VARCHAR) AS owner, "
        "CAST(source_ref AS VARCHAR) AS source_ref, CAST(fingerprint AS VARCHAR) AS fingerprint, "
        "CAST(due_at AS TIMESTAMPTZ) AS due_at, CAST(next_at AS TIMESTAMPTZ) AS next_at, "
        "CAST(urgency AS VARCHAR) AS urgency, CAST(data AS JSON) AS data "
        f"FROM ({check['transform_sql']}) AS transformed WHERE {current})"
    )


def check_statements(check):
    """Statements that apply one check's rows; events rows come before the writes they log."""
    cid, snapshot = check["id"], bool(check["snapshot"]) and not check.get("incomplete")
    t = rows(check)
    stmts = [
        "INSERT INTO j.events (ts, item_id, actor, action, detail) "
        f"SELECT now(), t.id, current_actor(), 'check', '{cid}: ' || "
        "CASE WHEN i.id IS NULL THEN 'add' ELSE 'update' END "
        f"FROM {t} t LEFT JOIN j.items i ON i.id = t.id "
        "WHERE i.id IS NULL OR i.fingerprint IS DISTINCT FROM t.fingerprint",
        # A material change updates the item and reopens a prepared, delivered or snoozed one.
        "UPDATE j.items SET title = t.title, due_at = t.due_at, data = t.data, "
        "fingerprint = t.fingerprint, "
        "next_at = CASE WHEN items.state IN ('prepared', 'delivered', 'snoozed') THEN now() "
        "WHEN items.state = 'open' THEN t.next_at ELSE items.next_at END, "
        "state = CASE WHEN items.state IN ('prepared', 'delivered', 'snoozed') THEN 'open' "
        "ELSE items.state END, updated_at = now(), updated_by = current_actor() "
        f"FROM {t} t WHERE items.id = t.id AND items.fingerprint IS DISTINCT FROM t.fingerprint",
        f"INSERT INTO j.items ({ITEM_COLUMNS}) "
        "SELECT t.id, t.kind, t.title, c.agent_id, "
        "coalesce(t.owner, (SELECT max(value) FROM j.meta WHERE key = 'owner')), "
        f"'check:{cid}', t.source_ref, t.fingerprint, 'open', t.urgency, t.due_at, t.next_at, "
        "NULL, t.data, NULL, now(), current_actor(), now(), current_actor(), NULL "
        f"FROM {t} t JOIN j.checks c ON c.id = '{cid}' "
        "WHERE NOT EXISTS (SELECT 1 FROM j.items i WHERE i.id = t.id)",
    ]
    if snapshot:
        # A snapshot check returns the full current set: future items it no longer
        # returns vanished at the source. An empty answer never wipes the set.
        vanished = (
            f"source = 'check:{cid}' AND state NOT IN ('done', 'dropped') AND due_at > now() "
            f"AND id NOT IN (SELECT id FROM {t} t WHERE id IS NOT NULL) "
            f"AND EXISTS (SELECT 1 FROM {t} t)"
        )
        stmts += [
            "INSERT INTO j.events (ts, item_id, actor, action, detail) "
            f"SELECT now(), id, current_actor(), 'check', '{cid}: source vanished' "
            f"FROM j.items WHERE {vanished}",
            "UPDATE j.items SET state = 'dropped', closed_at = now(), notes = 'source vanished', "
            f"updated_at = now(), updated_by = current_actor() WHERE {vanished}",
        ]
    stmts.append(
        # A one-shot watch stops after its first hit.
        "UPDATE j.checks SET enabled = false, last_status = 'fired', last_run_at = now() "
        f"WHERE id = '{cid}' AND one_shot AND enabled AND EXISTS (SELECT 1 FROM {t} t)"
    )
    return stmts


STATUS_STATEMENTS = [
    # Status: an events row when a check starts failing, counters, last change.
    "INSERT INTO j.events (ts, item_id, actor, action, detail) "
    "SELECT now(), NULL, current_actor(), 'check_error', s.check_id || ': ' || s.error "
    f"FROM {STATUS} s JOIN j.checks c ON c.id = s.check_id "
    "WHERE s.error IS NOT NULL AND c.enabled AND c.last_status IS DISTINCT FROM s.error",
    "UPDATE j.checks SET last_status = coalesce(s.error, 'ok'), last_run_at = now() "
    f"FROM {STATUS} s WHERE s.check_id = checks.id AND checks.enabled "
    "AND checks.last_status IS DISTINCT FROM coalesce(s.error, 'ok')",
    "UPDATE j.checks SET consecutive_failures = CASE WHEN s.error IS NULL THEN 0 "
    "ELSE consecutive_failures + 1 END "
    f"FROM {STATUS} s WHERE s.check_id = checks.id AND checks.enabled "
    "AND (s.error IS NOT NULL OR consecutive_failures <> 0)",
]

HOUSEKEEPING = [
    # A check failing past the limit is disabled and raises one crew_health item.
    "INSERT INTO j.events (ts, item_id, actor, action, detail) "
    "SELECT now(), 'health:check:' || c.id || ':' || strftime(now() AT TIME ZONE 'UTC', '%Y%m%dT%H%M'), "
    "current_actor(), 'check', 'check ' || c.id || ' disabled after ' || c.consecutive_failures || ' failures' "
    f"FROM j.checks c WHERE c.enabled AND c.consecutive_failures >= {LIMIT} "
    "AND NOT EXISTS (SELECT 1 FROM j.items i WHERE i.kind = 'crew_health' "
    "AND i.source = 'check:' || c.id AND i.state NOT IN ('done', 'dropped'))",
    f"INSERT INTO j.items ({ITEM_COLUMNS}) "
    "SELECT 'health:check:' || c.id || ':' || strftime(now() AT TIME ZONE 'UTC', '%Y%m%dT%H%M'), "
    "'crew_health', 'Journal check ' || c.id || ' keeps failing and was disabled', "
    f"{COLLECTOR}, 'agent:' || {COLLECTOR}, 'check:' || c.id, c.id, NULL, 'open', 'digest', "
    "NULL, now(), NULL, to_json({check_id: c.id, failures: c.consecutive_failures, "
    "last_status: c.last_status, tool: c.tool}), NULL, now(), current_actor(), now(), current_actor(), NULL "
    f"FROM j.checks c WHERE c.enabled AND c.consecutive_failures >= {LIMIT} "
    "AND NOT EXISTS (SELECT 1 FROM j.items i WHERE i.kind = 'crew_health' "
    "AND i.source = 'check:' || c.id AND i.state NOT IN ('done', 'dropped'))",
    "UPDATE j.checks SET enabled = false, last_status = 'disabled after ' || consecutive_failures "
    f"|| ' failures', last_run_at = now() WHERE enabled AND consecutive_failures >= {LIMIT}",
    # Past events need no more preparation.
    "INSERT INTO j.events (ts, item_id, actor, action, detail) "
    "SELECT now(), id, current_actor(), 'check', 'event passed' FROM j.items "
    "WHERE kind = 'event' AND state NOT IN ('done', 'dropped') AND due_at < now() - INTERVAL 1 DAY",
    "UPDATE j.items SET state = 'done', closed_at = now(), notes = coalesce(notes, 'event passed'), "
    "updated_at = now(), updated_by = current_actor() "
    "WHERE kind = 'event' AND state NOT IN ('done', 'dropped') AND due_at < now() - INTERVAL 1 DAY",
    # Expired checks stop.
    "UPDATE j.checks SET enabled = false, last_status = 'expired', last_run_at = now() "
    "WHERE enabled AND expires_at < now()",
    # Retention: closed items after 180 days, history after 365 days.
    "DELETE FROM j.items WHERE state IN ('done', 'dropped') AND closed_at < now() - INTERVAL 180 DAY",
    "DELETE FROM j.events WHERE ts < now() - INTERVAL 365 DAY",
    # An open item keeps its notices: v_notice would show it as new again.
    "DELETE FROM j.notify_log WHERE ts < now() - INTERVAL 365 DAY AND (item_id IS NULL OR "
    "item_id NOT IN (SELECT id FROM j.items WHERE state NOT IN ('done', 'dropped')))",
]


# Every tool call's serialized arguments must stay below the guardrail limit
# (65536 characters, measured with non-ASCII escaped); the rest is headroom.
ARGS_BUDGET = 60000


def args_size(statements, params):
    return len(
        json.dumps(
            {"sources": sources, "sql": statements, "params": params, "commit": "journal collect"},
            separators=(",", ":"),
            default=str,
        )
    )


NOT_UNDERSTOOD = "output not understood; the tool's format may have changed"


async def understood(check, entry, empty_pattern):
    """False when a non-empty answer gave no row and is not the tool's empty answer."""
    payload = entry["payload"] or ""
    if not payload.strip() or re.search(empty_pattern, payload):
        return True
    counted = await cognis.tools.data_sql(
        sources=sources,
        sql=f"WITH {RAW} SELECT count(*) AS n FROM ({check['transform_sql']}) AS transformed",
        params={"raw_json": json.dumps([entry], ensure_ascii=False)},
    )
    return counted.data["rows"][0]["n"] > 0


def error_text(exc):
    return f"{type(exc).__name__}: {exc}"[:500]


# A query result is capped in size: read the due checks page by page.
due_checks = []
while True:
    page = await cognis.tools.data_sql(
        sources=sources,
        sql=(
            f"SELECT id, tool, args, transform_sql, snapshot, {definition_hash('c')} AS def_hash "
            "FROM j.checks c "
            "WHERE enabled AND (expires_at IS NULL OR expires_at > now()) AND id > $after "
            "AND (epoch(now())::BIGINT // 1800) % greatest(interval_minutes // 30, 1) = 0 ORDER BY id"
        ),
        params={"after": due_checks[-1]["id"] if due_checks else ""},
    )
    if not page.data["rows"] and page.data.get("truncated"):
        raise RuntimeError("a check definition is larger than a query result")
    due_checks += page.data["rows"]
    if not page.data.get("truncated"):
        break


async def read_call(tool, args):
    """The check's tool, refused unless this call is a read."""
    descriptor = await cognis.tools.describe(tool)
    if not descriptor.get("read_only"):
        argument, reads = READ_OPERATIONS.get(descriptor["name"], (None, ()))
        if argument is None or args.get(argument) not in reads:
            raise PermissionError(f"{descriptor['name']} with these arguments is not a read")
    return cognis.tools.load(descriptor["tool_id"])


class PublicationFailed(Exception):
    """A batch lost the race twice or has an uncertain outcome: the tick fails, not the check."""


async def commit(statements, params):
    """Commit one batch; on a conflict with another writer, run it once more on the new head.

    The statements are keyed by id and guarded by state, and the transforms read
    the head they run on, so running them again is correct. A second conflict or
    an uncertain outcome raises PublicationFailed; any other error (a failing
    transform or guard row) is raised as it is.
    """
    for attempt in range(2):
        try:
            return await cognis.tools.data_sql(
                sources=sources, sql=statements, params=params, commit="journal collect"
            )
        except Exception as exc:
            value = getattr(exc, "value", None)
            if not isinstance(value, dict):
                raise
            if value.get("outcome_certainty", "known") != "known":
                raise PublicationFailed("journal write has an uncertain outcome") from exc
            # Only data_sql's structured error has a code; a guardrail denial is plain text.
            data = value.get("data")
            if not isinstance(data, dict) or data.get("code") != "conflict":
                raise
            if attempt:
                raise PublicationFailed("journal write lost to other writers twice") from exc


status, committed = [], []
for check in due_checks:
    entry = {"check_id": check["id"], "payload": None, "error": None}
    try:
        if not _CHECK_ID.match(check["id"]):
            raise ValueError("invalid check id")
        args = check["args"]
        if isinstance(args, str):
            args = json.loads(args)
        # Optional "_fields": keep only these keys of a list-of-objects result,
        # so large structured results stay small in the batch.
        fields = args.pop("_fields", None)
        empty_pattern = args.pop("_empty_pattern", None)
        # checks.tool is a canonical tool ID (or a callable name of older checks).
        result = await (await read_call(check["tool"], args))(**expand(args))
        data = result.data
        # A cut-off answer is not the full set: apply it, but drop nothing.
        check["incomplete"] = bool(result.truncated)
        if fields and isinstance(data, list):
            data = [{k: row.get(k) for k in fields} for row in data if isinstance(row, dict)]
        # Recipes read JSON; a custom check over a text-only tool reads the text.
        entry["payload"] = result.text if data is None else json.dumps(data, ensure_ascii=False)
        if empty_pattern and not await understood(check, entry, empty_pattern):
            raise ValueError(NOT_UNDERSTOOD)
        statements = check_statements(check)
        params = {"raw_json": json.dumps([entry], ensure_ascii=False)}
        size = args_size(statements, params)
        if size > ARGS_BUDGET:
            raise ValueError(
                f"the tool result is too large to write ({size} characters with the "
                f"transform, limit {ARGS_BUDGET}); narrow the check's args or use _fields"
            )
        # Each check commits on its own: a failing transform or guard row stays this
        # check's error, and every call stays below the guardrail's argument limit.
        applied = await commit(statements, params)
        revision = (applied.data or {}).get("revisions", {}).get("j")
        if revision:
            committed.append(revision)
        if check["incomplete"] and check["snapshot"]:
            # Its items still apply; the status counts toward disabling the check.
            entry["error"] = "incomplete result: nothing dropped"
    except Exception as exc:  # one failing check must not block the others
        if isinstance(exc, PublicationFailed):
            raise
        entry["error"] = error_text(exc)
    status.append(
        {"check_id": entry["check_id"], "def_hash": check["def_hash"], "error": entry["error"]}
    )


def status_params(rows):
    return {"status_json": json.dumps(rows, ensure_ascii=False)}


# The status batches must fit as well. STATUS_STATEMENTS touch only the checks in
# their status_json, so they run once per chunk; HOUSEKEEPING (disabling failing
# checks) runs once with the last chunk, after every status counter is current.
# Every chunk is measured as if it carried HOUSEKEEPING before it is sent.
FINAL = STATUS_STATEMENTS + HOUSEKEEPING
chunks, chunk = [], []
for row in status:
    if chunk and args_size(FINAL, status_params([*chunk, row])) > ARGS_BUDGET:
        chunks.append(chunk)
        chunk = []
    chunk.append(row)
    if args_size(FINAL, status_params(chunk)) > ARGS_BUDGET:
        raise RuntimeError(f"the status of check {row['check_id']} is too large to write")
chunks.append(chunk)
for index, chunk in enumerate(chunks):
    statements = FINAL if index == len(chunks) - 1 else STATUS_STATEMENTS
    applied = await commit(statements, status_params(chunk))
    revision = (applied.data or {}).get("revisions", {}).get("j")
    if revision:
        committed.append(revision)
await cognis.emit(
    {
        "checks_run": len(status),
        "check_errors": [s["check_id"] for s in status if s["error"]],
        "committed": committed[-1] if committed else None,
    }
)
