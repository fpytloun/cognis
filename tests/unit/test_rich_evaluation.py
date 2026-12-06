from __future__ import annotations

import json
from pathlib import Path

import pytest

from cognis.core.evaluation_runtime import EvaluationError, EvaluationRuntime


@pytest.fixture
async def runtime():
    runtime = EvaluationRuntime(workers=1, timeout=10)
    try:
        yield runtime
    finally:
        await runtime.close()


def job(tmp_path: Path, payload: dict, content: bytes = b"[]", format: str = "json") -> dict:
    path = tmp_path / ("history." + format)
    path.write_bytes(content)
    return {
        "payload": payload,
        "sources": {"history": {"path": str(path), "format": format}},
        "directory": str(tmp_path),
        "params": {},
        "now": "2026-11-14T00:00:00+00:00",
    }


async def test_analytics_filters_have_independent_expected_values(runtime, tmp_path) -> None:
    request = job(
        tmp_path,
        {
            "blocks": [
                {
                    "type": "metric",
                    "value": {"bind": "{{ data.history | map(attribute='grams') | sum }}"},
                },
                {
                    "type": "metric",
                    "value": {"bind": "{{ data.history | map(attribute='grams') | avg }}"},
                },
                {
                    "type": "table",
                    "rows": {
                        "bind": "{{ data.history | selectattr('coffee', 'equalto', 'A') | list }}"
                    },
                },
            ]
        },
        json.dumps([{"coffee": "A", "grams": 250}, {"coffee": "B", "grams": 500}]).encode(),
    )
    result = await runtime.evaluate(request)
    assert result["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    assert result["blocks"]["$.blocks[1]"]["fields"]["value"] == 375
    assert result["blocks"]["$.blocks[2]"]["fields"]["rows"] == [{"coffee": "A", "grams": 250}]


async def test_sql_scalar_and_multiselect_use_bound_values(runtime, tmp_path) -> None:
    request = job(
        tmp_path,
        {
            "params": {
                "coffee": {
                    "type": "enum",
                    "multiple": True,
                    "options": ["A", "B"],
                    "default": ["A"],
                }
            },
            "blocks": [
                {
                    "type": "metric",
                    "value": {
                        "query": "SELECT sum(grams) AS value FROM history WHERE coffee IN (SELECT unnest($coffee))"
                    },
                },
                {
                    "type": "chart",
                    "spec_version": "cognis.chart.v1",
                    "chart_type": "bar",
                    "series": {
                        "query": "SELECT coffee AS x, sum(grams) AS y FROM history GROUP BY coffee ORDER BY coffee"
                    },
                },
            ],
        },
        b"coffee,grams\nA,250\nB,500\n",
        "csv",
    )
    result = await runtime.evaluate(request)
    assert result["blocks"]["$.blocks[0]"]["fields"]["value"] == 250
    assert result["blocks"]["$.blocks[1]"]["fields"]["series"] == [
        {"label": "", "points": [{"x": "A", "y": 250}, {"x": "B", "y": 500}]},
    ]


async def test_metric_value_query_carries_tone_and_rejects_unknown_tone(runtime, tmp_path) -> None:
    def metric(tone_sql: str) -> dict:
        return {
            "type": "metric",
            "value": {"query": f"SELECT sum(grams) AS value, {tone_sql} AS tone FROM history"},
        }

    request = job(
        tmp_path,
        {
            "blocks": [
                metric("CASE WHEN sum(grams) > 600 THEN 'critical' ELSE 'positive' END"),
                metric("NULL"),
                metric("'red'"),
                {
                    "type": "metric",
                    "value": {"bind": "{{ 1 }}"},
                    "tone": {"bind": "{{ 'warning' }}"},
                },
                {"type": "metric", "value": 2, "tone": {"bind": "{{ none }}"}},
            ]
        },
        b"coffee,grams\nA,250\nB,500\n",
        "csv",
    )
    result = await runtime.evaluate(request)
    blocks = result["blocks"]
    assert blocks["$.blocks[0]"]["fields"] == {"value": 750, "tone": "critical"}
    # A NULL tone resolves to neutral and does not make the metric empty.
    assert blocks["$.blocks[1]"] == {
        "status": "fresh",
        "fields": {"value": 750, "tone": None},
        "error": None,
    }
    assert blocks["$.blocks[2]"]["status"] == "failed"
    assert blocks["$.blocks[3]"]["fields"] == {"value": 1, "tone": "warning"}
    assert blocks["$.blocks[4]"] == {"status": "fresh", "fields": {"tone": None}, "error": None}


async def test_metric_queries_carry_delta_detail_and_feed_a_sparkline(runtime, tmp_path) -> None:
    sparkline = "SELECT day AS x, sum(km) AS y FROM history GROUP BY day ORDER BY day"
    request = job(
        tmp_path,
        {
            "blocks": [
                {
                    "type": "metric",
                    "value": {
                        "query": "SELECT sum(km) AS value, 25.0 AS delta, "
                        "'+150 km vs last week' AS delta_detail FROM history"
                    },
                    "delta_unit": "percent",
                    "sparkline": {"query": sparkline},
                    "sparkline_time_bucket": {"interval": "1d", "aggregate": "sum"},
                },
                {"type": "metric", "value": 1, "sparkline": {"query": "SELECT 1 AS x"}},
                {
                    "type": "metric",
                    "value": 1,
                    "sparkline": {"query": "SELECT 'a' AS x, 'b' AS y"},
                },
                # A value row from before delta_detail existed keeps rendering.
                {
                    "type": "metric",
                    "value": {"query": "SELECT 42 AS value, TRUE AS delta_detail"},
                },
            ]
        },
        b"day,km\n2026-11-02,100\n2026-11-02,50\n2026-11-03,600\n",
        "csv",
    )
    blocks = (await runtime.evaluate(request))["blocks"]

    assert blocks["$.blocks[0]"] == {
        "status": "fresh",
        "fields": {
            "value": 750,
            "delta": 25.0,
            "delta_detail": "+150 km vs last week",
            "sparkline": [{"x": "2026-11-02", "y": 150}, {"x": "2026-11-03", "y": 600}],
        },
        "error": None,
    }
    assert blocks["$.blocks[1]"]["status"] == "failed"
    assert blocks["$.blocks[2]"]["status"] == "failed"
    assert blocks["$.blocks[3]"] == {"status": "fresh", "fields": {"value": 42}, "error": None}


async def test_metric_value_renders_when_its_companions_are_null(runtime, tmp_path) -> None:
    # No previous period to compare with: the delta, its detail and tone are NULL.
    request = job(
        tmp_path,
        {
            "blocks": [
                {
                    "type": "metric",
                    "value": {
                        "query": "SELECT sum(km) AS value, NULL AS delta, "
                        "NULL AS delta_detail, NULL AS tone FROM history"
                    },
                    "sparkline": {
                        "query": "SELECT day AS x, CASE WHEN km > 60 THEN km END AS y "
                        "FROM history ORDER BY day"
                    },
                },
                {
                    "type": "metric",
                    "value": 1,
                    "sparkline": {"query": "SELECT day AS x, NULL AS y FROM history"},
                },
                {"type": "metric", "value": 3, "delta": {"bind": "{{ none }}"}},
                {"type": "metric", "value": {"query": "SELECT NULL AS value, 5 AS delta"}},
            ]
        },
        b"day,km\n2026-11-02,100\n2026-11-03,50\n",
        "csv",
    )
    blocks = (await runtime.evaluate(request))["blocks"]

    assert blocks["$.blocks[0]"] == {
        "status": "fresh",
        "fields": {
            "value": 150,
            "delta": None,
            "tone": None,
            "sparkline": [{"x": "2026-11-02", "y": 100}],
        },
        "error": None,
    }
    assert blocks["$.blocks[1]"] == {"status": "fresh", "fields": {"sparkline": []}, "error": None}
    assert blocks["$.blocks[2]"] == {"status": "fresh", "fields": {"delta": None}, "error": None}
    # A NULL value still means there is nothing to show.
    assert blocks["$.blocks[3]"]["status"] == "empty"


async def test_bound_sparkline_rows_may_carry_other_columns(runtime, tmp_path) -> None:
    request = job(
        tmp_path,
        {"blocks": [{"type": "metric", "value": 1, "sparkline": {"bind": "{{ data.history }}"}}]},
        b'[{"x": "2026-01-01", "y": 12, "label": "Monday"}]',
    )
    block = (await runtime.evaluate(request))["blocks"]["$.blocks[0]"]

    assert block == {
        "status": "fresh",
        "fields": {"sparkline": [{"x": "2026-01-01", "y": 12}]},
        "error": None,
    }


@pytest.mark.parametrize(
    "expression",
    [
        "{{ data.history.__class__ }}",
        "{{ data.history | attr('__class__') }}",
        "{{ data.history | map('attr', '__class__') | list }}",
        "{{ cycler.__init__.__globals__ }}",
    ],
)
async def test_analytics_cannot_escape_json_context(runtime, tmp_path, expression) -> None:
    result = await runtime.evaluate(
        job(
            tmp_path,
            {
                "blocks": [{"type": "metric", "value": {"bind": expression}}],
            },
            b'[{"grams":250}]',
        )
    )
    assert result["blocks"]["$.blocks[0]"]["status"] == "failed"


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1; SELECT 2",
        "COPY history TO '/tmp/exfil.csv'",
        "SELECT * FROM read_csv('/etc/passwd')",
        "WITH escape AS (SELECT * FROM read_csv('/etc/passwd')) SELECT * FROM escape",
        "SELECT * FROM read_json_auto('https://example.com/private')",
    ],
)
async def test_sql_rejects_external_and_multistatement(runtime, tmp_path, query) -> None:
    result = await runtime.evaluate(
        job(
            tmp_path,
            {
                "blocks": [{"type": "table", "rows": {"query": query}}],
            },
        )
    )
    assert result["blocks"]["$.blocks[0]"]["status"] == "failed"


async def test_date_endpoints_are_resolved_in_deliverable_timezone(runtime, tmp_path) -> None:
    result = await runtime.evaluate(
        job(
            tmp_path,
            {
                "timezone": "Europe/Prague",
                "params": {
                    "period": {"type": "date_range", "default": "last_7_days", "max_span_days": 31}
                },
                "blocks": [],
            },
        )
    )
    assert result["params"]["period"] == ["2026-11-08T00:00:00+01:00", "2026-11-15T00:00:00+01:00"]
    request = job(
        tmp_path,
        {
            "params": {"search": {"type": "text", "max_length": 2, "default": ""}},
            "blocks": [],
        },
    )
    request["params"] = {"search": "too long"}
    with pytest.raises(EvaluationError, match="invalid_parameters"):
        await runtime.evaluate(request)


@pytest.mark.parametrize(
    ("now", "preset", "expected"),
    [
        # Sunday evening in Prague: the ISO week started on Monday.
        (
            "2026-11-15T20:00:00+00:00",
            "this_week",
            ["2026-11-09T00:00:00+01:00", "2026-11-16T00:00:00+01:00"],
        ),
        (
            "2026-11-15T20:00:00+00:00",
            "last_week",
            ["2026-11-02T00:00:00+01:00", "2026-11-09T00:00:00+01:00"],
        ),
        # 23:30 UTC on 31 Oct is already 1 Nov in Prague.
        (
            "2026-10-31T23:30:00+00:00",
            "this_month",
            ["2026-11-01T00:00:00+01:00", "2026-11-02T00:00:00+01:00"],
        ),
        # Last month across the DST change keeps local midnights.
        (
            "2026-11-01T12:00:00+00:00",
            "last_month",
            ["2026-10-01T00:00:00+02:00", "2026-11-01T00:00:00+01:00"],
        ),
        (
            "2027-01-10T12:00:00+00:00",
            "last_month",
            ["2026-12-01T00:00:00+01:00", "2027-01-01T00:00:00+01:00"],
        ),
        (
            "2026-11-15T12:00:00+00:00",
            "this_year",
            ["2026-01-01T00:00:00+01:00", "2026-11-16T00:00:00+01:00"],
        ),
        (
            "2026-11-15T12:00:00+00:00",
            "last_year",
            ["2025-01-01T00:00:00+01:00", "2026-01-01T00:00:00+01:00"],
        ),
        (
            "2026-11-15T12:00:00+00:00",
            "today",
            ["2026-11-15T00:00:00+01:00", "2026-11-16T00:00:00+01:00"],
        ),
    ],
)
async def test_calendar_date_presets_resolve_in_deliverable_timezone(
    runtime, tmp_path, now, preset, expected
) -> None:
    request = job(
        tmp_path,
        {
            "timezone": "Europe/Prague",
            "params": {
                "period": {"type": "date_range", "default": "last_7_days", "max_span_days": 366}
            },
            "blocks": [],
        },
    )
    request["now"] = now
    request["params"] = {"period": preset}

    result = await runtime.evaluate(request)

    assert result["params"]["period"] == expected


def test_date_range_definitions_reject_unknown_or_oversized_presets() -> None:
    from pydantic import ValidationError

    from cognis.models.rich_data import PARAMETER_ADAPTER

    definition = {"type": "date_range", "default": "this_month", "max_span_days": 31}
    assert PARAMETER_ADAPTER.validate_python(
        {**definition, "presets": ["this_week", "this_month", "last_30_days"]}
    )
    with pytest.raises(ValidationError, match="unknown date range preset 'all_time'"):
        PARAMETER_ADAPTER.validate_python({**definition, "presets": ["all_time"]})
    with pytest.raises(ValidationError, match="'this_year' exceeds max_span_days"):
        PARAMETER_ADAPTER.validate_python({**definition, "default": "this_year"})


@pytest.mark.parametrize("format", ["csv", "json", "ndjson", "parquet", "duckdb", "sqlite"])
async def test_all_readonly_formats_through_runtime(
    tmp_path, format, monkeypatch, duckdb_sqlite_extension
) -> None:
    import sqlite3

    import duckdb

    monkeypatch.setenv("COGNIS_DUCKDB_EXTENSION_DIRECTORY", str(duckdb_sqlite_extension))
    path = tmp_path / ("source." + format)
    table = "history"
    if format == "sqlite":
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE purchases(grams INTEGER)")
            connection.execute("INSERT INTO purchases VALUES(250),(500)")
        connection.close()
        table = "history.purchases"
    elif format == "duckdb":
        with duckdb.connect(str(path)) as connection:
            connection.execute(
                "CREATE TABLE purchases AS SELECT * FROM (VALUES (250), (500)) t(grams)"
            )
        table = "history.purchases"
    else:
        with duckdb.connect(config={"threads": "1"}) as connection:
            output = {
                "csv": "FORMAT CSV, HEADER true",
                "json": "FORMAT JSON, ARRAY true",
                "ndjson": "FORMAT JSON",
                "parquet": "FORMAT PARQUET",
            }[format]
            connection.execute(
                f"COPY (SELECT * FROM (VALUES (250), (500)) t(grams)) TO '{path}' ({output})"
            )
    request = job(
        tmp_path,
        {
            "blocks": [
                {
                    "type": "metric",
                    "label": "Grams",
                    "value": {"query": f"SELECT sum(grams) AS value FROM {table}"},
                }
            ],
        },
    )
    request["sources"] = {"history": {"path": str(path), "format": format}}
    runtime = EvaluationRuntime(workers=1, timeout=10)
    try:
        response = await runtime.evaluate(request)
        assert response["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    finally:
        await runtime.close()


async def test_find_strings_searches_every_value_of_every_table(runtime, tmp_path) -> None:
    # The purpose check of a delete: which IDs a document's data actually holds.
    people = tmp_path / "people.json"
    people.write_text(
        json.dumps(
            [
                {"name": "Ann", "photo": "art_shown_photo"},
                {
                    "name": "Bob",
                    "photos": ["art_listed", "art_other"],
                    "meta": {"icon": "art_nested"},
                },
            ]
        )
    )
    orders = tmp_path / "orders.csv"
    orders.write_text("id,scan\n1,art_scanned\n")
    result = await runtime.evaluate(
        {
            "operation": "find_strings",
            "sources": {
                "people": {"path": str(people), "format": "json"},
                "orders": {"path": str(orders), "format": "csv"},
            },
            "needles": ["art_shown_photo", "art_listed", "art_nested", "art_scanned", "art_unused"],
            "directory": str(tmp_path),
        }
    )
    assert result == {"found": ["art_listed", "art_nested", "art_scanned", "art_shown_photo"]}


async def test_page_job_evaluates_that_page_and_the_document_header(runtime, tmp_path) -> None:
    def metric(label: str) -> dict:
        return {"type": "metric", "label": label, "value": {"bind": "{{ 1 }}"}}

    request = job(
        tmp_path,
        {
            "pages": [
                {"id": "one", "title": "One", "blocks": [metric("Header"), metric("First")]},
                {"id": "two", "title": "Two", "blocks": [metric("Second")]},
                {"id": "three", "title": "Three", "blocks": [metric("Third")]},
            ]
        },
    )
    page_two = await runtime.evaluate({**request, "page": "two"})
    assert sorted(page_two["blocks"]) == ["$.pages[1].blocks[0]"]
    whole = await runtime.evaluate(request)
    assert sorted(whole["blocks"]) == [
        "$.pages[0].blocks[0]",
        "$.pages[0].blocks[1]",
        "$.pages[1].blocks[0]",
        "$.pages[2].blocks[0]",
    ]
    # A leading title heads every page in the viewer, so later pages evaluate it too.
    request["payload"]["pages"][0]["blocks"][0] = {
        "type": "markdown",
        "content": {"bind": "# Ledger {{ 2 }}"},
    }
    with_header = await runtime.evaluate({**request, "page": "three"})
    assert sorted(with_header["blocks"]) == ["$.pages[0].blocks[0]", "$.pages[2].blocks[0]"]
    assert with_header["blocks"]["$.pages[0].blocks[0]"]["fields"]["content"] == "# Ledger 2"


async def test_document_result_may_hold_a_page_result_budget_per_page(runtime, tmp_path) -> None:
    # About 1.2 MB per page: each page fits the 2 MB page budget, the document does not.
    def table(rows: int) -> dict:
        query = f"SELECT range AS id, repeat('x', 1000) AS note FROM range({rows})"
        return {"type": "table", "rows": {"query": query}}

    pages = [
        {"id": f"p{index}", "title": f"P{index}", "blocks": [table(1200)]} for index in range(3)
    ]
    request = job(tmp_path, {"pages": pages})
    request["operation"] = "evaluate"

    whole = await runtime.evaluate(request)
    assert [len(block["fields"]["rows"]) for block in whole["blocks"].values()] == [1200] * 3
    page = await runtime.evaluate({**request, "page": "p1"})
    assert list(page["blocks"]) == ["$.pages[1].blocks[0]"]
    # A page job above the page budget fails.
    pages[1]["blocks"] = [table(2500)]
    with pytest.raises(EvaluationError, match="evaluation_output_limit"):
        await runtime.evaluate({**request, "page": "p1"})


async def test_document_deadline_replaces_the_viewer_default(tmp_path) -> None:
    # A viewer page keeps the short default; exports pass the document deadline.
    runtime = EvaluationRuntime(workers=1, timeout=0.01)
    request = job(
        tmp_path, {"blocks": [{"type": "metric", "label": "Seven", "value": {"bind": "{{ 7 }}"}}]}
    )
    try:
        with pytest.raises(EvaluationError, match="timeout"):
            await runtime.evaluate(request)
        result = await runtime.evaluate(request, timeout=60)
        assert result["blocks"]["$.blocks[0]"]["fields"]["value"] == 7
    finally:
        await runtime.close()


async def test_million_row_parquet_aggregation_within_runtime_limits(tmp_path) -> None:
    import duckdb

    path = tmp_path / "million.parquet"
    with duckdb.connect(config={"threads": "1"}) as connection:
        connection.execute(
            f"COPY (SELECT range AS id FROM range(1000000)) TO '{path}' (FORMAT PARQUET)"
        )
    request = job(
        tmp_path,
        {
            "blocks": [
                {
                    "type": "metric",
                    "label": "Total",
                    "value": {"query": "SELECT sum(id) AS value FROM history"},
                }
            ],
        },
    )
    request["sources"] = {"history": {"path": str(path), "format": "parquet"}}
    runtime = EvaluationRuntime()
    try:
        response = await runtime.evaluate(request)
        assert response["blocks"]["$.blocks[0]"]["fields"]["value"] == 499_999_500_000
    finally:
        await runtime.close()
