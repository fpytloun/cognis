"""Observable working-copy behavior through the executor SQL tool."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import duckdb
import httpx
import pytest

from cognis.models.tool import ExecutorHandle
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
async def test_sql_reports_source_and_statement_errors_separately(tmp_path: Path) -> None:
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-errors",
        runtime_metadata={"data_sql": {"publication": "test"}},
    )
    missing = await handle_data_sql(
        {"sources": {"data": str(tmp_path / "missing.csv")}, "sql": "SELECT * FROM data"},
        context,
    )
    assert missing.is_error and json.loads(missing.output)["code"] == "sql_invalid_source"
    statement = await handle_data_sql({"sql": "SELECT * FROM missing"}, context)
    assert statement.is_error and json.loads(statement.output)["code"] == "sql_invalid_statement"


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
