"""Public data API and isolated runtime behavior."""

from __future__ import annotations

import asyncio
import json
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from cognis.api.routes import deliverables
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.cluster_signals import ClusterSignalKind
from cognis.core.deliverable_authoring import resolve_deliverable_authoring
from cognis.core.deliverable_writes import write_deliverable_document
from cognis.core.document_watches import DocumentWatches
from cognis.core.evaluation_runtime import EvaluationError, EvaluationRuntime
from cognis.core.events import Event, EventBus, EventType
from cognis.core.lineage_events import LineageEvents
from cognis.core.rich_data import RichDataService
from cognis.store.queries import create_conversation


def _invalidation(kind: ClusterSignalKind, lineage_id: str | None = None) -> Event:
    return Event(
        type=EventType.CLUSTER_SCOPE_INVALIDATED,
        data={
            "kind": kind,
            "scope": {"lineage_id": lineage_id} if lineage_id else {},
            "revision": "test",
        },
    )


@pytest.fixture
async def dashboard(task_continuation_db, monkeypatch, request):
    factory = task_continuation_db
    runtime = EvaluationRuntime()
    bus = EventBus()
    publisher = LineageEvents(bus, "rich-data-test")
    service = RichDataService(factory, factory.artifact_store, runtime)
    factory.configure(info={"rich_data_service": service, "lineage_events": publisher})
    actor = ContentActor("owner@example.com", "agent-owner", "conv-rich-data", None)
    async with factory() as session:
        await create_conversation(
            session,
            actor.user_email,
            actor.agent_id,
            "agent_direct",
            conversation_id=actor.conversation_id,
        )
        await session.commit()
    source, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"stock":750}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    definitions = {"factor": {"type": "number", "min": 1, "max": 2, "default": 1}}
    if getattr(request, "param", None) == "page-defaults":
        definitions["period"] = {
            "type": "date_range",
            "default": "last_90_days",
            "max_span_days": 366,
        }
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Coffee",
                "params": definitions,
                "data_sources": {"state": {"artifact": source.artifact_id}},
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Stock",
                        "value": {"query": "SELECT stock * $factor AS value FROM state"},
                    }
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="coffee",
        step_run_id=None,
        authoring=authoring,
    )
    app = FastAPI()
    app.include_router(deliverables.router)
    app.state.session_factory = factory
    app.state.artifact_store = factory.artifact_store
    app.state.document_watches = DocumentWatches(factory, bus, factory.artifact_store)
    app.state.event_bus = bus
    app.state.current_user = SimpleNamespace(email=actor.user_email, role="user")
    await publisher.close()
    monkeypatch.setattr(
        deliverables,
        "require_current_user",
        lambda request: request.app.state.current_user,
    )
    monkeypatch.setattr(
        "cognis.api.common.require_current_user", lambda request: request.app.state.current_user
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield client, factory, actor, source, row, service
    finally:
        await app.state.document_watches.close()
        await publisher.close()
        await runtime.close()


async def test_details_owner_follows_revision_and_reports_actual_error(dashboard) -> None:
    client, factory, actor, source, row, _ = dashboard
    url = f"/api/v1/deliverables/{row.deliverable_id}/details"
    first = await client.get(url, params={"include_source": "true"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["data"][0]["filename"] == "state.json"
    assert body["data"][0]["revision"] == 1
    assert body["data"][0]["pinned"] is False
    assert json.loads(body["source"])["data_sources"]["state"]["artifact"] == source.artifact_id
    assert body["size_bytes"] == len(
        json.dumps(row.rich_payload, ensure_ascii=False, separators=(",", ":")).encode()
    )
    revised, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"renamed":500}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    failed = (await client.get(url)).json()
    assert failed["data"][0]["artifact_id"] == revised.artifact_id
    assert failed["data"][0]["revision"] == 2
    assert "stock" in failed["errors"]["$.blocks[0]"]
    assert any(
        "BinderException" in message and "stock" in message for message in failed["errors"].values()
    ), failed["errors"]
    ordinary = (await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")).json()
    assert "diagnostic" not in ordinary["blocks"]["$.blocks[0]"]


@pytest.mark.parametrize("permission", ["viewer", "member"])
@pytest.mark.parametrize("artifact_access", [False, True])
async def test_details_project_reader_artifact_and_source_authority(
    dashboard, permission, artifact_access
) -> None:
    from cognis.store.models import (
        DeliverableRow,
        ProjectAgentRow,
        ProjectGrantRow,
        ProjectRow,
        User,
    )
    from cognis.store.queries import get_artifact_record

    client, factory, actor, source, row, _ = dashboard
    member = "member@example.com"
    async with factory() as session:
        session.add(User(email=member, name="Member", role="user", is_active=True))
        session.add(
            ProjectRow(project_id="details-project", owner_email=actor.user_email, name="Details")
        )
        await session.flush()
        session.add(
            ProjectAgentRow(
                project_id="details-project",
                agent_id=actor.agent_id,
                added_by=actor.user_email,
                shared_with_members=True,
            )
        )
        session.add(
            ProjectGrantRow(
                grant_id="details-grant",
                project_id="details-project",
                grantee_user_email=member,
                permission=permission,
                granted_by=actor.user_email,
            )
        )
        document = await session.get(DeliverableRow, row.deliverable_id)
        document.project_id = "details-project"
        row.rich_payload = {
            **row.rich_payload,
            "media_manifest": {
                "image": {
                    "artifact_ref": source.artifact_id,
                    "mime_type": "image/png",
                    "filename": "private-image.png",
                    "sha256": "private-content-digest",
                    "size_bytes": 2000,
                    "width": 100,
                    "height": 100,
                }
            },
        }
        if artifact_access:
            record = await get_artifact_record(session, source.artifact_id)
            record.project_id = "details-project"
        await session.commit()
    client._transport.app.state.current_user.email = member
    revised, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"renamed":500}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    response = await client.get(
        f"/api/v1/deliverables/{row.deliverable_id}/details?include_source=true"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["can_view_source"] is (permission == "member")
    assert bool(body["errors"]) is artifact_access
    if artifact_access:
        assert body["data"][0]["artifact_id"] == revised.artifact_id
        assert body["data"][0]["filename"] == "state.json"
    else:
        assert source.artifact_id not in response.text
        assert body["data"][0]["filename"] is None
        assert body["data"][0]["revision"] is None
        assert "private-image.png" not in response.text
        assert "private-content-digest" not in response.text
    assert (body["source"] is not None) is (permission == "member")
    assert body["data"][0]["name"] == "state"
    from cognis.core.rich_details import rich_details

    row.project_id = "details-project"
    async with factory() as session:
        insight = await rich_details(session, row, viewer_email=member, include_source=True)
    if not artifact_access:
        assert source.artifact_id not in insight.model_dump_json()
        assert "private-image.png" not in insight.model_dump_json()
        assert "private-content-digest" not in insight.model_dump_json()


@pytest.mark.parametrize("logged_in", [False, True])
async def test_details_share_never_exposes_artifact_or_source(dashboard, logged_in) -> None:
    import time

    from cognis.core.deliverable_links import _sign_share_token

    client, _, _, source, row, _ = dashboard
    if not logged_in:
        client._transport.app.state.current_user.email = "unrelated@example.com"
    token = _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 60)
    response = await client.get(f"/api/v1/deliverables/share/{token}/details?include_source=true")
    assert response.status_code == 200, response.text
    assert source.artifact_id not in response.text
    assert "state.json" not in response.text
    assert response.json()["source"] is None
    assert response.json()["can_view_source"] is False
    assert response.json()["data"][0]["name"] == "state"
    assert response.json()["data"][0]["format"] == "application/json"


async def test_api_follows_sources_without_deliverable_revision(dashboard) -> None:
    client, factory, actor, source, row, service = dashboard
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"
    first = await client.get(url)
    assert first.status_code == 200, first.text
    assert first.json()["default_params"] == {"factor": 1}
    assert first.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    assert (
        await client.get(url, headers={"If-None-Match": first.headers["etag"]})
    ).status_code == 304
    await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"stock":500}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    second = await client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 200
    assert second.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 500
    assert second.json()["deliverable_id"] == row.deliverable_id


async def test_api_returns_saved_defaults_independently_of_current_filters(dashboard) -> None:
    client, _, _, _, row, _ = dashboard
    response = await client.get(
        f"/api/v1/deliverables/{row.deliverable_id}/data",
        params={"params": json.dumps({"factor": 2})},
    )
    assert response.status_code == 200
    assert response.json()["params"] == {"factor": 2}
    assert response.json()["default_params"] == {"factor": 1}


async def _paged_dashboard(factory, actor, source):
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Pages",
                "params": {"factor": {"type": "number", "min": 1, "max": 2, "default": 1}},
                "data_sources": {"state": {"artifact": source.artifact_id}},
                "pages": [
                    {
                        "id": "overview",
                        "title": "Overview",
                        "blocks": [
                            {
                                "type": "markdown",
                                "content": {"bind": "# Stock {{ data.state.stock }}"},
                            },
                            {
                                "type": "metric",
                                "label": "Stock",
                                "value": {"query": "SELECT stock * $factor AS value FROM state"},
                            },
                        ],
                    },
                    {
                        "id": "detail",
                        "title": "Detail",
                        "blocks": [
                            {
                                "type": "metric",
                                "label": "Double",
                                "value": {
                                    "query": "SELECT stock * 2 * $factor AS value FROM state"
                                },
                            }
                        ],
                    },
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    return await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="pages",
        step_run_id=None,
        authoring=authoring,
    )


async def test_api_evaluates_one_page_with_its_header_and_shared_params(dashboard) -> None:
    import time

    from cognis.core.deliverable_links import _sign_share_token

    client, factory, actor, source, _row, _service = dashboard
    row = await _paged_dashboard(factory, actor, source)
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"
    params = json.dumps({"factor": 2})

    detail = await client.get(url, params={"params": params, "page": "detail"})
    assert detail.status_code == 200, detail.text
    # A later page also gets the document header the viewer shows above it.
    assert detail.json()["blocks"].keys() == {"$.pages[0].blocks[0]", "$.pages[1].blocks[0]"}
    assert detail.json()["blocks"]["$.pages[0].blocks[0]"]["fields"]["content"] == "# Stock 750"
    assert detail.json()["blocks"]["$.pages[1].blocks[0]"]["fields"]["value"] == 3000
    assert detail.json()["params"] == {"factor": 2}

    # The same params on another page evaluate that page, not the cached first one.
    overview = await client.get(url, params={"params": params, "page": "overview"})
    assert overview.json()["blocks"].keys() == {"$.pages[0].blocks[0]", "$.pages[0].blocks[1]"}
    assert overview.json()["blocks"]["$.pages[0].blocks[1]"]["fields"]["value"] == 1500
    assert overview.json()["params"] == {"factor": 2}
    revalidated = await client.get(
        url,
        params={"params": params, "page": "overview"},
        headers={"If-None-Match": detail.headers["etag"]},
    )
    assert revalidated.status_code == 200

    whole = await client.get(url, params={"params": params})
    assert whole.json()["blocks"].keys() == {
        "$.pages[0].blocks[0]",
        "$.pages[0].blocks[1]",
        "$.pages[1].blocks[0]",
    }
    unknown = await client.get(url, params={"params": params, "page": "missing"})
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["code"] == "invalid_page"

    token = _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 60)
    shared = await client.get(
        f"/api/v1/deliverables/share/{token}/data", params={"params": params, "page": "detail"}
    )
    assert shared.status_code == 200, shared.text
    assert shared.json()["blocks"].keys() == {"$.pages[0].blocks[0]", "$.pages[1].blocks[0]"}


async def test_api_series_colors_cover_every_page_and_ignore_params(dashboard) -> None:
    import re

    from bs4 import BeautifulSoup

    client, factory, actor, source, _row, _service = dashboard

    def chart(series: object) -> dict:
        return {
            "type": "chart",
            "spec_version": "cognis.chart.v1",
            "chart_type": "bar",
            "x_axis": {"type": "category"},
            "series": series,
        }

    queried = (
        "SELECT 'Nájem' AS series, 'Jan' AS x, stock * $factor AS y FROM state "
        "UNION ALL SELECT 'Cesty' AS series, 'Jan' AS x, stock AS y FROM state"
    )
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Výdaje",
                "params": {"factor": {"type": "number", "min": 1, "max": 2, "default": 1}},
                "data_sources": {"state": {"artifact": source.artifact_id}},
                "chart_colors": {"Jídlo": "cyan"},
                "pages": [
                    {
                        "id": "overview",
                        "title": "Přehled",
                        "blocks": [chart({"query": queried})],
                    },
                    {
                        "id": "detail",
                        "title": "Detail",
                        "blocks": [
                            chart(
                                [
                                    {"id": name, "label": name, "points": [{"x": "Jan", "y": 1}]}
                                    for name in ("Jídlo", "Nájem", "Energie")
                                ]
                            )
                        ],
                    },
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="colors",
        step_run_id=None,
        authoring=authoring,
    )
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"

    overview = await client.get(url, params={"page": "overview"})
    assert overview.status_code == 200, overview.text
    colors = overview.json()["series_colors"]
    assert colors["jidlo"] == "cyan"
    slots = {key: value for key, value in colors.items() if key != "jidlo"}
    assert slots.keys() == {"najem", "energie", "cesty"}
    assert len(set(slots.values())) == 3
    # The literal series of the other page take the same slots whichever page is open.
    detail = await client.get(url, params={"page": "detail", "params": json.dumps({"factor": 2})})
    assert {key: detail.json()["series_colors"][key] for key in ("jidlo", "najem", "energie")} == {
        key: colors[key] for key in ("jidlo", "najem", "energie")
    }
    doubled = await client.get(
        url, params={"page": "overview", "params": json.dumps({"factor": 2})}
    )
    assert doubled.json()["series_colors"] == colors

    # The static export colours "Nájem" alike in the queried and the literal chart.
    export = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/view")
    assert export.status_code == 200
    fills = []
    for svg in BeautifulSoup(export.text, "html.parser").select("svg.chart-svg"):
        labels = [item.get_text(" ", strip=True) for item in svg.select(".chart-legend-item")]
        stops = [
            gradient.select_one("stop")["stop-color"] for gradient in svg.select("linearGradient")
        ]
        fills.append(dict(zip(labels, stops, strict=True)))
    assert len(fills) == 2
    assert fills[0]["Nájem"] == fills[1]["Nájem"]
    assert fills[0]["Cesty"] != fills[0]["Nájem"]
    assert re.fullmatch(r"#[0-9a-f]{6}", fills[1]["Jídlo"])


async def test_api_stale_is_not_304_and_access_loss_removes_data(dashboard) -> None:
    client, factory, actor, source, row, service = dashboard
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"
    first = await client.get(url)
    broken, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"renamed":500}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    stale = await client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert stale.status_code == 200
    assert stale.json()["blocks"]["$.blocks[0]"]["status"] == "stale"
    assert stale.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    from cognis.store.queries import get_artifact_record

    async with factory() as session:
        record = await get_artifact_record(session, broken.artifact_id)
        record.status = "deleted"
        await session.commit()
    denied = await client.get(url)
    assert denied.json()["blocks"]["$.blocks[0]"]["status"] == "unavailable"
    assert denied.json()["blocks"]["$.blocks[0]"]["fields"] == {}


async def test_malformed_source_keeps_only_same_selection_last_good(dashboard) -> None:
    client, factory, actor, source, row, _service = dashboard
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"
    initial = await client.get(url)
    await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"stock":',
        filename="state.json",
        mime_type="application/octet-stream",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    stale = await client.get(url, headers={"If-None-Match": initial.headers["etag"]})
    assert stale.status_code == 200
    assert stale.json()["blocks"]["$.blocks[0]"]["status"] == "stale"
    assert stale.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    different = await client.get(url, params={"params": json.dumps({"factor": 2})})
    assert different.json()["blocks"]["$.blocks[0]"]["status"] == "failed"
    assert different.json()["blocks"]["$.blocks[0]"]["fields"] == {}


@pytest.mark.parametrize("choices", ["not a list", list(range(2001))])
async def test_failed_source_options_preserve_only_same_selection_last_good(
    dashboard, choices
) -> None:
    client, factory, actor, source, _row, _service = dashboard
    current, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"stock":750,"choices":["A","B"]}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Source choices",
                "params": {
                    "coffee": {
                        "type": "enum",
                        "multiple": True,
                        "default": ["A"],
                        "options": {"bind": "{{ data.state.choices }}"},
                    }
                },
                "data_sources": {"state": {"artifact": source.artifact_id}},
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Stock",
                        "value": {"bind": "{{ data.state.stock }}"},
                    }
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="source-options",
        step_run_id=None,
        authoring=authoring,
    )
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"
    initial = await client.get(url)
    assert initial.status_code == 200, initial.text
    assert initial.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    invalid = await client.get(url, params={"params": json.dumps({"coffee": {}})})
    assert invalid.status_code == 422
    await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=json.dumps({"stock": 500, "choices": choices}).encode(),
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=current.artifact_id,
    )
    stale = await client.get(url, headers={"If-None-Match": initial.headers["etag"]})
    assert stale.status_code == 200, stale.text
    assert stale.json()["params"] == {"coffee": ["A"]}
    assert stale.json()["blocks"]["$.blocks[0]"]["status"] == "stale"
    assert stale.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    different = await client.get(url, params={"params": json.dumps({"coffee": ["B"]})})
    assert different.status_code == 200, different.text
    assert different.json()["blocks"]["$.blocks[0]"]["status"] == "failed"
    assert different.json()["blocks"]["$.blocks[0]"]["fields"] == {}


async def test_artifact_query_tool_binds_values_and_uses_the_same_lockdown(dashboard) -> None:
    from cognis.tools.builtin.artifact_tools import handle_artifact_tool

    _client, factory, actor, state, _row, _service = dashboard
    source, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b"stock\n750\n",
        filename="stock.csv",
        mime_type="text/csv",
        kind="file",
        purpose="artifact_write",
    )
    context = {
        "llm": None,
        "artifact_store": factory.artifact_store,
        "session_factory": factory,
        "user_email": actor.user_email,
        "owner_email": actor.user_email,
        "runtime_metadata": {"agent_id": actor.agent_id, "conversation_id": actor.conversation_id},
    }
    text = "'; COPY data TO '/tmp/not-a-query'; --"
    response = await handle_artifact_tool(
        "artifact_read",
        {
            "artifact_id": source.artifact_id,
            "query": "SELECT CAST(stock AS INTEGER) * $factor AS grams, $text AS text FROM data",
            "params": {"factor": 2, "text": text},
        },
        **context,
    )
    assert not response.is_error, response.output
    assert json.loads(response.output)["rows"] == [{"grams": 1500, "text": text}]
    denied = await handle_artifact_tool(
        "artifact_read",
        {"artifact_id": source.artifact_id, "query": "SELECT * FROM read_csv('/etc/passwd')"},
        **context,
    )
    assert denied.is_error
    assert json.loads(denied.output)["code"] == "sql_invalid_statement"
    assert json.loads(denied.output)["error_class"] == "PermissionException"
    assert "passwd" not in denied.output
    unknown = await handle_artifact_tool(
        "artifact_read",
        {"artifact_id": source.artifact_id, "query": "SELECT grams FROM data"},
        **context,
    )
    assert unknown.is_error
    details = json.loads(unknown.output)
    assert (details["code"], details["error_class"], details["statement_index"]) == (
        "sql_invalid_statement",
        "BinderException",
        0,
    )
    assert 'Referenced column "grams" not found in FROM clause!' in details["message"]
    unsupported = await handle_artifact_tool(
        "artifact_read",
        {"artifact_id": state.artifact_id, "query": "SELECT stock FROM data"},
        **context,
    )
    assert unsupported.is_error
    assert json.loads(unsupported.output)["code"] == "sql_json_not_tabular"


async def test_data_sql_publishes_all_changed_revisions_once(dashboard) -> None:
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolCall
    from cognis.store.queries import get_artifact_record
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.registry import RegisteredTool, ToolRegistry

    client, factory, actor, _state, _row, _service = dashboard
    store = factory.artifact_store
    sources = {}
    emitted: list[str] = []
    publisher = factory.kw["info"]["lineage_events"]

    async def record_lineage(event: Event) -> None:
        if event.data["kind"] == ClusterSignalKind.LINEAGE_CHANGED:
            emitted.append(event.data["revision"])

    publisher.bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, record_lineage)
    original_json = [
        {"sku": "002", "qty": None, "nested": {"literal": ["007", False]}},
        {"sku": "009"},
    ]
    for alias, filename, mime, content in (
        ("a", "a.csv", "text/csv", b"sku,qty\n001,10\n"),
        ("b", "b.json", "application/json", json.dumps(original_json).encode()),
    ):
        row, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=actor,
            content=content,
            filename=filename,
            mime_type=mime,
            kind="file",
            purpose="artifact_write",
        )
        sources[alias] = row.artifact_id

    router = ToolRouter(guardrails=SimpleNamespace(), artifact_store=store, session_factory=factory)
    agent = AgentDefinition(
        agent_id=actor.agent_id,
        owner_email=actor.user_email,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id="sql-acceptance-session",
        conversation_id=actor.conversation_id,
        user_email=actor.user_email,
        agent_id=actor.agent_id,
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))

    async def run(call_id, **arguments):
        result = await router.execute(
            ToolCall(name="data_sql", call_id=call_id, arguments=arguments),
            session,
            agent,
            registry,
            executor=None,
        )
        return result, json.loads((result.metadata or {}).get("_raw_output", result.output))

    args = {
        "sql": [
            "UPDATE a SET qty = $qty;",
            "INSERT INTO b (sku, qty) VALUES (to_json('003'), to_json(5));",
        ],
        "params": {"qty": "007"},
        "sources": sources,
    }
    preview, _ = await run("sql-preview", **args)
    assert not preview.is_error, preview.output
    read, value = await run("sql-read", sources=sources, sql="SELECT * FROM a")
    assert not read.is_error and value["rows"] == [{"sku": "001", "qty": "10"}]
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Stock",
                "data_sources": {"stock": {"artifact": sources["a"]}},
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Stock",
                        "value": {"query": "SELECT CAST(qty AS INTEGER) AS value FROM stock"},
                    }
                ],
            },
        },
        session_factory=factory,
        artifact_store=store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    watched = await write_deliverable_document(
        session_factory=factory,
        artifact_store=store,
        actor=actor,
        turn_id="stock-dashboard",
        step_run_id=None,
        authoring=authoring,
    )
    watches = client._transport.app.state.document_watches
    view = _HeldView(factory, watched)
    initial = await view.start(watches, "sql-source")
    assert initial["heads"][sources["a"]] == sources["a"]
    try:
        published, value = await run("sql-publication", **args, commit="Adjust stock")
        assert not published.is_error, published.output
        revisions = value["revisions"]
        notification = await asyncio.wait_for(view.messages.get(), 2)
        assert notification["heads"][sources["a"]] == revisions["a"]["artifact_id"]
        response = await client.get(f"/api/v1/deliverables/{watched.deliverable_id}/data")
        assert response.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 7
    finally:
        watches.unwatch("sql-source")
    assert {key: item["revision"] for key, item in revisions.items()} == {"a": 2, "b": 2}
    retried, replay = await run("sql-publication", **args, commit="Adjust stock")
    assert not retried.is_error and replay["revisions"] == revisions
    await publisher.close()
    assert sorted(ref for ref in emitted if ref in sources.values()) == sorted(sources.values())
    published_refs = [item["artifact_id"] for item in revisions.values()]
    assert sorted(ref for ref in emitted if ref in published_refs) == sorted(published_refs)
    blocked, error = await run(
        "sql-conflicting-call", **args, commit="Adjust stock", expected=sources
    )
    assert blocked.is_error and error["code"] == "conflict"
    assert error["heads"] == {alias: item["artifact_id"] for alias, item in revisions.items()}
    rebased, next_value = await run(
        "sql-rebased-call", **args, commit="Adjust stock", expected=sources, rebase=True
    )
    assert not rebased.is_error, rebased.output
    assert next_value["revisions"]["b"]["revision"] == 3
    revised_sources = {alias: item["artifact_id"] for alias, item in revisions.items()}
    unchanged, value = await run("sql-read-fresh", sources=revised_sources, sql="SELECT * FROM a")
    assert not unchanged.is_error and value["rows"] == [{"sku": "001", "qty": "007"}]
    async with factory() as db:
        json_row = await get_artifact_record(db, revised_sources["b"])
    assert json_row is not None
    content, _ = await store.async_load(json_row.namespace, json_row.object_id, json_row.filename)
    assert json.loads(content) == [*original_json, {"sku": "003", "qty": 5}]

    empty = {
        "sources": revised_sources,
        "sql": "DELETE FROM a WHERE false",
        "commit": "No change",
        "rebase": True,
    }
    error, value = await run("sql-unchanged", **empty)
    assert not error.is_error and value == {"revisions": {}}
    advanced, value = await run(
        "sql-advance",
        sources=revised_sources,
        sql="INSERT INTO a VALUES ('9', '9')",
        commit="Advance",
        rebase=True,
    )
    assert not advanced.is_error and value["revisions"]["a"]["revision"] == 4
    retry, value = await run("sql-unchanged", **empty)
    assert not retry.is_error and value == {"revisions": {}}
    mismatch, value = await run("sql-unchanged", **{**empty, "sql": "DELETE FROM a"})
    assert mismatch.is_error and value["code"] == "sql_retry_mismatch"


async def test_html_fallback_and_exports_evaluate_current_source(
    dashboard, standalone_ui_build
) -> None:
    import html
    import re
    import time
    from io import BytesIO

    from pypdf import PdfReader

    from cognis.core.deliverable_links import _sign_share_token

    client, factory, actor, source, row, _service = dashboard
    await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"stock":450}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    public = _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 60)
    parameters = {"params": json.dumps({"factor": 2})}
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data", params=parameters)
    assert data.status_code == 200, data.text
    assert data.json()["params"] == {"factor": 2}
    assert data.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 900
    for path in [
        f"/api/v1/deliverables/{row.deliverable_id}/view",
        f"/api/v1/deliverables/share/{public}/view",
        f"/api/v1/deliverables/{row.deliverable_id}/download.html",
    ]:
        response = await client.get(path, params=parameters)
        assert response.status_code == 200, response.text[:200]
        bootstrap = re.search(
            r'<template id="cognis-deliverable-payload"[^>]*>(.*?)</template>',
            response.text,
            re.DOTALL,
        )
        if bootstrap:
            definition = json.loads(html.unescape(bootstrap.group(1)))
            assert definition["payload"]["blocks"][0]["value"] == 900
        else:
            assert re.search(r">\s*900\s*<", response.text)
    pdf = await client.get(
        f"/api/v1/deliverables/{row.deliverable_id}/download.pdf", params=parameters
    )
    assert pdf.status_code == 200
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf.content)).pages)
    assert re.search(r"\b900\b", text), text
    assert not re.search(r"\b450\b", text), text


async def test_a_bound_video_follows_its_param_and_exports_link_to_it(
    dashboard, standalone_ui_build
) -> None:
    client, factory, actor, _source, _row, _service = dashboard
    calendar, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=json.dumps(
            {
                "days": [
                    {"day": 1, "video_id": "dQw4w9WgXcQ", "note": "Washed Kenya"},
                    {"day": 2, "video_id": "https://vimeo.com/76979871", "note": None},
                    {"day": 3, "video_id": "", "note": "Rest day"},
                ]
            }
        ).encode(),
        filename="calendar.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )

    def selected(field: str) -> str:
        days = "data.cal.days | selectattr('day', 'equalto', params.day)"
        return f"{{{{ ({days} | map(attribute='{field}') | list + [none]) | first }}}}"

    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Advent",
                "params": {"day": {"type": "number", "min": 1, "max": 24, "default": 3}},
                "data_sources": {"cal": {"artifact": calendar.artifact_id}},
                "blocks": [
                    {
                        "type": "video",
                        "title": "Video of the day",
                        "video": {"bind": selected("video_id")},
                        "caption": {"bind": selected("note")},
                        "start": 12,
                    }
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="advent",
        step_run_id=None,
        authoring=authoring,
    )
    url = f"/api/v1/deliverables/{row.deliverable_id}/data"

    async def video(day: int) -> dict:
        response = await client.get(url, params={"params": json.dumps({"day": day})})
        assert response.status_code == 200, response.text
        return response.json()["blocks"]["$.blocks[0]"]

    first = await video(1)
    assert first["status"] == "fresh"
    assert first["fields"] == {"video": "dQw4w9WgXcQ", "caption": "Washed Kenya"}
    # A missing caption does not empty the block; the video decides.
    second = await video(2)
    assert second["status"] == "fresh"
    assert second["fields"]["video"] == "https://vimeo.com/76979871"
    # A blank video, and a day without an entry, are no video: the block stays (with its
    # title and caption) and shows its own quiet note, not a generic data error.
    for day in (3, 24):
        empty = await video(day)
        assert empty["status"] == "fresh", empty
        assert empty["fields"]["video"] is None
        assert empty["error"] is None

    # Exports evaluate the saved default day 3, which has no video.
    markdown = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/download.md")
    assert markdown.status_code == 200, markdown.text
    assert "Video of the day" in markdown.text
    assert "No video." in markdown.text
    assert "Rest day" in markdown.text
    assert "No data for this selection" not in markdown.text
    # The single-file copy carries the video the chosen day evaluated to.
    page = await client.get(
        f"/api/v1/deliverables/{row.deliverable_id}/download.html",
        params={"params": json.dumps({"day": 2})},
    )
    assert page.status_code == 200
    assert "76979871" in page.text


@pytest.fixture
def live_app_build(tmp_path, monkeypatch):
    """A minimal live app build: one script, one stylesheet and placeholder engine files."""
    import gzip

    build = tmp_path / "standalone-build"
    live = build / "live"
    for directory in (build / ".vite", live / ".vite", live / "assets", live / "engine"):
        directory.mkdir(parents=True)
    (live / "assets" / "standalone-Live0001.js").write_text("void 0;", encoding="utf-8")
    (live / "assets" / "style-Live0001.css").write_text(":root{}", encoding="utf-8")
    (live / ".vite" / "manifest.json").write_text(
        json.dumps(
            {
                "src/standalone.ts": {
                    "file": "assets/standalone-Live0001.js",
                    "isEntry": True,
                    "css": ["assets/style-Live0001.css"],
                }
            }
        ),
        encoding="utf-8",
    )
    for name in ("engine.wasm.gz", "worker.js.gz", "icu.wasm.gz", "json.wasm.gz"):
        (live / "engine" / name).write_bytes(gzip.compress(name.encode()))
    monkeypatch.setattr("cognis.ui_assets.resolve_standalone_build_dir", lambda: build)
    return build


def _live_app(text: str) -> tuple[dict, bytes]:
    import base64
    import gzip
    import html
    import re

    bootstrap = re.search(
        r'<template id="cognis-deliverable-payload" data-offline="true" data-live="true">'
        r"(.*?)</template>",
        text,
        re.DOTALL,
    )
    catalog = re.search(
        r'<script type="application/octet-stream" id="cognis-live-catalog">'
        r"([A-Za-z0-9+/=]+)</script>",
        text,
    )
    assert bootstrap and catalog
    return (
        json.loads(html.unescape(bootstrap.group(1))),
        gzip.decompress(base64.b64decode(catalog.group(1))),
    )


async def test_a_writer_downloads_a_live_app_with_the_sources_and_an_audit_entry(
    dashboard, live_app_build, tmp_path
) -> None:
    import duckdb
    import sqlalchemy as sa

    from cognis.store.models import AuditLog

    client, factory, _actor, source, row, _service = dashboard
    app = client._transport.app
    # The controller's tile upstream (credentials, private host) never enters the file.
    app.state.map_tiles = SimpleNamespace(
        template="https://tiles.example.org/{z}/{x}/{y}.png?key=s"
    )
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")
    assert data.headers["X-Rich-Can-Export-Live"] == "true"

    frozen = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/download-live.html")
    assert frozen.status_code == 200, frozen.text[:300]
    assert "attachment" in frozen.headers["Content-Disposition"]
    assert "'wasm-unsafe-eval'" in frozen.text and "openstreetmap" not in frozen.text
    bootstrap, catalog = _live_app(frozen.text)
    live = bootstrap["live"]
    assert live["frozen"] is True and live["tiles"] is None
    # The browser runs the stored query with the factor parameter against the catalog.
    [(address, plan)] = live["blocks"].items()
    assert plan == {"queries": {"value": ["factor"]}, "binds": [], "depends": ["factor"]}
    assert live["snapshot"]["blocks"][address]["fields"]["value"] == 750
    assert "query" in bootstrap["payload"]["blocks"][0]["value"]
    path = tmp_path / "catalog.duckdb"
    path.write_bytes(catalog)
    connection = duckdb.connect(str(path), read_only=True)
    try:
        assert connection.execute("SELECT stock FROM state").fetchall() == [(750,)]
    finally:
        connection.close()

    running = await client.get(
        f"/api/v1/deliverables/{row.deliverable_id}/download-live.html",
        params={"live_clock": "true", "basemap": "true"},
    )
    assert running.status_code == 200
    live = _live_app(running.text)[0]["live"]
    assert live["frozen"] is False
    assert live["tiles"] == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    assert "img-src data: blob: https://tile.openstreetmap.org;" in running.text
    assert "tiles.example.org" not in running.text
    async with factory() as session:
        audits = (
            await session.scalars(
                sa.select(AuditLog).where(AuditLog.event_type == "deliverable_live_export")
            )
        ).all()
    assert [(audit.user_email, audit.details["deliverable_id"]) for audit in audits] == [
        ("owner@example.com", row.deliverable_id)
    ] * 2
    assert audits[0].details["sources"] == [source.artifact_id]


async def test_a_live_app_is_refused_when_a_source_changes_during_the_export(
    dashboard, live_app_build, monkeypatch
) -> None:
    client, factory, actor, source, row, service = dashboard
    catalog = service.live_catalog

    async def catalog_then_new_revision(document):
        result = await catalog(document)
        await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=b'{"stock":450}',
            filename="state.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=source.artifact_id,
        )
        return result

    monkeypatch.setattr(service, "live_catalog", catalog_then_new_revision)
    response = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/download-live.html")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "live_export_sources_changed"


async def test_a_live_app_never_embeds_last_good_data_of_an_older_revision(
    dashboard, live_app_build
) -> None:
    client, factory, actor, source, row, _service = dashboard
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")
    assert data.json()["blocks"]["$.blocks[0]"]["fields"]["value"] == 750
    # The new revision lacks the queried column: the viewer shows the last good value.
    await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"other":1}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")
    assert data.json()["blocks"]["$.blocks[0]"]["status"] == "stale"
    response = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/download-live.html")
    assert response.status_code == 200
    block = _live_app(response.text)[0]["live"]["snapshot"]["blocks"]["$.blocks[0]"]
    assert (block["status"], block["fields"], block["error"]) == ("failed", {}, "binding_failed")


async def test_a_live_app_never_embeds_last_good_filter_options(dashboard, live_app_build) -> None:
    client, factory, actor, source, _row, _service = dashboard
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Options",
                "params": {
                    "kind": {
                        "type": "enum",
                        "options": {"bind": "{{ [data.state.stock] }}"},
                    }
                },
                "data_sources": {"state": {"artifact": source.artifact_id}},
                "blocks": [{"type": "select", "param": "kind", "title": "Kind"}],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="options",
        step_run_id=None,
        authoring=authoring,
    )
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")
    assert data.json()["options"] == {"kind": [750]}
    # The new revision cannot produce the options: the viewer keeps the last good ones.
    await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'{"other":1}',
        filename="state.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=source.artifact_id,
    )
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")
    assert data.json()["options"] == {"kind": [750]}
    response = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/download-live.html")
    assert response.status_code == 503


async def test_readers_without_write_access_cannot_download_a_live_app(
    dashboard, live_app_build
) -> None:
    from cognis.store.models import DocumentUserGrant, User

    client, factory, actor, _source, row, _service = dashboard
    app = client._transport.app
    url = f"/api/v1/deliverables/{row.deliverable_id}/download-live.html"
    app.state.current_user.role = "viewer"
    denied = await client.get(url)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "live_export_denied"
    async with factory() as session:
        session.add(User(email="reader@example.com", role="user", is_active=True))
        session.add(
            DocumentUserGrant(
                kind="deliverable",
                lineage_id=row.lineage_id or row.deliverable_id,
                principal_email="reader@example.com",
                owner_email=actor.user_email,
            )
        )
        await session.commit()
    app.state.current_user = SimpleNamespace(email="reader@example.com", role="user")
    data = await client.get(f"/api/v1/deliverables/{row.deliverable_id}/data")
    assert data.status_code == 200
    assert data.headers["X-Rich-Can-Export-Live"] == "false"
    assert (await client.get(url)).status_code == 403


async def test_defaults_use_owner_mutation_policy_and_write_a_revision(dashboard) -> None:
    client, factory, actor, _source, row, _service = dashboard
    app = client._transport.app
    url = f"/api/v1/deliverables/{row.deliverable_id}/defaults"
    app.state.current_user.role = "viewer"
    denied = await client.post(url, json={"params": {"factor": 2}})
    assert denied.status_code == 403
    app.state.current_user.role = "user"
    revised = await client.post(url, json={"params": {"factor": 2}})
    assert revised.status_code == 200, revised.text
    assert revised.json()["revision"] == row.revision + 1
    assert revised.json()["rich_payload"]["params"]["factor"]["default"] == 2
    assert revised.json()["lineage_id"] == row.lineage_id


@pytest.mark.parametrize("dashboard", ["page-defaults"], indirect=True)
async def test_saving_one_pages_filters_preserves_other_pages_relative_defaults(dashboard) -> None:
    client, _factory, _actor, _source, row, _service = dashboard
    revised = await client.post(
        f"/api/v1/deliverables/{row.deliverable_id}/defaults",
        json={"params": {"factor": 2}},
    )
    assert revised.status_code == 200, revised.text
    defaults = revised.json()["rich_payload"]["params"]
    assert defaults["factor"]["default"] == 2
    assert defaults["period"]["default"] == "last_90_days"


async def test_watch_registration_reconciles_a_commit_during_its_first_read(dashboard) -> None:
    from cognis.models.rich_data import WatchDocument
    from cognis.store.deliverable_storage import hydrate_deliverable_payload
    from cognis.store.queries import get_deliverable_lineage_head

    client, factory, _actor, _source, row, _service = dashboard
    watches = client._transport.app.state.document_watches
    captured, release = asyncio.Event(), asyncio.Event()
    messages: asyncio.Queue[dict] = asyncio.Queue()
    first = True

    async def resolve():
        nonlocal first
        async with factory() as session:
            head = await get_deliverable_lineage_head(session, row.lineage_id)
        await hydrate_deliverable_payload(head, factory.artifact_store)
        if first:
            first = False
            captured.set()
            await release.wait()
        return head

    async def send(value):
        messages.put_nowait(value)

    registration = asyncio.create_task(
        watches.watch(
            "registration-race",
            WatchDocument(view_id="coffee", deliverable_id=row.deliverable_id, mode="follow"),
            resolve,
            send,
        )
    )
    try:
        await asyncio.wait_for(captured.wait(), 2)
        revised = await client.post(
            f"/api/v1/deliverables/{row.deliverable_id}/defaults",
            json={"params": {"factor": 2}},
        )
        assert revised.status_code == 200, revised.text
        await factory.kw["info"]["lineage_events"].close()
        release.set()
        await asyncio.wait_for(registration, 2)
        assert (await messages.get())["head_id"] == revised.json()["deliverable_id"]
    finally:
        release.set()
        await registration
        watches.unwatch("registration-race")


class _HeldView:
    """A followed view whose next read can be held open by the test."""

    def __init__(self, factory, row) -> None:
        self.factory, self.row = factory, row
        self.messages: asyncio.Queue[dict] = asyncio.Queue()
        self.hold, self.allowed = False, True
        self.held, self.release, self.cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        # A cancelled read keeps unwinding (like closing its resources) until released.
        self.unwind, self.unwound = asyncio.Event(), asyncio.Event()

    async def resolve(self):
        from cognis.store.queries import get_deliverable_lineage_head

        if self.hold:
            self.hold = False
            self.held.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                try:
                    await self.unwind.wait()
                finally:
                    self.unwound.set()
                raise
        if not self.allowed:
            return None
        async with self.factory() as session:
            return await get_deliverable_lineage_head(session, self.row.lineage_id)

    async def send(self, value: dict) -> None:
        self.messages.put_nowait(value)

    async def start(self, watches: DocumentWatches, connection_id: str) -> dict:
        from cognis.models.rich_data import WatchDocument

        await watches.watch(
            connection_id,
            WatchDocument(view_id="coffee", deliverable_id=self.row.deliverable_id, mode="follow"),
            self.resolve,
            self.send,
        )
        return await asyncio.wait_for(self.messages.get(), 2)


async def test_event_delivery_does_not_wait_for_a_held_watch_read(dashboard) -> None:
    client, factory, _actor, _source, row, _service = dashboard
    app = client._transport.app
    view = _HeldView(factory, row)
    await view.start(app.state.document_watches, "held-read")
    try:
        view.hold = True
        changed = _invalidation(ClusterSignalKind.ACTION_RUN_CHANGED, row.lineage_id)
        await asyncio.wait_for(app.state.event_bus.publish(changed), 0.5)
        await asyncio.wait_for(view.held.wait(), 2)
        # The view's read is held open; other publishers must still proceed.
        await asyncio.wait_for(app.state.event_bus.publish(changed), 0.5)
        await asyncio.wait_for(
            app.state.event_bus.publish(_invalidation(ClusterSignalKind.TASK_QUEUE_CHANGED)), 0.5
        )
        assert view.messages.empty()
        view.release.set()
        delivered = await asyncio.wait_for(view.messages.get(), 2)
        assert delivered["action_runs_changed"] is True
        assert delivered["head_id"] == row.deliverable_id
    finally:
        view.release.set()
        app.state.document_watches.unwatch("held-read")


async def test_rapid_source_revisions_yield_one_change_with_final_heads(dashboard) -> None:
    client, factory, actor, source, row, _service = dashboard
    app = client._transport.app
    view = _HeldView(factory, row)
    initial = await view.start(app.state.document_watches, "rapid-revisions")
    assert initial["heads"][source.lineage_id] == source.artifact_id

    async def revise(supersedes: str, stock: int):
        written, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=json.dumps({"stock": stock}).encode(),
            filename="state.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=supersedes,
        )
        return written

    try:
        view.hold = True
        latest = await revise(source.artifact_id, 700)
        await asyncio.wait_for(view.held.wait(), 2)
        for stock in (650, 600, 550):
            latest = await revise(latest.artifact_id, stock)
        await factory.kw["info"]["lineage_events"].close()
        view.release.set()
        delivered = await asyncio.wait_for(view.messages.get(), 2)
        assert delivered["heads"][source.lineage_id] == latest.artifact_id
        # The next delivery is the action-run barrier with unchanged heads, so the
        # four revisions produced exactly one head change.
        await app.state.event_bus.publish(
            _invalidation(ClusterSignalKind.ACTION_RUN_CHANGED, row.lineage_id)
        )
        barrier = await asyncio.wait_for(view.messages.get(), 2)
        assert barrier["action_runs_changed"] is True
        assert barrier["heads"] == delivered["heads"]
    finally:
        view.release.set()
        app.state.document_watches.unwatch("rapid-revisions")


@pytest.mark.parametrize(
    "revoking",
    [
        _invalidation(ClusterSignalKind.SIDEBAR_CHANGED),
        Event(type=EventType.DOCUMENT_RECONCILE),
    ],
    ids=["sidebar", "document-reconcile"],
)
async def test_access_neutral_signals_skip_reads_and_access_signals_revoke(
    dashboard, revoking
) -> None:
    client, factory, _actor, _source, row, _service = dashboard
    app = client._transport.app
    view = _HeldView(factory, row)
    await view.start(app.state.document_watches, "revocation")
    try:
        view.allowed = False
        for kind in (
            ClusterSignalKind.TASK_QUEUE_CHANGED,
            ClusterSignalKind.TASK_PROGRESS_CHANGED,
            ClusterSignalKind.CHAT_SCOPE_CHANGED,
            ClusterSignalKind.EVENT_STORE_SESSION_INVALIDATED,
        ):
            await app.state.event_bus.publish(_invalidation(kind))
        await asyncio.sleep(0.2)
        assert view.messages.empty()
        await app.state.event_bus.publish(revoking)
        revoked = await asyncio.wait_for(view.messages.get(), 2)
        assert revoked["unavailable"] is True
    finally:
        app.state.document_watches.unwatch("revocation")


async def test_unwatch_replace_and_close_cancel_and_join_reads_in_flight(dashboard) -> None:
    client, factory, _actor, _source, row, _service = dashboard
    app = client._transport.app
    watches = app.state.document_watches
    removed, replaced, closed = (_HeldView(factory, row) for _ in range(3))
    for view, connection_id in ((removed, "removed"), (replaced, "replaced"), (closed, "closed")):
        await view.start(watches, connection_id)
    changed = _invalidation(ClusterSignalKind.LINEAGE_CHANGED, row.lineage_id)

    removed.hold = replaced.hold = closed.hold = True
    await app.state.event_bus.publish(changed)
    await asyncio.wait_for(
        asyncio.gather(removed.held.wait(), replaced.held.wait(), closed.held.wait()), 2
    )
    watches.unwatch("removed")
    await _HeldView(factory, row).start(watches, "replaced")
    await asyncio.wait_for(asyncio.gather(removed.cancelled.wait(), replaced.cancelled.wait()), 1)
    # Retired reconcilers are still unwinding; shutdown must cancel and join them too.
    assert not removed.unwound.is_set() and not replaced.unwound.is_set()
    closed.unwind.set()
    await asyncio.wait_for(watches.close(), 1)
    assert closed.cancelled.is_set()
    assert removed.unwound.is_set() and replaced.unwound.is_set() and closed.unwound.is_set()
    await app.state.event_bus.publish(changed)
    assert removed.messages.empty() and replaced.messages.empty() and closed.messages.empty()


@pytest.mark.parametrize("also_follow", [False, True])
async def test_pinned_source_ignores_new_revisions_but_deletion_revokes_view(
    dashboard, also_follow
) -> None:
    from cognis.models.rich_data import WatchDocument
    from cognis.store.queries import get_artifact_record

    client, factory, actor, source, row, _service = dashboard
    payload = {
        **row.rich_payload,
        "data_sources": {
            **({"live": {"artifact": source.artifact_id}} if also_follow else {}),
            "state": {"artifact": source.artifact_id, "pinned": source.artifact_id},
        },
    }
    authoring = await resolve_deliverable_authoring(
        {"action": "rich", "payload": payload, "supersedes": row.deliverable_id},
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        agent_id=actor.agent_id,
        conversation_id=actor.conversation_id,
    )
    pinned = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id=None,
        step_run_id=None,
        authoring=authoring,
    )
    await factory.kw["info"]["lineage_events"].close()
    messages: asyncio.Queue[dict] = asyncio.Queue()

    async def resolve():
        return pinned

    async def send(value):
        messages.put_nowait(value)

    watches = client._transport.app.state.document_watches
    await watches.watch(
        "pinned-source",
        WatchDocument(
            view_id="coffee",
            deliverable_id=pinned.deliverable_id,
            mode="pinned",
        ),
        resolve,
        send,
    )
    try:
        assert (await messages.get())["head_id"] == pinned.deliverable_id
        revised, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=b'{"stock":500}',
            filename="state.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=source.artifact_id,
        )
        await factory.kw["info"]["lineage_events"].close()
        if also_follow:
            assert (await messages.get())["heads"][source.lineage_id] == revised.artifact_id
        else:
            # An action-run change of the same view is reconciled after the source
            # change, so the next message proves the pin produced no head change.
            await client._transport.app.state.event_bus.publish(
                _invalidation(ClusterSignalKind.ACTION_RUN_CHANGED, pinned.lineage_id)
            )
            barrier = await asyncio.wait_for(messages.get(), 2)
            assert barrier["action_runs_changed"] is True
            assert barrier["heads"][source.lineage_id] == source.artifact_id
        async with factory() as session:
            record = await get_artifact_record(session, source.artifact_id)
            record.status = "deleted"
            await session.commit()
        await factory.kw["info"]["lineage_events"].close()
        assert (await messages.get())["unavailable"] is True
    finally:
        watches.unwatch("pinned-source")


async def test_runtime_timeout_replaces_worker_and_controller_is_responsive(tmp_path) -> None:
    runtime = EvaluationRuntime(workers=1, queue_size=0)
    request = {
        "operation": "evaluate",
        "sources": {},
        "params": {},
        "directory": str(tmp_path),
        "now": "2026-11-14T00:00:00Z",
        "payload": {
            "blocks": [
                {
                    "type": "metric",
                    "label": "Slow query",
                    "value": {
                        "query": "SELECT sum(sin(i::DOUBLE)) AS value FROM range(100000000000) t(i)"
                    },
                }
            ]
        },
    }
    pending = asyncio.create_task(runtime.evaluate(request))
    try:
        began = monotonic()
        await asyncio.sleep(0.01)
        assert monotonic() - began < 1
        with pytest.raises(EvaluationError, match="timeout"):
            await pending
        recovered = await runtime.evaluate(
            {
                **request,
                "payload": {
                    "blocks": [
                        {"type": "metric", "label": "Recovered", "value": {"bind": "{{ 7 }}"}}
                    ]
                },
            }
        )
        assert recovered["blocks"]["$.blocks[0]"]["fields"]["value"] == 7
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.close()


async def test_runtime_memory_limit_replaces_worker(tmp_path) -> None:
    runtime = EvaluationRuntime(workers=1)
    request = {
        "operation": "evaluate",
        "sources": {},
        "params": {},
        "directory": str(tmp_path),
        "now": "2026-11-14T00:00:00Z",
        "payload": {
            "blocks": [
                {
                    "type": "metric",
                    "label": "Over budget",
                    "value": {"query": "SELECT list(i) AS value FROM range(1000000000) t(i)"},
                }
            ]
        },
    }
    try:
        with pytest.raises(EvaluationError, match="evaluation_memory_limit"):
            await runtime.evaluate(request)
        result = await runtime.evaluate(
            {
                **request,
                "operation": "evaluate",
                "payload": {
                    "blocks": [
                        {"type": "metric", "label": "Recovered", "value": {"bind": "{{ 7 }}"}}
                    ]
                },
            }
        )
        assert result["blocks"]["$.blocks[0]"]["fields"]["value"] == 7
    finally:
        await runtime.close()


async def test_data_sql_guard_view_of_many_checks_over_a_small_file_completes(tmp_path) -> None:
    import duckdb

    ledger = tmp_path / "ledger.duckdb"
    connection = duckdb.connect(str(ledger))
    try:
        connection.execute(
            "CREATE TABLE person AS SELECT printf('person-handle-%012d', range) AS handle "
            "FROM range(200)"
        )
        connection.execute(
            "CREATE TABLE note_ref AS SELECT handle AS owner FROM person "
            "UNION ALL SELECT 'dangling-' || range FROM range(3)"
        )
        # Every NOT IN builds a hash join that holds its blocks until the statement ends.
        checks = [
            f"SELECT 'check_{index}' AS problem, (SELECT count(*) FROM note_ref "
            "WHERE owner NOT IN (SELECT handle FROM person)) AS n"
            for index in range(47)
        ]
        checks.append(
            "SELECT 'person_without_ref' AS problem, (SELECT count(*) FROM person "
            "WHERE handle NOT IN (SELECT owner FROM note_ref)) AS n"
        )
        connection.execute("CREATE VIEW v_integrity AS " + " UNION ALL ".join(checks))
    finally:
        connection.close()
    directory = tmp_path / "job"
    directory.mkdir()
    runtime = EvaluationRuntime(workers=1)
    try:
        result = await runtime.evaluate(
            {
                "operation": "data_sql",
                "actor": "agent-a",
                "directory": str(directory),
                "sql": "SELECT problem, n FROM db.v_integrity WHERE n > 0",
                "sources": {"db": {"path": str(ledger), "format": "duckdb", "writable": True}},
            }
        )
    finally:
        await runtime.close()
    assert sorted(row["problem"] for row in result["rows"]) == sorted(
        f"check_{index}" for index in range(47)
    )
    assert {row["n"] for row in result["rows"]} == {3}


async def test_websocket_watch_protocol_targets_only_watching_views(dashboard) -> None:
    from cognis.api.websocket import AuthenticatedWebSocket, _handle_document_watch

    client, factory, actor, source, row, service = dashboard
    app = client._transport.app
    messages: asyncio.Queue[dict] = asyncio.Queue()

    class Socket:
        async def send_json(self, value: dict) -> None:
            messages.put_nowait(value)

        async def send_text(self, text: str) -> None:
            messages.put_nowait(json.loads(text))

        async def close(self, **_kwargs) -> None:
            pass

    connection = AuthenticatedWebSocket(
        connection_id="coffee-connection",
        websocket=Socket(),
        user_email=actor.user_email,
        role="user",
    )
    manager = SimpleNamespace(send_error=None)
    try:
        await _handle_document_watch(
            app,
            manager,
            connection,
            {
                "type": "watch_document",
                "view_id": "coffee-view",
                "deliverable_id": row.deliverable_id,
                "mode": "pinned",
            },
        )
        initial = await asyncio.wait_for(messages.get(), 2)
        assert initial["view_id"] == "coffee-view"
        assert initial["head_id"] == row.deliverable_id
        revised, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=b'{"stock":450}',
            filename="state.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=source.artifact_id,
        )
        changed = await asyncio.wait_for(messages.get(), 2)
        assert changed["heads"][source.lineage_id] == revised.artifact_id
        await _handle_document_watch(
            app,
            manager,
            connection,
            {
                "type": "unwatch_document",
                "view_id": "coffee-view",
            },
        )
        await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=b'{"stock":400}',
            filename="state.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=revised.artifact_id,
        )
        await factory.kw["info"]["lineage_events"].close()
        assert messages.empty()
    finally:
        app.state.document_watches.unwatch(connection.connection_id)
        await connection.close()


async def test_watching_a_document_counts_as_opening_it(dashboard) -> None:
    from sqlalchemy import select

    from cognis.api.websocket import AuthenticatedWebSocket, _handle_document_watch
    from cognis.core.content_access import ContentAccessRecorder
    from cognis.store.models import ContentAccessRow

    client, factory, actor, _source, row, _service = dashboard
    app = client._transport.app
    messages: asyncio.Queue[dict] = asyncio.Queue()

    class Socket:
        async def send_json(self, value: dict) -> None:
            messages.put_nowait(value)

        async def send_text(self, text: str) -> None:
            messages.put_nowait(json.loads(text))

        async def close(self, **_kwargs) -> None:
            pass

    connection = AuthenticatedWebSocket(
        connection_id="watch-access",
        websocket=Socket(),
        user_email=actor.user_email,
        role="user",
    )
    recorder = ContentAccessRecorder(factory)
    await recorder.start()
    try:
        await _handle_document_watch(
            app,
            SimpleNamespace(send_error=None),
            connection,
            {
                "type": "watch_document",
                "view_id": "watch-access-view",
                "deliverable_id": row.deliverable_id,
                "mode": "pinned",
            },
        )
        await asyncio.wait_for(messages.get(), 2)
        await recorder.flush()
    finally:
        await recorder.stop()
        app.state.document_watches.unwatch(connection.connection_id)
        await connection.close()
    async with factory() as session:
        rows = (await session.execute(select(ContentAccessRow))).scalars().all()
    assert {(item.kind, item.lineage_id, item.last_actor_kind) for item in rows} == {
        ("deliverable", row.lineage_id, "person")
    }


async def test_public_sse_uses_publishable_head_and_rejects_expired_link(dashboard) -> None:
    import time

    from fastapi import HTTPException

    from cognis.core.deliverable_links import _sign_share_token

    client, factory, actor, source, row, service = dashboard
    app = client._transport.app
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "app": app,
            "query_string": b"",
            "client": ("127.0.0.1", 1),
            "scheme": "http",
        }
    )
    response = await deliverables.public_deliverable_events(
        request, _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 60)
    )
    try:
        initial = await anext(response.body_iterator)
        assert '"head_id": "' + row.deliverable_id + '"' in initial
        await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=b'{"stock":350}',
            filename="state.json",
            mime_type="application/json",
            kind="file",
            purpose="artifact_write",
            supersedes=source.artifact_id,
        )
        changed = await asyncio.wait_for(anext(response.body_iterator), 2)
        assert "document_changed" in changed
        assert row.deliverable_id in changed
    finally:
        await response.body_iterator.aclose()
    with pytest.raises(HTTPException) as rejected:
        await deliverables.public_deliverable_events(
            request,
            _sign_share_token("test-secret", row.deliverable_id, int(time.time()) - 60),
        )
    assert rejected.value.status_code == 404
    expiring = await deliverables.public_deliverable_events(
        request, _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 2)
    )
    try:
        await anext(expiring.body_iterator)
        event = await asyncio.wait_for(anext(expiring.body_iterator), 3)
        assert event == "event: expired\ndata: {}\n\n"
        with pytest.raises(StopAsyncIteration):
            await anext(expiring.body_iterator)
    finally:
        await expiring.body_iterator.aclose()


async def _two_source_document(factory, actor, first, second):
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Stock and orders",
                "data_sources": {
                    "state": {"artifact": first.artifact_id},
                    "orders": {"artifact": second.artifact_id},
                },
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Stock",
                        "value": {"query": "SELECT stock AS value FROM state"},
                    },
                    {
                        "type": "metric",
                        "label": "Orders",
                        "value": {"query": "SELECT count(*) AS value FROM orders"},
                    },
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    return await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="two-sources",
        step_run_id=None,
        authoring=authoring,
    )


async def test_reload_after_one_source_changes_loads_only_that_source(
    dashboard, monkeypatch
) -> None:
    from cognis.store.deliverable_storage import hydrate_deliverable_payload

    _client, factory, actor, source, _row, service = dashboard
    orders, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'[{"id": 1}, {"id": 2}]',
        filename="orders.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    store = factory.artifact_store
    original_load = store.async_load
    loaded: list[str] = []

    async def counting_load(namespace, object_id, filename):
        loaded.append(object_id)
        return await original_load(namespace, object_id, filename)

    monkeypatch.setattr(store, "async_load", counting_load)
    document = await _two_source_document(factory, actor, source, orders)
    await hydrate_deliverable_payload(document, store)
    # Writing the document evaluates it strictly, which staged the new source.
    assert orders.object_id in loaded

    loaded.clear()
    first = await service.evaluate(document, {})
    assert {b.fields["value"] for b in first.blocks.values()} == {750, 2}
    assert loaded == []

    revised, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=actor,
        content=b'[{"id": 1}, {"id": 2}, {"id": 3}]',
        filename="orders.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
        supersedes=orders.artifact_id,
    )
    loaded.clear()
    reloaded = await service.evaluate(document, {})
    assert loaded == [revised.object_id]

    cold = RichDataService(factory, store, service.runtime)
    try:
        expected = await cold.evaluate(document, {})
    finally:
        await cold.close()
    assert {path: block.fields for path, block in reloaded.blocks.items()} == {
        path: block.fields for path, block in expected.blocks.items()
    }
    assert {b.fields["value"] for b in reloaded.blocks.values()} == {750, 3}


async def test_concurrent_cold_evaluations_stage_a_source_once_and_close_removes_it(
    dashboard, monkeypatch
) -> None:
    import os

    from cognis.store.deliverable_storage import hydrate_deliverable_payload

    _client, factory, _actor, source, row, _service = dashboard
    await hydrate_deliverable_payload(row, factory.artifact_store)
    store = factory.artifact_store
    original_load = store.async_load
    loaded: list[str] = []
    release = asyncio.Event()

    async def slow_load(namespace, object_id, filename):
        loaded.append(object_id)
        await release.wait()
        return await original_load(namespace, object_id, filename)

    monkeypatch.setattr(store, "async_load", slow_load)
    service = RichDataService(factory, store, EvaluationRuntime())
    try:
        evaluations = [
            asyncio.create_task(service.evaluate(row, {"factor": factor})) for factor in (1, 2)
        ]
        while not loaded:
            await asyncio.sleep(0.01)
        release.set()
        results = await asyncio.gather(*evaluations)
        assert [next(iter(r.blocks.values())).fields["value"] for r in results] == [750, 1500]
        assert loaded == [source.object_id]
        directory = service._staged_directory
        assert directory is not None and os.listdir(directory)
    finally:
        await service.close()
        await service.runtime.close()
    assert not os.path.exists(directory)


async def _staging_service(dashboard):
    """A fresh service, a second document over another source, and their staging root."""
    from cognis.store.deliverable_storage import hydrate_deliverable_payload

    _client, factory, actor, source, row, _service = dashboard
    orders, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'[{"id": 1}]',
        filename="orders.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Orders",
                "data_sources": {"orders": {"artifact": orders.artifact_id}},
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Orders",
                        "value": {"query": "SELECT count(*) AS value FROM orders"},
                    }
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    other = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="orders",
        step_run_id=None,
        authoring=authoring,
    )
    for document in (row, other):
        await hydrate_deliverable_payload(document, factory.artifact_store)
    return RichDataService(factory, factory.artifact_store, EvaluationRuntime()), row, other


def _track_staging_directories(monkeypatch) -> list[str]:
    import tempfile

    created: list[str] = []
    original = tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        path = original(*args, **kwargs)
        if kwargs.get("prefix") == "cognis-rich-sources-":
            created.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", tracking_mkdtemp)
    return created


async def test_cold_evaluations_of_different_sources_share_one_staging_directory(
    dashboard, monkeypatch
) -> None:
    import os

    service, row, other = await _staging_service(dashboard)
    created = _track_staging_directories(monkeypatch)
    try:
        await asyncio.gather(service.evaluate(row, {}), service.evaluate(other, {}))
        assert len(created) == 1
    finally:
        await service.close()
        await service.runtime.close()
    assert not any(os.path.exists(path) for path in created)


async def _held_two_source_evaluation(dashboard, monkeypatch):
    """Warm the state copy, then start an evaluation held after it reuses that copy."""
    import os
    import threading

    from cognis.core import rich_data
    from cognis.store.deliverable_storage import hydrate_deliverable_payload

    service, row, other = await _staging_service(dashboard)
    created = _track_staging_directories(monkeypatch)
    _client, factory, actor, source, _row, _service = dashboard
    extra, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=b'[{"id": 7}, {"id": 8}]',
        filename="extra.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    # Sources are staged in name order: "a_state" (warm) is pinned before the
    # evaluation waits on "b_extra".
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "State and extra",
                "data_sources": {
                    "a_state": {"artifact": source.artifact_id},
                    "b_extra": {"artifact": extra.artifact_id},
                },
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Stock",
                        "value": {"query": "SELECT stock AS value FROM a_state"},
                    },
                    {
                        "type": "metric",
                        "label": "Extra",
                        "value": {"query": "SELECT count(*) AS value FROM b_extra"},
                    },
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    both = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="state-and-extra",
        step_run_id=None,
        authoring=authoring,
    )
    await hydrate_deliverable_payload(both, factory.artifact_store)
    await service.evaluate(row, {})
    (warm_name,) = os.listdir(created[0])
    # Every unpinned copy is evictable on the next release from now on.
    monkeypatch.setattr(rich_data, "_STAGED_IDLE_SECONDS", -1)
    warm = os.path.join(created[0], warm_name)
    store = factory.artifact_store
    original_load = store.async_load
    original_exists = os.path.exists
    # The evaluation is held at its first wait after reusing the warm copy:
    # a file check of that copy, if any, otherwise the load of "b_extra".
    waiting, proceed = threading.Event(), threading.Event()

    def held_exists(path):
        if path == warm:
            waiting.set()
            proceed.wait(5)
        return original_exists(path)

    async def held_load(namespace, object_id, filename):
        if object_id == extra.object_id:
            waiting.set()
            await asyncio.to_thread(proceed.wait, 5)
        return await original_load(namespace, object_id, filename)

    monkeypatch.setattr(os.path, "exists", held_exists)
    monkeypatch.setattr(store, "async_load", held_load)
    held = asyncio.create_task(service.evaluate(both, {}))
    await asyncio.to_thread(waiting.wait, 5)
    monkeypatch.setattr(os.path, "exists", original_exists)
    return service, other, held, proceed, warm


async def test_staged_source_in_use_is_not_evicted_by_a_concurrent_release(
    dashboard, monkeypatch
) -> None:
    import os

    service, other, held, proceed, warm = await _held_two_source_evaluation(dashboard, monkeypatch)
    try:
        # Another evaluation releases while the held one has the state copy pinned.
        await service.evaluate(other, {})
        assert os.path.exists(warm)
        proceed.set()
        result = await held
        assert {b.fields["value"] for b in result.blocks.values()} == {750, 2}
    finally:
        proceed.set()
        await service.close()
        await service.runtime.close()


async def test_cancelled_evaluation_releases_its_staged_sources(dashboard, monkeypatch) -> None:
    import os

    service, other, held, proceed, warm = await _held_two_source_evaluation(dashboard, monkeypatch)
    try:
        held.cancel()
        with pytest.raises(asyncio.CancelledError):
            await held
        # The cancelled evaluation no longer holds the state copy, so it is evictable.
        await service.evaluate(other, {})
        assert not os.path.exists(warm)
    finally:
        proceed.set()
        await service.close()
        await service.runtime.close()


async def test_cancelled_directory_creation_leaves_one_directory(dashboard, monkeypatch) -> None:
    import os
    import tempfile
    import threading

    service, row, _other = await _staging_service(dashboard)
    created = _track_staging_directories(monkeypatch)
    tracking = tempfile.mkdtemp
    creating, finish = threading.Event(), threading.Event()

    def slow_mkdtemp(*args, **kwargs):
        # Per-job TemporaryDirectory calls mkdtemp positionally; hold only the root.
        if kwargs.get("prefix") == "cognis-rich-sources-":
            creating.set()
            finish.wait(5)
        return tracking(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", slow_mkdtemp)
    try:
        cancelled = asyncio.create_task(service.evaluate(row, {}))
        await asyncio.to_thread(creating.wait, 5)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        finish.set()
        monkeypatch.setattr(tempfile, "mkdtemp", tracking)
        result = await service.evaluate(row, {})
        assert next(iter(result.blocks.values())).fields["value"] == 750
        assert len(created) == 1
    finally:
        finish.set()
        await service.close()
        await service.runtime.close()
    assert not any(os.path.exists(path) for path in created)


async def test_cancelled_staging_leaves_no_untracked_file(dashboard, monkeypatch) -> None:
    import os
    import threading

    from cognis.core import rich_data

    service, row, _other = await _staging_service(dashboard)
    created = _track_staging_directories(monkeypatch)
    writing, finish, written = threading.Event(), threading.Event(), threading.Event()
    original_write = rich_data._write_atomically

    def slow_write(path, content):
        writing.set()
        finish.wait(5)
        try:
            original_write(path, content)
        finally:
            written.set()

    monkeypatch.setattr(rich_data, "_write_atomically", slow_write)
    try:
        cancelled = asyncio.create_task(service.evaluate(row, {}))
        await asyncio.to_thread(writing.wait, 5)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        # The cancelled write still completes its file afterwards.
        finish.set()
        await asyncio.to_thread(written.wait, 5)
        for _ in range(5):
            await asyncio.sleep(0)
        monkeypatch.setattr(rich_data, "_write_atomically", original_write)
        result = await service.evaluate(row, {})
        assert next(iter(result.blocks.values())).fields["value"] == 750
        # Only the copy the cache tracks remains; the orphaned write was removed.
        assert len(os.listdir(created[0])) == 1
    finally:
        finish.set()
        await service.close()
        await service.runtime.close()


_CALENDAR = {
    "days": [
        {
            "day": 1,
            "day_s": "1",
            "name": "Ethiopia",
            "rating": 4,
            "notes": {"acidity": "high"},
            "values": {"source": "import"},
            "": {"source": "import"},
            "2025": 3,
            "0.00001": 42,
            "1e+21": 7,
            "meta": {"source": "import"},
        },
        {"day": 2, "day_s": "2", "name": "Kenya", "rating": None, "notes": None},
    ]
}


async def _calendar_document(factory, actor, blocks):
    source, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=json.dumps(_CALENDAR).encode(),
        filename="calendar.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Calendar",
                "params": {"day": {"type": "text", "max_length": 8, "default": ""}},
                "data_sources": {"cal": {"artifact": source.artifact_id}},
                "blocks": blocks,
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    return await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="calendar",
        step_run_id=None,
        authoring=authoring,
    )


_SELECTED_DAY = "data.cal.days | selectattr('day_s', 'equalto', params.day) | first"


async def test_bindings_over_an_empty_selection_write_and_render_empty(dashboard) -> None:
    _client, factory, actor, _source, _row, service = dashboard
    document = await _calendar_document(
        factory,
        actor,
        [
            {
                "type": "markdown",
                "content": {
                    "bind": "{{ (" + _SELECTED_DAY + ").name if " + _SELECTED_DAY + " else '' }}"
                },
            },
            {
                "type": "markdown",
                "content": {
                    "bind": "{{ ("
                    + _SELECTED_DAY
                    + ").name if "
                    + _SELECTED_DAY
                    + " else 'Pick a day' }}"
                },
            },
            {
                "type": "data_table",
                "row_key": "day",
                "columns": [
                    {"key": "day", "label": "Day"},
                    {"key": "name", "label": "Coffee"},
                    {"key": "rating", "label": "Rating"},
                ],
                "rows": {"bind": "{{ data.cal.days }}"},
            },
            {
                "type": "data_table",
                "row_key": "day",
                "columns": [
                    "name",
                    {"id": 2025.0, "label": "Cups"},
                    {"id": 0.00001, "label": "Threshold"},
                    {"id": 10**21, "label": "Total"},
                    {"key": "", "id": "unused", "link": {"param": "day", "value": "meta"}},
                    "",
                ],
                "rows": {"bind": "{{ data.cal.days }}"},
            },
            {
                "type": "metric",
                "label": "Rating",
                "value": {
                    "bind": "{{ data.cal.days | selectattr('day_s', 'equalto', params.day)"
                    " | map(attribute='rating') | list }}"
                },
            },
        ],
    )

    unset = await service.evaluate(document, {})
    blocks = list(unset.blocks.values())
    assert blocks[0].status == "empty"
    assert blocks[1].fields["content"] == "Pick a day"
    assert blocks[2].status == "fresh"
    # Fields that are not columns (day_s, notes) never reach the viewer.
    assert blocks[2].fields["rows"] == [
        {"day": 1, "name": "Ethiopia", "rating": 4},
        {"day": 2, "name": "Kenya", "rating": None},
    ]
    # Columns resolve as the viewer does (an `id` as text); a `values` object is no cell.
    assert blocks[3].fields["rows"] == [
        {"day": 1, "name": "Ethiopia", "2025": 3, "0.00001": 42, "1e+21": 7},
        {"day": 2, "name": "Kenya"},
    ]
    assert blocks[4].status == "empty"

    chosen = list((await service.evaluate(document, {"day": "2"})).blocks.values())
    assert chosen[0].fields["content"] == "Kenya"
    assert chosen[1].fields["content"] == "Kenya"


async def test_failed_binding_write_names_the_block_and_the_cause(dashboard) -> None:
    from cognis.models.deliverable import RichPayloadValidationError

    _client, factory, actor, *_ = dashboard
    with pytest.raises(RichPayloadValidationError) as exc_info:
        await _calendar_document(
            factory,
            actor,
            [
                {"type": "markdown", "content": "Calendar"},
                {
                    "type": "markdown",
                    "content": {
                        "bind": "{% set d = "
                        + _SELECTED_DAY
                        + " %}{% if d %}{{ d.name }}{% endif %}"
                    },
                },
            ],
        )

    assert exc_info.value.reason == "rich_binding_failed"
    assert exc_info.value.path == "$.blocks[1]"
    assert "forbidden" in exc_info.value.expected


async def test_artifact_write_of_a_rich_source_names_every_failed_binding(dashboard) -> None:
    from cognis.models.deliverable import ArtifactRevisionError

    _client, factory, actor, *_ = dashboard
    source, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        content=json.dumps(_CALENDAR).encode(),
        filename="calendar.json",
        mime_type="application/json",
        kind="file",
        purpose="artifact_write",
    )
    failing = {"type": "markdown", "content": {"bind": "{% set d = 1 %}{{ d }}"}}
    payload = {
        "type": "report",
        "title": "Calendar",
        "data_sources": {"cal": {"artifact": source.artifact_id}},
        "blocks": [failing, {"type": "markdown", "content": "Calendar"}, failing],
    }

    with pytest.raises(ArtifactRevisionError) as exc_info:
        await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=json.dumps(payload).encode(),
            filename="calendar.rich.json",
            mime_type="application/vnd.cognis.rich+json",
            kind="file",
            purpose="artifact_write",
        )

    assert "$.blocks[0]" in exc_info.value.message
    assert "$.blocks[2]" in exc_info.value.message


async def test_empty_metric_value_still_validates_its_companions(dashboard) -> None:
    from cognis.models.deliverable import RichPayloadValidationError

    _client, factory, actor, *_ = dashboard
    with pytest.raises(RichPayloadValidationError) as exc_info:
        await _calendar_document(
            factory,
            actor,
            [
                {
                    "type": "metric",
                    "label": "Rating",
                    "value": {"bind": "{{ none }}"},
                    "sparkline": {"bind": "{{ 'not a list' }}"},
                }
            ],
        )

    assert [issue["path"] for issue in exc_info.value.issues] == ["$.blocks[0]"]
