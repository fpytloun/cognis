"""Portable DuckDB execution over caller-authorized, staged tabular data."""

from __future__ import annotations

import json
import re
import shutil
from datetime import date, time
from decimal import Decimal
from pathlib import Path
from typing import Any

SOURCE_REWRITE_UNSUPPORTED = "source_rewrite_unsupported"
INTERNAL_DATA_SQL_TOOL = "__cognis_data_sql"
NATIVE_FORMATS = frozenset({"duckdb", "sqlite"})
SQL_ERRORS = {
    "sql_resource_limit": "The SQL operation exceeded available memory or temporary disk space.",
    "sql_disallowed_statement": "Only SELECT, INSERT, UPDATE, DELETE and supported table DDL are allowed.",
    "sql_invalid_statement": "DuckDB could not parse or execute the statement.",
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
}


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
_CREATE = re.compile(rf"CREATE\s+(?:(TEMP|TEMPORARY)\s+)?TABLE\s+({_IDENT})(?=\s|\(|$)", re.I)
_ALTER = re.compile(rf"ALTER\s+TABLE\s+({_TARGET})\s+ADD\s+COLUMN\s+({_IDENT})\s+", re.I)
_DROP = re.compile(rf"DROP\s+TABLE\s+({_IDENT})\s*;?\s*$", re.I)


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


def run_statements(
    connection: Any,
    sql: str | list[str],
    params: dict[str, Any],
    sources: dict[str, dict[str, Any]],
    *,
    read_only: bool = False,
    result_table: str | None = None,
    persistent_working: bool = False,
    commit_pending: bool = False,
) -> tuple[dict[str, Any], set[str], bool]:
    """Validate the batch, execute one transaction, and return preview and dirty aliases."""
    import duckdb

    dirty: set[str] = set()
    result: dict[str, Any] = {"rows": [], "truncated": False}
    writes = False
    try:
        statements = [
            statement
            for text in ([sql] if isinstance(sql, str) else sql)
            for statement in connection.extract_statements(text)
        ]
        if not statements:
            raise ValueError("sql_invalid_statement")
        if commit_pending and any(statement.type.name != "SELECT" for statement in statements):
            raise ValueError("session_commit_pending")
        if (read_only or result_table is not None) and (
            len(statements) != 1 or statements[0].type.name != "SELECT"
        ):
            raise ValueError("sql_disallowed_statement")
        prepared: list[tuple[Any, dict[str, Any], str, str | None]] = []
        for statement in statements:
            tokens = duckdb.tokenize(statement.query)
            text = statement.query.encode()[tokens[0][0] :].decode().strip()
            kind = statement.type.name
            target = None
            executable: Any = statement
            if kind == "SELECT" and re.match(r"(?:SELECT|WITH)\b", text, re.I):
                if result_table is not None:
                    executable = f"CREATE TEMP TABLE {quote(result_table)} AS {text}"
            elif kind in _DML and (match := _DML[kind].match(text)):
                encoded = text.encode()
                if any(
                    re.match(rb"RETURNING\b", encoded[position:], re.I)
                    for position, _ in duckdb.tokenize(text)
                ):
                    raise ValueError("sql_disallowed_statement")
                target = _mutation_target(_identifiers(match[1]), sources)
            elif kind == "CREATE" and (match := _CREATE.match(text)):
                name = _identifiers(match[2])[0]
                if (
                    name in sources
                    or name.startswith("__cognis_")
                    or (persistent_working and match[1])
                ):
                    raise ValueError("sql_disallowed_statement")
            elif kind == "ALTER" and (match := _ALTER.match(text)):
                target = _mutation_target(_identifiers(match[1]), sources)
            elif kind == "DROP" and (match := _DROP.match(text)):
                name = _identifiers(match[1])[0]
                if name in sources or name.startswith("__cognis_"):
                    raise ValueError("sql_disallowed_statement")
            else:
                raise ValueError("sql_disallowed_statement")
            if target in sources:
                source = sources[target]
                if not source["writable"]:
                    raise ValueError("sql_read_only_source")
                if source.get("unsafe"):
                    raise ValueError(SOURCE_REWRITE_UNSUPPORTED)
            writes |= kind != "SELECT"
            prepared.append((executable, _bound(statement, params), kind, target))
        native = {
            target
            for _, _, _, target in prepared
            if target in sources and sources[target]["format"] in NATIVE_FORMATS
        }
        if len(native) > 1:
            raise ValueError("sql_multiple_native_targets")
        connection.execute("BEGIN TRANSACTION READ ONLY" if commit_pending else "BEGIN")
        try:
            for executable, bound, kind, target in prepared:
                cursor = connection.execute(executable, bound)
                if kind == "SELECT":
                    if result_table is not None:
                        cursor = connection.execute(f"SELECT * FROM {quote(result_table)}")
                    result = _preview(cursor)
                elif (
                    target is not None
                    and target in sources
                    and (kind == "ALTER" or cursor.fetchone() != (0,))
                ):
                    dirty.add(target)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    except duckdb.OutOfMemoryException:
        raise
    except duckdb.Error as exc:
        raise ValueError("sql_invalid_statement") from exc
    return result, dirty, writes


def export_source(connection: Any, name: str, source: dict[str, Any], output: Path) -> None:
    """Export a changed working source in its original format."""
    format = source["format"]
    if format in NATIVE_FORMATS:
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


def export_table(connection: Any, table: str, format: str, output: Path) -> None:
    """Save a working table as a new Parquet or DuckDB dataset."""
    if format == "parquet":
        connection.execute(f"COPY {quote(table)} TO {literal(str(output))} (FORMAT PARQUET)")
    else:
        connection.execute(f"ATTACH {literal(str(output))} AS __cognis_export")
        try:
            connection.execute(f"CREATE TABLE __cognis_export.data AS SELECT * FROM {quote(table)}")
        finally:
            connection.execute("DETACH __cognis_export")
