"""Portable DuckDB execution over caller-authorized, staged tabular data."""

from __future__ import annotations

import itertools
import json
import logging
import re
import secrets
import shutil
import sqlite3
import string
import unicodedata
from contextlib import closing
from datetime import date, time
from decimal import Decimal
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SOURCE_REWRITE_UNSUPPORTED = "source_rewrite_unsupported"
SQL_USER_ERROR = "sql_user_error"
USER_ERROR_MAX_CHARS = 500
ENGINE_ERROR_MAX_CHARS = 1000
# Only this much of an error() argument is kept and read, however long the argument is.
_USER_ERROR_SCAN_CHARS = 4 * USER_ERROR_MAX_CHARS
INTERNAL_DATA_SQL_TOOL = "__cognis_data_sql"
NATIVE_FORMATS = frozenset({"duckdb", "sqlite"})
SQL_ERRORS = {
    "sql_resource_limit": "The SQL operation exceeded available memory or temporary disk space.",
    "sql_disallowed_statement": "Only SELECT, INSERT, UPDATE, DELETE and supported table DDL are allowed.",
    "sql_invalid_statement": "DuckDB could not parse or execute the statement.",
    "sql_invalid_arguments": "The data_sql arguments do not form a valid call.",
    "sql_invalid_parameters": "Use $name parameters with JSON scalar or list values.",
    "sql_invalid_source": "The source could not be loaded as a supported table or database.",
    "sql_json_not_tabular": "SQL requires a JSON array of objects. Use artifact_write with a patch for a state document.",
    "sql_duplicate_columns": "Use distinct names for result columns.",
    "sql_invalid_source_alias": "Use distinct names that do not collide with working catalogs.",
    "sql_multiple_native_targets": "A transaction may modify only one DuckDB or SQLite source.",
    "sql_read_only_source": "This source is read-only.",
    "sql_rebase_working_schema": "Cannot rebase a session with committed working tables.",
    "session_source_changed": "The session source vector changed; inspect and retry.",
    "session_commit_pending": "A commit is still being confirmed; retry.",
    SOURCE_REWRITE_UNSUPPORTED: "Rewriting this source would change untouched values or metadata.",
    SQL_USER_ERROR: "A statement stopped the batch with error().",
    "sql_invalid_guard": "The cognis_guard view could not be evaluated.",
}
GUARD_VIEW = "cognis_guard"


class SQLUserError(ValueError):
    """A statement's own error() call stopped the batch; ``message`` is display-safe."""

    def __init__(self, message: str) -> None:
        super().__init__(SQL_USER_ERROR)
        self.message = message


class SQLError(ValueError):
    """A failure the caller can act on; ``details`` never hold row or parameter values."""

    def __init__(self, code: str, message: str | None = None, **fields: Any) -> None:
        super().__init__(code)
        self.details: dict[str, Any] = {
            "code": code,
            "message": message or SQL_ERRORS.get(code, code),
            **fields,
        }


# Binding errors reported with DuckDB's summary when every captured name occurs in the
# failing statement, so the reply holds only DuckDB's wording and text the caller sent.
# Other binding errors can name catalog entries, which DuckDB fills from rows (a CSV
# header, PIVOT, `*`), or values bound to parameters (query_table($name || '_x')).
_BINDING_SUMMARIES = tuple(
    re.compile(pattern)
    for pattern in (
        r'Binder Error: Referenced column "([^"\n]+)" not found in FROM clause!',
        r'Binder Error: Referenced table "([^"\n]+)" not found!',
        r'Binder Error: Table "([^"\n]+)" does not have a column (?:named|with name) "([^"\n]+)"',
        r'Binder Error: Column "([^"\n]+)" does not exist on (?:left|right) side of join!',
        r'Binder Error: column "([^"\n]+)" must appear in the GROUP BY clause or must be part '
        r"of an aggregate function\.",
        r"Binder Error: Referenced update column (\S+) not found in table!",
        r"Binder Error: table (\S+) has \d+ columns but \d+ values were supplied",
        r"Catalog Error: (?:Table|Scalar Function|Table Function|Aggregate Function|Type) "
        r"with name (\S+) does not exist!",
        r'Catalog Error: Table with name "([^"\n]+)" already exists!',
    )
)


def _engine_error(exc: Exception, index: int | None, statement: str | None) -> SQLError:
    """Describe a DuckDB failure of the ``statement`` text (None: it did not parse)."""
    import duckdb

    error_class = type(exc).__name__
    summary = str(exc).split("\n", 1)[0]
    if statement is None and isinstance(exc, (duckdb.ParserException, duckdb.SyntaxException)):
        # The parser sees only the submitted SQL.
        message = str(exc)
    elif statement is not None and any(
        (match := pattern.fullmatch(summary)) and all(name in statement for name in match.groups())
        for pattern in _BINDING_SUMMARIES
    ):
        message = summary
    else:
        message = (
            f"DuckDB raised {error_class}. Its text is withheld because it can contain "
            "row or parameter values."
        )
    if len(message) > ENGINE_ERROR_MAX_CHARS:
        message = message[: ENGINE_ERROR_MAX_CHARS - 1].rstrip() + "…"
    fields: dict[str, Any] = {"error_class": error_class}
    if index is not None:
        fields["statement_index"] = index
    return SQLError("sql_invalid_statement", message, **fields)


def _statements(connection: Any, sql: str | list[str]) -> list[tuple[str, list[Any]]]:
    """Split a batch into the statements the caller wrote: text from its first token, parse.

    DuckDB parses a PIVOT whose columns come from the data into statements creating
    its ENUM types followed by the statement itself, and none of them keeps its SQL,
    so each part between semicolons is parsed on its own.
    """
    import duckdb

    statements: list[tuple[str, list[Any]]] = []
    for text in [sql] if isinstance(sql, str) else sql:
        encoded = text.encode()
        ends = [
            position
            for position, kind in duckdb.tokenize(text)
            if kind == duckdb.token_type.operator and encoded[position : position + 1] == b";"
        ]
        start = 0
        for end in [*ends, len(encoded)]:
            part, start = encoded[start:end].decode(), end + 1
            try:
                parsed = connection.extract_statements(part)
            except duckdb.Error as exc:
                raise _engine_error(exc, len(statements), None) from exc
            if not parsed:
                continue
            if len(parsed) > 1 and not (
                all(_generated(statement) for statement in parsed)
                and all(statement.type.name == "CREATE" for statement in parsed[:-1])
            ):
                raise SQLError(
                    "sql_invalid_statement",
                    "DuckDB read several statements here; separate them with semicolons.",
                    statement_index=len(statements),
                )
            tokens = duckdb.tokenize(part)
            first = tokens[0][0] if tokens else 0
            statements.append((part.encode()[first:].decode().strip(), parsed))
    return statements


def _generated(statement: Any) -> bool:
    """Whether DuckDB generated ``statement`` (a PIVOT expansion) rather than parsed its text."""
    try:
        return bool(statement.query == "")
    except IndexError:
        # DuckDB slices its empty text at the position of the PIVOT it came from.
        return True


def user_error_text(value: str) -> str:
    """Bound untrusted error() text to one line without control or format characters."""
    chars = []
    for char in value[:_USER_ERROR_SCAN_CHARS]:
        category = unicodedata.category(char)
        if category == "Cc":
            chars.append(" ")
        elif not category.startswith("C"):
            chars.append(char)
    text = " ".join("".join(chars).split())
    if not text:
        return SQL_ERRORS[SQL_USER_ERROR]
    if len(text) > USER_ERROR_MAX_CHARS or len(value) > _USER_ERROR_SCAN_CHARS:
        text = text[: USER_ERROR_MAX_CHARS - 1].rstrip() + "…"
    return text


class UserErrors:
    """Own error() on one connection so its failures are told apart from engine errors.

    DuckDB reports error() and data-bearing engine failures (malformed JSON input,
    unparsable dates) as the same Invalid Input Error. A temporary macro routes
    error() to a volatile Python function returning NULL, like the builtin, which
    records the text and raises a per-connection secret no statement can produce,
    numbered per call so parallel threads cannot swap texts.
    """

    def __init__(self, connection: Any) -> None:
        from duckdb import sqltypes

        self._token = secrets.token_hex(16)
        self._messages: dict[int, str] = {}
        self._calls = itertools.count()
        connection.create_function(
            "__cognis_error",
            self._raise,
            [sqltypes.VARCHAR],
            sqltypes.SQLNULL,
            side_effects=True,
        )
        connection.execute("CREATE TEMP MACRO error(message) AS __cognis_error(message)")

    def _raise(self, message: str) -> None:
        call = next(self._calls)
        # One character past the scan keeps the truncation mark without the full argument.
        self._messages[call] = message[: _USER_ERROR_SCAN_CHARS + 1]
        raise RuntimeError(f"{self._token}:{call}:")

    def message(self, exc: Exception) -> str | None:
        """Return the display-safe text when ``exc`` came from error(), otherwise None."""
        match = re.search(rf"{self._token}:(\d+):", str(exc))
        messages, self._messages = self._messages, {}
        if match is None or int(match[1]) not in messages:
            return None
        return user_error_text(messages[int(match[1])])


def bind_current_actor(connection: Any, actor: str | None) -> None:
    """Define current_actor() as the caller the controller authenticated for this batch.

    A temporary macro is found before any macro of an attached source, so a source
    cannot forge it, and batches cannot create, replace or drop macros. Without a
    known caller it is an empty string: a NULL constant would change the column types
    of views bound against a string, which DuckDB then refuses to read.
    """
    connection.execute(f"CREATE OR REPLACE TEMP MACRO current_actor() AS {literal(actor or '')}")


def _check_guards(
    connection: Any,
    dirty: set[str],
    sources: dict[str, dict[str, Any]],
    user_errors: UserErrors,
) -> None:
    """Reject the open transaction when a written DuckDB source's guard view returns a row."""
    import duckdb

    for alias in sorted(dirty):
        if sources[alias]["format"] != "duckdb":
            continue
        found = connection.execute(
            # DuckDB matches identifiers case-insensitively, and so does this lookup.
            "SELECT database_name, schema_name, view_name FROM duckdb_views() "
            "WHERE lower(database_name) = ? AND lower(schema_name) = 'main' "
            "AND lower(view_name) = ?",
            [alias.lower(), GUARD_VIEW],
        ).fetchone()
        if found is None:
            continue
        try:
            row = connection.execute(
                f"SELECT CAST(problem AS VARCHAR) FROM {'.'.join(map(quote, found))} LIMIT 1"
            ).fetchone()
        except duckdb.OutOfMemoryException:
            raise
        except duckdb.Error as exc:
            if (message := user_errors.message(exc)) is not None:
                raise SQLUserError(message) from exc
            raise SQLError(
                "sql_invalid_guard",
                f"The {GUARD_VIEW} view of source '{alias}' could not be evaluated "
                f"({type(exc).__name__}); it needs a problem column.",
                source=alias,
            ) from exc
        if row is not None:
            raise SQLUserError(
                user_error_text(row[0])
                if row[0]
                else f"The {GUARD_VIEW} view of source '{alias}' rejected the batch."
            )


def executor_sql_required(arguments: dict[str, Any]) -> bool:
    """Decide the SQL execution site without consulting an executor."""
    sources = arguments.get("sources")
    return (
        "session" in arguments
        or "open" in arguments
        or bool(arguments.get("close"))
        or (
            isinstance(sources, dict)
            and any(
                isinstance(value, str) and not value.startswith("art_")
                for value in sources.values()
            )
        )
    )


_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z_0-9]*)'
_TARGET = rf"{_IDENT}(?:\s*\.\s*{_IDENT}){{0,2}}"
_DML = {
    "INSERT": re.compile(rf"INSERT\s+INTO\s+({_TARGET})(?=\s|\(|$)", re.I),
    "UPDATE": re.compile(rf"UPDATE\s+({_TARGET})(?=\s|$)", re.I),
    "DELETE": re.compile(rf"DELETE\s+FROM\s+({_TARGET})(?=\s|$)", re.I),
}
# IF NOT EXISTS is never a table name, and a name ends where no qualifier follows.
_NOT_EXISTS = r"(?:IF\s+NOT\s+EXISTS\s+)"
_END = r"(?!\s*\.)(?=\s|\(|$)"
_CREATE = re.compile(
    rf"CREATE\s+(?:(TEMP|TEMPORARY)\s+)?TABLE\s+{_NOT_EXISTS}?(?!{_NOT_EXISTS})({_IDENT}){_END}",
    re.I,
)
_ALTER = re.compile(
    rf"ALTER\s+TABLE\s+({_TARGET})\s+ADD\s+COLUMN\s+{_NOT_EXISTS}?(?!{_NOT_EXISTS})({_IDENT})\s+",
    re.I,
)
_DROP = re.compile(rf"DROP\s+TABLE\s+({_IDENT})\s*;?\s*$", re.I)
# Schema changes of an attached native source, always named through its alias.
_SOURCE_CREATE = re.compile(
    rf"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW)\s+{_NOT_EXISTS}?(?!{_NOT_EXISTS})({_TARGET}){_END}",
    re.I,
)
_SOURCE_DROP = re.compile(rf"DROP\s+(?:TABLE|VIEW)\s+(?:IF\s+EXISTS\s+)?({_TARGET})\s*;?\s*$", re.I)
_SOURCE_ALTER = re.compile(
    rf"ALTER\s+TABLE\s+({_TARGET})\s+(?:"
    rf"DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?{_IDENT}\s*;?\s*$"
    rf"|RENAME\s+(?:COLUMN\s+{_IDENT}\s+)?TO\s+({_IDENT})\s*;?\s*$)",
    re.I,
)
# DuckDB separates tokens only by ASCII whitespace and comments; other Unicode
# spaces (U+2028) can be part of an unquoted name.
_TOKEN_END = re.compile(r"[ \t\n\r\f\v]|--|/\*")


def _classified_text(text: str) -> str:
    """Return one statement's tokens without comments, for statement classification.

    DuckDB accepts comments between any two tokens, so the allowlist matches this
    text instead of the raw statement. String constants are irrelevant to it.
    """
    import duckdb

    encoded = text.encode()
    tokens = duckdb.tokenize(text)
    words = []
    for (start, kind), (end, _) in zip(tokens, [*tokens[1:], (len(encoded), None)], strict=True):
        part = encoded[start:end].decode()
        if kind == duckdb.token_type.string_const:
            words.append("''")
        elif kind == duckdb.token_type.identifier:
            # A name the allowlist cannot spell whole (e.g. non-ASCII) matches no rule.
            match = re.match(_IDENT, part)
            whole = match and (match.end() == len(part) or _TOKEN_END.match(part, match.end()))
            words.append(match[0] if match and whole else "?")
        else:
            words.append(_TOKEN_END.split(part, maxsplit=1)[0] or "?")
    return " ".join(words)


def quote(value: str) -> str:
    """Quote a DuckDB identifier."""
    return '"' + value.replace('"', '""') + '"'


def literal(value: str) -> str:
    """Quote an internally generated DuckDB string literal."""
    return "'" + value.replace("'", "''") + "'"


def sql_value(value: Any) -> Any:
    """Make a DuckDB cell JSON serializable."""
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (tuple, list)):
        return [sql_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): sql_value(item) for key, item in value.items()}
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, float) and not (-float("inf") < value < float("inf")):
        return str(value)
    return value


def select_cursor(connection: Any, sql: str, params: dict[str, Any]) -> Any:
    """Execute just one SELECT with DuckDB-bound parameters."""
    statements = connection.extract_statements(sql)
    if len(statements) != 1 or statements[0].type.name != "SELECT":
        raise ValueError("exactly one SELECT or WITH query is required")
    return connection.execute(statements[0], _bound(statements[0], params))


def _bound(statement: Any, params: dict[str, Any]) -> dict[str, Any]:
    names = statement.named_parameters
    if any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name not in params for name in names
    ):
        raise ValueError("sql_invalid_parameters")
    return {name: params[name] for name in names}


def _preview(cursor: Any) -> dict[str, Any]:
    columns = [item[0] for item in cursor.description]
    if len(columns) != len(set(columns)):
        raise ValueError("sql_duplicate_columns")
    rows: list[dict[str, Any]] = []
    size = 2
    for raw in cursor.fetchmany(1001):
        if len(rows) == 1000:
            return {"rows": rows, "truncated": True}
        row = {name: sql_value(value) for name, value in zip(columns, raw, strict=True)}
        size += len(json.dumps(row, separators=(",", ":"), allow_nan=False).encode()) + 1
        if size > 24_000:
            return {"rows": rows, "truncated": True}
        rows.append(row)
    return {"rows": rows, "truncated": False}


def _identifiers(text: str) -> list[str]:
    return [
        (part[1:-1].replace('""', '"') if part.startswith('"') else part).translate(
            str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
        )
        for part in re.findall(_IDENT, text)
    ]


def _json_columns(connection: Any, path: str) -> list[str]:
    valid, kind = connection.execute(
        "SELECT json_valid(content), CASE WHEN json_valid(content) THEN json_type(content) END "
        "FROM read_text(?)",
        [path],
    ).fetchone()
    if not valid or kind != "ARRAY":
        raise ValueError("sql_json_not_tabular")
    kinds = connection.execute(
        "SELECT DISTINCT j.type FROM read_text(?), LATERAL json_each(content) j",
        [path],
    ).fetchall()
    if any(item[0] != "OBJECT" for item in kinds):
        raise ValueError("sql_json_not_tabular")
    rows = connection.execute(
        "SELECT DISTINCT k.key FROM read_text(?), LATERAL json_each(content) j, "
        "LATERAL json_each(j.value) k ORDER BY k.key",
        [path],
    ).fetchall()
    columns = [item[0] for item in rows]
    if not columns or len(set(map(str.lower, columns))) != len(columns) or "" in columns:
        raise ValueError(SOURCE_REWRITE_UNSUPPORTED)
    duplicate_keys = connection.execute(
        "SELECT count(*) FROM read_text(?), LATERAL json_each(content) j "
        "WHERE len(json_keys(j.value)) != len(list_distinct(json_keys(j.value)))",
        [path],
    ).fetchone()
    if duplicate_keys and duplicate_keys[0]:
        raise ValueError(SOURCE_REWRITE_UNSUPPORTED)
    return columns


def stage_sources(
    connection: Any,
    sources: dict[str, dict[str, Any]],
    directory: Path,
    *,
    mutable: bool,
) -> dict[str, dict[str, Any]]:
    """Load private flat working tables and attach native files, copying before writes."""
    names = [name.lower() for name in sources]
    database = connection.execute("SELECT current_database()").fetchone()[0].lower()
    if len(set(names)) != len(names) or any(
        name in {"temp", "main", "system", database} or name.startswith("__cognis_")
        for name in names
    ):
        raise ValueError("sql_invalid_source_alias")
    state: dict[str, dict[str, Any]] = {}
    for name, source in sources.items():
        path, format = source["path"], source["format"]
        writable = mutable and source.get("writable", True)
        target = quote(name)
        work = {"format": format, "path": path, "writable": writable}
        if format in NATIVE_FORMATS:
            options = ["TYPE SQLITE"] if format == "sqlite" else []
            if writable:
                copy = str(directory / f"source-{len(state)}.{format}")
                shutil.copyfile(path, copy)
                path = work["path"] = copy
            else:
                options.append("READ_ONLY")
            suffix = f" ({', '.join(options)})" if options else ""
            connection.execute(f"ATTACH {literal(path)} AS {target}{suffix}")
        elif format == "csv":
            columns = connection.execute(
                "DESCRIBE SELECT * FROM read_csv(?, all_varchar=true, header=true)", [path]
            ).fetchall()
            force = ", ".join(literal(item[0]) for item in columns)
            connection.execute(
                f"CREATE TEMP TABLE {target} AS SELECT * FROM read_csv(?, all_varchar=true, "
                f"header=true, force_not_null=[{force}])",
                [path],
            )
        elif format == "json":
            columns = _json_columns(connection, path)
            fields = ", ".join(
                f"json_extract(j.value, {literal('/' + col.replace('~', '~0').replace('/', '~1'))}) "
                f"AS {quote(col)}"
                for col in columns
            )
            connection.execute(
                f"CREATE TEMP TABLE {target} AS SELECT {fields} "
                "FROM read_text(?), LATERAL json_each(content) j ORDER BY CAST(j.key AS UBIGINT)",
                [path],
            )
        elif format == "parquet":
            connection.execute(
                f"CREATE TEMP TABLE {target} AS SELECT * FROM read_parquet(?)", [path]
            )
            if writable:
                coarser = connection.execute(
                    r"SELECT count(*) FROM parquet_schema(?) WHERE "
                    r"logical_type LIKE '%NANOS=NanoSeconds%' AND duckdb_type NOT LIKE '%\_NS' ESCAPE '\'",
                    [path],
                ).fetchone()
                metadata = connection.execute(
                    "SELECT key, value FROM parquet_kv_metadata(?)", [path]
                ).fetchall()
                try:
                    work["metadata"] = [(key.decode(), value.decode()) for key, value in metadata]
                except UnicodeDecodeError:
                    work["unsafe"] = True
                if coarser and coarser[0]:
                    work["unsafe"] = True
        else:
            raise ValueError("sql_invalid_source")
        state[name.lower()] = work
    return state


def _mutation_target(parts: list[str], sources: dict[str, dict[str, Any]]) -> str:
    # DuckDB's JSON parser only exposes SELECT. For DML accept only
    # unqualified working tables and unambiguous attached catalog references.
    if len(parts) == 1:
        alias = parts[0]
    elif parts[:-1] == ["temp", "main"]:
        alias = parts[-1]
    elif parts[0] in sources and sources[parts[0]]["format"] in NATIVE_FORMATS:
        return parts[0]
    else:
        raise ValueError("sql_disallowed_statement")
    if alias.startswith("__cognis_") or (
        alias in sources and sources[alias]["format"] in NATIVE_FORMATS
    ):
        raise ValueError("sql_disallowed_statement")
    return alias


def _source_object(parts: list[str], sources: dict[str, dict[str, Any]]) -> str:
    """Return the native source alias that owns a qualified table or view name."""
    if (
        len(parts) not in (2, 3)
        or parts[0] not in sources
        or sources[parts[0]]["format"] not in NATIVE_FORMATS
        or any(part.startswith("__cognis_") for part in parts[1:])
    ):
        raise ValueError("sql_disallowed_statement")
    return parts[0]


def run_statements(
    connection: Any,
    sql: str | list[str],
    params: dict[str, Any],
    sources: dict[str, dict[str, Any]],
    *,
    user_errors: UserErrors,
    actor: str | None,
    read_only: bool = False,
    result_table: str | None = None,
    persistent_working: bool = False,
    commit_pending: bool = False,
) -> tuple[dict[str, Any], set[str], bool]:
    """Validate the batch, execute one transaction, and return preview and dirty aliases.

    A statement's own error() call raises SQLUserError with its bounded text. Other
    failures of one statement raise SQLError with its index in the batch and, for
    parse errors and common binding mistakes, DuckDB's text. ``actor`` is what
    current_actor() returns. A written DuckDB source that defines a cognis_guard
    view is checked before the transaction commits: its first row's ``problem``
    aborts the batch as SQLUserError.
    """
    import duckdb

    bind_current_actor(connection, actor)
    dirty: set[str] = set()
    result: dict[str, Any] = {"rows": [], "truncated": False}
    writes = False
    index: int | None = None
    statements: list[tuple[str, list[Any]]] = []
    try:
        statements = _statements(connection, sql)
        kinds = [parsed[-1].type.name for _, parsed in statements]
        if not statements:
            raise SQLError("sql_invalid_statement", "The sql holds no statement.")
        if commit_pending and any(kind != "SELECT" for kind in kinds):
            raise ValueError("session_commit_pending")
        if (read_only or result_table is not None) and kinds != ["SELECT"]:
            raise SQLError("sql_disallowed_statement", "Only one SELECT is allowed here.")
        prepared: list[tuple[list[tuple[Any, dict[str, Any]]], str, str | None]] = []
        for text, parsed in statements:
            index = len(prepared)
            kind = parsed[-1].type.name
            target = None
            head = _classified_text(text)
            executables: list[tuple[Any, dict[str, Any]]] = [
                (statement, _bound(statement, params)) for statement in parsed
            ]
            if kind == "SELECT" and re.match(r"(?:SELECT|WITH|PIVOT|UNPIVOT)\b", text, re.I):
                if result_table is not None:
                    # DuckDB expands a PIVOT in this text again.
                    executables = [
                        (
                            f"CREATE TEMP TABLE {quote(result_table)} AS {text}",
                            _bound(parsed[-1], params),
                        )
                    ]
            elif kind in _DML and (match := _DML[kind].match(head)):
                encoded = text.encode()
                if any(
                    re.match(rb"RETURNING\b", encoded[position:], re.I)
                    for position, _ in duckdb.tokenize(text)
                ):
                    raise ValueError("sql_disallowed_statement")
                target = _mutation_target(_identifiers(match[1]), sources)
            elif kind == "CREATE" and (match := _CREATE.match(head)):
                name = _identifiers(match[2])[0]
                if (
                    name in sources
                    or name.startswith("__cognis_")
                    or (persistent_working and match[1])
                ):
                    raise ValueError("sql_disallowed_statement")
            elif kind == "CREATE" and (match := _SOURCE_CREATE.match(head)):
                target = _source_object(_identifiers(match[1]), sources)
            elif kind == "ALTER" and (match := _ALTER.match(head)):
                target = _mutation_target(_identifiers(match[1]), sources)
                if _identifiers(match[2])[0].startswith("__cognis_"):
                    raise ValueError("sql_disallowed_statement")
            elif kind == "ALTER" and (match := _SOURCE_ALTER.match(head)):
                target = _source_object(_identifiers(match[1]), sources)
                if match[2] is not None and _identifiers(match[2])[0].startswith("__cognis_"):
                    raise ValueError("sql_disallowed_statement")
            elif kind == "DROP" and (match := _DROP.match(head)):
                name = _identifiers(match[1])[0]
                if name in sources or name.startswith("__cognis_"):
                    raise ValueError("sql_disallowed_statement")
            elif kind == "DROP" and (match := _SOURCE_DROP.match(head)):
                target = _source_object(_identifiers(match[1]), sources)
            else:
                raise ValueError("sql_disallowed_statement")
            if target in sources:
                source = sources[target]
                if not source["writable"]:
                    raise ValueError("sql_read_only_source")
                if source.get("unsafe"):
                    raise ValueError(SOURCE_REWRITE_UNSUPPORTED)
            writes |= kind != "SELECT"
            prepared.append((executables, kind, target))
        index = None
        native = {
            target
            for _, _, target in prepared
            if target in sources and sources[target]["format"] in NATIVE_FORMATS
        }
        if len(native) > 1:
            raise ValueError("sql_multiple_native_targets")
        connection.execute("BEGIN TRANSACTION READ ONLY" if commit_pending else "BEGIN")
        try:
            for position, (executables, kind, target) in enumerate(prepared):
                index = position
                for executable, bound in executables:
                    cursor = connection.execute(executable, bound)
                if kind == "SELECT":
                    if result_table is not None:
                        cursor = connection.execute(f"SELECT * FROM {quote(result_table)}")
                    result = _preview(cursor)
                elif (
                    target is not None
                    and target in sources
                    # Schema changes always publish; data changes only when rows changed.
                    and (kind in {"ALTER", "CREATE", "DROP"} or cursor.fetchone() != (0,))
                ):
                    dirty.add(target)
            index = None
            _check_guards(connection, dirty, sources, user_errors)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    except duckdb.OutOfMemoryException:
        raise
    except duckdb.Error as exc:
        if (message := user_errors.message(exc)) is not None:
            raise SQLUserError(message) from exc
        failed = statements[index][0] if index is not None and index < len(statements) else None
        raise _engine_error(exc, index, failed) from exc
    except ValueError as exc:
        if index is None or isinstance(exc, SQLError) or str(exc) not in SQL_ERRORS:
            raise
        raise SQLError(str(exc), statement_index=index) from exc
    return result, dirty, writes


def saves_result(connection: Any, save: dict[str, Any], sql: str | list[str] | None) -> bool:
    """Whether save_as saves the result of ``sql`` (one SELECT) rather than every created table.

    Fails before any statement runs when the tables cannot be saved in the requested format.
    """
    if "table" in save:
        return False
    if sql is not None:
        try:
            statements = _statements(connection, sql)
        except SQLError:
            # run_statements reports the parse error with its details.
            return True
        if len(statements) == 1 and statements[0][1][-1].type.name == "SELECT":
            return True
    if save["format"] != "duckdb":
        raise SQLError(
            "sql_invalid_arguments",
            "Parquet holds one table: give sql with exactly one SELECT or save_as.table, "
            "or use format duckdb to save every table the call created.",
            argument="save_as",
        )
    return False


def export_source(connection: Any, name: str, source: dict[str, Any], output: Path) -> None:
    """Export a changed working source in its original format.

    Native sources are written fresh, so rows deleted or updated in the working file
    do not keep their space in the published revision.
    """
    import duckdb

    format = source["format"]
    if format in NATIVE_FORMATS:
        failure: Exception | None = None
        if format == "duckdb":
            connection.execute(f"ATTACH {literal(str(output))} AS __cognis_publish")
            try:
                _copy_catalog(connection, name, "__cognis_publish")
                connection.execute("CHECKPOINT __cognis_publish")
            except duckdb.OutOfMemoryException:
                raise
            except duckdb.Error as exc:
                failure = exc
            finally:
                connection.execute("DETACH __cognis_publish")
        else:
            try:
                with closing(sqlite3.connect(source["path"])) as database:
                    database.execute("VACUUM INTO ?", [str(output)])
            except sqlite3.Error as exc:
                failure = exc
        if failure is not None:
            # Some valid sources cannot be written again: a row whose foreign key names a
            # row of its own table, a default or check bound to the source's alias, a
            # SQLite collation only its application defines. They keep their dead space.
            logger.warning("data_sql publishes an uncompacted source: %s", type(failure).__name__)
            for partial in (output, output.with_name(output.name + ".wal")):
                partial.unlink(missing_ok=True)
            if format == "duckdb":
                connection.execute(f"CHECKPOINT {quote(name)}")
            shutil.copyfile(source["path"], output)
    elif format == "json":
        cursor = connection.execute(f"SELECT * FROM {quote(name)}")
        columns = [(str(item[0]), str(item[1])) for item in cursor.description]
        with output.open("w", encoding="utf-8") as stream:
            stream.write("[")
            separator = ""
            while rows := cursor.fetchmany(256):
                for row in rows:
                    stream.write(separator)
                    stream.write("{")
                    fields = []
                    for (key, kind), value in zip(columns, row, strict=True):
                        if value is not None:
                            encoded = value if kind == "JSON" else json.dumps(sql_value(value))
                            fields.append(f"{json.dumps(key)}:{encoded}")
                    stream.write(",".join(fields))
                    stream.write("}")
                    separator = ","
            stream.write("]\n")
    else:
        options = "FORMAT CSV, HEADER" if format == "csv" else "FORMAT PARQUET"
        if metadata := source.get("metadata"):
            pairs = ", ".join(f"{literal(key)}: {literal(value)}" for key, value in metadata)
            options += f", KV_METADATA {{{pairs}}}"
        connection.execute(f"COPY {quote(name)} TO {literal(str(output))} ({options})")


def export_table(connection: Any, table: str | None, format: str, output: Path) -> None:
    """Save a working table as a new dataset; ``None`` saves every created table as DuckDB."""
    if format == "parquet":
        assert table is not None, "saves_result refuses Parquet for created tables"
        connection.execute(f"COPY {quote(table)} TO {literal(str(output))} (FORMAT PARQUET)")
    else:
        connection.execute(f"ATTACH {literal(str(output))} AS __cognis_export")
        try:
            if table is None:
                copy_database(connection, "__cognis_export")
            else:
                connection.execute(
                    f"CREATE TABLE __cognis_export.data AS SELECT * FROM {quote(table)}"
                )
        finally:
            connection.execute("DETACH __cognis_export")


def copy_database(connection: Any, target: str) -> None:
    """Copy the tables created in the connection's own database, never sources or temp tables."""
    database = connection.execute("SELECT current_database()").fetchone()[0]
    tables = connection.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE database_name = ? AND NOT temporary",
        [database],
    ).fetchone()[0]
    if not tables:
        raise SQLError(
            "sql_invalid_arguments",
            "save_as found nothing to save: sql is not one SELECT and no table was created. "
            "Create tables with CREATE TABLE, or save the result of one SELECT.",
            argument="save_as",
        )
    _copy_catalog(connection, database, target)


# DuckDB matches identifiers ignoring the case of ASCII letters only ("Ä" is not "ä").
_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _copy_catalog(connection: Any, source: str, target: str) -> None:
    """Write every schema object and row of ``source`` into the empty attached ``target``.

    COPY FROM DATABASE inserts all tables in one unordered plan (DuckDB 1.4), so a
    referencing table can be filled before the table it references and fail its
    foreign key. Rows are copied here table by table, referenced tables first.
    """
    connection.execute("BEGIN")
    try:
        connection.execute(f"COPY FROM DATABASE {quote(source)} TO {quote(target)} (SCHEMA)")
        # A foreign key names its table as written, not as the catalog spells it.
        tables = {
            (schema.translate(_FOLD), table.translate(_FOLD)): (schema, table)
            for schema, table in connection.execute(
                "SELECT schema_name, table_name FROM duckdb_tables() "
                "WHERE database_name = ? AND NOT temporary AND NOT internal",
                [source],
            ).fetchall()
        }
        order: TopologicalSorter[tuple[str, str]] = TopologicalSorter()
        for key in tables:
            order.add(key)
        # Both tables of a foreign key live in one schema.
        for schema, table, referenced in connection.execute(
            "SELECT schema_name, table_name, referenced_table FROM duckdb_constraints() "
            "WHERE database_name = ? AND constraint_type = 'FOREIGN KEY'",
            [source],
        ).fetchall():
            key = (schema.translate(_FOLD), table.translate(_FOLD))
            parent = (key[0], referenced.translate(_FOLD))
            # A table referencing itself is copied in one insert, which DuckDB checks
            # only against rows already stored: export_source then keeps the file.
            if parent != key:
                order.add(key, parent)
        for key in order.static_order():
            schema, table = tables[key]
            names = f"{quote(schema)}.{quote(table)}"
            columns = ", ".join(
                quote(column) for column in _physical_columns(connection, source, schema, table)
            )
            connection.execute(
                f"INSERT INTO {quote(target)}.{names} ({columns}) "
                f"SELECT {columns} FROM {quote(source)}.{names}"
            )
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def _physical_columns(connection: Any, catalog: str, schema: str, table: str) -> list[str]:
    # duckdb_columns() reports a generated column's expression as its default;
    # DESCRIBE reports only stored defaults. Generated columns cannot be inserted.
    expressions = dict(
        connection.execute(
            "SELECT column_name, column_default FROM duckdb_columns() "
            "WHERE database_name = ? AND schema_name = ? AND table_name = ?",
            [catalog, schema, table],
        ).fetchall()
    )
    return [
        name
        for name, _, _, _, default, _ in connection.execute(
            f"DESCRIBE {quote(catalog)}.{quote(schema)}.{quote(table)}"
        ).fetchall()
        if default is not None or expressions[name] is None
    ]
