"""Worker-side evaluation of stored definitions against authorized staged files."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from duckdb import OutOfMemoryException

from cognis.core.evaluation_runtime import LIVE_EXPORT_BOUND_PARAMETERS
from cognis.core.workflow_rendering import AnalyticsRenderer, WorkflowRenderError
from cognis.data_sql import (
    SQL_ERRORS,
    UserErrors,
    copy_database,
    export_source,
    export_table,
    run_statements,
    saves_result,
    select_cursor,
    stage_sources,
)
from cognis.models.deliverable import _normalize_block, _validate_canonical_chart
from cognis.models.rich_actions import action_datetime
from cognis.models.rich_custom import CUSTOM_DATA_MAX_BYTES
from cognis.models.rich_data import LAST_DAYS_PRESET, VIEWER_EMAIL_PARAM, block_definitions
from cognis.models.rich_live import LIVE_BLOCKS, check_photo_crops, crop_region

MAX_ROWS = 20_000


class _InvalidSelection(ValueError):
    pass


def _parameter_dependencies(block: dict[str, Any], connection: Any) -> set[str]:
    result: set[str] = set()
    for _key, definition in block_definitions(block):
        if "query" in definition:
            result.update(_query_parameters(definition["query"], connection))
        elif "bind" in definition:
            result.update(_bind_parameters(definition["bind"]))
    return result


def _query_parameters(sql: str, connection: Any) -> list[str]:
    return sorted(
        {
            name
            for statement in connection.extract_statements(sql)
            for name in statement.named_parameters
        }
    )


def _bind_parameters(bind: str) -> set[str]:
    from jinja2 import Environment, nodes

    result: set[str] = set()
    for node in Environment().parse(bind).find_all((nodes.Getattr, nodes.Getitem)):
        assert isinstance(node, (nodes.Getattr, nodes.Getitem))
        if isinstance(node.node, nodes.Name) and node.node.name == "params":
            if isinstance(node, nodes.Getattr):
                result.add(node.attr)
            elif (
                isinstance(node, nodes.Getitem)
                and isinstance(node.arg, nodes.Const)
                and isinstance(node.arg.value, str)
            ):
                result.add(node.arg.value)
    return result


def _quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _connection_config(directory: str) -> dict[str, str | bool | int | float | list[str]]:
    return {
        "threads": "1",
        # A buffer budget, not a process cap. DuckDB 1.4.3 charges whole 256 KiB
        # blocks and keeps each hash-join build input's blocks pinned until the
        # statement ends: about 8 MiB per input (in measured plans, one per
        # UNION ALL branch of an IN/NOT IN subquery), however few rows it has. A
        # guard view of 56 integrity checks over a 4 MB file reserved ~385 MiB
        # (~120 MiB resident). 512 MB fits that; spilling joins and sorts then
        # peaked at ~1.7 GiB of address space, under the worker's 2 GiB ceiling.
        "memory_limit": "512MB",
        "max_temp_directory_size": "64MB",
        "temp_directory": str(Path(directory) / "spill"),
        "autoinstall_known_extensions": "false",
        "autoload_known_extensions": "false",
        **(
            {"extension_directory": os.environ["COGNIS_DUCKDB_EXTENSION_DIRECTORY"]}
            if "COGNIS_DUCKDB_EXTENSION_DIRECTORY" in os.environ
            else {}
        ),
    }


def _sql_connection(sources: dict[str, Any], directory: str) -> Any:
    import duckdb

    connection = duckdb.connect(config=_connection_config(directory))
    try:
        _load_sources(connection, sources)
        connection.execute("SET enable_external_access=false")
        connection.execute("SET lock_configuration=true")
        return connection
    except BaseException:
        connection.close()
        raise


def _load_sources(connection: Any, sources: dict[str, Any]) -> None:
    """Build the evaluation catalog: a table per file source, a schema per database."""
    if any(source["format"] == "sqlite" for source in sources.values()):
        connection.execute("LOAD sqlite")
    for name, source in sources.items():
        target, path = _quote(name), _literal(source["path"])
        format = source["format"]
        readers = {
            "csv": "read_csv_auto",
            "json": "read_json_auto",
            "ndjson": "read_ndjson_auto",
            "parquet": "read_parquet",
        }
        if format in readers:
            connection.execute(f"CREATE TABLE {target} AS SELECT * FROM {readers[format]}({path})")
        elif format in {"duckdb", "sqlite"}:
            catalog = _quote("attached_" + name)
            options = "READ_ONLY, TYPE SQLITE" if format == "sqlite" else "READ_ONLY"
            connection.execute(f"ATTACH {path} AS {catalog} ({options})")
            # Views/macros are untrusted definitions, never materialized during setup.
            tables = connection.execute(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_catalog = ? AND table_type = 'BASE TABLE'",
                ["attached_" + name],
            ).fetchall()
            connection.execute(f"CREATE SCHEMA {target}")
            for schema, table in tables:
                connection.execute(
                    f"CREATE TABLE {target}.{_quote(table)} AS SELECT * FROM "
                    f"{catalog}.{_quote(schema)}.{_quote(table)}"
                )
            connection.execute(f"DETACH {catalog}")
        else:
            raise ValueError("unsupported source format")


SOURCE_SAMPLE_ROWS = 20


def describe_source(job: dict[str, Any]) -> dict[str, Any]:
    """Tables, columns, row counts and a few rows of one staged tabular source."""
    name = job["name"]
    connection = _sql_connection({name: job["source"]}, job["directory"])
    try:
        columns = connection.execute(
            "SELECT table_schema, table_name, column_name, data_type "
            "FROM information_schema.columns WHERE table_catalog = current_database() "
            "ORDER BY table_schema, table_name, ordinal_position"
        ).fetchall()
        tables: dict[str, dict[str, Any]] = {}
        for schema, table, column, kind in columns:
            target = _quote(table) if schema == "main" else f"{_quote(schema)}.{_quote(table)}"
            tables.setdefault(target, {"table": target, "columns": []})["columns"].append(
                {"name": column, "type": kind}
            )
        for target, table in tables.items():
            table["rows"] = connection.execute(f"SELECT count(*) FROM {target}").fetchone()[0]
            table["sample"] = execute_query(
                connection, f"SELECT * FROM {target} LIMIT {SOURCE_SAMPLE_ROWS}", {}
            )
        return {"tables": list(tables.values())}
    finally:
        connection.close()


def find_strings(job: dict[str, Any]) -> dict[str, Any]:
    """Which needles occur in any value of any table of the staged sources."""
    connection = _sql_connection(job["sources"], job["directory"])
    try:
        tables = connection.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_catalog = current_database()"
        ).fetchall()
        found: set[str] = set()
        for schema, table in tables:
            target = _quote(table) if schema == "main" else f"{_quote(schema)}.{_quote(table)}"
            for needle in job["needles"]:
                # A row cast to text renders every column, nested values included.
                if (
                    needle not in found
                    and connection.execute(
                        f"SELECT 1 FROM {target} AS row_value "
                        "WHERE contains(CAST(row_value AS VARCHAR), ?) LIMIT 1",
                        [needle],
                    ).fetchone()
                ):
                    found.add(needle)
        return {"found": sorted(found)}
    finally:
        connection.close()


LIVE_CATALOG = "catalog.duckdb"


def _reads_params(bind: str) -> bool:
    """Whether a binding mentions `params` at all, also through an alias or a filter."""
    from jinja2 import Environment, nodes

    return any(node.name == "params" for node in Environment().parse(bind).find_all(nodes.Name))


def export_catalog(job: dict[str, Any]) -> dict[str, Any]:
    """Write the evaluation catalog to a file a live export queries in the browser.

    Also returns what the browser needs besides the payload: each block's query
    parameters and parameter dependencies, the blocks of each page, the session
    time zone and the artifact references the data contains. Bindings run only
    here, so a definition whose bindings read parameters cannot be exported live.
    """
    import duckdb

    from cognis.rendering.rich_pages import rich_page_roots

    payload = job["payload"]
    for definition in payload.get("params", {}).values():
        for key in ("options", "default"):
            value = definition.get(key)
            if isinstance(value, dict) and _reads_params(value["bind"]):
                raise ValueError(LIVE_EXPORT_BOUND_PARAMETERS)
    directory = Path(job["directory"])
    connection = duckdb.connect(
        str(directory / LIVE_CATALOG), config=_connection_config(job["directory"])
    )
    try:
        _load_sources(connection, job["sources"])
        blocks: dict[str, Any] = {}

        def visit(items: list[Any], path: str, page: list[str]) -> None:
            for index, block in enumerate(items):
                if not isinstance(block, dict):
                    continue
                address = f"{path}[{index}]"
                # Like evaluation: custom blocks show their fallback offline, and neither
                # they nor live blocks have evaluated children.
                if block.get("type") == "custom":
                    continue
                if any(block_definitions(block)):
                    if address not in blocks:
                        queries: dict[str, list[str]] = {}
                        binds: list[str] = []
                        for key, definition in block_definitions(block):
                            if "query" in definition:
                                queries[key] = _query_parameters(definition["query"], connection)
                            elif _reads_params(definition["bind"]):
                                raise ValueError(LIVE_EXPORT_BOUND_PARAMETERS)
                            else:
                                binds.append(key)
                        blocks[address] = {
                            "queries": queries,
                            "binds": binds,
                            "depends": sorted(_parameter_dependencies(block, connection)),
                        }
                    page.append(address)
                if block.get("type") in LIVE_BLOCKS:
                    continue
                for key in ("blocks", "children", "items"):
                    if isinstance(block.get(key), list):
                        visit(block[key], f"{address}.{key}", page)

        pages: dict[str, list[str]] = {}
        for page in payload.get("pages") or [{"id": ""}]:
            paths: list[str] = []
            for items, root in rich_page_roots(payload, page["id"] or None):
                visit(items, root, paths)
            pages[page["id"]] = paths
        refs: set[str] = set()
        for schema, table in connection.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_catalog = current_database()"
        ).fetchall():
            target = _quote(table) if schema == "main" else f"{_quote(schema)}.{_quote(table)}"
            refs.update(
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT unnest(regexp_extract_all(CAST(row_value AS VARCHAR), "
                    f"'art_[0-9a-f]{{32}}')) FROM {target} AS row_value"
                ).fetchall()
            )
        [(timezone,)] = connection.execute("SELECT current_setting('TimeZone')").fetchall()
        connection.execute("CHECKPOINT")
    finally:
        connection.close()
    return {
        "catalog": LIVE_CATALOG,
        "timezone": timezone,
        "viewer_param": VIEWER_EMAIL_PARAM,
        "blocks": blocks,
        "pages": pages if payload.get("pages") else None,
        "refs": sorted(refs),
    }


def execute_query(connection: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Gate with DuckDB's parser, bind parameters, and bound serialized results."""
    cursor = select_cursor(connection, sql, params)
    columns = [item[0] for item in cursor.description]
    if len(columns) != len(set(columns)):
        raise ValueError("duplicate result column")
    rows = cursor.fetchmany(MAX_ROWS + 1)
    if len(rows) > MAX_ROWS:
        raise ValueError("query row limit exceeded")
    return [
        {name: _json_value(value) for name, value in zip(columns, row, strict=True)} for row in rows
    ]


def _json_value(value: Any) -> Any:
    from datetime import date
    from decimal import Decimal

    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


def data_sql(job: dict[str, Any]) -> dict[str, Any]:
    """Execute SQL in the existing isolated worker over staged files only."""
    import duckdb

    directory = Path(job["directory"])
    connection = duckdb.connect(config=_connection_config(str(directory)))
    sources = job["sources"]
    save = job.get("save_as")
    outputs = {name: directory / f"output-{index}" for index, name in enumerate(sources)}
    published = directory / "dataset"
    try:
        user_errors = UserErrors(connection)
        query = save is not None and saves_result(connection, save, job["sql"])
        if any(source["format"] == "sqlite" for source in sources.values()):
            connection.execute("LOAD sqlite")
        try:
            state = stage_sources(
                connection, sources, directory, mutable=not job.get("read_only", False)
            )
        except OutOfMemoryException:
            raise
        except (duckdb.Error, OSError) as exc:
            raise ValueError("sql_invalid_source") from exc
        if save and save["format"] == "duckdb":
            connection.execute(f"ATTACH {_literal(str(published))} AS __cognis_export")
        # A changed DuckDB source is written into a newly attached output and its WAL.
        paths = [str(path) + suffix for path in outputs.values() for suffix in ("", ".wal")]
        if save and save["format"] == "parquet":
            paths.append(str(published))
        if paths:
            connection.execute("SET allowed_paths=[" + ", ".join(map(_literal, paths)) + "]")
        connection.execute("SET enable_external_access=false")
        connection.execute("SET lock_configuration=true")
        result, dirty, _ = run_statements(
            connection,
            job["sql"],
            job.get("params", {}),
            state,
            user_errors=user_errors,
            actor=job["actor"],
            read_only=job.get("read_only", False),
            result_table="__cognis_result" if query else None,
        )
        written = {}
        if job.get("commit"):
            for name, path in outputs.items():
                if name.lower() in dirty:
                    export_source(connection, name, state[name.lower()], path)
                    written[name] = path.name
        if save:
            if save["format"] == "duckdb":
                if query:
                    connection.execute(
                        "CREATE TABLE __cognis_export.data AS SELECT * FROM __cognis_result"
                    )
                else:
                    copy_database(connection, "__cognis_export")
                connection.execute("DETACH __cognis_export")
            else:
                export_table(connection, "__cognis_result", "parquet", published)
        return {**result, "written": written, "dataset": published.name if save else None}
    except OutOfMemoryException:
        raise
    except duckdb.Error as exc:
        raise ValueError("sql_invalid_statement") from exc
    except ValueError as exc:
        if str(exc) in SQL_ERRORS:
            raise
        raise ValueError("sql_invalid_statement") from exc
    finally:
        connection.close()


def _enum_options(
    definition: dict[str, Any],
    data: dict[str, Any],
    params: dict[str, Any],
    renderer: AnalyticsRenderer,
) -> list[Any]:
    # Options that cannot be produced are a source failure (stale/last-good),
    # not invalid caller parameters, so these raise RuntimeError.
    choices = definition["options"]
    if isinstance(choices, dict):
        try:
            choices = renderer.render_native(choices["bind"], {"data": data, "params": params})
        except (TypeError, ValueError, KeyError) as exc:
            raise RuntimeError("enum options unavailable") from exc
    if (
        not isinstance(choices, list)
        or len(choices) > 2000
        or any(
            type(item) not in (str, int, float) or (isinstance(item, str) and len(item) > 2048)
            for item in choices
        )
    ):
        raise RuntimeError("invalid enum options")
    return choices


def resolve_date_preset(value: str, now: datetime) -> tuple[datetime, datetime]:
    """Resolve a preset to a half-open local-midnight range around aware `now`."""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    week = today - timedelta(days=today.weekday())
    month = today.replace(day=1)
    year = today.replace(month=1, day=1)
    match = LAST_DAYS_PRESET.fullmatch(value)
    if match:
        return tomorrow - timedelta(days=int(match[1])), tomorrow
    ranges = {
        "today": (today, tomorrow),
        "this_week": (week, tomorrow),
        "last_week": (week - timedelta(days=7), week),
        "this_month": (month, tomorrow),
        "last_month": ((month - timedelta(days=1)).replace(day=1), month),
        "this_year": (year, tomorrow),
        "last_year": (year.replace(year=year.year - 1), year),
    }
    if value not in ranges:
        raise ValueError("invalid date range preset")
    return ranges[value]


def bound_default(
    definition: dict[str, Any],
    data: dict[str, Any],
    params: dict[str, Any],
    renderer: AnalyticsRenderer,
) -> Any:
    """Evaluate a bound number/text default, or None when it cannot prefill."""
    default = definition.get("default")
    if not isinstance(default, dict):
        return default
    try:
        value = renderer.render_native(default["bind"], {"data": data, "params": params})
    except (WorkflowRenderError, TypeError, ValueError, KeyError):
        # A broken binding only loses the prefill; the field opens empty.
        return None
    if definition["type"] == "number":
        valid = type(value) in (int, float) and definition["min"] <= value <= definition["max"]
        if valid and (definition.get("integer") or definition.get("display") == "stars"):
            valid = float(value).is_integer()
            if valid:
                value = int(value)
    else:
        valid = isinstance(value, str) and len(value) <= definition["max_length"]
    return value if valid else None


def _parameters(
    definitions: dict[str, Any],
    supplied: dict[str, Any],
    data: dict[str, Any],
    renderer: AnalyticsRenderer,
    now: str,
    timezone: str,
    params_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, list[Any]], list[str]]:
    if supplied.keys() - definitions.keys():
        raise ValueError("unknown parameter")
    result: dict[str, Any] = {}
    options: dict[str, list[Any]] = {}
    invalid: list[str] = []
    for name, definition in definitions.items():
        kind = definition["type"]
        value = (
            supplied[name]
            if name in supplied
            else bound_default(
                definition,
                data,
                result if params_context is None else params_context,
                renderer,
            )
        )
        if kind == "enum":
            choices = _enum_options(
                definition, data, result if params_context is None else params_context, renderer
            )
            options[name] = choices
            if value is None:
                value = [] if definition.get("multiple") else (choices[0] if choices else None)
            selected = value if definition.get("multiple") else [value]
            if (
                not isinstance(selected, list)
                or len(selected) > 2000
                or any(type(item) not in (str, int, float) for item in selected)
            ):
                raise ValueError("invalid enum selection")
            if any(item not in choices for item in selected):
                invalid.append(name)
        elif kind == "date_range":
            zone = ZoneInfo(timezone)
            if isinstance(value, str):
                start, end = resolve_date_preset(
                    value, datetime.fromisoformat(now).astimezone(zone)
                )
            elif isinstance(value, list) and len(value) == 2:
                start, end = (datetime.fromisoformat(item) for item in value)
                start = (
                    start.replace(tzinfo=zone) if start.tzinfo is None else start.astimezone(zone)
                )
                end = end.replace(tzinfo=zone) if end.tzinfo is None else end.astimezone(zone)
            else:
                raise ValueError("invalid date range")
            if end <= start or (end.date() - start.date()).days > definition["max_span_days"]:
                raise ValueError("date range exceeds bounds")
            value = [start.isoformat(), end.isoformat()]
        elif kind == "number":
            if value is None and definition.get("required", True) is False:
                pass
            elif (
                type(value) not in (int, float)
                or not definition["min"] <= value <= definition["max"]
            ):
                raise ValueError("number outside bounds")
            elif definition.get("integer") or definition.get("display") == "stars":
                if not float(value).is_integer():
                    raise ValueError("whole number required")
                value = int(value)
            elif params_context is not None and (
                definition.get("required", True)
                and type(definition.get("default")) in (int, float)
                and all(float(definition[key]).is_integer() for key in ("min", "max", "default"))
                and definition["max"] - definition["min"] <= 9
                and float(value).is_integer()
            ):
                value = int(value)
        elif kind == "boolean":
            value = False if value is None else value
            if type(value) is not bool:
                raise ValueError("boolean required")
        elif kind == "text":
            value = "" if value is None else value
            if not isinstance(value, str) or len(value) > definition["max_length"]:
                raise ValueError("text exceeds bounds")
            if definition.get("required") is True and not value.strip():
                raise ValueError("required text is empty")
        elif kind == "datetime":
            value = action_datetime(value)
        elif kind == "image_crop":
            if value is not None or definition.get("required", True):
                value = crop_region(value)
        elif kind == "file":
            optional = definition.get("required", True) is False
            if value is None and optional:
                value = []
            if (
                not isinstance(value, list)
                or not (0 if optional else 1) <= len(value) <= definition["max_files"]
                or any(
                    not isinstance(item, str) or re.fullmatch(r"art_[0-9a-f]{32}", item) is None
                    for item in value
                )
                or len(set(value)) != len(value)
            ):
                raise ValueError("staged file references required")
        result[name] = value
    return result, options, invalid


def _mapped(rows: list[dict[str, Any]], kind: str, key: str) -> Any:
    if kind == "metric" and key == "sparkline":
        if any(not {"x", "y"} <= row.keys() for row in rows):
            raise ValueError("metric sparkline query requires x and y columns")
        # A NULL reading (no data that day) is a missing point, not a broken sparkline.
        return [{"x": row["x"], "y": row["y"]} for row in rows if row["y"] is not None]
    if kind == "metric":
        if not rows:
            return None
        if len(rows) != 1 or key not in rows[0]:
            raise ValueError("metric query requires one row with value or delta")
        return rows[0][key]
    if kind == "chart":
        series: dict[str, Any] = {}
        for row in rows:
            name = str(row.get("series", ""))
            series.setdefault(name, {"label": name, "points": []})["points"].append(
                {"x": row["x"], "y": row["y"]}
            )
        return list(series.values())
    return rows


def result_limit(job: dict[str, Any]) -> int:
    """Bytes one job may return: one page's worth for each page it evaluates."""
    from cognis.core.evaluation_runtime import MAX_RESULT_BYTES

    pages = job.get("payload", {}).get("pages")
    if job.get("operation") != "evaluate" or job.get("page") is not None or not pages:
        return MAX_RESULT_BYTES
    return MAX_RESULT_BYTES * len(pages)


def evaluate_job(job: dict[str, Any]) -> dict[str, Any]:
    """Evaluate one immutable vector; a fresh SQL catalog is discarded afterwards."""
    if job.get("operation") == "describe_source":
        return describe_source(job)
    if job.get("operation") == "data_sql":
        return data_sql(job)
    if job.get("operation") == "find_strings":
        return find_strings(job)
    if job.get("operation") == "export_catalog":
        return export_catalog(job)
    renderer = AnalyticsRenderer(now=job["now"])
    data = {}
    for name, source in job["sources"].items():
        path = Path(source["path"])
        if source["format"] == "json" and path.stat().st_size <= 5_000_000:
            data[name] = json.loads(path.read_bytes())
        elif source["format"] == "ndjson" and path.stat().st_size <= 5_000_000:
            data[name] = [
                json.loads(line) for line in path.read_text().splitlines() if line.strip()
            ]
    payload = job["payload"]
    connection = None
    try:
        # Tabular sources are made available to both engines, under the same caps.
        if any(source["format"] != "json" for source in job["sources"].values()) or _has_query(
            payload
        ):
            connection = _sql_connection(job["sources"], job["directory"])
            for name, source in job["sources"].items():
                if source["format"] in {"csv", "parquet", "ndjson"}:
                    count = connection.execute(f"SELECT count(*) FROM {_quote(name)}").fetchone()[0]
                    if count <= MAX_ROWS:
                        data[name] = execute_query(connection, f"SELECT * FROM {_quote(name)}", {})
        try:
            params, options, invalid = _parameters(
                payload.get("params", {}),
                job.get("params", {}),
                data,
                renderer,
                job["now"],
                payload.get("timezone", "UTC"),
            )
            if job.get("operation") == "parameters":
                defaults, _, _ = _parameters(
                    payload.get("params", {}),
                    {},
                    data,
                    renderer,
                    job["now"],
                    payload.get("timezone", "UTC"),
                )
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError("invalid_parameters") from exc
        # A run needs only its own action; other actions' bound options must not
        # make it fail or count toward its result limit.
        actions = {
            name: action
            for name, action in payload.get("actions", {}).items()
            if job.get("action") is None or name == job["action"]
        }
        # Many actions often bind the same list (people, products): each distinct
        # list is returned once and inputs refer to it by index. New field names,
        # so a viewer that expects choice lists in `action_options` never gets an index.
        action_choice_sets: list[list[Any]] = []
        set_indexes: dict[str, int] = {}

        def option_set(choices: list[Any]) -> int:
            key = json.dumps(choices, separators=(",", ":"))
            if key not in set_indexes:
                set_indexes[key] = len(action_choice_sets)
                action_choice_sets.append(choices)
            return set_indexes[key]

        action_choices = {
            name: {
                key: option_set(_enum_options(definition, data, params, renderer))
                for key, definition in action.get("inputs", {}).items()
                if definition["type"] == "enum"
            }
            for name, action in actions.items()
        }
        action_defaults = {
            name: {
                key: value
                for key, definition in action.get("inputs", {}).items()
                if isinstance(definition.get("default"), dict)
                and (value := bound_default(definition, data, params, renderer)) is not None
            }
            for name, action in actions.items()
        }
        if job.get("action") is not None:
            try:
                inputs, _, invalid_inputs = _parameters(
                    payload["actions"][job["action"]].get("inputs", {}),
                    job.get("inputs", {}),
                    data,
                    renderer,
                    job["now"],
                    payload.get("timezone", "UTC"),
                    params,
                )
                if invalid or invalid_inputs:
                    raise ValueError("invalid action selection")
            except (TypeError, ValueError, KeyError) as exc:
                raise ValueError("invalid_parameters") from exc
            return {
                "params": params,
                "inputs": inputs,
                "action_choices": action_choices,
                "action_choice_sets": action_choice_sets,
                "action_defaults": action_defaults,
                "options": options,
                "invalid_params": [],
            }
        if job.get("operation") == "parameters":
            return {
                "params": params,
                "default_params": defaults,
                "options": options,
                "action_choices": action_choices,
                "action_choice_sets": action_choice_sets,
                "action_defaults": action_defaults,
                "invalid_params": invalid,
            }
        blocks = {}

        def visit(items: list[dict[str, Any]], path: str) -> None:
            for index, block in enumerate(items):
                address = f"{path}[{index}]"
                fields = {}
                try:
                    if invalid and set(invalid) & _parameter_dependencies(block, connection):
                        raise _InvalidSelection
                    if block.get("type") == "custom":
                        if block.get("data"):
                            blocks[address] = _custom_data(
                                block, data, params, renderer, connection
                            )
                        continue
                    if block.get("type") in LIVE_BLOCKS:
                        blocks[address] = _live_data(
                            block, data, params, renderer, connection, job.get("viewer_email", "")
                        )
                        continue
                    for key, definition in block_definitions(block):
                        if "bind" in definition:
                            fields[key] = renderer.render_native(
                                definition["bind"],
                                {"data": data, "params": params},
                            )
                            if block["type"] == "metric" and key == "sparkline":
                                bound = fields[key]
                                if isinstance(bound, list) and all(
                                    isinstance(row, dict) for row in bound
                                ):
                                    # Bound rows may carry other columns, like query rows.
                                    fields[key] = _mapped(bound, "metric", "sparkline")
                        else:
                            rows = execute_query(connection, definition["query"], params)
                            fields[key] = _mapped(rows, block["type"], key)
                            if block["type"] == "metric" and key == "value" and len(rows) == 1:
                                # The value row may carry its companions, like key_value items.
                                for companion in ("delta", "tone"):
                                    if companion in rows[0] and companion not in block:
                                        fields[companion] = rows[0][companion]
                                # Optional and new: a column of another type is ignored, as it
                                # was before delta_detail existed, instead of failing the value.
                                detail = rows[0].get("delta_detail")
                                if (
                                    type(detail) in (int, float, str)
                                    and "delta_detail" not in block
                                ):
                                    fields["delta_detail"] = detail
                    if fields:
                        if block["type"] == "data_table" and isinstance(fields.get("rows"), list):
                            fields["rows"] = _project_rows(block, fields["rows"])
                        # A NULL delta (no previous period), tone or delta detail, bound or
                        # queried, and an empty sparkline resolve their field; only content
                        # fields make a block empty. A video block is never empty: without a
                        # video it keeps its title and caption and shows its own quiet note.
                        empty_keys = {
                            key
                            for key, value in fields.items()
                            if block["type"] != "video"
                            and (value is None or value == [] or value == "")
                            and not (
                                block["type"] == "metric"
                                and key in {"delta", "tone", "delta_detail", "sparkline"}
                            )
                        }
                        empty = bool(empty_keys)
                        if block["type"] == "metric" and any(
                            value is not None and type(value) not in (int, float, str)
                            for key, value in fields.items()
                            if key != "sparkline" and key not in empty_keys
                        ):
                            raise ValueError("metric fields must be scalar")
                        # An empty selection is a state, not a malformed block: the empty
                        # content fields stand in as their neutral value, every other field
                        # is still validated. Bound markdown has no other field.
                        if block["type"] != "markdown" or not empty:
                            neutral = "" if block["type"] == "metric" else []
                            concrete = {
                                **block,
                                **fields,
                                **dict.fromkeys(empty_keys, neutral),
                            }
                            if block.get("row_key") and "rows" in fields and not empty:
                                keys = [row[block["row_key"]] for row in fields["rows"]]
                                if len(set(keys)) != len(keys) or any(
                                    type(key) not in (str, int) for key in keys
                                ):
                                    raise ValueError("row keys must be unique strings or integers")
                            if block["type"] == "chart":
                                _validate_canonical_chart(concrete, address, allow_empty=True)
                            else:
                                normalized = _normalize_block(concrete, address, None)
                                if block["type"] == "video" and "video" in fields:
                                    # A blank bound video is no video (normalization gives None).
                                    fields["video"] = normalized["video"]
                        blocks[address] = {
                            "status": "empty" if empty else "fresh",
                            "fields": fields,
                            "error": None,
                        }
                except _InvalidSelection:
                    blocks[address] = {
                        "status": "empty",
                        "fields": {},
                        "error": "no_data_for_selection",
                    }
                except (MemoryError, OutOfMemoryException):
                    raise
                except Exception as exc:
                    diagnostic = (
                        exc.__cause__
                        if isinstance(exc, WorkflowRenderError) and exc.__cause__ is not None
                        else exc
                    )
                    blocks[address] = {
                        "status": "failed",
                        "fields": {},
                        "error": "binding_failed",
                        "diagnostic": f"{type(diagnostic).__name__}: {str(diagnostic).partition(chr(10))[0][:1000]}",
                    }
                for key in ("blocks", "children", "items"):
                    if isinstance(block.get(key), list):
                        visit(
                            [item if isinstance(item, dict) else {} for item in block[key]],
                            f"{address}.{key}",
                        )

        from cognis.rendering.rich_pages import rich_page_roots

        for page_blocks, root_path in rich_page_roots(payload, job.get("page")):
            visit(page_blocks, root_path)
        return {"params": params, "options": options, "invalid_params": invalid, "blocks": blocks}
    finally:
        if connection:
            connection.close()


def _js_string(value: Any) -> str:
    """Return JavaScript ``String(value)`` for a JSON value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ",".join("" if item is None else _js_string(item) for item in value)
    if isinstance(value, dict):
        return "[object Object]"
    # A JSON integer beyond 2**53 is a rounded double in JavaScript.
    if isinstance(value, int) and abs(value) <= 2**53:
        return str(value)
    try:
        value = float(value)
    except OverflowError:
        value = float("inf") if value > 0 else float("-inf")
    if value in (float("inf"), float("-inf")):
        return "Infinity" if value > 0 else "-Infinity"
    # Number::toString: the shortest round-trip digits, positional for exponents -7..20.
    sign = "-" if value < 0 else ""
    if value == 0:
        return "0"
    digits_tuple = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, digits_tuple.digits)).rstrip("0") or "0"
    point = len(digits_tuple.digits) + int(digits_tuple.exponent)
    if len(digits) <= point <= 21:
        return sign + digits + "0" * (point - len(digits))
    if 0 < point <= 21:
        return f"{sign}{digits[:point]}.{digits[point:]}"
    if -6 < point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    mantissa = digits[0] + (f".{digits[1:]}" if len(digits) > 1 else "")
    return f"{sign}{mantissa}e{'+' if point > 0 else '-'}{abs(point - 1)}"


def _project_rows(block: dict[str, Any], rows: list[Any]) -> list[Any]:
    """Keep the row fields a data_table declares or references.

    Bound JSON records and query rows often carry more fields than the table shows;
    those are neither cells to validate nor data to send to viewers.
    """
    columns = block.get("columns")
    if not isinstance(columns, list):
        return rows
    # Column keys as the viewers resolve them (`tableColumns`: key, id or label as
    # JavaScript text); the viewer drops a column whose key is empty.
    keep = {block.get("row_key")}
    for column in columns:
        if isinstance(column, dict):
            name = next(
                (column[name] for name in ("key", "id", "label") if column.get(name) is not None),
                "",
            )
        elif isinstance(column, str):
            name = column
        else:
            continue
        key = _js_string(name)
        if not key:
            continue
        keep.add(key)
        link = column.get("link") if isinstance(column, dict) else None
        if isinstance(link, dict):
            keep.add(link.get("value"))
    for row_action in block.get("row_actions") or []:
        if isinstance(row_action, dict):
            for column in (row_action.get("inputs") or {}).values():
                # An image_crop input also starts from the row's `<column>_crop`.
                keep.update((column, f"{column}_crop"))
            when = row_action.get("when")
            if isinstance(when, dict):
                keep.add(when.get("column"))
    return [
        {
            key: value
            for key, value in row.items()
            # A `values` array holds the row's positional cells.
            if key in keep or (key == "values" and isinstance(value, list))
        }
        if isinstance(row, dict)
        else row
        for row in rows
    ]


def _custom_data(
    block: dict[str, Any],
    data: dict[str, Any],
    params: dict[str, Any],
    renderer: AnalyticsRenderer,
    connection: Any,
) -> dict[str, Any]:
    """Evaluate a custom block's named results; empty results are the frame's to show."""
    values: dict[str, Any] = {}
    for name, definition in block["data"].items():
        if "bind" in definition:
            values[name] = renderer.render_native(
                definition["bind"], {"data": data, "params": params}
            )
        else:
            values[name] = execute_query(connection, definition["query"], params)
    if len(json.dumps(values, separators=(",", ":")).encode()) > CUSTOM_DATA_MAX_BYTES:
        raise ValueError(f"custom block data exceeds {CUSTOM_DATA_MAX_BYTES} bytes")
    return {"status": "fresh", "fields": {"data": values}, "error": None}


def _live_data(
    block: dict[str, Any],
    data: dict[str, Any],
    params: dict[str, Any],
    renderer: AnalyticsRenderer,
    connection: Any,
    viewer_email: str,
) -> dict[str, Any]:
    """Evaluate a live-only block's rows; an empty result is still fresh."""
    fields: dict[str, Any] = {}
    for key, definition in block_definitions(block):
        if "bind" in definition:
            fields[key] = renderer.render_native(
                definition["bind"], {"data": data, "params": params}
            )
        elif key == "home":
            # The reader's email reaches only this query; the result is the reader's own row.
            fields[key] = execute_query(
                connection, definition["query"], {**params, VIEWER_EMAIL_PARAM: viewer_email}
            )
        else:
            fields[key] = execute_query(connection, definition["query"], params)
    LIVE_BLOCKS[block["type"]].validate_rows(block["type"], fields)
    check_photo_crops(block["type"], fields)
    return {"status": "fresh", "fields": fields, "error": None}


def _has_query(value: Any) -> bool:
    if isinstance(value, dict):
        return "query" in value or any(_has_query(item) for item in value.values())
    return isinstance(value, list) and any(_has_query(item) for item in value)
