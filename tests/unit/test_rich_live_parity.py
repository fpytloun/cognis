"""The browser evaluator of live apps matches the server's evaluation.

The server side is pinned here: ``tests/fixtures/rich_live_parity/expected.json`` is what
``evaluate_job`` returns for the fixture document. The browser side
(``ui/src/lib/components/rich/live-export/evaluate.parity.test.ts``) evaluates the same
document against the catalog the server exports (``catalog.duckdb.gz``) and must return
the same. After an intended evaluation change, regenerate both files with
``COGNIS_UPDATE_LIVE_PARITY=1 uv run pytest tests/unit/test_rich_live_parity.py``.
"""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
from typing import Any

import duckdb
import pytest

from cognis.core.rich_evaluation import evaluate_job

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "rich_live_parity"
NOW = "2026-03-15T10:30:00+00:00"
CASES: list[dict[str, Any]] = [
    {},
    {"region": ["North"], "period": "last_30_days", "search": "an"},
    {"period": ["2026-01-01", "2026-02-01"], "status": "Closed", "minimum": 3},
    {"region": ["Nowhere"], "archived": True},
    {"period": "this_year", "region": ["South", "North"], "search": "O'Brien"},
    # Europe/Prague: a repeated hour (the earlier one counts), a skipped hour, an offset.
    {"period": ["2025-10-26T02:30:00", "2026-02-01"]},
    {"period": ["2026-03-29T02:30:00", "2026-03-30T00:00:00Z"]},
    {"period": ["2026-01-01T23:30:00-05:00", "2026-02-01T00:00:00.25"]},
    # Valid as given; the skipped start hour moves past the end on the second pass.
    {"period": ["2026-03-29T02:30:00", "2026-03-29T03:00:00"]},
    # Rejected: an impossible date, an empty range, a span over max_span_days.
    {"period": ["2026-02-30", "2026-03-01"]},
    {"period": ["2026-02-01", "2026-02-01"]},
    {"period": ["2024-01-01", "2026-01-01"]},
]


def _sources(directory: Path) -> dict[str, dict[str, str]]:
    facts = [
        {"region": "North", "owner": "Ann", "amount": 12.5},
        {"region": "South", "owner": "O'Brien", "amount": 7.25},
        {"region": "North", "owner": "Ben", "amount": None},
    ]
    (directory / "facts.json").write_text(json.dumps(facts))
    ledger = directory / "ledger.duckdb"
    connection = duckdb.connect(str(ledger))
    connection.execute(
        """
        CREATE TABLE entries (
            id INTEGER, booked DATE, created TIMESTAMP, region VARCHAR, owner VARCHAR,
            amount DECIMAL(10, 2), units BIGINT, tags VARCHAR[], meta STRUCT(code VARCHAR, ok BOOLEAN),
            status VARCHAR, archived BOOLEAN
        )
        """
    )
    connection.execute(
        """
        INSERT INTO entries VALUES
        (1, DATE '2025-12-30', TIMESTAMP '2025-12-30 08:15:00', 'North', 'Ann', 120.50, 3,
         ['a', 'b'], {'code': 'X1', 'ok': true}, 'Open', false),
        (2, DATE '2026-01-14', TIMESTAMP '2026-01-14 23:59:59.123456', 'South', 'O''Brien', 80.00, 5,
         [], {'code': 'Y2', 'ok': false}, 'Closed', false),
        (3, DATE '2026-02-20', TIMESTAMP '2026-02-20 12:00:00', 'North', 'Ben', 42.25, 1,
         NULL, NULL, 'Closed', true),
        (4, DATE '2026-03-01', TIMESTAMP '2026-03-01 00:00:00', 'South', 'Dana', 10.10, 8,
         ['c'], {'code': NULL, 'ok': true}, 'Open', false),
        (5, DATE '2026-03-14', TIMESTAMP '2026-03-14 18:30:00', 'North', 'Anna', 99.99, 2,
         ['a'], {'code': 'Z9', 'ok': true}, 'Open', false)
        """
    )
    connection.close()
    return {
        "facts": {"path": str(directory / "facts.json"), "format": "json"},
        "ledger": {"path": str(ledger), "format": "duckdb"},
    }


def _evaluate(directory: Path) -> dict[str, Any]:
    payload = json.loads((FIXTURE / "document.json").read_text())
    sources = _sources(directory)
    plan = evaluate_job(
        {
            "operation": "export_catalog",
            "payload": payload,
            "sources": sources,
            "directory": str(directory),
        }
    )
    cases = []
    for supplied in CASES:
        job = {"payload": payload, "sources": sources, "directory": str(directory), "now": NOW}
        try:
            prepared = evaluate_job({**job, "operation": "parameters", "params": supplied})
        except ValueError as exc:
            cases.append({"supplied": supplied, "error": str(exc)})
            continue
        # As the data route: the first canonical params answer, the queries read them
        # canonicalized once more (a skipped hour moves on that second pass), and a second
        # pass that fails fails every block (cognis/core/rich_data.py).
        try:
            result = evaluate_job({**job, "operation": "evaluate", "params": prepared["params"]})
        except ValueError as exc:
            result = {
                "params": None,
                "blocks": {
                    path: {"status": "failed", "fields": {}, "error": str(exc)}
                    for path in plan["blocks"]
                },
            }
        cases.append(
            {
                "supplied": supplied,
                "params": prepared["params"],
                "query_params": result["params"],
                "default_params": prepared["default_params"],
                "options": prepared["options"],
                "invalid_params": prepared["invalid_params"],
                "blocks": {
                    path: {key: block[key] for key in ("status", "fields", "error")}
                    for path, block in result["blocks"].items()
                },
            }
        )
    # The session time zone is the host's; the fixture reads no zoned timestamps.
    return {
        "now": NOW,
        "plan": {key: plan[key] for key in ("viewer_param", "blocks", "pages", "refs")},
        "cases": cases,
    }


def test_live_export_plan_and_evaluation_match_the_pinned_results(tmp_path: Path) -> None:
    result = json.loads(json.dumps(_evaluate(tmp_path)))
    if os.environ.get("COGNIS_UPDATE_LIVE_PARITY"):
        (FIXTURE / "expected.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
        catalog = (tmp_path / "catalog.duckdb").read_bytes()
        (FIXTURE / "catalog.duckdb.gz").write_bytes(gzip.compress(catalog, 9, mtime=0))
    assert result == json.loads((FIXTURE / "expected.json").read_text())


@pytest.mark.parametrize(
    "bind",
    [
        "{{ params.minimum * 2 }}",
        "{% set chosen = params %}{{ chosen['minimum'] }}",
        "{{ params | length }}",
    ],
)
def test_a_binding_that_reads_parameters_cannot_be_exported_live(tmp_path: Path, bind: str) -> None:
    payload = json.loads((FIXTURE / "document.json").read_text())
    payload["pages"][0]["blocks"][1]["blocks"][2]["value"] = {"bind": bind}
    with pytest.raises(ValueError, match="live_export_bound_parameters"):
        evaluate_job(
            {
                "operation": "export_catalog",
                "payload": payload,
                "sources": _sources(tmp_path),
                "directory": str(tmp_path),
            }
        )


def test_the_pinned_catalog_holds_every_source_table(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.duckdb"
    catalog.write_bytes(gzip.decompress((FIXTURE / "catalog.duckdb.gz").read_bytes()))
    connection = duckdb.connect(str(catalog), read_only=True)
    try:
        tables = connection.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_catalog = 'catalog' ORDER BY 1, 2"
        ).fetchall()
        rows = connection.execute("SELECT count(*) FROM ledger.entries").fetchone()
    finally:
        connection.close()
    assert tables == [("ledger", "entries"), ("main", "facts")]
    assert rows == (5,)
