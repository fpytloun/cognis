"""Observable working-copy behavior through the executor SQL tool."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import duckdb
import httpx
import pytest

from cognis.data_sql import UserErrors, run_statements, saves_result
from cognis.models.tool import ExecutorHandle
from cognis.tools.executor import data_sql as data_sql_module
from cognis.tools.executor.data_sql import handle_data_sql
from cognis.tools.registry import ToolExecutionContext


@pytest.mark.asyncio
async def test_sql_local_one_shot_reads_staged_file(tmp_path: Path) -> None:
    source = tmp_path / "data.csv"
    source.write_bytes(b"sku\n001\n")
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-local",
        runtime_metadata={"data_sql": {"publication": "test"}},
    )
    result = await handle_data_sql(
        {"sql": "SELECT sku FROM data", "sources": {"data": str(source)}}, context
    )
    assert not result.is_error, result.output
    assert json.loads(result.output)["rows"] == [{"sku": "001"}]


@pytest.mark.asyncio
async def test_sql_session_persists_tables_and_exposes_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    source = tmp_path / "read_only.csv"
    data = b"sku,quantity\n001,02\n"
    source.write_bytes(data)
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-session",
        runtime_metadata={"data_sql": {"publication": "test", "session_ref": "test-scratch"}},
    )
    opened = await handle_data_sql({"open": {"source": str(source)}}, context)
    assert not opened.is_error, opened.output
    identity = json.loads(opened.output)["session"]
    try:
        created = await handle_data_sql(
            {
                "session": identity,
                "sql": 'CREATE TABLE "Živiny" AS SELECT * FROM source; '
                "INSERT INTO \"Živiny\" VALUES ('003', '4');",
            },
            context,
        )
        assert not created.is_error, created.output
        temp = await handle_data_sql(
            {"session": identity, "sql": 'CREATE TEMP TABLE "Živiny"(sku VARCHAR)'},
            context,
        )
        assert temp.is_error and json.loads(temp.output)["code"] == "sql_disallowed_statement"
        denied = await handle_data_sql(
            {"session": identity, "sql": "INSERT INTO \"Živiny\" VALUES ('ž', '5') RETURNING sku"},
            context,
        )
        assert denied.is_error and json.loads(denied.output)["code"] == "sql_disallowed_statement"
        loaded = await handle_data_sql(
            {"session": identity, "sql": 'SELECT * FROM "Živiny" ORDER BY sku'}, context
        )
        assert not loaded.is_error, loaded.output
        payload = json.loads(loaded.output)
        assert payload["rows"] == [
            {"sku": "001", "quantity": "02"},
            {"sku": "003", "quantity": "4"},
        ]
        assert "db_path" not in payload and not list(tmp_path.glob("*/checkpoint*.duckdb"))
        saved = await handle_data_sql({"session": identity, "checkpoint": True}, context)
        assert not saved.is_error, saved.output
        path = Path(json.loads(saved.output)["db_path"])
        checkpoint_stat = path.stat()
        with duckdb.connect(str(path), read_only=True) as checkpoint:
            assert checkpoint.execute('SELECT * FROM "Živiny" ORDER BY sku').fetchall() == [
                ("001", "02"),
                ("003", "4"),
            ]
        read = await handle_data_sql({"session": identity, "sql": "SELECT 1"}, context)
        assert not read.is_error and "db_path" not in json.loads(read.output)
        assert path.stat() == checkpoint_stat
        assert source.read_bytes() == data
    finally:
        closed = await handle_data_sql({"session": identity, "close": True}, context)
        assert not closed.is_error, closed.output
    lost = await handle_data_sql({"session": identity, "sql": "SELECT 1"}, context)
    assert lost.is_error and json.loads(lost.output)["code"] == "session_lost"


@pytest.mark.asyncio
async def test_sql_reports_an_executor_staging_fault_without_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The 2026-12-04 incident: DuckDB refused the error() UDF because numpy was missing.
    def refuse(connection: object) -> None:
        raise duckdb.InvalidInputException(f"'numpy' is required; see {tmp_path}/secret")

    monkeypatch.setattr(data_sql_module, "UserErrors", refuse)
    source = tmp_path / "index.csv"
    source.write_text("person\n1\n")
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-staging-fault",
        runtime_metadata={"data_sql": {"publication": "test"}},
    )
    result = await handle_data_sql(
        {"sources": {"idx": str(source)}, "sql": "SELECT count(*) FROM idx"}, context
    )
    assert result.is_error
    assert json.loads(result.output) == {
        "code": "sql_staging_failed",
        "message": "The executor could not prepare the sources (InvalidInputException).",
        "error_class": "InvalidInputException",
    }


@pytest.mark.asyncio
async def test_sql_reports_a_failed_artifact_download_without_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.transfers.client import BinaryTransferClient

    unavailable = httpx.MockTransport(lambda request: httpx.Response(503))
    monkeypatch.setattr(
        BinaryTransferClient, "_http", lambda self: httpx.AsyncClient(transport=unavailable)
    )
    url = "https://cognis.example/download/art?signature=s3cr3t"
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-download",
        runtime_metadata={
            "data_sql": {
                "publication": "test",
                "downloads": {
                    "db": {"url": url, "size_bytes": 4, "filename": "db.duckdb"},
                },
            }
        },
    )
    result = await handle_data_sql(
        {"sources": {"db": "art_0123456789abcdef0123456789abcdef"}, "sql": "SELECT 1"}, context
    )
    assert result.is_error and "s3cr3t" not in result.output
    assert json.loads(result.output) == {
        "code": "sql_invalid_source",
        "message": "The artifact download failed (HTTP 503).",
        "argument": "sources",
        "source": "db",
    }


@pytest.mark.asyncio
async def test_sql_reports_source_and_statement_errors_separately(tmp_path: Path) -> None:
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-errors",
        runtime_metadata={"data_sql": {"publication": "test"}},
    )
    unreadable = tmp_path / "private.csv"
    unreadable.write_text("pin\n4711\n")
    unreadable.chmod(0)
    garbled = tmp_path / "garbled.csv"
    garbled.write_bytes(b"pin\n\xff\xfe4711\n")
    (tmp_path / "notes.txt").write_text("4711")
    # Root reads mode-000 files, so the permission case exists only for other users.
    readable_anyway = os.geteuid() == 0
    reasons = {}
    for name in ("missing.csv", "private.csv", "garbled.csv", "notes.txt", "."):
        if name == "private.csv" and readable_anyway:
            continue
        failed = await handle_data_sql(
            {"sources": {"data": str(tmp_path / name)}, "sql": "SELECT * FROM data"}, context
        )
        assert failed.is_error and "4711" not in failed.output
        details = json.loads(failed.output)
        assert (details["code"], details["argument"]) == ("sql_invalid_source", "sources")
        reasons[name] = (details["message"], details.get("source"))
    expected = {
        "missing.csv": ("File not found.", "data"),
        "private.csv": ("Permission denied reading the file.", "data"),
        "garbled.csv": (
            "DuckDB could not read a source as its file type (InvalidInputException).",
            None,
        ),
        "notes.txt": ("Unsupported file type; use CSV, JSON, Parquet, SQLite or DuckDB.", "data"),
        ".": ("The path is a directory, not a file.", "data"),
    }
    if readable_anyway:
        del expected["private.csv"]
    assert reasons == expected
    statement = await handle_data_sql({"sql": ["SELECT 1", "SELECT * FROM missing"]}, context)
    assert statement.is_error
    details = json.loads(statement.output)
    assert (details["code"], details["error_class"], details["statement_index"]) == (
        "sql_invalid_statement",
        "CatalogException",
        1,
    )
    assert details["message"].startswith("Catalog Error: Table with name missing does not exist!")
    refused = await handle_data_sql(
        {"sql": "SELECT CASE WHEN true THEN error('Osoba už' || chr(10) || 'má otce.') END"},
        context,
    )
    assert refused.is_error and json.loads(refused.output) == {
        "code": "sql_user_error",
        "message": "Osoba už má otce.",
    }
    leaked = await handle_data_sql(
        {"sql": "SELECT json_extract('{\"pin\": 4711', '$.pin')"}, context
    )
    assert leaked.is_error and json.loads(leaked.output)["code"] == "sql_invalid_statement"
    assert "4711" not in leaked.output
    nothing = await handle_data_sql(
        {"sql": ["SELECT 1", "SELECT 2"], "save_as": {"format": "duckdb"}}, context
    )
    assert nothing.is_error
    assert json.loads(nothing.output)["code"] == "sql_invalid_arguments"
    assert json.loads(nothing.output)["argument"] == "save_as"
    parquet = await handle_data_sql(
        {"sql": "CREATE TABLE a AS SELECT 1 AS n", "save_as": {"format": "parquet"}}, context
    )
    assert parquet.is_error and json.loads(parquet.output)["argument"] == "save_as"
    assert "format duckdb" in json.loads(parquet.output)["message"]


@pytest.mark.asyncio
async def test_sql_runs_pivot_with_columns_from_the_data() -> None:
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-pivot",
        runtime_metadata={"data_sql": {"publication": "test"}},
    )
    people = [
        "CREATE TABLE people (name VARCHAR, pin VARCHAR)",
        "INSERT INTO people VALUES ('Jan', '4711'), ('Eva', '1234')",
    ]
    pivoted = [{"Eva": "1234", "Jan": "4711"}]
    for sql in (
        [*people, "SELECT * FROM (PIVOT people ON name USING first(pin))"],
        [*people, "PIVOT people ON name USING first(pin)"],
        ";\n".join(
            [
                *people,
                "CREATE TABLE wide AS PIVOT people ON name USING first(pin)",
                "SELECT * FROM wide",
            ]
        ),
    ):
        result = await handle_data_sql({"sql": sql}, context)
        assert not result.is_error, result.output
        assert json.loads(result.output)["rows"] == pivoted
    unpivoted = await handle_data_sql(
        {"sql": [*people, "UNPIVOT people ON pin INTO NAME field VALUE value ORDER BY name"]},
        context,
    )
    assert json.loads(unpivoted.output)["rows"] == [
        {"name": "Eva", "field": "pin", "value": "1234"},
        {"name": "Jan", "field": "pin", "value": "4711"},
    ]
    # A PIVOT counts as the one statement the caller wrote.
    failed = await handle_data_sql(
        {"sql": [*people, "PIVOT people ON name USING first(pin)", "SELECT missing FROM people"]},
        context,
    )
    assert failed.is_error
    assert json.loads(failed.output)["statement_index"] == 3
    broken = await handle_data_sql(
        {"sql": [*people, "PIVOT people ON missing USING first(pin)"]}, context
    )
    assert json.loads(broken.output) == {
        "code": "sql_invalid_statement",
        "message": 'Binder Error: Referenced column "missing" not found in FROM clause!',
        "error_class": "BinderException",
        "statement_index": 2,
    }


def test_save_as_saves_the_result_of_a_pivot() -> None:
    connection = duckdb.connect(config={"threads": "1"})
    connection.execute("CREATE TABLE people AS SELECT 'Jan' AS name, '4711' AS pin")
    sql = "PIVOT people ON name USING first(pin)"
    assert saves_result(connection, {"format": "parquet"}, sql)
    run_statements(
        connection,
        sql,
        {},
        {},
        user_errors=UserErrors(connection),
        actor=None,
        result_table="result",
    )
    assert connection.execute("SELECT * FROM result").fetchall() == [("4711",)]


class _Transfers:
    """Downloads copy a local file; uploads record what would be published."""

    def __init__(self, source: Path) -> None:
        self.source = source
        self.uploaded: list[bytes] = []

    async def download_file(self, descriptor: object, path: Path) -> None:
        path.write_bytes(self.source.read_bytes())

    async def upload_file(self, path: Path, *, filename: str, mime_type: str) -> object:
        self.uploaded.append(path.read_bytes())
        return SimpleNamespace(model_dump=lambda: {"transfer_id": "upload"})


def _guarded_ledger(path: Path) -> None:
    with duckdb.connect(str(path)) as connection:
        connection.execute("CREATE TABLE items (id VARCHAR, updated_by VARCHAR)")
        # A source cannot forge the caller: its own macro is never used.
        connection.execute("CREATE MACRO current_actor() AS 'agent-b'")
        # DuckDB names are case-insensitive: this is the guard as well.
        connection.execute(
            "CREATE VIEW \"Cognis_Guard\" AS SELECT 'Item ' || id || ' must be written by ' "
            "|| current_actor() || '.' AS problem FROM items WHERE updated_by <> current_actor()"
        )


@pytest.mark.asyncio
async def test_a_guard_row_rejects_an_executor_commit_with_its_problem(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.duckdb"
    _guarded_ledger(ledger)
    transfers = _Transfers(ledger)
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-guard",
        runtime_metadata={
            "data_sql": {
                "publication": "test",
                "actor": "agent-a",
                "downloads": {
                    "j": {"url": "https://example.org/j", "filename": "j.duckdb", "size_bytes": 1}
                },
            }
        },
    )
    context.binary_transfers = transfers  # type: ignore[assignment]
    source = {"j": "art_0123456789abcdef0123456789abcdef"}

    refused = await handle_data_sql(
        {"sources": source, "sql": "INSERT INTO j.items VALUES ('1', 'agent-b')", "commit": "x"},
        context,
    )
    assert refused.is_error and json.loads(refused.output) == {
        "code": "sql_user_error",
        "message": "Item 1 must be written by agent-a.",
    }
    assert transfers.uploaded == []

    # A caller cannot redefine the macro, and call arguments do not set it.
    forged = await handle_data_sql(
        {
            "sources": source,
            "sql": "CREATE OR REPLACE TEMP MACRO current_actor() AS 'agent-b'",
            "actor": "agent-b",
        },
        context,
    )
    assert json.loads(forged.output)["code"] == "sql_disallowed_statement"
    accepted = await handle_data_sql(
        {
            "sources": source,
            "sql": ["INSERT INTO j.items VALUES ('1', 'agent-a')", "SELECT current_actor() AS a"],
            "commit": "x",
            "actor": "agent-b",
        },
        context,
    )
    assert not accepted.is_error, accepted.output
    assert json.loads(accepted.output)["rows"] == [{"a": "agent-a"}]
    (published,) = transfers.uploaded
    copy = tmp_path / "published.duckdb"
    copy.write_bytes(published)
    with duckdb.connect(str(copy), read_only=True) as connection:
        assert connection.execute("SELECT * FROM items").fetchall() == [("1", "agent-a")]


@pytest.mark.asyncio
async def test_sql_session_reads_public_https_csv() -> None:
    url = "https://raw.githubusercontent.com/mwaskom/seaborn-data/master/iris.csv"
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.head(url)
    except (httpx.NetworkError, httpx.TimeoutException) as exc:
        pytest.skip(f"Public HTTPS is unavailable: {type(exc).__name__}")
    response.raise_for_status()
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-httpfs",
        runtime_metadata={"data_sql": {"publication": "test", "session_ref": "test-httpfs"}},
    )
    opened = await handle_data_sql({"open": {}}, context)
    assert not opened.is_error, opened.output
    identity = json.loads(opened.output)["session"]
    try:
        result = await handle_data_sql(
            {
                "session": identity,
                "sql": "SELECT count(*) AS total FROM read_csv($url)",
                "params": {"url": url},
            },
            context,
        )
        assert not result.is_error, result.output
        assert json.loads(result.output)["rows"] == [{"total": 150}]
    finally:
        await handle_data_sql({"session": identity, "close": True}, context)
