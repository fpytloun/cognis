"""Schema changes and publication of written native sources."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from cognis.core.evaluation_runtime import EvaluationError, EvaluationRuntime
from cognis.models.tool import ExecutorHandle
from cognis.tools.executor.data_sql import handle_data_sql
from cognis.tools.registry import ToolExecutionContext

BASE = "art_" + "0" * 32
NEW_BASE = "art_" + "1" * 32


class _Transfers:
    """Downloads copy the local file named by the descriptor URL; uploads are recorded."""

    def __init__(self, files: dict[str, Path]) -> None:
        self.files = files
        self.uploaded: list[bytes] = []

    async def download_file(self, descriptor: object, path: Path) -> None:
        path.write_bytes(self.files[descriptor.url].read_bytes())  # type: ignore[attr-defined]

    async def upload_file(self, path: Path, *, filename: str, mime_type: str) -> object:
        self.uploaded.append(path.read_bytes())
        return SimpleNamespace(model_dump=lambda: {"transfer_id": "upload"})


def _download(url: str) -> dict[str, object]:
    return {"url": url, "filename": "j.duckdb", "size_bytes": 1}


def _ledger(path: Path, rows: list[tuple[str, int]] | None = None) -> Path:
    with duckdb.connect(str(path)) as connection:
        connection.execute("CREATE TABLE items (name VARCHAR, qty INTEGER)")
        connection.executemany("INSERT INTO items VALUES (?, ?)", rows or [("beans", 3)])
        connection.execute("CREATE VIEW stocked AS SELECT name FROM items WHERE qty > 0")
    return path


def _context(transfers: _Transfers, request: dict[str, object]) -> ToolExecutionContext:
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        execution_scope_id="sql-ddl",
        runtime_metadata={"data_sql": {"publication": "test", "actor": "agent-a", **request}},
    )
    context.binary_transfers = transfers  # type: ignore[assignment]
    return context


def _published(content: bytes, tmp_path: Path, query: str) -> list[tuple[object, ...]]:
    path = tmp_path / "published.duckdb"
    path.write_bytes(content)
    with duckdb.connect(str(path), read_only=True) as connection:
        return connection.execute(query).fetchall()


_CATALOG = (
    "SELECT table_name, string_agg(column_name, ',' ORDER BY column_index) "
    "FROM duckdb_columns() WHERE database_name = current_database() "
    "GROUP BY table_name ORDER BY table_name"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "catalog"),
    [
        (
            "CREATE TABLE j.extra (id INTEGER)",
            [("extra", "id"), ("items", "name,qty"), ("stocked", "name")],
        ),
        (
            # Comments and spacing between tokens do not hide the written source.
            "CREATE TABLE IF/**/NOT EXISTS j /* the journal */ .extra(id INTEGER)",
            [("extra", "id"), ("items", "name,qty"), ("stocked", "name")],
        ),
        (
            "CREATE TABLE j.main.copy AS SELECT * FROM j.items",
            [("copy", "name,qty"), ("items", "name,qty"), ("stocked", "name")],
        ),
        (
            "CREATE OR REPLACE TABLE j.items AS SELECT name FROM j.items",
            [("items", "name"), ("stocked", "name")],
        ),
        (
            # A statement that changes nothing still publishes: it is a schema statement.
            "CREATE TABLE IF NOT EXISTS j.items (other INTEGER)",
            [("items", "name,qty"), ("stocked", "name")],
        ),
        (
            "CREATE VIEW j.counted AS SELECT count(*) AS n FROM items",
            [("counted", "n"), ("items", "name,qty"), ("stocked", "name")],
        ),
        (
            "CREATE OR REPLACE VIEW j.stocked AS SELECT qty FROM items",
            [("items", "name,qty"), ("stocked", "qty")],
        ),
        ("DROP TABLE j.items", [("stocked", "name")]),
        (
            ["DROP VIEW j.stocked", "DROP VIEW IF EXISTS j.missing", "DROP TABLE IF EXISTS j.gone"],
            [("items", "name,qty")],
        ),
        (
            "ALTER TABLE j.items ADD COLUMN note VARCHAR",
            [("items", "name,qty,note"), ("stocked", "name")],
        ),
        ("ALTER TABLE j.items DROP COLUMN qty", [("items", "name"), ("stocked", "name")]),
        (
            "ALTER TABLE j.items RENAME COLUMN qty TO quantity",
            [("items", "name,quantity"), ("stocked", "name")],
        ),
        ("ALTER TABLE j.items RENAME TO stock", [("stock", "name,qty"), ("stocked", "name")]),
    ],
)
async def test_a_schema_statement_publishes_the_written_source(
    tmp_path: Path, sql: str | list[str], catalog: list[tuple[str, str]]
) -> None:
    transfers = _Transfers({"base": _ledger(tmp_path / "j.duckdb")})
    result = await handle_data_sql(
        {"sources": {"j": BASE}, "sql": sql, "commit": "Schema"},
        _context(transfers, {"downloads": {"j": _download("base")}}),
    )
    assert not result.is_error, result.output
    (published,) = transfers.uploaded
    assert _published(published, tmp_path, _CATALOG) == catalog


@pytest.mark.asyncio
async def test_a_sqlite_source_changes_its_schema(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "j.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE items (name TEXT, qty INTEGER)")
        connection.execute("INSERT INTO items VALUES ('beans', 3)")
    transfers = _Transfers({"base": path})
    result = await handle_data_sql(
        {
            "sources": {"j": BASE},
            "sql": [
                "CREATE TABLE j.stock AS SELECT name, qty FROM j.items",
                "DROP TABLE j.items",
                "ALTER TABLE j.stock RENAME COLUMN qty TO quantity",
            ],
            "commit": "Migrate",
        },
        _context(transfers, {"downloads": {"j": _download("base")}}),
    )
    assert not result.is_error, result.output
    (published,) = transfers.uploaded
    (tmp_path / "published.sqlite").write_bytes(published)
    with sqlite3.connect(tmp_path / "published.sqlite") as connection:
        assert connection.execute("SELECT name, quantity FROM stock").fetchall() == [("beans", 3)]
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall() == [("stock",)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("CREATE TABLE other.extra (id INTEGER)", "sql_disallowed_statement"),
        ("CREATE TABLE local.extra (id INTEGER)", "sql_read_only_source"),
        ("DROP VIEW local.stocked", "sql_read_only_source"),
        ("ALTER TABLE local.items DROP COLUMN qty", "sql_read_only_source"),
        ("CREATE TABLE j.__cognis_extra (id INTEGER)", "sql_disallowed_statement"),
        ("CREATE VIEW j.__cognis_view AS SELECT 1 AS one", "sql_disallowed_statement"),
        ("CREATE TABLE IF NOT EXISTS __cognis_extra (id INTEGER)", "sql_disallowed_statement"),
        ("DROP TABLE j.__cognis_extra", "sql_disallowed_statement"),
        ("ALTER TABLE j.items RENAME TO __cognis_items", "sql_disallowed_statement"),
        ("ALTER TABLE j.items ADD COLUMN __cognis_note VARCHAR", "sql_disallowed_statement"),
        (
            "ALTER TABLE j.items ADD COLUMN IF NOT EXISTS __cognis_note VARCHAR",
            "sql_disallowed_statement",
        ),
        ("ALTER TABLE j.items RENAME COLUMN qty TO __cognis_qty", "sql_disallowed_statement"),
        ("CREATE TABLE j.extra.more.deeper (id INTEGER)", "sql_invalid_statement"),
        # Only the prefix of this name would match an alias; such names stay refused.
        ("CREATE TABLE jé.extra (id INTEGER)", "sql_disallowed_statement"),
        ("UPDATE kč SET qty = 1", "sql_disallowed_statement"),
        ("UPDATE k\u2028x SET qty = 1", "sql_disallowed_statement"),
        ("CREATE TEMP TABLE j.extra (id INTEGER)", "sql_disallowed_statement"),
        ("CREATE VIEW loose AS SELECT 1 AS one", "sql_disallowed_statement"),
        ("CREATE MACRO j.twice(x) AS x * 2", "sql_disallowed_statement"),
        ("DROP TABLE j.items CASCADE", "sql_disallowed_statement"),
        (
            "CREATE TABLE j.a (id INTEGER); CREATE TABLE k.b (id INTEGER)",
            "sql_multiple_native_targets",
        ),
    ],
)
async def test_schema_statements_stay_inside_a_written_source(
    tmp_path: Path, sql: str, code: str
) -> None:
    transfers = _Transfers(
        {"base": _ledger(tmp_path / "j.duckdb"), "other": _ledger(tmp_path / "k.duckdb")}
    )
    local = _ledger(tmp_path / "local.duckdb")
    result = await handle_data_sql(
        {
            "sources": {"j": BASE, "k": NEW_BASE, "local": str(local)},
            "sql": sql,
            "commit": "Schema",
        },
        _context(transfers, {"downloads": {"j": _download("base"), "k": _download("other")}}),
    )
    assert result.is_error
    assert json.loads(result.output)["code"] == code
    assert transfers.uploaded == []
    with duckdb.connect(str(local), read_only=True) as connection:
        assert connection.execute(_CATALOG).fetchall() == [
            ("items", "name,qty"),
            ("stocked", "name"),
        ]


_GUARD = (
    "CREATE OR REPLACE VIEW j.cognis_guard AS "
    "SELECT 'Item ' || name || ' is listed twice.' AS problem FROM items "
    "GROUP BY name HAVING count(*) > 1"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting", [False, True])
async def test_a_rebased_session_replays_each_batch_as_its_caller_under_the_new_guard(
    tmp_path: Path, conflicting: bool
) -> None:
    base = _ledger(tmp_path / "base.duckdb")
    # Another writer published meanwhile; its row repeats ours only when conflicting.
    newer = _ledger(
        tmp_path / "newer.duckdb", [("beans", 3), ("milk" if conflicting else "tea", 1)]
    )
    transfers = _Transfers({"base": base, "newer": newer})
    session = "ddl-replay-" + str(conflicting)
    opened = await handle_data_sql(
        {"open": {"j": BASE}},
        _context(transfers, {"session_ref": session, "downloads": {"j": _download("base")}}),
    )
    assert not opened.is_error, opened.output
    try:
        # agent-a adds the guard and a row in its session ...
        written = await handle_data_sql(
            {
                "session": session,
                "sql": [
                    _GUARD,
                    "ALTER TABLE j.items ADD COLUMN added_by VARCHAR",
                    "INSERT INTO j.items VALUES ('milk', 2, current_actor())",
                ],
            },
            _context(transfers, {"bases": {"j": BASE}}),
        )
        assert not written.is_error, written.output
        # ... and agent-b publishes the session onto the newer head.
        committed = await handle_data_sql(
            {"session": session, "commit": "Add milk", "rebase": True},
            _context(
                transfers,
                {
                    "publication": "rebase",
                    "actor": "agent-b",
                    "bases": {"j": BASE},
                    "rebase": {"j": NEW_BASE},
                    "downloads": {"j": _download("newer")},
                },
            ),
        )
        if conflicting:
            assert committed.is_error and json.loads(committed.output) == {
                "code": "sql_user_error",
                "message": "Item milk is listed twice.",
            }
            assert transfers.uploaded == []
            return
        assert not committed.is_error, committed.output
        (published,) = transfers.uploaded
        assert _published(published, tmp_path, "SELECT * FROM items ORDER BY name") == [
            ("beans", 3, None),
            ("milk", 2, "agent-a"),
            ("tea", 1, None),
        ]
    finally:
        await handle_data_sql(
            {"session": session, "close": True}, _context(transfers, {"bases": {"j": BASE}})
        )


def _journal(path: Path, rows: int) -> int:
    """A source with every kind of schema object; returns its checkpointed size."""
    with duckdb.connect(str(path)) as connection:
        connection.execute("CREATE TYPE mood AS ENUM ('ok', 'bad')")
        connection.execute("CREATE SEQUENCE entry_ids")
        connection.execute(
            "CREATE TABLE entries (id BIGINT PRIMARY KEY DEFAULT nextval('entry_ids'), "
            "body VARCHAR NOT NULL, qty INTEGER DEFAULT 0 CHECK (qty >= 0), mood mood, "
            "doubled INTEGER GENERATED ALWAYS AS (qty * 2) VIRTUAL)"
        )
        connection.execute("CREATE INDEX entries_qty ON entries (qty)")
        # Named before the table it references.
        connection.execute(
            "CREATE TABLE audit (entry_id BIGINT REFERENCES entries (id), note VARCHAR)"
        )
        connection.execute("CREATE MACRO twice(x) AS x * 2")
        connection.execute(
            "CREATE VIEW cognis_guard AS SELECT 'An entry has no body.' AS problem "
            "FROM entries WHERE body = ''"
        )
        connection.execute(
            "INSERT INTO entries (body, qty, mood) "
            "SELECT 'entry ' || repeat('x', 40) || i, i % 50, 'ok' FROM range(?) t(i)",
            [rows],
        )
        connection.execute("INSERT INTO audit VALUES (1, 'first')")
    return path.stat().st_size


async def _commit_on_executor(source: Path, sql: str) -> tuple[bool, str, bytes | None]:
    transfers = _Transfers({"base": source})
    session = "publish-" + source.stem
    downloads = {"downloads": {"j": _download("base")}}
    opened = await handle_data_sql(
        {"open": {"j": BASE}}, _context(transfers, {"session_ref": session, **downloads})
    )
    assert not opened.is_error, opened.output
    try:
        bases = {"bases": {"j": BASE}}
        written = await handle_data_sql(
            {"session": session, "sql": sql}, _context(transfers, bases)
        )
        if written.is_error:
            return False, written.output, None
        committed = await handle_data_sql(
            {"session": session, "commit": "Publish"}, _context(transfers, bases)
        )
        assert not committed.is_error, committed.output
    finally:
        await handle_data_sql({"session": session, "close": True}, _context(transfers, bases))
    (published,) = transfers.uploaded
    return True, "", published


async def _commit_on_controller(source: Path, sql: str) -> tuple[bool, str, bytes | None]:
    directory = source.parent / ("worker-" + source.stem)
    directory.mkdir()
    runtime = EvaluationRuntime(workers=1, timeout=30)
    try:
        result = await runtime.evaluate(
            {
                "operation": "data_sql",
                "directory": str(directory),
                "sources": {"j": {"path": str(source), "format": "duckdb", "writable": True}},
                "sql": sql,
                "params": {},
                "actor": "agent-a",
                "commit": "Publish",
            }
        )
    except EvaluationError as exc:
        return False, json.dumps({"code": str(exc), "message": exc.message}), None
    finally:
        await runtime.close()
    return True, "", (directory / result["written"]["j"]).read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [_commit_on_executor, _commit_on_controller])
async def test_a_written_source_is_published_without_the_space_of_deleted_rows(
    tmp_path: Path, commit: object
) -> None:
    initial = _journal(tmp_path / "journal.duckdb", 300_000)
    published, output, content = await commit(  # type: ignore[operator]
        tmp_path / "journal.duckdb", "DELETE FROM j.entries WHERE id > 1000"
    )
    assert published, output
    # A byte copy of the working file keeps at least the initial size.
    assert len(content) < initial / 5
    revision = tmp_path / "revision.duckdb"
    revision.write_bytes(content)
    with duckdb.connect() as connection:
        # Views name their tables without an alias, so any alias reads them.
        connection.execute(f"ATTACH '{revision}' AS other")
        connection.execute("USE other")
        assert connection.execute("SELECT count(*), max(id) FROM entries").fetchall() == [
            (1000, 1000)
        ]
        assert connection.execute("SELECT * FROM audit").fetchall() == [(1, "first")]
        assert connection.execute("SELECT * FROM cognis_guard").fetchall() == []
        assert connection.execute("SELECT twice(21)").fetchall() == [(42,)]
        assert connection.execute(
            "SELECT index_name FROM duckdb_indexes() WHERE database_name = 'other'"
        ).fetchall() == [("entries_qty",)]
        # The sequence continues after the 300,000 ids handed out before.
        assert connection.execute(
            "INSERT INTO entries (body, mood) VALUES ('new', 'bad') RETURNING id, qty, doubled"
        ).fetchall() == [(300_001, 0, 0)]
        for refused in (
            "INSERT INTO entries (id, body) VALUES (1, 'again')",
            "INSERT INTO entries (body) VALUES (NULL)",
            "INSERT INTO entries (body, qty) VALUES ('negative', -1)",
            "INSERT INTO audit VALUES (5000, 'deleted entry')",
        ):
            with pytest.raises(duckdb.ConstraintException):
                connection.execute(refused)
        with pytest.raises(duckdb.ConversionException):
            connection.execute("INSERT INTO entries (body, mood) VALUES ('odd', 'meh')")
    # The published guard still judges the next write.
    revision.write_bytes(content)
    accepted, output, _ = await commit(revision, "INSERT INTO j.entries (body) VALUES ('')")
    assert not accepted
    assert json.loads(output) == {"code": "sql_user_error", "message": "An entry has no body."}


def _tree(path: Path) -> None:
    with duckdb.connect(str(path)) as connection:
        connection.execute(
            "CREATE TABLE tree (id INTEGER PRIMARY KEY, parent INTEGER REFERENCES tree (id))"
        )
        connection.execute("INSERT INTO tree VALUES (1, NULL)")
        connection.execute("INSERT INTO tree VALUES (2, 1)")


def _unicode_names(path: Path) -> None:
    with duckdb.connect(str(path)) as connection:
        connection.execute('CREATE TABLE "Ä" (id INTEGER PRIMARY KEY)')
        connection.execute('CREATE TABLE "ä" (id INTEGER REFERENCES "Ä" (id))')
        connection.execute('INSERT INTO "Ä" VALUES (1)')
        connection.execute('INSERT INTO "ä" VALUES (1)')


def _alias_bound_default(path: Path) -> None:
    with duckdb.connect() as connection:
        connection.execute(f"ATTACH '{path}' AS j")
        connection.execute("CREATE SEQUENCE j.ids")
        connection.execute("CREATE TABLE j.t (id BIGINT DEFAULT nextval('j.main.ids'), v INT)")
        connection.execute("INSERT INTO j.t (v) VALUES (1)")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "sql", "query", "rows"),
    [
        (
            # DuckDB checks a self-reference only against rows stored before the insert.
            _tree,
            "INSERT INTO j.tree VALUES (3, 2)",
            "SELECT * FROM tree ORDER BY id",
            [(1, None), (2, 1), (3, 2)],
        ),
        (
            # DuckDB folds only ASCII letters: these are two tables.
            _unicode_names,
            'INSERT INTO j."Ä" VALUES (2)',
            'SELECT (SELECT list(id ORDER BY id) FROM "Ä"), (SELECT list(id) FROM "ä")',
            [([1, 2], [1])],
        ),
        (
            # The copied default names the source's catalog, which the copy cannot write.
            _alias_bound_default,
            "INSERT INTO j.t (v) VALUES (2)",
            "SELECT * FROM t ORDER BY id",
            [(1, 1), (2, 2)],
        ),
    ],
)
async def test_a_written_source_of_an_unusual_schema_publishes_every_row(
    tmp_path: Path, setup: object, sql: str, query: str, rows: list[tuple[object, ...]]
) -> None:
    source = tmp_path / "source.duckdb"
    setup(source)  # type: ignore[operator]
    published, output, content = await _commit_on_executor(source, sql)
    assert published, output
    assert _published(content, tmp_path, query) == rows


@pytest.mark.asyncio
@pytest.mark.parametrize("collated", [False, True])
async def test_a_written_sqlite_source_is_published_without_free_pages(
    tmp_path: Path, collated: bool
) -> None:
    import sqlite3

    source = tmp_path / "j.sqlite"
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("PRAGMA user_version = 7")
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        if collated:
            # A collation only the application defines; SQLite cannot rebuild this index.
            connection.create_collation("app_order", lambda a, b: (a > b) - (a < b))
            connection.execute("CREATE TABLE tags (name TEXT COLLATE app_order)")
            connection.execute("CREATE INDEX tags_name ON tags (name)")
            connection.execute("INSERT INTO tags VALUES ('b'), ('a')")
        connection.executemany(
            "INSERT INTO items (body) VALUES (?)", [("x" * 2000,) for _ in range(2000)]
        )
        connection.commit()
    initial = source.stat().st_size
    transfers = _Transfers({"base": source})
    result = await handle_data_sql(
        {"sources": {"j": BASE}, "sql": "DELETE FROM j.items WHERE id > 20", "commit": "Trim"},
        _context(transfers, {"downloads": {"j": _download("base")}}),
    )
    assert not result.is_error, result.output
    (published,) = transfers.uploaded
    if not collated:
        assert len(published) < initial / 5
    (tmp_path / "published.sqlite").write_bytes(published)
    with closing(sqlite3.connect(tmp_path / "published.sqlite")) as connection:
        assert connection.execute("SELECT count(*) FROM items").fetchall() == [(20,)]
        assert connection.execute("PRAGMA user_version").fetchall() == [(7,)]
