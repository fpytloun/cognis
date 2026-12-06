"""What a failing data_sql call tells its caller, and what it never repeats."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from cognis.core.artifact_revisions import ContentActor
from cognis.core.data_sql import controller_sql, executor_sql
from cognis.data_sql import SQLError, SQLUserError, UserErrors, run_statements, stage_sources

GUARDS = [
    "SELECT error('m')",
    "SELECT CASE WHEN n = 1 THEN error('m') END FROM t",
    "SELECT CASE WHEN n = 1 THEN error('m') ELSE n END FROM t",
    "SELECT n FROM t WHERE n = 1 AND error('m') IS NULL",
    "SELECT count(*) FROM t HAVING count(*) > 0 AND error('m') IS NULL",
    "SELECT error('m') FROM t HAVING count(*) > 0",
    "SELECT CASE WHEN EXISTS (SELECT 1 FROM t) THEN error('m') END",
    "SELECT max(CASE WHEN n = 1 THEN error('m') END) FROM t",
    "UPDATE t SET n = CASE WHEN n = 1 THEN error('m') ELSE n END",
    "DELETE FROM t WHERE n = 1 AND error('m') IS NULL",
    "INSERT INTO t SELECT CASE WHEN n = 1 THEN error('m') ELSE n END FROM t",
    "SELECT * FROM v_guard",
]


def _connection(*, trapped: bool) -> tuple[duckdb.DuckDBPyConnection, UserErrors | None]:
    connection = duckdb.connect(config={"threads": "1"})
    user_errors = UserErrors(connection) if trapped else None
    connection.execute("CREATE TABLE t AS SELECT range::INTEGER AS n FROM range(3)")
    connection.execute(
        "CREATE VIEW v_guard AS SELECT CASE WHEN count(*) > 2 THEN error('m') END AS ok FROM t"
    )
    return connection, user_errors


@pytest.mark.parametrize("sql", GUARDS)
def test_error_stops_the_batch_wherever_duckdb_raises_it(sql: str) -> None:
    plain, _ = _connection(trapped=False)
    with pytest.raises(duckdb.InvalidInputException, match="Invalid Input Error: m$"):
        plain.execute(sql).fetchall()
    connection, user_errors = _connection(trapped=True)
    assert user_errors is not None
    with pytest.raises(SQLUserError) as raised:
        run_statements(
            connection,
            ["INSERT INTO t VALUES (7)", sql],
            {},
            {},
            user_errors=user_errors,
            actor=None,
        )
    assert raised.value.message == "m"
    assert connection.execute("SELECT count(*) FROM t").fetchone() == (3,)


def test_error_on_a_branch_not_taken_lets_the_batch_commit() -> None:
    connection, user_errors = _connection(trapped=True)
    assert user_errors is not None
    run_statements(
        connection,
        ["INSERT INTO t VALUES (7)", "SELECT CASE WHEN n = 9 THEN error('m') ELSE n END FROM t"],
        {},
        {},
        user_errors=user_errors,
        actor=None,
    )
    assert connection.execute("SELECT count(*) FROM t").fetchone() == (4,)


def test_parallel_raises_and_later_failures_keep_their_own_text() -> None:
    connection = duckdb.connect(config={"threads": "8"})
    user_errors = UserErrors(connection)
    connection.execute("CREATE TABLE big AS SELECT range AS n FROM range(2000000)")
    with pytest.raises(SQLUserError) as first:
        run_statements(
            connection,
            "SELECT max(CASE WHEN n % 250000 = 7 THEN error('row ' || n) END) FROM big",
            {},
            {},
            user_errors=user_errors,
            actor=None,
        )
    assert first.value.message in {f"row {n * 250000 + 7}" for n in range(8)}
    # A reused connection (executor session) never attributes a later failure to it.
    with pytest.raises(ValueError) as later:
        run_statements(
            connection,
            "SELECT json_extract('{bad', '$.a')",
            {},
            {},
            user_errors=user_errors,
            actor=None,
        )
    assert not isinstance(later.value, SQLUserError)
    with pytest.raises(SQLUserError) as again:
        run_statements(
            connection, "SELECT error('second')", {}, {}, user_errors=user_errors, actor=None
        )
    assert again.value.message == "second"


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ("'Osoba ' || $name || ' už má vlastního otce.'", "Osoba Jan už má vlastního otce."),
        (
            "'První' || chr(10) || chr(9) || 'řádek' || chr(8238) || chr(8203) || ' konec'",
            "První řádek konec",
        ),
        ("repeat('ž', 600)", "ž" * 499 + "…"),
        ("'Krátký důvod.' || repeat(chr(8203), 3000000)", "Krátký důvod.…"),
        ("''", "A statement stopped the batch with error()."),
    ],
)
def test_reported_text_is_one_bounded_line(argument: str, expected: str) -> None:
    connection, user_errors = _connection(trapped=True)
    assert user_errors is not None
    with pytest.raises(SQLUserError) as raised:
        run_statements(
            connection,
            f"SELECT error({argument})",
            {"name": "Jan"} if "$name" in argument else {},
            {},
            user_errors=user_errors,
            actor=None,
        )
    assert raised.value.message == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT json_extract('{\"pin\": \"4711', '$.pin')",
        "SELECT strptime('heslo 4711', '%Y')",
        "SELECT system.main.error('Invalid Input Error: 4711')",
        "SELECT CAST('4711x' AS INTEGER)",
        "SELECT * FROM read_csv('/etc/passwd')",
    ],
)
def test_value_bearing_engine_failures_withhold_their_text(sql: str) -> None:
    connection, user_errors = _connection(trapped=True)
    assert user_errors is not None
    connection.execute("SET enable_external_access=false")
    with pytest.raises(SQLError) as raised:
        run_statements(connection, sql, {}, {}, user_errors=user_errors, actor=None)
    assert str(raised.value) == "sql_invalid_statement"
    assert raised.value.details["statement_index"] == 0
    assert raised.value.details["error_class"].endswith("Exception")
    assert "4711" not in json.dumps(raised.value.details)
    assert "passwd" not in json.dumps(raised.value.details)


def _failure(sql: str | list[str], params: dict[str, Any] | None = None) -> dict[str, Any]:
    connection, user_errors = _connection(trapped=True)
    assert user_errors is not None
    connection.execute("CREATE TABLE people (name VARCHAR PRIMARY KEY, pin VARCHAR)")
    connection.execute("INSERT INTO people VALUES ('Jan', '4711')")
    with pytest.raises(SQLError) as raised:
        run_statements(connection, sql, params or {}, {}, user_errors=user_errors, actor=None)
    assert str(raised.value) == "sql_invalid_statement"
    # The failed batch changed nothing.
    assert connection.execute("SELECT count(*) FROM t").fetchone() == (3,)
    return raised.value.details


def test_parse_error_reports_duckdb_text_and_the_statement() -> None:
    details = _failure(["INSERT INTO t VALUES (7)", "SELEC n FROM t"])
    assert details["error_class"] == "ParserException"
    assert details["statement_index"] == 1
    assert details["message"].startswith('Parser Error: syntax error at or near "SELEC"')
    assert "SELEC n FROM t" in details["message"]
    # Statements separated by semicolons count individually.
    details = _failure("INSERT INTO t VALUES (7); SELECT 1;\nSELEC n FROM t")
    assert details["statement_index"] == 2


def test_failing_statement_in_the_middle_of_a_batch_is_named() -> None:
    details = _failure(
        ["INSERT INTO t VALUES (7)", "UPDATE t SET missing = 1", "INSERT INTO t VALUES (8)"]
    )
    assert details["error_class"] == "BinderException"
    assert details["statement_index"] == 1
    assert "Referenced update column missing not found in table!" in details["message"]


@pytest.mark.parametrize(
    ("csv", "sql", "summary"),
    [
        (
            "Jan,Eva\nPetr,4711\n",
            "SELECT missing FROM people",
            'Binder Error: Referenced column "missing" not found in FROM clause!',
        ),
        # The error names a column ("Eva") that only `*` reached.
        ("Jan,Eva\nPetr,4711\n", "SELECT * FROM people GROUP BY 1", "DuckDB raised"),
        # The statement holds the name only in another spelling.
        (
            "Jan,Eva\nPetr,4711\n",
            "SELECT * FROM people WHERE 'eva' <> '' GROUP BY 1",
            "DuckDB raised",
        ),
        # A name spanning lines.
        ('"Jan\nEva",x\nPetr,4711\n', "SELECT * FROM people GROUP BY 2", "DuckDB raised"),
    ],
)
def test_engine_text_leaves_out_catalog_names_taken_from_rows(
    tmp_path: Path, csv: str, sql: str, summary: str
) -> None:
    # A headerless CSV loads its first row as column names, which DuckDB lists as
    # candidate bindings or names in its summary.
    source = tmp_path / "people.csv"
    source.write_text(csv)
    connection = duckdb.connect(config={"threads": "1"})
    user_errors = UserErrors(connection)
    sources = stage_sources(
        connection, {"people": {"path": str(source), "format": "csv"}}, tmp_path, mutable=False
    )
    with pytest.raises(SQLError) as raised:
        run_statements(
            connection, ["SELECT 1", sql], {}, sources, user_errors=user_errors, actor=None
        )
    details = raised.value.details
    assert (details["error_class"], details["statement_index"]) == ("BinderException", 1)
    assert details["message"].startswith(summary)
    assert "Jan" not in details["message"] and "Eva" not in details["message"]


@pytest.mark.parametrize(
    ("sql", "error_class"),
    [
        ("INSERT INTO people SELECT name, pin FROM people", "ConstraintException"),
        ("SELECT CAST(pin || 'x' AS INTEGER) FROM people", "ConversionException"),
    ],
)
def test_runtime_error_names_class_and_statement_but_not_row_values(
    sql: str, error_class: str
) -> None:
    details = _failure(["INSERT INTO t VALUES (7)", sql])
    assert (details["error_class"], details["statement_index"]) == (error_class, 1)
    assert "Jan" not in details["message"] and "4711" not in details["message"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM query_table($name || '_x')",
        "SELECT * FROM query_table(reverse($name))",
        "SELECT * FROM query($name)",
    ],
)
def test_bound_values_never_reach_the_reported_text(sql: str) -> None:
    for value in ("pin4711", "SELEC pin4711"):
        details = _failure(["INSERT INTO t VALUES (7)", sql], {"name": value})
        assert details["statement_index"] == 1
        assert details["error_class"] in {"CatalogException", "ParserException"}
        assert "4711" not in details["message"] and "1174" not in details["message"]
    # The statement's own names are still reported when it binds parameters.
    details = _failure("SELECT missing FROM t WHERE n = $name", {"name": "pin4711"})
    assert details["message"] == (
        'Binder Error: Referenced column "missing" not found in FROM clause!'
    )


def test_long_engine_text_is_bounded() -> None:
    column = "c" * 3000
    details = _failure(f"SELECT {column} FROM t")
    assert len(details["message"]) == 1000 and details["message"].endswith("…")


async def _never(*_: Any) -> Any:
    raise AssertionError("an invalid call must not reach the executor")


@pytest.mark.parametrize(
    ("arguments", "argument", "reason"),
    [
        ({"open": {}, "sql": "CREATE TABLE notes (body VARCHAR)"}, "open", "returned session"),
        ({"session": "s", "sources": {"a": "/tmp/a.csv"}, "sql": "SELECT 1"}, "sources", "omit"),
        (
            {"session": "s", "save_as": {"format": "duckdb", "table": "a"}, "sql": "SELECT 1"},
            "save_as",
            "sql",
        ),
        (
            {"sources": {"a": "/tmp/a.csv"}, "save_as": {"format": "duckdb"}},
            "save_as",
            "supply sql",
        ),
        ({"session": "s", "sql": "SELECT 1", "rebase": True}, "rebase", "commit"),
        ({"session": "s", "close": True, "sql": "SELECT 1"}, "close", "only session"),
    ],
)
async def test_invalid_executor_call_names_the_argument_and_why(
    arguments: dict[str, Any], argument: str, reason: str
) -> None:
    result = await executor_sql(
        arguments,
        factory=None,
        store=None,
        actor=ContentActor("owner@example.com", "agent", "conversation", "session"),
        call_id="call",
        fence=None,
        execute=_never,
        executor_id="executor",
    )
    payload = json.loads(result.output)
    assert result.is_error and payload["code"] == "sql_invalid_arguments"
    assert payload["argument"] == argument and reason in payload["message"]


async def test_invalid_controller_call_names_the_argument_and_why() -> None:
    result = await controller_sql(
        {"sources": {"a": "art_" + "0" * 32}},
        factory=None,
        store=None,
        actor=ContentActor("owner@example.com", "agent", "conversation", "session"),
    )
    payload = json.loads(result.output)
    assert result.is_error and payload["code"] == "sql_invalid_arguments"
    assert payload["argument"] == "sql" and "Supply sql" in payload["message"]
