"""Test support for the bundled cognis-journal skill content.

``JournalStore`` runs every batch through data_sql's own statement runner
(``cognis.data_sql.run_statements``): its statement policy, ``current_actor()``
bound to the caller and the ``cognis_guard`` check. A batch runs on a private
copy that becomes the new head revision only when it committed a change, as a
published data_sql commit does. ``run_program``
executes a skill program file the way the program runtime does (top-level
await, ``inputs``, ``cognis.tools``, one ``cognis.emit``) against synthetic
nested tools.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb

SKILL_DIR = Path(__file__).resolve().parents[2] / "cognis" / "system_skills" / "journal"
OWNER = "alice@example.org"
OWNER_ACTOR = f"user:{OWNER}"
# The conversation a chat item came from (source='chat').
CONVERSATION = "conv_" + "c" * 32
# Intaris rejects a tool call whose serialized arguments exceed 65536 characters.
GUARDRAIL_ARGS_LIMIT = 65536


def skill_text(relative: str) -> str:
    """Return one file of the packaged skill."""
    return (SKILL_DIR / relative).read_text(encoding="utf-8")


def qualified_schema() -> str:
    """Schema v2 with its tables created in the journal catalog ``j``."""
    return re.sub(r"(?m)^CREATE TABLE (\w+)", r"CREATE TABLE j.\1", skill_text("schema/v2.sql"))


class SQLFailure(Exception):
    """A failed data_sql call; ``code`` mirrors the tool's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass
class JournalStore:
    """One journal lineage stored as a DuckDB file with numbered revisions."""

    path: Path
    revision: int = 1
    publications: list[str] = field(default_factory=list)

    @property
    def head(self) -> str:
        return f"art_{self.revision:032x}"

    def sql(
        self,
        sql: str | list[str],
        params: dict[str, Any] | None = None,
        *,
        actor: str,
        commit: str | None = None,
        expected: str | None = None,
    ) -> dict[str, Any]:
        """Run one batch; without ``commit`` nothing is published."""
        if expected is not None and expected != self.head:
            raise SQLFailure("conflict", json.dumps({"j": self.head}))
        # Like data_sql: the batch runs on a private copy that replaces the head
        # only when it committed a change.
        work = self.path.with_suffix(".work.duckdb")
        if self.path.exists():
            shutil.copyfile(self.path, work)
        try:
            preview, changed = run_batch(work, sql, params or {}, actor)
        except BaseException:
            work.unlink(missing_ok=True)
            raise
        if commit and changed:
            shutil.move(work, self.path)
            self.revision += 1
            self.publications.append(commit)
        else:
            work.unlink()
        result: dict[str, Any] = {
            **preview,
            "source_vector": {"j": {"artifact_id": self.head}},
        }
        if commit and changed:
            result["revisions"] = {"j": {"artifact_id": self.head, "revision": self.revision}}
        return result

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Read without the batch contract (test assertions)."""
        return self.sql(sql, params, actor=OWNER_ACTOR)["rows"]


def run_batch(
    path: Path, sql: str | list[str], params: dict[str, Any], actor: str
) -> tuple[dict[str, Any], bool]:
    """Run one batch on a journal file as alias ``j`` through data_sql's runner.

    Returns the last result's size-capped preview (rows, truncated) and whether
    the journal changed.
    """
    from cognis.data_sql import SQLError, SQLUserError, UserErrors, run_statements

    connection = duckdb.connect()
    connection.execute("SET TimeZone = 'UTC'")
    connection.execute(f"ATTACH '{path}' AS j")
    try:
        preview, dirty, _ = run_statements(
            connection,
            sql,
            params,
            {"j": {"writable": True, "format": "duckdb"}},
            user_errors=UserErrors(connection),
            actor=actor,
        )
    except SQLUserError as exc:
        raise SQLFailure("sql_user_error", exc.message) from exc
    except SQLError as exc:
        raise SQLFailure(exc.details["code"], exc.details["message"]) from exc
    finally:
        connection.close()
    return preview, "j" in dirty


def create_journal(
    path: Path,
    *,
    collector: str = "riker",
    allowed_tools: list[str] | None = None,
    meta: dict[str, str] | None = None,
) -> JournalStore:
    """Create a v2 journal with its views in one batch, as journal_setup does."""
    values = {
        "schema_version": "2",
        "timezone": "Europe/Prague",
        "quiet_hours": "22-7",
        "owner": OWNER_ACTOR,
        "collector": collector,
        "check_failure_limit": "3",
        "allowed_tools": json.dumps(allowed_tools or []),
        **(meta or {}),
    }
    params = {}
    rows = []
    for index, (key, value) in enumerate(values.items()):
        params[f"k{index}"], params[f"v{index}"] = key, value
        rows.append(f"($k{index}, $v{index})")
    batch = [
        qualified_schema(),
        skill_text("schema/guard.sql"),
        skill_text("schema/export.sql"),
        skill_text("schema/notice.sql"),
        "INSERT INTO j.meta VALUES " + ", ".join(rows),
    ]
    run_batch(path, batch, params, f"agent:{collector}")
    return JournalStore(path)


class ToolExecutionError(Exception):
    """Raised by a synthetic nested tool call, like the program runtime does."""

    def __init__(self, value: dict[str, Any]) -> None:
        super().__init__(value.get("text") or "Cognis tool call failed")
        self.value = value


def tool_error(code: str, message: str = "", *, outcome: str = "known") -> ToolExecutionError:
    """A structured tool error as a program sees it: JSON text plus the parsed data."""
    details = {"code": code, "message": message}
    return ToolExecutionError(
        {"text": json.dumps(details), "data": details, "outcome_certainty": outcome}
    )


def tool_value(
    data: Any = None, text: str | None = None, *, truncated: bool = False
) -> SimpleNamespace:
    """A successful nested result as the program runtime's ToolValue exposes it."""
    if text is None:
        text = json.dumps(data)
    return SimpleNamespace(
        data=data, text=text, truncated=truncated, is_error=False, outcome_certainty="known"
    )


# Synthetic tools that are not marked read-only, like their real counterparts.
WRITE_CAPABLE = {"data_sql", "manage_schedules", "artifact_write"}


ToolFn = Callable[..., Awaitable[Any]]


@dataclass
class ProgramRun:
    """Result of one synthetic program run."""

    emitted: Any
    calls: list[tuple[str, dict[str, Any]]]


def data_sql_tool(
    stores: dict[str, JournalStore],
    *,
    actor: str,
    calls: list[dict[str, Any]] | None = None,
    workdir: Path | None = None,
) -> ToolFn:
    """A data_sql nested tool over lineage-keyed journal stores.

    ``save_as={"format": "duckdb"}`` without sources stores the tables the
    batch creates as a new journal in ``workdir`` and registers it in
    ``stores`` under the returned artifact ID.
    """

    async def data_sql(**arguments: Any) -> SimpleNamespace:
        if calls is not None:
            calls.append(arguments)
        # The guardrail rejects a tool call whose serialized arguments exceed this.
        size = len(json.dumps(arguments, separators=(",", ":"), default=str))
        if size > GUARDRAIL_ARGS_LIMIT:
            # Intaris denies it as plain text, without structured data.
            raise ToolExecutionError({"text": f"args_too_large: {size} > {GUARDRAIL_ARGS_LIMIT}"})
        sources = arguments.get("sources") or {}
        if arguments.get("save_as"):
            assert not sources and workdir is not None
            assert arguments["save_as"] == {"format": "duckdb"}
            artifact_id = f"art_{len(stores) + 0xA000:032x}"
            path = workdir / f"{artifact_id}.duckdb"
            # The working database of a save_as call is the new artifact's file.
            from cognis.data_sql import UserErrors, run_statements

            connection = duckdb.connect(str(path))
            try:
                run_statements(
                    connection,
                    arguments["sql"],
                    arguments.get("params") or {},
                    {},
                    user_errors=UserErrors(connection),
                    actor=actor,
                )
            finally:
                connection.close()
            stores[artifact_id] = JournalStore(path)
            return tool_value({"rows": [], "artifact_id": artifact_id})
        assert set(sources) <= {"j"}, sources
        if not sources:
            store = next(iter(stores.values()))
        elif sources["j"] in stores:
            store = stores[sources["j"]]
        else:
            # A revision ID: only the current head is kept, as a pinned read needs.
            store = next(item for item in stores.values() if item.head == sources["j"])
        expected = (arguments.get("expected") or {}).get("j")
        try:
            value = store.sql(
                arguments["sql"],
                arguments.get("params"),
                actor=actor,
                commit=arguments.get("commit"),
                expected=expected,
            )
        except SQLFailure as exc:
            raise tool_error(exc.code, exc.message) from exc
        return tool_value(value)

    return data_sql


async def run_program(
    relative: str,
    inputs: dict[str, Any],
    tools: dict[str, ToolFn],
    catalog: list[dict[str, str]] | None = None,
) -> ProgramRun:
    """Run one program file of the skill against synthetic nested tools.

    ``tools`` maps an alias or tool ID to its implementation; ``catalog`` lists
    the plan's descriptors (tool_id, name, alias) for search() and describe().
    """
    source = skill_text(relative)
    code = compile(source, str(SKILL_DIR / relative), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    emitted: list[Any] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    descriptors = list(catalog or [])

    class Tools:
        def __getattr__(self, name: str) -> ToolFn:
            if name.startswith("_"):
                raise AttributeError(name)
            return self.load(name)

        def load(self, key: str) -> ToolFn:
            for descriptor in descriptors:
                if key in descriptor.values() and descriptor["tool_id"] in tools:
                    key = descriptor["tool_id"]
            if key not in tools:
                raise AssertionError(f"program called tool {key!r} outside its plan")

            async def call(**arguments: Any) -> Any:
                calls.append((key, arguments))
                return await tools[key](**arguments)

            return call

        async def search(self, query: str, limit: int = 10) -> list[dict[str, str]]:
            needle = query.casefold()
            found = [
                dict(item)
                for item in descriptors
                if any(needle in value.casefold() for value in item.values())
            ]
            return found[:limit]

        async def describe(self, key: str) -> dict[str, Any]:
            for item in descriptors:
                if key in item.values():
                    return {"read_only": item["name"] not in WRITE_CAPABLE, **item}
            if key in tools:
                return {
                    "tool_id": key,
                    "name": key,
                    "alias": key,
                    "read_only": key not in WRITE_CAPABLE,
                }
            raise KeyError("Tool is not in this execution plan")

    async def emit(value: Any) -> None:
        json.dumps(value)
        emitted.append(value)

    namespace: dict[str, Any] = {
        "inputs": inputs,
        "cognis": SimpleNamespace(tools=Tools(), emit=emit),
        "__name__": "__cognis_program__",
    }
    result = eval(code, namespace)  # noqa: S307 - the skill's own program file
    if result is not None:
        await result
    assert len(emitted) == 1, f"program emitted {len(emitted)} values"
    return ProgramRun(emitted=emitted[0], calls=calls)
