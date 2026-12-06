"""Executor working copies for controller-admitted SQL calls."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import duckdb
import httpx
import psutil

from cognis.data_sql import (
    NATIVE_FORMATS,
    SQL_ERRORS,
    SQLError,
    SQLUserError,
    UserErrors,
    export_source,
    export_table,
    literal,
    quote,
    run_statements,
    saves_result,
    stage_sources,
)
from cognis.models.tool import ToolResult
from cognis.tools.executor.paths import resolve_path
from cognis.tools.registry import ToolExecutionContext
from cognis.transfers.models import DownloadDescriptor

logger = logging.getLogger(__name__)

_IDLE_SECONDS = 30 * 60
_SESSIONS: dict[tuple[str, str], _WorkingCopy] = {}
_FORMATS = NATIVE_FORMATS | {"csv", "json", "parquet"}
_RESOURCE_ERRNOS = {errno.ENOSPC, errno.EDQUOT}


def _source_error(reason: str, alias: str | None = None) -> SQLError:
    """A staging failure with a fixed reason; never file contents or engine text."""
    fields = {"argument": "sources"} | ({"source": alias} if alias is not None else {})
    return SQLError("sql_invalid_source", reason, **fields)


def _unreadable(exc: OSError) -> str:
    if isinstance(exc, FileNotFoundError):
        return "File not found."
    if isinstance(exc, PermissionError):
        return "Permission denied reading the file."
    if isinstance(exc, IsADirectoryError):
        return "The path is a directory, not a file."
    return f"The file could not be opened ({errno.errorcode.get(exc.errno or 0, 'OSError')})."


class _WorkingCopy:
    """One executor connection, replay log and private source files."""

    def __init__(self) -> None:
        self.directory = TemporaryDirectory(prefix="cognis-data-sql-")
        self.path = Path(self.directory.name)
        self.connection: Any = None
        self.user_errors: UserErrors | None = None
        self.sources: dict[str, dict[str, Any]] = {}
        self.staged: dict[str, dict[str, Any]] = {}
        self.artifacts: dict[str, str] = {}
        self.artifact_metadata: dict[str, tuple[str, str]] = {}
        # Each write batch with the caller it ran as, replayed as that caller on rebase.
        self.log: list[tuple[Any, dict[str, Any], str | None]] = []
        self.dirty: set[str] = set()
        self.busy = False
        self.expiry: asyncio.TimerHandle | None = None
        self.committed_tables: set[str] = set()
        self.rebased: _WorkingCopy | None = None
        self.pending_commit: str | None = None

    def close(self) -> None:
        if self.expiry is not None:
            self.expiry.cancel()
        if self.connection is not None:
            self.connection.close()
        if self.rebased is not None:
            self.rebased.close()
        self.directory.cleanup()


def _activate(copy: _WorkingCopy, *, external: bool) -> None:
    copy.connection = duckdb.connect(
        str(copy.path / "working.duckdb") if external else ":memory:",
        config={
            "allow_unsigned_extensions": "false",
            "autoinstall_known_extensions": str(external).lower(),
            "autoload_known_extensions": str(external).lower(),
            "memory_limit": f"{psutil.virtual_memory().total // 4} B",
            "threads": str(max(1, (os.cpu_count() or 1) // 2)),
            "temp_directory": str(copy.path / "spill"),
            "max_temp_directory_size": "10GB",
        },
    )
    copy.user_errors = UserErrors(copy.connection)
    if any(source["format"] == "sqlite" for source in copy.staged.values()):
        if external:
            copy.connection.execute("INSTALL sqlite")
        copy.connection.execute("LOAD sqlite")
    try:
        copy.sources = stage_sources(copy.connection, copy.staged, copy.path, mutable=True)
    except duckdb.OutOfMemoryException:
        raise
    except duckdb.Error as exc:
        # DuckDB's load errors quote rows (CSV sniffing), so only the class is reported.
        raise _source_error(
            f"DuckDB could not read a source as its file type ({type(exc).__name__})."
        ) from exc
    except OSError as exc:
        if exc.errno in _RESOURCE_ERRNOS:
            raise
        raise _source_error(_unreadable(exc)) from exc
    if not external:
        copy.connection.execute("SET allowed_directories = ?", [[str(copy.path)]])
        copy.connection.execute("SET enable_external_access=false")
    copy.connection.execute("SET lock_configuration=true")


def _format(path: Path, mime: str = "") -> str:
    with path.open("rb") as stream:
        prefix = stream.read(16)
    if prefix.startswith(b"SQLite format 3\0"):
        return "sqlite"
    if prefix[8:12] == b"DUCK":
        return "duckdb"
    if prefix.startswith(b"PAR1"):
        return "parquet"
    return "json" if mime == "application/json" else path.suffix.lower().lstrip(".")


async def _stage(
    copy: _WorkingCopy,
    refs: dict[str, str],
    downloads: dict[str, Any],
    context: ToolExecutionContext,
) -> None:
    for alias, ref in refs.items():
        if alias in downloads:
            descriptor = DownloadDescriptor.model_validate(downloads[alias])
            path = copy.path / (uuid4().hex + Path(descriptor.filename).suffix)
            try:
                await context.binary_transfers.download_file(descriptor, path)
            except httpx.HTTPStatusError as exc:
                # The exception text holds the signed download URL.
                raise _source_error(
                    f"The artifact download failed (HTTP {exc.response.status_code}).", alias
                ) from exc
            except httpx.HTTPError as exc:
                raise _source_error(
                    f"The artifact download failed ({type(exc).__name__}).", alias
                ) from exc
            copy.artifacts[alias] = ref
            copy.artifact_metadata[alias] = (descriptor.filename, descriptor.mime_type)
            kind = await asyncio.to_thread(_format, path, descriptor.mime_type)
        else:
            if ref.startswith("art_"):
                raise ValueError("sql_invalid_source")
            path = resolve_path(ref, context=context)
            try:
                kind = await asyncio.to_thread(_format, path)
            except OSError as exc:
                if exc.errno in _RESOURCE_ERRNOS:
                    raise
                raise _source_error(_unreadable(exc), alias) from exc
            if kind not in _FORMATS:
                raise _source_error(
                    "Unsupported file type; use CSV, JSON, Parquet, SQLite or DuckDB.", alias
                )
        copy.staged[alias] = {"path": str(path), "format": kind, "writable": alias in downloads}


def _run(
    copy: _WorkingCopy, args: dict[str, Any], actor: str | None
) -> tuple[dict[str, Any], dict[str, Path]]:
    save = args.get("save_as")
    value: dict[str, Any] = {"rows": [], "truncated": False}
    session = copy.connection.execute("SELECT current_database()").fetchone()[0] == "working"
    result_table = None
    if save and saves_result(copy.connection, save, args.get("sql")):
        result_table = "__cognis_result_" + uuid4().hex
    elif save and session and "table" not in save and "sql" in args:
        # Session writes stay apart from a publication that can fail or be retried.
        raise SQLError(
            "sql_invalid_arguments",
            "In a session, run the statements first, then call save_as without sql to "
            "publish every table the session created.",
            argument="save_as",
        )
    if "sql" in args:
        assert copy.user_errors is not None
        sql, params = args["sql"], args.get("params", {})
        value, dirty, writes = run_statements(
            copy.connection,
            sql,
            params,
            copy.sources,
            user_errors=copy.user_errors,
            actor=actor,
            result_table=result_table,
            persistent_working=session,
            commit_pending=bool(copy.pending_commit),
        )
        copy.dirty.update(dirty)
        if writes:
            copy.log.append((sql, params, actor))
    exported = {}
    if save:
        path = copy.path / f"dataset-{uuid4().hex}.{save['format']}"
        # Neither a SELECT result nor a named table: every table the call or session created.
        export_table(copy.connection, result_table or save.get("table"), save["format"], path)
        if result_table:
            copy.connection.execute(f"DROP TABLE temp.main.{quote(result_table)}")
        exported["$save_as"] = path
    if args.get("commit"):
        for alias in copy.artifacts:
            if alias.lower() in copy.dirty:
                source = copy.sources[alias.lower()]
                path = copy.path / f"revision-{uuid4().hex}.{source['format']}"
                export_source(copy.connection, alias, source, path)
                exported[alias] = path
    return value, exported


def _snapshot(copy: _WorkingCopy) -> str:
    destination = copy.path / "checkpoint.duckdb"
    partial = copy.path / f"checkpoint-{uuid4().hex}.duckdb"
    copy.connection.execute(f"ATTACH {literal(str(partial))} AS __cognis_checkpoint")
    try:
        for catalog, table in copy.connection.execute(
            "SELECT database_name, table_name FROM duckdb_tables() WHERE NOT internal "
            "AND schema_name = 'main' AND (temporary OR database_name = current_database())"
        ).fetchall():
            copy.connection.execute(
                f"CREATE TABLE __cognis_checkpoint.{quote(table)} "
                f"AS SELECT * FROM {quote(catalog)}.main.{quote(table)}"
            )
        copy.connection.execute("CHECKPOINT __cognis_checkpoint")
    finally:
        copy.connection.execute("DETACH __cognis_checkpoint")
    os.replace(partial, destination)
    return str(destination)


def _working_tables(copy: _WorkingCopy) -> set[str]:
    return {
        name
        for (name,) in copy.connection.execute(
            "SELECT table_name FROM duckdb_tables() WHERE NOT internal AND schema_name = 'main' "
            "AND database_name = current_database()"
        ).fetchall()
    }


async def _run_thread(function: Any, *args: Any, **kwargs: Any) -> Any:
    thread = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(thread)
    except asyncio.CancelledError:
        await thread
        raise


def _expire(key: tuple[str, str]) -> None:
    copy = _SESSIONS.pop(key, None)
    if copy is not None:
        copy.close()


async def handle_data_sql(arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
    """Run or settle one authenticated controller dispatch."""
    scope = context.execution_scope_id
    request = context.runtime_metadata.get("data_sql")
    if not scope or not isinstance(request, dict):
        return ToolResult(output="Missing controller SQL scope.", is_error=True)
    # The caller the controller authenticated; the call's arguments cannot set it.
    actor = request.get("actor") if isinstance(request.get("actor"), str) else None
    session = arguments.get("session")
    key = (scope, session) if session else None
    copy = _SESSIONS.get(key) if key else None
    transient = copy is None
    staging = False
    try:
        if session and copy is None:
            raise ValueError("session_lost")
        if copy is not None and copy.busy:
            raise ValueError("session_busy")
        if copy is None:
            copy = _WorkingCopy()
        assert copy is not None
        copy.busy = True
        if copy.expiry is not None:
            copy.expiry.cancel()
        try:
            if arguments.get("close"):
                assert key is not None
                _expire(key)
                key = None
                return ToolResult(output='{"closed": true}')
            if key:
                bases = request.get("bases", {})
                if bases.keys() != copy.artifacts.keys():
                    raise ValueError("session_source_changed")
                if copy.pending_commit and (
                    request.get("resolved") == copy.pending_commit
                    or request.get("rejected") == copy.pending_commit
                ):
                    candidate, copy.rebased = copy.rebased, None
                    if request.get("resolved") == copy.pending_commit:
                        if candidate is not None:
                            copy.close()
                            copy = _SESSIONS[key] = candidate
                            copy.busy = True
                        copy.artifacts.update(bases)
                        copy.dirty.clear()
                        copy.log.clear()
                        copy.committed_tables = await _run_thread(_working_tables, copy)
                    elif candidate is not None:
                        candidate.close()
                    copy.pending_commit = None
                if bases != copy.artifacts:
                    raise ValueError("session_source_changed")
                if (
                    arguments.get("commit")
                    and copy.pending_commit
                    and not (
                        request.get("rebase") and request["publication"] == copy.pending_commit
                    )
                ):
                    raise ValueError("session_commit_pending")
            if transient:
                refs = arguments.get("open", arguments.get("sources", {}))
                staging = True
                await _stage(copy, refs, request.get("downloads", {}), context)
                await _run_thread(_activate, copy, external="open" in arguments)
                staging = False
            active = copy
            if refs := request.get("rebase"):
                active = _WorkingCopy()
                copy.rebased = active
                for alias, staged in copy.staged.items():
                    if alias not in copy.artifacts:
                        active.staged[alias] = staged
                staging = True
                await _stage(active, refs, request["downloads"], context)
                await _run_thread(_activate, active, external=True)
                staging = False
                if copy.committed_tables - await _run_thread(_working_tables, active):
                    raise ValueError("sql_rebase_working_schema")
                for sql, params, batch_actor in copy.log:
                    await _run_thread(_run, active, {"sql": sql, "params": params}, batch_actor)
                if "save_as" not in arguments or "table" in arguments["save_as"]:
                    arguments = {k: v for k, v in arguments.items() if k not in {"sql", "params"}}
            value, paths = await _run_thread(_run, active, arguments, actor)
            if "open" in arguments:
                key = (scope, request["session_ref"])
                _SESSIONS[key] = copy
                transient = False
            if key:
                value["session"] = key[1]
                if arguments.get("checkpoint"):
                    value["db_path"] = await _run_thread(_snapshot, active)
                if arguments.get("commit"):
                    copy.pending_commit = request["publication"]
            attachments = []
            for alias, path in paths.items():
                filename, mime_type = active.artifact_metadata.get(
                    alias,
                    (
                        f"dataset{path.suffix}",
                        "application/vnd.apache.parquet"
                        if path.suffix == ".parquet"
                        else "application/x-duckdb",
                    ),
                )
                receipt = await context.binary_transfers.upload_file(
                    path, filename=filename, mime_type=mime_type
                )
                attachments.append({"alias": alias, "transfer_receipt": receipt.model_dump()})
                path.unlink()
            return ToolResult(
                output=json.dumps(value),
                attachments=attachments,
                # sql_guards: this executor binds current_actor() and checks cognis_guard.
                metadata={"sql_bases": active.artifacts, "sql_guards": 1},
            )
        finally:
            if transient:
                copy.close()
            elif key:
                copy.busy = False
                copy.expiry = asyncio.get_running_loop().call_later(_IDLE_SECONDS, _expire, key)
    except SQLUserError as exc:
        details = {"code": str(exc), "message": exc.message}
        return ToolResult(output=json.dumps(details), is_error=True, metadata=details)
    except SQLError as exc:
        return ToolResult(
            output=json.dumps(exc.details), is_error=True, metadata={"code": str(exc)}
        )
    except (duckdb.Error, OSError, ValueError) as exc:
        message = str(exc)
        if (
            (isinstance(exc, OSError) and exc.errno in _RESOURCE_ERRNOS)
            or isinstance(exc, duckdb.OutOfMemoryException)
            or (isinstance(exc, duckdb.Error) and "max_temp_directory_size" in message)
        ):
            code = "sql_resource_limit"
        elif message in SQL_ERRORS or message in {
            "session_lost",
            "session_busy",
            "sql_invalid_arguments",
        }:
            code = message
        elif staging:
            # Source failures are reported above; this is an executor fault. Its text can
            # hold private paths or rows, so only the class leaves the executor.
            logger.error("data_sql staging failed: error_class=%s", type(exc).__name__)
            details = {
                "code": "sql_staging_failed",
                "message": f"The executor could not prepare the sources ({type(exc).__name__}).",
                "error_class": type(exc).__name__,
            }
            return ToolResult(
                output=json.dumps(details), is_error=True, metadata={"code": details["code"]}
            )
        elif isinstance(exc, duckdb.Error):
            code = "sql_invalid_statement"
        else:
            raise
        return ToolResult(
            output=json.dumps({"code": code, "message": SQL_ERRORS.get(code, code)}),
            is_error=True,
            metadata={"code": code},
        )
