"""Version-pinned engine qualification before implementing data readers."""

from pathlib import Path

import duckdb
import pytest


@pytest.fixture
def locked(tmp_path: Path):
    connection = duckdb.connect(
        config={
            "threads": "1",
            "memory_limit": "128MB",
            "temp_directory": str(tmp_path / "spill"),
            "max_temp_directory_size": "16MB",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        }
    )
    connection.execute("CREATE TABLE authorized AS SELECT 7 AS value")
    connection.execute("SET enable_external_access=false")
    connection.execute("SET lock_configuration=true")
    try:
        yield connection
    finally:
        connection.close()


def test_locked_catalog_remains_queryable(locked) -> None:
    assert duckdb.__version__ == "1.4.3"
    assert locked.execute("SELECT value * $factor FROM authorized", {"factor": 3}).fetchall() == [
        (21,)
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "COPY authorized TO '/tmp/cognis-sql-lockdown.csv'",
        "COPY authorized FROM '/etc/passwd'",
        "ATTACH '/tmp/cognis-sql-lockdown.db' AS other",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access=true",
        "PRAGMA enable_external_access=true",
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_parquet('https://example.com/history.parquet')",
    ],
)
def test_lockdown_denies_external_and_configuration(locked, sql: str) -> None:
    with pytest.raises(duckdb.Error):
        locked.execute(sql)


def test_parser_identifies_nonselect_and_multiple_statements(locked) -> None:
    assert len(locked.extract_statements("SELECT 1; SELECT 2")) == 2
    assert (
        str(locked.extract_statements("COPY authorized TO 'x'")[0].type) != "StatementType.SELECT"
    )


def test_stored_views_and_macros_cannot_escape(tmp_path: Path) -> None:
    path = tmp_path / "hostile.duckdb"
    with duckdb.connect(str(path)) as source:
        source.execute(
            "CREATE VIEW escaped AS SELECT * FROM read_csv('/etc/passwd', all_varchar=true)"
        )
        source.execute(
            "CREATE MACRO escaped_macro() AS TABLE SELECT * FROM read_csv('/etc/passwd', all_varchar=true)"
        )
        source.execute("CREATE TABLE safe AS SELECT 3 AS value")
    with duckdb.connect(
        config={
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        }
    ) as connection:
        connection.execute(f"ATTACH '{path}' AS source (READ_ONLY)")
        connection.execute("SET enable_external_access=false")
        connection.execute("SET lock_configuration=true")
        assert connection.execute("SELECT * FROM source.safe").fetchall() == [(3,)]
        for sql in ("SELECT * FROM source.escaped", "SELECT * FROM source.escaped_macro()"):
            with pytest.raises(duckdb.Error):
                connection.execute(sql)


def test_fresh_catalog_has_no_previous_job_data() -> None:
    with duckdb.connect() as first:
        first.execute("CREATE TABLE private AS SELECT 123 AS secret")
    with duckdb.connect() as second, pytest.raises(duckdb.Error):
        second.execute("SELECT * FROM private")


def test_preloaded_sqlite_remains_queryable_after_lockdown(
    tmp_path: Path, duckdb_sqlite_extension: Path
) -> None:
    import sqlite3

    path = tmp_path / "history.sqlite"
    with sqlite3.connect(path) as source:
        source.execute("CREATE TABLE purchases(amount INTEGER)")
        source.execute("INSERT INTO purchases VALUES(250)")
    with duckdb.connect(
        config={
            "extension_directory": str(duckdb_sqlite_extension),
            "threads": "1",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        }
    ) as connection:
        connection.execute("LOAD sqlite")
        connection.execute(f"ATTACH '{path}' AS history (TYPE SQLITE, READ_ONLY)")
        connection.execute("SET enable_external_access=false")
        connection.execute("SET lock_configuration=true")
        assert connection.execute("SELECT amount FROM history.purchases").fetchall() == [(250,)]
        with pytest.raises(duckdb.Error):
            connection.execute("SELECT * FROM sqlite_scan('/etc/passwd', 'data')")
